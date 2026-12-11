import unittest
from types import SimpleNamespace
from unittest.mock import patch

import yt_dlp
from yt_dlp.extractor.bilibili import BiliBiliIE as UpstreamBiliBiliIE
from yt_dlp.utils import ExtractorError

from bilibili_compat import BiliBiliIE


class BiliBiliCompatTests(unittest.TestCase):
    URL = 'https://www.bilibili.com/video/BV1F4pj6uEDu/?p=2'

    def setUp(self):
        self.ydl = yt_dlp.YoutubeDL({'quiet': True})
        self.addCleanup(self.ydl.close)
        self.ie = BiliBiliIE(self.ydl)

    def fetch(self, page, detail=None, url=None):
        response = SimpleNamespace(url=url or self.URL)
        with patch.object(UpstreamBiliBiliIE, '_download_webpage_handle',
                          return_value=(page, response)), \
                patch.object(self.ie, '_sign_wbi', side_effect=lambda q, _: q), \
                patch.object(self.ie, '_download_json', return_value=detail) as api:
            result, handle = self.ie._download_webpage_handle(url or self.URL, 'test')
        self.assertIs(handle, response)
        return result, api

    def test_existing_state_is_unchanged(self):
        page = 'window.__INITIAL_STATE__={"videoData":{"title":"existing"}};'
        result, api = self.fetch(page)
        self.assertEqual(result, page)
        api.assert_not_called()

    def test_rate_limit_is_not_bypassed(self):
        page = 'window._riskdata_={"v_voucher":"challenge"};'
        result, api = self.fetch(page)
        self.assertEqual(result, page)
        api.assert_not_called()

    def test_missing_state_restores_metadata_and_all_parts(self):
        view = {
            'bvid': 'BV1F4pj6uEDu', 'title': 'Title', 'cid': 11,
            'owner': {'name': 'Uploader', 'mid': 10},
            'pages': [{'cid': 11}, {'cid': 22}],
        }
        result, api = self.fetch('<html></html>', {
            'code': 0, 'data': {'View': view, 'Tags': [{'tag_name': 'music'}]},
        })
        state = self.ie._search_json(
            r'window\.__INITIAL_STATE__\s*=', result, 'initial state', 'test')
        self.assertEqual(state['videoData'], view)
        self.assertEqual(state['upData'], view['owner'])
        self.assertEqual(state['tags'], [{'tag_name': 'music'}])
        self.assertEqual(api.call_args.kwargs['query']['bvid'], 'BV1F4pj6uEDu')

    def test_av_urls_use_aid(self):
        _, api = self.fetch('', url='https://www.bilibili.com/video/av123/')
        api.assert_not_called()
        _, api = self.fetch('<html></html>', {
            'code': 0, 'data': {'View': {'redirect_url': 'https://www.bilibili.com/bangumi/play/ep123'}},
        }, url='https://www.bilibili.com/video/av123/')
        self.assertEqual(api.call_args.kwargs['query']['aid'], '123')

    def test_bangumi_and_other_redirects_keep_upstream_handling(self):
        page = '<html></html>'
        result, _ = self.fetch(page, {
            'code': 0, 'data': {'View': {'redirect_url': 'https://www.bilibili.com/bangumi/play/ep123'}},
        })
        self.assertEqual(result, page)
        result, api = self.fetch(page, url='https://www.bilibili.com/bangumi/play/ep123')
        self.assertEqual(result, page)
        api.assert_not_called()

    def test_api_errors_do_not_become_fake_video_metadata(self):
        for code in (-101, -403, -404, -352, -412):
            with self.subTest(code=code), self.assertRaises(ExtractorError) as caught:
                self.fetch('<html></html>', {'code': code, 'message': 'unavailable'})
            self.assertTrue(caught.exception.expected)

    def test_incomplete_and_unavailable_metadata_fail(self):
        for view in ({}, {'state': -4, 'bvid': 'BV1F4pj6uEDu', 'title': 'x', 'cid': 1}):
            with self.subTest(view=view), self.assertRaises(ExtractorError):
                self.fetch('<html></html>', {'code': 0, 'data': {'View': view}})

    def test_registration_replaces_upstream_for_redirects_and_playlists(self):
        self.ydl.add_info_extractor(self.ie)
        self.assertIs(self.ydl.get_info_extractor('BiliBili'), self.ie)


if __name__ == '__main__':
    unittest.main()
