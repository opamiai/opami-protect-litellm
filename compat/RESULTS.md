# Compatibility results

Plugin 0.2.0 (`opami_guardrail.py`) against real LiteLLM proxies, run on 2026-12-19 with `compat/run.py`, Python 3.12, macOS arm64.
The Opami Protect API and the model are local stand-ins (`fake_protect.py`, `fake_model.py`). No real API and no key was used.
The proxy ran with `OPAMI_ATTACHMENTS=block` and a real Redis (`redis-server`, started by `run.py`) for the conversations and the counters. The provider type is `openai/`, so `/v1/responses` goes to the stand-in's `/v1/responses` route.

| Route | Check | 1.112.9 | 1.113.7 | 1.114.1 | 1.114.2 |
|---|---|---|---|---|---|
| chat | plain answer restored | PASS | PASS | PASS | PASS |
| chat | streamed answer restored, no half label | PASS | PASS | PASS | PASS |
| chat | tool-call arguments restored | PASS | PASS | PASS | PASS |
| chat | streamed tool-call arguments restored | PASS | PASS | PASS | PASS |
| chat | second turn with full history sends only the new text | PASS | PASS | PASS | PASS |
| chat | image refused with OPAMI_ATTACHMENTS=block | PASS | PASS | PASS | PASS |
| chat | image with no text refused with OPAMI_ATTACHMENTS=block | PASS | PASS | PASS | PASS |
| chat | two keys with the same session id do not share labels | PASS | PASS | PASS | PASS |
| chat | streamed response keeps the applied-guardrails header | PASS | PASS | PASS | PASS |
| responses | plain answer restored | PASS | PASS | PASS | PASS |
| responses | streamed answer restored, no half label | PASS | PASS | PASS | PASS |
| responses | tool-call arguments restored | PASS | PASS | PASS | PASS |
| responses | streamed tool-call arguments restored | PASS | PASS | PASS | PASS |
| responses | second turn with full history sends only the new text | PASS | PASS | PASS | PASS |
| responses | image refused with OPAMI_ATTACHMENTS=block | PASS | PASS | PASS | PASS |
| responses | image with no text refused with OPAMI_ATTACHMENTS=block | PASS | PASS | PASS | PASS |
| responses | two keys with the same session id do not share labels | PASS | PASS | PASS | PASS |
| responses | streamed response keeps the applied-guardrails header | PASS | PASS | PASS | PASS |
| responses | previous_response_id, second turn: masked, restored, only new text sent | PASS | PASS | PASS | PASS |
| responses | previous_response_id with litellm_session_id: labels stay distinct | PASS | PASS | PASS | PASS |
| responses | previous_response_id after a streamed first turn: labels stay distinct | PASS | PASS | PASS | PASS |
| mcp | the text of an embedded resource in a result is masked | PASS | PASS | PASS | PASS |
| mcp | a chat or Responses body that claims to be an MCP call is still masked | PASS | PASS | PASS | PASS |
| mcp | an image in a tool result is removed with OPAMI_ATTACHMENTS=block | PASS | PASS | PASS | PASS |
| mcp | a label that was never shown to the model is not restored in a tool call | PASS | PASS | PASS | PASS |
| mcp | arguments restored before the tool, result masked before the model | PASS | PASS | PASS | PASS |
| mcp | structured content of the result is masked too | PASS | PASS | PASS | PASS |
| mcp | a call with no session gets a table of its own and nothing is restored | PASS | PASS | PASS | PASS |
| mcp | another key with the same session id restores nothing | PASS | PASS | PASS | PASS |
| report | counters are written to Redis and the report reads them, with no value | PASS | PASS | PASS | PASS |
| mcp | API down: the tool result is blocked | PASS | PASS | PASS | PASS |
| chat | API down: request fails closed | PASS | PASS | PASS | PASS |
| responses | API down: request fails closed | PASS | PASS | PASS | PASS |
| monitor | the original text goes on, nothing is masked | PASS | PASS | PASS | PASS |
| monitor | streamed chat and Responses go on unchanged | PASS | PASS | PASS | PASS |
| monitor | only new text is sent to the API, the answer is known history | PASS | PASS | PASS | PASS |
| monitor | MCP arguments and result go on unchanged | PASS | PASS | PASS | PASS |
| monitor | the API being down lets the request through (OPAMI_MONITOR_ON_ERROR=allow) | PASS | PASS | PASS | PASS |
| | **Passed** | 38/38 | 38/38 | 38/38 | 38/38 |

`route` is `chat` for `/v1/chat/completions` and `responses` for `/v1/responses`. The versions are 1.114.1 (tested first), the latest patch of the two minor versions before it (1.112.9, 1.113.7) and the latest release on PyPI (1.114.2).

## How the plugin uses LiteLLM

The same code runs on all four versions. What it relies on:

- **Streams (chat and Responses).** A guardrail that overrides `async_post_call_streaming_iterator_hook` gets every stream of these routes (`proxy/utils.py`, the `iterator_overrides` loop; the `apply_guardrail` translation of streams is used only for the `/v1/messages` and A2A call types). LiteLLM's own stream handling for guardrails does not restore tool-call arguments, and for Responses it does not restore text. The plugin restores the deltas itself and holds back a label that is split across two deltas.
- **Requests with no text.** LiteLLM does not call `apply_guardrail` for them, but the unified guardrail calls `async_scan_request_attachments(data, call_type)` on the guardrail for every request before the model (`unified_guardrail.py`, present in all four versions).
- **Who is calling.** The plugin reads the key of the caller from both `metadata` and `litellm_metadata` (`user_api_key_hash`, `user_api_key_token`, `user_api_key`, `user_api_key_api_key`) and the end user from `user_api_key_end_user_id` and `user_api_key_user_id`. On chat completions LiteLLM writes the hash into `metadata` and only the token into `litellm_metadata`; on the Responses API the hash is in `litellm_metadata`. The harness has two callers without a database, through `general_settings.custom_auth` (`compat_auth.py`, written by `run.py`), and checks that key A and key B with the same session id do not share labels.
- **The call id.** `litellm_call_id` is the same in the request phase, the answer phase and the stream hook (checked by logging it on 1.112.9, 1.113.7 and 1.114.2; on 1.114.1 the stream and Responses checks pass, which they could not without it). The plugin keeps what a call needs again under that id and the caller, for five minutes, never in the request metadata.
- **Stream logging.** Overriding the stream hook does not drop the applied-guardrails response header (checked on every version) and the plugin writes the guardrail's own log entry for the stream with `add_standard_logging_guardrail_information_to_request_data` (checked by calling it on 1.112.9 and 1.114.2; the guardrail's log entry in a database was not read).
- **Responses ids.** `request_data['response'].id` is the response id at answer time. For a streamed answer the id is in the `response.created` event. The id the client holds is an encryption of it, different each time. `litellm.proxy.hooks.responses_id_security.decrypted_response_id` maps every encryption back (present in all four versions). Lifecycle hooks such as `async_pre_call_hook` are not called on a guardrail that implements `apply_guardrail`, so the plugin uses none.

- **MCP.** `pre_mcp_call` and `post_mcp_call` guardrails are run by `ProxyLogging` in all four versions (the translation handler `proxy/mcp_server/guardrail_translation/handler.py` hands `apply_guardrail` the arguments as `texts` with `input_type` request, and the result as `texts` with `input_type` response). The guardrail's `supported_event_hooks` must list the MCP hooks, or LiteLLM does not call it. For a call the request data is a synthetic request with `mcp_tool_name`; the result phase gets the call's `model_call_details` (it holds `litellm_params`, where the session id and the key hash of the call are). The request and the result phase are tied to one call through the log object, not through a call id the plugin keeps. The harness calls the proxy's REST route `/mcp-rest/tools/call` against a small MCP server over streamable HTTP (`fake_mcp.py`).
- **Health request.** `fake_protect.py` answers `GET /readyz`, which the plugin sends (no key) to confirm that a 5xx or a connection error means the API is down. The outage paths of that rule are covered by the unit tests, not by the proxy runs.
- **Monitor mode** is run as a second proxy start per version (`run.py --monitor`, `OPAMI_MODE=monitor`), also with the real Redis.

## Limits that remain

- The streamed text of `/v1/messages` goes through `apply_guardrail`, not the streaming hook. Not tested here.
- Only the `openai/` provider type was tested for `/v1/responses`. A provider that LiteLLM bridges to chat completions may give other response ids.
- `OPAMI_MCP_RESTORE` with a list is covered by the unit tests only: the proxy runs use the default `all`.
- The `/mcp` transport (streamable HTTP and SSE clients) was not run: only the REST route. A session id on that transport is not tested.
- Python: only 3.12 was run against LiteLLM. The unit tests run on 3.10 to 3.13 in CI.
- One Redis version only (the local `redis-server`, 8.x), no cluster and no Redis below 6.2. The unit tests exercise the store logic with a fake.
- After a gateway restart in memory mode, or after the conversation's time limit, a `previous_response_id` finds nothing: labels start again at `[PERSON_1]` and the model may see one label for two people. Use Redis, or send `litellm_session_id`.

## Run it

```shell
uv venv --python 3.12 compat/.venvs/1.114.1
uv pip install --python compat/.venvs/1.114.1/bin/python "litellm[proxy]==1.114.1" httpx cryptography
compat/.venvs/1.114.1/bin/python compat/run.py
```

## Anthropic Messages route (21 Dec 2026, LiteLLM 1.113.6)

Same rig, Python 3.13, macOS arm64, with a model `anthropic/fake-model` pointed at the stand-in's `/v1/messages`. All 33 other checks of the protect run and the 5 checks of monitor mode passed on 1.113.6 too.

| Route | Check | 1.113.6 |
|---|---|---|
| messages | plain answer restored | PASS |
| messages | streamed answer restored, no half label, events in order | PASS |
| messages | tool_use input restored | PASS |
| messages | streamed tool_use input restored | PASS |
| messages | second turn after a streamed answer sends only the new text | PASS |
| messages | API down: request fails closed | PASS |

With the plugin of 0.2.0 the three streamed checks fail: the answer and the tool input reach the client with their labels.
