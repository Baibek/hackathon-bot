import datetime as dt
import json
from types import SimpleNamespace

import pytest

import bot

TODAY = dt.date(2026, 12, 15)


# ---------- dates

@pytest.mark.parametrize("raw,expected", [
    ("Nov 04 - Dec 16, 2026", ("2026-11-04", "2026-12-16")),
    ("Dec 01, 2026 - Jan 15, 2027", ("2026-12-01", "2027-01-15")),
    ("Dec 20 - Jan 15, 2027", ("2026-12-20", "2027-01-15")),
    ("Jan 05 - 20, 2027", ("2027-01-05", "2027-01-20")),
    ("garbage", ("", "")),
    ("", ("", "")),
])
def test_parse_devpost_dates(raw, expected):
    assert bot.parse_devpost_dates(raw) == expected


def test_devpost_item():
    raw = {
        "title": "Build with AI", "url": "https://build-ai.devpost.com/",
        "displayed_location": {"location": "Online"},
        "submission_period_dates": "Dec 01, 2026 - Jan 15, 2027",
        "prize_amount": "$<span data-currency-value>25,000</span>",
        "themes": [{"id": 1, "name": "Machine Learning/AI"}],
        "organization_name": "Acme",
    }
    h = bot.devpost_item(raw)
    assert h.mode == "online" and h.location == ""
    assert h.deadline == "2027-01-15" and h.prize == "$25,000"
    assert h.topics == ["Machine Learning/AI"]
    assert bot.devpost_matches(h, raw, {"format": "Онлайн"})
    assert not bot.devpost_matches(h, raw, {"format": "Офлайн"})
    assert not bot.devpost_matches(h, raw, {"devpost_keywords": ["fintech"]})
    assert bot.devpost_matches(h, raw, {"devpost_keywords": ["ai"]})


def test_fetch_devpost_filters_window(monkeypatch):
    page = {"hackathons": [
        {"title": "Soon", "url": "https://a.devpost.com/", "displayed_location": {"location": "Online"},
         "submission_period_dates": "Dec 01, 2026 - Jan 15, 2027"},
        {"title": "Too late", "url": "https://b.devpost.com/", "displayed_location": {"location": "Online"},
         "submission_period_dates": "Jan 01 - Dec 01, 2027"},
        {"title": "Invite", "url": "https://c.devpost.com/", "invite_only": True,
         "displayed_location": {"location": "Online"}, "submission_period_dates": "Dec 01, 2026 - Jan 15, 2027"},
    ]}
    calls = []

    def fake_get(url, **kw):
        calls.append(kw["params"]["page"])
        data = page if kw["params"]["page"] == 1 else {"hackathons": []}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    monkeypatch.setattr(bot.requests, "get", fake_get)
    out = bot.fetch_devpost({"months": 3}, TODAY)
    assert [h.name for h in out] == ["Soon"]
    assert calls == [1, 2]


def test_fetch_devpost_survives_network_error(monkeypatch):
    def boom(*a, **k):
        raise bot.requests.ConnectionError("down")
    monkeypatch.setattr(bot.requests, "get", boom)
    assert bot.fetch_devpost({"months": 3}, TODAY) == []


# ---------- Claude scouts

def test_extract_json_variants():
    assert bot.extract_json('{"items":[]}') == {"items": []}
    assert bot.extract_json('Here you go:\n```json\n{"items":[{"name":"A"}]}\n```') == {"items": [{"name": "A"}]}
    assert bot.extract_json('I searched {a lot}. {"items":[{"name":"B"}]}') == {"items": [{"name": "B"}]}
    assert bot.extract_json("no json here") is None


def test_clean_item_drops_bad_urls_and_empty():
    assert bot.clean_item({"name": ""}, "x") is None
    h = bot.clean_item({"name": "X", "url": "javascript:alert(1)", "topics": "AI"}, "x")
    assert h.url == "" and h.topics == []


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        return self.responses.pop(0)


def text_resp(text, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)])


def test_ask_scout_handles_pause_turn():
    payload = json.dumps({"items": [{"name": "Astana AI Hack", "url": "https://example.kz/hack",
                                     "deadline": "2026-12-20", "mode": "offline"}]})
    msgs = FakeMessages([
        SimpleNamespace(stop_reason="pause_turn", content=[SimpleNamespace(type="server_tool_use")]),
        text_resp("Found one.\n" + payload),
    ])
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    cfg = dict(bot.DEFAULT_CONFIG)
    out = bot.ask_scout(client, "kz", cfg, TODAY)
    assert [h.name for h in out] == ["Astana AI Hack"]
    assert out[0].source == "Дана"
    first = msgs.calls[0]
    assert first["model"] == "claude-opus-5-5"
    assert first["fallbacks"] == "default"
    assert first["tools"][0]["type"] == "web_search_20260318"
    assert len(msgs.calls[1]["messages"]) == 2  # paused turn sent back


def test_instagram_scout_limits_domain_and_labels_source():
    payload = json.dumps({"items": [{"name": "IT жарысы", "url": "https://www.instagram.com/p/abc/",
                                     "deadline": "2026-12-25"}]})
    msgs = FakeMessages([text_resp(payload)])
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    cfg = dict(bot.DEFAULT_CONFIG, instagram_accounts=["astanahub", "@techgarden"])
    out = bot.ask_scout(client, "instagram", cfg, TODAY)
    assert out[0].source == "Instagram · Айгерім"
    tool = msgs.calls[0]["tools"][0]
    assert tool["allowed_domains"] == ["instagram.com"]
    prompt = msgs.calls[0]["messages"][0]["content"]
    assert "@astanahub" in prompt and "@techgarden" in prompt and "жарыс" in prompt


def test_other_scouts_search_whole_web():
    msgs = FakeMessages([text_resp('{"items":[]}')])
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    bot.ask_scout(client, "online", dict(bot.DEFAULT_CONFIG), TODAY)
    assert "allowed_domains" not in msgs.calls[0]["tools"][0]


def test_ask_scout_refusal_returns_empty():
    msgs = FakeMessages([text_resp("", stop="refusal")])
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    assert bot.ask_scout(client, "ai", dict(bot.DEFAULT_CONFIG), TODAY) == []


def test_run_scouts_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert bot.run_scouts(dict(bot.DEFAULT_CONFIG), TODAY) == ([], [])


# ---------- merge, sort, messages

def H(name, url="", **kw):
    return bot.Hackathon(name=name, url=url, **kw)


def test_merge_dedupes_by_url_and_fills_gaps():
    a = H("A", "https://www.x.com/a/", source="Devpost")
    b = H("A again", "https://x.com/a", prize="$1", source="Ерасыл")
    out = bot.merge([[a], [b]])
    assert len(out) == 1 and out[0].prize == "$1" and out[0].source == "Devpost"


def test_upcoming_and_sort():
    past = H("old", end="2026-12-01")
    soon = H("soon", deadline="2026-12-18")
    later = H("later", deadline="2027-02-01")
    nodate = H("nodate")
    items = [h for h in [past, later, nodate, soon] if bot.is_upcoming(h, TODAY)]
    items.sort(key=lambda h: bot.sort_key(h, TODAY))
    assert [h.name for h in items] == ["soon", "later", "nodate"]


def test_message_html_escaped_and_chunked():
    evil = H("<script>", "https://e.com/?a=1&b=2", deadline="2026-12-15", mode="online",
             location="Online", prize="$5 <b>", note="Жақсы & тегін")
    txt = bot.item_html(evil, 1, TODAY)
    assert "&lt;script&gt;" in txt and "a=1&amp;b=2" in txt
    assert "бүгін соңғы күн" in txt and "Онлайн" in txt and "📍 Онлайн\n" in txt
    many = [H(f"Hackathon {i}" + "x" * 300, f"https://e.com/{i}", note="n" * 200) for i in range(40)]
    chunks = bot.build_messages(many, TODAY)
    assert len(chunks) > 1 and all(len(c) <= 4096 for c in chunks)
    assert sum(c.count("<b>") for c in chunks) == 41  # header + 40 items


# ---------- main flow

@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "SEEN_PATH", tmp_path / "seen.json")
    monkeypatch.setattr(bot, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(bot, "DIGEST_PATH", tmp_path / "last_digest.json")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    sent = []
    monkeypatch.setattr(bot, "send", lambda token, chat, text: sent.append(text))
    items = [H("One", "https://e.com/1", deadline="2027-01-10"), H("Two", "https://e.com/2")]
    accounts = []
    monkeypatch.setattr(bot, "collect", lambda cfg, today: (list(items), list(accounts)))
    return SimpleNamespace(sent=sent, items=items, accounts=accounts, tmp=tmp_path)


def test_main_sends_only_new(env):
    assert bot.main([]) == 0
    assert len(env.sent) == 1 and "2 жаңа хакатон" in env.sent[0]
    seen = json.loads((env.tmp / "seen.json").read_text())
    assert set(seen) == {"e.com/1", "e.com/2"}
    env.sent.clear()
    assert bot.main([]) == 0
    assert env.sent == []  # nothing new the second day
    env.items.append(H("Three", "https://e.com/3"))
    assert bot.main([]) == 0
    assert len(env.sent) == 1 and "1 жаңа хакатон" in env.sent[0] and "Three" in env.sent[0]


def test_main_requires_secrets(monkeypatch, env):
    monkeypatch.delenv("TELEGRAM_CHAT_ID")
    assert bot.main([]) == 2
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert bot.main([]) == 2


def test_tg_error_hides_token(monkeypatch):
    resp = SimpleNamespace(status_code=401, json=lambda: {"ok": False, "description": "Unauthorized"})
    monkeypatch.setattr(bot.requests, "post", lambda *a, **k: resp)
    with pytest.raises(RuntimeError) as e:
        bot.tg("123:SECRET", "sendMessage", chat_id=1, text="x")
    assert "SECRET" not in str(e.value) and "Unauthorized" in str(e.value)


def test_chat_id_goes_to_telegram_not_log(monkeypatch, capsys):
    upd = [{"message": {"chat": {"id": -1001234567890, "title": "Team"}}}]
    sent = []
    monkeypatch.setattr(bot, "tg", lambda token, method, **kw: upd)
    monkeypatch.setattr(bot, "send", lambda token, chat, text: sent.append((chat, text)))
    bot.show_chat_ids("123:abc")
    out = capsys.readouterr().out
    assert "-1001234567890" not in out and "7890" in out
    assert sent and sent[0][0] == "-1001234567890" and "-1001234567890" in sent[0][1]


# ---------- Instagram: two steps and organizer accounts

def test_instagram_verifies_undated_leads_on_whole_web():
    step1 = json.dumps({
        "items": [{"name": "Dated post", "url": "https://www.instagram.com/p/a1/", "deadline": "2026-12-28"}],
        "accounts": [{"handle": "@hacknukz", "name": "HackNU"}, {"handle": "p"}, {"handle": "bad handle!"},
                     {"url": "https://www.instagram.com/kazhackstan.kz/"}],
        "leads": [{"name": "Case Cup", "organizer_handle": "qclkz", "post_url": "https://www.instagram.com/p/b2/",
                   "hint": "registration open"}],
    })
    step2 = json.dumps({"items": [{"name": "Case Cup", "url": "https://qcl.kz/case", "deadline": "2027-01-20"}]})
    msgs = FakeMessages([text_resp(step1), text_resp(step2)])
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    items, accounts = bot.ask_instagram(client, dict(bot.DEFAULT_CONFIG), TODAY)
    assert [h.name for h in items] == ["Dated post", "Case Cup"]
    assert all(h.source == "Instagram · Айгерім" for h in items)
    assert [a.handle for a in accounts] == ["hacknukz", "kazhackstan.kz"]
    assert msgs.calls[0]["tools"][0]["allowed_domains"] == ["instagram.com"]
    assert "allowed_domains" not in msgs.calls[1]["tools"][0]  # verification searches the whole web
    assert "Case Cup" in msgs.calls[1]["messages"][0]["content"]


def test_instagram_without_leads_makes_one_call():
    msgs = FakeMessages([text_resp('{"items":[],"accounts":[],"leads":[]}')])
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    assert bot.ask_instagram(client, dict(bot.DEFAULT_CONFIG), TODAY) == ([], [])
    assert len(msgs.calls) == 1


def test_accounts_message_escaped():
    txt = bot.accounts_html([bot.IgAccount("hacknukz", "HackNU <3", "Студенттік хакатон & т.б.")])
    assert 'href="https://www.instagram.com/hacknukz/"' in txt
    assert "HackNU &lt;3" in txt and "&amp; т.б." in txt


def test_main_sends_new_accounts_once(env):
    env.items.clear()
    env.accounts.append(bot.IgAccount("hacknukz", "HackNU"))
    assert bot.main([]) == 0
    assert len(env.sent) == 1 and "@hacknukz" in env.sent[0]
    env.sent.clear()
    assert bot.main([]) == 0
    assert env.sent == []


# ---------- /build commands

def test_parse_build_and_resolve():
    assert bot.parse_build("/build 3 | Python, AI") == ("3", "Python, AI")
    assert bot.parse_build("/build@my_bot https://x.io/h") == ("https://x.io/h", "")
    assert bot.parse_build("/build") == ("", "")
    assert bot.parse_build("hello") is None
    digest = [{"n": 3, "name": "Astana AI Hack", "url": "https://x.kz/h"}]
    assert bot.resolve_target("3", digest) == "Astana AI Hack https://x.kz/h"
    assert bot.resolve_target("9", digest) is None
    assert bot.resolve_target("Some Hack", digest) == "Some Hack"


def test_main_saves_digest_and_hint(env):
    assert bot.main([]) == 0
    digest = json.loads((env.tmp / "last_digest.json").read_text())
    assert [d["n"] for d in digest] == [1, 2] and digest[0]["url"] == "https://e.com/1"
    assert "/build 1" in env.sent[-1]


@pytest.fixture
def tgfake(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "DIGEST_PATH", tmp_path / "last_digest.json")
    (tmp_path / "last_digest.json").write_text(json.dumps([{"n": 1, "name": "Hack One", "url": "https://h1.io"}]))
    state = SimpleNamespace(updates=[], calls=[], sent=[], dispatched=[])

    def fake_tg(token, method, **kw):
        state.calls.append((method, kw))
        if method == "getUpdates":
            return [] if "offset" in kw else list(state.updates)
        return {}
    monkeypatch.setattr(bot, "tg", fake_tg)
    monkeypatch.setattr(bot, "send", lambda token, chat, text: state.sent.append((chat, text)))
    monkeypatch.setattr(bot, "dispatch_build", lambda *a: state.dispatched.append(a))
    return state


def upd(uid, chat, text):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "text": text}}


def test_commands_only_owner_and_confirm_first(tgfake):
    tgfake.updates = [upd(10, 999, "/build 1"), upd(11, 42, "/build 1 | Python"), upd(12, 42, "/build 7"),
                      upd(13, 42, "/help"), upd(14, 42, "just chatting")]
    assert bot.process_commands("t", "42", "gh", "me/repo", "main") == 1
    assert tgfake.dispatched == [("gh", "me/repo", "main", "Hack One https://h1.io", "Python")]
    assert tgfake.calls[1] == ("getUpdates", {"offset": 15, "timeout": 0})  # confirmed before work
    texts = [t for c, t in tgfake.sent]
    assert all(c == "42" for c, t in tgfake.sent)
    assert any("жасалып жатыр" in t for t in texts)
    assert any("7-нөмірлі" in t for t in texts)
    assert any("Жоба агенті" in t for t in texts)


def test_commands_skipped_without_chat_id(monkeypatch, tgfake):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    tgfake.updates = [upd(1, 42, "/build 1")]
    assert bot.main(["--commands"]) == 0
    assert tgfake.calls == []  # setup: leave messages for --chat-id
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert bot.main(["--commands"]) == 0  # no token yet: no failed runs every 10 minutes


def test_dispatch_build_request(monkeypatch):
    seen = {}

    def fake_post(url, **kw):
        seen.update(url=url, **kw)
        return SimpleNamespace(status_code=204)
    monkeypatch.setattr(bot.requests, "post", fake_post)
    bot.dispatch_build("tok", "me/repo", "main", "Hack", "AI")
    assert seen["url"].endswith("/repos/me/repo/actions/workflows/build-project.yml/dispatches")
    assert seen["json"] == {"ref": "main", "inputs": {"hackathon": "Hack", "wishes": "AI"}}
    assert seen["headers"]["Authorization"] == "Bearer tok"
    monkeypatch.setattr(bot.requests, "post", lambda *a, **k: SimpleNamespace(status_code=403))
    with pytest.raises(RuntimeError):
        bot.dispatch_build("tok", "me/repo", "main", "Hack", "")
