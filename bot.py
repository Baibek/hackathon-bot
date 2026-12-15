#!/usr/bin/env python3
"""Хакатон боты.

Күн сайын хакатондарды іздеп, жаңаларын Telegram-ға жібереді.

Көздер:
  * Devpost: ашық тізім, кілт керек емес.
  * Claude агенттері: интернеттен іздейді (ANTHROPIC_API_KEY болса ғана).

Іске қосу:
  python bot.py              іздеп, жаңаларын жібереді
  python bot.py --dry-run    іздейді, бірақ жібермейді (хабарламаны экранға шығарады)
  python bot.py --test       Telegram-ға тест хабарлама жібереді
  python bot.py --chat-id    ботқа жазған чаттардың ID-ін көрсетеді
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SEEN_PATH = ROOT / "seen.json"
TG_API = "https://api.telegram.org/bot{token}/{method}"
DEVPOST_API = "https://devpost.com/api/hackathons"
TG_LIMIT = 4000  # Telegram allows 4096 characters per message

DEFAULT_CONFIG = {
    "topic": "Кез келген",
    "region": "Әлем бойынша",
    "format": "Кез келген",
    "level": "Барлығы",
    "months": 3,
    "extra": "",
    "timezone": "Asia/Almaty",
    "model": "claude-opus-5-5",
    "effort": "medium",
    "scouts": ["online", "kz", "ai", "students", "instagram"],
    "instagram_accounts": [],
    "devpost": True,
    "devpost_keywords": [],
    "max_items": 15,
    "send_when_empty": False,
}

SCOUTS = {
    "online": ("Ерасыл", "global ONLINE hackathons that anyone in the world can join remotely "
               "(look at Devpost, MLH, Devfolio, lablab.ai, Hack2skill, TAIKAI and similar listings)"),
    "kz": ("Дана", "hackathons held in Kazakhstan and Central Asia (Astana, Almaty, Shymkent, Tashkent, "
           "Bishkek), e.g. by Astana Hub, Tech Garden, universities, banks and telecoms; "
           "search in Kazakh, Russian and English"),
    "ai": ("Нұрлан", "AI, machine learning, LLM and data hackathons and challenges "
           "(lablab.ai, corporate AI challenges, AI-agent hackathons)"),
    "students": ("Әсел", "student and youth hackathons and the ones with the biggest prize pools or "
                 "travel grants (MLH season events, university hackathons, Unstop, big company hackathons)"),
    "instagram": ("Айгерім", "hackathons AND other competitions (tech contests, olympiads, case championships, "
                  "startup and coding competitions) announced in public Instagram posts, mostly in Kazakhstan "
                  "and Central Asia. Search instagram.com in Kazakh, Russian and English with words like "
                  "хакатон, жарыс, байқау, конкурс, олимпиада, чемпионат, регистрация, тіркелу, hackathon, "
                  "competition. Use the Instagram post or account link as url; take dates, deadline and "
                  "prize from the post text"),
}

# Scouts whose web search is limited to certain sites
SCOUT_DOMAINS = {"instagram": ["instagram.com"]}
SCOUT_LABEL = {"instagram": "Instagram · Айгерім"}

MONTHS_KK = ["қаң", "ақп", "нау", "сәу", "мам", "мау", "шіл", "там", "қыр", "қаз", "қар", "жел"]
MONTHS_EN = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- data

@dataclass
class Hackathon:
    name: str
    url: str = ""
    organizer: str = ""
    start: str = ""      # YYYY-MM-DD
    end: str = ""
    deadline: str = ""   # registration / submission deadline
    mode: str = ""       # online | offline | hybrid
    location: str = ""
    prize: str = ""
    topics: list[str] = field(default_factory=list)
    note: str = ""
    source: str = ""

    @property
    def key(self) -> str:
        if self.url:
            p = urlsplit(self.url)
            return (p.netloc.lower().removeprefix("www.") + p.path.rstrip("/")).lower()
        return re.sub(r"\W+", "", self.name.lower())


def parse_date(s: str) -> dt.date | None:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s or "")
    if not m:
        return None
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


def clean_item(raw: dict, source: str) -> Hackathon | None:
    if not isinstance(raw, dict):
        return None
    s = lambda k: str(raw.get(k) or "").strip()[:300]
    name = s("name")
    if not name:
        return None
    url = s("url")
    if not url.startswith("https://"):
        url = ""
    topics = raw.get("topics") if isinstance(raw.get("topics"), list) else []
    return Hackathon(
        name=name, url=url, organizer=s("organizer"), start=s("start"), end=s("end"),
        deadline=s("deadline"), mode=s("mode").lower(), location=s("location"), prize=s("prize"),
        topics=[str(t)[:40] for t in topics[:5]], note=s("note"), source=source,
    )


def is_upcoming(h: Hackathon, today: dt.date) -> bool:
    last = parse_date(h.end) or parse_date(h.deadline) or parse_date(h.start)
    return last is None or last >= today


def sort_key(h: Hackathon, today: dt.date) -> int:
    for s in (h.deadline, h.start):
        d = parse_date(s)
        if d and d >= today:
            return (d - today).days
    return 10_000


def merge(lists: list[list[Hackathon]]) -> list[Hackathon]:
    out: dict[str, Hackathon] = {}
    for lst in lists:
        for h in lst:
            old = out.get(h.key)
            if old is None:
                out[h.key] = h
                continue
            for k, v in asdict(h).items():  # fill gaps from the second source
                if v and not getattr(old, k):
                    setattr(old, k, v)
    return list(out.values())


# ---------------------------------------------------------------- Devpost

def parse_devpost_dates(s: str) -> tuple[str, str]:
    """'Nov 04 - Dec 16, 2026' or 'Dec 01, 2026 - Jan 15, 2027' -> ('2026-11-04', '2026-12-16')."""
    parts = [p.strip() for p in (s or "").split(" - ")]
    if len(parts) != 2:
        return "", ""

    def one(p: str, fallback_year: int | None, fallback_month: int | None):
        m = re.match(r"^([A-Za-z]{3})[a-z]*\s+(\d{1,2})(?:,\s*(\d{4}))?$", p)
        if m:
            return MONTHS_EN.get(m[1].lower()), int(m[2]), int(m[3]) if m[3] else fallback_year
        m = re.match(r"^(\d{1,2})(?:,\s*(\d{4}))?$", p)  # 'Dec 01 - 15, 2026'
        if m and fallback_month:
            return fallback_month, int(m[1]), int(m[2]) if m[2] else fallback_year
        return None, None, None

    em, ed, ey = one(parts[1], None, None)
    sm, sd, sy = one(parts[0], ey, None)
    if em is None and sm:
        em, ed, ey = one(parts[1], sy, sm)
    if not (sm and em and ey):
        return "", ""
    if sy is None:
        sy = ey
    if sy == ey and sm > em:  # 'Dec 01 - Jan 15, 2027'
        sy = ey - 1
    try:
        return dt.date(sy, sm, sd).isoformat(), dt.date(ey, em, ed).isoformat()
    except ValueError:
        return "", ""


def devpost_item(raw: dict) -> Hackathon | None:
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    start, end = parse_devpost_dates(str(raw.get("submission_period_dates") or ""))
    loc = (raw.get("displayed_location") or {}).get("location") or ""
    online = loc.strip().lower() == "online"
    prize = re.sub(r"<[^>]+>", "", str(raw.get("prize_amount") or "")).strip()
    if prize in ("$0", "0"):
        prize = ""
    url = str(raw.get("url") or "")
    return Hackathon(
        name=title, url=url if url.startswith("https://") else "",
        organizer=str(raw.get("organization_name") or ""),
        start=start, end=end, deadline=end,
        mode="online" if online else "offline" if loc else "",
        location="" if online else loc, prize=prize,
        topics=[t.get("name", "") for t in (raw.get("themes") or [])[:5] if isinstance(t, dict)],
        source="Devpost",
    )


def devpost_matches(h: Hackathon, raw: dict, cfg: dict) -> bool:
    fmt = cfg.get("format", "")
    if fmt == "Онлайн" and h.mode != "online":
        return False
    if fmt == "Офлайн" and h.mode == "online":
        return False
    if raw.get("invite_only"):
        return False
    words = [w.lower() for w in cfg.get("devpost_keywords") or []]
    if words:
        hay = " ".join([h.name, h.organizer, " ".join(h.topics)]).lower()
        return any(w in hay for w in words)
    return True


def fetch_devpost(cfg: dict, today: dt.date, pages: int = 3) -> list[Hackathon]:
    horizon = today + dt.timedelta(days=31 * int(cfg.get("months", 3)))
    out: list[Hackathon] = []
    for page in range(1, pages + 1):
        try:
            r = requests.get(DEVPOST_API, timeout=20, headers={"User-Agent": "hackathon-bot"},
                             params={"status[]": ["upcoming", "open"], "page": page})
            r.raise_for_status()
            items = r.json().get("hackathons") or []
        except (requests.RequestException, ValueError) as e:
            log(f"Devpost: {e}")
            break
        for raw in items:
            h = devpost_item(raw)
            if not h or not devpost_matches(h, raw, cfg):
                continue
            d = parse_date(h.deadline)
            if d and not (today <= d <= horizon):
                continue
            out.append(h)
        if not items:
            break
    log(f"Devpost: {len(out)} хакатон")
    return out


# ---------------------------------------------------------------- Claude scouts

def scout_prompt(name: str, beat: str, cfg: dict, today: dt.date, scout_id: str = "") -> str:
    accounts = ""
    if scout_id == "instagram" and cfg.get("instagram_accounts"):
        accounts = ("\nAlso look for recent posts from these Instagram accounts: "
                    + ", ".join("@" + str(a).lstrip("@") for a in cfg["instagram_accounts"][:15]) + ".")
    return f"""Today is {today.isoformat()}. You are "{name}", one of four hackathon scouts. Your beat: {beat}.
The reader's filters: topic: {cfg['topic']}; format: {cfg['format']}; region: {cfg['region']}; participants: {cfg['level']}; time window: events happening or with registration open within the next {cfg['months']} month(s) from today; extra wishes: {cfg.get('extra') or 'none'}.
Search the web now and find up to 6 REAL hackathons that fit your beat AND the filters.{accounts} Keep only events that end on or after today. Use only events you actually saw on a web page in this search; never invent names, dates, prizes or links. Unknown fields stay "".
Finish with only this JSON and nothing after it:
{{"items":[{{"name":"","organizer":"","start":"YYYY-MM-DD","end":"YYYY-MM-DD","deadline":"YYYY-MM-DD (registration deadline) or empty","mode":"online|offline|hybrid","location":"City, Country or Online","prize":"short, e.g. $10,000","topics":["AI"],"url":"https://official page or listing","note":"one short sentence in Kazakh language saying why it fits"}}]}}"""


def extract_json(text: str):
    """Take the last JSON object in the reply ({ ... })."""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        text = m[1]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    chunk = text[start:end + 1]
    try:
        return json.loads(chunk)
    except json.JSONDecodeError:
        # Narration before the JSON may hold braces: try from each '{"items"'
        i = chunk.rfind('{"items"')
        if i >= 0:
            try:
                return json.loads(chunk[i:])
            except json.JSONDecodeError:
                return None
    return None


def ask_scout(client, scout_id: str, cfg: dict, today: dt.date) -> list[Hackathon]:
    import anthropic

    name, beat = SCOUTS[scout_id]
    messages = [{"role": "user", "content": scout_prompt(name, beat, cfg, today, scout_id)}]
    search = {"type": "web_search_20260318", "name": "web_search", "max_uses": 8}
    if scout_id in SCOUT_DOMAINS:
        search["allowed_domains"] = SCOUT_DOMAINS[scout_id]
    resp = None
    try:
        for _ in range(5):  # a long web search turn may pause; send it back to continue
            resp = client.beta.messages.create(
                model=cfg["model"],
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": cfg.get("effort", "medium")},
                tools=[search],
                messages=messages,
            )
            if resp.stop_reason != "pause_turn":
                break
            messages.append({"role": "assistant", "content": resp.content})
    except anthropic.AuthenticationError:
        log(f"{name}: ANTHROPIC_API_KEY жарамсыз")
        return []
    except anthropic.RateLimitError:
        log(f"{name}: лимит толды, бұл жолы өткізіп жіберемін")
        return []
    except anthropic.APIStatusError as e:
        log(f"{name}: API қатесі {e.status_code}: {e.message}")
        return []
    except anthropic.APIConnectionError as e:
        log(f"{name}: байланыс қатесі: {e}")
        return []

    if resp is None or resp.stop_reason == "refusal":
        log(f"{name}: жауап жоқ ({resp.stop_reason if resp else 'none'})")
        return []
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    data = extract_json(text)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        log(f"{name}: JSON оқылмады")
        return []
    out = [h for h in (clean_item(x, SCOUT_LABEL.get(scout_id, name)) for x in items) if h]
    log(f"{name}: {len(out)} хакатон")
    return out


def run_scouts(cfg: dict, today: dt.date) -> list[Hackathon]:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log("ANTHROPIC_API_KEY жоқ: Claude агенттері өткізілді, тек Devpost.")
        return []
    import anthropic

    client = anthropic.Anthropic()
    found: list[Hackathon] = []
    for sid in cfg.get("scouts") or []:
        if sid in SCOUTS:
            found += ask_scout(client, sid, cfg, today)
    return found


# ---------------------------------------------------------------- seen store

def load_seen() -> dict[str, str]:
    try:
        data = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seen(seen: dict[str, str], today: dt.date):
    cutoff = (today - dt.timedelta(days=200)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    SEEN_PATH.write_text(json.dumps(dict(sorted(seen.items())), ensure_ascii=False, indent=1) + "\n",
                         encoding="utf-8")


# ---------------------------------------------------------------- Telegram

def fmt_day(s: str) -> str:
    d = parse_date(s)
    return f"{d.day} {MONTHS_KK[d.month - 1]}" if d else ""


def item_html(h: Hackathon, i: int, today: dt.date) -> str:
    e = html.escape
    title = f'<a href="{e(h.url, quote=True)}">{e(h.name)}</a>' if h.url else e(h.name)
    mode = next((v for k, v in (("on", "Онлайн"), ("off", "Офлайн"), ("hy", "Гибрид"))
                 if h.mode.startswith(k)), "")
    where = " · ".join(x for x in [mode, "" if h.location.lower() == "online" else h.location] if x)
    dates = " – ".join(x for x in [fmt_day(h.start), fmt_day(h.end)] if x)
    lines = [f"<b>{i}. {title}</b>"]
    if where:
        lines.append(f"📍 {e(where)}")
    if dates:
        lines.append(f"📅 {e(dates)}")
    d = parse_date(h.deadline)
    if d and d >= today:
        left = (d - today).days
        lines.append(f"⏳ Тіркелу: {fmt_day(h.deadline)} ("
                     + ("бүгін соңғы күн" if left == 0 else f"{left} күн қалды") + ")")
    if h.prize:
        lines.append(f"🏆 {e(h.prize)}")
    if h.note:
        lines.append(f"<i>{e(h.note)}</i>")
    if h.source:
        lines.append(f"🔎 {e(h.source)}")
    return "\n".join(lines)


def build_messages(items: list[Hackathon], today: dt.date) -> list[str]:
    head = (f"<b>Хакатон кеңсесі</b> · {fmt_day(today.isoformat())}\n"
            f"{len(items)} жаңа хакатон табылды\n")
    chunks, cur = [], head
    for i, h in enumerate(items, 1):
        block = "\n" + item_html(h, i, today) + "\n"
        if len(cur) + len(block) > TG_LIMIT:
            chunks.append(cur.rstrip())
            cur = ""
        cur += block
    chunks.append(cur.rstrip())
    return chunks


def tg(token: str, method: str, **payload):
    r = requests.post(TG_API.format(token=token, method=method), json=payload, timeout=30)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not data.get("ok"):
        # Never print the token: the URL holds it.
        raise RuntimeError(f"Telegram {method}: {data.get('description') or r.status_code}")
    return data.get("result")


def send(token: str, chat_id: str, text: str):
    tg(token, "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
       link_preview_options={"is_disabled": True})


def show_chat_ids(token: str):
    updates = tg(token, "getUpdates") or []
    chats = {}
    for u in updates:
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            chats[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
    if not chats:
        print("Чат табылмады. Ботқа Telegram-да /start деп жазыңыз да, қайта іске қосыңыз.")
    # The ID goes to the chat itself, not to the (possibly public) Actions log.
    for cid, name in chats.items():
        try:
            send(token, str(cid), f"Бұл чаттың ID-і: <code>{cid}</code>\n"
                                  "Оны GitHub-та TELEGRAM_CHAT_ID деген secret етіп сақтаңыз.")
            print(f"Чат ID-і Telegram-ға жіберілді: …{str(cid)[-4:]}")
        except RuntimeError as e:
            print(f"Чат …{str(cid)[-4:]}: жіберілмеді ({e})")


# ---------------------------------------------------------------- main

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return cfg


def collect(cfg: dict, today: dt.date) -> list[Hackathon]:
    lists = []
    if cfg.get("devpost", True):
        lists.append(fetch_devpost(cfg, today))
    lists.append(run_scouts(cfg, today))
    items = [h for h in merge(lists) if is_upcoming(h, today)]
    return sorted(items, key=lambda h: sort_key(h, today))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Хакатондарды іздеп, Telegram-ға жібереді")
    ap.add_argument("--dry-run", action="store_true", help="жібермей, экранға шығару")
    ap.add_argument("--all", action="store_true", help="бұрын жіберілгендерін де жіберу")
    ap.add_argument("--test", action="store_true", help="тест хабарлама жіберу")
    ap.add_argument("--chat-id", action="store_true", help="чат ID-ін көрсету")
    args = ap.parse_args(argv)

    cfg = load_config()
    today = dt.datetime.now(ZoneInfo(cfg.get("timezone") or "UTC")).date()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not args.dry_run and not token:
        log("TELEGRAM_BOT_TOKEN жоқ. README-дегі 1-қадамды қараңыз.")
        return 2
    if args.chat_id:
        show_chat_ids(token)
        return 0
    if not args.dry_run and not chat_id:
        log("TELEGRAM_CHAT_ID жоқ. Алдымен --chat-id арқылы табыңыз.")
        return 2
    if args.test:
        send(token, chat_id, "✅ <b>Хакатон боты</b> жұмыс істейді. Жаңа хакатондар осында келеді.")
        log("Тест хабарлама жіберілді.")
        return 0

    items = collect(cfg, today)
    seen = load_seen()
    fresh = items if args.all else [h for h in items if h.key not in seen]
    fresh = fresh[: int(cfg.get("max_items", 15))]
    log(f"Барлығы {len(items)}, жаңасы {len(fresh)}")

    if not fresh:
        if cfg.get("send_when_empty") and not args.dry_run:
            send(token, chat_id, f"<b>Хакатон кеңсесі</b> · {fmt_day(today.isoformat())}\nБүгін жаңа хакатон жоқ.")
        return 0

    msgs = build_messages(fresh, today)
    if args.dry_run:
        print("\n\n---\n\n".join(msgs))
        return 0
    for m in msgs:
        send(token, chat_id, m)
    for h in fresh:
        seen.setdefault(h.key, today.isoformat())
    save_seen(seen, today)
    log(f"{len(msgs)} хабарлама жіберілді.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
