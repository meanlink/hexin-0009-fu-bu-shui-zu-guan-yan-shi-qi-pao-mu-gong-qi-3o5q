"""停阀复位与复开许可。

规则要点：
- 班前卡按回路最近一次实际停阀计时；没有停阀登记就不放行。
- 复测（含未通过）归属于具体停阀，参与回路「九成恢复」经验等待的估计；
  样本不足 RECOVERY_MIN_SAMPLES 时估不出，须等本次停阀的复测通过。
- 每次停阀至多一张复开许可（unused/used/void），终态不可覆盖，只能用一次。
- 确认复开与补报开阀在同一事务提交；补报的开阀若落在本次停阀之后，
  未用许可作废，已用许可照实留底。迟到的复测只归原停阀，不能放行下一次。
"""
from datetime import datetime, timedelta, timezone
from math import ceil

from fastapi import HTTPException

from airlock.circuits import circuit_by_code
from airlock.models import (
    RECOVERY_MIN_SAMPLES,
    RECOVERY_TARGET_RATE,
    PermitBasis,
    PermitStatus,
)


def _now():
    return datetime.now(timezone.utc)


def record_shutdown(db, form, actor):
    circuit_by_code(db, form.circuit_code)
    if form.stopped_at > _now() + timedelta(minutes=5):
        raise HTTPException(422, "停阀时间不能晚于当前时间")
    row = db.one(
        """INSERT INTO valve_shutdowns(circuit_code, stopped_at, recorded_by, note)
           VALUES (%s,%s,%s,%s) RETURNING *""",
        (form.circuit_code, form.stopped_at, actor, form.note),
    )
    return row


def latest_shutdown(db, circuit_code, lock=False):
    return db.one(
        """SELECT * FROM valve_shutdowns WHERE circuit_code = %s
           ORDER BY stopped_at DESC, id DESC LIMIT 1""" + (" FOR UPDATE" if lock else ""),
        (circuit_code,),
    )


def get_shutdown(db, shutdown_id, lock=False):
    row = db.one(
        "SELECT * FROM valve_shutdowns WHERE id = %s" + (" FOR UPDATE" if lock else ""),
        (shutdown_id,),
    )
    if not row:
        raise HTTPException(404, "停阀记录不存在")
    return row


def record_retest(db, form, actor):
    shutdown = get_shutdown(db, form.shutdown_id, lock=True)
    if form.tested_at <= shutdown["stopped_at"]:
        raise HTTPException(422, "复测必须发生在对应停阀之后")
    if form.tested_at > _now() + timedelta(minutes=5):
        raise HTTPException(422, "复测时间不能晚于当前时间")
    row = db.one(
        """INSERT INTO recovery_retests(shutdown_id, circuit_code, tested_at, passed, recorded_by, note)
           VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
        (shutdown["id"], shutdown["circuit_code"], form.tested_at, form.passed, actor, form.note),
    )
    # 复测通过即让该停阀具备许可资格；迟到的通过复测同样只生成/刷新本停阀的许可，
    # 绝不会放行后续的另一次停阀。
    if form.passed:
        _ensure_permit(db, shutdown, PermitBasis.RETEST)
    return row


def circuit_retests(db, circuit_code):
    return db.all(
        """SELECT r.*, s.stopped_at AS shutdown_stopped_at
           FROM recovery_retests r
           JOIN valve_shutdowns s ON s.id = r.shutdown_id
           WHERE r.circuit_code = %s
           ORDER BY r.tested_at, r.id""",
        (circuit_code,),
    )


def estimate_wait_minutes(db, circuit_code):
    """按回路复测经验分布估计有九成把握恢复所需等待（整分钟）。

    把每次复测相对其停阀的等待时长作为样本（未通过同样计入），取最小的、
    使「等待不超过该时长的复测」通过率达到 RECOVERY_TARGET_RATE 且样本数
    达到 RECOVERY_MIN_SAMPLES 的观测时长。样本不足或始终达不到九成则估不出。
    """
    rows = circuit_retests(db, circuit_code)
    if len(rows) < RECOVERY_MIN_SAMPLES:
        return None
    samples = sorted(
        (
            (row["tested_at"] - row["shutdown_stopped_at"]).total_seconds(),
            bool(row["passed"]),
        )
        for row in rows
    )
    total = len(samples)
    passed = 0
    chosen = None
    for index, (waited_seconds, ok) in enumerate(samples, 1):
        if ok:
            passed += 1
        # 只在同一等待时长的样本全部归并后再判定，避免并列时长提前触发。
        if index < total and samples[index][0] == waited_seconds:
            continue
        if index >= RECOVERY_MIN_SAMPLES and passed / index >= RECOVERY_TARGET_RATE:
            chosen = waited_seconds
            break
    if chosen is None:
        return None
    return max(1, ceil(chosen / 60))


def _permit_for_shutdown(db, shutdown_id, lock=False):
    return db.one(
        "SELECT * FROM reopen_permits WHERE shutdown_id = %s" + (" FOR UPDATE" if lock else ""),
        (shutdown_id,),
    )


def _create_permit(db, shutdown, basis):
    return db.one(
        """INSERT INTO reopen_permits(shutdown_id, circuit_code, status, basis)
           VALUES (%s,%s,%s,%s)
           ON CONFLICT (shutdown_id) DO NOTHING RETURNING *""",
        (shutdown["id"], shutdown["circuit_code"], PermitStatus.UNUSED, basis),
    )


def _ensure_permit(db, shutdown, basis):
    """按给定资格为停阀落一张未用许可；终态许可保持不动。"""
    permit = _permit_for_shutdown(db, shutdown["id"], lock=True)
    if permit:
        return permit
    return _create_permit(db, shutdown, basis)


def evaluate_permit(db, shutdown, now=None):
    """计算停阀当前的许可状态；满足资格时落一张未用许可。

    资格二选一：
    1. 本停阀已有通过复测（basis=retest）；
    2. 回路估得出九成等待，且距实际停阀已等够（basis=estimate）。
    估不出又没有本次通过复测时不放行。
    """
    now = now or _now()
    permit = _permit_for_shutdown(db, shutdown["id"], lock=True)
    if permit and permit["status"] != PermitStatus.UNUSED:
        return permit
    passed_retest = db.one(
        "SELECT 1 AS hit FROM recovery_retests WHERE shutdown_id = %s AND passed LIMIT 1",
        (shutdown["id"],),
    )
    if passed_retest:
        return permit or _create_permit(db, shutdown, PermitBasis.RETEST)
    wait_minutes = estimate_wait_minutes(db, shutdown["circuit_code"])
    if wait_minutes is not None and now >= shutdown["stopped_at"] + timedelta(minutes=wait_minutes):
        return permit or _create_permit(db, shutdown, PermitBasis.ESTIMATE)
    return permit


def _opening_after(db, shutdown):
    return db.one(
        """SELECT * FROM valve_reopenings
           WHERE circuit_code = %s AND shutdown_id = %s
           ORDER BY opened_at DESC, id DESC LIMIT 1 FOR UPDATE""",
        (shutdown["circuit_code"], shutdown["id"]),
    )


def _insert_reopening(db, shutdown, opened_at, backfilled, permit_row, actor, note):
    permit_shutdown_id = permit_row["shutdown_id"] if permit_row and permit_row["status"] == PermitStatus.USED else None
    return db.one(
        """INSERT INTO valve_reopenings(circuit_code, shutdown_id, permit_shutdown_id,
               opened_at, backfilled, confirmed_by, note)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (shutdown["circuit_code"], shutdown["id"], permit_shutdown_id,
         opened_at, backfilled, actor, note),
    )


def confirm_reopening(db, form, actor):
    """确认复开，可同时补报实际开阀时刻；整段在一个事务内完成。"""
    circuit_by_code(db, form.circuit_code)
    now = _now()
    opened_at = form.opened_at or now
    backfilled = form.opened_at is not None
    if opened_at > now + timedelta(minutes=5):
        raise HTTPException(422, "开阀时间不能晚于当前时间")

    shutdown = latest_shutdown(db, form.circuit_code, lock=True)
    if not shutdown:
        raise HTTPException(409, "尚未登记实际停阀，班前卡不予放行复开")
    if opened_at <= shutdown["stopped_at"]:
        raise HTTPException(422, "开阀时间必须晚于本次停阀时间")

    prior = _opening_after(db, shutdown)
    if backfilled and prior and prior["backfilled"] and opened_at <= prior["opened_at"]:
        raise HTTPException(409, "该时刻早于或等于已补报的开阀记录，避免重复补报")

    if backfilled:
        # 补报的开阀发生在本次停阀之后：属于先开后补，先把事实留底（本事务提交）。
        # 未用许可作废、已用许可照实留底，都通过响应里的 outcome/message 回报，
        # 不能抛异常导致留底与许可处置随事务一起回滚。
        permit = _permit_for_shutdown(db, shutdown["id"], lock=True)
        linked = permit if permit and permit["status"] == PermitStatus.USED else None
        event = _insert_reopening(db, shutdown, opened_at, True, linked, actor, form.note)
        if permit and permit["status"] == PermitStatus.UNUSED:
            db.execute(
                """UPDATE reopen_permits SET status = %s, voided_at = %s
                   WHERE shutdown_id = %s AND status = %s""",
                (PermitStatus.VOID, now, shutdown["id"], PermitStatus.UNUSED),
            )
            event["permit_status"] = PermitStatus.VOID
            event["outcome"] = "permit_voided"
            event["message"] = (
                "补报的开阀晚于本次停阀且此前未取得许可，未用的复开许可已作废；"
                "补报开阀已照实留底，请重新登记停阀并取得新许可后再复开"
            )
            return event
        if prior is not None or (permit and permit["status"] == PermitStatus.USED):
            event["permit_status"] = PermitStatus.USED
            event["outcome"] = "already_used"
            event["message"] = "该停阀的复开许可已使用并照实留底，每次停阀只能放行一次"
            return event
        event["permit_status"] = None
        event["outcome"] = "no_permit"
        event["message"] = "本次停阀尚无有效复开许可，补报开阀已留底但不能放行"
        return event

    # 当下确认复开。
    permit = evaluate_permit(db, shutdown, now=now)
    if not permit:
        wait_minutes = estimate_wait_minutes(db, form.circuit_code)
        if wait_minutes is None:
            raise HTTPException(409, "回路复测样本不足，估不出九成恢复时间；请先登记本次停阀的复测并通过")
        raise HTTPException(409, f"按回路经验还需等待，约 {wait_minutes} 分钟后才有九成把握恢复")
    if permit["status"] == PermitStatus.USED:
        raise HTTPException(409, "该停阀的复开许可已使用，每次停阀只能放行一次")
    if permit["status"] == PermitStatus.VOID:
        raise HTTPException(409, "该停阀的复开许可已作废，请重新登记停阀并取得新许可")

    event = _insert_reopening(db, shutdown, opened_at, False, permit, actor, form.note)
    db.execute(
        "UPDATE reopen_permits SET status = %s, used_at = %s WHERE shutdown_id = %s AND status = %s",
        (PermitStatus.USED, now, shutdown["id"], PermitStatus.UNUSED),
    )
    event["permit_status"] = PermitStatus.USED
    event["permit_basis"] = permit["basis"]
    event["outcome"] = "reopened"
    event["message"] = "复开已确认，本次停阀的许可已标记使用"
    return event


def shutdown_history(db, circuit_code=None):
    sql = """SELECT s.*, p.status AS permit_status, p.basis AS permit_basis,
                    p.used_at AS permit_used_at, p.voided_at AS permit_voided_at,
                    (SELECT COUNT(*) FROM recovery_retests r WHERE r.shutdown_id = s.id) AS retest_count,
                    (SELECT COUNT(*) FROM recovery_retests r WHERE r.shutdown_id = s.id AND r.passed) AS passed_count,
                    (SELECT MIN(o.opened_at) FROM valve_reopenings o WHERE o.shutdown_id = s.id) AS first_opened_at
             FROM valve_shutdowns s
             LEFT JOIN reopen_permits p ON p.shutdown_id = s.id"""
    params = ()
    if circuit_code:
        sql += " WHERE s.circuit_code = %s"
        params = (circuit_code,)
    sql += " ORDER BY s.stopped_at DESC, s.id DESC"
    return db.all(sql, params)


def circuit_recovery(db, circuit_code):
    circuit = circuit_by_code(db, circuit_code)
    wait_minutes = estimate_wait_minutes(db, circuit_code)
    shutdown = latest_shutdown(db, circuit_code)
    payload = {
        "circuit": circuit,
        "estimated_wait_minutes": wait_minutes,
        "sample_size": len(circuit_retests(db, circuit_code)),
        "latest_shutdown": None,
        "permit": None,
        "readiness": "no_shutdown",
    }
    if not shutdown:
        return payload
    permit = evaluate_permit(db, shutdown)
    payload["latest_shutdown"] = shutdown
    payload["permit"] = permit
    if permit is None:
        payload["readiness"] = "waiting"
        payload["releasable"] = False
    elif permit["status"] == PermitStatus.UNUSED:
        payload["readiness"] = "ready"
        payload["releasable"] = True
    else:
        payload["readiness"] = permit["status"]
        payload["releasable"] = False
    if wait_minutes is not None:
        payload["ready_at"] = shutdown["stopped_at"] + timedelta(minutes=wait_minutes)
    return payload
