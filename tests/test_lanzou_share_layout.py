"""蓝奏分享页布局兼容：新版 iframe/ajaxfiles、旧版分享页、cfg/txt 清单。"""
import unittest
from unittest.mock import patch

from online.provider_lanzou import LanzouShare, _var


class VarParseTests(unittest.TestCase):
    def test_last_non_empty_value_wins(self):
        html = "var isngis = ''; var isngis = 'abc';"
        self.assertEqual(_var(html, "isngis"), "abc")

    def test_numeric_and_quoted_values(self):
        self.assertEqual(_var("var kdns = 1;", "kdns"), "1")
        self.assertEqual(_var('var wp_sign = "xyz";', "wp_sign"), "xyz")


class ShareLayoutTests(unittest.TestCase):
    def test_manifest_names_cover_cfg_and_txt(self):
        share = LanzouShare("https://example.lanzoul.com/b123")
        for name in ("_pulses_manifest.cfg", "_pulses_manifest.txt"):
            with patch.object(share, "list_files", return_value=[
                    {"name": name, "file_id": "i1", "raw_id": "i1"}]):
                self.assertEqual(share.find_manifest()["name"], name)

    def test_new_iframe_layout_resolves_relative_ajaxfiles(self):
        share = LanzouShare("https://example.lanzoul.com/b123")
        page = '<iframe src="/fn?token123"></iframe>'
        frame = '''
            var isngis = '';
            var wp_sign = 'SIGN';
            var ajaxdata = 'AJAX';
            var kdns = 1;
            $.ajax({url:'/ajaxfiles.php?file=333'});
        '''
        def fake_get(url, referer=None):
            if "/fn?" in url:
                return frame
            return page
        with patch.object(share, "_get_html", side_effect=fake_get), \
             patch.object(share, "_post_json",
                          return_value={"zt": 1, "dom": "https://d.example",
                                        "url": "FILE"}) as post:
            url = share._resolve_via_iframe("i1", "i1?webpage=x")
        self.assertEqual(url, "https://d.example/file/FILE")
        endpoint = post.call_args[0][0]
        self.assertIn("/ajaxfiles.php?file=333", endpoint)

    def test_old_share_page_still_parses(self):
        html = ("var tvar = '1234567890';"
                "var kvar = '0123456789abcdef0123456789abcdef';"
                "var cfg = {'fid':'123','uid':'456','puid':'p',"
                "'t':tvar,'k':kvar};")
        with patch.object(LanzouShare, "_get_html", return_value=html):
            params = LanzouShare._parse_share_page(html)
        self.assertEqual(params["fid"], "123")
        self.assertEqual(params["uid"], "456")

class PaginationTest(unittest.TestCase):
    def test_loads_pages_until_end(self):
        share = LanzouShare("https://example.lanzoul.com/b123", retries=1,
                            sleep=lambda _s: None)
        params = {"fid": 1, "uid": 2, "puid": "x", "t": "t", "k": "k"}
        responses = [
            {"zt": 1, "text": [{"id": "i1", "name_all": "a.zip"},
                               {"id": "i2", "name_all": "b.zip"}]},
            {"zt": 1, "text": [{"id": "i3", "name_all": "c.zip"}]},
            {"zt": 2, "text": []},
        ]
        with patch.object(share, "_load_params", return_value=params), \
                patch.object(share, "_post_json", side_effect=responses):
            files = share.list_files()
        self.assertEqual([f["name"] for f in files], ["a.zip", "b.zip", "c.zip"])


class RateLimitPaginationTest(unittest.TestCase):
    def test_page_two_refresh_message_retries_same_page(self):
        share = LanzouShare("https://example.lanzoul.com/b123", retries=1,
                            sleep=lambda _s: None)
        params = {"fid": 1, "uid": 2, "puid": "x", "t": "t", "k": "k"}
        responses = [
            {"zt": 1, "text": [{"id": "i1", "name_all": "a.zip"}]},
            {"zt": 4, "info": "请刷新，重试0", "text": 0},
            {"zt": 1, "text": [{"id": "i2", "name_all": "b.zip"}]},
            {"zt": 2, "info": "没有文件", "text": "没有文件"},
        ]
        with patch.object(share, "_load_params", return_value=params), \
                patch.object(share, "_post_json", side_effect=responses):
            files = share.list_files()
        self.assertEqual([f["name"] for f in files], ["a.zip", "b.zip"])


class StaleTokenRetryTest(unittest.TestCase):
    def test_list_files_refreshes_token_on_json_refresh_message(self):
        share = LanzouShare("https://example.lanzoul.com/b123", retries=1,
                            sleep=lambda _s: None)
        params = {"fid": 1, "uid": 2, "puid": "x", "t": "t", "k": "k"}
        responses = [
            {"zt": 0, "info": "请刷新"},
            {"zt": 1, "text": [{"id": "i1", "name_all": "a.zip",
                                "size": "1.0 M"}]},
            {"zt": 2, "text": []},
        ]
        with patch.object(share, "_load_params", return_value=params), \
                patch.object(share, "_post_json", side_effect=responses):
            files = share.list_files()
        self.assertEqual([f["name"] for f in files], ["a.zip"])
        self.assertEqual(files[0]["size_bytes"], 1048576)
