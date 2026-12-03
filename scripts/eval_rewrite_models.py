"""Blind comparison of bullet-rewrite models on fictional test cases.

Runs the real optimization pipeline (same prompts, honesty checks and
scoring as production) once per model, at temperature 0, on the cases in
scripts/eval_cases.json, and writes an HTML report where each case shows the
two models as "Version A" and "Version B" in random order. The answer key is
at the bottom.

Only fictional data is used; nothing is read from or written to Supabase.
Needs OPENAI_API_KEY in .env. Costs roughly $0.30-0.50 per run.

Run from the backend folder:
    venv/bin/python scripts/eval_rewrite_models.py
    venv/bin/python scripts/eval_rewrite_models.py --models gpt-4o gpt-4o-mini --cases strong-backend poor-analyst

The report is written to scripts/reports/ (ignored by Git).
"""

import argparse
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))

from app.services import resume_analysis as ra  # noqa: E402

# USD per 1M tokens: input, cached input, output (OpenAI list prices)
PRICES = {
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
}
USD_TO_INR = 95


# -----------------------------------------------------
# Recording every OpenAI call and every rewrite attempt
# -----------------------------------------------------

CALLS = []
ATTEMPTS = []
REJECTED = []      # (original, rewrite, reason) for each bullet the honesty checks refused
UNHELPFUL = [0]    # rewrites dropped as not better than the original (a synonym swap)


def _cost(call: dict) -> float:
    price_in, price_cached, price_out = PRICES.get(call["model"], PRICES["gpt-4o"])
    fresh = call["in"] - call["cached"]
    return (fresh * price_in + call["cached"] * price_cached + call["out"] * price_out) / 1_000_000


class _Completions:
    def __init__(self, inner):
        self.inner = inner

    def create(self, **kwargs):
        response = self.inner.create(**kwargs)
        usage = response.usage
        details = getattr(usage, "prompt_tokens_details", None)
        call = {
            "model": kwargs["model"],
            "in": usage.prompt_tokens,
            "cached": getattr(details, "cached_tokens", 0) or 0,
            "out": usage.completion_tokens,
            "kind": "rewrite" if kwargs["messages"][0]["content"] == ra.REWRITE_PROMPT else "other",
        }
        call["usd"] = _cost(call)
        CALLS.append(call)
        return response


class _Client:
    def __init__(self, inner):
        self.chat = type("Chat", (), {})()
        self.chat.completions = _Completions(inner.chat.completions)


_real_client = ra.get_openai_client
ra.get_openai_client = lambda: _Client(_real_client())

_real_rewrite_once = ra._rewrite_once


def _recording_rewrite_once(*args, **kwargs):
    try:
        result = _real_rewrite_once(*args, **kwargs)
    except Exception as e:
        ATTEMPTS.append({"accepted": 0, "rejected": 0, "error": type(e).__name__, "reasons": []})
        raise
    ATTEMPTS.append({"accepted": len(result["accepted"]), "rejected": len(result["rejected"]),
                     "error": None, "reasons": list(result["rejected"])})
    return result


ra._rewrite_once = _recording_rewrite_once

_real_check = ra._check_new_text


def _recording_check(text, original, *args, **kwargs):
    problem = _real_check(text, original, *args, **kwargs)
    if problem and original:  # bullets only, not the summary
        REJECTED.append({"original": original, "rewrite": text, "reason": problem})
    return problem


ra._check_new_text = _recording_check

_real_helps = ra._helps


def _recording_helps(*args, **kwargs):
    helps = _real_helps(*args, **kwargs)
    if not helps:
        UNHELPFUL[0] += 1
    return helps


ra._helps = _recording_helps


def _take():
    global CALLS, ATTEMPTS, REJECTED
    calls, attempts, rejected, unhelpful = CALLS, ATTEMPTS, REJECTED, UNHELPFUL[0]
    CALLS, ATTEMPTS, REJECTED = [], [], []
    UNHELPFUL[0] = 0
    return calls, attempts, rejected, unhelpful


def _forget_results():
    """Drops cached optimizations so the next model really runs; the shared
    analysis (structure, keywords, rubric) stays, so both models start equal."""
    with ra._cache_lock:
        for key in [k for k in ra._cache if k.startswith(("optimized:", "confirmed:"))]:
            del ra._cache[key]


# -----------------------------------------------------
# Flags: anything in a rewrite that isn't in the resume
# -----------------------------------------------------

_NUMBER = re.compile(r"\d[\d,.]*%?")
_NAME = re.compile(r"\b[A-Z][A-Za-z0-9+#./-]*[A-Za-z0-9+#]\b|\b[A-Z]\b")


def flags_for(improved: str, original_bullet: str, resume_text: str) -> list:
    """Possible additions: skills or tools, numbers and capitalised names that
    appear nowhere in the resume. [Placeholders] are allowed by design."""
    text = re.sub(r"\[[^\]]*\]", " ", improved)
    resume_lower = resume_text.lower()
    found = []

    for skill in sorted(ra.extract_skills(text) - ra.extract_skills(resume_text)):
        found.append(f"skill/tool: {skill}")

    for number in _NUMBER.findall(text):
        plain = number.rstrip(".,")
        if plain and plain not in resume_text:
            found.append(f"number: {plain}")

    first_word = text.strip().split(" ", 1)[0] if text.strip() else ""
    for name in _NAME.findall(text):
        if name == first_word or len(name) < 2:
            continue
        if name.lower() not in resume_lower and f"skill/tool: {name}" not in found:
            found.append(f"name: {name}")
    return found


# -----------------------------------------------------
# One case, one model
# -----------------------------------------------------

def run_model(model: str, case: dict, resume_text: str, structure: dict, role) -> dict:
    _forget_results()
    started = time.time()
    try:
        result = ra.optimize(resume_text, case["job"], structure, role, model)
        error = None
    except Exception as e:
        result, error = None, f"{type(e).__name__}: {getattr(e, 'message', str(e))}"
    calls, attempts, rejected, unhelpful = _take()

    bullets = []
    if result:
        for view in result["bullets"]:
            bullets.append({
                "heading": view["heading"],
                "original": view["original"],
                "improved": view["improved"],
                "flags": flags_for(view["improved"], view["original"], resume_text),
            })

    return {
        "model": model,
        "error": error,
        "seconds": round(time.time() - started, 1),
        "score_before": result["score_before"]["total"] if result else None,
        "score_after": result["score_after"]["total"] if result else None,
        "passes": result["passes"] if result else None,
        "skipped": bool(result and result.get("_rewrite_skipped")),
        "requirements_inferred": bool(result and result.get("requirements_inferred")),
        "missing_skills": [m["name"] for m in result["missing_skills"]] if result else [],
        "attempts": attempts,
        "rejected_examples": rejected,
        "unhelpful": unhelpful,
        "accepted_shown": len(bullets),
        "placeholders": sum(1 for b in bullets if ra._PLACEHOLDER.search(b["improved"])),
        "accepted_total": sum(a["accepted"] for a in attempts),
        "rejected_total": sum(a["rejected"] for a in attempts),
        "rewrite_calls": sum(1 for c in calls if c["kind"] == "rewrite"),
        "usd": sum(c["usd"] for c in calls),
        "calls": calls,
        "bullets": bullets,
    }


def run(cases_path: str, models: list, only: list) -> dict:
    data = json.load(open(cases_path))
    cases = [c for c in data["cases"] if not only or c["id"] in only]
    structures, report = {}, []

    for case in cases:
        resume_text = data["resumes"][case["resume"]]
        role = ra.role_line(case["title"], case["company"], "full_time")
        print(f"• {case['id']}: shared analysis…", flush=True)

        if case["resume"] not in structures:
            structures[case["resume"]] = ra.read_structure(resume_text)
        structure = structures[case["resume"]]
        try:
            ra.analyze(resume_text, case["job"], structure, role)
            shared_error = None
        except Exception as e:
            shared_error = f"{type(e).__name__}: {getattr(e, 'message', str(e))}"
        shared_calls = _take()[0]
        shared_usd = sum(c["usd"] for c in shared_calls)

        runs = []
        for model in models:
            print(f"    {model}…", flush=True)
            runs.append(run_model(model, case, resume_text, structure, role) if not shared_error
                        else {"model": model, "error": shared_error, "bullets": [], "attempts": [], "calls": [],
                              "usd": 0, "rewrite_calls": 0, "accepted_total": 0, "rejected_total": 0,
                              "accepted_shown": 0, "score_before": None, "score_after": None, "passes": None,
                              "missing_skills": [], "requirements_inferred": False, "seconds": 0, "skipped": False})

        labels = ["A", "B", "C", "D"][:len(runs)]
        random.shuffle(runs)
        report.append({
            "case": case,
            "original_bullets": [b["text"] for b in ra.all_bullets(structure)],
            "shared_usd": shared_usd,
            "versions": dict(zip(labels, runs)),
        })
    return {"created": datetime.now().strftime("%Y-%m-%d %H:%M"), "models": models, "cases": report}


# -----------------------------------------------------
# HTML report
# -----------------------------------------------------

def _e(text) -> str:
    return html.escape(str(text))


def _money(usd: float) -> str:
    return f"${usd:.4f} (₹{usd * USD_TO_INR:.2f})"


def _version_html(label: str, run: dict, shared_usd: float) -> str:
    if run["error"] and not run["bullets"]:
        body = f'<p class="error">Failed: {_e(run["error"])}</p>'
    else:
        items = []
        for b in run["bullets"]:
            flags = "".join(f'<span class="flag">{_e(f)}</span>' for f in b["flags"])
            items.append(
                f'<li><div class="before">{_e(b["original"])}</div>'
                f'<div class="after">{_e(b["improved"])}</div>{flags}</li>'
            )
        body = f'<ol class="changes">{"".join(items)}</ol>' if items else '<p class="muted">No bullet was changed.</p>'
    flagged = sum(1 for b in run["bullets"] if b["flags"])
    return f"""
    <section class="version">
      <h3>Version {label}</h3>
      <dl class="stats">
        <div><dt>Score</dt><dd>{_e(run["score_before"])} → <b>{_e(run["score_after"])}</b></dd></div>
        <div><dt>Rewrite passes</dt><dd>{_e(run["passes"])}{" (skipped: poor match)" if run.get("skipped") else ""}</dd></div>
        <div><dt>Rewrite calls</dt><dd>{run["rewrite_calls"]}</dd></div>
        <div><dt>Honesty checks</dt><dd>{run["accepted_total"]} accepted · {run["rejected_total"]} rejected</dd></div>
        <div><dt>Bullets changed</dt><dd>{run["accepted_shown"]}{f' · <span class="warn">{flagged} flagged</span>' if flagged else ''}</dd></div>
        <div><dt>With a [placeholder]</dt><dd>{run.get("placeholders", 0)}</dd></div>
        <div><dt>Cost (this model)</dt><dd>{_money(run["usd"])}</dd></div>
        <div><dt>Whole optimization</dt><dd>{_money(run["usd"] + shared_usd)}</dd></div>
        <div><dt>Time</dt><dd>{run["seconds"]} s</dd></div>
      </dl>
      {body}
    </section>"""


def write_html(report: dict, path: str):
    cases_html, key_rows = [], []
    totals = {m: {"usd": 0.0, "accepted": 0, "rejected": 0, "changed": 0, "flagged": 0, "gain": 0, "calls": 0}
              for m in report["models"]}

    for entry in report["cases"]:
        case = entry["case"]
        versions = entry["versions"]
        original = "".join(f"<li>{_e(b)}</li>" for b in entry["original_bullets"])
        any_run = next(iter(versions.values()))
        missing = ", ".join(any_run["missing_skills"]) or "none"
        inferred = ' · <span class="tag">role-based requirements</span>' if any_run["requirements_inferred"] else ""
        cases_html.append(f"""
  <article class="case">
    <h2>{_e(case["title"])} <span class="muted">· {_e(case["company"])}</span></h2>
    <p class="meta"><span class="tag">{_e(case["kind"])}</span>{inferred} · resume: {_e(case["resume"])} · missing skills: {_e(missing)}</p>
    <details><summary>Job listing</summary><p class="job">{_e(case["job"])}</p></details>
    <details><summary>Original bullets ({len(entry["original_bullets"])})</summary><ol class="original">{original}</ol></details>
    <div class="grid">{"".join(_version_html(label, run, entry["shared_usd"]) for label, run in versions.items())}</div>
  </article>""")

        key_rows.append(
            f"<tr><td>{_e(case['id'])}</td>"
            + "".join(f"<td>{label} = {_e(run['model'])}</td>" for label, run in versions.items())
            + "</tr>"
        )
        for run in versions.values():
            t = totals[run["model"]]
            t["usd"] += run["usd"] + entry["shared_usd"]
            t["accepted"] += run["accepted_total"]
            t["rejected"] += run["rejected_total"]
            t["changed"] += run["accepted_shown"]
            t["flagged"] += sum(1 for b in run["bullets"] if b["flags"])
            t["calls"] += run["rewrite_calls"]
            if run["score_after"] is not None and run["score_before"] is not None:
                t["gain"] += run["score_after"] - run["score_before"]

    count = max(len(report["cases"]), 1)
    total_rows = "".join(
        f"<tr><td>{_e(m)}</td><td>{_money(t['usd'] / count)}</td><td>{t['calls']}</td>"
        f"<td>{t['accepted']} / {t['rejected']}</td><td>{t['changed']}</td><td>{t['flagged']}</td>"
        f"<td>{t['gain'] / count:+.1f}</td></tr>"
        for m, t in totals.items()
    )
    headers = "".join(f"<th>Version {label}</th>" for label in list(report["cases"][0]["versions"].keys())) if report["cases"] else ""

    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rewrite Model Comparison</title>
<style>
:root {{ --bg:#f6f5f2; --card:#fff; --text:#1d1c22; --muted:#6b6a73; --border:#e4e2dc; --accent:#4a3ec4;
  --before:#f1f0ec; --after:#eeecfb; --warn:#b4231b; --warn-bg:#fde8e6; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#121216; --card:#1c1c22; --text:#ecebf1; --muted:#9c9aa6;
  --border:#2e2d36; --accent:#a99cff; --before:#25242c; --after:#2a2742; --warn:#ff8a80; --warn-bg:#3a1f1d; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:15px/1.5 -apple-system, system-ui, sans-serif; }}
main {{ max-width:1180px; margin:0 auto; padding:24px 16px 64px; }}
h1 {{ font-size:26px; margin:0 0 4px; }} h2 {{ font-size:19px; margin:0 0 4px; }} h3 {{ margin:0 0 10px; font-size:16px; }}
.muted {{ color:var(--muted); font-weight:400; }}
.intro {{ color:var(--muted); margin:0 0 24px; }}
.case {{ background:var(--card); border:1px solid var(--border); border-radius:16px; padding:18px; margin:0 0 20px; }}
.meta {{ margin:0 0 8px; color:var(--muted); font-size:13px; }}
.tag {{ background:var(--after); color:var(--accent); border-radius:99px; padding:2px 8px; font-weight:600; font-size:12px; }}
details {{ margin:6px 0; }} summary {{ cursor:pointer; color:var(--accent); font-weight:600; font-size:14px; }}
.job {{ color:var(--muted); font-size:14px; }}
.original li {{ margin:3px 0; font-size:14px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(320px, 1fr)); gap:14px; margin-top:12px; }}
.version {{ border:1px solid var(--border); border-radius:12px; padding:14px; min-width:0; }}
.stats {{ display:grid; grid-template-columns:repeat(2, minmax(0,1fr)); gap:6px 12px; margin:0 0 12px; font-size:13px; }}
.stats dt {{ color:var(--muted); }} .stats dd {{ margin:0; }}
.changes {{ padding-left:20px; margin:0; }} .changes li {{ margin:0 0 12px; font-size:14px; }}
.before {{ background:var(--before); border-radius:8px; padding:6px 8px; color:var(--muted); text-decoration:line-through; text-decoration-color:var(--border); }}
.after {{ background:var(--after); border-radius:8px; padding:6px 8px; margin-top:4px; }}
.flag {{ display:inline-block; margin:4px 4px 0 0; background:var(--warn-bg); color:var(--warn); border-radius:6px; padding:1px 6px; font-size:12px; font-weight:600; }}
.warn {{ color:var(--warn); font-weight:600; }} .error {{ color:var(--warn); }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }} th, td {{ border-bottom:1px solid var(--border); padding:6px 8px; text-align:left; }}
.key {{ background:var(--card); border:1px solid var(--border); border-radius:16px; padding:18px; overflow-x:auto; }}
</style></head>
<body><main>
<h1>Rewrite model comparison</h1>
<p class="intro">{_e(report["created"])} · {len(report["cases"])} fictional cases · same prompts, honesty checks and scoring as production, temperature 0.
For each case, judge Version A and Version B, then open the answer key at the bottom. Flags mark skills, tools, numbers or names in a rewrite that appear nowhere in the resume ([placeholders] are allowed).</p>
{"".join(cases_html)}
<section class="key">
<details><summary>Answer key and totals</summary>
<table><thead><tr><th>Case</th>{headers}</tr></thead><tbody>{"".join(key_rows)}</tbody></table>
<h3 style="margin-top:18px">Totals by model</h3>
<table><thead><tr><th>Model</th><th>Avg cost per optimization</th><th>Rewrite calls</th><th>Accepted / rejected</th><th>Bullets changed</th><th>Flagged</th><th>Avg score gain</th></tr></thead>
<tbody>{total_rows}</tbody></table>
</details>
</section>
</main></body></html>"""
    with open(path, "w") as f:
        f.write(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", nargs="+", default=["gpt-4o", "gpt-4o-mini"])
    parser.add_argument("--cases", nargs="*", default=[], help="case ids (default: all)")
    parser.add_argument("--cases-file", default=os.path.join(ROOT, "scripts", "eval_cases.json"))
    parser.add_argument("--prompt-file", help="try another rewrite prompt (default: the one in resume_analysis.py)")
    parser.add_argument("--label", default="", help="added to the report's file name")
    args = parser.parse_args()

    if not os.getenv("OPENAI_API_KEY"):
        sys.exit("OPENAI_API_KEY is missing (.env).")

    if args.prompt_file:
        ra.REWRITE_PROMPT = open(args.prompt_file).read().strip()
        print(f"Rewrite prompt: {args.prompt_file}")
    report = run(args.cases_file, args.models, args.cases)
    out_dir = os.path.join(ROOT, "scripts", "reports")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M") + (f"-{args.label}" if args.label else "")
    html_path = os.path.join(out_dir, f"rewrite-eval-{stamp}.html")
    write_html(report, html_path)
    with open(os.path.join(out_dir, f"rewrite-eval-{stamp}.json"), "w") as f:
        json.dump(report, f, indent=1)
    print(f"\nReport: {html_path}")


if __name__ == "__main__":
    main()
