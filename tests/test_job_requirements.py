"""A job whose summary lists no requirements: a clear, coded error the app
can act on (not "try again"), and a passing AI failure is retried first.
No network or AI calls.

Run: python -m unittest discover -s tests -t .
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("OPENAI_API_KEY", "test")

from fastapi.testclient import TestClient

import app.main as main
from app.services import resume_analysis
from app.services.resume_analysis import AnalysisError, JOB_REQUIREMENTS_MISSING, read_job_keywords

# A real Adzuna summary: only the company introduction
IBM_SUMMARY = (
    "Introduction About IBM IBM India since 1992 provides solutions and services spanning all major industries "
    "including financial services, healthcare, government, automotive, telecommunications and education, among "
    "others. As a trusted partner with wide-ranging service capabilities, IBM helps clients transform and succeed."
)


class JobRequirementsTests(unittest.TestCase):

    def setUp(self):
        resume_analysis._cache.clear() if hasattr(resume_analysis, "_cache") else None

    def test_no_requirements_is_a_coded_error(self):
        with mock.patch.object(resume_analysis, "_chat_json", return_value={"keywords": []}):
            with self.assertRaises(AnalysisError) as raised:
                read_job_keywords(IBM_SUMMARY)
        self.assertEqual(raised.exception.code, JOB_REQUIREMENTS_MISSING)

    def test_no_requirements_uses_the_roles_usual_ones(self):
        role = resume_analysis.role_line("iOS Developer Intern", "IBM", "full_time")
        replies = [{"keywords": []}, {"keywords": [{"term": "Swift", "required": True},
                                                   {"term": "Git", "required": False}]}]
        with mock.patch.object(resume_analysis, "_chat_json", side_effect=replies) as chat:
            keywords = read_job_keywords(IBM_SUMMARY, role)
        self.assertEqual([k["name"] for k in keywords], ["Swift", "Git"])
        self.assertTrue(all(k["inferred"] for k in keywords))
        self.assertIn("iOS Developer Intern", chat.call_args.args[1])

    def test_no_role_line_without_a_title(self):
        self.assertIsNone(resume_analysis.role_line("  ", "IBM", None))

    def test_a_passing_ai_failure_is_retried(self):
        calls = []

        def flaky(*_args, **_kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError()
            return {"keywords": [{"term": "research", "required": True}]}

        with mock.patch.object(resume_analysis, "_chat_json", side_effect=flaky):
            keywords = read_job_keywords(IBM_SUMMARY + " Interns join research teams.")
        self.assertEqual(len(calls), 2)
        self.assertTrue(keywords)

    def test_endpoint_sends_the_error_code(self):
        error = AnalysisError("This job's summary doesn't list its requirements.", JOB_REQUIREMENTS_MISSING)
        with mock.patch.object(main.resume_analysis, "analyze", side_effect=error), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=True):
            response = TestClient(main.app).post("/resume/analysis", json={
                "resume_text": "x" * 200, "job_description": IBM_SUMMARY,
            })
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.headers.get("X-Error-Code"), JOB_REQUIREMENTS_MISSING)


if __name__ == "__main__":
    unittest.main()
