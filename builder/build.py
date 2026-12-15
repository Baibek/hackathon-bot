#!/usr/bin/env python3
"""Жоба агентінің көмекші скрипті (GitHub Actions ішінде іске қосылады).

  python builder/build.py prepare   промптты дайындап, бос жоба папкасын ашады
  python builder/build.py publish   дайын жобаны project/... тармағына жібереді
  python builder/build.py notify    нәтижені Telegram-ға хабарлайды

Мәндер ортаның айнымалыларынан алынады: HACKATHON, WISHES, WORK (жұмыс папкасы),
GITHUB_REPOSITORY, GITHUB_SERVER_URL, GITHUB_RUN_ID, GH_TOKEN, TELEGRAM_*.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import bot  # noqa: E402  (reuse Telegram helpers and config)

PROMPT_PATH = Path(__file__).with_name("PROMPT.md")
TRANSLIT = dict(zip(
    "абвгғдеёжзийкқлмнңоөпрстуұүфхһцчшщъыіьэюяә",
    ["a", "b", "v", "g", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "q", "l", "m", "n", "n", "o", "o",
     "p", "r", "s", "t", "u", "u", "u", "f", "h", "h", "ts", "ch", "sh", "sh", "", "y", "i", "", "e",
     "yu", "ya", "a"]))
SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),           # Anthropic key
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),      # Telegram bot token
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),           # GitHub token
]


def slugify(text: str) -> str:
    text = (text or "").strip().lower()
    m = re.match(r"^https?://([^/?#]+)(/[^?#]*)?", text)
    if m:  # a link: use the host's first label, or the path for big listing sites
        host = m[1].removeprefix("www.")
        path = [p for p in (m[2] or "").split("/") if p]
        label = host.split(".")[0]
        text = path[-1] if label in {"devpost", "instagram", "lablab", "devfolio", "mlh", "t", "taikai"} and path else label
    text = "".join(TRANSLIT.get(c, c) for c in text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:40].strip("-") or "project"


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def render_prompt(hackathon: str, wishes: str, today: dt.date) -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").format(
        today=today.isoformat(), hackathon=hackathon, wishes=wishes or "none")


def find_secrets(folder: Path) -> list[str]:
    hits = []
    for p in folder.rglob("*"):
        if not p.is_file() or ".git" in p.parts or p.stat().st_size > 2_000_000:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(rx.search(text) for rx in SECRET_PATTERNS):
            hits.append(str(p.relative_to(folder)))
    return hits


def read_summary(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / "SUMMARY.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_cost(log_path: Path) -> float | None:
    """Claude Code --output-format json writes one result object."""
    try:
        data = json.loads(log_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    cost = data.get("total_cost_usd") if isinstance(data, dict) else None
    return float(cost) if isinstance(cost, (int, float)) else None


def done_message(s: dict, hackathon: str, branch_url: str, zip_url: str, cost: float | None) -> str:
    e = lambda v: html.escape(str(v or ""))
    risk = {"none": "✅ ережеге сай", "low": "🟡 аз тәуекел", "high": "🔴 ережені тексеріңіз"}.get(
        str(s.get("rules_risk", "")).lower(), "❔ RULES_CHECK.md қараңыз")
    tests = "✅ өтті" if s.get("tests_passed") is True else "⚠️ өтпеді немесе тексерілмеді"
    tech = ", ".join(str(t) for t in (s.get("tech") or [])[:6])
    lines = [
        "🛠 <b>Жоба дайын!</b>",
        f"<b>{e(s.get('title') or 'Жоба')}</b> · {e(hackathon)}",
        f"<i>{e(s.get('one_liner'))}</i>" if s.get("one_liner") else None,
        "",
        e(s.get("summary_kk")) if s.get("summary_kk") else None,
        "" if s.get("summary_kk") else None,
        f"⚙️ {e(tech)}" if tech else None,
        f"▶️ Іске қосу: <code>{e(s.get('run'))}</code>" if s.get("run") else None,
        f"🧪 Тесттер: {tests}",
        f"📋 Ереже: {risk}",
        f"⏳ Жіберу мерзімі: {bot.fmt_day(str(s.get('deadline') or ''))}" if bot.parse_date(str(s.get("deadline") or "")) else None,
        f"💵 Шығын: ${cost:.2f}" if cost is not None else None,
        "",
        f'📂 <a href="{e(branch_url)}">Кодты ашу</a> · <a href="{e(zip_url)}">ZIP жүктеу</a>',
        "Ішінде: README.md, PITCH.md (питч, слайдтар, видео сценарийі), RULES_CHECK.md.",
    ]
    return "\n".join(l for l in lines if l is not None).strip()[: bot.TG_LIMIT]


def fail_message(hackathon: str, run_url: str, reason: str) -> str:
    return (f"⚠️ <b>Жоба аяқталмады</b> · {html.escape(hackathon)}\n{html.escape(reason)}\n"
            f'<a href="{html.escape(run_url)}">Логты ашу</a>')


# ---------------------------------------------------------------- steps

def cmd_prepare() -> int:
    hackathon = env("HACKATHON")
    if not hackathon:
        print("HACKATHON бос", file=sys.stderr)
        return 2
    work = Path(env("WORK"))
    cfg = bot.load_config()
    today = dt.date.today()
    (work / "project").mkdir(parents=True, exist_ok=True)
    (work / "prompt.md").write_text(render_prompt(hackathon, env("WISHES"), today), encoding="utf-8")
    branch = f"project/{slugify(hackathon)}-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M}"
    out = {"branch": branch, "model": cfg.get("build_model") or cfg.get("model") or "claude-opus-5-5",
           "budget": str(cfg.get("build_budget_usd", 15))}
    with open(env("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as f:
        for k, v in out.items():
            f.write(f"{k}={v}\n")
    print(json.dumps(out, ensure_ascii=False))
    return 0


def git(*args, cwd: Path):
    subprocess.run(["git", *args], cwd=cwd, check=True)


def cmd_publish() -> int:
    work = Path(env("WORK"))
    proj = work / "project"
    branch = env("BRANCH")
    if not proj.exists() or not any(p for p in proj.iterdir() if p.name != ".git"):
        print("Жоба папкасы бос: жариялайтын ештеңе жоқ", file=sys.stderr)
        return 1
    hits = find_secrets(proj)
    if hits:
        print("Құпия кілтке ұқсайтын мәтін табылды, жариялау тоқтатылды: " + ", ".join(hits), file=sys.stderr)
        return 1
    token, repo = env("GH_TOKEN"), env("GITHUB_REPOSITORY")
    git("init", "-q", "-b", branch, cwd=proj)
    git("-c", "user.name=hackathon-bot", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "add", "-A", cwd=proj)
    git("-c", "user.name=hackathon-bot", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-q", "-m", f"Хакатон жобасы: {env('HACKATHON')[:100]}", cwd=proj)
    url = f"https://x-access-token:{token}@github.com/{repo}.git"
    subprocess.run(["git", "push", "-q", url, f"HEAD:refs/heads/{branch}"], cwd=proj, check=True)
    print(f"Жіберілді: {branch}")
    return 0


def cmd_notify() -> int:
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    server, repo, branch = env("GITHUB_SERVER_URL", "https://github.com"), env("GITHUB_REPOSITORY"), env("BRANCH")
    hackathon = env("HACKATHON")
    work = Path(env("WORK"))
    run_url = f"{server}/{repo}/actions/runs/{env('GITHUB_RUN_ID')}"
    summary = read_summary(work / "project")
    published = env("PUBLISHED") == "success"
    if summary and published:
        text = done_message(summary, hackathon, f"{server}/{repo}/tree/{branch}",
                            f"{server}/{repo}/archive/refs/heads/{branch}.zip", read_cost(work / "claude.json"))
    else:
        reason = ("Агент жұмысын аяқтай алмады (уақыт немесе бюджет бітуі мүмкін)." if not summary
                  else "Жоба GitHub-қа жіберілмеді.")
        text = fail_message(hackathon, run_url, reason)
    print(text)
    if token and chat:
        bot.send(token, chat, text)
    return 0


if __name__ == "__main__":
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"prepare": cmd_prepare, "publish": cmd_publish, "notify": cmd_notify}.get(step, lambda: 2)())
