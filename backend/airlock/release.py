from datetime import timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from airlock.dispatch import by_code
from airlock.forecasting import load_at
from airlock.models import DispatchState
from airlock.recovery import (
    circuit_retests,
    estimate_wait_minutes,
    evaluate_permit,
    latest_shutdown,
)
from airlock.telemetry import control


def circuit_spacing(db, dispatch):
    starts = dispatch["starts"]
    ends = starts + timedelta(hours=dispatch["duration_hours"])
    rest = timedelta(hours=dispatch["rest_hours"])
    other_orders = db.all(
        """SELECT code, starts, duration_hours FROM dispatches
           WHERE circuit_code = %s AND state = 'published'
           ORDER BY starts, code""", (dispatch["circuit_code"],),
    )
    within_rest = False
    for other in other_orders:
        other_end = other["starts"] + timedelta(hours=other["duration_hours"])
        if starts < other_end and other["starts"] < ends:
            raise HTTPException(409, f"同一回路已有开阀令（{other['code']}）")
        if starts < other_end + rest and other["starts"] < ends + rest:
            within_rest = True
    if within_rest:
        raise HTTPException(409, f"同一回路需保留 {dispatch['rest_hours']} 小时停阀复位")


def publish(db, code, actor):
    revision = control(db, lock=True)
    db.one("SELECT code FROM dispatches WHERE code = %s FOR UPDATE", (code,))
    dispatch = by_code(db, code)
    if dispatch["state"] != DispatchState.DRAFT:
        raise HTTPException(409, "此档期已经签发或撤销")
    circuit_spacing(db, dispatch)
    claimed = dispatch["demand_lpm"] + dispatch["reserve_lpm"]
    hours = [dispatch["starts"] + timedelta(hours=i) for i in range(dispatch["duration_hours"])]
    for hour in hours:
        forecast = db.one(
            "SELECT headroom_lpm FROM flow_forecast WHERE revision = %s AND hour = %s", (revision, hour),
        )
        clock = hour.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
        if not forecast:
            raise HTTPException(409, f"{clock} 暂无当前版本的预测，请先刷新预测或调整档期")
        bookings = load_at(db, hour)
        free = max(0, forecast["headroom_lpm"] - sum(item["reserved_lpm"] for item in bookings))
        if claimed > free:
            raise HTTPException(409, f"{clock} 总管仅剩 {free} L/min，档期需要 {claimed} L/min")
    for hour in hours:
        db.execute(
            "INSERT INTO dispatched_hours(dispatch_code,hour,revision,reserved_lpm) VALUES (%s,%s,%s,%s)",
            (code, hour, revision, claimed),
        )
    db.execute(
        "UPDATE dispatches SET state = %s, published_by = %s, published_at = CURRENT_TIMESTAMP WHERE code = %s",
        (DispatchState.PUBLISHED, actor, code),
    )
    return by_code(db, code)


def cancel(db, code):
    control(db, lock=True)
    by_code(db, code)
    count = db.execute(
        """UPDATE dispatches SET state = %s, canceled_at = CURRENT_TIMESTAMP
           WHERE code = %s AND state = %s""",
        (DispatchState.CANCELED, code, DispatchState.PUBLISHED),
    )
    if not count:
        raise HTTPException(409, "只有已发布档期可以撤销并释放供气预算")
    return by_code(db, code)


def opening_card(db, code):
    dispatch = by_code(db, code)
    if dispatch["state"] == DispatchState.DRAFT:
        raise HTTPException(409, "班前卡需先完成档期发布")
    hours = db.all(
        """SELECT h.*, f.headroom_lpm FROM dispatched_hours h
           JOIN flow_forecast f ON f.revision = h.revision AND f.hour = h.hour
           WHERE h.dispatch_code = %s ORDER BY h.hour""",
        (code,),
    )
    canceled = dispatch["state"] == DispatchState.CANCELED
    # 已撤销卡授权本身失效，仅留档展示，不再受停阀放行门槛约束。
    recovery = recovery_brief(db, dispatch["circuit_code"], enforce_gate=not canceled)
    return {"dispatch": dispatch, "hours": hours, "recovery": recovery}


def recovery_brief(db, circuit_code, enforce_gate=False):
    """班前卡的复位视图：按最近一次实际停阀计时，没记停阀不放行。"""
    shutdown = latest_shutdown(db, circuit_code)
    wait_minutes = estimate_wait_minutes(db, circuit_code)
    retests = circuit_retests(db, circuit_code)
    if not shutdown:
        if enforce_gate:
            raise HTTPException(409, "该回路尚未登记实际停阀，班前卡不予放行；请先登记停阀")
        return {
            "circuit_code": circuit_code,
            "estimated_wait_minutes": wait_minutes,
            "sample_size": len(retests),
            "latest_shutdown": None,
            "permit": None,
            "releasable": False,
            "readiness": "no_shutdown",
            "retests": [],
        }
    permit = evaluate_permit(db, shutdown)
    releasable = bool(permit and permit["status"] == "unused")
    readiness = (
        "ready" if releasable
        else "waiting" if permit is None
        else permit["status"]
    )
    shutdown_retests = [row for row in retests if row["shutdown_id"] == shutdown["id"]]
    ready_at = (
        shutdown["stopped_at"] + timedelta(minutes=wait_minutes)
        if wait_minutes is not None else None
    )
    return {
        "circuit_code": circuit_code,
        "estimated_wait_minutes": wait_minutes,
        "sample_size": len(retests),
        "latest_shutdown": shutdown,
        "permit": permit,
        "releasable": releasable,
        "readiness": readiness,
        "ready_at": ready_at,
        "retests": shutdown_retests,
    }
