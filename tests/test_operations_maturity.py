from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
import yaml  # type: ignore[import-untyped]
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.compatibility import (
    mcp_sdk_summary,
    schema_versions,
    version_summary,
    version_tuple,
)
from gramps_mcp.config import Settings
from gramps_mcp.telemetry import (
    emit_background_task,
    emit_privacy_block,
    emit_write_outcome,
)
from gramps_mcp.write_journal import (
    TreeIdentity,
    WriteBatch,
    WriteJournalStore,
    new_batch_id,
    record_batch_outcome,
)
from gramps_mcp.write_safety import BatchRecorder

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"


def _workflow_text(name: str) -> str:
    return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")


def _active_trigger_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _uses_references(text: str) -> list[str]:
    references: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- uses:"):
            references.append(stripped[len("- uses:") :].strip())
        elif stripped.startswith("uses:"):
            references.append(stripped[len("uses:") :].strip())
    return references


class Recorder:
    def __init__(self) -> None:
        self.privacy: list[tuple[Any, ...]] = []
        self.writes: list[tuple[Any, ...]] = []
        self.background: list[tuple[Any, ...]] = []

    def record_privacy_block(self, *args: Any) -> None:
        self.privacy.append(args)

    def record_write_outcome(self, *args: Any) -> None:
        self.writes.append(args)

    def record_background_task(self, *args: Any) -> None:
        self.background.append(args)


def test_emit_helpers_use_available_recorder_methods() -> None:
    recorder = Recorder()
    emit_privacy_block(recorder, "gramps_get", "strict", "records_omitted")
    emit_write_outcome(
        recorder,
        "gramps_create_person",
        "ok",
        source="direct",
    )
    emit_background_task(recorder, "monitor.poll", "ok", 0.25)
    assert recorder.privacy == [
        ("gramps_get", "strict", "records_omitted")
    ]
    assert recorder.writes == [
        ("gramps_create_person", "ok", "direct", None)
    ]
    assert recorder.background == [("monitor.poll", "ok", 0.25)]


def test_journal_outcome_preserves_terminal_status() -> None:
    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    batch = SimpleNamespace(tool="gramps_apply_diff", status="failed")
    record_batch_outcome(ctx, batch)
    assert recorder.writes == [
        ("gramps_apply_diff", "failed", "journal", None)
    ]


def test_otel_metric_names_and_attributes_when_sdk_available() -> None:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from gramps_mcp.telemetry import OTelTelemetry

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    telemetry = OTelTelemetry(None, provider.get_meter("test"))
    telemetry.record_privacy_block("gramps_get", "strict", "policy")
    telemetry.record_write_outcome(
        "gramps_create_person",
        "error",
        source="direct",
        error_type="ToolError",
    )
    telemetry.record_background_task("monitor.poll", "ok", 0.5)

    metrics: dict[str, set[str]] = {}
    metrics_data = reader.get_metrics_data()
    assert metrics_data is not None
    for resource_metrics in metrics_data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                attributes: set[str] = set()
                for point in metric.data.data_points:
                    point_attributes = point.attributes
                    if point_attributes is not None:
                        attributes.update(point_attributes.keys())
                metrics[metric.name] = attributes
    assert {
        "gramps_mcp.privacy.blocks",
        "gramps_mcp.write.outcomes",
        "gramps_mcp.background.tasks",
        "gramps_mcp.background.duration",
    } <= set(metrics)
    assert "mcp.tool.name" in metrics["gramps_mcp.privacy.blocks"]
    assert "privacy.mode" in metrics["gramps_mcp.privacy.blocks"]
    assert "privacy.reason" in metrics["gramps_mcp.privacy.blocks"]
    assert "mcp.tool.outcome" in metrics["gramps_mcp.write.outcomes"]
    assert "write.source" in metrics["gramps_mcp.write.outcomes"]
    assert "error.type" in metrics["gramps_mcp.write.outcomes"]
    assert "background.task" in metrics["gramps_mcp.background.tasks"]
    assert "background.outcome" in metrics["gramps_mcp.background.tasks"]


def test_dashboard_json_covers_ws8_panels() -> None:
    path = ROOT / "deploy" / "dashboards" / "gramps-mcp-overview.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["title"] == "Gramps MCP Overview"
    titles = {panel["title"] for panel in payload["panels"]}
    assert {
        "Tool latency (p50 / p95)",
        "Errors",
        "Cache hit ratio",
        "Privacy blocks",
        "Write outcomes",
        "Background tasks",
    } <= titles
    assert {
        "gramps_mcp.privacy.blocks",
        "gramps_mcp.write.outcomes",
        "gramps_mcp.background.tasks",
        "gramps_mcp.background.duration",
    } <= set(payload["gramps_mcp"]["otel_metrics"])
    cache_panel = next(
        panel for panel in payload["panels"] if panel["title"] == "Cache hit ratio"
    )
    assert 'event=~"hit|miss"' in cache_panel["targets"][0]["expr"]


def _budget_result(http_requests: int) -> dict[str, Any]:
    return {
        "run_identity": {"profile": "ci"},
        "scenarios": [
            {
                "scenario": "evidence",
                "budget": {"max_http_requests": 1},
                "metrics": {
                    "http_requests": http_requests,
                    "duplicate_requests": 5,
                },
                "extra": {},
            }
        ],
    }


def test_performance_budget_gate_pass_fail_and_absent_fields(
    tmp_path: Path,
) -> None:
    script = ROOT / "scripts" / "check-performance-budgets.py"
    passing = tmp_path / "pass.json"
    passing.write_text(json.dumps(_budget_result(1)), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), str(passing), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["ok"] is True

    failing = tmp_path / "fail.json"
    failing.write_text(json.dumps(_budget_result(2)), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), str(failing), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["ok"] is False


def test_active_automation_and_dr_script() -> None:
    dependabot = ROOT / ".github" / "dependabot.yml"
    security = ROOT / ".github" / "workflows" / "security.yml"
    benchmarks = ROOT / ".github" / "workflows" / "benchmarks.yml"
    for path in (dependabot, security, benchmarks):
        assert path.is_file(), path
    for path in (
        ROOT / ".github" / "dependabot.yml.disabled",
        ROOT / ".github" / "workflows" / "security.yml.disabled",
        ROOT / ".github" / "workflows" / "benchmarks.yml.disabled",
    ):
        assert not path.exists(), f"{path} should be activated"

    for path in (security, benchmarks):
        text = path.read_text(encoding="utf-8")
        assert "workflow_dispatch:" in text
        triggers = _active_trigger_lines(text)
        assert any(line.startswith("- cron:") for line in triggers)
        assert not any(line.startswith("push:") for line in triggers)
        assert not any(line.startswith("pull_request:") for line in triggers)

    result = subprocess.run(
        ["bash", "-n", str(ROOT / "scripts" / "dr-drill.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_upgrade_matrix_matches_live_compatibility() -> None:
    matrix = json.loads(
        (FIXTURES / "upgrade-matrix.json").read_text(encoding="utf-8")
    )
    assert schema_versions() == matrix["stores"]
    api = version_summary()
    assert api["minimum"] == matrix["gramps_api"]["minimum"]
    assert api["tested"] == matrix["gramps_api"]["tested"]
    assert api["latest_tested"] == matrix["gramps_api"]["latest_tested"]
    sdk = mcp_sdk_summary()
    assert sdk["minimum"] == matrix["mcp_sdk"]["minimum"]
    assert sdk["requirement"] == matrix["mcp_sdk"]["requirement"]
    assert sdk["tested"] == matrix["mcp_sdk"]["tested"]


def test_audit_tools_are_admin_registration_gated(monkeypatch) -> None:
    from gramps_mcp.server import build_server

    monkeypatch.setenv("GRAMPS_MCP_CONFIG", "/tmp/missing-gramps-mcp.env")
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    without_admin = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False,
                enable_admin=False,
                toolsets=frozenset({"all"}),
                serving=False,
            ).list_tools
        )
    }
    with_admin = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False,
                enable_admin=True,
                toolsets=frozenset({"all"}),
                serving=False,
            ).list_tools
        )
    }
    assert "gramps_audit_search" not in without_admin
    assert "gramps_audit_export" not in without_admin
    assert {"gramps_audit_search", "gramps_audit_export"} <= with_admin


def test_privacy_guard_emits_block_metric_only_when_blocked() -> None:
    from gramps_mcp.privacy import PrivacyPolicy
    from gramps_mcp.privacy_mode import ServerPrivacy, privacy_guard

    async def gramps_download_backup(ctx: Any, backup_id: str = "b1") -> Any:
        return {"backup_id": backup_id}

    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    blocked = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
    )
    with pytest.raises(ToolError):
        asyncio.run(
            privacy_guard(gramps_download_backup, server=blocked)(ctx)
        )
    assert len(recorder.privacy) == 1
    tool, mode, reason = recorder.privacy[0]
    assert (tool, mode) == ("gramps_download_backup", "redact")
    assert reason

    allowed_recorder = Recorder()
    allowed_ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": allowed_recorder}
        )
    )
    permissive = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(
            include_private=True,
            living="include_all",
        ),
    )
    result = asyncio.run(
        privacy_guard(gramps_download_backup, server=permissive)(allowed_ctx)
    )
    assert result["backup_id"] == "b1"
    assert allowed_recorder.privacy == []


def test_direct_write_metrics_emit_and_skip_when_journaled(
    monkeypatch,
) -> None:
    from gramps_mcp import writes as writes_module

    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    wrap = writes_module._direct_write_metrics("gramps_create_person")

    async def created(ctx: Any) -> Any:
        return {"operation": "created"}

    async def dry_run(ctx: Any) -> Any:
        return {"dry_run": True}

    async def conflict(ctx: Any) -> Any:
        return {"conflict": True}

    async def partial(ctx: Any) -> Any:
        return {"status": "partial"}

    async def failed(ctx: Any) -> Any:
        raise ValueError("boom")

    assert asyncio.run(wrap(created)(ctx)) == {"operation": "created"}
    assert recorder.writes[-1] == (
        "gramps_create_person",
        "ok",
        "direct",
        None,
    )
    asyncio.run(wrap(dry_run)(ctx))
    assert recorder.writes[-1][1] == "dry_run"
    asyncio.run(wrap(conflict)(ctx))
    assert recorder.writes[-1][1] == "conflict"
    asyncio.run(wrap(partial)(ctx))
    assert recorder.writes[-1][1] == "partial"
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(wrap(failed)(ctx))
    assert recorder.writes[-1] == (
        "gramps_create_person",
        "error",
        "direct",
        "ValueError",
    )

    before = len(recorder.writes)
    monkeypatch.setattr(writes_module, "current_recorder", lambda: object())
    asyncio.run(wrap(created)(ctx))
    assert len(recorder.writes) == before


def test_journal_outcome_statuses_and_finalize_emission(
    tmp_path: Path,
) -> None:
    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    for status in (
        "applied",
        "failed",
        "partial",
        "needs_reconciliation",
        "conflict",
    ):
        recorder.writes.clear()
        batch = SimpleNamespace(tool="gramps_apply_diff", status=status)
        record_batch_outcome(ctx, batch)
        assert recorder.writes == [
            ("gramps_apply_diff", status, "journal", None)
        ]

    store = WriteJournalStore(tmp_path / "journal")
    tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=True,
    )
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            tree=tree,
        )
    )
    recorder.writes.clear()
    journal = BatchRecorder(store, batch.id, ctx=ctx)
    journal.finalize("applied", result={"ok": True})
    assert recorder.writes == [
        ("gramps_create_note", "applied", "journal", None)
    ]


def test_monitor_poll_loop_emits_background_metrics(monkeypatch) -> None:
    from gramps_mcp.monitoring import ChangeMonitor

    recorder = Recorder()
    settings = SimpleNamespace(monitor_poll_interval=0)
    store = SimpleNamespace(list_subscriptions=lambda: [])
    gramps = SimpleNamespace(telemetry=recorder)
    monitor = ChangeMonitor(
        gramps=gramps,
        settings=settings,
        store=store,
    )

    async def ok() -> dict[str, Any]:
        return {"subscriptions": []}

    monkeypatch.setattr(monitor, "poll_once", ok)
    asyncio.run(monitor._poll_loop())
    assert len(recorder.background) == 1
    task, outcome, duration = recorder.background[0]
    assert (task, outcome) == ("monitor.poll", "ok")
    assert isinstance(duration, float) and duration >= 0

    recorder.background.clear()

    async def failed() -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(monitor, "poll_once", failed)
    asyncio.run(monitor._poll_loop())
    assert len(recorder.background) == 1
    task, outcome, _duration = recorder.background[0]
    assert (task, outcome) == ("monitor.poll", "error")


def test_dashboard_json_is_well_formed_and_uses_ws8_metrics() -> None:
    path = ROOT / "deploy" / "dashboards" / "gramps-mcp-overview.json"
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert isinstance(payload["schemaVersion"], int)
    assert payload["uid"]
    panel_ids = [panel["id"] for panel in payload["panels"]]
    assert len(panel_ids) == len(set(panel_ids))

    expressions: list[str] = []
    for panel in payload["panels"]:
        assert panel["type"]
        assert panel["targets"]
        for target in panel["targets"]:
            assert isinstance(target["expr"], str)
            assert target["expr"].strip()
            expressions.append(target["expr"])
    joined = "\n".join(expressions)
    for metric in (
        "gramps_mcp.privacy.blocks",
        "gramps_mcp.write.outcomes",
        "gramps_mcp.background.tasks",
        "gramps_mcp.background.duration",
    ):
        assert metric.replace(".", "_") in joined


def test_upgrade_matrix_fixture_is_complete_and_consistent() -> None:
    matrix = json.loads(
        (FIXTURES / "upgrade-matrix.json").read_text(encoding="utf-8")
    )
    assert matrix["schema"] == "gramps-mcp.upgrade-matrix/v1"

    live = schema_versions()
    assert set(matrix["stores"]) == set(live)
    assert all(
        type(value) is int and value >= 1
        for value in matrix["stores"].values()
    )

    tested_api = matrix["gramps_api"]["tested"]
    assert tested_api == sorted(tested_api, key=version_tuple)
    assert version_tuple(matrix["gramps_api"]["minimum"]) <= version_tuple(
        tested_api[0]
    )
    assert version_tuple(
        matrix["gramps_api"]["latest_tested"]
    ) == version_tuple(tested_api[-1])

    sdk = mcp_sdk_summary()
    assert sdk["requirement"] == matrix["mcp_sdk"]["requirement"]
    assert sdk["installed"] is not None
    assert sdk["status"] in {"tested", "newer"}
    assert version_tuple(sdk["installed"]) >= version_tuple(
        matrix["mcp_sdk"]["minimum"]
    )
    assert version_tuple(sdk["installed"]) < (3,)


def test_store_schema_versions_match_upgrade_fixture(
    tmp_path: Path,
) -> None:
    from gramps_mcp.collaboration_store import (
        COLLABORATION_SCHEMA_VERSION,
        CollaborationStore,
    )
    from gramps_mcp.identity import TenantId, UserId

    matrix = json.loads(
        (FIXTURES / "upgrade-matrix.json").read_text(encoding="utf-8")
    )
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        data_dir=tmp_path / "data",
    )
    store = CollaborationStore(
        settings, TenantId("http://gramps.test", "tree1")
    )
    store.initialize(UserId("https://idp.example.com", "alice"))
    with store._read() as connection:
        version = int(
            connection.execute("PRAGMA user_version").fetchone()[0]
        )
    assert version == matrix["stores"]["collaboration"]
    assert version == COLLABORATION_SCHEMA_VERSION

    journal = WriteJournalStore(tmp_path / "journal")
    tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=True,
    )
    batch = journal.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            tree=tree,
        )
    )
    assert journal.load_batch(batch.id).schema_version == matrix["stores"][
        "journal"
    ]


def test_performance_budget_gate_opt_in_latency_and_memory(
    tmp_path: Path,
) -> None:
    script = ROOT / "scripts" / "check-performance-budgets.py"
    payload = {
        "run_identity": {"profile": "ci"},
        "scenarios": [
            {
                "scenario": "evidence",
                "budget": {
                    "max_http_requests": 10,
                    "max_p95_ms": 100.0,
                    "max_rss_mb": 32.0,
                },
                "metrics": {
                    "http_requests": 1,
                    "latency_p95_ms": 250.0,
                    "peak_rss_delta_mb": 64.0,
                },
                "extra": {},
            }
        ],
    }
    results = tmp_path / "results.json"
    results.write_text(json.dumps(payload), encoding="utf-8")

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), str(results), "--json", *extra],
            capture_output=True,
            text=True,
            check=False,
        )

    default = run()
    assert default.returncode == 0, default.stdout + default.stderr
    assert json.loads(default.stdout)["ok"] is True

    latency = run("--include-latency")
    assert latency.returncode == 1
    latency_summary = json.loads(latency.stdout)
    assert latency_summary["ok"] is False
    assert any(
        "latency_p95_ms" in violation
        for failure in latency_summary["failures"]
        for violation in failure["violations"]
    )

    memory = run("--include-memory")
    assert memory.returncode == 1
    memory_summary = json.loads(memory.stdout)
    assert memory_summary["ok"] is False
    assert any(
        "peak_rss_delta_mb" in violation
        for failure in memory_summary["failures"]
        for violation in failure["violations"]
    )


def test_operational_budgets_cover_ws8_scenarios() -> None:
    from benchmarks.budgets import (
        OPERATIONAL_BUDGETS,
        operational_budget_names,
    )

    assert set(OPERATIONAL_BUDGETS) == {
        "audit-search",
        "audit-export",
        "dr-restore",
    }
    assert OPERATIONAL_BUDGETS["audit-search"].max_http_requests == 0
    assert OPERATIONAL_BUDGETS["audit-export"].max_http_requests == 0
    assert OPERATIONAL_BUDGETS["dr-restore"].max_p95_ms == 15 * 60 * 1000.0
    assert operational_budget_names() == tuple(sorted(OPERATIONAL_BUDGETS))


def test_security_workflow_is_active_pinned_and_read_only() -> None:
    text = _workflow_text("security.yml")
    assert 'cron: "0 7 * * 1"' in text
    assert "permissions:\n  contents: read" in text
    assert "secrets." not in text
    assert "security-events:" not in text
    for scanner in ("pip-audit", "osv-scanner", "trivy"):
        assert scanner in text.lower()
    assert "if: ${{ inputs.run_trivy_image == true }}" in text
    assert "inputs.run_trivy_image == 'true'" not in text

    references = _uses_references(text)
    assert references
    for reference in references:
        assert re.match(
            r"^[^@\s]+@[0-9a-f]{40}\s+#\s*v[0-9]",
            reference,
        ), reference


def test_benchmark_workflow_uses_single_budget_gate() -> None:
    text = _workflow_text("benchmarks.yml")
    assert 'cron: "0 9 * * 0"' in text
    assert "permissions:\n  contents: read" in text
    assert "secrets." not in text
    assert "python -m benchmarks" in text
    assert "scripts/check-performance-budgets.py" in text
    assert not any(
        "--assert-budgets" in line
        for line in _active_trigger_lines(text)
    )
    assert "inputs.profile || 'ci'" in text
    assert "EXTRA=()" in text
    assert 'if [ "${STRICT_LATENCY}" = "true" ]; then' in text
    assert "EXTRA=(--include-latency --include-memory)" in text
    assert text.count("--include-latency") == 1
    assert text.count("--include-memory") == 1
    assert "if: always()" in text
    assert "if-no-files-found: ignore" in text

    references = _uses_references(text)
    assert references
    for reference in references:
        assert re.match(
            r"^[^@\s]+@[0-9a-f]{40}\s+#\s*v[0-9]",
            reference,
        ), reference


def test_benchmark_gate_injected_latency_regression(tmp_path: Path) -> None:
    results = tmp_path / "latency-results.json"
    harness = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks",
            "--profile",
            "ci",
            "--scenario",
            "evidence",
            "--latency-ms",
            "500",
            "--output",
            str(results),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert harness.returncode == 0, harness.stdout + harness.stderr

    script = ROOT / "scripts" / "check-performance-budgets.py"

    def gate(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), str(results), "--json", *extra],
            capture_output=True,
            text=True,
            check=False,
        )

    default = gate()
    assert default.returncode == 0, default.stdout + default.stderr
    assert json.loads(default.stdout)["ok"] is True

    strict = gate("--include-latency")
    assert strict.returncode == 1
    strict_summary = json.loads(strict.stdout)
    assert strict_summary["ok"] is False
    assert any(
        "latency_p95_ms" in violation
        for failure in strict_summary["failures"]
        for violation in failure["violations"]
    )


def test_dependabot_activation_policy() -> None:
    text = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert "version: 2" in text
    assert 'package-ecosystem: "uv"' in text
    assert 'package-ecosystem: "github-actions"' in text
    assert 'package-ecosystem: "docker"' in text
    assert 'package-ecosystem: "pip"' not in text
    assert 'versioning-strategy: "lockfile-only"' in text
    assert 'dependency-name: "python"' in text
    assert 'versions: [">= 3.13"]' in text
    assert "labels:" not in text
    assert text.count('interval: "weekly"') == 3


def test_dr_drill_script_has_required_phases() -> None:
    script = ROOT / "scripts" / "dr-drill.sh"
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!")
    assert "set -euo pipefail" in text
    for token in (
        "backup",
        "restore",
        "rpo_seconds",
        "rto_seconds",
        "gramps-mcp.dr-drill/v1",
    ):
        assert token in text
    result = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _workflow_yaml(name: str) -> dict[str, Any]:
    """Parse a workflow, normalizing PyYAML's YAML 1.1 ``on`` key."""
    payload = yaml.safe_load(_workflow_text(name))
    assert isinstance(payload, dict)
    if True in payload:
        payload["on"] = payload.pop(True)
    return payload


def _workflow_step_run(workflow_name: str, step_name: str) -> str:
    workflow = _workflow_yaml(workflow_name)
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == step_name:
                return str(step["run"])
    raise AssertionError(f"step {step_name!r} not found in {workflow_name}")


def _run_budget_gate(
    results: Path, *extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check-performance-budgets.py"),
            str(results),
            "--json",
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_security_workflow_trigger_input_and_job_semantics() -> None:
    workflow = _workflow_yaml("security.yml")
    assert set(workflow["on"]) == {"workflow_dispatch", "schedule"}
    assert workflow["on"]["schedule"] == [{"cron": "0 7 * * 1"}]
    assert workflow["permissions"] == {"contents": "read"}

    image_input = workflow["on"]["workflow_dispatch"]["inputs"][
        "run_trivy_image"
    ]
    assert image_input["type"] == "boolean"
    assert image_input["default"] is False
    assert image_input["required"] is False

    jobs = workflow["jobs"]
    assert set(jobs) == {
        "python-dependencies",
        "osv-scanner",
        "trivy-filesystem",
        "trivy-image",
    }
    for job in jobs.values():
        assert job["runs-on"] == "ubuntu-latest"
        assert isinstance(job["timeout-minutes"], int)
        assert job["timeout-minutes"] > 0
    assert jobs["trivy-image"]["if"] == "${{ inputs.run_trivy_image == true }}"
    for name in ("python-dependencies", "osv-scanner", "trivy-filesystem"):
        assert "if" not in jobs[name]


def test_security_workflow_scanner_step_configuration() -> None:
    jobs = _workflow_yaml("security.yml")["jobs"]

    def step_with(job_name: str, needle: str) -> dict[str, Any]:
        for step in jobs[job_name]["steps"]:
            if needle in str(step.get("uses", "")) or needle in str(
                step.get("run", "")
            ):
                return step
        raise AssertionError(f"{needle!r} not found in job {job_name!r}")

    pip_audit = step_with("python-dependencies", "pip-audit --strict")
    assert "pip-audit --strict --desc" in pip_audit["run"]

    osv = step_with("osv-scanner", "google/osv-scanner-action/")
    assert osv["with"]["scan-args"].split() == ["--recursive", "."]

    trivy_fs = step_with("trivy-filesystem", "aquasecurity/trivy-action@")
    assert trivy_fs["with"]["scan-type"] == "fs"
    assert trivy_fs["with"]["scan-ref"] == "."
    assert trivy_fs["with"]["severity"] == "CRITICAL,HIGH"
    assert str(trivy_fs["with"]["exit-code"]) == "1"
    assert trivy_fs["with"]["ignore-unfixed"] is True

    trivy_image = step_with("trivy-image", "aquasecurity/trivy-action@")
    assert trivy_image["with"]["image-ref"] == "gramps-mcp:security-scan"
    build = step_with("trivy-image", "docker build")
    assert "docker build -t gramps-mcp:security-scan ." in build["run"]


def test_benchmark_workflow_input_env_and_artifact_semantics() -> None:
    workflow = _workflow_yaml("benchmarks.yml")
    assert set(workflow["on"]) == {"workflow_dispatch", "schedule"}
    assert workflow["on"]["schedule"] == [{"cron": "0 9 * * 0"}]
    assert workflow["permissions"] == {"contents": "read"}

    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    profile = inputs["profile"]
    assert profile["type"] == "choice"
    assert profile["default"] == "ci"
    assert profile["options"] == ["ci", "medium", "large"]
    assert profile["required"] is True
    strict = inputs["strict_latency"]
    assert strict["type"] == "boolean"
    assert strict["default"] is False
    assert strict["required"] is False

    job = workflow["jobs"]["benchmark-budgets"]
    assert job["timeout-minutes"] == 30
    assert job["env"] == {
        "PROFILE": "${{ inputs.profile || 'ci' }}",
        "STRICT_LATENCY": "${{ inputs.strict_latency || false }}",
    }
    steps = job["steps"]
    harness = next(
        step
        for step in steps
        if "python -m benchmarks" in str(step.get("run", ""))
    )
    assert "--assert-budgets" not in harness["run"]
    gate = next(
        step
        for step in steps
        if "check-performance-budgets.py" in str(step.get("run", ""))
    )
    assert "--include-latency" in gate["run"]
    assert "--include-memory" in gate["run"]
    artifact = next(
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert artifact["if"] == "always()"
    assert artifact["with"]["path"] == "benchmark-results.json"
    assert artifact["with"]["if-no-files-found"] == "ignore"


def test_benchmark_workflow_shell_argument_semantics(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    call_log = tmp_path / "calls.log"
    fake_python = fake_bin / "python"
    fake_python.write_text(
        "#!/usr/bin/env bash\n"
        "printf '<%s>\\n' \"$@\" >> \"${CALL_LOG:?}\"\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    env["CALL_LOG"] = str(call_log)
    env.pop("PROFILE", None)
    env.pop("STRICT_LATENCY", None)

    def run_step(step_name: str, **extra: str) -> list[str]:
        call_log.write_text("", encoding="utf-8")
        step_env = env.copy()
        step_env.update(extra)
        result = subprocess.run(
            [
                "bash",
                "-c",
                _workflow_step_run("benchmarks.yml", step_name),
            ],
            cwd=tmp_path,
            env=step_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return call_log.read_text(encoding="utf-8").splitlines()

    assert run_step("Run deterministic benchmark profile", PROFILE="ci") == [
        "<-m>",
        "<benchmarks>",
        "<--profile>",
        "<ci>",
        "<--output>",
        "<benchmark-results.json>",
    ]
    assert run_step("Enforce budget gate", STRICT_LATENCY="false") == [
        "<scripts/check-performance-budgets.py>",
        "<benchmark-results.json>",
    ]
    assert run_step("Enforce budget gate", STRICT_LATENCY="true") == [
        "<scripts/check-performance-budgets.py>",
        "<benchmark-results.json>",
        "<--include-latency>",
        "<--include-memory>",
    ]


def test_harness_assert_budgets_fails_on_injected_latency(
    tmp_path: Path,
) -> None:
    """The removed workflow flag would fail on noisy latency; keep it out."""
    results = tmp_path / "assert-budgets.json"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks",
            "--profile",
            "ci",
            "--scenario",
            "evidence",
            "--latency-ms",
            "500",
            "--assert-budgets",
            "--output",
            str(results),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert completed.returncode == 1
    assert "p95_ms" in completed.stdout + completed.stderr
    payload = json.loads(results.read_text(encoding="utf-8"))
    assert payload["budget_failures"]
    assert any(
        "p95_ms" in failure for failure in payload["budget_failures"]
    )


def test_ci_profile_default_gate_integration(tmp_path: Path) -> None:
    """The workflow's real command path passes without strict flags."""
    results = tmp_path / "ci-results.json"
    harness = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks",
            "--profile",
            "ci",
            "--output",
            str(results),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert harness.returncode == 0, harness.stdout + harness.stderr
    payload = json.loads(results.read_text(encoding="utf-8"))
    assert len(payload["scenarios"]) >= 20
    assert not payload.get("budget_failures")

    gate = _run_budget_gate(results)
    assert gate.returncode == 0, gate.stdout + gate.stderr
    summary = json.loads(gate.stdout)
    assert summary["ok"] is True
    assert summary["include_latency"] is False
    assert summary["include_memory"] is False
    assert summary["checked"] == len(payload["scenarios"])


def test_budget_gate_rejects_unreadable_and_malformed_results(
    tmp_path: Path,
) -> None:
    missing = _run_budget_gate(tmp_path / "missing.json")
    assert missing.returncode == 2
    assert "Could not read" in missing.stderr

    invalid = tmp_path / "invalid.json"
    invalid.write_text("{not json", encoding="utf-8")
    result = _run_budget_gate(invalid)
    assert result.returncode == 2
    assert "Could not read" in result.stderr

    array = tmp_path / "array.json"
    array.write_text("[]", encoding="utf-8")
    result = _run_budget_gate(array)
    assert result.returncode == 2
    assert "must be a JSON object" in result.stderr

    empty = tmp_path / "empty.json"
    empty.write_text(
        json.dumps({"run_identity": {"profile": "ci"}, "scenarios": []}),
        encoding="utf-8",
    )
    result = _run_budget_gate(empty)
    assert result.returncode == 2
    assert "contain no scenarios" in result.stderr


def test_budget_gate_profile_and_required_scenario_errors(
    tmp_path: Path,
) -> None:
    results = tmp_path / "results.json"
    results.write_text(json.dumps(_budget_result(1)), encoding="utf-8")

    mismatch = _run_budget_gate(results, "--profile", "medium")
    assert mismatch.returncode == 2
    assert "profile mismatch" in mismatch.stderr

    missing = _run_budget_gate(
        results, "--require-scenarios", "evidence,missing"
    )
    assert missing.returncode == 2
    assert "Missing required scenarios: missing" in missing.stderr


def test_budget_gate_ignores_boolean_and_absent_metrics(
    tmp_path: Path,
) -> None:
    payload = {
        "run_identity": {"profile": "ci"},
        "scenarios": [
            {
                "scenario": "boolean-metric",
                "budget": {"max_http_requests": 0},
                "metrics": {"http_requests": True},
                "extra": {},
            },
            {
                "scenario": "absent-metric",
                "budget": {"max_http_requests": 0},
                "metrics": {},
                "extra": {},
            },
        ],
    }
    results = tmp_path / "results.json"
    results.write_text(json.dumps(payload), encoding="utf-8")
    result = _run_budget_gate(results)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["ok"] is True


def test_budget_gate_derived_sql_and_warm_cache_checks(
    tmp_path: Path,
) -> None:
    payload = {
        "run_identity": {"profile": "ci"},
        "scenarios": [
            {
                "scenario": "sql-per-doc",
                "budget": {"max_sql_statements_per_document": 2.0},
                "metrics": {"sql_statements": 10},
                "extra": {"documents": 4},
            },
            {
                "scenario": "zero-docs",
                "budget": {"max_sql_statements_per_document": 1.0},
                "metrics": {"sql_statements": 10},
                "extra": {"documents": 0},
            },
            {
                "scenario": "warm-cache",
                "budget": {"min_cache_hit_ratio": 0.9},
                "metrics": {"cache_hit_ratio": 0.1},
                "extra": {"warm_cache_hit_ratio": 0.95},
            },
            {
                "scenario": "cold-cache",
                "budget": {"min_cache_hit_ratio": 0.9},
                "metrics": {"cache_hit_ratio": 0.1},
                "extra": {},
            },
        ],
    }
    results = tmp_path / "results.json"
    results.write_text(json.dumps(payload), encoding="utf-8")
    result = _run_budget_gate(results)
    assert result.returncode == 1
    summary = json.loads(result.stdout)
    failures = {
        failure["scenario"]: failure["violations"]
        for failure in summary["failures"]
    }
    assert set(failures) == {"sql-per-doc", "cold-cache"}
    assert any(
        "sql_statements_per_document" in violation
        for violation in failures["sql-per-doc"]
    )
    assert any(
        "cache_hit_ratio" in violation
        for violation in failures["cold-cache"]
    )


def test_budget_gate_missing_budget_block_fails(tmp_path: Path) -> None:
    payload = {
        "run_identity": {"profile": "ci"},
        "scenarios": [{"scenario": "no-budget", "metrics": {}}],
    }
    results = tmp_path / "results.json"
    results.write_text(json.dumps(payload), encoding="utf-8")
    result = _run_budget_gate(results)
    assert result.returncode == 1
    summary = json.loads(result.stdout)
    assert summary["failures"] == [
        {"scenario": "no-budget", "violations": ["missing budget block"]}
    ]


def test_dependabot_yaml_policy_matches_docker_python_line() -> None:
    payload = yaml.safe_load(
        (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    assert payload["version"] == 2
    updates = {
        entry["package-ecosystem"]: entry for entry in payload["updates"]
    }
    assert set(updates) == {"uv", "github-actions", "docker"}
    for entry in updates.values():
        assert entry["directory"] == "/"
        assert entry["schedule"]["interval"] == "weekly"
        assert "labels" not in entry
        assert "insecure-external-code-execution" not in entry
    assert updates["uv"]["versioning-strategy"] == "lockfile-only"
    assert updates["uv"]["open-pull-requests-limit"] == 5
    assert updates["github-actions"]["open-pull-requests-limit"] == 5
    assert updates["docker"]["open-pull-requests-limit"] == 2

    docker_ignore = updates["docker"]["ignore"]
    python_ignore = next(
        item
        for item in docker_ignore
        if item["dependency-name"] == "python"
    )
    assert python_ignore["versions"] == [">= 3.13"]

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(
        r"^FROM python:(\d+)\.(\d+)-slim", dockerfile, re.MULTILINE
    )
    assert match, dockerfile
    base = (int(match.group(1)), int(match.group(2)))
    assert base == (3, 12)
    bound = re.fullmatch(r">=\s*(\d+)\.(\d+)", python_ignore["versions"][0])
    assert bound, python_ignore["versions"][0]
    assert base < (int(bound.group(1)), int(bound.group(2)))


def test_pytest_security_baseline_and_no_osv_ignore() -> None:
    project = tomllib.loads(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    dev_requirements = project["project"]["optional-dependencies"]["dev"]
    pytest_requirement = next(
        requirement
        for requirement in dev_requirements
        if requirement.startswith("pytest>=")
    )
    assert pytest_requirement == "pytest>=9.0.3,<10"

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    pytest_packages = [
        package for package in lock["package"] if package["name"] == "pytest"
    ]
    assert len(pytest_packages) == 1
    locked_version = pytest_packages[0]["version"]
    version = tuple(int(part) for part in locked_version.split(".")[:3])
    assert version >= (9, 0, 3)
    assert locked_version != "8.4.2"

    assert not list(ROOT.glob("osv-scanner*.toml"))


def test_no_inert_automation_assets_remain() -> None:
    assert not list((ROOT / ".github").rglob("*.disabled"))