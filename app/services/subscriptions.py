import hmac
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Tuple

import httpx

from app.services.supabase_client import get_supabase


# =====================================================
# PLANS, ENTITLEMENTS AND MONTHLY USAGE
# =====================================================
# Every limit lives in public.resume_limits (one row per plan: free,
# premium, guest), so changing a number there changes the backend and the
# app with no deploy. Who is premium lives in public.entitlements, written
# only here: from RevenueCat's webhook and from the app's post-purchase
# sync. Both ask RevenueCat's REST API for the user's current state, so a
# late or repeated event can't leave the wrong state.
#
# Failing open: if Supabase can't be reached, an optimization is allowed
# (the in-memory rate limits and the global daily AI cap still apply), but a
# premium-only feature is refused with 503. Nobody is wrongly told they've
# hit a limit because of an outage.

ENTITLEMENT_ID = "premium"
GRACE_DAYS = 7
IST = timezone(timedelta(hours=5, minutes=30))
LIMITS_TTL_SECONDS = 60
REVENUECAT_API = "https://api.revenuecat.com/v1"
REVENUECAT_TIMEOUT_SECONDS = 10

LIMIT_REACHED = "limit_reached"
PREMIUM_REQUIRED = "premium_required"

# Used only when the limits table can't be read
DEFAULT_LIMITS = {
    "free":    {"max_originals": 2, "max_versions": 6,  "optimizations": 5,   "optimization_period": "month",   "show_unlimited": False},
    "premium": {"max_originals": 4, "max_versions": 10, "optimizations": 100, "optimization_period": "month",   "show_unlimited": True},
    "guest":   {"max_originals": 0, "max_versions": 0,  "optimizations": 1,   "optimization_period": "session", "show_unlimited": False},
}

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class SubscriptionError(Exception):

    def __init__(self, status_code: int, message: str, code: Optional[str] = None, extra: Optional[dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code
        self.extra = extra or {}


# -----------------------------------------------------
# Time
# -----------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def usage_month(now: Optional[datetime] = None) -> str:
    """The first day of the current month in IST, as YYYY-MM-01."""
    local = (now or _now()).astimezone(IST)
    return f"{local.year:04d}-{local.month:02d}-01"


def resets_at(now: Optional[datetime] = None) -> datetime:
    """00:00 IST on the 1st of next month (UTC)."""
    local = (now or _now()).astimezone(IST)
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    return datetime(year, month, 1, tzinfo=IST).astimezone(timezone.utc)


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    # Whole seconds: the app's ISO 8601 parser doesn't take microseconds
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z") if value else None


def is_user_id(value) -> bool:
    return isinstance(value, str) and bool(_UUID.match(value))


# -----------------------------------------------------
# Limits (cached briefly)
# -----------------------------------------------------

_limits_cache = {"at": 0.0, "value": None}
_limits_lock = threading.Lock()


def plan_limits() -> dict:
    """{plan: {max_originals, max_versions, optimizations, ...}}"""
    with _limits_lock:
        if _limits_cache["value"] and time.monotonic() - _limits_cache["at"] < LIMITS_TTL_SECONDS:
            return _limits_cache["value"]

    limits = {plan: dict(values) for plan, values in DEFAULT_LIMITS.items()}
    client = get_supabase()
    if client is not None:
        try:
            rows = client.table("resume_limits") \
                .select("plan,max_originals,max_versions,optimizations,optimization_period,show_unlimited") \
                .execute().data
            for row in rows or []:
                plan = row.pop("plan", None)
                if plan:
                    limits[plan] = {**limits.get(plan, {}), **row}
        except Exception as e:
            logging.warning(f"Plan limits unavailable, using defaults: {type(e).__name__}")
            return limits

    with _limits_lock:
        _limits_cache.update(at=time.monotonic(), value=limits)
    return limits


def clear_limits_cache():
    with _limits_lock:
        _limits_cache.update(at=0.0, value=None)


# -----------------------------------------------------
# Entitlements
# -----------------------------------------------------

def load_entitlement(user_id: str) -> Optional[dict]:
    """The user's entitlements row, None if there is none. Raises
    SubscriptionError(503) if it can't be read."""
    client = get_supabase()
    if client is None:
        raise SubscriptionError(503, "Subscriptions aren't available right now.")
    try:
        rows = client.table("entitlements").select("*").eq("user_id", user_id).limit(1).execute().data
    except Exception as e:
        logging.warning(f"Entitlement read failed: {type(e).__name__}")
        raise SubscriptionError(503, "We couldn't check your plan. Please try again.")
    return rows[0] if rows else None


def is_subscribed(row: Optional[dict], now: Optional[datetime] = None) -> bool:
    if not row or not row.get("is_premium"):
        return False
    expires = _parse_time(row.get("expires_at"))
    return expires is None or expires > (now or _now())


def in_grace(row: Optional[dict], now: Optional[datetime] = None) -> bool:
    ends = _parse_time((row or {}).get("grace_ends_at"))
    return ends is not None and ends > (now or _now())


def grace_not_started(row: Optional[dict]) -> bool:
    """An existing account that hasn't opened the Premium app version yet."""
    return bool(row and row.get("grace_eligible") and not row.get("grace_started_at"))


def plan_of(row: Optional[dict], now: Optional[datetime] = None) -> str:
    """The same rule as public.current_plan() in SQL."""
    if is_subscribed(row, now) or in_grace(row, now) or grace_not_started(row):
        return "premium"
    return "free"


def current_plan(user_id: str) -> str:
    return plan_of(load_entitlement(user_id))


def require_premium(user_id: Optional[str], feature: str):
    """Raises 403 premium_required (or 401 for guests)."""
    if not user_id:
        raise SubscriptionError(401, "Sign in to use this feature.", PREMIUM_REQUIRED, {"feature": feature})
    if current_plan(user_id) != "premium":
        raise SubscriptionError(403, "This is a Premium feature.", PREMIUM_REQUIRED, {"feature": feature})


def start_grace_if_eligible(user_id: str, row: Optional[dict]) -> Tuple[Optional[dict], bool]:
    """Starts the one-time grace period the first time it's asked for.
    Returns (row, started_now). The update only matches a row whose grace
    hasn't started, so it can't start twice."""
    if not row or not row.get("grace_eligible") or row.get("grace_started_at"):
        return row, False
    client = get_supabase()
    now = _now()
    try:
        updated = client.table("entitlements").update({
            "grace_started_at": _iso(now),
            "grace_ends_at": _iso(now + timedelta(days=GRACE_DAYS)),
        }).eq("user_id", user_id).eq("grace_eligible", True).is_("grace_started_at", "null").execute().data
    except Exception as e:
        logging.warning(f"Grace start failed: {type(e).__name__}")
        return row, False
    if updated:
        return updated[0], True
    # Started by a request at the same moment
    return load_entitlement(user_id), False


def mark_grace_notice_shown(user_id: str):
    client = get_supabase()
    if client is None:
        raise SubscriptionError(503, "Subscriptions aren't available right now.")
    try:
        client.table("entitlements").update({"grace_notice_shown_at": _iso(_now())}) \
            .eq("user_id", user_id).is_("grace_notice_shown_at", "null").execute()
    except Exception as e:
        logging.warning(f"Grace notice update failed: {type(e).__name__}")
        raise SubscriptionError(503, "Please try again.")


# -----------------------------------------------------
# Monthly usage
# -----------------------------------------------------

def _counter(premium: bool) -> str:
    """Free and Premium optimizations are counted apart, so ones made on
    Premium never use up the free allowance."""
    return "premium_used" if premium else "optimizations_used"


def usage_used(user_id: str, premium: bool) -> int:
    """This month's optimizations on the given plan. Raises
    SubscriptionError(503) if they can't be read, so the app keeps its last
    count instead of showing 0."""
    client = get_supabase()
    if client is None:
        raise SubscriptionError(503, "Subscriptions aren't available right now.")
    try:
        rows = client.table("monthly_usage").select("optimizations_used,premium_used") \
            .eq("user_id", user_id).eq("month", usage_month()).limit(1).execute().data
    except Exception as e:
        logging.warning(f"Usage read failed: {type(e).__name__}")
        raise SubscriptionError(503, "We couldn't check your plan. Please try again.")
    return int(rows[0].get(_counter(premium)) or 0) if rows else 0


def _limit_reached(plan: str, limit: int, used: int) -> SubscriptionError:
    reset = resets_at()
    if plan == "premium":
        message = (f"You've reached this month's fair-use limit. It resets on "
                   f"{reset.astimezone(IST).strftime('%-d %B')}.")
    else:
        message = (f"You've used your {limit} free optimizations this month. "
                   f"Upgrade to Premium for unlimited, or wait until {reset.astimezone(IST).strftime('%-d %B')}.")
    return SubscriptionError(429, message, LIMIT_REACHED, {
        "limit": "fair_use" if plan == "premium" else "optimizations",
        "plan": plan,
        "is_premium": plan == "premium",
        "used": used,
        "max": limit,
        "resets_at": _iso(reset),
    })


def check_optimization_left(user_id: str):
    """Before the analysis: raises 429 limit_reached when none are left,
    without using one (that happens when the rewrite runs). Fails open."""
    try:
        plan = current_plan(user_id)
        limit = int(plan_limits().get(plan, DEFAULT_LIMITS[plan])["optimizations"])
        used = usage_used(user_id, plan == "premium")
    except SubscriptionError:
        return
    if used >= limit:
        raise _limit_reached(plan, limit, used)


def consume_optimization(user_id: str) -> Optional[dict]:
    """Uses one of this month's optimizations on the user's current plan.
    Returns what was counted (for a refund), None when it couldn't be counted
    (failing open). Raises 429 limit_reached when none are left."""
    client = get_supabase()
    if client is None:
        return None
    try:
        plan = current_plan(user_id)
    except SubscriptionError:
        return None
    limits = plan_limits().get(plan, DEFAULT_LIMITS[plan])
    limit = int(limits["optimizations"])
    premium = plan == "premium"
    try:
        rows = client.rpc("consume_plan_optimization",
                          {"p_user": user_id, "p_limit": limit, "p_premium": premium}).execute().data
    except Exception as e:
        logging.warning(f"Usage count failed: {type(e).__name__}")
        return None
    row = (rows or [{}])[0] if isinstance(rows, list) else (rows or {})
    if row.get("allowed"):
        return {"month": row.get("period_month") or usage_month(), "premium": premium}
    raise _limit_reached(plan, limit, int(row.get("used_count") or limit))


def refund_optimization(user_id: str, charge: Optional[dict]):
    """Gives back an optimization that delivered nothing (failed or left)."""
    if not charge:
        return
    client = get_supabase()
    if client is None:
        return
    try:
        client.rpc("refund_plan_optimization",
                   {"p_user": user_id, "p_month": charge["month"], "p_premium": charge["premium"]}).execute()
    except Exception as e:
        logging.warning(f"Usage refund failed: {type(e).__name__}")


def rewrite_plan(user_id: Optional[str]) -> str:
    """"guest", "free" or "premium" for choosing the rewrite model, from the
    server's own entitlement check. If it can't be read: "free" (the cheaper
    model; the optimization itself still goes ahead)."""
    if not user_id:
        return "guest"
    try:
        return current_plan(user_id)
    except SubscriptionError:
        return "free"


def record_optimization(user_id: Optional[str], plan: str, model: str, passes: int, skipped: bool):
    """One row in optimization_log for cost tracking: plan and model only,
    never resume content. A failure is only logged."""
    client = get_supabase()
    if client is None:
        return
    try:
        client.table("optimization_log").insert({
            "user_id": user_id,
            "plan": plan,
            "model": model[:60],
            "passes": max(0, int(passes or 0)),
            "rewrite_skipped": bool(skipped),
        }).execute()
    except Exception as e:
        logging.warning(f"Optimization log failed: {type(e).__name__}")


# -----------------------------------------------------
# Status (what the app shows)
# -----------------------------------------------------

def _public_limits(values: dict) -> dict:
    return {
        "max_originals": int(values["max_originals"]),
        "max_versions": int(values["max_versions"]),
        "optimizations": int(values["optimizations"]),
        "unlimited": bool(values.get("show_unlimited")),
    }


def guest_status() -> dict:
    limits = plan_limits()
    return {
        "plan": "guest",
        "limits": {plan: _public_limits(values) for plan, values in limits.items()},
        "guest_optimizations_per_session": int(limits["guest"]["optimizations"]),
    }


def status(user_id: str) -> dict:
    row = load_entitlement(user_id)
    row, grace_started_now = start_grace_if_eligible(user_id, row)
    plan = plan_of(row)
    limits = plan_limits()
    mine = limits.get(plan, DEFAULT_LIMITS[plan])
    used = usage_used(user_id, plan == "premium")
    grace_active = in_grace(row)

    return {
        "plan": plan,
        "subscription": {
            "active": is_subscribed(row),
            "product_id": (row or {}).get("product_id"),
            "expires_at": _iso(_parse_time((row or {}).get("expires_at"))),
            "will_renew": (row or {}).get("will_renew"),
            "period_type": (row or {}).get("period_type"),
        },
        "grace": {
            "active": grace_active,
            "ends_at": _iso(_parse_time((row or {}).get("grace_ends_at"))),
            "started_now": grace_started_now,
            "show_notice": grace_active and not (row or {}).get("grace_notice_shown_at"),
        },
        "usage": {
            "optimizations_used": used,
            "optimizations_limit": int(mine["optimizations"]),
            "unlimited": bool(mine.get("show_unlimited")),
            "remaining": max(int(mine["optimizations"]) - used, 0),
            "resets_at": _iso(resets_at()),
        },
        "limits": {p: _public_limits(v) for p, v in limits.items()},
        "guest_optimizations_per_session": int(limits["guest"]["optimizations"]),
    }


# -----------------------------------------------------
# RevenueCat
# -----------------------------------------------------

def _revenuecat_key() -> Optional[str]:
    return os.getenv("REVENUECAT_SECRET_API_KEY") or None


def fetch_subscriber(app_user_id: str) -> dict:
    """RevenueCat's current state for a user (REST v1). Raises
    SubscriptionError(502) when it can't be read."""
    key = _revenuecat_key()
    if not key:
        raise SubscriptionError(503, "RevenueCat isn't configured.")
    try:
        response = httpx.get(
            f"{REVENUECAT_API}/subscribers/{app_user_id}",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=REVENUECAT_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as e:
        logging.warning(f"RevenueCat request failed: {type(e).__name__}")
        raise SubscriptionError(502, "Couldn't reach the subscription service.")
    if response.status_code != 200:
        logging.warning(f"RevenueCat returned {response.status_code}")
        raise SubscriptionError(502, "Couldn't reach the subscription service.")
    return response.json().get("subscriber") or {}


def entitlement_from_subscriber(subscriber: dict, now: Optional[datetime] = None) -> dict:
    """The entitlements row for RevenueCat's subscriber object."""
    now = now or _now()
    entitlement = (subscriber.get("entitlements") or {}).get(ENTITLEMENT_ID)
    if not entitlement:
        return {"is_premium": False, "product_id": None, "expires_at": None, "will_renew": None,
                "period_type": None, "store": None, "environment": None}

    product_id = entitlement.get("product_identifier")
    expires = _parse_time(entitlement.get("expires_date"))
    # Apple's billing grace period keeps access while payment is retried
    grace = _parse_time(entitlement.get("grace_period_expires_date"))
    if grace and (expires is None or grace > expires):
        expires = grace
    subscription = (subscriber.get("subscriptions") or {}).get(product_id) or {}
    refunded = subscription.get("refunded_at") is not None
    active = not refunded and (expires is None or expires > now)

    return {
        "is_premium": active,
        "product_id": product_id,
        "expires_at": _iso(expires),
        "will_renew": active and not subscription.get("unsubscribe_detected_at") and not subscription.get("billing_issues_detected_at"),
        "period_type": (subscription.get("period_type") or None),
        "store": (subscription.get("store") or None),
        "environment": "SANDBOX" if subscription.get("is_sandbox") else ("PRODUCTION" if subscription else None),
    }


def save_entitlement(user_id: str, values: dict):
    client = get_supabase()
    if client is None:
        raise SubscriptionError(503, "Subscriptions aren't available right now.")
    try:
        client.table("entitlements").upsert(
            {"user_id": user_id, **values, "synced_at": _iso(_now())}, on_conflict="user_id"
        ).execute()
    except Exception as e:
        if str(getattr(e, "code", "")) == "23503":
            # A user id RevenueCat knows that has no account (deleted)
            raise SubscriptionError(404, "No such account.")
        logging.warning(f"Entitlement save failed: {type(e).__name__}")
        raise SubscriptionError(503, "Couldn't save the subscription.")


def sync_user(user_id: str) -> bool:
    """Copies RevenueCat's current state into entitlements. False when
    RevenueCat isn't configured (the webhook then keeps it up to date)."""
    if not _revenuecat_key():
        return False
    save_entitlement(user_id, entitlement_from_subscriber(fetch_subscriber(user_id)))
    return True


# -----------------------------------------------------
# Webhook
# -----------------------------------------------------

def webhook_authorized(header_value: Optional[str]) -> bool:
    expected = os.getenv("REVENUECAT_WEBHOOK_AUTH") or ""
    if not expected:
        return False
    supplied = header_value or ""
    # RevenueCat sends exactly the configured value; accept it with or
    # without a "Bearer " prefix on either side
    candidates = {supplied, supplied[7:] if supplied.lower().startswith("bearer ") else "Bearer " + supplied}
    return any(hmac.compare_digest(c.encode(), expected.encode()) for c in candidates)


def _event_user_ids(event: dict) -> List[str]:
    ids: List[str] = []
    values: Iterable = [event.get("app_user_id"), event.get("original_app_user_id")]
    values = list(values) + list(event.get("aliases") or []) \
        + list(event.get("transferred_from") or []) + list(event.get("transferred_to") or [])
    for value in values:
        if is_user_id(value) and value.lower() not in ids:
            ids.append(value.lower())
    return ids


def _event_seen(event_id: str) -> bool:
    client = get_supabase()
    rows = client.table("revenuecat_events").select("id").eq("id", event_id).limit(1).execute().data
    return bool(rows)


def _record_event(event_id: str, event_type: str):
    client = get_supabase()
    client.table("revenuecat_events").upsert(
        {"id": event_id, "type": event_type[:60]}, on_conflict="id", ignore_duplicates=True
    ).execute()


def _entitlement_from_event(event: dict) -> Optional[dict]:
    """Without a RevenueCat API key: the state the event itself describes."""
    event_type = event.get("type")
    if event_type in ("EXPIRATION",):
        return {"is_premium": False, "will_renew": False}
    if ENTITLEMENT_ID not in (event.get("entitlement_ids") or []):
        return None
    expires = _parse_time(event.get("expiration_at_ms"))
    active = expires is None or expires > _now()
    return {
        "is_premium": active,
        "product_id": event.get("product_id"),
        "expires_at": _iso(expires),
        "will_renew": event_type not in ("CANCELLATION", "BILLING_ISSUE") and active,
        "period_type": (event.get("period_type") or None),
        "store": (event.get("store") or None),
        "environment": event.get("environment") if event.get("environment") in ("PRODUCTION", "SANDBOX") else None,
    }


def handle_webhook(payload: dict) -> dict:
    """Processes one RevenueCat event once. Raises SubscriptionError on a
    failure RevenueCat should retry (it retries non-2xx responses)."""
    event = payload.get("event") if isinstance(payload, dict) else None
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        raise SubscriptionError(400, "Invalid event.")
    event_id = event["id"][:200]
    event_type = str(event.get("type") or "")

    client = get_supabase()
    if client is None:
        raise SubscriptionError(503, "Subscriptions aren't available right now.")
    try:
        if _event_seen(event_id):
            return {"status": "duplicate"}
    except Exception as e:
        logging.warning(f"Webhook lookup failed: {type(e).__name__}")
        raise SubscriptionError(503, "Try again.")

    synced = 0
    if event_type != "TEST":
        for user_id in _event_user_ids(event):
            if _revenuecat_key():
                values = entitlement_from_subscriber(fetch_subscriber(user_id))
            else:
                values = _entitlement_from_event(event)
                if values is None:
                    continue
            try:
                save_entitlement(user_id, values)
                synced += 1
            except SubscriptionError as e:
                if e.status_code == 404:
                    # No account with this id (deleted); nothing to update
                    continue
                raise

    try:
        _record_event(event_id, event_type)
    except Exception as e:
        logging.warning(f"Webhook record failed: {type(e).__name__}")
        raise SubscriptionError(503, "Try again.")
    return {"status": "ok", "users": synced}
