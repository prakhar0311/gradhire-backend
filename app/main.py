# =====================================================
# LOAD ENVIRONMENT (MUST BE FIRST)
# =====================================================

from dotenv import load_dotenv
import os

load_dotenv()


# =====================================================
# IMPORTS
# =====================================================

from fastapi import FastAPI, UploadFile, File, Query, HTTPException, Form, Request, Depends, BackgroundTasks
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from typing import Annotated, List, Optional

import pdfplumber
import io
import re
import json
import time
import logging
import threading
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from app.services.ai_optimizer import optimize_resume_ai, resume_to_text
from app.services.jobs import (
    fetch_jobs,
    compute_match_score,
    is_match_cached,
    fetch_new_grad_jobs,
    search_new_grad_jobs,
    clean_search_query,
    SEARCH_QUERY_MAX_LENGTH,
    close_client,
    AdzunaUnavailable
)
from app.services.domain_classifier import generate_job_query
from app.services.resume_pdf import render_resume, fit_resume, RenderError
from fastapi.responses import Response, JSONResponse
from app.services.supabase_client import check_connection, get_supabase
from app.services.account import delete_account, verify_user, AccountError
from app.services.job_store import save_served_jobs, ensure_job, JobStoreError
from app.services.match_store import save_matches, load_resume_for_matching, MatchStoreError
from app.services import resume_analysis, analysis_store, subscriptions
from app.services.subscriptions import SubscriptionError


# =====================================================
# APP CONFIG
# =====================================================

# Without these the app can't serve its main features; refusing to start
# makes a bad deploy fail (Render keeps the previous version running)
# instead of failing mid-request later.
REQUIRED_ENV = ("SUPABASE_URL", "SUPABASE_SECRET_KEY", "OPENAI_API_KEY", "ADZUNA_APP_ID", "ADZUNA_API_KEY")
# Only account deletion's Apple token revocation needs these
OPTIONAL_ENV = ("APPLE_TEAM_ID", "APPLE_CLIENT_ID", "APPLE_SIGNIN_KEY_ID", "APPLE_SIGNIN_PRIVATE_KEY")


def check_environment():
    missing = [name for name in REQUIRED_ENV if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")
    missing_optional = [name for name in OPTIONAL_ENV if not os.getenv(name)]
    if missing_optional:
        logging.warning(f"Apple token revocation disabled; missing: {', '.join(missing_optional)}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_environment()
    yield
    await close_client()


app = FastAPI(
    title="GradHire API",
    description="AI-powered resume optimization and job matching backend",
    version="1.0.0",
    lifespan=lifespan
)


@app.exception_handler(SubscriptionError)
async def subscription_error_handler(request: Request, e: SubscriptionError):
    # The code is in X-Error-Code (like other coded errors) and the body,
    # with the details the app shows (limit, used, max, resets_at)
    headers = {"X-Error-Code": e.code} if e.code else None
    content = {"detail": e.message}
    if e.code:
        content["code"] = e.code
    content.update(e.extra)
    return JSONResponse(status_code=e.status_code, content=content, headers=headers)

# =====================================================
# REQUEST SIZE LIMIT
# =====================================================
# Bodies are otherwise read in full before any endpoint check (multipart
# uploads included). The largest real request is a 5 MB PDF upload.

MAX_BODY_BYTES = 6 * 1024 * 1024


class BodyTooLarge(Exception):
    pass


class BodySizeLimit:

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        try:
            declared = int(headers.get(b"content-length", b"0"))
        except ValueError:
            declared = 0
        if declared > self.max_bytes:
            return await self._reject(send)

        # No (or a false) Content-Length: count what actually arrives
        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise BodyTooLarge()
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if not started:
                await self._reject(send)

    @staticmethod
    async def _reject(send):
        body = b'{"detail":"This request is too large."}'
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


app.add_middleware(BodySizeLimit, max_bytes=MAX_BODY_BYTES)


MAX_FILE_SIZE = 5 * 1024 * 1024
# A resume is a page or two; longer PDFs are read only this far
MAX_PDF_PAGES = 10
ALLOWED_COUNTRIES = {"in", "us"}
ALLOWED_MAX_DAYS = {1, 3, 7, 30}


# =====================================================
# RATE LIMITING (in-memory; fine for a single instance)
# =====================================================

AI_PER_MINUTE = 5          # Optimizations per signed-in user per minute
# Signed-in users' real limit is their plan's monthly allowance
# (public.resume_limits); this only stops a runaway client
AI_PER_DAY = 100           # Optimizations per signed-in user per day
# Guests are counted per IP. Students often share one (campus Wi-Fi), so
# the IP limits are higher than one person's.
AI_PER_IP_MINUTE = 15
AI_PER_IP_DAY = 100
AI_GLOBAL_PER_DAY = 500    # Hard cap on OpenAI calls per day across all users
GENERAL_PER_MINUTE = 30    # Other endpoints, per user per minute
# Matching a resume makes 7 Adzuna calls when it isn't cached
MATCH_PER_HOUR = 20
MATCH_PER_DAY = 60
# Re-scoring a PDF choice (/resume/render) can make two small AI calls
SCORE_PER_MINUTE = 20
SCORE_PER_DAY = 300
SCORE_GLOBAL_PER_DAY = 5000
# "Do you have these skills?" re-scoring (premium; not counted monthly)
CONFIRM_PER_DAY = 40

MINUTE = 60
HOUR = 60 * 60
DAY = 24 * 60 * 60


class RateLimiter:

    def __init__(self):
        self._hits = defaultdict(deque)
        self._calls = 0
        # Sync dependencies run in the thread pool, so checks can overlap
        self._lock = threading.Lock()

    def _prune(self, key, window, now):
        hits = self._hits[key]
        while hits and now - hits[0] >= window:
            hits.popleft()
        return hits

    def check(self, rules):
        """rules: [(key, limit, window, message)]. Records a hit only if every
        rule passes; otherwise raises 429 with the first failing rule's message."""
        with self._lock:
            now = time.monotonic()

            for key, limit, window, message in rules:
                if len(self._prune(key, window, now)) >= limit:
                    raise HTTPException(429, message)

            for key, _, _, _ in rules:
                self._hits[key].append(now)

            self._calls += 1
            if self._calls % 1000 == 0:
                self._cleanup(now)

    def _cleanup(self, now):
        # Drop idle keys so memory doesn't grow with every IP ever seen
        for key in list(self._hits):
            if not self._hits[key] or now - self._hits[key][-1] >= DAY:
                del self._hits[key]


limiter = RateLimiter()


# Render sits behind Cloudflare, which sets these from the connection itself
# and overwrites any value a client sends. X-Forwarded-For can't be trusted:
# Render appends to whatever the client put there.
TRUSTED_IP_HEADERS = ("cf-connecting-ip", "true-client-ip")
_ip_source_logged = False


def client_ip(request: Request) -> str:
    global _ip_source_logged
    source, ip = "x-forwarded-for", None
    for header in TRUSTED_IP_HEADERS:
        value = request.headers.get(header, "").strip()
        if value:
            source, ip = header, value
            break

    if ip is None:
        # Fallback (e.g. running locally): first entry, spoofable; the global
        # daily AI cap is the backstop
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            ip = forwarded.split(",")[0].strip()
        else:
            source, ip = "connection", request.client.host if request.client else "unknown"

    # Once per process, which header is in use (the name only, never the IP)
    if not _ip_source_logged:
        _ip_source_logged = True
        logging.warning(f"Client IP source: {source}")

    return ip[:64]


def enforce_ai_limits(request: Request, user_id: Optional[str] = None):
    """Signed-in users (verified token) have their own limit; guests share
    a larger one per IP."""
    if user_id:
        key, per_minute, per_day = f"user:{user_id}", AI_PER_MINUTE, AI_PER_DAY
    else:
        key, per_minute, per_day = f"ip:{client_ip(request)}", AI_PER_IP_MINUTE, AI_PER_IP_DAY
    limiter.check([
        (f"ai-min:{key}", per_minute, MINUTE,
         "Too many requests. Please wait a minute and try again."),
        (f"ai-day:{key}", per_day, DAY,
         "You've reached today's limit for AI optimizations. Please try again tomorrow."),
        ("ai-global-day", AI_GLOBAL_PER_DAY, DAY,
         "AI optimization is busy right now. Please try again later."),
    ])


def enforce_ip_ai_limits(request: Request):
    """For dependencies: only the request, so no client-supplied user id."""
    enforce_ai_limits(request)


def verified_user_id(request: Request) -> Optional[str]:
    """The signed-in user's id from a valid Bearer token, else None."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer ") or len(auth_header) < 20:
        return None
    try:
        return str(verify_user(auth_header[7:].strip()).id)
    except AccountError:
        return None


def enforce_match_limits(request: Request, user_id: Optional[str]):
    """Uncached resume matching, per user (or IP for guests), so the shared
    Adzuna quota can't be used up by one client."""
    key = f"user:{user_id}" if user_id else f"ip:{client_ip(request)}"
    limiter.check([
        (f"match-hour:{key}", MATCH_PER_HOUR, HOUR,
         "You've refreshed matches a lot. Please try again in a little while."),
        (f"match-day:{key}", MATCH_PER_DAY, DAY,
         "You've reached today's limit for job matching. Please try again tomorrow."),
    ])


def score_allowed(request: Request, user_id: Optional[str]) -> bool:
    """Whether a rendered PDF may be re-scored. Over the limit, the PDF is
    still returned, just without a fresh score."""
    key = f"user:{user_id}" if user_id else f"ip:{client_ip(request)}"
    try:
        limiter.check([
            (f"score-min:{key}", SCORE_PER_MINUTE, MINUTE, ""),
            (f"score-day:{key}", SCORE_PER_DAY, DAY, ""),
            ("score-global-day", SCORE_GLOBAL_PER_DAY, DAY, ""),
        ])
        return True
    except HTTPException:
        return False


def enforce_general_limits(request: Request):
    ip = client_ip(request)
    limiter.check([
        (f"general-min:{ip}", GENERAL_PER_MINUTE, MINUTE,
         "Too many requests. Please wait a minute and try again."),
    ])


logging.basicConfig(level=logging.WARNING)


# =====================================================
# REQUEST MODELS
# =====================================================

class OptimizeRequest(BaseModel):
    resume_text: str = Field(..., min_length=50)
    job_description: str = Field(..., min_length=20)


class AnalyzeRequest(BaseModel):
    resume_text: str = Field(..., min_length=1, max_length=30000)
    job_description: str = Field(..., min_length=1, max_length=20000)
    # Signed-in users: the saved resume and the job, so the result is stored
    resume_id: Optional[str] = Field(None, max_length=36)
    job_id: Optional[str] = Field(None, max_length=36)
    # When the job's summary lists no requirements, the resume is tailored to
    # the role's usual ones, read from these
    job_title: Optional[str] = Field(None, max_length=200)
    job_company: Optional[str] = Field(None, max_length=200)
    job_type: Optional[str] = Field(None, max_length=40)

    def role(self) -> Optional[str]:
        return resume_analysis.role_line(self.job_title, self.job_company, self.job_type)

    def has_pasted_requirements(self) -> bool:
        """The app adds requirements the user pasted under this heading."""
        return PASTED_REQUIREMENTS_HEADING in self.job_description


# Must match OptimizeResumeViewModel.jobText in the app
PASTED_REQUIREMENTS_HEADING = "\n\nRequirements (from the full posting):\n"


class ConfirmSkillsRequest(AnalyzeRequest):
    # [{"name": "Docker", "item": {"section": "projects", "index": 0}}]; item optional
    confirmed: List[dict] = Field(..., min_length=1, max_length=10)


class ResumeMatchRequest(BaseModel):
    resume_id: str = Field(..., max_length=36)
    country: str = Field("in", max_length=4)


class DeleteAccountRequest(BaseModel):
    # Fresh Sign in with Apple authorization code, used to revoke Apple tokens
    apple_authorization_code: Optional[str] = Field(None, max_length=2048)


class EnsureJobRequest(BaseModel):
    # The job as the app received it from /jobs/*; the id must match the URL
    id: str = Field(..., min_length=36, max_length=36)
    title: str = Field(..., min_length=1, max_length=1000)
    company: Optional[str] = Field(None, max_length=1000)
    location: Optional[str] = Field(None, max_length=1000)
    description: Optional[str] = Field(None, max_length=50000)
    applyURL: str = Field(..., min_length=10, max_length=2048)
    postedAt: Optional[str] = Field(None, max_length=64)


class ScoreRequest(BaseModel):
    job_description: str = Field(..., min_length=1, max_length=20000)
    resume_texts: List[Annotated[str, Field(max_length=30000)]] = Field(..., min_length=1, max_length=4)


# =====================================================
# OPTIMIZED RESUME SHAPE (shared by optimize + download)
# =====================================================

def build_resume_data(optimized: dict) -> dict:

    # Nothing is filled in: a missing name or contact stays missing
    data = {
        "name": optimized.get("name") or "",
        "contact": optimized.get("contact") or "",
        "summary": optimized.get("summary") or "",
        "skills": optimized.get("skills") or [],
        "experience": optimized.get("experience") or [],
        "projects": optimized.get("projects") or [],
        "education": optimized.get("education") or [],
        "certifications": optimized.get("certifications") or [],
        "achievements": optimized.get("achievements") or [],
    }
    for field in ("phone", "email", "linkedin", "github", "portfolio", "city"):
        data[field] = optimized.get(field) or ""
    return data


# =====================================================
# TEXT NORMALIZATION
# =====================================================

def normalize_text(text: str) -> str:

    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    text = re.sub(r'\s+', ' ', text)

    return text.lower().strip()


# =====================================================
# INDUSTRY-GRADE RESUME VALIDATION (GradHire)
# =====================================================

TECH_KEYWORDS = {

    # languages
    "python", "java", "javascript", "typescript", "c++", "c#", "go", "swift",
    "kotlin", "rust", "matlab", "r",

    # web
    "react", "angular", "vue", "node", "express", "html", "css",
    "frontend", "backend", "fullstack",

    # database
    "sql", "mysql", "postgresql", "mongodb", "firebase", "redis",

    # cloud / devops
    "aws", "azure", "gcp", "docker", "kubernetes", "jenkins",
    "ci/cd", "devops",

    # mobile
    "ios", "android", "flutter", "react native",

    # AI/ML
    "machine learning", "deep learning", "pytorch", "tensorflow",
    "scikit", "neural network", "nlp", "computer vision",
    "huggingface",

    # tools / backend
    "git", "github", "api", "rest", "fastapi", "flask", "django",

    # data
    "pandas", "numpy", "data analysis", "data science"
}


RESUME_SECTION_KEYWORDS = {

    "education",
    "experience",
    "projects",
    "skills",
    "technical skills",
    "work experience",
    "academic projects",
    "internship",
    "summary"
}


NON_RESUME_KEYWORDS = {

    "invoice",
    "receipt",
    "boarding pass",
    "ticket",
    "payment receipt",
    "bank statement"
}


MIN_WORD_COUNT = 120


def is_valid_resume(text: str) -> bool:

    if not text:
        return False

    text_lower = normalize_text(text)

    words = text_lower.split()

    # Minimum length check
    if len(words) < MIN_WORD_COUNT:
        return False


    # Must contain resume sections
    has_section = any(
        keyword in text_lower
        for keyword in RESUME_SECTION_KEYWORDS
    )

    if not has_section:
        return False


    # Must contain tech keywords
    tech_matches = sum(
        keyword in text_lower
        for keyword in TECH_KEYWORDS
    )

    if tech_matches < 2:
        return False


    # Reject obvious non-resumes
    non_resume_matches = sum(
        keyword in text_lower
        for keyword in NON_RESUME_KEYWORDS
    )

    if non_resume_matches >= 2:
        return False


    # Must contain core resume sections (important for fresh grads)
    core_sections = [

        "education",
        "projects",
        "experience",
        "internship"
    ]

    has_core = any(
        section in text_lower
        for section in core_sections
    )

    if not has_core:
        return False


    return True


# =====================================================
# PDF EXTRACTION
# =====================================================

async def extract_resume_text(file: UploadFile) -> str:

    if not file.filename:
        raise HTTPException(400, "Missing file")

    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF resumes are allowed")

    # Read at most one byte past the limit, never the whole upload
    content = await file.read(MAX_FILE_SIZE + 1)

    if not content:
        raise HTTPException(400, "Empty file")

    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(400, "This PDF is larger than 5 MB. Upload a smaller file.")

    # Parsing is CPU work: keep it off the event loop so one PDF can't
    # stall every other request
    text = await run_in_threadpool(read_pdf_text, content)

    # Almost no text: a scanned image or a photo of a resume
    if len(text.split()) < 15:
        raise HTTPException(
            400,
            "This PDF looks like a scanned image, so its text can't be read. "
            "Export your resume as a text-based PDF (for example from Word or Google Docs) and try again."
        )

    if not is_valid_resume(text):

        raise HTTPException(
            400,
            "This document does not appear to be a resume"
        )

    return text


def read_pdf_text(content: bytes) -> str:
    """The text of the first MAX_PDF_PAGES pages. Raises a 400 with a clear
    message for unreadable or password-protected files."""

    try:

        text = ""

        with pdfplumber.open(io.BytesIO(content)) as pdf:

            if len(pdf.pages) == 0:
                raise HTTPException(400, "Invalid PDF")

            for page in pdf.pages[:MAX_PDF_PAGES]:

                extracted = page.extract_text()

                if extracted:
                    text += extracted + "\n"

    except HTTPException:
        raise

    except Exception as e:

        logging.error(f"PDF extraction failed: {type(e).__name__}")

        # pdfplumber wraps pdfminer's PDFPasswordIncorrect / PDFEncryptionError
        causes = [e, e.__cause__] + [a for a in getattr(e, "args", ()) if isinstance(a, BaseException)]
        names = " ".join(type(c).__name__ for c in causes if c is not None).lower()
        if "password" in names or "encrypt" in names:
            raise HTTPException(400, "This PDF is password-protected. Remove the password and upload it again.")

        raise HTTPException(400, "Invalid PDF file")

    return text


# =====================================================
# ROOT
# =====================================================

@app.get("/")
def root():

    return {
        "status": "ok",
        "service": "GradHire backend",
        "version": "1.0"
    }


# =====================================================
# SUPABASE HEALTH CHECK
# =====================================================

@app.get("/health/supabase", dependencies=[Depends(enforce_general_limits)])
async def supabase_health():

    # The Supabase client is synchronous; keep it off the event loop
    result = await run_in_threadpool(check_connection)

    if not result["ok"]:
        # The reason (e.g. an invalid key) is in the logs, not the response
        raise HTTPException(503, "Supabase is unreachable.")

    return {"supabase": "ok", "jobs_table": "reachable"}


# =====================================================
# DELETE ACCOUNT
# =====================================================

@app.delete("/account", dependencies=[Depends(enforce_general_limits)])
async def delete_account_endpoint(
    request: Request,
    body: Optional[DeleteAccountRequest] = None
):

    auth_header = request.headers.get("authorization", "")

    if not auth_header.lower().startswith("bearer ") or len(auth_header) < 20:
        raise HTTPException(401, "Please sign in to delete your account.")

    access_token = auth_header[7:].strip()
    apple_code = body.apple_authorization_code if body else None

    try:
        return await run_in_threadpool(delete_account, access_token, apple_code)
    except AccountError as e:
        raise HTTPException(e.status_code, e.message)


# =====================================================
# ENSURE A JOB EXISTS (before the app tracks it)
# =====================================================
# The app saves applications straight to Supabase; this is only called when
# that fails because the job isn't in the shared jobs table yet.

@app.post("/jobs/ensure", dependencies=[Depends(enforce_general_limits)])
async def ensure_job_endpoint(request: Request, body: EnsureJobRequest):

    auth_header = request.headers.get("authorization", "")

    if not auth_header.lower().startswith("bearer ") or len(auth_header) < 20:
        raise HTTPException(401, "Please sign in to track jobs.")

    try:
        await run_in_threadpool(verify_user, auth_header[7:].strip())
        return await run_in_threadpool(ensure_job, body.model_dump())
    except AccountError as e:
        raise HTTPException(e.status_code, e.message)
    except JobStoreError as e:
        raise HTTPException(e.status_code, e.message)


# =====================================================
# UPLOAD RESUME
# =====================================================

@app.post("/resume/upload", dependencies=[Depends(enforce_general_limits)])
async def upload_resume(file: UploadFile = File(...)):

    text = await extract_resume_text(file)

    return {
        "filename": file.filename,
        "status": "resume validated",
        "text": text
    }


# =====================================================
# JOB SEARCH
# =====================================================

@app.post("/jobs/from-resume", dependencies=[Depends(enforce_general_limits)])
async def jobs_from_resume(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    country: str = Query("in"),
    # Set by signed-in users whose resume is saved to their account; the
    # matches are then stored for the dashboard
    resume_id: Optional[str] = Form(None, max_length=36)
):

    if country not in ALLOWED_COUNTRIES:
        raise HTTPException(400, "Unsupported country")

    text = await extract_resume_text(file)

    query = generate_job_query(text)

    if not is_match_cached(query, country, text):
        enforce_match_limits(request, await run_in_threadpool(verified_user_id, request))

    try:

        # fetch_jobs already falls back to generic entry-level queries
        jobs = await fetch_jobs(
            query=query,
            country=country,
            resume_text=text
        )

        # Keep the shared jobs table in step with what users can track, and
        # store the matches when the resume is saved to the user's account
        auth_header = request.headers.get("authorization", "")
        if resume_id and auth_header.lower().startswith("bearer "):
            background_tasks.add_task(save_matches, auth_header[7:].strip(), resume_id, jobs)
        else:
            background_tasks.add_task(save_served_jobs, jobs)

        return jobs

    except AdzunaUnavailable:

        raise HTTPException(503, "Job search is temporarily unavailable. Please try again.")

    except Exception as e:

        logging.error(f"Job fetch failed: {type(e).__name__}")

        raise HTTPException(500, "Could not load jobs. Please try again.")


# Matches for a resume saved to the user's account, using its stored text
# (no PDF upload). Jobs scored before keep their stored score.
@app.post("/jobs/for-resume", dependencies=[Depends(enforce_general_limits)])
async def jobs_for_resume(
    request: Request,
    body: ResumeMatchRequest,
    background_tasks: BackgroundTasks
):

    if body.country not in ALLOWED_COUNTRIES:
        raise HTTPException(400, "Unsupported country")

    auth_header = request.headers.get("authorization", "")

    if not auth_header.lower().startswith("bearer ") or len(auth_header) < 20:
        raise HTTPException(401, "Please sign in to see your matches.")

    access_token = auth_header[7:].strip()

    try:
        user = await run_in_threadpool(verify_user, access_token)
        text, stored = await run_in_threadpool(load_resume_for_matching, user.id, body.resume_id)
    except AccountError as e:
        raise HTTPException(e.status_code, e.message)
    except MatchStoreError as e:
        raise HTTPException(e.status_code, e.message)
    except Exception as e:
        logging.error(f"Loading resume for matching failed: {type(e).__name__}")
        raise HTTPException(500, "Could not load your matches. Please try again.")

    query = generate_job_query(text)
    if not is_match_cached(query, body.country, text):
        enforce_match_limits(request, str(user.id))

    try:

        fetched = await fetch_jobs(
            query=query,
            country=body.country,
            resume_text=text
        )

        # Copies: fetch_jobs results are cached and shared between requests
        jobs = []
        for job in fetched:
            job = dict(job)
            previous = stored.get(job.get("id"))
            if previous:
                job["matchScore"] = previous["match_score"]
                job["matchedSkills"] = previous.get("matched_skills") or job.get("matchedSkills") or []
                job["missingSkills"] = previous.get("missing_skills") or job.get("missingSkills") or []
            jobs.append(job)

        background_tasks.add_task(save_matches, access_token, body.resume_id, jobs)

        return jobs

    except AdzunaUnavailable:

        raise HTTPException(503, "Job search is temporarily unavailable. Please try again.")

    except Exception as e:

        logging.error(f"Resume match failed: {type(e).__name__}")

        raise HTTPException(500, "Could not load jobs. Please try again.")


@app.get("/jobs/new-grad", dependencies=[Depends(enforce_general_limits)])
async def new_grad_jobs(
    background_tasks: BackgroundTasks,
    country: str = Query("in"),
    page: int = Query(1, ge=1, le=50),
    max_days: Optional[int] = Query(None),
    q: Optional[str] = Query(None, max_length=SEARCH_QUERY_MAX_LENGTH)
):

    if country not in ALLOWED_COUNTRIES:
        raise HTTPException(400, "Unsupported country")

    if max_days is not None and max_days not in ALLOWED_MAX_DAYS:
        raise HTTPException(400, "Unsupported max_days")

    query = None

    if q is not None:
        query = clean_search_query(q)
        if query is None:
            raise HTTPException(422, "Search needs at least 2 letters or numbers")

    try:

        if query:
            result = await search_new_grad_jobs(query=query, country=country, page=page, max_days=max_days)
        else:
            result = await fetch_new_grad_jobs(country=country, page=page, max_days=max_days)

        background_tasks.add_task(save_served_jobs, result["jobs"], True)

        return result

    except AdzunaUnavailable:

        raise HTTPException(503, "Job search is temporarily unavailable. Please try again.")

    except Exception as e:

        logging.error(f"New grad fetch failed: {type(e).__name__}")

        raise HTTPException(500, "Could not load jobs. Please try again.")


# =====================================================
# RESUME OPTIMIZATION
# =====================================================

@app.post("/resume/optimize", dependencies=[Depends(enforce_ip_ai_limits)])
async def optimize_resume(request: OptimizeRequest):

    try:

        # OpenAI's client is synchronous; keep it off the event loop
        result = await run_in_threadpool(
            optimize_resume_ai,
            request.resume_text,
            request.job_description
        )

        improved_bullets = []

        for job in result.get("experience", []):

            improved_bullets.extend(job.get("bullets", []))

        optimized_resume = build_resume_data(result)

        return {

            "missing_skills": result.get("missing_skills", [])[:10],

            "improved_bullets": improved_bullets[:5],

            "ats_keywords": result.get("skills", [])[:10],

            # The exact resume shown/scored/downloaded by the app
            "optimized_resume": optimized_resume,

            "optimized_resume_text": resume_to_text(optimized_resume)
        }

    except Exception as e:

        logging.error(f"Optimize failed: {type(e).__name__}")

        raise HTTPException(
            status_code=500,
            detail="Resume optimization failed"
        )


# =====================================================
# RESUME ANALYSIS + OPTIMIZATION (Optimize screen, v2)
# =====================================================
# Two steps so the app's progress is real: /resume/analysis (job keywords,
# matched vs missing, the original's score) then /resume/optimize-v2
# (rewritten bullets, the optimized resume and its score). Signed-in users'
# results are stored per (resume, job) and reused while the text is the
# same. /resume/optimize stays as it was for older app versions.

def _structure_hash(resume_text: str) -> str:
    return resume_analysis.content_hash("structure", resume_analysis.ANALYSIS_VERSION, resume_text.strip())


def _stored_structure(context, body) -> Optional[dict]:
    if not context:
        return None
    return analysis_store.load_structure(context[0], body.resume_id, _structure_hash(body.resume_text))


def _save_structure_later(background_tasks: BackgroundTasks, context, body, structure: Optional[dict], stored: Optional[dict]):
    if context and structure and stored is None:
        background_tasks.add_task(
            analysis_store.save_structure, context[0], body.resume_id, _structure_hash(body.resume_text), structure
        )


def _account_context(request: Request, body: AnalyzeRequest):
    """(user_id, resume_hash, job_hash) when the result can be stored, else None."""
    auth_header = request.headers.get("authorization", "")
    if not (body.resume_id and body.job_id and auth_header.lower().startswith("bearer ")):
        return None
    try:
        user = verify_user(auth_header[7:].strip())
    except AccountError:
        return None
    if not analysis_store.owns_resume(user.id, body.resume_id):
        return None
    return (
        str(user.id),
        resume_analysis.content_hash(body.resume_text.strip()),
        resume_analysis.content_hash(body.job_description.strip()),
    )


def _stored_result(context, body: AnalyzeRequest) -> Optional[dict]:
    """A result made before for this resume and job (signed-in users)."""
    if not context:
        return None
    return analysis_store.load(
        context[0], body.resume_id, body.job_id, context[1], context[2], resume_analysis.ANALYSIS_VERSION,
        # Reopening a job the user pasted requirements for shows that result
        accept_pasted=not body.has_pasted_requirements(),
    )


def _free_redo(context, body: AnalyzeRequest) -> bool:
    """Redoing a result made from the role's usual requirements with ones
    the user pasted is free, once per resume and job."""
    if not (context and body.has_pasted_requirements()):
        return False
    return analysis_store.has_inferred_result(
        context[0], body.resume_id, body.job_id, context[1], resume_analysis.ANALYSIS_VERSION
    )


def _analysis_error(e: Exception):
    if isinstance(e, resume_analysis.AnalysisError):
        headers = {"X-Error-Code": e.code} if e.code else None
        return HTTPException(422, e.message, headers=headers)
    logging.error(f"Resume analysis failed: {type(e).__name__}")
    return HTTPException(500, "Resume analysis failed. Please try again.")


@app.post("/resume/analysis", dependencies=[Depends(enforce_general_limits)])
async def resume_analysis_endpoint(request: Request, body: AnalyzeRequest, background_tasks: BackgroundTasks):

    context = await run_in_threadpool(_account_context, request, body)
    role = body.role()

    stored = await run_in_threadpool(_stored_result, context, body)
    if stored:
        return {"analysis": {k: stored[k] for k in ("version", "keywords", "missing_skills", "score_before")},
                "result": stored}

    if not resume_analysis.is_cached("analysis", body.resume_text, body.job_description, role):
        # Only checked here; the optimization is counted when the rewrite
        # runs, so one that fails or is left half-way never counts
        user_id = context[0] if context else await run_in_threadpool(verified_user_id, request)
        enforce_ai_limits(request, user_id)
        if user_id and not await run_in_threadpool(_free_redo, context, body):
            await run_in_threadpool(subscriptions.check_optimization_left, user_id)

    stored_structure = await run_in_threadpool(_stored_structure, context, body)
    try:
        analysis = await run_in_threadpool(
            resume_analysis.analyze, body.resume_text, body.job_description, stored_structure, role
        )
    except Exception as e:
        raise _analysis_error(e)

    _save_structure_later(background_tasks, context, body, analysis.get("_structure"), stored_structure)
    return {"analysis": resume_analysis.public_analysis(analysis), "result": None}


@app.post("/resume/optimize-v2", dependencies=[Depends(enforce_general_limits)])
async def resume_optimize_v2(request: Request, body: AnalyzeRequest, background_tasks: BackgroundTasks):

    context = await run_in_threadpool(_account_context, request, body)
    role = body.role()

    stored = await run_in_threadpool(_stored_result, context, body)
    if stored:
        return stored

    # One optimization counts here, when the result is made
    user_id, charge = None, None
    if not resume_analysis.is_cached("optimized", body.resume_text, body.job_description, role):
        user_id = context[0] if context else await run_in_threadpool(verified_user_id, request)
        if not resume_analysis.is_cached("analysis", body.resume_text, body.job_description, role):
            enforce_ai_limits(request, user_id)  # a direct call, with no analysis first
        if user_id and not await run_in_threadpool(_free_redo, context, body):
            charge = await run_in_threadpool(subscriptions.consume_optimization, user_id)

    stored_structure = await run_in_threadpool(_stored_structure, context, body)
    try:
        result = await run_in_threadpool(
            resume_analysis.optimize, body.resume_text, body.job_description, stored_structure, role
        )
    except Exception as e:
        # Nothing was delivered, so it doesn't count
        await run_in_threadpool(subscriptions.refund_optimization, user_id, charge)
        raise _analysis_error(e)

    if await request.is_disconnected():
        # The app left (cancelled) before the result: it doesn't count
        await run_in_threadpool(subscriptions.refund_optimization, user_id, charge)
        return Response(status_code=499)

    public = resume_analysis.public_result(result)
    if body.has_pasted_requirements():
        public["requirements_pasted"] = True
    if context:
        background_tasks.add_task(
            analysis_store.save, context[0], body.resume_id, body.job_id,
            context[1], context[2], resume_analysis.ANALYSIS_VERSION, public
        )

    return public


# "Do you have these skills?" (Premium): adds only what the user confirmed,
# re-scores the same way, and replaces the stored result for this
# (resume, job). Not counted toward the monthly optimizations; it has its
# own daily limit.
@app.post("/resume/confirm-skills", dependencies=[Depends(enforce_general_limits)])
async def resume_confirm_skills(request: Request, body: ConfirmSkillsRequest, background_tasks: BackgroundTasks):

    context = await run_in_threadpool(_account_context, request, body)
    user_id = context[0] if context else await run_in_threadpool(verified_user_id, request)
    await run_in_threadpool(subscriptions.require_premium, user_id, "skills_checklist")

    limiter.check([
        (f"ai-min:user:{user_id}", AI_PER_MINUTE, MINUTE,
         "Too many requests. Please wait a minute and try again."),
        (f"confirm-day:user:{user_id}", CONFIRM_PER_DAY, DAY,
         "You've updated skills a lot today. Please try again tomorrow."),
        ("ai-global-day", AI_GLOBAL_PER_DAY, DAY,
         "AI optimization is busy right now. Please try again later."),
    ])

    confirmed = []
    for entry in body.confirmed:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise HTTPException(422, "Invalid skills.")
        item = entry.get("item") if isinstance(entry.get("item"), dict) else None
        if item is not None:
            try:
                item = {"section": str(item.get("section")), "index": int(item.get("index"))}
            except (TypeError, ValueError):
                item = None
        confirmed.append({"name": entry["name"][:40], "item": item})

    stored_structure = await run_in_threadpool(_stored_structure, context, body)
    try:
        result = await run_in_threadpool(
            resume_analysis.confirm_skills, body.resume_text, body.job_description, confirmed, stored_structure,
            body.role()
        )
    except Exception as e:
        raise _analysis_error(e)

    public = resume_analysis.public_result(result)
    if body.has_pasted_requirements():
        public["requirements_pasted"] = True
    if context:
        background_tasks.add_task(
            analysis_store.save, context[0], body.resume_id, body.job_id,
            context[1], context[2], resume_analysis.ANALYSIS_VERSION, public
        )
    return public


# =====================================================
# SCORE RESUMES (same logic as job matching)
# =====================================================

@app.post("/resume/score", dependencies=[Depends(enforce_general_limits)])
async def score_resumes(request: ScoreRequest):

    # compute_match_score is the exact function used when matching jobs,
    # so "before" and "after" are scored identically.
    # CPU work: off the event loop
    def scores():
        return [compute_match_score(text, request.job_description) for text in request.resume_texts]

    return {"scores": await run_in_threadpool(scores)}


# =====================================================
# DOWNLOAD OPTIMIZED RESUME
# =====================================================

@app.post("/resume/download", dependencies=[Depends(enforce_general_limits)])
async def download_resume(
    request: Request,
    file: UploadFile = File(...),
    job_description: str = Form(...),
    optimized_resume: Optional[str] = Form(None)
):

    if not job_description.strip():
        raise HTTPException(400, "Missing job description")

    content = await file.read(MAX_FILE_SIZE + 1)

    if not content:
        raise HTTPException(400, "Empty file")

    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(400, "This PDF is larger than 5 MB. Upload a smaller file.")

    resume_text = (await run_in_threadpool(read_pdf_text, content)).strip()

    if not resume_text:
        raise HTTPException(400, "Could not extract text from PDF")

    # Prefer the resume the app already showed and scored; older app
    # versions don't send it, so fall back to optimizing again.
    provided = None

    if optimized_resume:
        try:
            parsed = json.loads(optimized_resume)
            if isinstance(parsed, dict):
                provided = parsed
        except ValueError:
            logging.warning("Ignoring invalid optimized_resume payload")

    # Only an older app (no optimized_resume) makes this endpoint call OpenAI
    if provided is None:
        enforce_ai_limits(request)

    try:

        if provided is not None:
            optimized = provided
        else:
            optimized = await run_in_threadpool(
                optimize_resume_ai,
                resume_text,
                job_description
            )

        # The same one-page renderer as /resume/render
        pdf_bytes, report = await run_in_threadpool(render_resume, build_resume_data(optimized))
        return _pdf_response(pdf_bytes, report)

    except RenderError as e:
        raise HTTPException(422, e.message)

    except Exception as e:

        logging.error(f"Resume generation failed: {type(e).__name__}")

        raise HTTPException(
            status_code=500,
            detail="Failed to generate optimized resume"
        )


# =====================================================
# RENDER A RESUME (one-page PDF from structured data)
# =====================================================
# No AI and no upload: the app sends the structured resume (from the
# optimization result) and optionally which jobs, projects and sections to
# include. The response is the PDF; X-Resume-Layout says what was left out
# to fit one page.

MAX_RENDER_JSON = 60000


class RenderRequest(BaseModel):
    resume: dict
    keywords: List[str] = Field(default_factory=list, max_length=40)
    include: Optional[dict] = None
    # With the job description, the response also scores this exact PDF
    job_description: Optional[str] = Field(None, max_length=20000)


def _pdf_response(pdf_bytes: bytes, report: dict, score: Optional[dict] = None) -> Response:
    headers = {
        "Content-Disposition": 'attachment; filename="resume.pdf"',
        # ASCII-only JSON, so names with accents survive the header
        "X-Resume-Layout": json.dumps(report, ensure_ascii=True, separators=(",", ":")),
    }
    if score:
        headers["X-Resume-Score"] = json.dumps(score, ensure_ascii=True, separators=(",", ":"))
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


def _score_choice(resume: dict, job_description: str, include: Optional[dict]) -> dict:
    """The detailed score of the PDF for the user's own choice."""
    keywords = resume_analysis.read_job_keywords(job_description.strip())
    data = fit_resume(resume, [k["name"] for k in keywords], include)[0]
    score = resume_analysis.score_resume(data, keywords, job_description.strip())
    score.pop("presence", None)
    return score


RESUME_TEXT_FIELDS = ("name", "contact", "summary", "phone", "email", "linkedin", "github", "portfolio", "city")
RESUME_LIST_FIELDS = ("skills", "experience", "projects", "education", "certifications", "achievements")


def _is_well_formed(resume: dict) -> bool:
    """Text fields are text and sections are lists (a wrong type is the
    client's mistake: a 422, not a 500)."""
    return all(resume.get(f) is None or isinstance(resume[f], str) for f in RESUME_TEXT_FIELDS) \
        and all(resume.get(f) is None or isinstance(resume[f], list) for f in RESUME_LIST_FIELDS)


@app.post("/resume/render", dependencies=[Depends(enforce_general_limits)])
async def render_resume_endpoint(request: Request, body: RenderRequest):

    if len(json.dumps(body.resume)) > MAX_RENDER_JSON:
        raise HTTPException(413, "This resume is too large to render.")

    if not _is_well_formed(body.resume):
        raise HTTPException(422, "This resume couldn't be read. Please optimize it again.")

    include = body.include
    if include is not None:
        # "Edit what's included" is a Premium feature
        await run_in_threadpool(
            subscriptions.require_premium, await run_in_threadpool(verified_user_id, request), "edit_included"
        )
        try:
            include = {
                "experience": [int(i) for i in include.get("experience", [])][:20],
                "projects": [int(i) for i in include.get("projects", [])][:20],
                "certifications": bool(include.get("certifications", True)),
                "achievements": bool(include.get("achievements", True)),
                "coursework": bool(include.get("coursework", True)),
            }
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(422, "Invalid choice of sections.")

    resume = build_resume_data(body.resume)
    try:
        pdf_bytes, report = await run_in_threadpool(render_resume, resume, body.keywords, include)
    except RenderError as e:
        return JSONResponse(status_code=422, content={"detail": e.message, "overflow_lines": e.overflow_lines})
    except Exception as e:
        logging.error(f"Resume render failed: {type(e).__name__}")
        raise HTTPException(500, "Couldn't create the PDF. Please try again.")

    score = None
    if include is not None and body.job_description and len(body.job_description.strip()) >= 60 \
            and score_allowed(request, await run_in_threadpool(verified_user_id, request)):
        try:
            score = await run_in_threadpool(_score_choice, resume, body.job_description, include)
        except Exception as e:
            # The PDF is still useful without a fresh score
            logging.warning(f"Scoring the chosen PDF failed: {type(e).__name__}")

    return _pdf_response(pdf_bytes, report, score)

# =====================================================
# SUBSCRIPTIONS (plans, usage, RevenueCat)
# =====================================================
# The app reads its plan, limits and usage here instead of hardcoding
# numbers. Without a token it gets the limits only (guests).

def _signed_in_user(request: Request) -> str:
    user_id = verified_user_id(request)
    if not user_id:
        raise HTTPException(401, "Please sign in.")
    return user_id


@app.get("/subscription/status", dependencies=[Depends(enforce_general_limits)])
async def subscription_status(request: Request):
    user_id = await run_in_threadpool(verified_user_id, request)
    if not user_id:
        return await run_in_threadpool(subscriptions.guest_status)
    return await run_in_threadpool(subscriptions.status, user_id)


@app.post("/subscription/sync", dependencies=[Depends(enforce_general_limits)])
async def subscription_sync(request: Request):
    """Right after a purchase or restore, so the server knows at once
    instead of waiting for the webhook."""
    user_id = await run_in_threadpool(_signed_in_user, request)
    try:
        await run_in_threadpool(subscriptions.sync_user, user_id)
    except SubscriptionError as e:
        # The webhook will catch up; the app still gets the current status
        logging.warning(f"Subscription sync failed: {e.status_code}")
    return await run_in_threadpool(subscriptions.status, user_id)


@app.post("/subscription/grace-notice-seen", dependencies=[Depends(enforce_general_limits)])
async def subscription_grace_notice_seen(request: Request):
    user_id = await run_in_threadpool(_signed_in_user, request)
    await run_in_threadpool(subscriptions.mark_grace_notice_shown, user_id)
    return {"ok": True}


@app.post("/webhooks/revenuecat")
async def revenuecat_webhook(request: Request):
    # Checked before the body is parsed. 401 makes RevenueCat retry, so a
    # misconfigured secret shows up in its dashboard instead of being lost.
    if not subscriptions.webhook_authorized(request.headers.get("authorization")):
        raise HTTPException(401, "Unauthorized")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid JSON")
    return await run_in_threadpool(subscriptions.handle_webhook, payload)


# =====================================================
# SKILL GAP INSIGHTS (Premium)
# =====================================================
# The skills most often missing across a resume's stored matches.

SKILL_GAP_TOP = 5


def _skill_gaps(user_id: str, resume_id: str) -> dict:
    if not analysis_store.owns_resume(user_id, resume_id):
        raise HTTPException(404, "Resume not found.")
    client = get_supabase()
    try:
        rows = client.table("job_matches").select("missing_skills") \
            .eq("resume_id", resume_id).order("match_score", desc=True).limit(50).execute().data or []
    except Exception as e:
        logging.warning(f"Skill gaps read failed: {type(e).__name__}")
        raise HTTPException(503, "Couldn't load skill insights.")
    counts: dict = {}
    for row in rows:
        names = {str(s).strip() for s in (row.get("missing_skills") or []) if isinstance(s, str) and s.strip()}
        for name in names:
            counts[name] = counts.get(name, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:SKILL_GAP_TOP]
    return {"matches": len(rows), "gaps": [{"skill": k, "count": v} for k, v in top]}


@app.get("/insights/skill-gaps", dependencies=[Depends(enforce_general_limits)])
async def skill_gap_insights(request: Request, resume_id: str = Query(..., max_length=36)):
    user_id = await run_in_threadpool(_signed_in_user, request)
    await run_in_threadpool(subscriptions.require_premium, user_id, "skill_gaps")
    return await run_in_threadpool(_skill_gaps, user_id, resume_id)
