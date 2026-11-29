from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

from pydantic import AwareDatetime, AfterValidator, BaseModel, Field, model_validator


def hour_bucket(value):
    date = value.astimezone(timezone.utc)
    if date.minute or date.second or date.microsecond:
        raise ValueError("档期和采样需对齐整点")
    return date


def aware(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("时间需带时区")
    return value


Code = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9-]{1,19}$")]
Hour = Annotated[AwareDatetime, AfterValidator(hour_bucket)]
Stamp = Annotated[AwareDatetime, AfterValidator(aware)]
Note = Annotated[Optional[str], Field(default=None, max_length=200)]


class CircuitForm(BaseModel):
    code: Code
    name: str = Field(min_length=2, max_length=100)
    cabinet: str = Field(min_length=2, max_length=60)
    demand_lpm: int = Field(ge=10, le=350)
    rest_hours: int = Field(ge=0, le=2)


class ReadingForm(BaseModel):
    hour: Hour
    gauge_kpa: float = Field(ge=80, le=400, allow_inf_nan=False)
    headroom_lpm: float = Field(ge=0, le=700, allow_inf_nan=False)


class DispatchAdjustment(BaseModel):
    starts: Hour
    duration_hours: int = Field(ge=1, le=3)
    reserve_lpm: int = Field(ge=0, le=100)


class DispatchForm(DispatchAdjustment):
    code: Code
    circuit_code: Code
    title: str = Field(min_length=2, max_length=100)


class ShutdownForm(BaseModel):
    circuit_code: Code
    stopped_at: Stamp
    note: Note = None


class RetestForm(BaseModel):
    shutdown_id: int = Field(gt=0)
    tested_at: Stamp
    passed: bool
    note: Note = None

    @model_validator(mode="after")
    def _clock_sane(self):
        if self.tested_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("复测时间不能晚于当前时间")
        return self


class ReopenForm(BaseModel):
    circuit_code: Code
    # 可选补报的实际开阀时刻；为空表示按当下确认复开。
    opened_at: Optional[Stamp] = None
    note: Note = None
