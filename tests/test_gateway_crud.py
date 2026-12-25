"""Integration tests for gateway CRUD routes and per-method authz (issue #2174)."""

from __future__ import annotations

import http.client
import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from continuum.actions import ActionLedger
from continuum.events import EventType
from continuum.gate import (
    GateConfigError,
    authorize_method,
    decide,
    load_gate_authorizations,
    load_gate_config,
)
from continuum.gateway import (
    GatewayServer,
    load_gateway_audit_config,
    load_gateway_config,
    match_route,
)
from continuum.models import ActionStatus, Run
from continuum.storage import SQLiteStorage


class _UpstreamState:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.records: dict[str, dict[str, Any]] = {"42": {"id": "42", "name": "init"}}


@pytest.fixture
def upstream() -> Iterator[tuple[int, _UpstreamState]]:
    state = _UpstreamState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def _read(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length else b""

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            raw = self._read()
            state.calls.append(("GET", self.path, raw.decode("utf-8")))
            rec_id = self.path.rsplit("/", 1)[-1]
            if rec_id in state.records:
                self._send_json(200, state.records[rec_id])
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            raw = self._read()
            body = json.loads(raw) if raw else {}
            state.calls.append(("POST", self.path, raw.decode("utf-8")))
            rec_id = str(body.get("id", "new"))
            state.records[rec_id] = body
            self._send_json(201, {"created": rec_id})

        def do_PUT(self) -> None:
            raw = self._read()
            body = json.loads(raw) if raw else {}
            state.calls.append(("PUT", self.path, raw.decode("utf-8")))
            rec_id = self.path.rsplit("/", 1)[-1]
            state.records[rec_id] = body
            self._send_json(200, {"replaced": rec_id, "body": body})

        def do_PATCH(self) -> None:
            raw = self._read()
            body = json.loads(raw) if raw else {}
            state.calls.append(("PATCH", self.path, raw.decode("utf-8")))
            rec_id = self.path.rsplit("/", 1)[-1]
            existing = state.records.setdefault(rec_id, {"id": rec_id})
            existing.update(body)
            self._send_json(200, existing)

        def do_DELETE(self) -> None:
            raw = self._read()
            state.calls.append(("DELETE", self.path, raw.decode("utf-8")))
            rec_id = self.path.rsplit("/", 1)[-1]
            if rec_id in state.records:
                del state.records[rec_id]
                self.send_response(204)
                self.end_headers()
            else:
                self._send_json(404, {"error": "missing"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, state
    finally:
        srv.shutdown()
        srv.server_close()


def test_load_gateway_config_supports_methods_default_and_upstream_url(tmp_path: Path) -> None:
    cfg_path = tmp_path / "gateway.json"
    cfg_path.write_text(
        json.dumps(
            {
                "audit_events": True,
                "upstreams": [
                    {
                        "name": "records_default",
                        "path_template": "/items/{id}",
                        "upstream_url": "http://api.example.com/items/{id}",
                    },
                    {
                        "name": "records_crud",
                        "methods": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                        "path_template": "/records/{store_id}/{namespace}/{record_key}",
                        "upstream_url": "http://api.example.com:8080/records/{store_id}/{namespace}/{record_key}",
                        "key_template": "memory:{store_id}:{tenant}:{namespace}:{record_key}",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    routes = load_gateway_config(cfg_path)
    assert len(routes) == 2
    assert routes[0].methods == ("GET", "POST")
    assert routes[0].action_type == "records_default"
    assert routes[0].prefix == "/items"
    assert routes[0].scheme == "http"
    assert routes[1].methods == ("GET", "POST", "PUT", "PATCH", "DELETE")
    assert routes[1].host == "api.example.com:8080"
    assert load_gateway_audit_config(cfg_path) is True


def test_gate_per_method_authorization_defaults_get_only(tmp_path: Path) -> None:
    gate_path = tmp_path / "gate.json"
    gate_path.write_text(
        json.dumps(
            {
                "tools": {
                    "records": {
                        "key_template": "record:{id}",
                        "allowed_methods": ["GET", "POST"],
                    }
                },
                "authorizations": {
                    "reader_only": {},
                    "full_crud": {"allowed_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
                },
            }
        ),
        encoding="utf-8",
    )
    tools = load_gate_config(gate_path)
    authz = load_gate_authorizations(gate_path)
    assert tools is not None

    assert authorize_method(tools, "records", "GET", authorizations=authz).allow is True
    assert authorize_method(tools, "records", "POST", authorizations=authz).allow is True
    denied_put = authorize_method(tools, "records", "PUT", authorizations=authz)
    assert denied_put.allow is False
    assert "not permitted" in denied_put.reason

    # Unconfigured authorization bucket defaults to GET-only.
    assert (
        authorize_method(
            tools, "unconfigured", "GET", authorization_id="reader_only", authorizations=authz
        ).allow
        is True
    )
    assert (
        authorize_method(
            tools, "unconfigured", "DELETE", authorization_id="reader_only", authorizations=authz
        ).allow
        is False
    )
    assert (
        authorize_method(
            tools, "unconfigured", "DELETE", authorization_id="full_crud", authorizations=authz
        ).allow
        is True
    )

    # decide() also honors method restrictions when present.
    blocked = decide(
        tools,
        "records",
        {"id": "1"},
        run_id="run_1",
        actions_by_key={},
        method="DELETE",
        authorizations=authz,
    )
    assert blocked.allow is False
    assert "DELETE" in blocked.reason

    bad_gate = tmp_path / "bad_gate.json"
    bad_gate.write_text(
        json.dumps({"tools": {"r": {"key_template": "k:{id}", "allowed_methods": []}}}),
        encoding="utf-8",
    )
    with pytest.raises(GateConfigError):
        load_gate_config(bad_gate)


def test_crud_all_five_methods_memory_keys_204_404_and_audit_log(
    tmp_path: Path, upstream: tuple[int, _UpstreamState], caplog: pytest.LogCaptureFixture
) -> None:
    up_port, up_state = upstream
    db = str(tmp_path / "crud.db")
    with SQLiteStorage(db) as store:
        store.create_run_started(Run(run_id="run_crud", goal="CRUD integration"))

    cfg_path = tmp_path / "gateway.json"
    cfg_path.write_text(
        json.dumps(
            {
                "audit_events": True,
                "upstreams": [
                    {
                        "name": "records",
                        "action_type": "record_op",
                        "methods": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                        "path_template": "/stores/{store_id}/{namespace}/records/{record_key}",
                        "upstream_url": f"http://127.0.0.1:{up_port}/api/records/{{record_key}}",
                        "key_template": "memory:{store_id}:{tenant}:{namespace}:{record_key}",
                        "allowed_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    routes = load_gateway_config(cfg_path)
    audit_events = load_gateway_audit_config(cfg_path)

    gw = GatewayServer(
        lambda: SQLiteStorage(db),
        "run_crud",
        routes,
        port=0,
        bound_tenant="acme",
        audit_events=audit_events,
    )
    thread = threading.Thread(target=gw.serve_forever, daemon=True)
    thread.start()

    try:
        caplog.set_level(logging.INFO, logger="continuum.gateway")

        def claim_memory(rec_key: str) -> str:
            with SQLiteStorage(db) as store:
                outcome = ActionLedger(store, "run_crud").claim(
                    "record_op",
                    {
                        "store_id": "store1",
                        "tenant": "acme",
                        "namespace": "ns1",
                        "record_key": rec_key,
                    },
                    key=f"memory:store1:acme:ns1:{rec_key}",
                    scoped_to_run=False,
                )
                return outcome.key

        def request(
            method: str, path: str, body: dict[str, Any] | None = None
        ) -> tuple[int, bytes]:
            conn = http.client.HTTPConnection(f"127.0.0.1:{gw.port}", timeout=10)
            headers = {"Host": f"127.0.0.1:{up_port}", "X-Continuum-Tenant": "acme"}
            raw = b""
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw if body is not None else None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data

        # 1. GET (bodyless with path_template & memory key)
        claim_memory("42")
        st_get, body_get = request("GET", "/stores/store1/ns1/records/42")
        assert st_get == 200
        assert json.loads(body_get)["id"] == "42"
        assert up_state.calls[-1][0] == "GET"
        assert up_state.calls[-1][1] == "/api/records/42"

        # 2. POST
        claim_memory("99")
        st_post, body_post = request(
            "POST",
            "/stores/store1/ns1/records/99",
            {
                "store_id": "store1",
                "tenant": "acme",
                "namespace": "ns1",
                "record_key": "99",
                "id": "99",
                "name": "v1",
            },
        )
        assert st_post == 201
        assert json.loads(body_post)["created"] == "99"

        # 3. PUT (update record 100)
        up_state.records["100"] = {"id": "100", "name": "v1"}
        claim_memory("100")
        st_put, body_put = request(
            "PUT",
            "/stores/store1/ns1/records/100",
            {
                "store_id": "store1",
                "tenant": "acme",
                "namespace": "ns1",
                "record_key": "100",
                "name": "v2",
            },
        )
        assert st_put == 200
        assert json.loads(body_put)["body"]["name"] == "v2"
        assert up_state.calls[-1][0] == "PUT"
        assert up_state.calls[-1][1] == "/api/records/100"

        # 4. PATCH (partial update record 101)
        up_state.records["101"] = {"id": "101", "name": "v1"}
        claim_memory("101")
        st_patch, body_patch = request(
            "PATCH",
            "/stores/store1/ns1/records/101",
            {
                "store_id": "store1",
                "tenant": "acme",
                "namespace": "ns1",
                "record_key": "101",
                "tag": "patched",
            },
        )
        assert st_patch == 200
        assert json.loads(body_patch)["tag"] == "patched"
        assert up_state.calls[-1][0] == "PATCH"
        assert up_state.calls[-1][1] == "/api/records/101"

        # 5. DELETE -> 204 No Content (bodyless on record 102)
        up_state.records["102"] = {"id": "102", "name": "temp"}
        claim_memory("102")
        st_del, body_del = request("DELETE", "/stores/store1/ns1/records/102")
        assert st_del == 204
        assert body_del == b""
        assert up_state.calls[-1][0] == "DELETE"
        assert up_state.calls[-1][1] == "/api/records/102"

        # 6. DELETE -> 404 Not Found (settled FAILED certain + audit event written)
        k_miss = claim_memory("missing")
        st_404, _ = request("DELETE", "/stores/store1/ns1/records/missing")
        assert st_404 == 404
        with SQLiteStorage(db) as store:
            from continuum.actions.ledger import fold_action_events

            folded = fold_action_events(store.read_all_events("run_crud"))
            assert folded[k_miss].status is ActionStatus.FAILED
            tool_events = [
                e for e in store.read_all_events("run_crud") if e.type is EventType.TOOL_COMPLETED
            ]
        # GET + 4 successful mutations + 1 404 mutation with audit_events=True
        mutating_events = [
            e for e in tool_events if e.payload.get("method") in ("POST", "PUT", "PATCH", "DELETE")
        ]
        assert [e.payload["method"] for e in mutating_events] == [
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
            "DELETE",
        ]
        for ev in mutating_events:
            assert ev.payload["key"]
            assert ev.payload["request_hash"]
            assert "status" in ev.payload
        assert any("gateway audit" in rec.message for rec in caplog.records)
    finally:
        gw.shutdown()


def test_match_route_denies_mutating_method_without_gate_opt_in() -> None:
    from continuum.gateway import Route

    route = Route(
        host="api.example.com",
        methods=("GET", "PUT"),
        prefix="/records",
        action_type="records",
        key_template="rec:{id}",
        path_template="/records/{id}",
    )
    # With gate_config specifying default (no PUT opt-in), PUT is denied.
    decision = match_route(
        [route],
        host="api.example.com",
        method="PUT",
        path="/records/1",
        body={"id": "1"},
        actions_by_key={},
        run_id="run_1",
        gate_config={"records": {"key_template": "rec:{id}"}},
        authorizations={},
    )
    assert decision.allow is False
    assert "not permitted" in decision.reason
