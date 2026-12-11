# Observability cho AI Agent: OpenTelemetry + Jaeger v2

Bài làm cá nhân của Vũ Đình Thắng (2A202603753). Đề bài: [ASSIGNMENT.md](../ASSIGNMENT.md).

Bài dựng một agent gọi weather tool qua HTTP rồi gọi mock LLM. Trace của cả hai service đi qua OTel Collector tới Jaeger v2. RED metrics được sinh từ span bằng span metrics connector, Prometheus scrape số liệu này, và Jaeger đọc lại từ Prometheus để hiển thị tab **Monitor**.

## Cách chạy

```bash
cd assignments/otel-jaeger/submission
docker compose up -d --build        # dựng toàn bộ: agent, tool, collector, prometheus, jaeger

curl -s localhost:8000/health
curl -s -XPOST localhost:8000/chat -H 'content-type: application/json' \
     -d '{"query": "Thời tiết Hà Nội?", "fault": null}'          # 200
# fault: "tool_error" -> 503 · "tool_timeout" -> 504 · "llm_error" -> 502

cd .. && python3 check_assignment.py    # script tự chấm
docker compose -f submission/docker-compose.yml down -v
```

| Thành phần | Địa chỉ trên host |
|---|---|
| Agent | http://localhost:8000 |
| Jaeger UI/API | http://localhost:16686 |
| Prometheus | http://localhost:9090 |

## Kiến trúc

```
                         Luồng request (HTTP)                     Luồng telemetry
                         ────────────────────                     ───────────────
 client ──POST /chat──▶ ┌──────────────────────┐
  (traceparent)         │  ai-agent-service    │── OTLP/HTTP ──┐
                        │  :8000  FastAPI      │               │
                        │  invoke_agent        │               ▼
                        │   ├ execute_tool ────┼─GET /weather─▶┌───────────────────────┐   ┌──────────────────────┐
                        │   │   (retry ×3,     │ (traceparent) │ weather-tool-service  │   │   OTel Collector     │
                        │   │    backoff+jitter)│              │ :8001  FastAPI        │──▶│ otlp receiver :4318  │
                        │   └ chat mock-llm    │               └───────────────────────┘   │ batch                │
                        └──────────────────────┘                                           │ spanmetrics connector│
                                                                                           └───┬──────────────┬───┘
                                                                        traces (OTLP gRPC)     │              │ metrics
                                                                                               ▼              ▼ :8889
                                         ┌───────────────────────────┐  PromQL  ┌──────────────────────────┐
                              UI ◀────── │ Jaeger v2  :16686         │ ───────▶ │ Prometheus :9090         │
                                         │ memstore + metric backend │          │ scrape otel-collector    │
                                         └───────────────────────────┘          └──────────────────────────┘
```

Cây span của một request bình thường (7 span, 2 service):

```
POST /chat                      SERVER  ai-agent-service   (FastAPIInstrumentor, tiếp nối traceparent của client)
└ invoke_agent weather-agent    INTERNAL
  ├ execute_tool get_weather    INTERNAL gen_ai.operation.name=execute_tool
  │ └ GET                       CLIENT  http.request.method, url.full, http.response.status_code[, http.request.resend_count]
  │   └ GET /weather            SERVER  weather-tool-service (con của span CLIENT nhờ traceparent)
  │     └ weather.lookup        INTERNAL
  └ chat mock-llm-small         CLIENT  gen_ai.operation.name, gen_ai.provider.name, gen_ai.request.model, gen_ai.usage.*
```

## Các quyết định chính

| Yêu cầu | Cách làm | Ở đâu |
|---|---|---|
| Truyền context W3C | Phía tool: `FastAPIInstrumentor` extract `traceparent`. Phía agent: mỗi lần gọi tool là một span CLIENT tạo tay, rồi `opentelemetry.propagate.inject(headers)` chèn `traceparent` (propagator W3C mặc định). Mình tạo span tay để gắn được `http.request.resend_count`, vì instrumentation httpx không ghi thuộc tính này. | `app/agent.py` `call_tool_once` |
| Retry | Chỉ retry 5xx, tối đa 3 lần (1 + 2 retry). Thời gian chờ theo full jitter `U(0, min(1 s, 0.1 s·2^n))`. Không retry 4xx (lỗi tất định). Không retry timeout, vì tool đã chậm thì retry chỉ nhân thời gian chờ của người dùng. | `get_weather`, `backoff_delay` |
| Lỗi hiện rõ trong trace | Span CLIENT lỗi có status ERROR và `error.type`. Timeout ghi `record_exception` (`exception.type=httpx.ReadTimeout`). LLM lỗi: exception được `start_as_current_span` tự ghi lên span `chat …` (ERROR + exception event). | `app/agent.py` |
| Cấu hình `OTEL_*` | `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318`, `OTEL_TRACES_SAMPLER=parentbased_traceidratio`, `OTEL_TRACES_SAMPLER_ARG=1.0` đặt trong compose. Code chỉ gọi `Resource.create()`, `OTLPSpanExporter()`, `TracerProvider()`, không ghi cứng tên service hay endpoint. | `docker-compose.yml`, `app/telemetry.py` |
| Qua Collector | App chỉ biết `otel-collector`. Collector mới đẩy trace sang `jaeger:4317`. | `otel-collector/config.yaml` |
| GenAI semconv | Span `chat {model}` có `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens/output_tokens`. Không ghi `gen_ai.prompt`/`gen_ai.completion`, và không ghi nội dung prompt. | `call_llm` |
| PII | Câu hỏi được che bằng regex (email, SĐT VN, CCCD, thẻ) **trước** khi vào bất kỳ attribute nào. Span chỉ có `app.query.redacted`. | `app/pii.py` |
| RED metrics | `spanmetrics` connector (namespace mặc định) sinh `traces_span_metrics_calls_total` và `traces_span_metrics_duration_milliseconds_bucket`. Prometheus scrape `otel-collector:8889`. Jaeger `metric_backends.prometheus` đọc lại để hiện tab Monitor. | `otel-collector/`, `prometheus/`, `jaeger/` |
| Pin version | Image `otel/opentelemetry-collector-contrib:0.130.0`, `prom/prometheus:v3.5.0`, `jaegertracing/jaeger:2.8.0`, `python:3.12.8-slim`. Package Python pin trong `app/requirements.txt`. | |

## Ảnh chụp

**Trace bình thường.** 2 service, span SERVER của tool nằm dưới span CLIENT của agent:

![trace bình thường](screenshots/01-trace-normal.png)

**Trace lỗi `tool_error`.** 3 lần gọi tool (1 + 2 retry, có khoảng chờ backoff ngẫu nhiên giữa các lần), mọi span lỗi có status ERROR, agent trả 503:

![trace lỗi](screenshots/02-trace-tool-error.png)

**Tab Monitor của `ai-agent-service`.** Có latency, error rate (> 0 sau khi chạy các fault) và request rate:

![tab Monitor](screenshots/03-monitor-tab.png)

## Kết quả tự kiểm

`python3 check_assignment.py` trên máy tác giả (Windows 11, Docker 29.9.2): **Tự động 67/67, Gợi ý 10/10**, còn 23 điểm chấm tay.
