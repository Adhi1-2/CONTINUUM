"""Targeted coverage tests for continuum.cli.main.cmd_reconcile_auto (issue #2432)."""

from __future__ import annotations

import argparse
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from continuum.cli.main import ExitCode, cmd_reconcile_auto
from continuum.models import Run
from continuum.reconcilers import ReconcilerConfigError
from continuum.storage import SQLiteStorage


def _make_args(**overrides: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "run_id": "run_rec_1",
        "config": None,
        "reconciler": [],
        "authority": None,
        "dry_run": False,
        "json": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_cmd_reconcile_auto_handles_reconciler_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "rec_err.db")
    with SQLiteStorage(db) as store:
        store.create_run_started(Run(run_id="run_rec_1", goal="Test reconcile"))

        def raise_cfg(_path: Path) -> object:
            raise ReconcilerConfigError("bad config")

        monkeypatch.setattr("continuum.reconcilers.load_reconcilers", raise_cfg)
        out, err = io.StringIO(), io.StringIO()
        code = cmd_reconcile_auto(_make_args(), store, out, err)

    assert code == ExitCode.ERROR
    assert "error: bad config" in err.getvalue()


@pytest.mark.parametrize(
    ("valid", "dry_run", "expected_fragment", "expected_code"),
    [
        (True, False, "still valid, reconciled and unblocked", ExitCode.OK),
        (False, True, "not valid, remains blocked", ExitCode.REQUIRES_HUMAN),
        (None, False, "probe could not determine validity", ExitCode.REQUIRES_HUMAN),
    ],
)
def test_cmd_reconcile_auto_authority_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valid: bool | None,
    dry_run: bool,
    expected_fragment: str,
    expected_code: int,
) -> None:
    db = str(tmp_path / "rec_auth.db")
    with SQLiteStorage(db) as store:
        store.create_run_started(Run(run_id="run_rec_1", goal="Test authority"))
        monkeypatch.setattr("continuum.reconcilers.load_reconcilers", lambda _p: {})

        def fake_settle_authority(
            _storage: object,
            _run_id: str,
            _authority_id: str,
            _probes: object,
            *,
            dry_run: bool = False,
        ) -> object:
            return SimpleNamespace(
                valid=valid,
                detail="checked",
                as_dict=lambda: {"valid": valid, "detail": "checked"},
            )

        monkeypatch.setattr("continuum.reconcilers.settle_authority", fake_settle_authority)
        out, err = io.StringIO(), io.StringIO()
        code = cmd_reconcile_auto(
            _make_args(authority="auth_1", dry_run=dry_run),
            store,
            out,
            err,
        )

    assert code == expected_code
    rendered = out.getvalue()
    assert expected_fragment in rendered
    assert "detail: checked" in rendered
    if dry_run:
        assert "dry run: nothing was written" in rendered


def _daemon_args(**overrides: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "config": None,
        "tenant": None,
        "run_id": None,
        "db": None,
        "host": "127.0.0.1",
        "port": 0,
        "tls_cert": None,
        "tls_key": None,
        "pid_file": None,
        "detach": False,
        "status": False,
        "stop": False,
        "watch": False,
        "interval": 1.0,
        "plain": False,
        "json": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_cmd_daemon_rejects_gateway_config_error_and_empty_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO

    from continuum.cli.main import ExitCode, cmd_daemon
    from continuum.gateway import GatewayConfigError

    def raise_cfg(_path: object) -> object:
        raise GatewayConfigError("invalid gateway config")

    monkeypatch.setattr("continuum.gateway.load_gateway_config", raise_cfg)
    out, err = StringIO(), StringIO()
    assert cmd_daemon(_daemon_args(), None, out, err) == ExitCode.ERROR  # type: ignore[arg-type]
    assert "error: invalid gateway config" in err.getvalue()

    monkeypatch.setattr("continuum.gateway.load_gateway_config", lambda _p: {})
    out2, err2 = StringIO(), StringIO()
    assert cmd_daemon(_daemon_args(), None, out2, err2) == ExitCode.ERROR  # type: ignore[arg-type]
    assert "no upstreams registered" in err2.getvalue()


def test_cmd_daemon_resolves_active_run_from_storage(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO

    from continuum.cli.main import ExitCode, cmd_daemon
    from continuum.models import Run
    from continuum.storage import SQLiteStorage

    db = str(tmp_path) + "/daemon_active.db"
    with SQLiteStorage(db) as store:
        store.create_run_started(Run(run_id="run_daemon_1", goal="Daemon goal"))

        monkeypatch.setattr(
            "continuum.gateway.load_gateway_config",
            lambda _p: {"upstreams": {"mock": {}}},
        )
        monkeypatch.setattr("continuum.gateway.load_gateway_tenant", lambda _p: None)

        seen: dict[str, object] = {}

        class FakeServer:
            def __init__(
                self, _factory: object, run_id: str | None, _routes: object, **_kwargs: object
            ) -> None:
                seen["run_id"] = run_id
                seen.update(_kwargs)
                self.port = 8765
                self.server_address = ("127.0.0.1", 8765)

            def serve_forever(self) -> None:
                raise KeyboardInterrupt

            def shutdown(self) -> None:
                seen["closed"] = True

        monkeypatch.setattr("continuum.gateway.GatewayServer", FakeServer)
        out, err = StringIO(), StringIO()
        code = cmd_daemon(_daemon_args(pid_file=str(tmp_path) + "/daemon.pid"), store, out, err)

    assert code == ExitCode.OK
    assert seen["run_id"] == "run_daemon_1"
    assert seen["closed"] is True
