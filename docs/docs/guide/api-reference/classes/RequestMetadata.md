# RequestMetadata

Read `metadata` on a [UniResponse](UniResponse.md) for request identity, provider details and termination state. Unavailable optional fields are `None`.

## Three distinct IDs

| Field | Use |
| --- | --- |
| `request_id` | Core request identifier. Defaults to a generated UUID. |
| `original_request_id` | Provider HTTP trace ID for diagnosing API requests. |
| `response_id` | Provider response object ID such as `resp_…`, `chatcmpl_…` or `msg_…`. `previous_response_id` can link to an earlier response. |

## Origin and timing

- `provider` identifies the service; `adapter` identifies the protocol implementation. Several providers can share an adapter. `preset_name` identifies the preset.
- Compare `requested_model` with the returned `model` (default `"__NOT_GIVEN__"`). Additional optional fields include `model_version`, `system_fingerprint` and `service_tier`.
- `created_at` and `completed_at` are timestamps. For elapsed client time see `response.metrics`. Check `provider_metadata` for provider-specific extensions.

## Status and termination

`status` describes the request; `stop_reason` describes why generation stopped. A completed request can return `tool_use` even though the agent still has work to do. Inspect `raw_stop_reason` and `incomplete_details` for diagnostics: `incomplete` does not always mean a token limit.

| `stop_reason` | Meaning |
| --- | --- |
| `end_turn`, `stop_sequence` | Natural completion or a matched stop sequence. `stop_sequence` can hold the actual sequence. |
| `max_tokens`, `context_length` | Generation limit or context window exceeded. |
| `tool_use`, `pause_turn` | Tool request or paused turn. |
| `refusal`, `content_filter` | Model refusal or provider filtering. |
| `malformed_tool_call`, `resource_exhausted` | Invalid tool call or insufficient resources. |
| `other` | Unrecognized stop reason. |
