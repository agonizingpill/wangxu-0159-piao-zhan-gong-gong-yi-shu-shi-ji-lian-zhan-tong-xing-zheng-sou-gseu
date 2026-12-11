"""Load the example source records and replay the ordinary operator workflow."""
from hashlib import sha256
import json
from pathlib import Path

from domain.commands import OPERATIONS
from runtime.errors import BusinessError

SOURCE = Path(__file__).resolve().parents[1] / "fixtures" / "source-records.json"


def seed(conn):
    raw = SOURCE.read_bytes()
    checksum = sha256(raw).hexdigest()
    previous = conn.execute(
        "SELECT imported_rows FROM sample_imports WHERE fingerprint=?", (checksum,),
    ).fetchone()
    if previous:
        return {"imported_rows": previous[0], "fingerprint": checksum}
    source = json.loads(raw)
    for route, body in source:
        OPERATIONS[route][0](conn, body, "admin")
    conn.execute("INSERT INTO sample_imports(fingerprint,imported_rows) VALUES(?,?)", (checksum, len(source)))
    return {"imported_rows": len(source), "fingerprint": checksum}


def demo(conn):
    results = []
    for route, role, body in [('search-passes', 'viewer', {'record_id': 'Q1'}), ('withdraw-venue', 'admin', {'record_id': 'V2', 'expected': 1}), ('search-passes', 'viewer', {'record_id': 'Q1'})]:
        try:
            result = OPERATIONS[route][0](conn, body, role)
        except BusinessError as error:
            result = {"status": error.status, **error.payload()}
        results.append({"operation": route, "result": result})
    # 保价单回放：恢复 V2 后按 Q1 的访展要求开单，B2 实付 45 元，B1 同覆盖仅 35 元。
    conn.execute("UPDATE venues SET status='open',revision=revision+1 WHERE record_id='V2'")
    guarantee_flow = [
        ('issue-guarantee', 'operator', {'record_id': 'G1', 'query_id': 'Q1', 'pass_id': 'B2'}),
        ('fund-allowance', 'admin', {'amount': 10}),
        ('settle-guarantees', 'operator', {}),
        ('get-guarantee', 'viewer', {'record_id': 'G1'}),
    ]
    for route, role, body in guarantee_flow:
        try:
            result = OPERATIONS[route][0](conn, body, role)
        except BusinessError as error:
            result = {"status": error.status, **error.payload()}
        results.append({"operation": route, "result": result})
    return {"trace": results}
