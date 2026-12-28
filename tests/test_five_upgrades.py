"""Unit and integration tests for all 5 Freefall computer-use upgrades."""

from __future__ import annotations

import argparse
import asyncio
import json
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from freefall import cli
from freefall.audio.lexicon import load_user_lexicon, normalize_tech_terms, stt_vocab_hint
from freefall.audio.stt import GeminiTranscription
from freefall.audio.utterance import clean_transcript, heard_speech
from freefall.cdp import CdpBridge
from freefall.commands import parse_line
from freefall.fastlane import execute_fastlane, match_fastlane
from freefall.server.dispatch import WireSink
from freefall.tasks.skills import CompiledSkill, SkillStep, SkillStore


def _pcm_tone(amp: int, ms: int, rate: int = 24_000) -> bytes:
    n = int(rate * ms / 1000)
    return struct.pack(f"<{n}h", *([amp] * n))


def test_lexicon_fixes_hinglish_and_openrouter_mishearings(tmp_path: Path) -> None:
    assert (
        normalize_tech_terms("opera router pe desktop check karo ki kaun sa model kitna use hua hai")
        == "OpenRouter pe dashboard check karo ki kaun sa model kitna use hua hai"
    )
    assert clean_transcript("[BLANK_AUDIO] open router git hub whats app chat gpt vs code") == (
        "OpenRouter GitHub WhatsApp ChatGPT VS Code"
    )
    # Normal "desktop" outside OpenRouter usage context must stay untouched.
    assert normalize_tech_terms("show my desktop icons") == "show my desktop icons"

    lex_path = tmp_path / "lexicon.json"
    lex_path.write_text(json.dumps({"my app": "KuldeepStudio"}), encoding="utf-8")
    custom = load_user_lexicon(tmp_path)
    assert custom == {"my app": "KuldeepStudio"}
    assert normalize_tech_terms("open my app now", custom=custom) == "open KuldeepStudio now"
    assert "KuldeepStudio" in stt_vocab_hint(custom)

    stt = GeminiTranscription("gemini-3.5-flash-lite", "k", "https://example.invalid", language="hi")
    assert "OpenRouter" in stt.prompt
    assert "Transcribe this audio verbatim" in stt.prompt


def test_heard_speech_min_voiced_ms() -> None:
    short = _pcm_tone(4000, 60) + _pcm_tone(0, 600)
    assert heard_speech(short, 24_000) is True
    assert heard_speech(short, 24_000, min_voiced_ms=300) is False
    long_voiced = _pcm_tone(4000, 360)
    assert heard_speech(long_voiced, 24_000, min_voiced_ms=300) is True


def test_fastlane_matching() -> None:
    fl = match_fastlane("OpenRouter pe dashboard check karo ki kaun sa model kitna use hua hai")
    assert fl is not None and fl.kind == "openrouter_usage"
    assert match_fastlane("battery status").kind == "system_status"
    assert match_fastlane("check battery status").kind == "system_status"
    assert match_fastlane("ram usage").kind == "system_status"
    assert match_fastlane("clipboard dikhao").kind == "clipboard_read"
    assert match_fastlane("open youtube and play a song") is None


def test_fastlane_openrouter_usage_redacts_and_formats() -> None:
    key_val = "sk-or-v1-secret1234567890abcdef"
    cfg = SimpleNamespace(
        api_key=lambda v: key_val if v == "openrouter" else None,
        provider="openrouter:deepseek/deepseek-v4.1-flash-1214",
        decider="gemini:gemini-decision-2",
        stt="gemini:gemini-3.5-flash-lite",
    )

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str, headers=None):
            if url.endswith("/key"):
                return _FakeResp(
                    200,
                    {
                        "data": {
                            "usage": 0.1234,
                            "usage_daily": 0.0123,
                            "limit": 5.0,
                            "limit_remaining": 4.8766,
                            "is_free_tier": False,
                        }
                    },
                )
            return _FakeResp(200, {"data": {"total_credits": 10.0, "total_usage": 0.5}})

    with patch("freefall.fastlane.httpx.AsyncClient", _FakeClient):
        out = asyncio.run(execute_fastlane(match_fastlane("check openrouter usage"), cfg))
    assert "OpenRouter usage" in out
    assert "$0.1234" in out
    assert "$9.5000" in out
    assert "deepseek/deepseek-v4.1-flash-1214" in out
    assert key_val not in out


def test_fastlane_clipboard_redacts_secrets() -> None:
    cfg = SimpleNamespace()
    with patch("freefall.fastlane._read_windows_clipboard", return_value="OPENAI_API_KEY=sk-1234567890abcdefghij"):
        out = asyncio.run(execute_fastlane(match_fastlane("what is in my clipboard"), cfg))
    assert "redacted" in out.lower()
    assert "sk-1234567890" not in out


def test_fastlane_system_status() -> None:
    cfg = SimpleNamespace()
    out = asyncio.run(execute_fastlane(match_fastlane("system status"), cfg))
    assert "System status" in out
    assert "Disk free" in out


def test_cdp_navigate_background_does_not_bring_to_front() -> None:
    async def run():
        bridge = CdpBridge(auto_launch=False)
        bridge._ws = object()  # pretend connected
        bridge.active_page = AsyncMock(return_value={"targetId": "t1", "url": "https://example.com"})
        bridge.attach = AsyncMock(return_value="s1")
        bridge.send = AsyncMock(return_value={})
        bridge.bring_to_front = AsyncMock(return_value=True)

        await bridge.navigate("https://openrouter.ai/activity", activate=False)
        bridge.bring_to_front.assert_not_awaited()

        await bridge.navigate("https://openrouter.ai/activity", activate=True)
        bridge.bring_to_front.assert_awaited_once_with("t1")

    asyncio.run(run())


def test_wiresink_allows_silent_bg_cdp_but_guards_drive_mode() -> None:
    async def run():
        fake_cdp = SimpleNamespace(
            include_default_profiles=False,
            is_foreground_browser=lambda: False,
            click_element=AsyncMock(return_value={"ok": True}),
            type_text=AsyncMock(return_value={"ok": True}),
            navigate=AsyncMock(return_value={"ok": True}),
        )
        frame = SimpleNamespace(width=1280, height=720, t=1.0, seq=1)
        cmd = parse_line('cdp_click "Play"', width=1280, height=720)

        def _make_session(mode: str):
            return SimpleNamespace(
                mode=mode,
                local=False,
                private_capture=False,
                target_app=None,
                cdp=fake_cdp,
                clock=SimpleNamespace(now=lambda: 1.0),
                validate_mode=lambda m: None,
                scripted_ok=lambda m: True,
            )

        bg_sink = WireSink(_make_session("background"))
        bg_res = await bg_sink.execute(cmd, frame)
        assert bg_res.error is None
        fake_cdp.click_element.assert_awaited_once_with("Play")

        drive_sink = WireSink(_make_session("drive"))
        drive_res = await drive_sink.execute(cmd, frame)
        assert drive_res.error is not None and "not in foreground" in drive_res.error

    asyncio.run(run())


def test_cli_skills_json_list_and_delete(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "skills.sqlite"
    store = SkillStore(db_path)
    sid = store.save(
        CompiledSkill(
            intent_key="open youtube",
            raw_request="open youtube",
            platform="windows",
            app="Chrome",
            steps=(SkillStep(kind="cdp_navigate", target="https://www.youtube.com"),),
            param_count=0,
        )
    )
    store.close()

    fake_cfg = SimpleNamespace(data_dir=str(tmp_path))
    with patch("freefall.cli._config_from_args", return_value=fake_cfg):
        rc = cli.cmd_skills(argparse.Namespace(skills_cmd="list", json=True, config=None))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert len(payload["skills"]) == 1
    assert payload["skills"][0]["id"] == sid
    assert payload["skills"][0]["steps"] == 1

    with patch("freefall.cli._config_from_args", return_value=fake_cfg):
        rc = cli.cmd_skills(argparse.Namespace(skills_cmd="delete", id=sid, json=True, config=None))
    assert rc == 0
    del_payload = json.loads(capsys.readouterr().out)
    assert del_payload == {"ok": True, "id": sid}
