"""离线业务回归。独立进程运行 python -X utf8 tests/reliability.py。"""
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in (
    "core/meeting", "core/oversight", "core/metrics", "core", "app", "tools"
)]
TEMP = tempfile.TemporaryDirectory()
os.environ["OCGOV_DATA"] = TEMP.name

import ask
import directives
import govdata
import govdata_pull
import lawbook
import lawindex
import ledger
import oversight as ov
import rag
import store
import workbench


def tearDownModule():
    lawindex._close_read_conn()
    for key in list(rag._READ_CONNS):
        rag._close_index(key)
    TEMP.cleanup()


class Reliability(unittest.TestCase):
    def setUp(self):
        store.write("oversight-state", {"items": []})
        ov._load_or_seed()
        store.write(ledger.FILE, ledger._empty())
        store.write(directives.FILE, directives._empty())
        self.task = dict(title="排查积水点", standard="提交排查清单一份",
                         assignee=directives.units()[0],
                         deadline=(ov.today() + timedelta(days=20)).isoformat())

    def meeting(self, count=1):
        mid = ledger.create("排查", "记录")["id"]
        ledger.save_parse(mid, {"items": [dict(self.task, verify={"status": "ok"}) for _ in range(count)]})
        return mid

    def test_unreadable_and_empty(self):
        self.assertEqual(ov._ITEMS, {})
        for file, action in [(ov.STORE, ov._load_or_seed),
                             (store.path_of(ledger.FILE), lambda: ledger.create("甲", "记录"))]:
            file.write_bytes(b"{")
            with self.assertRaises(json.JSONDecodeError):
                action()
            self.assertEqual(file.read_bytes(), b"{")

    def test_reject_partial_and_retry(self):
        mid = self.meeting(2)
        create = ov.create_item
        with patch.object(ov, "create_item", side_effect=lambda **kw:
                          create(**kw) if not getattr(ov._BATCH, "items") else {"ok": False}):
            self.assertFalse(ledger.commit(mid, ["MI-01", "MI-02"])["ok"])
        self.assertFalse(ov._ITEMS)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: ledger.commit(mid, ["MI-01", "MI-02", "MI-01"]), range(2)))
        self.assertEqual(sorted(len(r["created"]) for r in results), [0, 2])
        self.assertEqual(len(ov._ITEMS), 2)
        ledger.delete(mid)
        self.assertNotEqual(self.meeting(), mid)

    def test_failed_publication_and_recovery(self):
        mid = self.meeting()
        original = store.write

        def fail(name, doc):
            if name == ledger.FILE:
                raise OSError("父文件写入失败")
            original(name, doc)

        with patch.object(store, "write", side_effect=fail), self.assertRaises(OSError):
            ledger.commit(mid, ["MI-01"])
        self.assertFalse(ov._ITEMS)
        self.assertEqual(store.read("oversight-state")["items"], [])
        with patch.object(ov, "_save", side_effect=OSError()), self.assertRaises(OSError):
            ov.create_item(**self.task)
        self.assertFalse(ov._ITEMS)
        ov.create_item(**self.task)
        store.write(ov._JOURNAL, dict(parent=ledger.FILE, tx="interrupted", before={"items": []}))
        ov._load_or_seed()
        self.assertFalse(ov._ITEMS)
        self.assertFalse(store.path_of(ov._JOURNAL).exists())

    def test_directive_duplicate_and_scan(self):
        barrier = threading.Barrier(2)

        def allow(_):
            barrier.wait(5)
            return True, ""

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: directives.issue("排查", [self.task], person="test",
                                                                can_fn=allow), range(2)))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(len(ov._ITEMS), 1)
        with patch.object(directives, "_cfg", wraps=directives._cfg) as read:
            self.assertEqual(directives.scan({"is_citywide": True})["touched"], 1)
            self.assertEqual(read.call_count, 1)

    def test_upload(self):
        kb = rag.create_base("并发上传")["id"]
        barrier = threading.Barrier(2)

        def embed(_):
            barrier.wait(5)
            return None

        with patch.object(rag, "_embed", embed), ThreadPoolExecutor(2) as pool:
            docs = list(pool.map(lambda n: rag.upload_document(kb, f"{n}.txt", b"test content"), range(2)))
        self.assertEqual({d["id"] for d in docs}, {d["id"] for d in rag.list_documents(kb)})
        self.assertEqual(len(rag._all_chunks(kb)), 2)
        with patch.object(rag, "_embed", return_value=None), patch.object(rag, "_bump", side_effect=OSError()):
            with self.assertRaises(OSError):
                rag.upload_document(kb, "failed.txt", b"content")
        self.assertEqual(len(rag._all_chunks(kb)), 2)
        self.assertEqual(len(list((rag.FILES_DIR / kb).iterdir())), 2)

    def test_snapshot(self):
        with patch.object(govdata, "SNAP_DIR", Path(TEMP.name) / "snap"):
            good = govdata.refresh("ent", 2026, fetcher=govdata_pull._demo_fetcher, write=True)
            self.assertTrue(good["ok"])
            bad = govdata.refresh("ent", 2026, fetcher=lambda *_: [], write=True)
            self.assertFalse(bad["ok"])
            self.assertEqual(govdata.latest_snapshot("ent")["file"], good["file"])
            old = {"ENT_OUTPUT": {"2025-01": {"value": 1}}}
            govdata._write_snapshot(dict(good, year=2025, metrics=old))
            with patch.object(govdata, "enabled", return_value=True):
                periods = govdata.periods_of("ENT_OUTPUT")
                self.assertIn("2025-01", periods)
                self.assertIn("2026-01", periods)
            self.assertEqual(govdata.latest_snapshot("ent", 2026)["file"], good["file"])

    def test_missing_metric(self):
        missing = {"ok": False, "error": "no_data", "message": "无已接入期次"}
        with patch.object(workbench.md, "query_metric", return_value=missing):
            self.assertEqual(workbench.metric_detail("GY_OUTPUT"), missing)
        self.assertIsNone(workbench.metric_detail("UNKNOWN"))

    def test_trend(self):
        self.assertEqual(ask.parse_period("12月", date(2026, 1, 5))["period"], "2025-12")
        today = date(2026, 12, 16)
        self.assertEqual(ask.parse_period("去年3月", today)["period"], "2025-03")
        self.assertEqual(ask.parse_period("上半年", today)["period"], "2026-06")
        reply = ask.ask("走势", today=today, rules_only=True, codes=["FAI_PROGRESS"],
                        period="2026-05", want="trend")
        self.assertEqual(reply["series"][-1]["period"], "2026-05")

    def test_law_snapshot(self):
        book = dict(id="A", articles=[dict(no=1, text="one")])
        store.write(lawbook.FILE, {"books": [book]})
        with patch.object(lawindex.embedding, "embedding_available", return_value=True), \
                patch.object(lawindex.embedding, "embed", side_effect=lambda ts: [[1., 0.] for _ in ts]):
            self.assertEqual(lawindex.sync()["articles"], 1)
            snapshot = lawindex._load()
            self.assertEqual(lawindex.sync(books=[])["articles"], 1)
            store.path_of(lawbook.FILE).unlink()
            with self.assertRaises(ValueError):
                lawindex.sync()
            self.assertEqual(len(lawindex._load()["rows"]), 1)
            store.write(lawbook.FILE, {"books": []})
            self.assertEqual(lawindex.sync()["articles"], 0)
            self.assertEqual(len(snapshot["rows"]), 1)
            self.assertEqual(len(lawindex._load()["rows"]), 0)


if __name__ == "__main__":
    unittest.main()
