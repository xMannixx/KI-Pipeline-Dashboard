from __future__ import annotations

import io
import json
import os
from datetime import datetime
from pathlib import Path

import pytest

import pipeline.api_clients as api_clients
import pipeline.cursor_bridge as cursor_bridge
import pipeline.konzertmeister as konzertmeister
import pipeline.reviewer as reviewer
from pipeline import state_machine as sm
from pipeline.models import Phase, PipelineRun


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def _setup_temp_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    audit_file = data_dir / "audit.jsonl"
    monkeypatch.setattr(sm, "DATA_DIR", data_dir)
    monkeypatch.setattr(sm, "AUDIT_FILE", audit_file)
    return data_dir


def test_api_clients_handle_multiple_provider_paths(monkeypatch, tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[anthropic]\nprompt_cache_ttl = '1h'\n", encoding="utf-8")
    monkeypatch.setattr(api_clients, "dashboard_config_path", lambda _repo_root: cfg_path)

    assert api_clients._anthropic_ephemeral_cache_control() == {"type": "ephemeral", "ttl": "1h"}

    unknown = api_clients.call_llm("unknown", "model", "prompt", "key")
    assert unknown["success"] is False
    assert "Unbekannter Provider" in unknown["error"]


def test_call_google_builds_system_instruction_and_reports_usage(monkeypatch) -> None:
    captured: dict[str, object] = {}
    times = iter((100.0, 102.4))

    def fake_urlopen(req, timeout: int):
        captured["timeout"] = timeout
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResponse(
            {
                "candidates": [{"content": {"parts": [{"text": "Gemini output"}]}}],
                "usageMetadata": {"cachedContentTokenCount": 9, "thoughtsTokenCount": 7},
            }
        )

    monkeypatch.setattr(api_clients.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(api_clients.time, "time", lambda: next(times))

    result = api_clients._call_google(
        model="gemini-2.5-pro",
        prompt="Bitte pruefen",
        api_key="secret",
        system_prompt="Systemkontext",
        thinking_effort="medium",
        temperature=0.4,
        max_tokens=321,
    )

    body = captured["body"]
    assert result == {
        "success": True,
        "text": "Gemini output",
        "error": None,
        "duration": 2.4,
        "cache_read_tokens": 9,
        "cache_write_tokens": 0,
        "thinking_budget": 7,
    }
    assert captured["timeout"] == 180
    assert body["systemInstruction"] == {"parts": [{"text": "Systemkontext"}]}
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 8000}
    assert body["generationConfig"]["maxOutputTokens"] == 321


def test_call_anthropic_enables_sonnet_thinking_and_reads_cache_usage(monkeypatch) -> None:
    captured: dict[str, object] = {}
    times = iter((200.0, 203.2))

    def fake_urlopen(req, timeout: int):
        captured["timeout"] = timeout
        captured["headers"] = dict(req.headers)
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResponse(
            {
                "content": [{"type": "text", "text": "Anthropic output"}],
                "usage": {
                    "cache_read_input_tokens": 13,
                    "cache_creation_input_tokens": 21,
                },
            }
        )

    monkeypatch.setattr(api_clients.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(api_clients.time, "time", lambda: next(times))
    monkeypatch.setattr(
        api_clients, "_anthropic_ephemeral_cache_control", lambda: {"type": "ephemeral", "ttl": "1h"}
    )

    result = api_clients._call_anthropic(
        model="claude-sonnet-4-6",
        prompt="Prompt",
        api_key="secret",
        system_prompt="System",
        thinking_effort="medium",
        temperature=0.2,
        max_tokens=1000,
    )

    body = captured["body"]
    headers = captured["headers"]
    assert result == {
        "success": True,
        "text": "Anthropic output",
        "error": None,
        "duration": 3.2,
        "cache_read_tokens": 13,
        "cache_write_tokens": 21,
        "thinking_budget": 8000,
    }
    assert captured["timeout"] == 600
    assert body["temperature"] == 1
    assert body["max_tokens"] == 12096
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 8000}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "interleaved-thinking-2025-05-14" in headers["Anthropic-beta"]


def test_call_openai_and_deepseek_cover_success_and_http_error(monkeypatch) -> None:
    openai_seen: dict[str, object] = {}
    openai_times = iter((300.0, 301.5))

    def fake_openai_urlopen(req, timeout: int):
        openai_seen["timeout"] = timeout
        openai_seen["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResponse(
            {
                "choices": [{"message": {"content": "OpenAI output"}}],
                "usage": {"prompt_tokens_details": {"cached_tokens": 11}},
            }
        )

    monkeypatch.setattr(api_clients.urllib.request, "urlopen", fake_openai_urlopen)
    monkeypatch.setattr(api_clients.time, "time", lambda: next(openai_times))
    openai_result = api_clients._call_openai(
        model="o3-mini",
        prompt="Prompt",
        api_key="key",
        system_prompt="System",
        temperature=0.8,
    )

    openai_body = openai_seen["body"]
    assert openai_result["success"] is True
    assert openai_result["cache_read_tokens"] == 11
    assert "temperature" not in openai_body
    assert openai_body["messages"][0] == {"role": "system", "content": "System"}

    deepseek_times = iter((400.0, 401.0))
    monkeypatch.setattr(api_clients.time, "time", lambda: next(deepseek_times))
    http_error = api_clients.urllib.error.HTTPError(
        url="https://api.deepseek.com/v1/chat/completions",
        code=429,
        msg="Too Many Requests",
        hdrs=None,
        fp=io.BytesIO(b'{"error":"rate limit"}'),
    )
    monkeypatch.setattr(api_clients.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(http_error))

    deepseek_result = api_clients._call_deepseek(
        model="deepseek-r1",
        prompt="Prompt",
        api_key="key",
        system_prompt="System",
    )

    assert deepseek_result["success"] is False
    assert deepseek_result["error"] == 'HTTP 429: {"error":"rate limit"}'


def test_write_cursor_task_strips_fences_and_sanitizes_filename(monkeypatch, tmp_path: Path) -> None:
    class _FrozenDateTime:
        @staticmethod
        def now() -> datetime:
            return datetime(2026, 5, 24, 12, 34, 56)

    monkeypatch.setattr(cursor_bridge, "_get_workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cursor_bridge, "datetime", _FrozenDateTime)

    result = cursor_bridge.write_cursor_task("```yaml\nfoo: bar\n```", title="Task mit Leerzeichen/Slash")

    assert result["success"] is True
    saved_path = Path(result["file_path"])
    assert saved_path.read_text(encoding="utf-8") == "foo: bar"
    assert result["filename"] == "CURSOR_AUFTRAG_Task_mit_Leerzeichen_Slash_20260524_123456.yaml"


def test_write_cursor_task_returns_error_when_workspace_lookup_fails(monkeypatch) -> None:
    monkeypatch.setattr(cursor_bridge, "_get_workspace_path", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    result = cursor_bridge.write_cursor_task("foo: bar")

    assert result == {
        "success": False,
        "file_path": None,
        "filename": None,
        "error": "boom",
    }


def test_konzertmeister_helpers_and_generation_paths(monkeypatch) -> None:
    monkeypatch.setattr(
        konzertmeister,
        "_get_config",
        lambda: {
            "provider": "openai",
            "model": "o3-mini",
            "system_prompt": "Basis",
            "anti_mogel": "Keine Tricks",
            "temperature": 0.55,
            "max_tokens": 777,
        },
    )

    calls: list[dict[str, object]] = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        if "reviewer=" in kwargs["prompt"]:
            return {"success": False, "text": "", "error": "LLM down", "duration": 1.1}
        if "Konsolidierte Review-Analyse" in kwargs["prompt"]:
            return {
                "success": True,
                "text": "titel: Aufgabe",
                "error": None,
                "duration": 2.0,
                "cache_read_tokens": 4,
                "cache_write_tokens": 5,
                "thinking_budget": 6,
            }
        return {
            "success": True,
            "text": "```yaml\nauftrag:\n  titel: Test\n```",
            "error": None,
            "duration": 1.5,
            "cache_read_tokens": 1,
            "cache_write_tokens": 2,
            "thinking_budget": 3,
        }

    monkeypatch.setattr(konzertmeister, "call_llm", fake_call_llm)
    monkeypatch.setenv("OPENAI_API_KEY", "env-openai-key")

    review = konzertmeister.generate_review_yaml(
        description="Beschreibung",
        content="A" * 13000,
        api_keys={},
    )
    consolidated = konzertmeister.consolidate_reviews(
        review_yaml="auftrag: test",
        reviews={"Gemini": "Fund 1", "Claude": "Fund 2"},
        api_keys={"openai": "session-key"},
    )
    task = konzertmeister.generate_cursor_task(
        consolidation="Kontext",
        title="Neue Aufgabe",
        api_keys={},
    )

    assert konzertmeister._fmt("Hallo {name}!", name="Welt", unused="{name}") == "Hallo Welt!"
    assert konzertmeister._get_api_key({}, "openai") == "env-openai-key"
    assert review["yaml_text"] == "auftrag:\n  titel: Test"
    assert review["cache_write_tokens"] == 2
    assert consolidated["success"] is False
    assert consolidated["error"] == "LLM down"
    assert task["task_markdown"] == "titel: Aufgabe"
    assert task["thinking_budget"] == 6
    assert calls[0]["api_key"] == "env-openai-key"
    assert calls[1]["api_key"] == "session-key"
    assert calls[0]["system_prompt"] == "Basis\nKeine Tricks"
    assert "A" * 12000 in calls[0]["prompt"]
    assert "A" * 12001 not in calls[0]["prompt"]
    assert '<review reviewer="Gemini">' in calls[1]["prompt"]


def test_reviewer_tracks_success_errors_and_context(monkeypatch) -> None:
    class _ImmediateThread:
        def __init__(self, target, args=(), daemon: bool = False) -> None:
            self._target = target
            self._args = args

        def start(self) -> None:
            self._target(*self._args)

    monkeypatch.setattr(
        reviewer,
        "_load_reviewer_configs",
        lambda: {
            "g": {
                "provider": "google",
                "model": "gemini",
                "name": "Gemini",
                "role": "Security",
                "temperature": 0.1,
            },
            "o": {
                "provider": "openai",
                "model": "o3-mini",
                "name": "OpenAI",
                "role": "Performance",
            },
        },
    )
    monkeypatch.setattr(reviewer.threading, "Thread", _ImmediateThread)

    calls: list[dict[str, object]] = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        if kwargs["provider"] == "openai":
            return {"success": False, "text": "", "error": "kaputt", "duration": 0.7}
        return {
            "success": True,
            "text": "gefunden",
            "error": None,
            "duration": 0.5,
            "cache_read_tokens": 2,
            "cache_write_tokens": 3,
            "thinking_budget": 4,
        }

    monkeypatch.setattr(reviewer, "call_llm", fake_call_llm)
    monkeypatch.setenv("GOOGLE_API_KEY", "env-google")

    reviewer.run_parallel_reviews(
        run_id="run-1",
        prompt="Bitte reviewen",
        selected_reviewers=None,
        api_keys={"openai": "session-openai"},
        context_sheet="Stand der Dinge",
        thinking_effort="high",
        temperature=0.9,
    )

    state = reviewer.get_review_state("run-1")
    results = reviewer.get_review_results("run-1")
    assert state is not None
    assert state["running"] is False
    assert reviewer.is_review_complete("run-1") is True
    assert results["done_count"] == 2
    assert results["results"]["g"]["ki_name"] == "Gemini"
    assert results["errors"]["o"]["error"] == "kaputt"
    assert calls[0]["api_key"] == "env-google"
    assert calls[1]["api_key"] == "session-openai"
    assert calls[0]["temperature"] == 0.9
    assert "Aethos Current State Sheet" in calls[0]["prompt"]
    reviewer.clear_review_state("run-1")
    assert reviewer.get_review_state("run-1") is None


def test_models_and_state_machine_lifecycle(monkeypatch, tmp_path: Path) -> None:
    data_dir = _setup_temp_state(monkeypatch, tmp_path)

    phase = Phase(id="custom")
    assert phase.label == "custom"

    run = sm.create_run(
        title="Lifecycle Run",
        description="Beschr",
        input_text="input",
        input_files=["a.py"],
        km_system_prompt="system",
        context_sheet="state",
    )
    assert run.current_phase_idx == 0
    assert run.overall_status == "pending"
    assert sm.load_run(run.run_id) is not None
    assert sm.load_run_file(data_dir / f"{run.run_id}.json") is not None
    assert sm.load_run_file(data_dir / "missing.json") is None

    sm.mark_phase_running(run.run_id, 0)
    sm.mark_phase_review(run.run_id, 0, {"yaml_text": "ok"})
    sm.update_phase_result(run.run_id, 0, {"yaml_text": "edited"})
    sm.approve_phase(run.run_id, 0, edited_result={"yaml_text": "approved"})
    sm.reject_phase(run.run_id, 1, reason="nein")
    sm.retry_phase(run.run_id, 1)
    sm.mark_phase_running(run.run_id, 1)
    sm.mark_phase_error(run.run_id, 1, "boom")
    sm.cancel_phase(run.run_id, 1)
    sm.mark_phase_running(run.run_id, 2)
    sm.mark_phase_running(run.run_id, 3)
    aborted = sm.abort_run(run.run_id)
    assert aborted is not None

    persisted = sm.load_run(run.run_id)
    assert persisted is not None
    assert persisted.phases[0].status == "approved"
    assert persisted.phases[0].result == {"yaml_text": "approved"}
    assert persisted.phases[1].status == "pending"
    assert persisted.phases[1].error is None
    assert persisted.phases[2].status == "pending"
    assert persisted.phases[3].status == "pending"

    conflict_path = data_dir / f"{run.run_id} (# Edit conflict copy).json"
    conflict_path.write_text(run.to_json(), encoding="utf-8")
    canonical_path = data_dir / f"{run.run_id}.json"
    canonical_mtime = canonical_path.stat().st_mtime
    os.utime(conflict_path, (canonical_mtime - 10, canonical_mtime - 10))
    listed = sm.list_runs()
    assert [item["run_id"] for item in listed] == [run.run_id]
    assert not conflict_path.exists()

    roundtrip = PipelineRun.from_json(persisted.to_json())
    assert roundtrip.input_files == ["a.py"]
    assert roundtrip.context_sheet == "state"

    assert sm.delete_run(run.run_id) is True
    assert sm.load_run(run.run_id) is None
