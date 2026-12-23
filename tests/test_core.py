# -*- coding: utf-8 -*-
"""Offline unit tests for the TVBox Flip core.  Run from the repo root:
    python tests/test_core.py
"""
import base64
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "src", "app", "TVBox")
sys.path.insert(0, APP)

from tvbox_core import maccms, config_parser as cp
from tvbox_core.http import api_url, clean_base
from tvbox_core.store import Store
from tvbox_core.importer import import_subscription
from tvbox_core.server import ApiContext, ApiServer


class TestTextAndUrls(unittest.TestCase):
    def test_api_url_keeps_existing_query_and_replaces_control(self):
        u = api_url("https://a.example/api.php/provide/vod?ac=list&foo=1",
                    {"ac": "detail", "pg": 2, "t": 7})
        self.assertIn("ac=detail", u)
        self.assertIn("pg=2", u)
        self.assertIn("t=7", u)
        self.assertIn("foo=1", u)
        self.assertNotIn("ac=list", u)

    def test_clean_base(self):
        self.assertEqual(clean_base("https://api.example.com/api.php/provide/vod?ac=list"),
                         "https://api.example.com/api.php/provide/vod")

    def test_play_lines(self):
        lines = maccms.parse_play_lines(
            "m3u8$$$yun",
            "第01集$https://a/1.m3u8#第02集$https://a/2.m3u8$$$正片$https://a/x.mp4")
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["name"], "m3u8")
        self.assertEqual(len(lines[0]["episodes"]), 2)
        self.assertEqual(lines[0]["episodes"][1]["name"], "第02集")
        self.assertEqual(lines[1]["episodes"][0]["url"], "https://a/x.mp4")

    def test_play_lines_drop_non_http(self):
        lines = maccms.parse_play_lines("s", "第1集$javascript:alert(1)#第2集$https://a/2.m3u8")
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(lines[0]["episodes"]), 1)
        self.assertEqual(lines[0]["episodes"][0]["name"], "第2集" if False else "第2集")

    def test_load_json_comments(self):
        j = maccms.load_json('{/* hi */ "a": 1, // x\n "b": [1,2,], }')
        self.assertEqual(j["a"], 1)
        self.assertEqual(len(j["b"]), 2)

    def test_norm_vod(self):
        raw = {"vod_id": 12, "vod_name": " 测试剧 ", "vod_pic": "https://i/p.jpg",
               "vod_play_from": "a", "vod_play_url": "第1集$https://a/1.m3u8"}
        v = maccms.norm_vod(raw, "s1", "源", with_lines=True)
        self.assertEqual(v["id"], "12")
        self.assertEqual(v["name"], "测试剧")
        self.assertEqual(v["lines"][0]["episodes"][0]["url"], "https://a/1.m3u8")

    def test_xml_parse(self):
        xml = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="5.1"><list page="1" pagecount="2" pagesize="20" recordcount="30">
        <video><id>55</id><name><![CDATA[测试剧]]></name><pic>https://i/a.jpg</pic>
        <type>国产剧</type><note>更新至2集</note><year>2026</year><area>大陆</area>
        <dl><dd flag="m3u8"><![CDATA[第1集$https://a/1.m3u8#第2集$https://a/2.m3u8]]></dd></dl>
        <des>简介</des></video></list><class><ty id="1" pid="0">电影</ty></class></rss>"""
        doc = maccms.parse_xml(xml)
        self.assertEqual(doc["pagecount"], 2)
        self.assertEqual(doc["class"][0]["type_name"], "电影")
        v = maccms.norm_vod(doc["list"][0], "s", with_lines=True)
        self.assertEqual(v["lines"][0]["name"], "m3u8")
        self.assertEqual(len(v["lines"][0]["episodes"]), 2)


    def test_ascii_url_and_gh_mirror(self):
        from tvbox_core.http import _ascii_url, _gh_mirror
        self.assertIn("xn--", _ascii_url("http://例子.example/tv"))
        self.assertIn("%E5%A4%9A%E4%BB%93", _ascii_url("https://e.example/多仓.json"))
        self.assertEqual(_gh_mirror("https://raw.githubusercontent.com/a/b/main/tvbox.json"),
                         "https://cdn.jsdelivr.net/gh/a/b@main/tvbox.json")

    def test_load_json_escaped_quotes_and_raw_newline(self):
        j = maccms.load_json('{"a":"say \\"hi\\"","b":"优\n酷",}')
        self.assertEqual(j["a"], 'say "hi"')
        self.assertEqual(j["b"], "优 酷")


class TestTVBoxConfig(unittest.TestCase):
    def test_base64_tagged_config(self):
        raw = json.dumps({"sites": [{"name": "X", "api": "https://e/api.php/provide/vod", "type": 1}]},
                         ensure_ascii=False)
        enc = "AbCd1234**" + base64.b64encode(raw.encode()).decode()
        out = cp.decode_config_text(enc)
        self.assertIn('"sites"', out)

    def test_classify(self):
        a = cp.classify_site({"name": "示例A", "type": 1,
                              "api": "https://api.example.com/api.php/provide/vod?ac=list"},
                             "https://cfg/base.json")
        self.assertEqual(a["mode"], "maccms")
        self.assertEqual(a["format"], "json")
        self.assertTrue(a["supported"])
        self.assertNotIn("ac=list", a["api"])
        b = cp.classify_site({"name": "示例B", "type": 0,
                              "api": "https://xml.example.com/api.php/provide/vod/at/xml/"}, "")
        self.assertEqual(b["format"], "xml")
        j = cp.classify_site({"name": "JS源", "type": 3, "api": "./lib/drpy2.min.js",
                              "ext": "./js/a.js"}, "http://cfg.example/tvbox.json")
        self.assertEqual(j["mode"], "spider_js")
        self.assertFalse(j["enabled"])
        self.assertIn("http://cfg.example/lib/drpy2.min.js", j["api"])
        csp = cp.classify_site({"name": "Java源", "type": 3, "api": "csp_DouDou"}, "")
        self.assertEqual(csp["mode"], "spider_java")

    def test_multi_repo(self):
        text = json.dumps({"urls": [{"name": "A", "url": "a.json"},
                                    {"name": "B", "url": "https://b/tvbox.json"}]})
        p = cp.parse_payload(text, "https://mirror.example/repo.json")
        self.assertEqual(p["kind"], "multi")
        self.assertEqual(p["urls"][0]["url"], "https://mirror.example/a.json")
        self.assertEqual(p["urls"][1]["url"], "https://b/tvbox.json")


class TestImporterAndServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tvbox_test_")
        os.makedirs(os.path.join(self.tmp, "assets"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp, "web"), exist_ok=True)
        # No real source records are shipped.  Build a tiny fake seed so the
        # bootstrap test still exercises the seeded-source path offline.
        fake = {"sources": [
            {"id": "t%d" % i, "name": "示例源%d" % i, "mode": "maccms",
             "api": "https://src%d.example/api.php/provide/vod/" % i,
             "enabled": True, "supported": True, "builtin": True}
            for i in range(1, 6)]}
        fake["sources"].append(
            {"id": "t_dup", "name": "示例重复源", "mode": "maccms",
             "api": "https://www.dup.example/api.php/provide/vod/",
             "enabled": True, "supported": True, "builtin": True})
        with open(os.path.join(self.tmp, "assets", "sources_seed.json"), "w",
                  encoding="utf-8") as f:
            json.dump(fake, f, ensure_ascii=False)
        self.store = Store(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_importer_fake_multi(self):
        root = "https://mirror.example/tvbox.json"
        child = "https://mirror.example/child.json"
        docs = {
            root: json.dumps({"urls": [{"name": "子仓", "url": "child.json"}]}),
            child: json.dumps({"sites": [
                {"name": "测试源", "type": 1, "api": "https://m.test/api.php/provide/vod/"},
                {"name": "JS源", "type": 3, "api": "./lib/drpy2.min.js", "ext": "./js/a.js"},
                {"name": "重复源", "type": 1, "api": "https://www.dup.example/api.php/provide/vod/?ac=list"}
            ]}),
        }

        def fetch(u, timeout, key):
            return {"text": docs[u]}

        r = import_subscription(self.store, root, fetcher=fetch)
        self.assertEqual(r["total_sites"], 3)
        self.assertEqual(r["supported"], 2)
        self.assertEqual(r["unsupported"], 1)
        self.assertEqual(r["duplicates"], 1)
        names = [s["name"] for s in self.store.sources()]
        self.assertIn("测试源", names)
        self.assertIn("JS源", names)
        js = [s for s in self.store.sources() if s["name"] == "JS源"][0]
        self.assertFalse(js["enabled"])
        self.assertFalse(js["supported"])
        self.assertEqual(js["mode"], "spider_js")
        # subscription persisted
        self.assertEqual(len(self.store.subscriptions()), 1)
        # imported source can be enabled and resolved afterwards
        self.assertTrue(any(s.get("sub_id") for s in self.store.sources()))

    def test_api_bootstrap(self):
        ctx = ApiContext(self.tmp, port=0)
        srv = ApiServer(ctx, port=0)
        try:
            base = "http://127.0.0.1:%d" % srv.port
            j = json.loads(urlopen(base + "/api/bootstrap", timeout=10).read().decode())
            self.assertTrue(j["ok"])
            self.assertGreaterEqual(j["active_count"], 5)
            self.assertIn("sources", j)
            h = json.loads(urlopen(base + "/api/health", timeout=10).read().decode())
            self.assertEqual(h["app"], "tvbox-flip")
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
