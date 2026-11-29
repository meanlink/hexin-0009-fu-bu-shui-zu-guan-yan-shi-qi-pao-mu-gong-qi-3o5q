from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from airlock.models import PermitBasis, PermitStatus
from airlock.recovery import (
    confirm_reopening,
    estimate_wait_minutes,
    record_retest,
    record_shutdown,
    shutdown_history,
)
from airlock.release import opening_card, recovery_brief
from airlock.schemas import ReopenForm, RetestForm, ShutdownForm
from tests.fakedb import FakeDB

UTC = timezone.utc
ACTOR = "operator@demo.test"
CIRCUIT = "B3"


@pytest.fixture
def db():
    shutdown_time_lookup.clear()
    fake = FakeDB()
    fake.tables["air_circuits"].append(
        {"code": CIRCUIT, "name": "水母走廊气泡幕", "cabinet": "平台柜 V-03",
         "demand_lpm": 88, "rest_hours": 1}
    )
    return fake


def shutdown_form(db, minutes_ago=10, circuit=CIRCUIT):
    return ShutdownForm(circuit_code=circuit,
                        stopped_at=datetime.now(UTC) - timedelta(minutes=minutes_ago))


def retest_form(shutdown_id, minutes_after, passed):
    return RetestForm(
        shutdown_id=shutdown_id,
        tested_at=shutdown_time_lookup[shutdown_id] + timedelta(minutes=minutes_after),
        passed=passed,
    )


shutdown_time_lookup = {}


def make_shutdown(db, minutes_ago=10):
    form = shutdown_form(db, minutes_ago)
    row = record_shutdown(db, form, ACTOR)
    shutdown_time_lookup[row["id"]] = row["stopped_at"]
    return row


def seed_history(db, samples):
    """samples: [(停阀分钟数前, [(复测等待分钟, 通过), ...]), ...]"""
    for shutdown_ago, retests in samples:
        stopped = datetime.now(UTC) - timedelta(minutes=shutdown_ago)
        row = db.one(
            "INSERT INTO valve_shutdowns(circuit_code, stopped_at, recorded_by, note) "
            "VALUES (%s,%s,%s,%s) RETURNING *",
            (CIRCUIT, stopped, "seed@demo.test", "历史"),
        )
        shutdown_time_lookup[row["id"]] = stopped
        for waited, passed in retests:
            db.one(
                "INSERT INTO recovery_retests(shutdown_id, circuit_code, tested_at, passed, recorded_by, note) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
                (row["id"], CIRCUIT, stopped + timedelta(minutes=waited), passed, "seed@demo.test", None),
            )


# ---------- 九成估计：未通过也算样本，样本不足估不出 ----------

def test_estimate_returns_none_when_samples_below_threshold(db):
    seed_history(db, [(120, [(10, True), (20, True)]), (100, [(15, True)])])
    assert estimate_wait_minutes(db, CIRCUIT) is None


def test_estimate_includes_failed_retests_and_picks_90_percent(db):
    # 12 个样本，唯一失败在 15 分钟。25 分钟时累计 7/8=87.5% 不达标；
    # 到 30 分钟累计 9/10=90% 才首次达标，故估时 30 分钟。
    seed_history(db, [
        (200, [(10, True), (20, True), (30, True)]),
        (190, [(15, False), (30, True)]),
        (180, [(20, True), (35, True)]),
        (170, [(10, True), (25, True)]),
        (160, [(25, True)]),
        (150, [(20, True), (30, True)]),
    ])
    assert estimate_wait_minutes(db, CIRCUIT) == 30


def test_estimate_uses_cumulative_pass_rate_at_each_wait(db):
    # 10 个样本、1 次失败：20 分钟时 4/5=80% 不达标，25 分钟时 9/10 恰好 90%，估时 25 分钟。
    seed_history(db, [
        (200, [(10, True), (25, True)]),
        (190, [(15, False), (25, True)]),
        (180, [(20, True), (25, True)]),
        (170, [(20, True), (25, True)]),
        (160, [(20, True), (25, True), (30, True)]),
    ])
    assert estimate_wait_minutes(db, CIRCUIT) == 25


def test_estimate_none_when_never_reaches_target(db):
    # 5 个样本里 2 个失败，最高通过率只有 60%，估不出。
    seed_history(db, [
        (200, [(10, False), (30, True)]),
        (190, [(20, False), (40, True)]),
        (180, [(25, True)]),
    ])
    assert estimate_wait_minutes(db, CIRCUIT) is None


# ---------- 没记停阀不放行 ----------

def test_reopen_without_shutdown_is_refused(db):
    with pytest.raises(HTTPException) as exc:
        confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    assert exc.value.status_code == 409
    assert "停阀" in exc.value.detail


def test_recovery_brief_without_shutdown_not_releasable(db):
    brief = recovery_brief(db, CIRCUIT)
    assert brief["releasable"] is False
    assert brief["readiness"] == "no_shutdown"


def test_opening_card_enforces_shutdown_gate(db, monkeypatch):
    # 构造一张已发布卡所需的最小数据。
    _seed_published_card(db)
    with pytest.raises(HTTPException) as exc:
        opening_card(db, "SHIFT-99")
    assert exc.value.status_code == 409


# ---------- 复测归属与本次通过才放行（迟到复测不能放行下一次） ----------

def test_passed_retest_creates_permit_for_its_own_shutdown_only(db):
    first = make_shutdown(db, minutes_ago=60)
    record_retest(db, retest_form(first["id"], 20, True), ACTOR)
    # 第一次停阀已取得未用许可；随后又发生一次新停阀。
    second = make_shutdown(db, minutes_ago=5)
    brief = recovery_brief(db, CIRCUIT)
    assert brief["latest_shutdown"]["id"] == second["id"]
    # 迟到地给第一次停阀补一条通过复测，不能放行第二次。
    record_retest(db, retest_form(first["id"], 40, True), ACTOR)
    brief = recovery_brief(db, CIRCUIT)
    assert brief["latest_shutdown"]["id"] == second["id"]
    assert brief["releasable"] is False
    with pytest.raises(HTTPException) as exc:
        confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    assert exc.value.status_code == 409


def test_failed_retest_is_recorded_but_does_not_release(db):
    # 回路已有九成估时（30 分钟），本次停阀才 5 分钟，一次失败复测不产生许可。
    seed_history(db, [
        (200 * 24 * 60, [(10, True), (20, True), (30, True)]),
        (190 * 24 * 60, [(15, False), (30, True)]),
        (180 * 24 * 60, [(20, True), (35, True)]),
        (170 * 24 * 60, [(10, True), (25, True)]),
        (160 * 24 * 60, [(25, True)]),
        (150 * 24 * 60, [(20, True), (30, True)]),
    ])
    wait = estimate_wait_minutes(db, CIRCUIT)
    assert wait == 30
    shutdown = make_shutdown(db, minutes_ago=5)
    record_retest(db, retest_form(shutdown["id"], 2, False), ACTOR)
    permit = db.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown["id"],))
    assert permit is None
    brief = recovery_brief(db, CIRCUIT)
    assert brief["sample_size"] == 13
    assert brief["releasable"] is False
    assert brief["readiness"] == "waiting"


# ---------- 估时放行 ----------

def test_estimate_based_permit_only_after_wait_elapses(db):
    seed_history(db, [
        (200, [(10, True), (20, True), (30, True)]),
        (190, [(15, False), (30, True)]),
        (180, [(20, True), (35, True)]),
        (170, [(10, True), (25, True)]),
        (160, [(25, True)]),
        (150, [(20, True), (30, True)]),
    ])  # 估时 30 分钟
    shutdown = make_shutdown(db, minutes_ago=10)
    with pytest.raises(HTTPException):
        confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    # 模拟时间流逝：把停阀时刻改到 31 分钟前，已等够九成等待。
    stored = next(row for row in db.tables["valve_shutdowns"] if row["id"] == shutdown["id"])
    stored["stopped_at"] = datetime.now(UTC) - timedelta(minutes=31)
    event = confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    assert event["permit_status"] == PermitStatus.USED
    assert event["permit_basis"] == PermitBasis.ESTIMATE


# ---------- 许可只能用一次 ----------

def test_permit_is_single_use(db):
    shutdown = make_shutdown(db, minutes_ago=30)
    record_retest(db, retest_form(shutdown["id"], 20, True), ACTOR)
    first = confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    assert first["outcome"] == "reopened"
    with pytest.raises(HTTPException) as exc:
        confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    assert exc.value.status_code == 409
    permit = db.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown["id"],))
    assert permit["status"] == PermitStatus.USED


# ---------- 确认复开 + 补报同一事务；未用作废，已用留底 ----------

def test_backfill_after_shutdown_voids_unused_permit_and_keeps_record(db):
    shutdown = make_shutdown(db, minutes_ago=40)
    record_retest(db, retest_form(shutdown["id"], 20, True), ACTOR)
    form = ReopenForm(circuit_code=CIRCUIT,
                      opened_at=shutdown["stopped_at"] + timedelta(minutes=25))
    result = confirm_reopening(db, form, ACTOR)
    assert result["outcome"] == "permit_voided"
    permit = db.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown["id"],))
    assert permit["status"] == PermitStatus.VOID
    # 留底仍在
    events = db.all("SELECT * FROM valve_reopenings WHERE shutdown_id = %s", (shutdown["id"],))
    assert len(events) == 1 and events[0]["backfilled"] is True
    # 作废后再确认复开被拒
    with pytest.raises(HTTPException) as exc:
        confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    assert "作废" in exc.value.detail


def test_backfill_after_used_permit_is_kept_and_refuses_second_release(db):
    shutdown = make_shutdown(db, minutes_ago=40)
    record_retest(db, retest_form(shutdown["id"], 20, True), ACTOR)
    confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    form = ReopenForm(circuit_code=CIRCUIT,
                      opened_at=shutdown["stopped_at"] + timedelta(minutes=30))
    result = confirm_reopening(db, form, ACTOR)
    assert result["outcome"] == "already_used"
    permit = db.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown["id"],))
    assert permit["status"] == PermitStatus.USED  # 照实留底，不改变终态
    events = db.all("SELECT * FROM valve_reopenings WHERE shutdown_id = %s", (shutdown["id"],))
    assert len(events) == 2


def test_backfill_without_any_permit_records_but_does_not_release(db):
    shutdown = make_shutdown(db, minutes_ago=40)
    form = ReopenForm(circuit_code=CIRCUIT,
                      opened_at=shutdown["stopped_at"] + timedelta(minutes=5))
    result = confirm_reopening(db, form, ACTOR)
    assert result["outcome"] == "no_permit"
    assert db.one("SELECT * FROM reopen_permits WHERE shutdown_id = %s", (shutdown["id"],)) is None


def test_backfill_earlier_than_shutdown_rejected(db):
    shutdown = make_shutdown(db, minutes_ago=40)
    with pytest.raises(HTTPException) as exc:
        confirm_reopening(
            db,
            ReopenForm(circuit_code=CIRCUIT, opened_at=shutdown["stopped_at"] - timedelta(minutes=1)),
            ACTOR,
        )
    assert exc.value.status_code == 422


def test_history_aggregates_retests_and_first_opening(db):
    shutdown = make_shutdown(db, minutes_ago=40)
    record_retest(db, retest_form(shutdown["id"], 10, False), ACTOR)
    record_retest(db, retest_form(shutdown["id"], 20, True), ACTOR)
    confirm_reopening(db, ReopenForm(circuit_code=CIRCUIT), ACTOR)
    rows = shutdown_history(db, CIRCUIT)
    row = next(item for item in rows if item["id"] == shutdown["id"])
    assert row["retest_count"] == 2
    assert row["passed_count"] == 1
    assert row["permit_status"] == PermitStatus.USED
    assert row["first_opened_at"] is not None


def _seed_published_card(db):
    now = datetime.now(UTC)
    db.tables["air_circuits"].append(
        {"code": "B1", "name": "潮沟投影池", "cabinet": "沿岸柜 V-01",
         "demand_lpm": 58, "rest_hours": 0}
    )
    db.tables["dispatches"] = [{
        "code": "SHIFT-99", "circuit_code": CIRCUIT, "title": "测试卡",
        "starts": now, "duration_hours": 1, "reserve_lpm": 12,
        "state": "published", "published_by": ACTOR, "published_at": now,
        "canceled_at": None, "circuit_name": "水母走廊气泡幕", "cabinet": "平台柜 V-03",
        "demand_lpm": 88, "rest_hours": 1,
    }]
    db.tables["dispatched_hours"] = []
