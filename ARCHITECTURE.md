# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case()` trong `src/student_agent/workflow.py`: một coordinator, năm agent
chuyên trách (order/item, payment, shipment, refund, policy) và một verifier. Toàn bộ là luật
(rule-based), không dùng LLM, nên kết quả tất định với cùng dữ liệu.

## 1. System overview

```text
inputs/<case_id>.json
      │  (CLI ghi case_received)
      ▼
Coordinator ── classify_claim(customer_message) → tuyến: REFUND_STATUS | CANCELED_CHARGED |
      │        UNAVAILABLE_CHARGED | LATE_DELIVERY | NOT_RECEIVED | DUPLICATE_CHARGE |
      │        OVERCHARGE | PAYMENT_GENERIC | UNKNOWN   (trace: policy_decided ROUTE_*)
      │
      ├─task_assigned─▶ order-agent ── get_order ──▶ found=false? → insufficient_evidence
      │                      ◀─handoff ORDER_FOUND (order_status)
      │
      │  Chọn tuyến theo EVIDENCE trước, lời khách sau:
      │   • tuyến REFUND_STATUS          → refund-agent (get_refunds) → pending / failed
      │   • order_status canceled/unavailable → refund-agent (guard) → payment-agent
      │                                         (+ order-agent get_order_items nếu unavailable)
      │   • LATE_DELIVERY / NOT_RECEIVED → shipment-agent (get_shipment) + order-agent (items)
      │   • các tuyến thanh toán         → payment-agent (get_payments) + order-agent (items)
      │
      ├─task_assigned─▶ policy-agent ── get_policy(topic) → policy_decided <topic>.<rule>
      │
      ▼
Output nháp ──task_assigned─▶ Verifier (không gọi tool) ── PASS | DOWNGRADED_<lý do>
      │                                 (trace: verification_completed)
      ▼
outputs/<case_id>.json, traces/trace.jsonl  (CLI ghi case_finalized)
```

Mọi lời gọi tool đi qua `ResilientGateway` (idempotency, retry, timeout) tới MCP Evidence
Gateway. Lời khách chỉ dùng để **chọn tuyến điều tra**; số tiền hay số ngày trễ khách nói không
bao giờ được dùng để tính.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input), handoff của các agent | Phân loại lời khách bằng từ khoá, lấy `order_id` từ `referenced_order_ids`, chọn tuyến theo `order_status`, ghép output nháp, giao cho verifier. **Không gọi tool.** | `task_assigned` cho từng agent; `policy_decided ROUTE_<claim>` |
| Order/item | `order_id` | `get_order` (đơn có tồn tại không, trạng thái, ngày giao trong order record); `get_order_items` (item, seller, `shipping_limit_date`, giá + phí ship). Được phép thêm `get_seller`, `get_product`, `get_customer` nhưng hiện không cần. | `ORDER_FOUND` / `ORDER_NOT_FOUND`; `ITEMS_FOUND` / `NO_ITEMS` kèm `expected_total_brl` |
| Payment | `order_id` | `get_payments`: các lần capture, tổng đã trả | `PAYMENTS_FOUND` / `NO_CAPTURE` kèm `capture_count`, `captured_total_brl` |
| Shipment | `order_id` | `get_shipment`: `handed_to_carrier_at`, `estimated_delivery_date`, `delivered_at`, `carrier_id` | `SHIPMENT_FOUND` / `SHIPMENT_NOT_FOUND` |
| Refund | `order_id` | `get_refunds`: trạng thái, `expected_by`, `failure_reason` | `REFUNDS_FOUND` / `NO_REFUND` |
| Policy | `topic`, tên luật cần áp | `get_policy(topic)`; xác nhận luật có trong policy rồi mới cho phép kết luận có tiền hoàn | `policy_decided <topic>.<rule>` + `RULE_FOUND` / `RULE_MISSING` |
| Verifier | output nháp + tập ref đã nhận trong case | Kiểm các invariant ở mục 6. **Không gọi tool.** | `verification_completed PASS` hoặc `DOWNGRADED_<lý do>` |

Quyền gọi tool được khoá bằng bảng `AGENT_TOOLS` trong `workflow.py`: `CaseRun.fetch()` và
`CaseRun.try_fetch()` raise `PermissionError` nếu một agent gọi tool ngoài miền của mình.
Coordinator và verifier không có mục trong bảng nên không gọi được tool nào.

## 3. Giao tiếp giữa các agent

- **Envelope**: mỗi agent là một hàm `async` nhận `CaseRun` (giữ `case_id`, gateway, trace, tập ref
  đã nhận, danh sách ref được trích) và `order_id`; trả về evidence envelope nguyên vẹn
  (`evidence_ref`, `domain`, `data`). Coordinator đọc `data` để suy luận.
- **Correlation**: mọi lời gọi tool và mọi trace event đều mang `case_id` của case đang xử lý;
  idempotency key của gateway gồm `(case_id, tool, args)` nên không có evidence nào dùng chéo
  case. CLI gọi `gateway.forget_case(case_id)` sau mỗi case.
- **Điều kiện handoff**: agent luôn trả `handoff` về coordinator sau khi đọc xong evidence, với
  `decision_code` mô tả điều quan sát được (`ORDER_NOT_FOUND`, `NO_CAPTURE`, `RULE_MISSING`, ...).
  Một tool tuỳ chọn lỗi thì agent ghi `handoff TOOL_UNAVAILABLE` (kèm `error_kind`) thay vì im lặng.
- **Timeout và vòng lặp**: timeout mỗi lời gọi là 60 s (`RetryPolicy.call_timeout`), tối đa
  3 lần thử. Luồng là một cây quyết định tuần tự, không có vòng lặp: mỗi case gọi mỗi
  `(tool, args)` nhiều nhất một lần (tối đa 7 lời gọi/case).
- Trace chỉ chứa sự kiện và decision code quan sát được; không ghi prompt, lời khách hay dữ liệu
  cá nhân.

## 4. Evidence lifecycle

1. `mcp_gateway.py` kiểm envelope theo `mcp-evidence-response-v1` trước khi trả cho agent.
2. `CaseRun._consume()` lưu `evidence_ref → tool` vào `run.received` và emit
   `tool_result_consumed` (actor = agent, `tool_name`, `evidence_refs`, `attributes.found`).
3. Khi một nhánh kết luận, nó gọi `run.cite(...)` **chỉ với các evidence hỗ trợ kết luận đó**
   (ví dụ `duplicate_charge` trích `get_payments` + policy `payments`; evidence `get_order_items`
   đã đọc nhưng không cần cho kết luận thì không trích).
4. `found=false` là bằng chứng của sự vắng mặt: case đơn không tồn tại trích đúng ref của
   `get_order` đó và kết luận `insufficient_evidence`.
5. Verifier kiểm mọi ref trong output đều nằm trong `run.received` của chính case này. `run`
   được tạo mới cho mỗi case nên evidence không bao giờ được tái sử dụng giữa các case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không dùng LLM trong bài này; nếu thêm sẽ đi qua `llm_gateway.py` với failover + circuit breaker | Rule fallback (chính bộ luật `classify_claim`) | Không trace prompt |
| Source conflict | Không retry: đây là lỗi dữ liệu, không phải lỗi tạm thời | Hỏi `get_policy("data_sources")`; policy chỉ rõ nguồn được tin (carrier tracking) thì dùng nguồn đó và ghi `data_conflicts`; policy không chỉ rõ thì không tự chọn, ra `insufficient_evidence` với `selected_source=null` | `policy_decided data_sources.delivery_date`; `data_conflicts[].resolution_code = CARRIER_TRACKING_AUTHORITATIVE` hoặc `UNRESOLVED` |
| Invalid specialist result | Không | Verifier hạ cấp output về `insufficient_evidence` / `needs_investigation`, confidence 0,2, bỏ tiền hoàn, chỉ giữ ref thật | `verification_completed DOWNGRADED_<lý do>` |
| Tool tuỳ chọn lỗi (guard `get_refunds` ở tuyến đơn huỷ) | Có, qua gateway | `try_call` trả `None`, tuyến tiếp tục bằng `get_payments` | `handoff TOOL_UNAVAILABLE` |

Evidence **bắt buộc** (order, payments, items, shipment, refunds ở tuyến refund, policy) dùng
`gateway.call`: thiếu thì cả case thành fallback của CLI, không đoán. Chỉ guard `get_refunds` ở tuyến
đơn huỷ/hết hàng dùng `try_call` vì thiếu nó vẫn kết luận được từ payments.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

`verify_output()` kiểm trước khi chốt; vi phạm bất kỳ mục nào thì hạ cấp (không "sửa cho đẹp"):

| Invariant | Mã khi vi phạm |
| --- | --- |
| Tổng `refund_lines[].amount_brl` = `recommended_refund_brl` (làm tròn 2 chữ số) | `REFUND_LINES_TOTAL_MISMATCH` |
| Không có dòng hoàn tiền âm | `NEGATIVE_REFUND_LINE` |
| `no_action` thì không hoàn tiền | `NO_ACTION_WITH_REFUND` |
| `action_required` thì có ít nhất một `resolution_action` | `ACTION_REQUIRED_WITHOUT_ACTION` |
| Mọi ref trong output là ref nhận được trong case này | `REF_NOT_RECEIVED_IN_CASE` |
| Kết luận khác `insufficient_evidence` phải có evidence | `CONCLUSION_WITHOUT_EVIDENCE` |
| `affected_entities.order_ids` chỉ gồm order của case | `ENTITY_OUTSIDE_CASE` |
| `insufficient_evidence` thì không hoàn tiền và confidence ≤ 0,5 | `INSUFFICIENT_WITH_REFUND_OR_HIGH_CONFIDENCE` |
| `confidence` ∈ [0, 1] | `CONFIDENCE_OUT_OF_RANGE` |
| Seller bị quy trách nhiệm phải nằm trong `affected_entities.seller_ids` | `SELLER_NOT_IN_ENTITIES` |
| Có tiền hoàn thì phải có ít nhất một luật policy đã được xác nhận | `REFUND_WITHOUT_POLICY` |

Ngoài ra `day24 run` kiểm output theo `l3a-output-v2` và trace theo `trace-event-v1`.

**Mức confidence**: 0,92 khi evidence đầy đủ và luật policy áp thẳng; 0,85 khi có xung đột nguồn
đã giải bằng policy hoặc khi kết luận là "không có vấn đề" (`unsupported_claim`,
`valid_split_payment`); 0,3 cho `insufficient_evidence`; 0,2 khi verifier hạ cấp.

**Luật nghiệp vụ chính** (đều xác nhận qua `get_policy`):

- `duplicate_charge`: hai capture cùng `authorization_id` và cùng số tiền → hoàn bản capture sau,
  `entity_id` = `payment_reference` của bản trùng. Kiểm trước thu thừa.
- `payment_mismatch`: tổng capture > tiền hàng + phí ship + 0,01 → hoàn phần chênh.
- `valid_split_payment`: ≥ 2 capture và tổng bằng tiền hàng + phí ship (lệch ≤ 0,01).
- `canceled_order_paid` / `unavailable_order_paid`: theo `order_status`; hoàn toàn bộ tiền đã
  capture, `entity_id` = `order_id` (policy `refund_line_entity`).
- Giao trễ: so **ngày lịch** của `delivered_at` (shipment) với `estimated_delivery_date`; nếu trễ,
  so **cả ngày và giờ** `handed_to_carrier_at` với `shipping_limit_date` muộn nhất của item: sau
  mốc đó là seller, ngược lại là hãng vận chuyển; hoàn tổng `freight_value`.
- `refund_pending` (trong hạn `expected_by`) → `no_action`; `refund_failed` → phát lại toàn bộ
  `amount`, bên chịu trách nhiệm `payment_provider`.

## 7. Reproducibility

- Không dùng LLM, không random trong `workflow.py`: cùng `world` và cùng code cho cùng kết luận
  (chỉ `evidence_ref` đổi vì server cấp ref mới mỗi lần gọi).
- Python ≥ 3.11, phụ thuộc theo `pyproject.toml` (`mcp>=2,<3`, `jsonschema>=4.25,<5`, ...); cài bằng
  `python -m pip install -e ".[dev]"`.
- Concurrency: CLI chạy tuần tự 100 case; trong một case các lời gọi cũng tuần tự (tối đa 7).
- Retry: `RetryPolicy` mặc định (3 lần, base 0,5 s, tối đa 8 s, jitter ±25 %); jitter dùng
  `random.Random()` không seed nên thời gian chạy dao động, số retry phụ thuộc lỗi tiêm ngẫu nhiên
  của server.
- Lệnh: `day24 mock-server [--fault-rate F]` rồi `day24 run --note "<điều kiện>"`,
  `day24 validate`, `day24 package`, `day24 verify --mssv 2A202603840`.
- `MCP_API_KEY` nằm trong `.env` (không commit).
