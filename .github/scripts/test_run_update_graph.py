"""Tests for run_update_graph.py: the server's answers are scripted.

Run: python3 -m unittest discover -s .github/scripts -p 'test_*.py'
"""

from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stdout
import unittest.mock as mock

import run_update_graph as rug

PAYLOAD = {"graph_id": "docs_benchmark", "head_sha": "h", "files": {}}
OK = {"success": True, "promoted_graph": "docs_v2", "added_count": 1}


def resp(status, body=None, text=""):
    return rug.HttpResult(status, body, text)


class RunTests(unittest.TestCase):
    def setUp(self):
        env = {"BEFORE_SHA": "b", "HEAD_SHA": "h", "GRAPHRAG_UI_URL": "http://x",
               "UPDATE_GRAPH_TOKEN": "t"}
        for p in (mock.patch.dict(os.environ, env),
                  mock.patch.object(rug, "choose_base", return_value="b"),
                  mock.patch.object(rug, "build_payload", return_value=PAYLOAD),
                  mock.patch.object(rug.time, "sleep"),
                  mock.patch.object(rug, "POLL_SECONDS", 0),
                  mock.patch.object(rug, "BUSY_RETRY_SECONDS", 0)):
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, *answers):
        calls = []

        def fake(method, path, payload=None):
            calls.append((method, path, payload))
            return answers[len(calls) - 1]

        out = io.StringIO()
        with mock.patch.object(rug, "_request", side_effect=fake), redirect_stdout(out):
            code = rug.main()
        return code, calls, out.getvalue()

    def test_starts_without_waiting_and_polls_to_success(self):
        code, calls, out = self.run_with(
            resp(202, {"job_id": "j1"}),
            resp(200, {"status": "running", "phase": "ingesting"}),
            resp(200, {"status": "complete", "phase": "done", "result": OK}),
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls[0], ("POST", "/api/admin/update-graph?wait=false", PAYLOAD))
        self.assertEqual(calls[1][1], "/api/admin/update-graph/jobs/j1")
        self.assertIn("Published docs_v2", out)

    def test_a_status_the_server_does_not_end_with_keeps_polling(self):
        code, _, _ = self.run_with(
            resp(202, {"job_id": "j1"}),
            resp(200, {"status": "queued", "phase": "queued"}),
            resp(200, {"status": "complete", "phase": "done", "result": OK}),
        )
        self.assertEqual(code, 0)

    def test_the_run_stops_at_its_deadline(self):
        # The deadline passes after the job is started, while polling.
        clock = iter([0.0, 1.0, 100.0])
        with mock.patch.object(rug, "TOTAL_SECONDS", 10), \
             mock.patch.object(rug.time, "monotonic", side_effect=lambda: next(clock)):
            code, calls, out = self.run_with(resp(202, {"job_id": "j1"}))
        self.assertEqual(code, 1)
        self.assertIn("deadline", out)

    def test_the_deadline_also_applies_before_posting(self):
        # Base and diff take until past the deadline: nothing may be sent.
        clock = iter([0.0, 100.0])
        with mock.patch.object(rug, "TOTAL_SECONDS", 10), \
             mock.patch.object(rug.time, "monotonic", side_effect=lambda: next(clock)):
            code, calls, out = self.run_with()
        self.assertEqual((code, calls), (1, []))
        self.assertIn("deadline", out)

    def test_a_deadline_during_the_state_read_fails_the_run(self):
        with mock.patch.object(rug, "choose_base",
                               side_effect=rug.DeadlinePassed("deadline passed")):
            code, calls, out = self.run_with()
        self.assertEqual((code, calls), (1, []))

    def test_a_busy_graph_is_not_retried_past_the_deadline(self):
        # Time left to send once, but not to wait out a 60s busy retry.
        with mock.patch.object(rug, "TOTAL_SECONDS", 30), \
             mock.patch.object(rug, "BUSY_RETRY_SECONDS", 60):
            code, calls, _ = self.run_with(resp(409, {"detail": "busy"}))
        self.assertEqual((code, len(calls)), (1, 1))

    def test_a_failed_job_fails_the_run(self):
        code, _, out = self.run_with(
            resp(202, {"job_id": "j1"}),
            resp(200, {"status": "failed", "phase": "copying",
                       "error": "GRAPH.COPY failed, could not fork"}),
        )
        self.assertEqual(code, 1)
        self.assertIn("could not fork", out)

    def test_proxy_errors_while_polling_are_retried(self):
        code, _, _ = self.run_with(
            resp(202, {"job_id": "j1"}),
            resp(502, text="Bad Gateway"),
            resp(0, text="URLError"),
            resp(200, {"status": "complete", "phase": "done", "result": OK}),
        )
        self.assertEqual(code, 0)

    def test_too_many_poll_errors_give_up(self):
        with mock.patch.object(rug, "MAX_POLL_ERRORS", 2):
            code, _, _ = self.run_with(
                resp(202, {"job_id": "j1"}), resp(502), resp(502),
            )
        self.assertEqual(code, 1)

    def test_busy_graph_is_retried_with_a_fresh_diff(self):
        fresh = {**PAYLOAD, "head_sha": "h2"}
        rug.build_payload.side_effect = [PAYLOAD, fresh]
        code, calls, _ = self.run_with(
            resp(409, {"detail": "an update for this graph is already running"}),
            resp(202, {"job_id": "j2"}),
            resp(200, {"status": "complete", "phase": "done", "result": OK}),
        )
        self.assertEqual(code, 0)
        self.assertEqual(rug.choose_base.call_count, 2)  # diff rebuilt after the wait
        self.assertEqual([c[0] for c in calls], ["POST", "POST", "GET"])
        self.assertEqual([c[2] for c in calls[:2]], [PAYLOAD, fresh])  # the rebuilt diff is sent

    def test_a_replayed_publish_answers_200_straight_away(self):
        code, calls, _ = self.run_with(resp(200, {**OK, "replayed": True}))
        self.assertEqual((code, len(calls)), (0, 1))

    def test_an_unpublished_result_fails(self):
        code, _, _ = self.run_with(
            resp(202, {"job_id": "j1"}),
            resp(200, {"status": "complete", "phase": "done",
                       "result": {"success": False}}),
        )
        self.assertEqual(code, 1)

    def test_a_rejected_request_fails_without_retry(self):
        code, calls, _ = self.run_with(resp(400, {"detail": "bad path"}, "bad path"))
        self.assertEqual((code, len(calls)), (1, 1))

    def test_an_unreadable_state_fails_the_run_before_posting(self):
        with mock.patch.object(rug, "choose_base",
                               side_effect=rug.StateUnreadable("HTTP 503")):
            code, calls, out = self.run_with()
        self.assertEqual((code, calls), (1, []))
        self.assertIn("HTTP 503", out)

    def test_no_mdx_change_skips_the_call(self):
        with mock.patch.object(rug, "build_payload", return_value=None):
            code, calls, _ = self.run_with()
        self.assertEqual((code, calls), (0, []))


FAR = float("inf")  # a deadline that never passes


class BaseTests(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(rug, "_commit_exists", return_value=True),
                  mock.patch.object(rug, "_is_ancestor", return_value=True),
                  mock.patch.object(rug.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)

    def base(self, *answers):
        with mock.patch.object(rug, "_request", side_effect=list(answers)) as req, \
             redirect_stdout(io.StringIO()):
            try:
                return rug.choose_base("g", "b", "h", FAR)
            finally:
                self.calls = req.call_count

    def test_uses_the_published_commit(self):
        self.assertEqual(self.base(resp(200, {"last_ingested_sha": "p"})), "p")

    def test_falls_back_to_before_only_for_an_explicit_null(self):
        self.assertEqual(self.base(resp(200, {"last_ingested_sha": None})), "b")

    def test_a_body_without_the_checkpoint_fails(self):
        for body in ({}, {"graph_id": "g"}):  # a non-JSON body also arrives as {}
            with self.assertRaises(rug.StateUnreadable):
                self.base(resp(200, body))

    def test_an_invalid_checkpoint_fails(self):
        for value in ("", "  ", 42, ["p"]):
            with self.assertRaises(rug.StateUnreadable):
                self.base(resp(200, {"last_ingested_sha": value}))

    def test_an_unreadable_state_fails_instead_of_guessing(self):
        with self.assertRaises(rug.StateUnreadable):
            self.base(*[resp(503)] * rug.STATE_ATTEMPTS)

    def test_a_brief_state_error_is_retried(self):
        self.assertEqual(
            self.base(resp(502), resp(0), resp(200, {"last_ingested_sha": "p"})), "p")

    def test_an_unknown_graph_is_not_retried(self):
        with self.assertRaises(rug.StateUnreadable):
            self.base(resp(404))
        self.assertEqual(self.calls, 1)

    def test_a_published_commit_off_main_is_still_the_base(self):
        with mock.patch.object(rug, "_is_ancestor", return_value=False):
            self.assertEqual(self.base(resp(200, {"last_ingested_sha": "x"})), "x")

    def test_a_published_commit_missing_from_history_fails(self):
        with mock.patch.object(rug, "_commit_exists", return_value=False):
            with self.assertRaises(rug.StateUnreadable):
                self.base(resp(200, {"last_ingested_sha": "gone"}))

    def test_state_retries_stop_at_the_deadline(self):
        clock = iter([0.0, 5.0, 11.0])  # the third attempt starts past the deadline
        with mock.patch.object(rug.time, "monotonic", side_effect=lambda: next(clock)), \
             mock.patch.object(rug, "_request", return_value=resp(503)) as req, \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(rug.DeadlinePassed):
                rug.choose_base("g", "b", "h", 10.0)
        self.assertEqual(req.call_count, 2)


class GitTests(unittest.TestCase):
    """The git checks against this repository itself."""

    def test_a_real_commit_exists_and_a_made_up_one_does_not(self):
        self.assertTrue(rug._commit_exists("HEAD"))
        self.assertFalse(rug._commit_exists("0" * 40))


if __name__ == "__main__":
    unittest.main()
