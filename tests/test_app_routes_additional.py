from __future__ import annotations

from pathlib import Path

import pytest

import app as dashboard_app
from pipeline.models import PipelineRun


@pytest.fixture
def client():
    dashboard_app.app.config["TESTING"] = True
    return dashboard_app.app.test_client()


def test_api_keys_status_sets_security_and_cache_headers(client, monkeypatch) -> None:
    monkeypatch.setattr(dashboard_app, "_get_api_keys", lambda: {"google": "x", "anthropic": "", "openai": "", "deepseek": ""})

    response = client.get("/api/keys/status")

    assert response.status_code == 200
    assert response.get_json() == {"google": True, "anthropic": False, "openai": False, "deepseek": False}
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"


def test_new_run_skip_phase1_redirects_and_auto_approves(client, monkeypatch) -> None:
    run = PipelineRun(run_id="run-new", title="Run", created_at="2026-05-24T10:00:00")
    calls: list[tuple[str, object, object]] = []

    monkeypatch.setattr(dashboard_app.sm, "create_run", lambda **kwargs: run)
    monkeypatch.setattr(
        dashboard_app.sm, "mark_phase_running", lambda run_id, idx: calls.append(("running", run_id, idx))
    )
    monkeypatch.setattr(
        dashboard_app.sm, "mark_phase_review", lambda run_id, idx, result: calls.append(("review", run_id, result))
    )
    monkeypatch.setattr(
        dashboard_app.sm, "approve_phase", lambda run_id, idx: calls.append(("approve", run_id, idx))
    )

    response = client.post(
        "/run/new",
        data={
            "title": "Run",
            "input_text": "auftrag: direkt",
            "skip_phase1": "1",
        },
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/run/run-new")
    assert calls == [
        ("running", "run-new", 0),
        (
            "review",
            "run-new",
            {
                "yaml_text": "auftrag: direkt",
                "skipped": True,
                "note": "Direkt von Manni eingefuegt — Phase 1 uebersprungen",
            },
        ),
        ("approve", "run-new", 0),
    ]


def test_phase_start_rejects_when_previous_phase_is_not_approved(client, monkeypatch) -> None:
    run = PipelineRun(run_id="run-1", title="Run", created_at="2026-05-24T10:00:00")
    monkeypatch.setattr(dashboard_app.sm, "load_run", lambda _run_id: run)

    response = client.post("/api/run/run-1/phase/1/start", json={})

    assert response.status_code == 400
    assert "muss zuerst freigegeben werden" in response.get_json()["error"]


def test_phase_approve_merges_existing_result_and_writes_token_report(client, monkeypatch, tmp_path: Path) -> None:
    existing = PipelineRun(run_id="run-approve", title="Run", created_at="2026-05-24T10:00:00")
    existing.phases[4].result = {"task_yaml": "alt", "km_model": "claude"}

    completed = PipelineRun(run_id="run-approve", title="Run", created_at="2026-05-24T10:00:00")
    for phase in completed.phases:
        phase.status = "approved"

    captured: dict[str, object] = {}
    report_path = tmp_path / "token_report.yaml"
    report_path.write_text("ok: true", encoding="utf-8")

    monkeypatch.setattr(dashboard_app.sm, "load_run", lambda _run_id: existing)

    def fake_approve(run_id: str, phase_idx: int, edited_result):
        captured["edited_result"] = edited_result
        return completed

    monkeypatch.setattr(dashboard_app.sm, "approve_phase", fake_approve)
    monkeypatch.setattr(dashboard_app, "_write_token_report_yaml", lambda run: report_path)

    response = client.post(
        "/api/run/run-approve/phase/4/approve",
        json={"result": {"task_yaml": "neu"}},
    )

    body = response.get_json()
    assert response.status_code == 200
    assert captured["edited_result"] == {"task_yaml": "neu", "km_model": "claude"}
    assert body["token_report_path"] == str(report_path)
    assert body["run"]["overall_status"] == "completed"


def test_workspace_endpoints_filter_and_read_allowed_files(client, monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    subdir = root / "src"
    subdir.mkdir()
    allowed = root / "main.py"
    allowed.write_text("print('hi')", encoding="utf-8")
    disallowed_ext = root / "image.png"
    disallowed_ext.write_text("png", encoding="utf-8")
    hidden = root / ".secret.py"
    hidden.write_text("hidden", encoding="utf-8")

    monkeypatch.setattr(
        dashboard_app,
        "_load_config",
        lambda: {
            "workspace_roots": [{"label": "Workspace", "path": str(root)}],
            "workspace_browser": {"extensions": [".py", ".md"]},
        },
    )

    roots_response = client.get("/api/workspace/roots")
    list_response = client.get("/api/workspace/list", query_string={"path": str(root)})
    read_response = client.post(
        "/api/workspace/read_multi",
        json={"paths": [str(allowed), str(tmp_path / "outside.py")], "separator": "\n==\n"},
    )

    assert roots_response.get_json() == [{"label": "Workspace", "path": str(root), "exists": True}]

    listed = list_response.get_json()
    assert list_response.status_code == 200
    assert listed["dirs"] == [{"name": "src", "path": str(subdir), "type": "dir"}]
    assert [item["name"] for item in listed["files"]] == ["main.py"]
    assert listed["parent"] is None

    read_body = read_response.get_json()
    assert read_body["loaded"] == 1
    assert "# Datei: main.py" in read_body["content"]
    assert read_body["errors"] == ["outside.py: nicht erlaubt"]


def test_docs_files_and_read_file_handle_success_and_missing_paths(client, monkeypatch, tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    allowed_file = docs_dir / "note.md"
    allowed_file.write_text("Hallo", encoding="utf-8")
    (docs_dir / "ignore.bin").write_text("bin", encoding="utf-8")

    monkeypatch.setattr(
        dashboard_app,
        "_load_config",
        lambda: {
            "docs_dir": {"path": str(docs_dir)},
            "workspace_roots": [{"label": "Docs", "path": str(docs_dir)}],
        },
    )

    docs_response = client.get("/api/docs/files")
    file_response = client.get("/api/read_file", query_string={"path": str(allowed_file)})
    missing_response = client.get("/api/read_file", query_string={"path": str(docs_dir / 'missing.md')})

    assert docs_response.get_json() == [
        {"name": "note.md", "path": str(allowed_file), "size_kb": pytest.approx(0.0)}
    ]
    assert file_response.status_code == 200
    assert file_response.data.decode("utf-8") == "Hallo"
    assert missing_response.status_code == 400
