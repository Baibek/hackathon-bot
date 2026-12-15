import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "builder"))
import build  # noqa: E402


@pytest.mark.parametrize("text,slug", [
    ("https://build-ai.devpost.com/", "build-ai"),
    ("https://devpost.com/software/cool-thing", "cool-thing"),
    ("https://www.instagram.com/hacknukz/", "hacknukz"),
    ("Astana AI Hack 2027", "astana-ai-hack-2027"),
    ("Қазақстан хакатоны", "qazaqstan-hakatony"),
    ("!!!", "project"),
])
def test_slugify(text, slug):
    assert build.slugify(text) == slug


def test_prompt_keeps_braces_and_inserts_input():
    p = build.render_prompt("Hack {weird}", "", dt.date(2026, 12, 15))
    assert "Hackathon: Hack {weird}" in p and "wishes: none" in p and "2026-12-15" in p
    assert '{"title": ""' in p  # SUMMARY.json example survives .format()


def test_find_secrets(tmp_path):
    (tmp_path / "ok.py").write_text("print('hi')")
    (tmp_path / "bad.env").write_text("KEY=sk-ant-api03-" + "a" * 30)
    (tmp_path / "tg.txt").write_text("123456789:" + "B" * 35)
    assert sorted(build.find_secrets(tmp_path)) == ["bad.env", "tg.txt"]


def test_done_message_escaped():
    s = {"title": "Qadam <AI>", "one_liner": "Helps & guides", "tech": ["Python"], "run": "python app.py",
         "tests_passed": True, "deadline": "2027-01-10", "rules_risk": "low", "summary_kk": "Жоба дайын."}
    t = build.done_message(s, "Hack", "https://github.com/me/r/tree/project/x", "https://z.zip", 4.2)
    assert "Qadam &lt;AI&gt;" in t and "Helps &amp; guides" in t and "✅ өтті" in t
    assert "🟡" in t and "$4.20" in t and "10 қаң" in t and "\n\n\n" not in t


def test_prepare_and_publish(tmp_path, monkeypatch):
    out = tmp_path / "gh_out"
    monkeypatch.setenv("HACKATHON", "Astana AI Hack")
    monkeypatch.setenv("WORK", str(tmp_path / "work"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert build.cmd_prepare() == 0
    vals = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert vals["branch"].startswith("project/astana-ai-hack-") and vals["model"] == "claude-opus-5-5"
    assert (tmp_path / "work" / "prompt.md").read_text().count("Astana AI Hack") == 1

    # publish to a local bare repo instead of GitHub
    proj = tmp_path / "work" / "project"
    (proj / "README.md").write_text("# demo")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    real_run = subprocess.run

    def fake_run(args, **kw):
        if args[:2] == ["git", "push"]:
            args = ["git", "push", "-q", str(bare), args[-1]]
        return real_run(args, **kw)
    monkeypatch.setattr(build.subprocess, "run", fake_run)
    monkeypatch.setenv("BRANCH", vals["branch"])
    monkeypatch.setenv("GH_TOKEN", "x")
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/repo")
    assert build.cmd_publish() == 0
    refs = real_run(["git", "-C", str(bare), "branch"], capture_output=True, text=True).stdout
    assert vals["branch"] in refs


def test_publish_refuses_secrets(tmp_path, monkeypatch):
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "config.py").write_text("KEY='sk-ant-api03-" + "z" * 30 + "'")
    monkeypatch.setenv("WORK", str(tmp_path))
    monkeypatch.setenv("BRANCH", "project/x")
    assert build.cmd_publish() == 1


def test_notify_failure_and_success(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(build.bot, "send", lambda token, chat, text: sent.append(text))
    for k, v in {"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_CHAT_ID": "42", "GITHUB_REPOSITORY": "me/repo",
                 "GITHUB_RUN_ID": "77", "BRANCH": "project/x", "HACKATHON": "Hack", "WORK": str(tmp_path),
                 "PUBLISHED": "failure"}.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "project").mkdir()
    assert build.cmd_notify() == 0
    assert "аяқталмады" in sent[-1] and "/actions/runs/77" in sent[-1]
    (tmp_path / "project" / "SUMMARY.json").write_text(json.dumps({"title": "T", "tests_passed": True}))
    (tmp_path / "claude.json").write_text(json.dumps({"total_cost_usd": 3.5}))
    monkeypatch.setenv("PUBLISHED", "success")
    assert build.cmd_notify() == 0
    assert "Жоба дайын" in sent[-1] and "tree/project/x" in sent[-1] and "$3.50" in sent[-1]
