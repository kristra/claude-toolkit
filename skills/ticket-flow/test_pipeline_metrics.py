#!/usr/bin/env python3
"""Tests for pipeline-metrics.py. Run: python3 test_pipeline_metrics.py"""
import importlib.util
import json
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "pm", os.path.join(HERE, "pipeline-metrics.py"))
pm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pm)


def pr(n, title, state="merged", created="2026-01-05T00:00:00Z",
       closed="2026-01-05T01:00:00Z", tickets=(), mentions=()):
    return {"repo": "o/r", "n": n, "title": title, "state": state,
            "created": created, "closed": closed, "tickets": list(tickets),
            "mentions": list(mentions)}


class Redact(unittest.TestCase):
    def test_secrets_go(self):
        for s in ("ghp_" + "a1" * 12, "root@10.0.0.1 / hunter2",
                  "password is hunter2", "pin: 4411", "Ab1" * 12):
            out = pm.redact("x " + s)
            self.assertIn("[", out)
            for leak in ("hunter2", "4411", "a1a1a1", "Ab1Ab1"):
                self.assertNotIn(leak, out)

    def test_plain_text_stays(self):
        self.assertEqual(pm.redact("continue 3668 please"), "continue 3668 please")


class Tickets(unittest.TestCase):
    def test_last_named_wins_and_first_covers_the_start(self):
        ev = [("2", "1000"), ("5", "2000")]
        self.assertEqual([pm.ticket_at(ev, t) for t in "1369"],
                         ["1000", "1000", "2000", "2000"])
        self.assertIsNone(pm.ticket_at([], "1"))

    def test_resume_only_at_the_start(self):
        self.assertTrue(pm.is_resume({"before": "", "text": "continue 3668"}))
        self.assertFalse(pm.is_resume({"before": "x", "text": "continue 3668"}))
        self.assertFalse(pm.is_resume({"before": "", "text": "fix 3668"}))


class Finish(unittest.TestCase):
    def test_rules(self):
        done = {"done_at": ["2026-01-05T08:00:00Z", "2026-01-08T08:00:00Z"]}
        self.assertEqual(pm.finished_at(done, []), done["done_at"][0])
        slip = {**done, "reopened_at": ["2026-01-05T08:00:30Z"]}
        self.assertEqual(pm.finished_at(slip, []), done["done_at"][1])
        self.assertIsNone(pm.finished_at(done, [pr(1, "x", "open")]))
        self.assertIsNone(pm.finished_at({"column": "In Progress"}, [pr(1, "x")]))
        self.assertEqual(pm.finished_at({"column": "Dev Testing"}, [pr(1, "x")]),
                         "2026-01-05T01:00:00Z")


class Escapes(unittest.TestCase):
    def run_it(self, p, cards=None):
        own = pr(7, "feat: x", tickets=["1000"])
        return pm.escapes("1000", "2026-01-06T00:00:00Z", {}, [own],
                          [own, p], cards or {})

    def test_counts(self):
        late = dict(created="2026-01-09T00:00:00Z")
        self.assertTrue(self.run_it(pr(8, "fix: y", tickets=["1000"], **late)))
        self.assertTrue(self.run_it(pr(8, "fix: y", mentions=["7"], **late)))
        self.assertFalse(self.run_it(pr(8, "feat: y", tickets=["1000"], **late)))
        self.assertFalse(self.run_it(pr(8, "fix: y", tickets=["1000"],
                                        created="2026-02-09T00:00:00Z")))

    def test_card_link_counts_only_for_later_cards(self):
        p = pr(8, "fix: y", tickets=["2000"], created="2026-01-09T00:00:00Z")
        card = lambda c: {"2000": {"mentions": ["1000"], "created": c}}
        self.assertTrue(self.run_it(p, card("2026-01-08T00:00:00Z")))
        self.assertFalse(self.run_it(p, card("2026-01-01T00:00:00Z")))


class Parse(unittest.TestCase):
    def test_transcript(self):
        usage = {"input_tokens": 10, "output_tokens": 2,
                 "cache_read_input_tokens": 100, "cache_creation_input_tokens": 8,
                 "cache_creation": {"ephemeral_1h_input_tokens": 4}}
        a = {"type": "assistant", "timestamp": "2", "message": {
            "id": "m1", "model": "x", "usage": usage,
            "content": [{"type": "text", "text": "Merge it?"}]}}
        rows = [{"type": "user", "uuid": "u1", "timestamp": "1",
                 "message": {"content": "let's work on fizzy 1234"}},
                a, a,  # the same reply is written once per content block
                {"type": "user", "uuid": "u2", "timestamp": "3", "message": {
                    "content": "<task-notification>x</task-notification>"}},
                {"type": "user", "uuid": "u3", "timestamp": "4",
                 "message": {"content": "merged"}}]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            with open(p, "w") as f:
                f.write("\n".join(json.dumps(r, separators=(",", ":"))
                                  for r in rows))
            got = pm.parse(p)
        self.assertEqual([m["text"] for m in got["msgs"]],
                         ["let's work on fizzy 1234", "merged"])
        self.assertEqual(got["msgs"][1]["before"], "Merge it?")
        self.assertEqual(got["tickets"], [("1", "1234")])
        # 10 + 100*0.1 + 4*2 + 4*1.25 + 2*5
        self.assertEqual([v[2] for v in got["usage"].values()], [43])


if __name__ == "__main__":
    unittest.main()
