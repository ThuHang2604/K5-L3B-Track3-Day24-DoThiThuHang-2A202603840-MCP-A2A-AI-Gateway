"""Multi-agent workflow Day 24: coordinator + specialist agents + verifier.

Luồng một case:

    coordinator (đọc lời khách, chọn tuyến) ──task_assigned──▶ order-agent
        ◀──handoff── order-agent (đơn có tồn tại không, trạng thái)
    coordinator ──▶ payment-agent / shipment-agent / refund-agent (theo tuyến)
    coordinator ──▶ policy-agent (luật nghiệp vụ của loại vấn đề)
    coordinator ghép output nháp ──▶ verifier (kiểm chéo, PASS hoặc hạ cấp)

Nguyên tắc:
- Mọi dữ liệu lấy qua ``gateway`` (MCP); lời khách chỉ dùng để chọn tuyến điều tra, không
  dùng làm sự thật (số tiền, số ngày trễ khách nói không được dùng để tính).
- Mỗi agent chỉ gọi tool trong miền của mình (``AGENT_TOOLS``).
- Chỉ trích dẫn ``evidence_ref`` thật sự hỗ trợ kết luận; ref nào được trích cũng đã có
  ``tool_result_consumed`` trong trace.
- Lỗi gateway không cứu được của evidence bắt buộc → ``GatewayError`` → CLI ghi fallback
  ``insufficient_evidence``. Evidence tuỳ chọn dùng ``try_call`` và chỉ hạ cấp kết luận.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

# --- quyền gọi tool của từng agent ------------------------------------------------------
AGENT_TOOLS: dict[str, frozenset[str]] = {
    "order-agent": frozenset({"get_order", "get_order_items", "get_seller", "get_product",
                              "get_customer"}),
    "payment-agent": frozenset({"get_payments"}),
    "shipment-agent": frozenset({"get_shipment"}),
    "refund-agent": frozenset({"get_refunds"}),
    "policy-agent": frozenset({"get_policy"}),
}

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MONEY_TOLERANCE = 0.01  # BRL: hai số tiền coi là bằng nhau nếu lệch không quá 1 centavo
ORDER_ID_RE = re.compile(r"\b[0-9a-f]{32}\b")

# Confidence theo mức chắc chắn của kết luận.
CONF_RULE = 0.92        # evidence đầy đủ, luật policy áp thẳng
CONF_CONFLICT = 0.85    # có xung đột nguồn, đã giải bằng policy data_sources
CONF_NEGATIVE = 0.85    # evidence nói ngược lời khách / không có vấn đề
CONF_INSUFFICIENT = 0.3  # thiếu evidence: không kết luận được
CONF_DOWNGRADED = 0.2   # verifier hạ cấp

# --- coordinator: đọc lời khách để chọn tuyến (không lấy số liệu từ lời khách) -----------
CLAIM_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("REFUND_STATUS", ("haven't received my refund", "where is the refund",
                       "refund has not", "still waiting for my refund")),
    ("UNAVAILABLE_CHARGED", ("out of stock", "unavailable")),
    ("CANCELED_CHARGED", ("canceled", "cancelled")),
    ("NOT_RECEIVED", ("never received", "did not receive", "didn't receive")),
    ("LATE_DELIVERY", ("late", "after the promised", "delayed")),
    ("DUPLICATE_CHARGE", ("charged twice", "same charge twice", "double charge",
                          "more than one charge", "several payments")),
    ("OVERCHARGE", ("charged more than", "does not match", "amount taken")),
    ("PAYMENT_GENERIC", ("payment", "paid", "charged")),
]


def classify_claim(message: str) -> str:
    text = message.lower()
    for claim, keywords in CLAIM_RULES:
        if any(keyword in text for keyword in keywords):
            return claim
    return "UNKNOWN"


def _ts(value: str | None) -> datetime | None:
    return datetime.strptime(value, TIME_FORMAT) if value else None


def _money(value: float) -> float:
    return round(value + 1e-9, 2)


# --- hạ tầng nhỏ cho một case: gọi tool theo quyền agent, ghi trace, giữ evidence --------
@dataclass
class CaseRun:
    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    received: dict[str, str] = field(default_factory=dict)  # evidence_ref -> tool
    cited: list[str] = field(default_factory=list)
    policy_rules: list[str] = field(default_factory=list)

    @property
    def cid(self) -> str:
        return self.case["case_id"]

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, **attributes: Any) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code,
                        attributes=attributes or None)

    def _consume(self, agent: str, tool: str, evidence: dict[str, Any]) -> dict[str, Any]:
        ref = evidence["evidence_ref"]
        self.received[ref] = tool
        found = evidence["data"].get("found", True) if isinstance(evidence["data"], dict) else True
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref],
                        attributes={"domain": evidence.get("domain"), "found": bool(found)})
        return evidence

    def _check_permission(self, agent: str, tool: str) -> None:
        if tool not in AGENT_TOOLS.get(agent, frozenset()):
            raise PermissionError(f"{agent} is not allowed to call {tool}")

    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        """Evidence bắt buộc: lỗi không cứu được thì raise GatewayError (CLI fallback)."""
        self._check_permission(agent, tool)
        evidence = await self.gateway.call(tool, case_id=self.cid, **args)
        return self._consume(agent, tool, evidence)

    async def try_fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any] | None:
        """Evidence tuỳ chọn: lỗi thì trả None để agent tự hạ cấp, không bỏ cả case."""
        self._check_permission(agent, tool)
        outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
        if not outcome.ok or outcome.evidence is None:
            self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                            target="coordinator", decision_code="TOOL_UNAVAILABLE",
                            tool_name=tool, attributes={"error_kind": str(outcome.error_kind)})
            return None
        return self._consume(agent, tool, outcome.evidence)

    def cite(self, *evidences: dict[str, Any] | None) -> None:
        for evidence in evidences:
            if evidence and evidence["evidence_ref"] not in self.cited:
                self.cited.append(evidence["evidence_ref"])


# --- specialist agents ---------------------------------------------------------------------
async def order_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign("order-agent", "LOOKUP_ORDER")
    order = await run.fetch("order-agent", "get_order", order_id=order_id)
    data = order["data"]
    if not data.get("found", True):
        run.handoff("order-agent", "ORDER_NOT_FOUND")
    else:
        run.handoff("order-agent", "ORDER_FOUND", order_status=data.get("order_status"))
    return order


async def items_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign("order-agent", "LOOKUP_ITEMS")
    items = await run.fetch("order-agent", "get_order_items", order_id=order_id)
    rows = items["data"].get("items", [])
    expected = _money(sum(i["price"] + i["freight_value"] for i in rows))
    run.handoff("order-agent", "ITEMS_FOUND" if rows else "NO_ITEMS",
                item_count=len(rows), expected_total_brl=expected)
    return items


async def payment_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign("payment-agent", "CHECK_PAYMENTS")
    payments = await run.fetch("payment-agent", "get_payments", order_id=order_id)
    captured = [p for p in payments["data"].get("payments", []) if p.get("status") == "captured"]
    run.handoff("payment-agent", "PAYMENTS_FOUND" if captured else "NO_CAPTURE",
                capture_count=len(captured),
                captured_total_brl=_money(sum(p["payment_value"] for p in captured)))
    return payments


async def refund_agent(run: CaseRun, order_id: str, *, required: bool) -> dict[str, Any] | None:
    run.assign("refund-agent", "CHECK_REFUNDS")
    if required:
        refunds: dict[str, Any] | None = await run.fetch("refund-agent", "get_refunds",
                                                         order_id=order_id)
    else:
        refunds = await run.try_fetch("refund-agent", "get_refunds", order_id=order_id)
    if refunds is None:
        return None
    rows = refunds["data"].get("refunds", [])
    run.handoff("refund-agent", "REFUNDS_FOUND" if rows else "NO_REFUND", refund_count=len(rows))
    return refunds


async def shipment_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign("shipment-agent", "CHECK_SHIPMENT")
    shipment = await run.fetch("shipment-agent", "get_shipment", order_id=order_id)
    data = shipment["data"]
    run.handoff("shipment-agent",
                "SHIPMENT_FOUND" if data.get("found", True) else "SHIPMENT_NOT_FOUND",
                status=data.get("status"))
    return shipment


async def policy_agent(run: CaseRun, topic: str, rule: str) -> dict[str, Any]:
    """Lấy policy của topic và xác nhận luật ``rule`` có trong đó."""
    run.assign("policy-agent", f"POLICY_{topic.upper()}")
    policy = await run.fetch("policy-agent", "get_policy", topic=topic)
    if rule in policy["data"]:
        run.policy_rules.append(f"{topic}.{rule}")
        run.trace.emit(case_id=run.cid, event_type="policy_decided", actor="policy-agent",
                       decision_code=f"{topic}.{rule}"[:80],
                       evidence_refs=[policy["evidence_ref"]])
        run.handoff("policy-agent", "RULE_FOUND", rule=rule)
    else:
        run.handoff("policy-agent", "RULE_MISSING", rule=rule)
    return policy


# --- ghép output ---------------------------------------------------------------------------
def _empty_entities() -> dict[str, list[str]]:
    return {"order_ids": [], "item_ids": [], "seller_ids": [], "payment_references": [],
            "shipment_ids": []}


def _output(run: CaseRun, *, issue: str, status: str, confidence: float,
            entities: dict[str, list[str]], causes: list[str],
            parties: list[tuple[str, str | None]], lines: list[tuple[str, float, str | None]],
            actions: list[str], conflicts: list[dict[str, Any]] | None = None
            ) -> dict[str, Any]:
    refund_lines = [{"reason_code": code, "amount_brl": _money(amount), "entity_id": entity}
                    for code, amount, entity in lines]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": run.cid,
        "assessment": {"primary_issue": issue, "case_status": status,
                       "confidence": round(confidence, 2)},
        "affected_entities": {key: list(dict.fromkeys(value)) for key, value in entities.items()},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": code, "rank": rank}
                              for rank, code in enumerate(causes[:5], start=1)],
            "responsible_parties": [{"party_type": kind, "party_id": pid}
                                    for kind, pid in parties],
        },
        "evidence_refs": list(run.cited),
        "data_conflicts": conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in refund_lines)),
            "refund_lines": refund_lines,
        },
        "resolution_actions": list(dict.fromkeys(actions)),
    }


def _insufficient(run: CaseRun, cause: str, entities: dict[str, list[str]] | None = None
                  ) -> dict[str, Any]:
    return _output(run, issue="insufficient_evidence", status="needs_investigation",
                   confidence=CONF_INSUFFICIENT, entities=entities or _empty_entities(),
                   causes=[cause], parties=[("unknown", None)], lines=[],
                   actions=["ESCALATE_TO_MANUAL_REVIEW"])


def _unsupported(run: CaseRun, cause: str, entities: dict[str, list[str]]) -> dict[str, Any]:
    return _output(run, issue="unsupported_claim", status="no_action", confidence=CONF_NEGATIVE,
                   entities=entities, causes=[cause], parties=[], lines=[],
                   actions=["INFORM_CUSTOMER_WITH_EVIDENCE"])


# --- các tuyến điều tra (coordinator gọi) ----------------------------------------------------
async def investigate_refund(run: CaseRun, order: dict[str, Any], refunds: dict[str, Any],
                             order_id: str) -> dict[str, Any]:
    """Đã có refund cho đơn: pending (trong hạn SLA) hay failed (cổng thanh toán lỗi)."""
    rows = sorted(refunds["data"].get("refunds", []), key=lambda r: r.get("requested_at") or "")
    refund = rows[-1]
    entities = _empty_entities()
    entities["order_ids"] = [order_id]
    if refund.get("payment_reference"):
        entities["payment_references"] = [refund["payment_reference"]]
    status = refund.get("status")
    if status == "failed":
        policy = await policy_agent(run, "refund_sla", "failed_refund")
        run.cite(refunds, policy)
        reason = str(refund.get("failure_reason") or "unknown").upper()
        return _output(run, issue="refund_failed", status="action_required", confidence=CONF_RULE,
                       entities=entities, causes=["REFUND_FAILED_AT_PAYMENT_PROVIDER",
                                                  f"REFUND_FAILURE_{reason}"],
                       parties=[("payment_provider", None)],
                       lines=[("REFUND_REISSUE", refund["amount"], refund["refund_id"])],
                       actions=["REISSUE_REFUND"])
    if status == "pending":
        policy = await policy_agent(run, "refund_sla", "pending_within_sla")
        run.cite(refunds, policy)
        received = datetime.fromisoformat(run.case["received_at"].replace("Z", "+00:00"))
        expected_by = _ts(refund.get("expected_by"))
        overdue = bool(expected_by and received.replace(tzinfo=None) > expected_by)
        if overdue:  # quá hạn SLA: vẫn chưa hoàn, cần đẩy xử lý, không tạo refund mới
            return _output(run, issue="refund_pending", status="action_required",
                           confidence=CONF_CONFLICT, entities=entities,
                           causes=["REFUND_PENDING_PAST_SLA"], parties=[("platform", None)],
                           lines=[], actions=["ESCALATE_OVERDUE_REFUND"])
        return _output(run, issue="refund_pending", status="no_action", confidence=CONF_RULE,
                       entities=entities, causes=["REFUND_PENDING_WITHIN_SLA"],
                       parties=[("platform", None)], lines=[],
                       actions=["INFORM_CUSTOMER_REFUND_ETA"])
    # Refund đã hoàn tất (hoặc trạng thái khác): lời khách "chưa nhận refund" không có cơ sở.
    run.cite(refunds)
    return _unsupported(run, "REFUND_ALREADY_COMPLETED", entities)


async def investigate_unpaid_order(run: CaseRun, order: dict[str, Any], order_id: str
                                   ) -> dict[str, Any]:
    """Đơn bị huỷ / hết hàng: tiền đã capture thì hoàn toàn bộ (policy refund)."""
    order_status = order["data"].get("order_status")
    refunds = await refund_agent(run, order_id, required=False)
    if refunds and refunds["data"].get("refunds"):  # đã có refund: chuyển sang tuyến refund
        return await investigate_refund(run, order, refunds, order_id)
    payments = await payment_agent(run, order_id)
    captured = [p for p in payments["data"].get("payments", []) if p.get("status") == "captured"]
    entities = _empty_entities()
    entities["order_ids"] = [order_id]
    entities["payment_references"] = [p["payment_reference"] for p in captured]
    items = None
    if order_status == "unavailable":
        items = await items_agent(run, order_id)
        rows = items["data"].get("items", [])
        entities["item_ids"] = [i["item_id"] for i in rows]
        entities["seller_ids"] = [i["seller_id"] for i in rows]
    total = _money(sum(p["payment_value"] for p in captured))
    if total <= 0:
        run.cite(order, payments)
        return _unsupported(run, "NO_CAPTURED_PAYMENT", entities)
    policy = await policy_agent(run, "refund", "canceled_or_unavailable_after_payment")
    run.cite(order, items, payments, policy)
    if order_status == "unavailable":
        sellers = list(dict.fromkeys(entities["seller_ids"]))
        parties = [("seller", s) for s in sellers] or [("platform", None)]
        return _output(run, issue="unavailable_order_paid", status="action_required",
                       confidence=CONF_RULE, entities=entities,
                       causes=["ITEM_UNAVAILABLE_AFTER_CAPTURE"], parties=parties,
                       lines=[("UNAVAILABLE_ORDER_FULL_REFUND", total, order_id)],
                       actions=["REFUND_FULL_CAPTURED_AMOUNT"])
    return _output(run, issue="canceled_order_paid", status="action_required",
                   confidence=CONF_RULE, entities=entities,
                   causes=["ORDER_CANCELED_AFTER_CAPTURE"], parties=[("platform", None)],
                   lines=[("CANCELED_ORDER_FULL_REFUND", total, order_id)],
                   actions=["REFUND_FULL_CAPTURED_AMOUNT"])


async def investigate_payments(run: CaseRun, order: dict[str, Any], order_id: str
                               ) -> dict[str, Any]:
    """Nhiều lần trừ tiền: trùng capture, thu thừa, hay trả nhiều phần hợp lệ."""
    payments = await payment_agent(run, order_id)
    items = await items_agent(run, order_id)
    captured = sorted((p for p in payments["data"].get("payments", [])
                       if p.get("status") == "captured"),
                      key=lambda p: p.get("payment_sequential", 0))
    rows = items["data"].get("items", [])
    expected = _money(sum(i["price"] + i["freight_value"] for i in rows))
    paid = _money(sum(p["payment_value"] for p in captured))
    entities = _empty_entities()
    entities["order_ids"] = [order_id]
    entities["payment_references"] = [p["payment_reference"] for p in captured]

    # 1. Trùng capture: cùng authorization_id và cùng số tiền → lần sau là bản trùng.
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in captured:
        key = (p.get("authorization_id", ""), _money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        else:
            seen[key] = p
    if duplicates:
        policy = await policy_agent(run, "payments", "duplicate_capture")
        run.cite(payments, policy)
        return _output(run, issue="duplicate_charge", status="action_required",
                       confidence=CONF_RULE, entities=entities,
                       causes=["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"],
                       parties=[("payment_provider", None)],
                       lines=[("DUPLICATE_CAPTURE_REFUND", p["payment_value"],
                               p["payment_reference"]) for p in duplicates],
                       actions=["REFUND_DUPLICATE_CAPTURE"])

    if not rows:  # không có item để so: không kết luận được về số tiền
        run.cite(payments, items)
        return _insufficient(run, "NO_ITEMS_TO_COMPARE", entities)

    # 2. Thu thừa: tổng capture > tiền hàng + phí ship → hoàn phần chênh.
    if paid > expected + MONEY_TOLERANCE:
        policy = await policy_agent(run, "payments", "overcharge")
        run.cite(payments, items, policy)
        target = captured[-1]["payment_reference"] if captured else order_id
        return _output(run, issue="payment_mismatch", status="action_required",
                       confidence=CONF_RULE, entities=entities,
                       causes=["CAPTURED_TOTAL_ABOVE_ORDER_TOTAL"], parties=[("platform", None)],
                       lines=[("OVERCHARGE_DIFFERENCE", paid - expected, target)],
                       actions=["REFUND_OVERCHARGE_DIFFERENCE"])

    # 3. Nhiều capture, tổng bằng tiền hàng + ship → trả nhiều phần hợp lệ.
    if len(captured) > 1 and abs(paid - expected) <= MONEY_TOLERANCE:
        policy = await policy_agent(run, "payments", "split_payment")
        run.cite(payments, items, policy)
        return _output(run, issue="valid_split_payment", status="no_action",
                       confidence=CONF_NEGATIVE, entities=entities,
                       causes=["SPLIT_PAYMENT_SUM_MATCHES_ORDER_TOTAL"], parties=[], lines=[],
                       actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"])

    # 4. Một capture đúng bằng tổng (hoặc trả thiếu): lời khách không có cơ sở.
    policy = await policy_agent(run, "payments", "split_payment")
    run.cite(payments, items, policy)
    return _unsupported(run, "CAPTURED_TOTAL_MATCHES_ORDER_TOTAL", entities)


async def investigate_delivery(run: CaseRun, order: dict[str, Any], order_id: str,
                               claim: str) -> dict[str, Any]:
    """Giao trễ / không nhận được hàng: so ngày giao với ngày hẹn, xét lỗi seller hay vận chuyển."""
    shipment = await shipment_agent(run, order_id)
    items = await items_agent(run, order_id)
    ship = shipment["data"]
    odata = order["data"]
    rows = items["data"].get("items", [])
    entities = _empty_entities()
    entities["order_ids"] = [order_id]
    entities["item_ids"] = [i["item_id"] for i in rows]
    entities["seller_ids"] = [i["seller_id"] for i in rows]
    if not ship.get("found", True):
        run.cite(order, shipment)
        return _insufficient(run, "SHIPMENT_NOT_FOUND", entities)
    entities["shipment_ids"] = [ship["shipment_id"]]

    # Xung đột nguồn: ngày giao trong order record khác tracking của hãng vận chuyển.
    conflicts: list[dict[str, Any]] = []
    sources_policy = None
    order_delivered = odata.get("order_delivered_customer_date")
    delivered = ship.get("delivered_at")
    if order_delivered and delivered and order_delivered != delivered:
        sources_policy = await policy_agent(run, "data_sources", "delivery_date")
        authoritative = "shipment" in str(sources_policy["data"].get("delivery_date", "")).lower()
        if not authoritative:  # policy không chỉ rõ nguồn: không tự chọn
            run.cite(order, shipment, sources_policy)
            conflicts.append({"field": "delivery_date", "sources": ["order", "shipment"],
                              "selected_source": None, "resolution_code": "UNRESOLVED"})
            out = _insufficient(run, "UNRESOLVED_DELIVERY_DATE_CONFLICT", entities)
            out["data_conflicts"] = conflicts
            return out
        conflicts.append({"field": "delivery_date", "sources": ["order", "shipment"],
                          "selected_source": "shipment",
                          "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"})
    handed_order = odata.get("order_delivered_carrier_date")
    handed = ship.get("handed_to_carrier_at")
    if handed_order and handed and handed_order != handed:
        conflicts.append({"field": "handed_to_carrier_at", "sources": ["order", "shipment"],
                          "selected_source": "shipment",
                          "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"})

    delivered_at = _ts(delivered)
    estimated = _ts(ship.get("estimated_delivery_date")
                    or odata.get("order_estimated_delivery_date"))
    if delivered_at is None or estimated is None:
        run.cite(order, shipment)
        return _insufficient(run, "DELIVERY_NOT_CONFIRMED", entities)

    late = delivered_at.date() > estimated.date()  # ngày lịch, không so giờ
    policy = await policy_agent(run, "late_delivery", "responsibility")
    if not late:
        run.cite(order, shipment, policy, sources_policy)
        cause = "DELIVERED_PER_CARRIER_TRACKING" if claim == "NOT_RECEIVED" else \
            "DELIVERED_ON_OR_BEFORE_ESTIMATE"
        out = _unsupported(run, cause, entities)
        out["data_conflicts"] = conflicts
        if conflicts:
            out["assessment"]["confidence"] = CONF_CONFLICT
        return out
    if claim == "NOT_RECEIVED":  # có giao (dù trễ): "không nhận được" mâu thuẫn evidence
        run.cite(order, shipment, policy, sources_policy)
        out = _unsupported(run, "DELIVERED_PER_CARRIER_TRACKING", entities)
        out["data_conflicts"] = conflicts
        return out

    # Đã trễ: seller bàn giao sau shipping_limit_date muộn nhất (so cả ngày và giờ) → lỗi seller.
    limits = [t for t in (_ts(i.get("shipping_limit_date")) for i in rows) if t]
    limit = max(limits) if limits else _ts(ship.get("shipping_limit_date"))
    handed_at = _ts(handed)
    if limit is None or handed_at is None:
        run.cite(order, shipment, items)
        return _insufficient(run, "HANDOFF_TIME_UNKNOWN", entities)
    freight = _money(sum(i["freight_value"] for i in rows))
    run.cite(order, items, shipment, policy, sources_policy)
    confidence = CONF_CONFLICT if conflicts else CONF_RULE
    if handed_at > limit:
        sellers = list(dict.fromkeys(entities["seller_ids"]))
        return _output(run, issue="late_delivery_seller", status="action_required",
                       confidence=confidence, entities=entities,
                       causes=["SELLER_HANDED_TO_CARRIER_AFTER_SHIPPING_LIMIT"],
                       parties=[("seller", s) for s in sellers] or [("seller", None)],
                       lines=[("LATE_DELIVERY_FREIGHT_REFUND", freight, order_id)],
                       actions=["REFUND_FREIGHT"], conflicts=conflicts)
    return _output(run, issue="late_delivery_logistics", status="action_required",
                   confidence=confidence, entities=entities,
                   causes=["CARRIER_DELIVERED_AFTER_ESTIMATE"],
                   parties=[("logistics_provider", ship.get("carrier_id"))],
                   lines=[("LATE_DELIVERY_FREIGHT_REFUND", freight, order_id)],
                   actions=["REFUND_FREIGHT"], conflicts=conflicts)


# --- verifier: không gọi tool, chỉ kiểm chéo output nháp ---------------------------------------
def verify_output(run: CaseRun, output: dict[str, Any], order_id: str | None) -> list[str]:
    problems: list[str] = []
    assessment = output["assessment"]
    money = output["financial_resolution"]
    lines_total = _money(sum(line["amount_brl"] for line in money["refund_lines"]))
    if abs(lines_total - money["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_LINES_TOTAL_MISMATCH")
    if any(line["amount_brl"] < 0 for line in money["refund_lines"]):
        problems.append("NEGATIVE_REFUND_LINE")
    status = assessment["case_status"]
    if status == "no_action" and money["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if any(ref not in run.received for ref in output["evidence_refs"]):
        problems.append("REF_NOT_RECEIVED_IN_CASE")
    if assessment["primary_issue"] != "insufficient_evidence" and not output["evidence_refs"]:
        problems.append("CONCLUSION_WITHOUT_EVIDENCE")
    if order_id and any(o != order_id for o in output["affected_entities"]["order_ids"]):
        problems.append("ENTITY_OUTSIDE_CASE")
    if assessment["primary_issue"] == "insufficient_evidence" and (
            money["recommended_refund_brl"] > 0 or assessment["confidence"] > 0.5):
        problems.append("INSUFFICIENT_WITH_REFUND_OR_HIGH_CONFIDENCE")
    if not 0 <= assessment["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    sellers = set(output["affected_entities"]["seller_ids"])
    for party in output["root_cause_analysis"]["responsible_parties"]:
        if party["party_type"] == "seller" and party["party_id"] not in sellers:
            problems.append("SELLER_NOT_IN_ENTITIES")
    if money["recommended_refund_brl"] > 0 and not run.policy_rules:
        problems.append("REFUND_WITHOUT_POLICY")
    return problems


def downgrade(run: CaseRun, output: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Kiểm không qua thì hạ cấp, không 'sửa cho đẹp': giữ ref thật, bỏ tiền hoàn."""
    run.cited = [ref for ref in output["evidence_refs"] if ref in run.received]
    out = _insufficient(run, "VERIFIER_" + problems[0], output["affected_entities"])
    out["assessment"]["confidence"] = CONF_DOWNGRADED
    out["data_conflicts"] = output["data_conflicts"]
    return out


# --- coordinator ---------------------------------------------------------------------------------
async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    run = CaseRun(case, gateway, trace)
    claim = classify_claim(case.get("customer_message", ""))
    order_ids = list(case.get("referenced_order_ids") or [])
    if not order_ids:  # chỉ dùng id lấy từ lời khách khi input không có referenced_order_ids
        order_ids = ORDER_ID_RE.findall(case.get("customer_message", ""))[:1]
    order_id = order_ids[0] if order_ids else None
    trace.emit(case_id=run.cid, event_type="policy_decided", actor="coordinator",
               decision_code=f"ROUTE_{claim}", attributes={"order_ids": len(order_ids)})

    if order_id is None:
        output = _insufficient(run, "NO_ORDER_REFERENCED")
    else:
        order = await order_agent(run, order_id)
        status = order["data"].get("order_status")
        if not order["data"].get("found", True):
            run.cite(order)  # bằng chứng của sự vắng mặt
            output = _insufficient(run, "ORDER_NOT_FOUND")
        elif claim == "REFUND_STATUS":
            refunds = await refund_agent(run, order_id, required=True)
            if refunds and refunds["data"].get("refunds"):
                output = await investigate_refund(run, order, refunds, order_id)
            elif status in ("canceled", "unavailable"):
                output = await investigate_unpaid_order(run, order, order_id)
            else:
                run.cite(order, refunds)
                output = _unsupported(run, "NO_REFUND_REQUESTED_ORDER_ACTIVE",
                                      {**_empty_entities(), "order_ids": [order_id]})
        elif status in ("canceled", "unavailable"):
            # Trạng thái đơn quyết định tuyến, không phải lời khách.
            output = await investigate_unpaid_order(run, order, order_id)
        elif claim in ("LATE_DELIVERY", "NOT_RECEIVED"):
            output = await investigate_delivery(run, order, order_id, claim)
        elif claim in ("CANCELED_CHARGED", "UNAVAILABLE_CHARGED"):
            run.cite(order)  # khách nói huỷ / hết hàng nhưng đơn không ở trạng thái đó
            output = _unsupported(run, f"ORDER_STATUS_{str(status).upper()}",
                                  {**_empty_entities(), "order_ids": [order_id]})
        else:  # DUPLICATE_CHARGE, OVERCHARGE, PAYMENT_GENERIC, UNKNOWN
            output = await investigate_payments(run, order, order_id)

    run.assign("verifier", "VERIFY_OUTPUT")
    problems = verify_output(run, output, order_id)
    if problems:
        output = downgrade(run, output, problems)
    trace.emit(case_id=run.cid, event_type="verification_completed", actor="verifier",
               decision_code="PASS" if not problems else f"DOWNGRADED_{problems[0]}"[:80],
               evidence_refs=output["evidence_refs"][:20] or None,
               attributes={"primary_issue": output["assessment"]["primary_issue"],
                           "checks_failed": len(problems)})
    run.handoff("verifier", "VERIFIED" if not problems else "DOWNGRADED")
    return output
