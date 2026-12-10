# Báo cáo Day 24 · Track 3 · Đỗ Thị Thu Hằng · 2A202603840

Fork: <điền URL fork>

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

Cơ sở tính: mỗi case `solve_case` gọi khoảng 3–6 tool, tổng khoảng 370 `requests` cho 100 case
(không gọi lặp nên `cache_hits` = 0). Server tiêm lỗi 503 độc lập với xác suất `p` cho mỗi lời gọi.
`ResilientGateway` thử tối đa 3 lần, nên một lời gọi logic:

- sinh trung bình `p + p²` retry (lần 1 lỗi thì retry, lần 2 lỗi thì retry lần nữa);
- chỉ thất bại hẳn khi cả 3 lần đều lỗi, xác suất `p³`; khi đó evidence bắt buộc raise
  `GatewayError` và CLI ghi fallback `insufficient_evidence` cho cả case.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm nên không lời gọi nào cần retry; `server_calls` = `requests` ≈ 370. |
| `fault=0.05` | ≈ 19 (khoảng 10–30) | 0 | 370 × (0,05 + 0,0025) ≈ 19 retry. Xác suất 3 lần lỗi liên tiếp = 0,05³ = 0,000125, nhân 370 lời gọi ≈ 0,05 lời gọi thất bại: gần như chắc không có fallback. |
| `fault=0.2` | ≈ 89 (khoảng 70–110) | ≈ 3 (khoảng 0–6) | 370 × (0,2 + 0,04) ≈ 89 retry. 0,2³ = 0,008, nhân 370 ≈ 3 lời gọi hết retry; mỗi lời gọi bắt buộc hết retry làm 1 case fallback (trừ guard `get_refunds` dùng `try_call`). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Tổng kết theo bảng (11 kịch bản): hệ naive crash ở 8/11 kịch bản, hệ resilient không crash kịch
bản nào (7 OK, 4 FALLBACK có kiểm soát).

Một kịch bản naive crash và cơ chế sửa:

- **`server_503_twice`**: server trả 503 hai lần cho `get_order`. Naive gọi 1 lần, gặp 503 là crash
  (`RuntimeError`), cả case mất. Resilient dùng 4 lời gọi server, 2 retry: `classify()` trong
  `resilience.py` thấy chuỗi `503` / `unavailable` thuộc `TRANSIENT_MARKERS` nên xếp
  `ErrorKind.TRANSIENT`; `_call_with_retry()` chờ backoff mũ có jitter (`RetryPolicy.delay`) rồi
  thử lại, lần thứ 3 thành công.
- **`duplicate_calls`** (gọi trùng): agent hỏi cùng một evidence 5 lần. Naive gửi đủ 5 lời gọi tới
  server (5 ref khác nhau cho cùng một dữ liệu). Resilient chỉ gửi 2 lời gọi, 3 lần còn lại được
  gộp (`dedup` = 3): `idempotency_key(case_id, tool, args)` giữ kết quả trong `_results`, lời gọi
  đang bay thì dùng chung `_inflight` future.
- **`full_outage`**: naive crash; resilient hết 3 lần thử thì raise `GatewayError(transient)` và
  CLI ghi `insufficient_evidence` thay vì đoán.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**L3A_MOCK_007** · lời khách: "I paid for order 17730abf… and never heard back. What happened?"

- Coordinator xếp tuyến `PAYMENT_GENERIC` (từ khoá "paid") và giao `LOOKUP_ORDER` cho order-agent.
- order-agent gọi `get_order(order_id=17730abf…)`: server trả `data.found=false` và cảnh báo
  "entity not found in source system", ref <điền evidence_ref của get_order trong outputs/L3A_MOCK_007.json>.
- Đơn không tồn tại trong hệ nguồn nên không có payment, shipment hay refund nào để đối chiếu.
  Kết luận `insufficient_evidence`, `case_status = needs_investigation`, confidence 0,3, hoàn 0 BRL,
  hành động `ESCALATE_TO_MANUAL_REVIEW`. Output trích đúng một ref: chính `get_order` với
  `found=false` (bằng chứng của sự vắng mặt).
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần **có** evidence nói ngược lời khách;
  ở đây không có evidence nào về đơn này, nên không thể nói lời khách sai, chỉ có thể nói chưa đủ
  evidence.

### 3.2 Một case có `data_conflicts`

<điền case_id (một trong L3A_MOCK_021, 022, 046, 063, 092, 094 có data_conflicts trong outputs/) và phân tích: lời khách, order_delivered_customer_date của get_order, delivered_at của get_shipment, estimated_delivery_date, handed_to_carrier_at so với shipping_limit_date, policy data_sources, kết luận, số tiền và confidence, các evidence_ref>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền: phân tích một case "I never received order …" (L3A_MOCK_045, 073, 089 hoặc 095): agent đã kết luận gì, delivered_at so với estimated_delivery_date, vì sao không chắc (nếu tracking báo đã giao nhưng trễ thì hệ của mình vẫn kết luận unsupported_claim vì lời "không nhận được" mâu thuẫn tracking, trong khi đáp án có thể muốn late_delivery_*), sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các capture trùng, thu thừa và refund là dữ liệu sinh, mỗi đơn chỉ có đúng một kiểu lỗi và có trường `authorization_id` sạch. Luật "cùng `authorization_id` + cùng số tiền là trùng" chạy đúng ở đây nhưng chưa được thử với dữ liệu thật, nơi một authorization có thể capture từng phần hợp lệ hoặc có lãi trả góp làm tổng capture lệch tiền hàng + phí ship. |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại bằng từ khoá (`CLAIM_RULES`) chọn đúng tuyến vì câu chữ chỉ có vài mẫu tiếng Anh. Với tin nhắn thật (tiếng Bồ Đào Nha, viết tắt, nhiều vấn đề trong một tin) phần lớn sẽ rơi vào `UNKNOWN`; hệ vẫn không bịa vì tuyến cuối cùng do `order_status` và evidence quyết định, nhưng tỉ lệ kết luận đúng trên bài này không áp được cho kênh chăm sóc khách hàng thật. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, đều nhau và không kéo dài, nên công thức `p³` cho fallback khớp. Sự cố thật thường dồn cụm (một dịch vụ sập vài phút), khi đó 3 lần retry trong khoảng 1–2 s sẽ cùng thất bại và số case fallback cao hơn nhiều so với số đo ở `fault=0.2`. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm chỉ phản ánh khớp với đáp án của bộ 100 case; các mã tự đặt (`reason_code`, `cause_code`, hành động) có thể khác tên mà scorer mong đợi dù cùng ý. Scorer cũng không đo được cảm nhận của khách khi bị trả lời `unsupported_claim`, nên điểm cao không chứng minh hệ dùng được cho nhân viên chăm sóc khách hàng. |

## 5. Ghi nhận hỗ trợ

- **AI**: Claude (Anthropic) hỗ trợ đọc đề, viết `solve_case` trong `workflow.py` (coordinator,
  các agent, verifier), viết `ARCHITECTURE.md`, khung báo cáo và phần dự đoán. Claude Code trên máy
  mình dùng để chạy lệnh (`day24 run`, `simulate`, `package`, `verify`) và chép số đo vào báo cáo.
  Mình đã đọc lại và giải thích được từng nhánh quyết định trong `workflow.py`.
- **Tài liệu**: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `RUBRIC.md`, `contracts/schemas/l3a-output-v2.schema.json`, mã nguồn `resilience.py` và `cli.py`.
- **Người**: không trao đổi với bạn học về bài này.

## 6. Bonus (nếu làm)

Không làm bonus.
