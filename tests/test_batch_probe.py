# -*- coding: utf-8 -*-
"""Offline tests for batch health checks / auto-disable (no network)."""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "app", "TVBox"))
from tvbox_core.store import Store
from tvbox_core import live
from tvbox_core.engine import Engine


def _mk_store(tmp, lives):
    store = Store(tmp)
    store.save_lives(lives)
    return store


class TestLiveBatchProbe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tvbox-liveprobe-")
        self.old = live.get_live_source
        self.lives = [
            {"name": "good-a", "url": "http://a.example/live.txt"},
            {"name": "bad-a", "url": "http://bad.example/live.txt"},
            {"name": "good-b", "url": "http://b.example/live.txt"},
            {"name": "bad-b", "url": "http://bad2.example/live.txt"},
        ]
        self.store = _mk_store(self.tmp, self.lives)

    def tearDown(self):
        live.get_live_source = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_probe_disables_only_failed_and_can_restore(self):
        def fake(store, idx, force=False, timeout=14.0):
            if idx in (0, 2):
                return {"ok": True, "channels": [{"id": "c1"}], "groups": [{"name": "g"}]}
            return {"ok": False, "error": "timeout", "channels": [], "groups": []}
        live.get_live_source = fake
        out = live.probe_all_lives(self.store, timeout=1.0, workers=2)
        self.assertTrue(out["ok"])
        self.assertEqual(out["good_count"], 2)
        self.assertEqual(out["total"], 4)
        self.assertEqual(sorted(x["idx"] for x in out["auto_disabled"]), [1, 3])
        cur = self.store.lives()
        self.assertEqual([bool(x.get("disabled")) for x in cur], [False, True, False, True])
        self.assertEqual(live.disabled_count(self.store), 2)
        self.assertEqual([x["idx"] for x in live.list_lives(self.store)], [0, 2])
        self.assertEqual(len(live.list_lives(self.store, include_disabled=True)), 4)
        restored = live.enable_disabled_lives(self.store)
        self.assertEqual(restored["restored"], 2)
        self.assertEqual(len(live.list_lives(self.store)), 4)

    def test_all_failed_keeps_everything_enabled(self):
        live.get_live_source = lambda store, idx, force=False, timeout=14.0: {
            "ok": False, "error": "offline", "channels": [], "groups": []}
        out = live.probe_all_lives(self.store, timeout=1.0, workers=2)
        self.assertTrue(out["all_failed"])
        self.assertEqual(out["auto_disabled"], [])
        self.assertEqual(live.disabled_count(self.store), 0)
        self.assertEqual(len(live.list_lives(self.store)), 4)

    def test_disk_cache_returns_immediately_without_network(self):
        live.get_live_source = self.old
        live.clear_cache()
        url = self.lives[0]["url"]
        data = {"ok": True, "channels": [{"id": "c1"}], "groups": []}
        live._disk_put(self.store, 0, url, data)
        old_get = live.http.get
        def boom(*a, **k):
            raise RuntimeError("network must not be used when disk cache is fresh")
        live.http.get = boom
        try:
            got = live.get_live_source(self.store, 0, force=False)
            self.assertTrue(got["ok"])
            self.assertEqual(got["channels"][0]["id"], "c1")
        finally:
            live.http.get = old_get


class TestEngineBatchProbe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tvbox-engprobe-")
        self.store = Store(self.tmp)
        self.srcs = {
            "s1": {"id": "s1", "name": "good-1", "mode": "maccms", "enabled": True,
                   "supported": True, "api": "http://a.example/api.php/provide/vod/"},
            "s2": {"id": "s2", "name": "bad-1", "mode": "maccms", "enabled": True,
                   "supported": True, "api": "http://bad.example/api.php/provide/vod/"},
            "s3": {"id": "s3", "name": "good-2", "mode": "maccms", "enabled": True,
                   "supported": True, "api": "http://b.example/api.php/provide/vod/"},
        }
        self.store.save_sources(list(self.srcs.values()))
        self.engine = Engine(self.store)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_probe_disables_failed_when_some_succeed(self):
        def classes(s, force=False):
            if s["id"] == "s2":
                return {"ok": False, "error": "HTTP timeout"}
            return {"ok": True, "classes": [{"id": 1}], "elapsed": 0.2}
        self.engine.classes = classes
        out = self.engine.probe_all(force=True)
        self.assertEqual(out["good_count"], 2)
        self.assertEqual(out["total"], 3)
        self.assertEqual([x["sid"] for x in out["auto_disabled"]], ["s2"])
        enabled = {s["id"]: s["enabled"] for s in self.store.sources()}
        self.assertEqual(enabled, {"s1": True, "s2": False, "s3": True})

    def test_all_failed_keeps_sources_enabled(self):
        self.engine.classes = lambda s, force=False: {"ok": False, "error": "offline"}
        out = self.engine.probe_all(force=True)
        self.assertTrue(out["all_failed"])
        self.assertEqual(out["auto_disabled"], [])
        self.assertTrue(all(s["enabled"] for s in self.store.sources()))

    def test_incomplete_timed_out_sources_are_not_disabled(self):
        # Simulate only s1 finishing before the batch deadline; s2/s3 missing
        self.engine._parallel = lambda jobs, deadline, workers: {
            "s1": (True, {"ok": True, "classes": [{"id": 1}], "elapsed": 0.2})}
        out = self.engine.probe_all(force=True)
        self.assertEqual(out["good_count"], 1)
        self.assertEqual(out["incomplete_count"], 2)
        self.assertEqual(out["auto_disabled"], [])
        self.assertTrue(all(s["enabled"] for s in self.store.sources()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
