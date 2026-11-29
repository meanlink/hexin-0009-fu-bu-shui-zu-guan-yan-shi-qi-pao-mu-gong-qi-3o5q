-- 实际停阀、复测、复开许可与复开事件。许可每次停阀至多一张，终态不可覆盖。
CREATE TABLE IF NOT EXISTS valve_shutdowns (
    id BIGSERIAL PRIMARY KEY,
    circuit_code VARCHAR(20) NOT NULL REFERENCES air_circuits(code),
    stopped_at TIMESTAMPTZ NOT NULL,
    recorded_by VARCHAR(120) NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    note VARCHAR(200)
);
CREATE INDEX IF NOT EXISTS valve_shutdowns_circuit ON valve_shutdowns(circuit_code, stopped_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS recovery_retests (
    id BIGSERIAL PRIMARY KEY,
    shutdown_id BIGINT NOT NULL REFERENCES valve_shutdowns(id),
    circuit_code VARCHAR(20) NOT NULL REFERENCES air_circuits(code),
    tested_at TIMESTAMPTZ NOT NULL,
    passed BOOLEAN NOT NULL,
    recorded_by VARCHAR(120) NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    note VARCHAR(200),
    CHECK (tested_at >= TIMESTAMPTZ '1970-01-01 00:00:00+00')
);
CREATE INDEX IF NOT EXISTS recovery_retests_shutdown ON recovery_retests(shutdown_id, tested_at, id);
CREATE INDEX IF NOT EXISTS recovery_retests_circuit ON recovery_retests(circuit_code, tested_at);

CREATE TABLE IF NOT EXISTS reopen_permits (
    shutdown_id BIGINT PRIMARY KEY REFERENCES valve_shutdowns(id),
    circuit_code VARCHAR(20) NOT NULL REFERENCES air_circuits(code),
    status VARCHAR(10) NOT NULL CHECK (status IN ('unused', 'used', 'void')),
    basis VARCHAR(12) NOT NULL CHECK (basis IN ('estimate', 'retest')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    used_at TIMESTAMPTZ,
    voided_at TIMESTAMPTZ,
    CHECK (
        (status = 'unused' AND used_at IS NULL AND voided_at IS NULL) OR
        (status = 'used' AND used_at IS NOT NULL AND voided_at IS NULL) OR
        (status = 'void' AND used_at IS NULL AND voided_at IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS valve_reopenings (
    id BIGSERIAL PRIMARY KEY,
    circuit_code VARCHAR(20) NOT NULL REFERENCES air_circuits(code),
    shutdown_id BIGINT NOT NULL REFERENCES valve_shutdowns(id),
    permit_shutdown_id BIGINT REFERENCES reopen_permits(shutdown_id),
    opened_at TIMESTAMPTZ NOT NULL,
    backfilled BOOLEAN NOT NULL DEFAULT FALSE,
    confirmed_by VARCHAR(120) NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    note VARCHAR(200)
);
CREATE INDEX IF NOT EXISTS valve_reopenings_circuit ON valve_reopenings(circuit_code, opened_at DESC, id DESC);
