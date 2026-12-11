"""保价单.

开单时核对观众实付的那款票，并按原访展要求（目标展点、时间段）找出当前仍能
买到的最便宜联展票，冻结实付价、最低价与差额。旧单的差额在后续余票变化后仍然
照认；收市结算只按冻结差额，每单要么赔足要么继续待赔。
"""
import json

from runtime.errors import BusinessError

FUND_KEY = "main"


def get(conn, record_id):
    if type(record_id) is not str or not record_id:
        raise BusinessError("Missing record ID", 400, code="input")
    row = conn.execute(
        "SELECT * FROM guarantees WHERE record_id=?",
        (record_id,),
    ).fetchone()
    if row is None:
        raise BusinessError("Unknown 保价单", 404, code="not_found")
    return dict(row)


def list_records(conn, body, role):
    limit = body.get("limit", 25)
    after = body.get("after", "")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BusinessError("limit must be an integer between 1 and 100", 400, code="input")
    if type(after) is not str or len(after) > 64:
        raise BusinessError("after must be a record ID", 400, code="input")
    criterion = body.get('fair_id')
    if 'fair_id' in body:
        if type(criterion) is not str:
            raise BusinessError("fair_id has an invalid value for its filter", 400, code="input")
        rows = conn.execute('SELECT * FROM guarantees WHERE "fair_id"=? AND record_id>? ORDER BY record_id LIMIT ?', (criterion, after, limit + 1)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM guarantees WHERE record_id>? ORDER BY record_id LIMIT ?",
            (after, limit + 1),
        ).fetchall()
    return {"items": [dict(row) for row in rows[:limit]],
            "next": rows[limit - 1]["record_id"] if len(rows) > limit else None}


def history(conn, body, role):
    current = get(conn, body.get("record_id"))
    since, limit = body.get("after_revision", 0), body.get("limit", 25)
    if type(since) is not int or not 0 <= since <= current["revision"]:
        raise BusinessError("Revision cursor is out of range", 400, code="input")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BusinessError("History limit must be in 1–100", 400, code="input")
    rows = conn.execute(
        "SELECT revision,snapshot,recorded_at FROM guarantees_revisions "
        "WHERE record_id=? AND revision>? ORDER BY revision LIMIT ?",
        (current["record_id"], since, limit + 1),
    ).fetchall()
    return {
        "record_id": current["record_id"], "revision": current["revision"],
        "history": [{"revision": row["revision"], "recorded_at": row["recorded_at"],
                      "snapshot": json.loads(row["snapshot"])} for row in rows[:limit]],
        "next_revision": rows[limit - 1]["revision"] if len(rows) > limit else None,
    }


def detail(conn, body, role):
    """凭原单核对实赔与待赔金额。"""
    current = get(conn, body.get("record_id"))
    fund = fund_row(conn)
    return {
        "record_id": current["record_id"],
        "revision": current["revision"],
        "status": current["status"],
        "paid_amount": current["paid_amount"],
        "floor_amount": current["floor_amount"],
        "difference": current["difference"],
        "paid_amount_settled": current["paid_amount_settled"],
        "outstanding_amount": current["difference"] - current["paid_amount_settled"],
        "fund_balance": fund["balance"],
    }


def _eligible_offers(conn, query, *, require_stock):
    """满足原访展要求的票：覆盖目标展点、营业窗可进、展点仍开放。

    require_stock=True 时只返回当前仍能买到（active 且余票>0）的票，用于开单
    报价；核对实付票时允许已售罄，因此不限制余票。展点与营业窗在单次扫描内
    预取，避免对每张票的每个展点都发起单行查询。
    """
    from domain import bundles, fairs, hours

    fair = fairs.get(conn, query["fair_id"])
    desired = bundles.venue_ids(query["venues"])
    closed = sorted(
        key for key in desired
        if not hours.coverage(conn, key, query["day"], query["start"], query["end"])
    )
    if closed:
        raise BusinessError("Original visit window is no longer coverable", 422, code="hours")
    venue_rows = conn.execute("SELECT record_id, status FROM venues").fetchall()
    open_venues = {row["record_id"] for row in venue_rows if row["status"] == "open"}
    stock_clause = "AND stock>0" if require_stock else ""
    rows = conn.execute(
        f"SELECT record_id, venues, cost, stock, status FROM bundles "
        f"WHERE fair_id=? AND status='active' {stock_clause} ORDER BY record_id",
        (fair["record_id"],),
    ).fetchall()
    offers = []
    for row in rows:
        offer = bundles.venue_ids(row["venues"])
        if not desired <= offer:
            continue
        if not offer <= open_venues:
            continue
        offers.append(row)
    return offers


def issue(conn, body, role):
    """柜员点选观众实付的那款票，开保价单并冻结差额。"""
    record_id = body.get("record_id")
    if type(record_id) is not str or not 1 <= len(record_id.strip()) <= 64:
        raise BusinessError("record_id must identify the guarantee", 400, code="input")
    record_id = record_id.strip()
    query_id = body.get("query_id")
    if type(query_id) is not str or not query_id.strip():
        raise BusinessError("query_id must identify the visit request", 400, code="input")
    query = conn.execute("SELECT * FROM queries WHERE record_id=?", (query_id.strip(),)).fetchone()
    if query is None:
        raise BusinessError("Unknown query_id", 422, code="reference")
    pass_id = body.get("pass_id")
    if type(pass_id) is not str or not pass_id.strip():
        raise BusinessError("pass_id must identify the paid pass", 400, code="input")
    pass_id = pass_id.strip()
    paid = conn.execute("SELECT * FROM bundles WHERE record_id=?", (pass_id,)).fetchone()
    if paid is None:
        raise BusinessError("Unknown pass_id", 422, code="reference")

    previous = conn.execute("SELECT * FROM guarantees WHERE record_id=?", (record_id,)).fetchone()
    if previous:
        same = (previous["query_id"] == query["record_id"]
                and previous["pass_id"] == pass_id
                and previous["paid_amount"] == paid["cost"])
        if not same:
            raise BusinessError("Record ID already identifies different data", code="duplicate")
        result = dict(previous)
        result["cheapest_pass"] = {
            "pass": previous["cheapest_pass_id"], "cost": previous["floor_amount"],
        }
        return result

    from domain import bundles

    # 实付票必须在开单时确实能按原访展要求进馆（余票可已为零，因为观众已买走）。
    paid_offers = _eligible_offers(conn, query, require_stock=False)
    if not any(row["record_id"] == pass_id for row in paid_offers):
        raise BusinessError("Paid pass does not satisfy the original visit request", 422, code="pass")
    paid_amount = paid["cost"]

    # 此后开的单按还能买到的票报价：只看 active 且有余票的票。
    available = _eligible_offers(conn, query, require_stock=True)
    if not available:
        raise BusinessError("No pass is currently available for this visit request", 422, code="availability")
    cheapest = min(available, key=lambda row: (row["cost"], row["record_id"]))
    floor_amount = cheapest["cost"]
    difference = paid_amount - floor_amount
    if difference <= 0:
        raise BusinessError("Paid pass is not more expensive than the cheapest available pass", 422, code="difference")

    conn.execute(
        'INSERT INTO guarantees ("record_id", "query_id", "fair_id", "pass_id", paid_amount, '
        "floor_amount, difference, cheapest_pass_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (record_id, query["record_id"], query["fair_id"], pass_id, paid_amount,
         floor_amount, difference, cheapest["record_id"]),
    )
    result = get(conn, record_id)
    result["cheapest_pass"] = {"pass": cheapest["record_id"], "cost": floor_amount}
    return result


def fund_row(conn):
    row = conn.execute("SELECT * FROM guarantee_fund WHERE fund_key=?", (FUND_KEY,)).fetchone()
    if row is None:
        return {"balance": 0, "revision": 0, "total_allowance": 0, "total_paid": 0}
    return dict(row)


def fund_status(conn, body, role):
    fund = fund_row(conn)
    pending = conn.execute(
        "SELECT COALESCE(SUM(difference),0) AS amount, COUNT(*) AS tickets FROM guarantees WHERE status='pending'"
    ).fetchone()
    return {
        "balance": fund["balance"],
        "revision": fund["revision"],
        "total_allowance": fund["total_allowance"],
        "total_paid": fund["total_paid"],
        "pending_amount": pending["amount"],
        "pending_tickets": pending["tickets"],
    }


def fund_allowance(conn, body, role):
    """登记收市赔款预算（同一行余额，可续拨）。"""
    amount = body.get("amount")
    if type(amount) is not int or not 0 <= amount <= 1_000_000:
        raise BusinessError("amount must be an integer in 0–1000000", 400, code="input")
    row = conn.execute("SELECT * FROM guarantee_fund WHERE fund_key=?", (FUND_KEY,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO guarantee_fund(fund_key, balance, total_allowance, total_paid) "
            "VALUES(?, ?, ?, 0)",
            (FUND_KEY, amount, amount),
        )
    else:
        conn.execute(
            "UPDATE guarantee_fund SET balance=balance+?, total_allowance=total_allowance+?, "
            "revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE fund_key=?",
            (amount, amount, FUND_KEY),
        )
    return fund_status(conn, {}, role)


def _choose_paid(pending, balance):
    """在预算内选定赔足的保价单。

    目标按优先级为：(1) 赔足单数最多；(2) 并列时优先照顾多付钱最多的人，即
    已赔差额的降序字典序最大；(3) 花掉的钱尽量多。每张单只允许赔足或待赔。
    返回 (待赔足的 record_id 集合, 赔款总额)。
    """
    # 差额从小到大，逐张累加即可得到预算内能赔足的最大单数 n。
    ascending = sorted(pending, key=lambda row: (row["difference"], row["record_id"]))
    spent, max_count = 0, 0
    for row in ascending:
        if spent + row["difference"] <= balance:
            spent += row["difference"]
            max_count += 1
        else:
            break
    if max_count == 0:
        return set(), 0
    # 固定单数 n，逐位选“当前最大且选完仍能补齐剩余名额”的差额；同额按
    # record_id 升序作确定性的次序，保证两次结算选出完全相同的一批单。
    descending = sorted(pending, key=lambda row: (-row["difference"], row["record_id"]))
    chosen, spent, remaining = [], 0, descending
    while len(chosen) < max_count:
        need = max_count - len(chosen) - 1
        for index, row in enumerate(remaining):
            rest = remaining[index + 1:]
            cheapest_n = sum(
                item["difference"]
                for item in sorted(rest, key=lambda candidate: (candidate["difference"], candidate["record_id"]))[:need]
            )
            if spent + row["difference"] + cheapest_n <= balance:
                chosen.append(row)
                spent += row["difference"]
                remaining = rest
                break
        else:  # pragma: no cover - 预算由最大单数保证可行
            raise RuntimeError("Settlement selection could not fill the chosen count")
    return {row["record_id"] for row in chosen}, spent


def settle(conn, body, role):
    """收市按同一笔余额一次性结算全部待赔单：选中的单赔足，其余保持待赔。"""
    fair_id = body.get("fair_id")
    if fair_id is not None and type(fair_id) is not str:
        raise BusinessError("fair_id has an invalid value for its filter", 400, code="input")

    fund = fund_row(conn)
    if fair_id is None:
        rows = conn.execute(
            "SELECT * FROM guarantees WHERE status='pending' ORDER BY difference, record_id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM guarantees WHERE status='pending' AND fair_id=? ORDER BY difference, record_id",
            (fair_id,),
        ).fetchall()
    pending = [dict(row) for row in rows]
    chosen_ids, spent = _choose_paid(pending, fund["balance"])
    paid, outstanding = [], []
    for row in pending:
        if row["record_id"] in chosen_ids:
            conn.execute(
                "UPDATE guarantees SET status='paid', paid_amount_settled=difference, "
                "revision=revision+1, settled_at=CURRENT_TIMESTAMP WHERE record_id=?",
                (row["record_id"],),
            )
            paid.append({"record_id": row["record_id"], "difference": row["difference"]})
        else:
            outstanding.append({"record_id": row["record_id"], "difference": row["difference"]})
    if spent:
        conn.execute(
            "UPDATE guarantee_fund SET balance=balance-?, total_paid=total_paid+?, "
            "revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE fund_key=?",
            (spent, spent, FUND_KEY),
        )
    after = fund_status(conn, {}, role)
    return {
        "paid": sorted(paid, key=lambda item: item["record_id"]),
        "outstanding": sorted(outstanding, key=lambda item: item["record_id"]),
        "settled_amount": spent,
        "balance": after["balance"],
        "fund_revision": after["revision"],
    }
