"""保价单：开单冻结差额、售罄旧单照认、收市按同一笔余额结赔。"""
import threading
import time

from runtime.dispatch import invoke
from runtime.errors import BusinessError
from tests.support import ServiceCase, contains


def make_visit(database, venues="V1", record_id="QG", start=10, end=11, budget=2000):
    return invoke(
        "find-pass-request",
        {"record_id": record_id, "fair_id": "F1", "venues": venues, "day": 12,
         "start": start, "end": end, "budget": budget},
        "operator", database,
    )


def pass_body(record_id, venues, cost, stock=9):
    return {"record_id": record_id, "fair_id": "F1", "venues": venues,
            "cost": cost, "stock": stock, "status": "active"}


class GuaranteeIssueTests(ServiceCase):
    def setUp(self):
        super().setUp()
        # 题面：50 元的票排头，往下翻还有一张 30 元联票，同一小时也能进展点 V1。
        make_visit(self.database)
        invoke("register-pass", pass_body("P50", "V1", 50), "operator", self.database)
        invoke("register-pass", pass_body("P30", "V1,V2", 30), "operator", self.database)

    def test_issue_freezes_paid_floor_and_difference(self):
        result = invoke("issue-guarantee",
                        {"record_id": "G1", "query_id": "QG", "pass_id": "P50"},
                        "operator", self.database)
        contains(self, result, {
            "record_id": "G1", "query_id": "QG", "pass_id": "P50",
            "paid_amount": 50, "floor_amount": 30, "difference": 20,
            "cheapest_pass_id": "P30", "status": "pending",
            "paid_amount_settled": 0,
        })

    def test_cheapest_candidate_must_still_satisfy_the_visit(self):
        # 一张更便宜但不覆盖目标展点的票不能作为最低价依据。
        invoke("register-pass", pass_body("P10", "V3", 10), "operator", self.database)
        result = invoke("issue-guarantee",
                        {"record_id": "G1", "query_id": "QG", "pass_id": "P50"},
                        "operator", self.database)
        contains(self, result, {"floor_amount": 30, "cheapest_pass_id": "P30", "difference": 20})

    def test_paid_pass_must_cover_the_original_visit(self):
        # 一张存在但不覆盖目标展点的票不能作为实付票。
        invoke("register-pass", pass_body("P10", "V3", 10), "operator", self.database)
        with self.assertRaises(BusinessError) as rejected:
            invoke("issue-guarantee",
                   {"record_id": "GX", "query_id": "QG", "pass_id": "P10"},
                   "operator", self.database)
        self.assertEqual(rejected.exception.code, "pass")

    def test_no_cheaper_offer_rejects_the_guarantee(self):
        # 实付票本身就是可买最低价时，没有差额，不允许开单。
        with self.assertRaises(BusinessError) as rejected:
            invoke("issue-guarantee",
                   {"record_id": "G0", "query_id": "QG", "pass_id": "P30"},
                   "operator", self.database)
        self.assertEqual(rejected.exception.status, 422)
        self.assertEqual(rejected.exception.code, "difference")

    def test_issue_is_idempotent_under_one_record_id(self):
        first = invoke("issue-guarantee",
                       {"record_id": "G1", "query_id": "QG", "pass_id": "P50"},
                       "operator", self.database)
        second = invoke("issue-guarantee",
                        {"record_id": "G1", "query_id": "QG", "pass_id": "P50"},
                        "operator", self.database)
        self.assertEqual(first, second)
        with self.assertRaises(BusinessError) as rejected:
            invoke("issue-guarantee",
                   {"record_id": "G1", "query_id": "QG", "pass_id": "P30"},
                   "operator", self.database)
        self.assertEqual(rejected.exception.code, "duplicate")

    def test_request_key_retry_does_not_duplicate_or_repay(self):
        body = {"record_id": "G2", "query_id": "QG", "pass_id": "P50"}
        first = invoke("issue-guarantee", body, "operator", self.database, request_key="batch-7")
        retry = invoke("issue-guarantee", body, "operator", self.database, request_key="batch-7")
        self.assertEqual(first, retry)
        with self.assertRaises(BusinessError) as rejected:
            invoke("issue-guarantee",
                   {"record_id": "G2", "query_id": "QG", "pass_id": "P30"},
                   "operator", self.database, request_key="batch-7")
        self.assertEqual(rejected.exception.status, 409)
        listing = invoke("list-guarantees", {"limit": 100}, "viewer", self.database)
        self.assertEqual(len(listing["items"]), 1)

    def test_issue_requires_editor_role(self):
        with self.assertRaises(BusinessError) as rejected:
            invoke("issue-guarantee",
                   {"record_id": "G1", "query_id": "QG", "pass_id": "P50"},
                   "viewer", self.database)
        self.assertEqual(rejected.exception.status, 403)


class SoldOutTests(ServiceCase):
    def setUp(self):
        super().setUp()
        make_visit(self.database)
        invoke("register-pass", pass_body("P50", "V1", 50), "operator", self.database)
        invoke("register-pass", pass_body("P40", "V1", 40), "operator", self.database)
        invoke("register-pass", pass_body("P30", "V1,V2", 30), "operator", self.database)
        self.old = invoke("issue-guarantee",
                          {"record_id": "G-OLD", "query_id": "QG", "pass_id": "P50"},
                          "operator", self.database)

    def test_sold_out_keeps_old_guarantee_but_new_quotes_available_pass(self):
        contains(self, self.old, {"floor_amount": 30, "difference": 20})
        # 摊主登记便宜票售罄（fixture 中的 B1=35 元也一并登记，让最低价变为 40）。
        invoke("update-pass-stock",
               {"record_id": "P30", "expected": 1, "stock": 0, "status": "active"},
               "operator", self.database)
        invoke("update-pass-stock",
               {"record_id": "B1", "expected": 1, "stock": 0, "status": "active"},
               "operator", self.database)
        # 旧单照认签单时的差额。
        frozen = invoke("get-guarantee", {"record_id": "G-OLD"}, "viewer", self.database)
        contains(self, frozen, {"floor_amount": 30, "difference": 20, "outstanding_amount": 20})
        # 此后开的单按还能买到的票报价（最低价变为 40）。
        newer = invoke("issue-guarantee",
                       {"record_id": "G-NEW", "query_id": "QG", "pass_id": "P50"},
                       "operator", self.database)
        contains(self, newer, {"floor_amount": 40, "cheapest_pass_id": "P40", "difference": 10})

    def test_no_available_pass_blocks_new_guarantee(self):
        # 所有覆盖 V1 的票都登记售罄，新单无票可报价。
        for record_id, revision in (("B1", 1), ("B2", 1), ("P30", 1), ("P40", 1), ("P50", 1)):
            invoke("update-pass-stock",
                   {"record_id": record_id, "expected": revision, "stock": 0, "status": "active"},
                   "operator", self.database)
        with self.assertRaises(BusinessError) as rejected:
            invoke("issue-guarantee",
                   {"record_id": "G-BLOCKED", "query_id": "QG", "pass_id": "P50"},
                   "operator", self.database)
        self.assertEqual(rejected.exception.code, "availability")


class SettlementTests(ServiceCase):
    def setUp(self):
        super().setUp()
        make_visit(self.database)
        # 让题面中的 30 元票成为可买最低价：fixture 自带的 B1=35 元登记售罄。
        invoke("update-pass-stock",
               {"record_id": "B1", "expected": 1, "stock": 0, "status": "active"},
               "operator", self.database)
        invoke("register-pass", pass_body("P50", "V1", 50), "operator", self.database)
        invoke("register-pass", pass_body("P40A", "V1", 40), "operator", self.database)
        invoke("register-pass", pass_body("P40B", "V1,V2", 40), "operator", self.database)
        invoke("register-pass", pass_body("P30", "V1,V2", 30), "operator", self.database)
        # 一张差 20，两张各差 10。
        self.g1 = invoke("issue-guarantee",
                         {"record_id": "G1", "query_id": "QG", "pass_id": "P50"},
                         "operator", self.database)
        self.g2 = invoke("issue-guarantee",
                         {"record_id": "G2", "query_id": "QG", "pass_id": "P40A"},
                         "operator", self.database)
        self.g3 = invoke("issue-guarantee",
                         {"record_id": "G3", "query_id": "QG", "pass_id": "P40B"},
                         "operator", self.database)

    def test_close_prefers_more_people_then_largest_overpayment(self):
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        result = invoke("settle-guarantees", {}, "operator", self.database)
        # 最多人拿足：两张 10 元的单赔足（共两人），差 20 的单待赔，20 元用足。
        self.assertEqual(sorted(item["record_id"] for item in result["paid"]), ["G2", "G3"])
        self.assertEqual([item["record_id"] for item in result["outstanding"]], ["G1"])
        self.assertEqual(result["settled_amount"], 20)
        self.assertEqual(result["balance"], 0)
        for record_id in ("G2", "G3"):
            paid = invoke("get-guarantee", {"record_id": record_id}, "viewer", self.database)
            contains(self, paid, {"status": "paid", "paid_amount_settled": 10, "outstanding_amount": 0})
        waiting = invoke("get-guarantee", {"record_id": "G1"}, "viewer", self.database)
        contains(self, waiting, {"status": "pending", "paid_amount_settled": 0, "outstanding_amount": 20})

    def test_replenished_balance_pays_remaining_guarantee_in_full(self):
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        invoke("settle-guarantees", {}, "operator", self.database)
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        result = invoke("settle-guarantees", {}, "operator", self.database)
        self.assertEqual([item["record_id"] for item in result["paid"]], ["G1"])
        self.assertEqual(result["settled_amount"], 20)
        self.assertEqual(result["balance"], 0)

    def test_fund_conservation_holds_against_original_orders(self):
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        invoke("settle-guarantees", {}, "operator", self.database)
        fund = invoke("fund-status", {}, "viewer", self.database)
        settled = sum(
            invoke("get-guarantee", {"record_id": record_id}, "viewer", self.database)["paid_amount_settled"]
            for record_id in ("G1", "G2", "G3")
        )
        # 三张单实赔的钱和柜台余额合计仍是 20 元。
        self.assertEqual(settled + fund["balance"], 20)
        self.assertEqual(fund["total_paid"] + fund["balance"], fund["total_allowance"])

    def test_each_guarantee_is_either_fully_paid_or_left_pending(self):
        invoke("fund-allowance", {"amount": 15}, "admin", self.database)
        result = invoke("settle-guarantees", {}, "operator", self.database)
        # 预算不够任何两张，但够一张 10 元单：只赔足一张，其余原样待赔。
        self.assertEqual(len(result["paid"]), 1)
        self.assertEqual(result["paid"][0]["difference"], 10)
        self.assertEqual(result["settled_amount"], 10)
        for item in invoke("list-guarantees", {"limit": 100}, "viewer", self.database)["items"]:
            self.assertIn(item["status"], ("paid", "pending"))
            self.assertIn(item["paid_amount_settled"], (0, item["difference"]))

    def test_tie_break_favors_largest_difference_at_equal_headcount(self):
        # 预算 30：赔 G1(20)+一张 10 与赔两张 10 都是两人，优先照顾多付钱最多者。
        invoke("fund-allowance", {"amount": 30}, "admin", self.database)
        result = invoke("settle-guarantees", {}, "operator", self.database)
        paid_ids = sorted(item["record_id"] for item in result["paid"])
        self.assertIn("G1", paid_ids)
        self.assertEqual(len(paid_ids), 2)
        self.assertEqual(result["settled_amount"], 30)

    def test_concurrent_settlement_spends_the_balance_once(self):
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        outcomes, failures = [], []

        def settle():
            try:
                outcomes.append(invoke("settle-guarantees", {}, "operator", self.database))
            except BusinessError as error:  # pragma: no cover - 写锁应串行化而非报错
                failures.append(error)

        threads = [threading.Thread(target=settle) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        fund = invoke("fund-status", {}, "viewer", self.database)
        self.assertEqual(fund["total_paid"], 20)
        self.assertEqual(fund["balance"], 0)
        paid_rows = [
            item for item in invoke("list-guarantees", {"limit": 100}, "viewer", self.database)["items"]
            if item["status"] == "paid"
        ]
        self.assertEqual(sorted(row["record_id"] for row in paid_rows), ["G2", "G3"])

    def test_idempotent_settlement_retry_returns_same_payout(self):
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        first = invoke("settle-guarantees", {}, "operator", self.database, request_key="close-1")
        retry = invoke("settle-guarantees", {}, "operator", self.database, request_key="close-1")
        self.assertEqual(first, retry)
        fund = invoke("fund-status", {}, "viewer", self.database)
        self.assertEqual(fund["total_paid"], 20)

    def test_allowance_requires_admin(self):
        with self.assertRaises(BusinessError) as rejected:
            invoke("fund-allowance", {"amount": 20}, "operator", self.database)
        self.assertEqual(rejected.exception.status, 403)

    def test_settle_without_pending_or_budget_changes_nothing(self):
        before = invoke("fund-status", {}, "viewer", self.database)
        result = invoke("settle-guarantees", {}, "operator", self.database)
        self.assertEqual(result["paid"], [])
        self.assertEqual(result["settled_amount"], 0)
        self.assertEqual(len(result["outstanding"]), 3)
        # 没有拨款时基金行尚未建立，结算不应凭空扣款。
        self.assertEqual(invoke("fund-status", {}, "viewer", self.database), before)
        invoke("fund-allowance", {"amount": 5}, "admin", self.database)
        result = invoke("settle-guarantees", {}, "operator", self.database)
        self.assertEqual(result["settled_amount"], 0)
        fund = invoke("fund-status", {}, "viewer", self.database)
        self.assertEqual(fund["balance"], 5)
        self.assertEqual(fund["total_paid"], 0)
        for item in invoke("list-guarantees", {"limit": 100}, "viewer", self.database)["items"]:
            self.assertEqual(item["status"], "pending")

    def test_history_records_issue_and_settlement_snapshots(self):
        invoke("fund-allowance", {"amount": 20}, "admin", self.database)
        invoke("settle-guarantees", {}, "operator", self.database)
        history = invoke("history-guarantees", {"record_id": "G2"}, "operator", self.database)
        self.assertEqual([entry["revision"] for entry in history["history"]], [1, 2])
        contains(self, history["history"][1]["snapshot"], {"status": "paid", "paid_amount_settled": 10})
        with self.assertRaises(BusinessError) as rejected:
            invoke("history-guarantees", {"record_id": "G2"}, "viewer", self.database)
        self.assertEqual(rejected.exception.status, 403)


class GuaranteePerformanceTests(ServiceCase):
    def test_forty_orders_against_128_passes_meet_latency_budget(self):
        make_visit(self.database)
        # 128 款票在架（fixture 已含 B1、B2 两款，再补 126 款）。
        for index in range(126):
            invoke("register-pass",
                   pass_body(f"BP{index:03d}", "V1,V2", 30 + index),
                   "operator", self.database)
        listed = invoke("list-bundles", {"limit": 100}, "viewer", self.database)
        second = invoke("list-bundles", {"limit": 100, "after": listed["next"]}, "viewer", self.database)
        self.assertEqual(len(listed["items"]) + len(second["items"]), 128)
        invoke("register-pass", pass_body("P200", "V1", 200), "operator", self.database)
        invoke("issue-guarantee",
               {"record_id": "GW0", "query_id": "QG", "pass_id": "P200"},
               "operator", self.database)
        under_budget = 0
        for index in range(40):  # 接连开 40 张不同的单
            start = time.perf_counter()
            result = invoke("issue-guarantee",
                            {"record_id": f"GW{index + 1}", "query_id": "QG", "pass_id": "P200"},
                            "operator", self.database)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertEqual(result["difference"], 170)
            if elapsed_ms < 8.0:
                under_budget += 1
        # 开单接口至少 38 次在 8 毫秒内给出差额。
        self.assertGreaterEqual(under_budget, 38)
