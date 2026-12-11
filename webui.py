"""
影片連結解析下載工具 WebUI(仿 GPT-SoVITS 的 go-webui.bat 啟動風格)
支援 YouTube / Bilibili / X (Twitter) / Instagram 等網址解析下載(底層使用 yt-dlp)

安裝需求:
    pip install yt-dlp gradio yt-dlp-ejs
    (yt-dlp-ejs + 系統需有 Node.js 或 Deno,用來解 YouTube 的反爬蟲 JS 挑戰)

啟動方式:
    直接雙擊 go-webui.bat
    或手動執行: python webui.py
"""

import glob
import os
import queue
import re
import shutil
import sys
import threading
import time

import gradio as gr

try:
    import yt_dlp
except ImportError:
    print("找不到 yt-dlp,請先執行: pip install yt-dlp")
    sys.exit(1)

from bilibili_compat import BiliBiliIE

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUTPUT_DIR = os.path.join(BASE_DIR, "downloads")


def ensure_ffmpeg():
    """若 PATH 找不到 ffmpeg,嘗試在常見磁碟位置尋找並加入 PATH"""
    if shutil.which("ffmpeg"):
        return True
    for pattern in (r"D:\ffmpeg*\bin", r"C:\ffmpeg*\bin"):
        for candidate in glob.glob(pattern):
            if os.path.isfile(os.path.join(candidate, "ffmpeg.exe")):
                os.environ["PATH"] = candidate + os.pathsep + os.environ.get("PATH", "")
                return True
    return False


FFMPEG_OK = ensure_ffmpeg()


def detect_js_runtimes():
    """
    偵測可用的 JavaScript 執行環境。
    YouTube 現在會要求瀏覽器端執行一段 JS 來驗證身分(PO Token/挑戰碼),
    沒有 JS 執行環境時,部分影片會直接回報「This video is not available」。
    搭配 pip install yt-dlp-ejs 使用,才會自帶官方的解題腳本。
    """
    return {name: {"path": None} for name in ("deno", "node", "bun") if shutil.which(name)}


JS_RUNTIMES = detect_js_runtimes()

CANCEL_EVENT = threading.Event()


class DownloadCancelled(Exception):
    pass


URL_PATTERN = re.compile(r'https?://[^\s<>"\')\]]+')
# 從分享文字複製貼上時常見的尾綴標點/雜字,不屬於網址本身,要一併裁掉
TRAILING_JUNK = '.,;:!?，。！？、）】》」』"\'“”‘’)]>》'


def extract_urls(text):
    """
    從一段文字中擷取所有網址,忽略其餘不相干文字。
    用來處理「複製分享文字」時常把標題、App 名稱一起複製進來的狀況,
    例如 Bilibili 分享文字:「【標題】 https://b23.tv/xxxxx 複製打開 App」。
    以 # 開頭的整行視為註解,不解析。
    """
    urls = []
    seen = set()
    for line in (text or "").splitlines():
        if line.strip().startswith("#"):
            continue
        for match in URL_PATTERN.findall(line):
            url = match.rstrip(TRAILING_JUNK)
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def _h264_format(height=None):
    """
    優先選 H.264(avc1)視訊 + AAC 音訊,避免 YouTube/Bilibili 預設給的 AV1(av01)
    或 VP9 編碼在匯入 Premiere / After Effects 時出現「不支援的視訊壓縮類型」警告。
    若該畫質沒有 H.264 版本,才依序退回其他編碼,確保仍能下載成功。
    """
    h = f"[height<={height}]" if height else ""
    return (
        f"bestvideo[vcodec^=avc1]{h}+bestaudio[acodec^=mp4a]"
        f"/best[vcodec^=avc1]{h}"
        f"/bestvideo{h}+bestaudio"
        f"/best{h}"
    )


QUALITY_MAP = {
    "最佳畫質 (影片+音訊，MP4)": {
        "format": _h264_format(),
        "merge_output_format": "mp4",
    },
    "1080p 以下": {
        "format": _h264_format(1080),
        "merge_output_format": "mp4",
    },
    "720p 以下": {
        "format": _h264_format(720),
        "merge_output_format": "mp4",
    },
    "480p 以下": {
        "format": _h264_format(480),
        "merge_output_format": "mp4",
    },
    "僅音訊 (MP3，320kbps)": {
        "format": "bestaudio/best",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "320",
        }],
    },
    "僅音訊 (WAV，無損)": {
        "format": "bestaudio/best",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "wav",
        }],
    },
}

DEFAULT_QUALITY = "最佳畫質 (影片+音訊，MP4)"


def cancel_download():
    CANCEL_EVENT.set()
    return "🛑 已送出取消要求,將在目前分段完成後停止..."


def progress_hook_factory(msg_queue):
    def hook(d):
        if CANCEL_EVENT.is_set():
            raise DownloadCancelled("使用者取消下載")

        status = d.get("status")
        if status == "downloading":
            percent = (d.get("_percent_str") or "").strip()
            speed = (d.get("_speed_str") or "").strip()
            eta = (d.get("_eta_str") or "").strip()
            filename = os.path.basename(d.get("filename") or "")
            msg_queue.put(("progress", f"⬇ {filename}  {percent}  速度:{speed}  剩餘:{eta}"))
        elif status == "finished":
            filename = os.path.basename(d.get("filename") or "")
            msg_queue.put(("log", f"📦 下載完畢,正在處理: {filename}"))
        elif status == "error":
            msg_queue.put(("log", f"[錯誤] {d}"))

    return hook


def build_ydl_opts(output_dir, quality, allow_playlist, cookies_file, download_thumbnail, msg_queue):
    opts = dict(QUALITY_MAP.get(quality, QUALITY_MAP[DEFAULT_QUALITY]))

    ydl_opts = {
        "format": opts["format"],
        "outtmpl": os.path.join(output_dir, "%(title).200B.%(ext)s"),
        "noplaylist": not allow_playlist,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [progress_hook_factory(msg_queue)],
        # Bilibili 的 CDN 常常在單一長連線中途斷開("X bytes read, Y more expected")、
        # 把下載切成小區塊(range request)個別重試,比整段重來穩定很多。
        "http_chunk_size": 10 * 1024 * 1024,
        "retries": 20,
        "fragment_retries": 20,
        "extractor_retries": 5,
        "socket_timeout": 30,
    }

    if JS_RUNTIMES:
        ydl_opts["js_runtimes"] = JS_RUNTIMES

    if "merge_output_format" in opts:
        ydl_opts["merge_output_format"] = opts["merge_output_format"]
    if cookies_file:
        ydl_opts["cookiefile"] = cookies_file

    postprocessors = list(opts.get("postprocessors", []))
    if download_thumbnail:
        ydl_opts["writethumbnail"] = True
        postprocessors.append({"key": "FFmpegThumbnailsConvertor", "format": "jpg"})
    if postprocessors:
        ydl_opts["postprocessors"] = postprocessors

    return ydl_opts


def worker(urls, ydl_opts, msg_queue):
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.add_info_extractor(BiliBiliIE())
            for url in urls:
                if CANCEL_EVENT.is_set():
                    break
                msg_queue.put(("log", f"[{time.strftime('%H:%M:%S')}] 開始解析: {url}"))
                try:
                    ydl.download([url])
                    msg_queue.put(("log", f"[{time.strftime('%H:%M:%S')}] ✅ 完成: {url}"))
                except DownloadCancelled:
                    msg_queue.put(("log", "🛑 已取消下載"))
                    break
                except Exception as e:
                    msg_queue.put(("log", f"[錯誤] {url} 下載失敗: {e}"))
    finally:
        msg_queue.put(("done", None))


def start_download(
    urls_text,
    quality,
    output_dir,
    allow_playlist,
    cookies_file,
    download_thumbnail,
    progress=gr.Progress(track_tqdm=False),
):
    """
    主要下載函式,用 generator (yield) 讓畫面即時更新:
    每個進度事件就立刻顯示在觀測面板上,不用等全部跑完才看到結果。
    """
    CANCEL_EVENT.clear()

    urls = extract_urls(urls_text)
    if not urls:
        yield "請至少輸入一個有效的影片/貼文網址(YouTube、Bilibili、X、Instagram)", None
        return

    output_dir = (output_dir or DEFAULT_OUTPUT_DIR).strip()
    os.makedirs(output_dir, exist_ok=True)
    before_files = set(os.listdir(output_dir))

    msg_queue = queue.Queue()
    ydl_opts = build_ydl_opts(output_dir, quality, allow_playlist, cookies_file, download_thumbnail, msg_queue)

    log_lines = [f"🔍 已從輸入內容擷取到 {len(urls)} 個網址:"] + [f"   {u}" for u in urls]
    if not FFMPEG_OK:
        log_lines.append("⚠️ 未偵測到 ffmpeg,合併高畫質影片或轉出 MP3 可能會失敗")
    if not JS_RUNTIMES:
        log_lines.append("⚠️ 未偵測到 JS 執行環境(node/deno),部分 YouTube 影片可能會顯示「This video is not available」")
    progress_line = ""

    def render():
        text = "\n".join(log_lines[-30:])
        if progress_line:
            text += ("\n" if text else "") + progress_line
        return text

    yield render(), None

    t = threading.Thread(target=worker, args=(urls, ydl_opts, msg_queue), daemon=True)
    t.start()

    while True:
        try:
            kind, payload = msg_queue.get(timeout=0.3)
        except queue.Empty:
            continue

        if kind == "progress":
            progress_line = payload
        elif kind == "log":
            log_lines.append(payload)
            progress_line = ""
        elif kind == "done":
            break

        yield render(), None

    TEMP_SUFFIXES = (".part", ".ytdl", ".temp")
    new_files = sorted(set(os.listdir(output_dir)) - before_files)

    leftover = [f for f in new_files if f.endswith(TEMP_SUFFIXES)]
    for f in leftover:
        try:
            os.remove(os.path.join(output_dir, f))
        except OSError:
            pass
    if leftover:
        log_lines.append(f"🧹 已清除 {len(leftover)} 個未完成的暫存檔(下載中斷或失敗所留下)")

    result_files = [
        os.path.join(output_dir, f) for f in new_files if not f.endswith(TEMP_SUFFIXES)
    ]
    log_lines.append(f"[{time.strftime('%H:%M:%S')}] 全部處理結束,共產生 {len(result_files)} 個新檔案")
    yield render(), (result_files if result_files else None)


def open_output_folder(output_dir):
    output_dir = (output_dir or DEFAULT_OUTPUT_DIR).strip()
    os.makedirs(output_dir, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(output_dir)


# ============ 介面版面 ============

with gr.Blocks(title="影片連結解析下載工具") as demo:
    gr.Markdown("# 🎬 影片連結解析下載工具")
    gr.Markdown(
        "貼上 YouTube / Bilibili / X (Twitter) / Instagram 網址 → 選擇畫質 → 開始下載,"
        "右側可即時觀察下載進度。直接貼分享文字也沒關係,系統會自動擷取當中的連結,忽略標題等雜字。\n\n"
        "已預設優先下載 H.264(avc1)編碼,避免匯入 Premiere / After Effects 時出現"
        "「不支援的視訊壓縮類型 av01」警告;若該畫質沒有 H.264 版本會自動退回其他編碼。"
    )
    if not FFMPEG_OK:
        gr.Markdown("⚠️ 未偵測到 ffmpeg,合併高畫質影片或轉出 MP3 可能會失敗,請安裝 ffmpeg 並加入 PATH。")

    with gr.Row():
        # ---- 左側:輸入設定 ----
        with gr.Column(scale=1):
            gr.Markdown("### 1. 輸入設定")
            urls_input = gr.Textbox(
                label="影片/貼文網址(可貼多個,一行一個;直接貼分享文字也可以,會自動擷取連結)",
                placeholder=(
                    "https://www.youtube.com/watch?v=...\n"
                ),
                lines=5,
            )
            quality = gr.Dropdown(
                label="畫質 / 格式",
                choices=list(QUALITY_MAP.keys()),
                value=DEFAULT_QUALITY,
            )
            output_dir = gr.Textbox(
                label="下載資料夾",
                value=DEFAULT_OUTPUT_DIR,
            )
            allow_playlist = gr.Checkbox(
                label="網址為播放清單/合集時,下載整個清單(預設只下載該支影片)",
                value=False,
            )
            download_thumbnail = gr.Checkbox(
                label="同時下載縮圖(封面圖片，存成 jpg)",
                value=False,
            )
            cookies_file = gr.File(
                label="Cookies 檔案(選填,私人限定等需登入內容時使用)",
                type="filepath",
            )

            run_btn = gr.Button("🚀 開始下載", variant="primary")
            cancel_btn = gr.Button("🛑 取消下載")
            open_folder_btn = gr.Button("📂 開啟下載資料夾")

        # ---- 右側:即時觀測面板 + 輸出 ----
        with gr.Column(scale=1):
            gr.Markdown("### 2. 即時下載進度")
            log_panel = gr.Textbox(
                label="處理日誌",
                lines=14,
                max_lines=14,
                interactive=False,
            )

            gr.Markdown("### 3. 輸出下載")
            result_files = gr.Files(label="下載完成的檔案")

    run_btn.click(
        fn=start_download,
        inputs=[urls_input, quality, output_dir, allow_playlist, cookies_file, download_thumbnail],
        outputs=[log_panel, result_files],
    )

    cancel_btn.click(fn=cancel_download, outputs=log_panel)
    open_folder_btn.click(fn=open_output_folder, inputs=output_dir, outputs=None)


if __name__ == "__main__":
    demo.queue().launch(inbrowser=True)
