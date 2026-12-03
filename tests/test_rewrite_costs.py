"""OpenAI cost controls: no rewrite for a poor match (and not counted), no
second pass when nothing passed the honesty checks, re-scoring from the
stored result after a restart, the classification cap and the retired
/resume/optimize. No network or AI calls.

Run: python -m unittest discover -s tests -t .
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("OPENAI_API_KEY", "test")

from fastapi.testclient import TestClient

import app.main as main
from app.services import fresher_ai, resume_analysis as ra

USER = "11111111-1111-1111-1111-111111111111"
RESUME_ID = "22222222-2222-2222-2222-222222222222"
JOB_ID = "33333333-3333-3333-3333-333333333333"

STRUCTURE = {
    "name": "Test Person",
    "contact": "test@example.com",
    "summary": "",
    "education": [{"degree": "B.Tech", "school": "Test College", "dates": "2022 - 2026", "details": []}],
    "experience": [{"title": "Intern", "company": "Test Co", "dates": "2025", "location": "",
                    "bullets": ["Built REST APIs in Python", "Wrote SQL queries"]}],
    "projects": [{"title": "Tracker", "tech": "Python", "dates": "", "bullets": ["Made a tracker in Python"]}],
    "skills": ["Python", "SQL"],
    "certifications": [],
    "achievements": [],
}
RESUME_TEXT = "Test Person\nIntern, Test Co\n- Built REST APIs in Python\n- Wrote SQL queries\nSkills: Python, SQL\n" * 3


def keyword(name, required=True, inferred=False):
    k = {"name": name, "required": required, "quote": ""}
    if inferred:
        k["inferred"] = True
    return k


def analysis_for(keywords, presence):
    score = {"total": 30, "breakdown": {"relevance": 2}}
    return {"version": ra.ANALYSIS_VERSION, "keywords": [], "missing_skills": [], "score_before": score,
            "requirements_inferred": any(k.get("inferred") for k in keywords),
            "_structure": STRUCTURE, "_keywords": keywords, "_presence": presence}


def fake_score(*_args, **_kwargs):
    return {"total": 30, "breakdown": {"relevance": 2}, "presence": {}}


class RewriteSkipTests(unittest.TestCase):

    def setUp(self):
        ra._cache.clear()

    def test_skip_rule(self):
        poor = [keyword(n) for n in ("SAP", "Billing", "Pricing", "MBA")]
        self.assertTrue(ra.rewrite_not_worth_it(poor, {}))
        # A quarter shown is enough to try
        self.assertFalse(ra.rewrite_not_worth_it(poor, {"SAP": "skills"}))
        # Too few requirements to judge, and brief listings never skip
        self.assertFalse(ra.rewrite_not_worth_it(poor[:3], {}))
        self.assertFalse(ra.rewrite_not_worth_it([keyword(n, inferred=True) for n in ("A", "B", "C", "D")], {}))

    def _optimize(self, keywords, presence, rewrites):
        with mock.patch.object(ra, "analyze", return_value=analysis_for(keywords, presence)), \
             mock.patch.object(ra, "score_resume", side_effect=fake_score), \
             mock.patch.object(ra, "fitted", side_effect=lambda resume, _k: resume), \
             mock.patch.object(ra, "_rewrite", side_effect=rewrites) as rewrite:
            result = ra.optimize(RESUME_TEXT, "job text " * 20, STRUCTURE)
        return result, rewrite

    def test_poor_match_gets_no_rewrite(self):
        result, rewrite = self._optimize([keyword(n) for n in ("SAP", "Billing", "Pricing", "MBA")], {}, [])
        rewrite.assert_not_called()
        self.assertTrue(result["_rewrite_skipped"])
        self.assertEqual(result["passes"], 0)
        self.assertEqual(result["bullets"], [])

    def test_no_second_pass_when_nothing_was_accepted(self):
        keywords = [keyword("Python"), keyword("SQL")]
        presence = {"Python": "skills", "SQL": "skills"}
        empty = {"accepted": {}, "rejected": ["added skills"], "summary": ""}
        result, rewrite = self._optimize(keywords, presence, [empty, empty])
        self.assertEqual(rewrite.call_count, 1)
        self.assertFalse(result["_rewrite_skipped"])

    def test_skipped_optimization_is_not_counted(self):
        charge = {"month": "2026-12-01", "premium": False}
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization", return_value=charge), \
             mock.patch.object(main.subscriptions, "refund_optimization") as refund, \
             mock.patch.object(main.resume_analysis, "optimize",
                               return_value={"score_after": {}, "_rewrite_skipped": True}):
            main.limiter = main.RateLimiter()
            body = TestClient(main.app).post("/resume/optimize-v2", json={
                "resume_text": "x" * 200, "job_description": "SAP SD consultant. " * 5}).json()
        refund.assert_called_once_with(USER, charge)
        self.assertNotIn("_rewrite_skipped", body)


class RescoreFromStoredTests(unittest.TestCase):

    def setUp(self):
        ra._cache.clear()

    def stored(self):
        keywords = [keyword("Python"), keyword("Docker")]
        base = {"optimized_resume": STRUCTURE, "score_after": {"total": 40, "breakdown": {"relevance": 2}},
                "bullets": [], "passes": 1}
        return {"version": ra.ANALYSIS_VERSION, "score_before": {"total": 30, "breakdown": {"relevance": 2}},
                "requirements_inferred": False, **base,
                "_rescore": {"keywords": keywords, "presence": {"Python": "skills"}, "base": base}}

    def test_rescore_after_restart_reuses_the_stored_result(self):
        with mock.patch.object(ra, "optimize", side_effect=AssertionError("re-optimized")), \
             mock.patch.object(ra, "analyze", side_effect=AssertionError("re-analysed")), \
             mock.patch.object(ra, "score_resume", side_effect=fake_score), \
             mock.patch.object(ra, "fitted", side_effect=lambda resume, _k: resume):
            result = ra.confirm_skills(RESUME_TEXT, "job text " * 20, [{"name": "Docker"}], STRUCTURE,
                                       stored=self.stored())
        self.assertIn("Docker", result["optimized_resume"]["skills"])
        self.assertEqual(result["changes"]["confirmed_skills"], ["Docker"])
        self.assertIn("_rescore", result)

    def test_old_stored_results_still_work(self):
        stored = self.stored()
        del stored["_rescore"]
        self.assertIsNone(ra._from_stored(stored, STRUCTURE))

    def test_stored_result_is_sent_without_internal_fields(self):
        stored = dict(self.stored(), keywords=[], missing_skills=[])
        with mock.patch.object(main, "_account_context", return_value=(USER, "rh", "jh")), \
             mock.patch.object(main.analysis_store, "load", return_value=stored):
            main.limiter = main.RateLimiter()
            client = TestClient(main.app)
            body = {"resume_text": "x" * 200, "job_description": "Python developer. " * 5,
                    "resume_id": RESUME_ID, "job_id": JOB_ID}
            optimized = client.post("/resume/optimize-v2", json=body).json()
            analysed = client.post("/resume/analysis", json=body).json()
        self.assertNotIn("_rescore", optimized)
        self.assertNotIn("_rescore", analysed["result"])

    def test_saved_result_keeps_the_rescore_data(self):
        result = {"score_after": {}, "_rescore": {"keywords": [], "presence": {}, "base": {}}}
        with mock.patch.object(main, "_account_context", return_value=(USER, "rh", "jh")), \
             mock.patch.object(main.analysis_store, "load", return_value=None), \
             mock.patch.object(main.analysis_store, "has_inferred_result", return_value=False), \
             mock.patch.object(main, "_stored_structure", return_value=None), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=True), \
             mock.patch.object(main.resume_analysis, "optimize", return_value=result), \
             mock.patch.object(main.analysis_store, "save") as save:
            main.limiter = main.RateLimiter()
            body = TestClient(main.app).post("/resume/optimize-v2", json={
                "resume_text": "x" * 200, "job_description": "Python developer. " * 5,
                "resume_id": RESUME_ID, "job_id": JOB_ID}).json()
        self.assertNotIn("_rescore", body)
        self.assertIn("_rescore", save.call_args.args[6])


class ClassificationCapTests(unittest.TestCase):

    def test_cap_stops_classification_and_warns_once(self):
        with mock.patch.object(fresher_ai, "DAILY_JOB_LIMIT", 15), \
             mock.patch.object(fresher_ai, "get_supabase", return_value=None), \
             mock.patch.dict(fresher_ai._day, {"date": "", "count": 0}, clear=True):
            self.assertEqual(fresher_ai._take_budget(10), 10)
            with self.assertLogs(level="WARNING") as logs:
                self.assertEqual(fresher_ai._take_budget(10), 5)
                self.assertEqual(fresher_ai._take_budget(10), 0)
        self.assertEqual(len(logs.records), 1)

    def test_default_cap_is_500(self):
        self.assertEqual(fresher_ai.DAILY_JOB_LIMIT, 500)


class PlaceholderCapTests(unittest.TestCase):
    """At most 2 rewritten bullets per resume carry a [placeholder]."""

    def setUp(self):
        self.bullets = ra.all_bullets(STRUCTURE)
        self.items = ra._item_texts(STRUCTURE)

    def cap(self, accepted):
        return ra._cap_placeholders(accepted, self.bullets, RESUME_TEXT, [], self.items, [])

    def test_only_the_first_two_keep_their_placeholder(self):
        result = self.cap({
            0: "Built REST APIs in Python, used by [N] teams",
            1: "Wrote SQL queries, saving [X] hours a week",
            2: "Built a tracker in Python, used by [N] students",
        })
        self.assertEqual(result[0], "Built REST APIs in Python, used by [N] teams")
        self.assertEqual(result[1], "Wrote SQL queries, saving [X] hours a week")
        # The third loses its placeholder but keeps the stronger verb
        self.assertEqual(result[2], "Built a tracker in Python")
        self.assertEqual(sum(1 for t in result.values() if ra._PLACEHOLDER.search(t)), 2)

    def test_a_bullet_that_was_only_its_placeholder_is_dropped(self):
        result = self.cap({
            0: "Built REST APIs in Python, used by [N] teams",
            1: "Wrote SQL queries, saving [X] hours a week",
            2: "Made a tracker in Python, used by [N] students",  # without it: unchanged
        })
        self.assertNotIn(2, result)

    def test_bullets_without_placeholders_are_untouched(self):
        accepted = {0: "Built REST APIs in Python and FastAPI", 2: "Built a tracker in Python"}
        self.assertEqual(self.cap(accepted), accepted)

    def test_the_cap_applies_to_the_rewrite_itself(self):
        reply = {"bullets": [
            {"index": 0, "text": "Built REST APIs in Python, used by [N] teams"},
            {"index": 1, "text": "Wrote SQL queries, saving [X] hours a week"},
            {"index": 2, "text": "Built a tracker in Python, used by [N] students"},
        ]}
        with mock.patch.object(ra, "_chat_json", return_value=reply), \
             mock.patch.object(ra, "_helps", return_value=True):
            result = ra._rewrite_once(STRUCTURE, RESUME_TEXT, [], {}, "focus", "", "model")
        placeholders = [t for t in result["accepted"].values() if ra._PLACEHOLDER.search(t)]
        self.assertEqual(len(placeholders), 2)

    def test_the_limit_is_configurable(self):
        with mock.patch.object(ra.ai_config, "MAX_PLACEHOLDERS_PER_RESUME", 0):
            result = self.cap({0: "Built REST APIs in Python, used by [N] teams"})
        self.assertFalse(any(ra._PLACEHOLDER.search(t) for t in result.values()))


class RetiredEndpointTests(unittest.TestCase):

    def test_old_optimize_is_gone_and_calls_no_ai(self):
        with mock.patch.object(ra, "get_openai_client", side_effect=AssertionError("AI called")):
            response = TestClient(main.app).post("/resume/optimize", json={"resume_text": "x", "job_description": "y"})
        self.assertEqual(response.status_code, 410)


if __name__ == "__main__":
    unittest.main()
