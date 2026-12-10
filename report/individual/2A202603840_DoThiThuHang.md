# Báo cáo Day 24 · Track 3 · Đỗ Thị Thu Hằng · 2A202603840

Fork: https://github.com/ThuHang2604/K5-L3B-Track3-Day24-DoThiThuHang-2A202603840-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `908b9ec5308a27fca3b5aa52b286cd3b0ce3a319`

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

- `fault=0`: đúng, 0 retry và 0 fallback; `server_calls` = `requests` = 370.
- `fault=0.05`: đúng, đo được 20 retry (dự đoán ≈ 19, khoảng 10–30) và 0 fallback.
- `fault=0.2`, `retries`: đúng, đo được 86 retry (dự đoán ≈ 89, khoảng 70–110).
- `fault=0.2`, `fallback_cases`: **giá trị điểm sai**, đo được 1 case fallback (L3A_MOCK_093) so
  với dự đoán ≈ 3, dù vẫn nằm trong khoảng 0–6. Cơ chế không sai: 0,008 × 369 ≈ 2,95 chỉ là **kỳ
  vọng** của số lời gọi hết retry. Mỗi lời gọi hết retry là một sự kiện hiếm và độc lập, nên số đếm
  dao động theo phân phối gần Poisson (độ lệch chuẩn ≈ √2,95 ≈ 1,7). Gặp 1 thay vì 3 là chuyện bình
  thường với một lần chạy duy nhất; muốn kiểm chứng giá trị 3 thì phải chạy lặp nhiều lần.
- Một chỗ dự đoán bỏ sót: mình coi `requests` luôn ≈ 370, nhưng ở `fault=0.2` `requests` = 369. Case
  fallback dừng ngay tại lời gọi hết retry nên các lời gọi phía sau của case đó không được gửi.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `46639be8b945` | 370 | 370 | 0 | 0 | 0 |
| `fault=0.05` | `46639be8b945` | 370 | 390 | 20 | 0 | 0 |
| `fault=0.2` | `46639be8b945` | 369 | 455 | 86 | 1 | 1 |

Lần chạy `fault=0.2` đầu tiên bị gián đoạn vì tiến trình mock-server thoát (mã 127) giữa chừng,
nên không được ghi vào `runs.csv`; số trong bảng lấy từ lần chạy lại với cùng code (cùng
`workflow_sha` `46639be8b945`).

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05` retry che hết: 20 retry, `failures` = 0,
  `fallback_cases` = 0. Ở `fault=0.2` retry che gần hết nhưng không trọn: 86 retry, `failures` = 1
  (transient), 1 case fallback, tức 99/100 case vẫn có kết luận từ evidence. Vậy với 3 lần thử, retry
  che trọn ở `fault=0.05` và bắt đầu lọt lỗi ở `fault=0.2`.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời gọi
  logic của agent, `server_calls` đếm số lần thực sự gửi tới server; mỗi retry là một lần gửi thêm
  (`cache_hits` = 0 nên không lời gọi nào được trả từ cache). Chênh lệch bằng đúng `retries`:
  `fault=0`: 370 − 370 = 0 = 0 retry; `fault=0.05`: 390 − 370 = 20 = 20 retry; `fault=0.2`:
  455 − 369 = 86 = 86 retry.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? L3A_MOCK_093:
  `FALLBACK L3A_MOCK_093: get_order_items [transient] after 3 attempt(s)` (503 cả 3 lần). Case dừng
  ở lời gọi thứ 4 của nó (`get_order_items`, sau `get_order`, `get_refunds`, `get_payments`) nên
  không gọi `get_policy`; vì thế `requests` ở `fault=0.2` là 369 thay vì 370. CLI ghi
  `insufficient_evidence`, 0 BRL, chuyển người xem xét. Ở lần chạy `final` (không lỗi) cùng case kết
  luận `unavailable_order_paid`, confidence 0,92, hoàn 143,22 BRL. Fallback không đưa ra kết luận
  sai, nhưng khách phải chờ thêm một vòng xử lý thủ công cho khoản hoàn mà evidence thực ra đủ để duyệt.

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
  "entity not found in source system", ref `ev_MOCK_6AFkngJMWY7EPP2M7tOOweIh-ytcIYpF`.
- Đơn không tồn tại trong hệ nguồn nên không có payment, shipment hay refund nào để đối chiếu.
  Kết luận `insufficient_evidence`, `case_status = needs_investigation`, confidence 0,3, hoàn 0 BRL,
  hành động `ESCALATE_TO_MANUAL_REVIEW`. Output trích đúng một ref: chính `get_order` với
  `found=false` (bằng chứng của sự vắng mặt).
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần **có** evidence nói ngược lời khách;
  ở đây không có evidence nào về đơn này, nên không thể nói lời khách sai, chỉ có thể nói chưa đủ
  evidence.

### 3.2 Một case có `data_conflicts`

**L3A_MOCK_021** · lời khách: "Order be8e8221… arrived 22 days late. I want compensation."

- Coordinator xếp tuyến `LATE_DELIVERY` (từ khoá "late") và giao `LOOKUP_ORDER` cho order-agent.
- order-agent gọi `get_order` (ref `ev_MOCK_cLQjDGDepEgHN0Q3tQCvfW3opWrbPHmk`): `order_status =
  delivered`, `order_delivered_customer_date` = 2018-01-08 17:35:24, `order_estimated_delivery_date`
  = 2017-12-18.
- shipment-agent gọi `get_shipment` (ref `ev_MOCK_zFtq7URHqZe3oQsJjRXX0Qsb7OOO-uI9`): hãng Loggi,
  `delivered_at` = 2018-01-09 19:35:24, `estimated_delivery_date` = 2017-12-18,
  `handed_to_carrier_at` = 2017-11-29 18:59:01, `shipping_limit_date` = 2017-12-04 03:31:44.
- Hai nguồn lệch nhau về ngày giao: order ghi 08/01, shipment ghi 09/01 (lệch 1 ngày 2 giờ).
  policy-agent gọi `get_policy(topic=data_sources)` (ref `ev_MOCK_26EPFD4Lj9zGr66maPPK5Pit57HVJrJY`):
  "Carrier tracking (shipment) is authoritative over the order record." Output ghi
  `data_conflicts`: `delivery_date`, nguồn `order`/`shipment`, chọn `shipment`,
  `CARRIER_TRACKING_AUTHORITATIVE`. Theo shipment thì trễ 22 ngày (18/12 → 09/01), khớp lời khách;
  nếu dùng order thì chỉ 21 ngày. Cả hai nguồn đều cho kết quả là trễ, nên xung đột chỉ đổi số ngày
  trễ, không đổi kết luận.
- Ai chịu trách nhiệm: seller bàn giao cho hãng lúc 29/11, **trước** hạn `shipping_limit_date` 04/12,
  nên lỗi trễ nằm ở khâu vận chuyển. policy-agent gọi `get_policy(topic=late_delivery)` (ref
  `ev_MOCK_ix5nItVq3RHVbdPQi98ZsKaYYMjvqNks`) lấy luật trách nhiệm; order-agent gọi `get_order_items`
  (ref `ev_MOCK_SUwYgBQjldpoc6A6by9Zy0w2dDMbJ0UH`): 1 món, giá 29,99 BRL, phí ship 14,10 BRL.
- Kết luận `late_delivery_logistics`, `case_status = action_required`, confidence 0,85, bên chịu
  trách nhiệm `logistics_provider` `carrier_loggi`, cause `CARRIER_DELIVERED_AFTER_ESTIMATE`. Hoàn
  14,10 BRL (`LATE_DELIVERY_FREIGHT_REFUND`, đúng phí ship), hành động `REFUND_FREIGHT`. Output trích
  đủ 5 ref ở trên.

### 3.3 Một case bạn làm sai hoặc không chắc

**L3A_MOCK_095** · lời khách (gửi 24/05/2017): "I never received order 19a0bf5e…. Refund me now."

- Coordinator xếp tuyến `NOT_RECEIVED` (từ khoá "never received"). order-agent gọi `get_order` (ref
  `ev_MOCK_oInnBug3IoFrRZ7UP8LK-3YHACXqpNXD`): `order_status = delivered`,
  `order_delivered_customer_date` = 2017-05-18 10:27:42. shipment-agent gọi `get_shipment` (ref
  `ev_MOCK_SZwAkLqDXwWKTZai44qoLZIJ04PC4ARs`): Correios, `handed_to_carrier_at` = 2017-04-25 (trước
  `shipping_limit_date` 2017-05-01), `delivered_at` = 2017-05-18 10:27:42, `estimated_delivery_date`
  = 2017-05-22. Hai nguồn khớp nhau nên không có `data_conflicts`. order-agent gọi thêm
  `get_order_items` (tổng 137,57 BRL) nhưng ref này không được trích vì không dùng cho kết luận.
  policy-agent gọi `get_policy(topic=late_delivery)` (ref `ev_MOCK_aDj_qHvwlNhKFgWZK2DmJQXaYio7IiJk`).
- Kết luận: `delivered_at` (18/05) **trước** `estimated_delivery_date` (22/05) 4 ngày, nên không trễ;
  tracking báo đã giao mâu thuẫn với "không nhận được". Agent kết luận `unsupported_claim`,
  `case_status = no_action`, confidence 0,85, cause `DELIVERED_PER_CARRIER_TRACKING`, hoàn 0 BRL,
  hành động `INFORM_CUSTOMER_WITH_EVIDENCE`.
- Vì sao không chắc: trước khi chạy, mình lo nhất trường hợp tracking báo đã giao nhưng **trễ**. Khi
  đó nhánh `NOT_RECEIVED` trong `investigate_delivery` vẫn trả `unsupported_claim` vì lời "không nhận
  được" mâu thuẫn tracking, trong khi đáp án có thể muốn `late_delivery_*`. Kiểm tra cả 4 case
  "never received" thì **không case nào trễ**: 045 giao 16/03 so với dự kiến 11/04, 073 giao 28/11 so
  với 04/12, 089 giao 23/11 so với 08/12, 095 giao 18/05 so với 22/05. Vậy nhánh "đã giao nhưng trễ +
  không nhận được" chưa được bộ 100 case thử lần nào, và kết luận của nhánh đó vẫn chưa kiểm chứng.
  Chỗ không chắc còn lại với chính 095: bằng chứng duy nhất là trạng thái `delivered` của hãng (không
  có chữ ký hay ảnh giao hàng), hàng nằm ở Correios 23 ngày (25/04 → 18/05), và khách khiếu nại 6
  ngày sau khi tracking báo đã giao. Kết luận khách sai với confidence 0,85 và `no_action` là khá mạnh
  khi chỉ dựa vào một nguồn.
- Sẽ sửa thế nào: (1) với nhánh đã giao nhưng trễ, chuyển sang luật trách nhiệm như tuyến
  `LATE_DELIVERY` (so `handed_to_carrier_at` với `shipping_limit_date` để chọn
  `late_delivery_seller` hay `late_delivery_logistics`, hoàn phí ship), vì evidence xác nhận phần
  "trễ" của khiếu nại dù phần "không nhận được" sai; thêm một test cho nhánh này. (2) Với case giao
  đúng hạn nhưng khách nói không nhận được, giữ `unsupported_claim` nhưng hạ confidence khi chỉ có
  tracking làm bằng chứng, và đề nghị kiểm tra bằng chứng giao hàng với hãng trước khi đóng case.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các capture trùng, thu thừa và refund là dữ liệu sinh, mỗi đơn chỉ có đúng một kiểu lỗi và có trường `authorization_id` sạch. Luật "cùng `authorization_id` + cùng số tiền là trùng" chạy đúng ở đây (luật cùng `authorization_id` + cùng số tiền cho kết quả `duplicate_charge` ở 9/100 case của lần chạy `final`) nhưng chưa được thử với dữ liệu thật, nơi một authorization có thể capture từng phần hợp lệ hoặc có lãi trả góp làm tổng capture lệch tiền hàng + phí ship. |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại bằng từ khoá (`CLAIM_RULES`) chọn đúng tuyến vì câu chữ chỉ có vài mẫu tiếng Anh: trên 100 case của bộ mẫu (lần chạy `final`), 0 case rơi vào `ROUTE_UNKNOWN`. Với tin nhắn thật (tiếng Bồ Đào Nha, viết tắt, nhiều vấn đề trong một tin) phần lớn sẽ rơi vào `UNKNOWN`; hệ vẫn không bịa vì tuyến cuối cùng do `order_status` và evidence quyết định, nhưng tỉ lệ kết luận đúng trên bài này không áp được cho kênh chăm sóc khách hàng thật. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, đều nhau và không kéo dài: kỳ vọng ≈ 3 lời gọi hết retry ở `fault=0.2` (370 × 0,2³), đo được 1 case fallback. Sự cố thật thường dồn cụm (một dịch vụ sập vài phút), khi đó 3 lần retry trong khoảng 1–2 s sẽ cùng thất bại và số case fallback cao hơn mức 1/100 case fallback đo được ở `fault=0.2`. |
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
