"""OpenAI models and AI cost limits, in one place.

Each value can be overridden by an environment variable of the same name
(on Render: Environment). Per-plan optimization and saved-resume limits are
not here: they live in the Supabase table resume_limits, so they change
without a deploy.
"""

import os


def _text(name: str, default: str) -> str:
    return os.getenv(name, "").strip() or default


def _number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


# -----------------------------------------------------
# Models
# -----------------------------------------------------

# Resume structure, job keywords, the scoring rubric, role requirements
EXTRACTION_MODEL = _text("EXTRACTION_MODEL", "gpt-4o-mini")
# The fresher check on unclear job postings
CLASSIFICATION_MODEL = _text("CLASSIFICATION_MODEL", "gpt-4o-mini")
# Bullet rewrites, by plan. The plan comes from the server's own entitlement
# check, never from the app.
FREE_REWRITE_MODEL = _text("FREE_REWRITE_MODEL", "gpt-4o-mini")      # guests and free users
PREMIUM_REWRITE_MODEL = _text("PREMIUM_REWRITE_MODEL", "gpt-4o")     # Premium (and the free week)
# Local testing only: one rewrite model for everyone (e.g. scripts/run_local.sh)
REWRITE_MODEL_OVERRIDE = _text("REWRITE_MODEL", "")


def rewrite_model(plan: str) -> str:
    """The bullet-rewrite model for "guest", "free" or "premium"."""
    if REWRITE_MODEL_OVERRIDE:
        return REWRITE_MODEL_OVERRIDE
    return PREMIUM_REWRITE_MODEL if plan == "premium" else FREE_REWRITE_MODEL


# -----------------------------------------------------
# Limits
# -----------------------------------------------------

# Jobs the fresher check may classify per UTC day (~40 is normal; 500 is
# about $0.02). Counted in Supabase, so restarts don't reset it.
FRESHER_DAILY_JOB_LIMIT = int(_number("FRESHER_DAILY_JOB_LIMIT", 500))

# No rewrite when fewer than this share of the posting's required skills is
# on the resume (out of at least REWRITE_SKIP_MIN_REQUIRED); not counted
REWRITE_SKIP_BELOW_SHARE = _number("REWRITE_SKIP_BELOW_SHARE", 0.25)
REWRITE_SKIP_MIN_REQUIRED = int(_number("REWRITE_SKIP_MIN_REQUIRED", 4))

# Most rewritten bullets that may carry a [placeholder] result per resume
MAX_PLACEHOLDERS_PER_RESUME = int(_number("MAX_PLACEHOLDERS_PER_RESUME", 2))
