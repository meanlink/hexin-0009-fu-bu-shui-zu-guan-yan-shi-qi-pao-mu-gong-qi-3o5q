from enum import StrEnum

PERIOD = 24
HORIZON = 24
MIN_READINGS = 2 * PERIOD
MAX_READINGS = 14 * PERIOD


class DispatchState(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    CANCELED = "canceled"


class BudgetState(StrEnum):
    AVAILABLE = "available"
    EXHAUSTED = "exhausted"


class PermitStatus(StrEnum):
    UNUSED = "unused"
    USED = "used"
    VOID = "void"


class PermitBasis(StrEnum):
    ESTIMATE = "estimate"
    RETEST = "retest"


# 九成恢复把握的经验门槛：至少积累这么多次复测（含未通过）才允许按分布估时。
RECOVERY_MIN_SAMPLES = 5
RECOVERY_TARGET_RATE = 0.9
