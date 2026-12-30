import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import helpers

ROOT = helpers.fixture("claude")


class ClaudeParser(unittest.TestCase):
    def setUp(self):
        self.m = helpers.load()

    def test_parse_main_session(self):
        rows = {r["uid"]: r for r in self.m.parse_claude_file(
            os.path.join(ROOT, "projects", "-home-demo-alpha", "sess-1.jsonl"))}
        self.assertEqual(sorted(rows), ["msg_A:req_A", "msg_B:req_B", "msg_C:req_C"])
        a = rows["msg_A:req_A"]
        self.assertEqual(a["output"], 377)          # 半截紀錄被完整版取代
        self.assertEqual(a["reasoning"], 120)
        self.assertEqual(a["cache_write_1h"], 200)
        self.assertEqual(a["cache_read"], 1000)
        self.assertEqual(a["project"], "/home/demo/alpha")
        self.assertEqual(a["subagent"], 0)
        self.assertEqual(rows["msg_B:req_B"]["model"], "claude-opus-5-5")   # 去掉 [1m]
        self.assertEqual(rows["msg_B:req_B"]["cache_write_5m"], 500)
        self.assertEqual(rows["msg_C:req_C"]["model"], "claude-opus-4-8@fast")

    def test_no_message_text_kept(self):
        rows = self.m.parse_claude_file(os.path.join(ROOT, "projects", "-home-demo-alpha", "sess-1.jsonl"))
        self.assertNotIn("FAKE", json.dumps(rows))

    def test_subagent_file(self):
        rows = self.m.parse_claude_file(os.path.join(
            ROOT, "projects", "-home-demo-alpha", "sess-1", "subagents", "agent-1.jsonl"))
        self.assertTrue(all(r["subagent"] == 1 for r in rows))


class ClaudeSync(unittest.TestCase):
    def setUp(self):
        self.sb = helpers.Sandbox()

    def tearDown(self):
        self.sb.close()

    def test_sync_twice_counts_once(self):
        env = {"CLAUDE_CONFIG_DIR": ROOT}
        r = self.sb.run("--sync", **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude   +4", r.stdout)
        os.utime(os.path.join(ROOT, "projects", "-home-demo-alpha", "sess-1.jsonl"))  # 強迫重讀
        self.sb.run("--sync", **env)
        d = json.loads(self.sb.run("--summary", "--month", "2026-09", "--json", **env).stdout)
        claude = d["sources"][0]
        self.assertEqual(claude["totals"]["requests"], 4)
        self.assertEqual(claude["totals"]["output"], 377 + 50 + 20 + 40)
        # msg_A: 3*4 + 1000*0.2 + 200*8 + 377*20 = 9352 / 1e6
        opus = [x for x in claude["models"] if x["model"] == "claude-opus-5-5"][0]
        self.assertAlmostEqual(opus["cost_usd"], (9352 + 10 * 4 + 500 * 5 + 50 * 20) / 1e6)


class Incremental(unittest.TestCase):
    def test_only_new_lines_are_read(self):
        import shutil
        m = helpers.load()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        src = os.path.join(ROOT, "projects", "-home-demo-alpha", "sess-1.jsonl")
        path = os.path.join(d, "s.jsonl")
        with open(src, "rb") as f:
            lines = f.read().splitlines(True)
        with open(path, "wb") as f:
            f.write(b"".join(lines[:2]))               # 只有半截的 msg_A
        cur = {"offset": 0, "state": None}
        first = m.parse_claude_file(path, cur)
        self.assertEqual([r["output"] for r in first], [8])
        with open(path, "ab") as f:
            f.write(b"".join(lines[2:]))
        rest = {r["uid"]: r for r in m.parse_claude_file(path, cur)}
        self.assertEqual(rest["msg_A:req_A"]["output"], 377)     # 完整版在後面讀到，帳本會用它覆蓋
        self.assertEqual(len(rest), 3)
        db = m.open_ledger(":memory:")
        m.add_usage(db, first)
        m.add_usage(db, rest.values())
        self.assertEqual(db.execute("SELECT SUM(output) FROM usage").fetchone()[0], 377 + 50 + 20)
        db.close()


class ClaudeStreaming(unittest.TestCase):
    def setUp(self):
        self.m = helpers.load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "projects" / "session.jsonl"
        self.path.parent.mkdir()
        roots = mock.patch.object(self.m, "claude_roots", return_value=[str(self.path.parent)])
        roots.start()
        self.addCleanup(roots.stop)

    def ledger(self):
        db = self.m.open_ledger(":memory:")
        self.addCleanup(db.close)
        return db

    def snapshot(self, uuid, output, cache_read, request="req_A"):
        return json.dumps({
            "type": "assistant", "timestamp": "2026-09-10T01:00:05Z",
            "sessionId": "sess-1", "uuid": uuid, "requestId": request,
            "message": {"id": "msg_A", "model": "claude-opus-5-5", "usage": {
                "input_tokens": 3, "output_tokens": output, "cache_read_input_tokens": cache_read,
            }},
        }) + "\n"

    def assert_usage(self, db, requests, output, cache_read, cost):
        prices = {"claude-opus-5-5": {
            "input": 1, "output": 5, "cache_read": 0.1, "cache_write_5m": 1, "cache_write_1h": 1,
        }}
        claude, = self.m.summary(db, 0, 2_000_000_000, prices=prices, plan_table={})["sources"]
        self.assertEqual(tuple(claude["totals"][k] for k in ("requests", "output", "cache_read")),
                         (requests, output, cache_read))
        self.assertAlmostEqual(claude["cost_usd"], cost)

    def test_fresh_and_incremental_import_choose_the_same_snapshot(self):
        for early, final, output, cache_read, cost in (
            (self.snapshot("u-A1", 8, 0), self.snapshot("u-A2", 8, 1000), 8, 1000, 143e-6),
            (self.snapshot("u-A1", 8, 30000), self.snapshot("u-A2", 377, 0), 377, 0, 1888e-6),
        ):
            with self.subTest(output=output):
                staged, fresh = self.ledger(), self.ledger()
                self.path.write_text(early, encoding="utf-8")
                self.assertEqual(self.m.sync_claude(staged), 1)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(final)
                self.assertEqual(self.m.sync_claude(staged), 1)
                self.assertEqual(self.m.sync_claude(fresh), 1)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(early + final)
                for db in (staged, fresh):
                    self.assertEqual(self.m.sync_claude(db), 0)
                    self.assert_usage(db, 1, output, cache_read, cost)
                    self.assertEqual(db.execute("SELECT uid FROM usage").fetchone()[0], "msg_A:req_A")

    def test_device_export_updates_existing_uid_and_keeps_distinct_requests(self):
        partial, complete = self.ledger(), self.ledger()
        early = self.snapshot("u-A1", 8, 30000)
        self.path.write_text(early, encoding="utf-8")
        self.assertEqual(self.m.sync_claude(partial), 1)
        complete_log = self.snapshot("u-A2", 377, 0) + self.snapshot("u-B1", 8, 30000, "req_B")
        self.path.write_text(complete_log, encoding="utf-8")
        self.assertEqual(self.m.sync_claude(complete), 2)

        with mock.patch.object(self.m, "device_settings", return_value={"name": "fixture"}):
            old_head, old_rows = self.m.parse_export(self.m.export_usage(partial)[0])
            new_head, new_rows = self.m.parse_export(self.m.export_usage(complete)[0])
            self.assertEqual(self.m.merge_export(partial, new_head, new_rows, "folder"), 2)
            self.assertEqual(self.m.merge_export(partial, new_head, new_rows, "ssh"), 0)
            self.assertEqual(self.m.merge_export(complete, old_head, old_rows, "folder"), 0)

        for db in (partial, complete):
            self.assert_usage(db, 2, 385, 30000, 4931e-6)
            self.assertEqual([r[0] for r in db.execute("SELECT uid FROM usage ORDER BY uid")],
                             ["msg_A:req_A", "msg_A:req_B"])

    def test_shared_export_refreshes_when_output_grows_at_equal_total(self):
        sender, receiver = self.ledger(), self.ledger()
        folder = str(self.path.parent.parent / "shared")
        t = 1790000000
        self.path.write_text(self.snapshot("u-A1", 8, 369), encoding="utf-8")
        with mock.patch.object(self.m, "device_settings", return_value={"name": "fixture"}):
            self.assertEqual(self.m.sync_claude(sender), 1)
            self.assertEqual(self.m.write_device_files(sender, folder, t=t), 1)
            export = os.path.join(folder, self.m.local_device(sender)[0] + ".jsonl")
            os.utime(export, (t, t))
            self.assertEqual(self.m.read_device_folder(receiver, folder), 1)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(self.snapshot("u-A2", 377, 0))
            self.assertEqual(self.m.sync_claude(sender), 1)
            self.assertEqual(self.m.write_device_files(sender, folder, t=t + 130), 1)
            self.assertEqual(self.m.read_device_folder(receiver, folder), 1)
            self.assertEqual(self.m.read_device_folder(receiver, folder), 0)
        self.assert_usage(receiver, 1, 377, 0, 1888e-6)


if __name__ == "__main__":
    unittest.main()
