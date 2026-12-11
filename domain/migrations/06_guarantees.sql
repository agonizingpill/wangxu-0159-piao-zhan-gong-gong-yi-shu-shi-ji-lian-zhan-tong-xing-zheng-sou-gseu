-- 保价单：开单时冻结实付价、可按原访展要求进馆的最低价及差额，此后余票变化不改旧单。
CREATE TABLE guarantees (
    record_id TEXT PRIMARY KEY CHECK (length(trim(record_id)) BETWEEN 1 AND 64),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    "query_id" TEXT NOT NULL REFERENCES queries(record_id),
    "fair_id" TEXT NOT NULL REFERENCES fairs(record_id),
    "pass_id" TEXT NOT NULL REFERENCES bundles(record_id),
    paid_amount INTEGER NOT NULL CHECK (paid_amount BETWEEN 0 AND 2000),
    floor_amount INTEGER NOT NULL CHECK (floor_amount BETWEEN 0 AND 2000),
    difference INTEGER NOT NULL CHECK (difference >= 1),
    cheapest_pass_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid')),
    paid_amount_settled INTEGER NOT NULL DEFAULT 0 CHECK (paid_amount_settled >= 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    settled_at TEXT
);
CREATE INDEX guarantees_by_fair_id
    ON guarantees ("fair_id", record_id);
CREATE INDEX guarantees_pending
    ON guarantees (status, difference, record_id);

CREATE TABLE guarantees_revisions (
    record_id TEXT NOT NULL REFERENCES guarantees(record_id),
    revision INTEGER NOT NULL CHECK(revision >= 1),
    snapshot TEXT NOT NULL CHECK(json_valid(snapshot)),
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(record_id, revision)
);
CREATE TRIGGER guarantees_capture_insert
AFTER INSERT ON guarantees
BEGIN
    INSERT INTO guarantees_revisions (record_id, revision, snapshot)
    VALUES (new.record_id, new.revision, json_object(
        'query_id', new."query_id",
        'fair_id', new."fair_id",
        'pass_id', new."pass_id",
        'paid_amount', new.paid_amount,
        'floor_amount', new.floor_amount,
        'difference', new.difference,
        'cheapest_pass_id', new.cheapest_pass_id,
        'status', new.status,
        'paid_amount_settled', new.paid_amount_settled));
END;
CREATE TRIGGER guarantees_capture_revision
AFTER UPDATE ON guarantees
BEGIN
    SELECT CASE WHEN old.record_id != new.record_id OR new.revision != old.revision + 1
                THEN RAISE(ABORT, 'A revised record must keep its identity and advance one revision') END;
    INSERT INTO guarantees_revisions (record_id, revision, snapshot)
    VALUES (new.record_id, new.revision, json_object(
        'query_id', new."query_id",
        'fair_id', new."fair_id",
        'pass_id', new."pass_id",
        'paid_amount', new.paid_amount,
        'floor_amount', new.floor_amount,
        'difference', new.difference,
        'cheapest_pass_id', new.cheapest_pass_id,
        'status', new.status,
        'paid_amount_settled', new.paid_amount_settled));
END;

-- 收市赔款基金：全市集共用同一笔余额，所有柜员只能动这一行。
CREATE TABLE guarantee_fund (
    fund_key TEXT PRIMARY KEY DEFAULT 'main' CHECK (fund_key = 'main'),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    total_allowance INTEGER NOT NULL DEFAULT 0 CHECK (total_allowance >= 0),
    total_paid INTEGER NOT NULL DEFAULT 0 CHECK (total_paid >= 0),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE guarantee_fund_revisions (
    revision INTEGER NOT NULL CHECK(revision >= 1),
    snapshot TEXT NOT NULL CHECK(json_valid(snapshot)),
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(revision)
);
CREATE TRIGGER guarantee_fund_capture_insert
AFTER INSERT ON guarantee_fund
BEGIN
    INSERT INTO guarantee_fund_revisions (revision, snapshot)
    VALUES (new.revision, json_object(
        'balance', new.balance,
        'total_allowance', new.total_allowance,
        'total_paid', new.total_paid));
END;
CREATE TRIGGER guarantee_fund_capture_revision
AFTER UPDATE ON guarantee_fund
BEGIN
    SELECT CASE WHEN new.revision != old.revision + 1
                THEN RAISE(ABORT, 'A revised fund row must advance one revision') END;
    INSERT INTO guarantee_fund_revisions (revision, snapshot)
    VALUES (new.revision, json_object(
        'balance', new.balance,
        'total_allowance', new.total_allowance,
        'total_paid', new.total_paid));
END;
