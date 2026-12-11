# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Vũ Đình Thắng · MSSV: 2A202603753 · Máy đo (CPU, số lõi, OS, Python): Intel Core i5-11400H @ 2.70 GHz, 6 lõi / 12 luồng, Windows 11 Home (10.0.26300), Python 3.11.9 (AMD64)

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. Seed 25. Bản khởi đầu đo ở `results/before/`; các bước trung gian và biến thể đo bằng `lab.py --policy <biến thể> --out results/steps/<tên>`. Bản cuối nằm ở `results/*.json`.

## Phần A: SLI, SLO và baseline

**A1.** Tôi dùng hai SLI tách biệt. Cả hai đều đo từ lúc gateway nhận request, nên thời gian xếp hàng, retry và backoff đều được tính vào.

- **Availability SLI** = số request trả 200 / tổng request. Request bị gateway từ chối (429 tenant, 503 shed) cũng tính là lỗi, vì người dùng nhận lỗi. SLO 99% trong 30 ngày.
- **Latency SLI** = tỉ lệ request có **TTFT** ≤ 800 ms. SLO: p95 TTFT ≤ 800 ms. Cột `good_rate` của lab đo đúng điều kiện "thành công **và** TTFT trong SLO".
- **TPOT** (ms/token) theo dõi riêng như SLI phụ, không gộp vào latency.

Lý do không gộp thành một con số "latency":
- Với streaming, người dùng cảm nhận độ phản hồi qua TTFT. Còn tổng thời gian ≈ TTFT + (n_out − 1)·TPOT phụ thuộc vào độ dài câu trả lời, tức `max_tokens`, mà lựa chọn này là của sản phẩm.
- Hai số bị chi phối bởi hai cơ chế khác nhau. TTFT bị hàng đợi slot, retry và backoff kéo dài. TPOT gần như cố định theo model: `results/baseline.json` cho `tpot_ms` p50 = p95 = 8,58 ms, trong khi TTFT p50 = 125 ms và p99 = 265 ms.
- Nếu gộp lại, một câu trả lời dài nhưng token đầu đến nhanh sẽ bị coi là "chậm". Ngược lại, một request xếp hàng lâu sẽ bị che bởi các câu trả lời ngắn.

`slo.json` giữ nguyên: `ttft_p95_ms` = 800, `availability` = 0,99, `window_days` = 30.

**A2.** Tôi tự tính lại từ `results/baseline.requests.jsonl` bằng cách lọc `status == 200`, sắp xếp `ttft_ms`, rồi lấy phần tử ở chỉ số `int(0.95·n)`:

- n = 137, chỉ số 130, **p95 = 188,0 ms**, khớp đúng `results/baseline.json` (`ttft_ms.p95` = 188.0).
- Thử thêm cách nearest-rank `ceil(0.95·n) − 1` và `statistics.quantiles(n=20)`: cũng ra 188,0. Ba cách trùng nhau vì quanh vị trí p95 có nhiều giá trị TTFT bằng nhau. Đồng hồ `time.monotonic()` trên Windows có độ phân giải khoảng 15,6 ms, nên TTFT bị lượng tử hoá (125, 156, 172, 188…).
- Nếu lệch, nguyên nhân thường là cách nội suy percentile khác nhau (nearest-rank hay nội suy tuyến tính), hoặc quên loại request lỗi (TTFT `null`).
- p50 = 125 ms, p99 = 265 ms, `success_rate` = 1,0, `meets_slo` = true.

**A3.** Error budget = 1 − 0,99 = 1%.

- Theo thời gian: 30 ngày × 1440 phút = 43 200 phút, 1% = **432 phút** (7,2 giờ) được phép "hỏng hoàn toàn".
- Theo request ở 300 req/phút: 300 × 43 200 = 12 960 000 request/30 ngày, 1% = **129 600 request lỗi**. Trung bình 4 320 lỗi/ngày, hay 3 lỗi/phút.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (shop 8 req/s, 10 s; success / p95 TTFT ms / amplification):

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 172 / 1,0 | 0,0 / – / 1,0 | 0,8519 / 172 / 1,0 |
| + `is_retryable` {502,503,504}, `max_attempts`=3, `backoff_delay` full jitter (`results/steps/s1_retry/chaos.json`) | 1,0 / 281 / 1,29 | 0,0 / – / **3,0** | 0,8519 / 171 / 1,0 |
| + `CircuitBreaker` 5 lỗi liên tiếp, reset 2 s (`results/steps/s2_breaker/chaos.json`) | 1,0 / 265 / 1,29 | 0,0 / – / 0,304 | 0,8519 / 187 / 1,0 |
| + `fallback_model` = `fallback-small`, **bản nộp** (`results/chaos.json`) | **1,0 / 250 / 1,29** | **1,0 / 250 / 1,304** | 0,8519 / 172 / 1,123 |
| biến thể: retry cả 429 theo `retry-after` (`results/steps/s4_retry429/chaos.json`) | 1,0 / 250 / 1,29 | 1,0 / 266 / 1,304 | 0,9259 / 2188 / 1,469 |

Cơ chế ở từng bước:

- **Retry ở `errors`.** Lỗi 503 rơi ngẫu nhiên 20%, nên 3 lần thử còn hỏng với xác suất 0,2³ = 0,8%. Amplification lý thuyết là 1 + 0,2 + 0,04 = 1,24, đo được 89/69 = 1,29.
  - Backoff full jitter U(0, min(0,25 s; 0,05·2ⁿ)) chỉ cộng vài chục ms: p95 tăng từ 172 lên 250–281 ms, vẫn xa 800 ms.
- **Retry ở `outage`.** Retry đơn thuần làm hại: model chết hẳn nên mỗi request gọi 3 lần, 207 provider call cho 69 request (amp 3,0), và vẫn 0% thành công. Đây chính là khuếch đại tải đúng lúc provider yếu nhất.
- **Breaker.** Mở sau 5 lỗi liên tiếp, nên số call vào model chết giảm còn 21 (amp 0,304). Mỗi 2 s chỉ một probe đi qua ở trạng thái half-open. Còn 0,2⁵ ≈ 0,03% là xác suất `errors` (20% ngẫu nhiên) vô tình mở breaker, và thực tế amp ở `errors` giữ nguyên 1,29.
- **Fallback.** Khi breaker của `main-large` mở, request đi thẳng sang `fallback-small` (12 slot, nhanh hơn), nên `outage` đạt success 1,0, `fallback_share` = 1,0, amp 1,304 (21 call thăm dò `main-large` + 69 call fallback).

**B2.** Status được retry và lý do:

- **Retry:** 502, 503, 504. Đây là lỗi tạm thời phía upstream (quá tải, mất kết nối, timeout), nên lần sau có khả năng thành công. Ở `errors`, retry đưa success từ 0,7681 lên 1,0 (`results/before/chaos.json` → `results/chaos.json`).
- **Không retry các 4xx khác** (400, 401, 403, 404, 413, 422) vì chúng mang tính tất định: cùng request, cùng key, cùng model sẽ hỏng y như cũ.
  - Retry 400 hoặc 401 chỉ nhân số call lên `max_attempts` lần (amp 3,0 như dòng outage của bước s1).
  - Nó còn chiếm slot và kéo dài thời gian trả lỗi cho client, khiến client lâu nhận ra lỗi cấu hình.
  - Với 401, retry dồn dập bằng key sai có thể kích hoạt cơ chế chống lạm dụng của provider, làm khoá key.
  - Mỗi lần thất bại còn bị `br.record(False)` ghi nhận, nên một client gửi request sai có thể làm mở breaker và đẩy mọi tenant sang fallback.
- **429 không retry trong request.** Xem B3.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:

- Provider cắt ITPM xuống 15k/key. Mỗi request 72 input token (`results/baseline.requests.jsonl`), ở 8 req/s là khoảng 576 token/s, gấp hơn 2 lần mức 250 token/s được nạp.
- Bucket của provider chứa sẵn 10 s token, nên phần đầu kịch bản qua được, sau đó trả 429 với `retry-after` ≥ 1 s.
- Hai cách xử lý:
  - **Chờ đúng `retry-after` rồi retry** (`results/steps/s4_retry429/chaos.json`): success tăng từ 0,8519 lên 0,9259. Nhưng mọi request được cứu đều đã chờ ≥ 1 s, nên p95 TTFT tăng từ 172 lên **2188 ms** và `good_rate` *giảm* còn 0,8148 (thấp hơn 0,8519 của cách fail fast). Amp tăng từ 1,0 lên 1,469, nghĩa là gửi thêm tải vào đúng key đang bị giới hạn. Request còn giữ slot gateway (`inflight`) suốt thời gian chờ, làm tăng nguy cơ shed request của tenant khác.
  - **Fail fast** (bản nộp, `results/chaos.json`): trả 429 ngay, success = good = 0,8519, p95 = 172 ms.
- **Tôi chọn fail fast.** Lý do: request cứu được bằng `retry-after` vẫn vi phạm SLO latency, tức không phải "good". 429 cũng là tín hiệu cần giảm tải, không phải lỗi ngẫu nhiên. Client hoặc hàng đợi batch phía trên có thể tự chờ `retry-after`, vì với họ chờ 1 s chấp nhận được.
- `backoff_delay` vẫn tôn trọng `retry-after` nếu sau này bật retry 429 (không bao giờ retry sớm hơn thời điểm provider cho phép), vì retry sớm chắc chắn nhận thêm một 429.
- **Hạn chế còn lại:** trong bản nộp, sau 429 gateway vẫn thử `fallback-small` bằng cùng key. Vì ITPM tính theo key, hầu hết lần thử này cũng 429, nên amp là 1,123 thay vì 1,0. Hook `is_retryable` không phân biệt được "thử model khác". Cách sửa đúng nằm ở gateway: không fallback khi lỗi là 429 theo key.
- Hướng bền vững là xin tăng ITPM, giới hạn theo token ở gateway (C3), và cache prompt để giảm input token.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s` = 10, `tenant_burst` = 14:

- **Capacity.** `main-large` có 6 slot, thời gian phục vụ đo được W ≈ 0,40 s/request (mean `total_ms` = 395,7 ms ở baseline, gồm TTFT ≈ 133 ms + 31 × 8,48 ms decode). Vậy thông lượng tối đa ≈ 6 / 0,40 ≈ **15 req/s**. Trong `results/before/ramp.csv`, goodput đạt đỉnh 17,5 rồi sụp ngay sau 16 req/s.
- **Rate.**
  - *Cận dưới:* một tenant bình thường gửi 8 req/s (baseline, chaos), nên rate phải > 8 kèm chỗ dư cho dao động Poisson. Với 9/s và burst 12, baseline đã tự chặn 2 request của `shop` (success 0,9854, `meets_slo` = false, `results/steps/c_bucket9_12/baseline.json`).
  - *Cận trên:* một tenant ồn không được chiếm hết capacity. Chọn 10/s ≈ 65% của 15 req/s, nên khi `noisy` bị bucket chặn vẫn còn khoảng 5 req/s cho `shop`, đúng bằng tải của `shop` trong kịch bản fairness.
- **Burst 14** ≈ 1,4 s ở mức rate, đủ hấp thụ cụm Poisson của tenant 8 req/s. Đồng thời 14 không vượt `max_inflight` = 14, nên tenant ồn không lấp đầy hàng đợi chỉ bằng burst đầu.
  - Burst 20 (`results/steps/c_burst20/fairness.json`) cho `shop.good_rate` 0,9722 nhưng p95 của `shop` là 562 ms. Burst 14 (`results/fairness.json`) cho 0,9444 với p95 329 ms.
  - Chênh lệch `good_rate` chỉ là 1 trong 36 request của `shop`, nằm trong mức dao động giữa các lần chạy. Tôi chọn burst 14 vì p95 thấp hơn, tức còn nhiều biên trước 800 ms.

**C2.** 503 sớm so với xếp hàng:

| | `shop` good / p95 TTFT | `noisy` good / mã | tổng request tốt |
|---|---|---|---|
| trước (`results/before/fairness.json`) | 0,1111 / 9890 ms | 0,0623 / 276×200, 29×429 | 0,0674 × 341 ≈ 23 |
| sau (`results/fairness.json`) | **0,9444 / 329 ms** | 0,3541 / 108×200, 192×429, 5×503 | 0,4164 × 341 ≈ 142 |

- **Trước khi sửa:** gateway nhận hết 35 req/s đổ vào provider chỉ chịu được khoảng 15 req/s. Hàng đợi slot phình liên tục, nên `shop` dù thành công 100% nhưng p50 TTFT là 6765 ms, chỉ 11% đạt SLO. Mọi request đều được phục vụ, nhưng phục vụ trễ thì không có giá trị.
- **Sau khi sửa:**
  - Token bucket trả 429 ngay (`total_ms` ≈ 0) cho 192 request vượt hạn mức của `noisy`.
  - `should_shed` trả 503 khi `inflight` ≥ 14, tức khoảng 6 request đang phục vụ + 8 request chờ. Request chờ thứ 8 phải đợi ≈ 8 / 15 ≈ 0,53 s, cộng TTFT gốc khoảng 0,15 s là sát 800 ms.
  - Hàng đợi bị giữ ngắn, nên request được nhận vào vẫn đạt SLO: số request tốt tăng từ khoảng 23 lên 142, gấp 6 lần, với cùng phần cứng.
- **Fail fast tốt hơn xếp hàng** vì client nhận lỗi trong vài ms và có thể retry sau hoặc chuyển sang luồng khác. Request xếp hàng vừa trễ, vừa đẩy mọi request sau nó trễ theo, theo định luật Little.
- **Đánh đổi:** shedding dựa trên tổng `inflight` toàn gateway nên `shop` vẫn bị shed 2/36 request (503).

**C3.** Token bucket khi có nhiều replica và bản production:

- Bucket hiện nằm trong bộ nhớ từng process. Với 3 replica sau load balancer, mỗi replica có bucket riêng nên tenant thực tế được 3 × 10 = 30 req/s và burst 3 × 14. Tenant `noisy` sẽ không còn bị giới hạn và quay lại tình trạng như starter.
- Chia đều hạn mức (10/3 mỗi replica) cũng sai: LB không chia đều theo tenant, và mỗi lần autoscale hạn mức lại đổi.
- Bản production cần:
  1. **Bucket dùng chung** trên Redis, cập nhật bằng **script Lua nguyên tử**: đọc `tokens, ts`, nạp lại, trừ và ghi trong một lần `EVALSHA`, tránh race đọc-sửa-ghi giữa các replica. Khoá theo tenant (có thể theo `{tenant}` để cùng shard trong Redis Cluster) và đặt TTL.
  2. **Giới hạn theo token thay vì theo request:** trừ `input_tokens` ước lượng lúc nhận request, sau đó trừ thêm phần `output_tokens` thực tế khi stream xong. Provider tính ITPM/OTPM theo token, và một request 4k token tốn gấp 50 lần request 80 token.
  3. **Fail-open hoặc fail-closed có chủ đích** khi Redis lỗi (ví dụ fallback về bucket cục bộ với hạn mức / N replica).
  4. **Hạn mức khác nhau theo tenant**, vì `bank` và `batch` có SLO khác nhau, cùng hàng đợi ưu tiên để `batch` bị shed trước.
  5. **Shedding có ý thức tenant,** để tenant đã vượt hạn mức bị shed trước tenant bình thường.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Goodput theo tải offered (3 tenant chia đều, mỗi bậc 6 s):

| offered req/s | trước: goodput / p95 / good (`results/before/ramp.csv`) | sau: goodput / p95 / good (`results/ramp.csv`) |
|---:|---|---|
| 4 | 3,5 / 172 / 1,0 | 3,5 / 156 / 1,0 |
| 8 | 6,33 / 219 / 1,0 | 6,33 / 188 / 1,0 |
| 12 | 11,83 / 391 / 1,0 | 11,83 / 375 / 1,0 |
| 16 | 17,5 / 718 / 1,0 | 17,0 / 563 / 0,9714 |
| 20 | **8,5** / 1391 / 0,4397 | **16,83** / 625 / 0,8707 |
| 24 | 7,67 / 3063 / 0,3172 | 17,17 / 703 / 0,7103 |
| 28 | **3,0** / 4984 / 0,1017 | **17,33** / 734 / 0,5876 |

- **Đầu gối của starter** nằm giữa 16 và 20 req/s (`results/before/ramp_meta.json`: `first_step_below_slo_rps` = 20, `max_goodput_rps` = 17,5). Qua đầu gối, goodput **sụp** từ 17,5 xuống 3,0 req/s ở 28 req/s. Nguyên nhân là hàng đợi không giới hạn khiến *mọi* request đều trễ (p95 4984 ms), dù `success_rate` vẫn 1,0.
- **Sau khi sửa,** `results/ramp_meta.json` cho `first_step_below_slo_rps` = 16. Lý do: shedding bắt đầu trả 503 cho khoảng 3% request khi tải chạm capacity, nên `good_rate` 0,9714 thấp hơn mức 0,99.
- Bù lại, qua đầu gối goodput **giữ phẳng** ở khoảng 17 req/s (17,33 ở 28 req/s, bằng 100% `max_goodput_rps` = 17,33, vượt ngưỡng 80%). p95 của request được nhận vẫn ≤ 734 ms. Đây là mục tiêu của admission control: hệ thống quá tải thì từ chối phần dư thay vì làm hỏng tất cả.
- Biến thể `max_inflight` = 16 (`results/steps/c_inflight16/ramp.csv`) cho thấy giới hạn lỏng hơn làm p95 ở 28 req/s vượt SLO (828 ms) và goodput giảm còn 15,83. Đó là lý do chọn 14.

**D2.** Kiểm tra Little's law L = λ·W:

- **Thông lượng tối đa lý thuyết của provider:** S = 6 slot, W ≈ 0,396 s (mean `total_ms` của 137 request ở `results/baseline.requests.jsonl`, lúc tải thấp gần như không xếp hàng). Vậy λ_max = S / W = 6 / 0,396 ≈ **15,2 req/s**. Nếu tính từ thông số mock: TTFT gốc ≈ 0,12 s + 31 × 8 ms = 0,368 s, nên λ_max ≈ 16,3 req/s.
- **So với `max_goodput_rps` = 17,33** (`results/ramp_meta.json`; starter 17,5): số đo cao hơn lý thuyết khoảng 2 req/s. Lý do là lab tính goodput = số request tốt / 6 s, *đếm theo thời điểm đến*, trong khi các request đến trong 6 s vẫn tiếp tục được phục vụ sau khi cửa sổ kết thúc.
  - Với hàng đợi bị chặn ở `max_inflight` = 14, phần "xả hàng đợi" sau cửa sổ là khoảng 14 request, tương đương 14 / 6 ≈ 2,3 req/s.
  - 15,2 + 2,3 ≈ 17,5, khớp với số đo. Capacity bền vững thực sự là khoảng 15 req/s.
- **Kiểm Little ở bậc 28 req/s:** throughput được nhận ≈ 105 request OK / 6 s ≈ 17,5 req/s. L bị chặn bởi `max_inflight` ≈ 14, suy ra W ≈ L / λ ≈ 14 / 17,5 ≈ 0,80 s.
  - Giá trị này khớp với TTFT p50 đo được 531 ms cộng phần decode khoảng 31 × 8,5 ≈ 263 ms, tổng ≈ 0,79 s (`results/ramp.csv`).
  - Mỗi request ở đây vào hệ thống, chờ khoảng 0,4 s rồi được phục vụ khoảng 0,4 s. Cũng vì vậy p95 TTFT lên tới 734 ms: hàng đợi 8 request là giới hạn trên của SLO.

**D3.** Số replica cho 60 req/s:

- **Giả định:**
  - cùng phân bố request như lab (72 input token, 32 output token);
  - mỗi replica provider giống `main-large` (6 slot);
  - giữ p95 TTFT ≤ 800 ms;
  - LB chia đều;
  - lưu lượng Poisson.
- **Provider.** Chạy mỗi replica ở mức sử dụng khoảng 75–80% để hàng đợi ngắn. Ở 12 req/s p95 là 375 ms và good = 1,0; ở 16 req/s đã bắt đầu shed (`results/ramp.csv`). Vậy mỗi replica nhận khoảng 12 req/s.
  - 60 / 12 = **5 replica**, cộng 1 dự phòng N+1 cho lúc một replica sập hoặc deploy = **6 replica provider** (36 slot).
  - Kiểm bằng Little: L = 60 × 0,40 = 24 slot bận trung bình. 30 slot (5 replica) cho mức sử dụng 80%; 36 slot cho 67%.
  - Nếu chấp nhận fallback, `fallback-small` (12 slot, khoảng 0,17 s) chịu được khoảng 70 req/s mỗi replica. Một replica fallback đủ đỡ toàn bộ 60 req/s khi `main-large` sập, nhưng chất lượng câu trả lời thấp hơn.
- **Gateway.** Gateway chủ yếu chờ I/O. Trong lab, một process gateway nhận 28 req/s offered (gần 2 lần capacity provider) mà không thêm độ trễ đáng kể: p50 TTFT ở 4 req/s là 110 ms, sát TTFT gốc của provider.
  - Vậy 2 replica, mỗi replica khoảng 30 req/s, là đủ; cộng N+1 = **3 replica gateway**.
  - Khi đó token bucket phải chuyển sang Redis (C3).
  - `max_inflight` phải tính theo replica: tổng khoảng 14 cho mỗi replica provider, nên 6 replica provider tương ứng tổng 84, tức khoảng 28 cho mỗi gateway khi có 3 gateway.
- **Rủi ro của các giả định:** prompt dài hơn làm W tăng tuyến tính theo decode và cần thêm replica. ITPM 60k/key nghĩa là 60 req/s × 72 token × 60 s ≈ 259k token/phút, gấp hơn 4 lần hạn mức một key, nên còn phải xin tăng quota hoặc dùng nhiều key/tenant.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`submission/alerts.json`, kết quả trong `results/alerts.json`):

- Burn rate = tỉ lệ lỗi / 1% budget.
- % budget tiêu trong cửa sổ dài = burn × cửa sổ / 30 ngày.

| Rule | Severity | Cửa sổ dài / ngắn | Burn | % budget khi bắn | Bắt được |
|---|---|---|---:|---:|---|
| `page-fast` | page | 60 / 5 phút | 14,4 | 14,4 × 1 h / 720 h = **2%** | `fast_burn` sau 34 phút |
| `page-slow` | page | 360 / 30 phút | 6 | 6 × 6 h / 720 h = **5%** | `slow_burn` sau 273 phút |
| `ticket-chronic` | ticket | 4320 / 360 phút (3 ngày / 6 h) | 1 | 1 × 72 h / 720 h = **10%** | `chronic` sau 2200 phút, không page |

Kết quả `results/alerts.json`:
- `summary`: `fast_burn_paged` = true, `slow_burn_paged` = true, `chronic_ticketed` = true, `chronic_paged` = false, `blip_paged` = false, `noise_pages` = 0.
- `noise` của cả 3 rule = 0.

Ý nghĩa từng ngưỡng:

- **14,4 trong 1 h:** nếu tốc độ này kéo dài, 30 ngày budget hết trong 30 / 14,4 ≈ 2,1 ngày. Cần người dậy xử lý ngay.
  - `fast_burn` (25% lỗi, burn 25) đẩy burn trung bình 1 h vượt 14,4 khi khoảng 14,4 / 25 × 60 ≈ 35 phút lỗi đã nằm trong cửa sổ, khớp độ trễ 34 phút.
  - `blip` (30% lỗi trong 3 phút) có burn 30 ở cửa sổ 5 phút, nhưng chỉ ≈ 30 × 3 / 60 = 1,5 ở cửa sổ 1 h. Cửa sổ dài chặn nó lại, nên không page vì một sự cố chỉ tiêu 0,29% budget (`budget_consumed` = 0,0029).
  - 6 spike 1 phút 5% (burn 5) không vượt ngưỡng nào.
- **6 trong 6 h:** budget hết trong 5 ngày. Đây là sự cố âm ỉ nhưng vẫn đáng page, ví dụ `slow_burn` 8% lỗi = burn 8, `budget_consumed` = 0,024.
  - Rule nhanh không thấy `slow_burn` vì 8 < 14,4. Rule chậm cần khoảng 6 / 8 × 360 = 270 phút lỗi trong cửa sổ, khớp độ trễ 273 phút.
- **1 trong 3 ngày:** tiêu đúng nhịp hết budget trong 30 ngày, không cần đánh thức ai nhưng phải sửa trong giờ hành chính.
  - `chronic` 2% lỗi (burn 2) trong 3 ngày tiêu 19,13% budget, và chỉ rule này bắt được, bằng ticket.
- **Cửa sổ ngắn** (≈ 1/12 cửa sổ dài) giúp cảnh báo **tắt nhanh** sau khi sự cố hết. Nếu không có nó, cửa sổ 1 h còn "nhớ" lỗi và tiếp tục page thêm gần 1 giờ.
- **Đánh đổi:** cửa sổ 1 h làm `fast_burn` chỉ được page sau 34 phút. Tôi giữ cấu hình chuẩn của SRE Workbook vì nó chống nhiễu tốt (`noise_pages` = 0). Cách rút ngắn thời gian phát hiện được ghi thành action item trong postmortem.

**E2.** Runbook cảnh báo `page-fast` (burn > 14,4 ở cả 1 h và 5 phút):

1. **Triệu chứng.** Hơn 14,4% request lỗi trong 1 giờ qua và vẫn đang lỗi ở 5 phút gần nhất. Với tốc độ này budget 30 ngày hết trong khoảng 2 ngày, tức mỗi giờ mất 2% budget.
2. **Xác nhận, trong 5 phút đầu.**
   - Mở dashboard SLO: success rate, p95 TTFT, burn 1 h / 5 m.
   - Kiểm tra xem lỗi có tập trung không, bằng cách lọc log JSON của gateway (`*.requests.jsonl`) theo trường **`status`** và **`reason`**, rồi nhóm lại.
   - Các giá trị `reason` cần đọc:
     - `provider_503` / `provider_504` / `provider_502`: provider hỏng.
     - `breaker_open`: breaker đã ngắt model.
     - `provider_429`: ITPM của key bị vượt.
     - `tenant_rate_limit`: bucket của gateway đang chặn.
     - `shed`: gateway quá tải.
     - `bad_api_key`: lỗi phía client hoặc cấu hình.
   - Nhóm theo **`tenant`** (một tenant hay tất cả?) và **`model`** / **`fallback`** (đang phục vụ bằng model nào?).
   - Xem thêm **`attempts`** (retry có đang khuếch đại tải không?), **`ttft_ms`** và **`correlation_id`** để lần ra trace.
   - Trên span: `http.response.status_code`, `gen_ai.request.model` so với `gen_ai.response.model` (lệch nhau nghĩa là đang fallback), `app.attempts`, `app.tenant`.
   - Kiểm tra trang trạng thái của provider.
3. **Giảm thiểu theo thứ tự,** mỗi bước chờ khoảng 5 phút và xem burn 5 m có giảm không:
   1. **Provider 5xx, `main-large` lỗi:** đảm bảo `fallback_model` đang bật và breaker đã mở (`fallback_share` tăng). Nếu breaker chưa mở vì lỗi rải rác, chuyển hẳn `primary_model` sang `fallback-small` tạm thời và báo cho product rằng chất lượng đang giảm.
   2. **Một tenant chiếm tải** (`tenant_rate_limit`/`shed` tăng, một tenant chiếm đa số request): siết `tenant_rate_per_s`/`tenant_burst` của tenant đó và báo cho chủ tenant.
   3. **`provider_429`:** giảm tải của key bị giới hạn (siết bucket, tạm dừng tenant `batch`), xin provider tăng ITPM, chuyển bớt lưu lượng sang key hoặc region khác.
   4. **`shed` tăng do tải thật vượt capacity:** scale provider hoặc gateway theo D3. Không nới `max_inflight` vì sẽ quay lại tình trạng hàng đợi phình như starter.
   5. **Vừa deploy policy hoặc config:** rollback trước, điều tra sau.
4. **Escalate**
   - lên incident commander và on-call của provider khi:
     - sau 15 phút burn 5 m vẫn > 14,4;
     - hoặc cả model chính lẫn fallback đều lỗi;
     - hoặc budget đã tiêu > 5% trong sự cố;
     - hoặc có tenant `bank` bị ảnh hưởng.
   - Lên lead và quản lý sản phẩm khi phải chạy fallback quá 1 giờ.
5. **Đóng.** Burn 5 m < 14,4 liên tục 30 phút (alert tự tắt), success rate về ≥ 99%, `fallback_share` về khoảng 0 và cấu hình tạm đã được hoàn nguyên. Ghi lại budget đã tiêu. Nếu > 2% budget thì mở postmortem trong 48 giờ.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi):

- **Tóm tắt.** Trong 60 phút của ngày thứ 6 trong cửa sổ 30 ngày (phút 7800–7860 của `results/alerts.json`, 10:00–11:00), 25% request tới agent CSKH thất bại. Sự cố tiêu **4,66%** error budget 30 ngày (`budget_consumed` = 0,0466). Cảnh báo `page-fast` page on-call sau **34 phút**.
- **Tác động.** Khoảng 25% khách hàng CSKH nhận lỗi trong 1 giờ cao điểm ban ngày (khoảng 300 req/phút, nên khoảng 4 500 request lỗi). Chưa vi phạm SLO 30 ngày nhưng đã mất gần 1/20 budget trong một giờ.
- **Timeline (phút từ lúc bắt đầu):**

  | Thời điểm | Sự kiện |
  |---|---|
  | T+0 (10:00) | Tỉ lệ lỗi tăng từ 0,1% lên 25% |
  | T+5 | Burn 5 m vượt 14,4 nhưng burn 1 h chưa vượt, nên chưa page (đúng thiết kế chống nhiễu) |
  | T+34 | `page-fast` bắn, on-call nhận page |
  | T+60 | Lỗi về mức nền |
  | khoảng T+65 | Burn 5 m xuống dưới ngưỡng, cảnh báo tự tắt |

- **Nguyên nhân gốc giả định.** Model chính của provider trả 503 cho khoảng 25% request (quá tải phía provider), tương tự kịch bản `errors`. Tại thời điểm đó gateway chưa có retry, breaker và fallback (hành vi như `results/before/chaos.json`, nơi 20% 503 làm success còn 0,7681), nên lỗi provider đi thẳng tới khách hàng.
- **Điều làm tốt.**
  - Multiwindow không page vì `blip` và các spike (`noise_pages` = 0), nên on-call tin cảnh báo.
  - Cảnh báo tự tắt nhanh nhờ cửa sổ ngắn.
  - Log JSON có `reason` và `model` nên phân loại được lỗi ngay.
- **Điều cần cải thiện.**
  - 34 phút phát hiện là chậm: hơn nửa sự cố đã trôi qua trước khi có người biết.
  - Gateway không tự giảm thiểu được lỗi 5xx của provider.
  - Chưa có dashboard theo `reason`.
- **Action item:**

  | # | Việc | Chủ sở hữu | Hạn |
  |---|---|---|---|
  | 1 | Triển khai retry 502/503/504 có full jitter + breaker + fallback `fallback-small` (bản `submission/policy.py`; `results/chaos.json` cho thấy 20% 503 vẫn đạt success 1,0, amp 1,29) | SRE gateway (Vũ Đình Thắng) | 1 tuần |
  | 2 | Thêm rule page bổ sung có cửa sổ ngắn hơn (ví dụ 15 / 5 phút, burn 14,4) và chạy lại `make burn` để kiểm tra không page `blip` | SRE on-call lead | 2 tuần |
  | 3 | Dashboard lỗi theo `reason`, `tenant`, `model`, cùng `fallback_share` | Observability | 2 tuần |
  | 4 | Thoả thuận với provider về thông báo sự cố và quota dự phòng | Quản lý vendor | 1 tháng |

## Ghi chú dùng AI

Bài này được làm với sự hỗ trợ của Claude Code (Anthropic), cụ thể:
- đọc harness (`vlab/gateway.py`, `vlab/provider.py`, `lab.py`);
- viết `submission/policy.py` và `submission/alerts.json`;
- chạy các kịch bản bằng `lab.py`, gồm các biến thể trong `results/steps/`;
- tổng hợp số liệu và soạn nháp báo cáo này.

Mọi con số trong báo cáo được lấy từ các tệp trong `results/` do `lab.py` sinh ra, không có số nào nhập tay. Tôi đã đọc lại và chịu trách nhiệm về các lập luận và lựa chọn tham số.
