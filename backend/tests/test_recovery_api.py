"""HTTP 层测试：用 FakeDB 替换 infra.db.tx，并跳过 JWT。"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import domain
import infra.audit as audit_module
import infra.db as db_module
from airlock.models import PermitStatus
from main import app
from tests.fakedb import FakeDB

UTC = timezone.utc
ACTOR = "operator@demo.test"
CIRCUIT = "B3"


@pytest.fixture
def client():
    fake = FakeDB()
    fake.tables["air_circuits"].append(
        {"code": CIRCUIT, "name": "水母走廊气泡幕", "cabinet": "平台柜 V-03",
         "demand_lpm": 88, "rest_hours": 1}
    )
    fake.tables["air_circuits"].append(
        {"code": "B1", "name": "潮沟投影池", "cabinet": "沿岸柜 V-01",
         "demand_lpm": 58, "rest_hours": 0}
    )

    @contextmanager
    def fake_tx():
        try:
            yield fake
        finally:
            pass

    def fake_require(credentials=None):
        return {"email": ACTOR, "role": "operator"}

    # 路由在导入时已求解依赖树，需把树上每个 callable（含 HTTPBearer、各层 require）
    # 都加入覆盖，单纯覆盖路由级 Depends 对象在本版本 FastAPI 下不生效。
    def walk(dependant, seen):
        if dependant.call in seen:
            return
        seen.add(dependant.call)
        for sub in dependant.dependencies:
            walk(sub, seen)

    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        for callable_target in _collect(dependant):
            app.dependency_overrides[callable_target] = fake_require

    original_tx = db_module.tx
    db_module.tx = fake_tx
    domain.tx = fake_tx
    audit_module.tx = fake_tx
    yield TestClient(app), fake
    db_module.tx = original_tx
    domain.tx = original_tx
    audit_module.tx = original_tx
    app.dependency_overrides.clear()


def _collect(dependant):
    seen = set()

    def walk(node):
        if node.call in seen:
            return
        seen.add(node.call)
        for sub in node.dependencies:
            walk(sub)

    walk(dependant)
    return seen


def shutdown_payload(minutes_ago):
    return {
        "circuit_code": CIRCUIT,
        "stopped_at": (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(),
    }


def test_full_reopen_flow_through_http(client):
    http, fake = client
    # 无停阀时登记被拒的前提：先确认没有停阀。
    assert http.get("/shutdowns").json() == []

    created = http.post("/shutdowns", json=shutdown_payload(40))
    assert created.status_code == 201, created.text
    shutdown_id = created.json()["id"]

    # 未通过复测仍入底，但不放行。
    bad = http.post("/retests", json={
        "shutdown_id": shutdown_id,
        "tested_at": (datetime.now(UTC) - timedelta(minutes=30)).isoformat(),
        "passed": False,
    })
    assert bad.status_code == 201
    status = http.get(f"/circuits/{CIRCUIT}/recovery").json()
    assert status["releasable"] is False

    # 通过复测生成本停阀的未用许可。
    ok = http.post("/retests", json={
        "shutdown_id": shutdown_id,
        "tested_at": (datetime.now(UTC) - timedelta(minutes=20)).isoformat(),
        "passed": True,
    })
    assert ok.status_code == 201
    status = http.get(f"/circuits/{CIRCUIT}/recovery").json()
    assert status["releasable"] is True

    # 确认复开，许可置为已使用。
    reopened = http.post("/reopening", json={"circuit_code": CIRCUIT})
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["outcome"] == "reopened"

    # 许可只能用一次：再次确认被拒。
    again = http.post("/reopening", json={"circuit_code": CIRCUIT})
    assert again.status_code == 409
    permit = fake.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown_id,))
    assert permit["status"] == PermitStatus.USED


def test_backfill_voids_permit_and_keeps_audit_trail(client):
    http, fake = client
    shutdown = http.post("/shutdowns", json=shutdown_payload(40)).json()
    http.post("/retests", json={
        "shutdown_id": shutdown["id"],
        "tested_at": (datetime.now(UTC) - timedelta(minutes=20)).isoformat(),
        "passed": True,
    })
    # 补报一个实际已发生的开阀：未用许可作废，但留底提交成功。
    response = http.post("/reopening", json={
        "circuit_code": CIRCUIT,
        "opened_at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
    })
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "permit_voided"
    assert body["backfilled"] is True
    permit = fake.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown["id"],))
    assert permit["status"] == PermitStatus.VOID
    events = fake.all("SELECT * FROM valve_reopenings WHERE shutdown_id = %s", (shutdown["id"],))
    assert len(events) == 1


def test_reopening_requires_shutdown(client):
    http, _ = client
    response = http.post("/reopening", json={"circuit_code": "B1"})
    assert response.status_code == 409
    assert "停阀" in response.json()["detail"]


def test_retest_must_follow_its_shutdown(client):
    http, _ = client
    shutdown = http.post("/shutdowns", json=shutdown_payload(40)).json()
    response = http.post("/retests", json={
        "shutdown_id": shutdown["id"],
        "tested_at": (datetime.now(UTC) - timedelta(minutes=60)).isoformat(),
        "passed": True,
    })
    assert response.status_code == 422


def test_unknown_shutdown_retest_returns_404(client):
    http, _ = client
    response = http.post("/retests", json={
        "shutdown_id": 999,
        "tested_at": datetime.now(UTC).isoformat(),
        "passed": True,
    })
    assert response.status_code == 404


def test_opening_card_refuses_without_shutdown(client):
    http, fake = client
    now = datetime.now(UTC)
    fake.tables["dispatches"] = [{
        "code": "SHIFT-99", "circuit_code": "B1", "title": "测试卡",
        "starts": now, "duration_hours": 1, "reserve_lpm": 12,
        "state": "published", "published_by": ACTOR, "published_at": now,
        "canceled_at": None, "circuit_name": "潮沟投影池", "cabinet": "沿岸柜 V-01",
        "demand_lpm": 58, "rest_hours": 0,
    }]
    # B1 没有任何停阀记录，班前卡直接拒绝放行。
    response = http.get("/opening/SHIFT-99")
    assert response.status_code == 409
    assert "停阀" in response.json()["detail"]


def test_canceled_card_remains_viewable_without_shutdown(client):
    http, fake = client
    now = datetime.now(UTC)
    fake.tables["dispatches"] = [{
        "code": "SHIFT-98", "circuit_code": "B1", "title": "已撤销卡",
        "starts": now, "duration_hours": 1, "reserve_lpm": 12,
        "state": "canceled", "published_by": ACTOR, "published_at": now,
        "canceled_at": now, "circuit_name": "潮沟投影池", "cabinet": "沿岸柜 V-01",
        "demand_lpm": 58, "rest_hours": 0,
    }]
    response = http.get("/opening/SHIFT-98")
    assert response.status_code == 200
    assert response.json()["dispatch"]["state"] == "canceled"


def test_late_retest_cannot_release_a_newer_shutdown(client):
    http, _ = client
    first = http.post("/shutdowns", json=shutdown_payload(60)).json()
    http.post("/retests", json={
        "shutdown_id": first["id"],
        "tested_at": (datetime.now(UTC) - timedelta(minutes=40)).isoformat(),
        "passed": True,
    })
    # 新的一次停阀，没有自己的复测，也没有可估时的回路样本。
    second = http.post("/shutdowns", json=shutdown_payload(5)).json()
    late = http.post("/retests", json={
        "shutdown_id": first["id"],
        "tested_at": (datetime.now(UTC) - timedelta(minutes=3)).isoformat(),
        "passed": True,
    })
    assert late.status_code == 201
    status = http.get(f"/circuits/{CIRCUIT}/recovery").json()
    assert status["latest_shutdown"]["id"] == second["id"]
    assert status["releasable"] is False
    assert http.post("/reopening", json={"circuit_code": CIRCUIT}).status_code == 409
