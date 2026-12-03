import os
from openai import OpenAI


# =====================================================
# OPENAI CLIENT (SAFE INITIALIZATION)
# =====================================================

OPENAI_TIMEOUT_SECONDS = 25


def get_openai_client():

    api_key = os.getenv("OPENAI_API_KEY")

    if not api_key:
        raise ValueError("OPENAI_API_KEY not found in environment variables")

    # A slow call must not hold the request for minutes: the app gives up
    # after about a minute anyway. Callers do their own (bounded) retries.
    return OpenAI(api_key=api_key, timeout=OPENAI_TIMEOUT_SECONDS, max_retries=0)


# =====================================================
# OPTIMIZED RESUME AS PLAIN TEXT (FOR SCORING)
# =====================================================

def resume_to_text(resume: dict) -> str:

    # Flattens the structured resume so it can be scored by the same
    # compute_match_score used for the original resume text.
    lines = []

    def add(*parts):
        text = " ".join(str(p) for p in parts if isinstance(p, str) and p.strip())
        if text:
            lines.append(text)

    add(resume.get("name", ""))
    add(resume.get("contact", ""))
    add(resume.get("summary", ""))

    skills = [s for s in resume.get("skills", []) if isinstance(s, str)]
    if skills:
        lines.append("Skills: " + ", ".join(skills))

    for job in resume.get("experience", []):
        if isinstance(job, dict):
            add(job.get("title", ""), job.get("company", ""), job.get("duration", ""), job.get("location", ""))
            for bullet in job.get("bullets", []) or []:
                add(bullet)

    for project in resume.get("projects", []):
        if isinstance(project, dict):
            add(project.get("title", ""))
            for bullet in project.get("bullets", []) or []:
                add(bullet)

    for school in resume.get("education", []):
        if isinstance(school, dict):
            add(school.get("degree", ""), school.get("school", ""), school.get("duration", ""), school.get("location", ""))

    return "\n".join(lines)
