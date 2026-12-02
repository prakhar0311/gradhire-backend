"""Plans, monthly usage, premium-only features and the RevenueCat webhook.
The server enforces every limit even when the app's own check is skipped.
No network, AI or database calls (the SQL itself is covered by the
migration; these test the backend around it).

Run: python -m unittest discover -s tests -t .
"""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("OPENAI_API_KEY", "test")

from fastapi.testclient import TestClient

import app.main as main
from app.services import subscriptions
from app.services.subscriptions import (
    LIMIT_REACHED, PREMIUM_REQUIRED, SubscriptionError,
    entitlement_from_subscriber, plan_of, resets_at, usage_month,
)

USER = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
ANALYZE = {"resume_text": "x" * 200, "job_description": "Python developer with SQL and REST APIs. " * 3}


def later(days=1):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def earlier(days=1):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class FakeQuery:
    """Just enough of supabase-py's query builder for subscriptions.py."""

    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op, self.values = db, table, [], "select", None

    def select(self, *_a, **_k): return self
    def limit(self, *_a): return self
    def order(self, *_a, **_k): return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def is_(self, key, _null):
        self.filters.append((key, None))
        return self

    def update(self, values):
        self.op, self.values = "update", values
        return self

    def upsert(self, values, **_k):
        self.op, self.values = "upsert", values
        return self

    def _matches(self, row):
        return all(row.get(k) == v for k, v in self.filters)

    def execute(self):
        rows = self.db.setdefault(self.table, [])
        if self.op == "select":
            return mock.Mock(data=[dict(r) for r in rows if self._matches(r)])
        if self.op == "update":
            hit = [r for r in rows if self._matches(r)]
            for r in hit:
                r.update(self.values)
            return mock.Mock(data=[dict(r) for r in hit])
        key = "id" if self.table == "revenuecat_events" else "user_id"
        existing = next((r for r in rows if r.get(key) == self.values[key]), None)
        if existing:
            if self.table != "revenuecat_events":
                existing.update(self.values)
        else:
            rows.append(dict(self.values))
        return mock.Mock(data=[dict(self.values)])


class FakeSupabase:

    def __init__(self, db=None):
        self.db = db if db is not None else {}
        self.rpcs = []

    def table(self, name):
        return FakeQuery(self.db, name)

    def rpc(self, name, params):
        self.rpcs.append((name, params))
        return mock.Mock(execute=lambda: mock.Mock(data=self.rpc_result))

    rpc_result = [{"allowed": True, "used_count": 1, "period_month": "2026-12-01"}]


class TimeTests(unittest.TestCase):

    def test_month_is_ist(self):
        # 31 Dec 20:00 UTC is already 1 Jan in India
        self.assertEqual(usage_month(datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)), "2027-01-01")
        self.assertEqual(usage_month(datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)), "2026-12-01")

    def test_resets_at_midnight_ist_on_the_first(self):
        self.assertEqual(resets_at(NOW), datetime(2026, 12, 31, 18, 30, tzinfo=timezone.utc))


class PlanTests(unittest.TestCase):

    def test_plan_rules(self):
        self.assertEqual(plan_of(None), "free")
        self.assertEqual(plan_of({"is_premium": True, "expires_at": later()}), "premium")
        self.assertEqual(plan_of({"is_premium": True, "expires_at": None}), "premium")
        # Expired: back to free (saved data is untouched; the trigger only blocks new saves)
        self.assertEqual(plan_of({"is_premium": True, "expires_at": earlier()}), "free")
        self.assertEqual(plan_of({"is_premium": False, "grace_ends_at": later()}), "premium")
        self.assertEqual(plan_of({"is_premium": False, "grace_ends_at": earlier()}), "free")
        # An existing account that hasn't opened the new app keeps Premium room
        self.assertEqual(plan_of({"grace_eligible": True, "grace_started_at": None}), "premium")
        self.assertEqual(plan_of({"grace_eligible": True, "grace_started_at": earlier(8),
                                  "grace_ends_at": earlier(1)}), "free")

    def test_subscriber_mapping(self):
        subscriber = {
            "entitlements": {"premium": {"expires_date": later(30), "product_identifier": "gh_premium_monthly"}},
            "subscriptions": {"gh_premium_monthly": {"is_sandbox": True, "period_type": "trial", "store": "app_store"}},
        }
        values = entitlement_from_subscriber(subscriber)
        self.assertTrue(values["is_premium"])
        self.assertTrue(values["will_renew"])
        self.assertEqual(values["environment"], "SANDBOX")
        self.assertEqual(values["period_type"], "trial")

        subscriber["subscriptions"]["gh_premium_monthly"]["unsubscribe_detected_at"] = earlier()
        self.assertFalse(entitlement_from_subscriber(subscriber)["will_renew"])

        subscriber["entitlements"]["premium"]["expires_date"] = earlier()
        self.assertFalse(entitlement_from_subscriber(subscriber)["is_premium"])
        self.assertFalse(entitlement_from_subscriber({})["is_premium"])

    def test_billing_grace_keeps_access(self):
        subscriber = {"entitlements": {"premium": {
            "expires_date": earlier(), "grace_period_expires_date": later(3), "product_identifier": "m"}}}
        self.assertTrue(entitlement_from_subscriber(subscriber)["is_premium"])

    def test_refund_ends_access(self):
        subscriber = {
            "entitlements": {"premium": {"expires_date": later(30), "product_identifier": "m"}},
            "subscriptions": {"m": {"refunded_at": earlier()}},
        }
        self.assertFalse(entitlement_from_subscriber(subscriber)["is_premium"])


class UsageTests(unittest.TestCase):

    def setUp(self):
        subscriptions.clear_limits_cache()

    def test_over_the_free_limit_is_refused_with_reset_date(self):
        fake = FakeSupabase({"entitlements": [], "resume_limits": [
            {"plan": "free", "max_originals": 1, "max_versions": 3, "optimizations": 5,
             "optimization_period": "month", "show_unlimited": False}]})
        fake.rpc_result = [{"allowed": False, "used_count": 5, "period_month": "2026-12-01"}]
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            with self.assertRaises(SubscriptionError) as raised:
                subscriptions.consume_optimization(USER)
        e = raised.exception
        self.assertEqual((e.status_code, e.code), (429, LIMIT_REACHED))
        self.assertEqual(e.extra["limit"], "optimizations")
        self.assertEqual((e.extra["used"], e.extra["max"]), (5, 5))
        self.assertIn("5 free optimizations", e.message)
        # The limit sent to the database is the table's, not a hardcoded one
        self.assertEqual(fake.rpcs[0][1]["p_limit"], 5)

    def test_premium_uses_the_fair_use_cap(self):
        fake = FakeSupabase({"entitlements": [{"user_id": USER, "is_premium": True, "expires_at": later()}]})
        fake.rpc_result = [{"allowed": False, "used_count": 100}]
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            with self.assertRaises(SubscriptionError) as raised:
                subscriptions.consume_optimization(USER)
        self.assertEqual(raised.exception.extra["limit"], "fair_use")
        self.assertIn("fair-use", raised.exception.message)
        self.assertEqual(fake.rpcs[0][1]["p_limit"], 100)

    def test_premium_and_free_use_separate_counters(self):
        fake = FakeSupabase({"entitlements": [{"user_id": USER, "is_premium": True, "expires_at": later()}]})
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            charge = subscriptions.consume_optimization(USER)
        self.assertEqual(fake.rpcs[0], ("consume_plan_optimization", {"p_user": USER, "p_limit": 100, "p_premium": True}))
        self.assertTrue(charge["premium"])

        # Premium ended: 12 used on Premium, none on free → all 5 free left
        fake = FakeSupabase({"entitlements": [{"user_id": USER, "is_premium": False}],
                             "monthly_usage": [{"user_id": USER, "month": subscriptions.usage_month(),
                                                "optimizations_used": 0, "premium_used": 12}]})
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            usage = subscriptions.status(USER)["usage"]
        self.assertEqual((usage["optimizations_used"], usage["remaining"]), (0, 5))

    def test_limit_error_says_which_limit_and_plan(self):
        fake = FakeSupabase({"entitlements": [], "monthly_usage": [
            {"user_id": USER, "month": subscriptions.usage_month(), "optimizations_used": 5, "premium_used": 40}]})
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            with self.assertRaises(SubscriptionError) as raised:
                subscriptions.check_optimization_left(USER)
        self.assertEqual(raised.exception.extra["limit"], "optimizations")
        self.assertFalse(raised.exception.extra["is_premium"])

    def test_refund_goes_back_to_the_plan_it_was_counted_on(self):
        fake = FakeSupabase()
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            subscriptions.refund_optimization(USER, {"month": "2026-12-01", "premium": True})
        self.assertEqual(fake.rpcs[0], ("refund_plan_optimization",
                                        {"p_user": USER, "p_month": "2026-12-01", "p_premium": True}))

    def test_fails_open_when_the_database_is_down(self):
        with mock.patch.object(subscriptions, "get_supabase", return_value=None):
            self.assertIsNone(subscriptions.consume_optimization(USER))

    def test_status_errors_instead_of_showing_zero_used_when_usage_cant_be_read(self):
        fake = FakeSupabase({"entitlements": []})
        original = fake.table
        def table(name):
            if name == "monthly_usage":
                raise ConnectionError("stale connection")
            return original(name)
        fake.table = table
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            with self.assertRaises(SubscriptionError) as raised:
                subscriptions.status(USER)
        self.assertEqual(raised.exception.status_code, 503)


class GraceTests(unittest.TestCase):

    def test_starts_once(self):
        fake = FakeSupabase({"entitlements": [{"user_id": USER, "grace_eligible": True, "grace_started_at": None,
                                               "grace_notice_shown_at": None}]})
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            first = subscriptions.status(USER)
            second = subscriptions.status(USER)
        self.assertEqual(first["plan"], "premium")
        self.assertTrue(first["grace"]["started_now"])
        self.assertTrue(first["grace"]["show_notice"])
        self.assertFalse(second["grace"]["started_now"])
        self.assertEqual(first["grace"]["ends_at"], second["grace"]["ends_at"])

    def test_new_accounts_get_no_grace(self):
        with mock.patch.object(subscriptions, "get_supabase", return_value=FakeSupabase({"entitlements": []})):
            result = subscriptions.status(OTHER)
        self.assertEqual(result["plan"], "free")
        self.assertFalse(result["grace"]["active"])

    def test_used_up_grace_cant_restart(self):
        fake = FakeSupabase({"entitlements": [{"user_id": USER, "grace_eligible": True,
                                               "grace_started_at": earlier(10), "grace_ends_at": earlier(3)}]})
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            result = subscriptions.status(USER)
        self.assertEqual(result["plan"], "free")
        self.assertFalse(result["grace"]["started_now"])


class WebhookTests(unittest.TestCase):

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"REVENUECAT_WEBHOOK_AUTH": "Bearer s3cret", "REVENUECAT_SECRET_API_KEY": "sk_test"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_auth(self):
        self.assertTrue(subscriptions.webhook_authorized("Bearer s3cret"))
        self.assertTrue(subscriptions.webhook_authorized("s3cret"))
        self.assertFalse(subscriptions.webhook_authorized("Bearer wrong"))
        self.assertFalse(subscriptions.webhook_authorized(None))
        with mock.patch.dict(os.environ, {"REVENUECAT_WEBHOOK_AUTH": ""}):
            self.assertFalse(subscriptions.webhook_authorized(""))

    def test_endpoint_rejects_a_bad_secret(self):
        response = TestClient(main.app).post("/webhooks/revenuecat", json={"event": {"id": "1"}},
                                             headers={"Authorization": "Bearer nope"})
        self.assertEqual(response.status_code, 401)

    def test_processed_once_and_anonymous_ids_ignored(self):
        fake = FakeSupabase({"entitlements": [], "revenuecat_events": []})
        subscriber = {"entitlements": {"premium": {"expires_date": later(30), "product_identifier": "m"}}}
        event = {"event": {"id": "evt1", "type": "INITIAL_PURCHASE", "app_user_id": USER.upper(),
                           "original_app_user_id": "$RCAnonymousID:abc", "aliases": ["$RCAnonymousID:abc", USER]}}
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake), \
             mock.patch.object(subscriptions, "fetch_subscriber", return_value=subscriber) as fetch:
            client = TestClient(main.app)
            first = client.post("/webhooks/revenuecat", json=event, headers={"Authorization": "Bearer s3cret"})
            second = client.post("/webhooks/revenuecat", json=event, headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(first.json(), {"status": "ok", "users": 1})
        self.assertEqual(second.json(), {"status": "duplicate"})
        self.assertEqual(fetch.call_count, 1)
        self.assertTrue(fake.db["entitlements"][0]["is_premium"])

    def test_transfer_updates_both_users(self):
        fake = FakeSupabase({"entitlements": [], "revenuecat_events": []})
        event = {"event": {"id": "evt2", "type": "TRANSFER", "transferred_from": [USER], "transferred_to": [OTHER]}}
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake), \
             mock.patch.object(subscriptions, "fetch_subscriber", return_value={}):
            result = subscriptions.handle_webhook(event)
        self.assertEqual(result["users"], 2)

    def test_revenuecat_down_is_retried(self):
        fake = FakeSupabase({"entitlements": [], "revenuecat_events": []})
        event = {"event": {"id": "evt3", "type": "RENEWAL", "app_user_id": USER}}
        with mock.patch.object(subscriptions, "get_supabase", return_value=fake), \
             mock.patch.object(subscriptions, "fetch_subscriber", side_effect=SubscriptionError(502, "down")):
            response = TestClient(main.app).post("/webhooks/revenuecat", json=event,
                                                 headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(response.status_code, 502)
        # Not recorded, so RevenueCat's retry is processed
        self.assertEqual(fake.db["revenuecat_events"], [])

    def test_without_api_key_uses_the_event(self):
        fake = FakeSupabase({"entitlements": [], "revenuecat_events": []})
        expires_ms = int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp() * 1000)
        event = {"event": {"id": "evt4", "type": "INITIAL_PURCHASE", "app_user_id": USER,
                           "entitlement_ids": ["premium"], "expiration_at_ms": expires_ms, "environment": "SANDBOX"}}
        with mock.patch.dict(os.environ, {"REVENUECAT_SECRET_API_KEY": ""}), \
             mock.patch.object(subscriptions, "get_supabase", return_value=fake):
            subscriptions.handle_webhook(event)
            subscriptions.handle_webhook({"event": {"id": "evt5", "type": "EXPIRATION", "app_user_id": USER}})
        self.assertFalse(fake.db["entitlements"][0]["is_premium"])


class EnforcementTests(unittest.TestCase):
    """Calls the API directly, as if the app's own checks were bypassed."""

    def setUp(self):
        # Each test starts with fresh rate limits
        main.limiter = main.RateLimiter()

    def client(self):
        return TestClient(main.app)

    def test_sixth_optimization_is_refused(self):
        limit = SubscriptionError(429, "You've used your 5 free optimizations this month.", LIMIT_REACHED,
                                  {"limit": "optimizations", "used": 5, "max": 5, "resets_at": "2027-01-01T18:30:00Z"})
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "check_optimization_left", side_effect=limit), \
             mock.patch.object(main.resume_analysis, "analyze") as analyze:
            response = self.client().post("/resume/analysis", json=ANALYZE, headers={"Authorization": "Bearer x" * 4})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["X-Error-Code"], LIMIT_REACHED)
        self.assertEqual(response.json()["used"], 5)
        analyze.assert_not_called()

    def test_direct_rewrite_call_is_counted_too(self):
        limit = SubscriptionError(429, "No more.", LIMIT_REACHED)
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization", side_effect=limit), \
             mock.patch.object(main.resume_analysis, "optimize") as optimize:
            response = self.client().post("/resume/optimize-v2", json=ANALYZE)
        self.assertEqual(response.status_code, 429)
        optimize.assert_not_called()

    def test_analysis_only_checks_and_counts_nothing(self):
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "check_optimization_left") as check, \
             mock.patch.object(main.subscriptions, "consume_optimization") as consume, \
             mock.patch.object(main.resume_analysis, "analyze", return_value={"keywords": []}), \
             mock.patch.object(main.resume_analysis, "public_analysis", return_value={}):
            self.client().post("/resume/analysis", json=ANALYZE)
        check.assert_called_once_with(USER)
        consume.assert_not_called()

    def test_failed_rewrite_is_refunded(self):
        charge = {"month": "2026-12-01", "premium": False}
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization", return_value=charge), \
             mock.patch.object(main.subscriptions, "refund_optimization") as refund, \
             mock.patch.object(main.resume_analysis, "optimize", side_effect=TimeoutError()):
            response = self.client().post("/resume/optimize-v2", json=ANALYZE)
        self.assertEqual(response.status_code, 500)
        refund.assert_called_once_with(USER, charge)

    def test_cancelled_rewrite_is_refunded(self):
        charge = {"month": "2026-12-01", "premium": True}
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization", return_value=charge), \
             mock.patch.object(main.subscriptions, "refund_optimization") as refund, \
             mock.patch.object(main.resume_analysis, "optimize", return_value={"score_after": {}}), \
             mock.patch("starlette.requests.Request.is_disconnected", new=mock.AsyncMock(return_value=True)):
            self.client().post("/resume/optimize-v2", json=ANALYZE)
        refund.assert_called_once_with(USER, charge)

    def test_redo_with_pasted_requirements_is_free_once(self):
        pasted = dict(ANALYZE, resume_id=OTHER, job_id=OTHER,
                      job_description=ANALYZE["job_description"] + main.PASTED_REQUIREMENTS_HEADING + "Swift, SwiftUI")
        context = (USER, "rh", "jh")
        with mock.patch.object(main, "_account_context", return_value=context), \
             mock.patch.object(main.analysis_store, "load", return_value=None), \
             mock.patch.object(main.analysis_store, "has_inferred_result", return_value=True), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization") as consume, \
             mock.patch.object(main.resume_analysis, "optimize", return_value={"score_after": {}}), \
             mock.patch.object(main.analysis_store, "save") as save:
            body = self.client().post("/resume/optimize-v2", json=pasted).json()
        consume.assert_not_called()
        self.assertTrue(body["requirements_pasted"])
        save.assert_called_once()

        # Without an earlier result from the role's usual requirements, it counts
        with mock.patch.object(main, "_account_context", return_value=context), \
             mock.patch.object(main.analysis_store, "load", return_value=None), \
             mock.patch.object(main.analysis_store, "has_inferred_result", return_value=False), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization", return_value=None) as consume, \
             mock.patch.object(main.resume_analysis, "optimize", return_value={"score_after": {}}), \
             mock.patch.object(main.analysis_store, "save"):
            self.client().post("/resume/optimize-v2", json=pasted)
        consume.assert_called_once_with(USER)

    def test_cached_result_is_free(self):
        with mock.patch.object(main, "verified_user_id", return_value=USER), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=True), \
             mock.patch.object(main.subscriptions, "consume_optimization") as consume, \
             mock.patch.object(main.resume_analysis, "analyze", return_value={"keywords": []}), \
             mock.patch.object(main.resume_analysis, "public_analysis", return_value={}):
            self.client().post("/resume/analysis", json=ANALYZE)
        consume.assert_not_called()

    def test_guests_are_not_counted_monthly(self):
        with mock.patch.object(main, "verified_user_id", return_value=None), \
             mock.patch.object(main.resume_analysis, "is_cached", return_value=False), \
             mock.patch.object(main.subscriptions, "consume_optimization") as consume, \
             mock.patch.object(main.resume_analysis, "analyze", return_value={"keywords": []}), \
             mock.patch.object(main.resume_analysis, "public_analysis", return_value={}):
            self.client().post("/resume/analysis", json=ANALYZE)
        consume.assert_not_called()

    def _free(self):
        return mock.patch.object(subscriptions, "load_entitlement", return_value=None)

    def _premium(self):
        return mock.patch.object(subscriptions, "load_entitlement",
                                 return_value={"is_premium": True, "expires_at": later()})

    def test_edit_whats_included_needs_premium(self):
        body = {"resume": {"name": "A", "experience": []}, "include": {"experience": [0]}}
        with mock.patch.object(main, "verified_user_id", return_value=USER), self._free(), \
             mock.patch.object(main, "_is_well_formed", return_value=True), \
             mock.patch.object(main, "render_resume") as render:
            response = self.client().post("/resume/render", json=body)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers["X-Error-Code"], PREMIUM_REQUIRED)
        self.assertEqual(response.json()["feature"], "edit_included")
        render.assert_not_called()

        with mock.patch.object(main, "verified_user_id", return_value=None):
            self.assertEqual(self.client().post("/resume/render", json=body).status_code, 401)

    def test_automatic_pdf_stays_free(self):
        body = {"resume": {"name": "A", "experience": []}}
        with mock.patch.object(main, "verified_user_id", return_value=USER), self._free(), \
             mock.patch.object(main, "_is_well_formed", return_value=True), \
             mock.patch.object(main, "render_resume", return_value=(b"%PDF", {})):
            response = self.client().post("/resume/render", json=body)
        self.assertEqual(response.status_code, 200)

    def test_skills_checklist_needs_premium(self):
        body = dict(ANALYZE, confirmed=[{"name": "Docker"}])
        with mock.patch.object(main, "verified_user_id", return_value=USER), self._free(), \
             mock.patch.object(main.resume_analysis, "confirm_skills") as confirm:
            response = self.client().post("/resume/confirm-skills", json=body)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["feature"], "skills_checklist")
        confirm.assert_not_called()

        with mock.patch.object(main, "verified_user_id", return_value=USER), self._premium(), \
             mock.patch.object(main.resume_analysis, "confirm_skills", return_value={"score_after": {}}), \
             mock.patch.object(main.resume_analysis, "public_result", return_value={"ok": True}):
            response = self.client().post("/resume/confirm-skills", json=body)
        self.assertEqual(response.status_code, 200)

    def test_skill_gaps_need_premium(self):
        with mock.patch.object(main, "verified_user_id", return_value=USER), self._free():
            response = self.client().get("/insights/skill-gaps", params={"resume_id": OTHER})
        self.assertEqual(response.status_code, 403)

        fake = FakeSupabase({"job_matches": [
            {"resume_id": OTHER, "missing_skills": ["Docker", "AWS"]},
            {"resume_id": OTHER, "missing_skills": ["Docker", "Docker"]},
            {"resume_id": OTHER, "missing_skills": []},
            {"resume_id": USER, "missing_skills": ["Kotlin"]}]})
        with mock.patch.object(main, "verified_user_id", return_value=USER), self._premium(), \
             mock.patch.object(main.analysis_store, "owns_resume", return_value=True), \
             mock.patch.object(main, "get_supabase", return_value=fake):
            response = self.client().get("/insights/skill-gaps", params={"resume_id": OTHER})
        self.assertEqual(response.json(), {"matches": 3, "gaps": [{"skill": "Docker", "count": 2}, {"skill": "AWS", "count": 1}]})

    def test_skill_gaps_only_for_own_resume(self):
        with mock.patch.object(main, "verified_user_id", return_value=USER), self._premium(), \
             mock.patch.object(main.analysis_store, "owns_resume", return_value=False):
            response = self.client().get("/insights/skill-gaps", params={"resume_id": OTHER})
        self.assertEqual(response.status_code, 404)

    def test_status_for_guests_has_limits_only(self):
        subscriptions.clear_limits_cache()
        with mock.patch.object(main, "verified_user_id", return_value=None), \
             mock.patch.object(subscriptions, "get_supabase", return_value=None):
            body = self.client().get("/subscription/status").json()
        self.assertEqual(body["plan"], "guest")
        self.assertEqual(body["guest_optimizations_per_session"], 1)
        self.assertEqual(body["limits"]["free"]["optimizations"], 5)
        self.assertTrue(body["limits"]["premium"]["unlimited"])


if __name__ == "__main__":
    unittest.main()
