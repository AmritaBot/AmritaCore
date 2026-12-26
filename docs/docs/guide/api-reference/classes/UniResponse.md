# UniResponse

A `UniResponse` describes **one model request**, not the whole agent run. Read `chat.response` after a turn (it may be `None`), or inspect the final `UniResponse` from an [adapter](ModelAdapter.md) stream. The final text includes the deltas you may have already displayed. Do not append it a second time.

## Render mixed output

Use `response.images` to collect just the images. To preserve interleaved text and images, render `output_items` in order. These are parts of **one answer**, not alternative candidates.

```python
from amrita_core.types.response import ImageOutput, TextOutput, UniResponse

response = UniResponse(
    output_items=[
        TextOutput(text="Before"),
        ImageOutput(mime_type="image/png", file_id="file_42"),
        TextOutput(text="After"),
    ]
)
assert response.images[0].file_id == "file_42"

for item in response.output_items or []:
    if isinstance(item, TextOutput):
        print(item.text)
    elif isinstance(item, ImageOutput):
        print(item.mime_type, item.file_id)
```

- `ImageOutput` can carry Base64 `data`, a `url` or a provider `file_id`. An image-only answer can be valid even when `content` is empty. Supporting an output type does not enable image generation on a text-only model.
- `response.audios` and `response.files` select audio and file blocks. Treat returned files, URLs and inline payloads as untrusted. Do not log entire blocks or forward media into history by default.
- `model_dump()` excludes `data` on media blocks and `UnknownOutput`. It is not a media backup. Save inline-only images separately and keep a durable reference if you need them later.
- `tool_calls` contains calls for the application to execute. Server-side tool calls and results in `output_items` are **not** instructions to repeat those calls.
- `reasoning_content` is a convenience view. Keep individual reasoning blocks for their signatures and opaque data; never display encrypted payloads.
- `refusal` is a model refusal, not a provider filter. Check `safety` and [metadata](RequestMetadata.md) for blocked or incomplete output. `citations`, `annotations` and `logprobs` depend on the provider and request.

## Read throughput without calculating it

```python
metrics = response.metrics
if metrics.tokens_per_second is not None:
    print(f"{metrics.tokens_per_second:.1f} tokens/s", metrics.tokens_per_second_source)
if metrics.ttft_ms is not None:
    print(f"TTFT: {metrics.ttft_ms:.0f} ms")
```

`ResponseMetrics` uses milliseconds for durations and tokens per second for rates. Missing measurements are `None`, not zero.

| Field | Interpretation |
| --- | --- |
| `tokens_per_second` | Prefer a provider rate, then a rate derived from its generated token count and generation time, then a streaming estimate if available. Check `tokens_per_second_source` before comparing runs. |
| `prompt_tokens_per_second` | Input processing rate, not generation speed. |
| `client_tokens_per_second` | Streaming estimate over the first-to-last output interval. A chunk can contain multiple tokens, so this rate is approximate. |
| `effective_tokens_per_second` | Completion tokens per second of client latency. Includes prefill and network time, unlike decode speed. |
| `latency_ms` | Client elapsed time, including more than generation. Dividing completion tokens by this is not model decode speed. |
| `ttft_ms`, `ttft_source` | Time to first output and its source. Empty events, role changes and usage-only chunks do not count. A non-streaming request without provider TTFT has no local TTFT. |
| `queue_time_ms`, `prompt_time_ms`, `completion_time_ms`, `total_time_ms` | Provider timings when reported. Do not add client latency to these. |
| `is_stream`, `retry_count`, `fallback_count` | Execution mode and attempts visible to Core, not hidden SDK retries. |

`provider` means reported directly (e.g. llama.cpp `timings.predicted_per_second`); `provider_derived` means computed from provider statistics (e.g. Ollama `eval_count` and `eval_duration` in nanoseconds). `estimated` denotes an approximation and `client` a local measurement. `client_latency_ms` and `client_ttft_ms` retain local observations.

## Usage and billing

`response.usage` may be `None`. `UniResponseUsage` reports `prompt_tokens`, `completion_tokens` and `total_tokens`. Do **not** add breakdowns to the totals: reasoning, audio, image, prediction and cached tokens can already be included. `cache_hit` counts reads, `cache_miss` counts misses, and `cache_creation_5m` and `cache_creation_1h` break down `cache_creation`. `server_tool_usage` counts service operations, not tokens. See [BillingRecord](BillingRecord.md) for per-request accounting.

## Configuration and adapter compatibility

- `config.response.collect_metrics` defaults to `True`. Disable it to opt out of framework measurement.
- `config.response.include_raw_response` defaults to `False`. When enabled, `raw_response` may expose the SDK object or a final stream chunk, not a replay of the stream. It is excluded from `model_dump()`. Prefer `metadata.provider_metadata`, `usage.details` and `metrics.details` for specific extensions.
- Existing adapters can still supply `content` and `tool_calls` without `output_items`. Fall back to those fields when no blocks are available. When constructing a response from blocks, omit `content`, `reasoning_content`, `refusal` and `tool_calls` to derive them. Explicit non-`None` values take precedence.
