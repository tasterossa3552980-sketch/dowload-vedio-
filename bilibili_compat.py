"""Restore metadata for Bilibili pages that omit server-rendered initial state."""

import json

from yt_dlp.extractor.bilibili import BiliBiliIE as UpstreamBiliBiliIE
from yt_dlp.utils import ExtractorError


class BiliBiliIE(UpstreamBiliBiliIE):
    # Keep the upstream class name/key so short links and anthology entries also
    # use this extractor. All playback, cookies and format handling stay upstream.
    def _download_webpage_handle(self, url_or_request, video_id, *args, **kwargs):
        webpage, response = super()._download_webpage_handle(
            url_or_request, video_id, *args, **kwargs)
        if not webpage or not response:
            return webpage, response
        match = self._match_valid_url(response.url)
        if not match:
            return webpage, response
        initial_state = self._search_json(
            r'window\.__INITIAL_STATE__\s*=', webpage, 'initial state',
            video_id, default=None)
        if initial_state:
            return webpage, response
        risk = self._search_json(
            r'\bwindow\._riskdata_\s*=', webpage, 'risk', video_id, default={})
        if risk.get('v_voucher'):
            return webpage, response  # Preserve upstream rate-limit handling.

        prefix, identifier = match.group('prefix', 'id')
        query = {'platform': 'web'}
        query.update({'bvid': f'BV{identifier}'} if prefix.upper() == 'BV'
                     else {'aid': identifier})
        headers = {
            **self.geo_verification_headers(),
            'Referer': 'https://www.bilibili.com/',
            'Origin': 'https://www.bilibili.com',
        }
        detail = self._download_json(
            'https://api.bilibili.com/x/web-interface/wbi/view/detail',
            video_id, query=self._sign_wbi(query, video_id), headers=headers,
            note='網頁缺少初始資料，改用 Bilibili API 取得影片資訊')
        code = detail.get('code')
        if code != 0:
            hints = {
                -101: '請提供登入後的 Cookies 檔案再試一次。',
                -403: '目前無權存取，請確認登入狀態與影片可觀看範圍。',
                -404: '影片不存在、已刪除，或在目前地區無法觀看。',
                -352: 'Bilibili 要求驗證，請稍後重試或提供登入後的 Cookies。',
                -412: 'Bilibili 暫時限制請求，請稍後再試。',
            }
            raise ExtractorError(
                f'Bilibili API 錯誤 {code}: {detail.get("message", "未知錯誤")}。'
                f'{hints.get(code, "請確認影片網址與登入狀態。")}', expected=True)
        data = detail.get('data') or {}
        view = data.get('View') or {}
        if view.get('redirect_url'):
            return webpage, response  # Let upstream handle bangumi redirects.
        if view.get('state', 0) != 0:
            raise ExtractorError('這支 Bilibili 影片目前無法公開觀看。', expected=True)
        if not all(view.get(key) for key in ('bvid', 'title', 'cid')):
            raise ExtractorError(
                'Bilibili 未回傳完整影片資料，請確認網頁能播放，必要時提供 Cookies。',
                expected=True)

        state = {
            'videoData': view,
            'upData': view.get('owner') or {},
            'tags': data.get('Tags') or [],
        }
        self.to_screen('已使用 Bilibili API 補回影片初始資料')
        webpage += '\n<script>window.__INITIAL_STATE__=' + json.dumps(state) + ';</script>'
        return webpage, response
