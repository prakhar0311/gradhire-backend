"""Stage C: the rewrite model follows the plan the server verified (never
what the app sends), each optimization records its model, the fresher
classification cap is counted in Supabase, and /resume/download no longer
calls OpenAI while the 2.x download path (/resume/render) works as before.
No network or AI calls.

Run: python -m unittest discover -s tests -t .
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("OPENAI_API_KEY", "test")

from fastapi.testclient import TestClient

import app.main as main
from app.services import ai_config, fresher_ai, resume_analysis as ra, subscriptions
from app.services.subscriptions import SubscriptionError

USER = "11111111-1111-1111-1111-111111111111"
BODY = {"resume_text": "x" * 200, "job_description": "Python developer with SQL and REST APIs. " * 3}

RESUME = {
    "name": "Test Person",
    "contact": "test@example.com",
    "summary": "",
    "education": [{"degree": "B.Tech in Computer Science", "school": "Test College", "dates": "2022 - 2026",
                   "details": []}],
    "experience": [{"title": "Software Intern", "company": "Test Co", "dates": "May 2025 - Jul 2025",
                    "location": "Bengaluru", "bullets": ["Built REST APIs in Python and FastAPI",
                                                         "Wrote SQL queries on PostgreSQL"]}],
    "projects": [{"title": "Tracker", "tech": "Python", "dates": "", "bullets": ["Made a job tracker in Python"]}],
    "skills": ["Python", "SQL", "FastAPI"],
    "certifications": [],
    "achievements": [],
}


def no_ai(*_args, **_kwargs):
    raise AssertionError("OpenAI was called")


class RewriteModelByPlanTests(unittest.TestCase):

    def setUp(self):
        main.limiter = main.RateLimiter()

    def _optimize(self, user_id, charge=None, current_plan=None, json=None, headers=None):
        with mock.patch.object(main, "verified_user_id", return_value=user_id), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization", return_value=charge), \
             mock.patch.object(main.subscriptions, "current_plan", return_value=current_plan), \
             mock.patch.object(main.subscriptions, "record_optimization") as record, \
             mock.patch.object(main.resume_analysis, "optimize", return_value={"score_after": {}, "passes": 1}) as optimize:
            TestClient(main.app).post("/resume/optimize-v2", json=json or BODY, headers=headers or {})
        return optimize.call_args.args[4], record

    def test_free_users_get_the_free_model(self):
        model, record = self._optimize(USER, charge={"month": "2026-12-01", "premium": False})
        self.assertEqual(model, ai_config.FREE_REWRITE_MODEL)
        record.assert_called_once_with(USER, "free", ai_config.FREE_REWRITE_MODEL, 1, False)

    def test_premium_users_get_the_premium_model(self):
        model, record = self._optimize(USER, charge={"month": "2026-12-01", "premium": True})
        self.assertEqual(model, ai_config.PREMIUM_REWRITE_MODEL)
        record.assert_called_once_with(USER, "premium", ai_config.PREMIUM_REWRITE_MODEL, 1, False)

    def test_guests_get_the_free_model(self):
        model, record = self._optimize(None)
        self.assertEqual(model, ai_config.FREE_REWRITE_MODEL)
        self.assertEqual(record.call_args.args[1], "guest")

    def test_uncounted_optimizations_still_check_the_plan(self):
        # e.g. the free redo with pasted requirements: no charge, plan read on the server
        model, _ = self._optimize(USER, charge=None, current_plan="premium")
        self.assertEqual(model, ai_config.PREMIUM_REWRITE_MODEL)

    def test_the_app_cant_choose_the_model(self):
        spoofed = dict(BODY, plan="premium", is_premium=True, model="gpt-4o")
        model, _ = self._optimize(USER, charge={"month": "2026-12-01", "premium": False}, json=spoofed,
                                  headers={"X-Plan": "premium", "X-Model": "gpt-4o"})
        self.assertEqual(model, ai_config.FREE_REWRITE_MODEL)

    def test_plan_check_failure_falls_back_to_the_free_model(self):
        with mock.patch.object(subscriptions, "current_plan", side_effect=SubscriptionError(503, "down")):
            self.assertEqual(subscriptions.rewrite_plan(USER), "free")
        self.assertEqual(subscriptions.rewrite_plan(None), "guest")

    def test_local_override_applies_to_every_plan(self):
        with mock.patch.object(ai_config, "REWRITE_MODEL_OVERRIDE", "test-model"):
            self.assertEqual(ai_config.rewrite_model("premium"), "test-model")
            self.assertEqual(ai_config.rewrite_model("free"), "test-model")

    def test_the_rewrite_uses_the_model_it_was_given(self):
        with mock.patch.object(ra, "_chat_json", return_value={"bullets": []}) as chat:
            ra._rewrite_once({"experience": [], "projects": []}, "resume", [], {}, "focus", "", "chosen-model")
        self.assertEqual(chat.call_args.args[3], "chosen-model")


class OptimizationLogTests(unittest.TestCase):

    def test_log_row_has_plan_and_model_only(self):
        inserted = []
        table = mock.Mock()
        table.insert.side_effect = lambda row: inserted.append(row) or mock.Mock()
        client = mock.Mock(table=mock.Mock(return_value=table))
        with mock.patch.object(subscriptions, "get_supabase", return_value=client):
            subscriptions.record_optimization(USER, "premium", "gpt-4o", 2, False)
        client.table.assert_called_once_with("optimization_log")
        self.assertEqual(inserted, [{"user_id": USER, "plan": "premium", "model": "gpt-4o",
                                     "passes": 2, "rewrite_skipped": False}])

    def test_log_failure_never_breaks_an_optimization(self):
        client = mock.Mock(table=mock.Mock(side_effect=RuntimeError("no table")))
        with mock.patch.object(subscriptions, "get_supabase", return_value=client):
            subscriptions.record_optimization(USER, "free", "gpt-4o-mini", 1, True)  # no exception


class PersistentClassificationCapTests(unittest.TestCase):

    def _client(self, granted):
        rpc = mock.Mock(return_value=mock.Mock(execute=mock.Mock(return_value=mock.Mock(data=granted))))
        return mock.Mock(rpc=rpc)

    def test_budget_is_counted_in_supabase(self):
        client = self._client(7)
        with mock.patch.object(fresher_ai, "get_supabase", return_value=client), \
             mock.patch.dict(fresher_ai._day, {"date": "", "count": 0}, clear=True), \
             self.assertLogs(level="WARNING"):
            self.assertEqual(fresher_ai._take_budget(10), 7)
        name, params = client.rpc.call_args.args
        self.assertEqual(name, "take_ai_budget")
        self.assertEqual(params, {"p_kind": "fresher_classification", "p_amount": 10,
                                  "p_limit": fresher_ai.DAILY_JOB_LIMIT})

    def test_falls_back_to_memory_when_supabase_fails(self):
        client = mock.Mock(rpc=mock.Mock(side_effect=RuntimeError("down")))
        with mock.patch.object(fresher_ai, "get_supabase", return_value=client), \
             mock.patch.object(fresher_ai, "DAILY_JOB_LIMIT", 5), \
             mock.patch.dict(fresher_ai._day, {"date": "", "count": 0}, clear=True), \
             self.assertLogs(level="WARNING"):
            self.assertEqual(fresher_ai._take_budget(3), 3)
            self.assertEqual(fresher_ai._take_budget(3), 2)

    def test_nothing_to_classify_asks_for_nothing(self):
        with mock.patch.object(fresher_ai, "get_supabase", side_effect=AssertionError("asked")):
            self.assertEqual(fresher_ai._take_budget(0), 0)


class DownloadTests(unittest.TestCase):

    def setUp(self):
        main.limiter = main.RateLimiter()

    def _download(self, data):
        with mock.patch.object(main, "read_pdf_text", return_value="Test Person resume text " * 10), \
             mock.patch.object(ra, "get_openai_client", side_effect=no_ai):
            return TestClient(main.app).post(
                "/resume/download",
                files={"file": ("resume.pdf", b"%PDF-1.4 test", "application/pdf")},
                data=data,
            )

    def test_without_an_optimized_resume_it_is_gone_and_calls_no_ai(self):
        response = self._download({"job_description": "Python developer"})
        self.assertEqual(response.status_code, 410)

    def test_with_the_optimized_resume_it_still_returns_the_pdf(self):
        import json
        response = self._download({"job_description": "Python developer", "optimized_resume": json.dumps(RESUME)})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_the_2x_download_path_renders_without_ai(self):
        # 2.0 and 2.1 download through /resume/render
        with mock.patch.object(ra, "get_openai_client", side_effect=no_ai):
            response = TestClient(main.app).post("/resume/render", json={"resume": RESUME, "keywords": ["Python"]})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertIn("X-Resume-Layout", response.headers)


if __name__ == "__main__":
    unittest.main()
