# Changelog

## 0.2.3 - 2026-12-28

**Fixes a fail-open. Upgrade.**

- **A wrong setup could leave the gateway running without masking.** This affects 0.2.2 and earlier when the API key is missing or a setting is not valid. LiteLLM now does not start. If you run an older version, upgrade, or send a test request and check that the model receives labels.
- A `mode` without `pre_call` also masked nothing. It now stops the start. With `mode` set by tag, the `default` and every tag need `pre_call`.
- Names of 1 or 2 characters outside plain Latin text (Chinese, Japanese, Korean) are now masked in tool arguments, tool outputs, documents and MCP results. In 0.2.2 they went to the model as typed in tool arguments and MCP results.
- Now masked: on `/v1/responses`, the tool calls and tool outputs sent back as history, of every type (function, custom, MCP, shell, local shell, apply patch and others): all their text except the item's own types, ids, names and statuses and file or image contents (field names are not masked); on chat, the input of custom tool calls; on `/v1/messages`, text documents and search results, also inside a tool result. Before, they reached the model as typed.
- LiteLLM searched documents and ran tools on its own, and gave the model what came back unmasked. Such requests are now refused (see below).
- A number that is not above 0 and a base URL that is not `http(s)` stop the start. A wrong API key or a wrong address still shows at the first request.
- Redis: an address with an unencoded `@` is refused, and Redis errors name only their type.
- With two or more uvicorn workers a gateway that does not start ends with exit code 0: use the restart rule `always`.
- While the gateway is running, a guardrail with a wrong setup refuses its requests instead of stopping the gateway.
- Before, `breaker: off` in `config.yaml` was ignored. Now it counts.
- README: the routes where LiteLLM calls no guardrail, so text goes out unmasked, and what adding the plugin over LiteLLM's API does.
- README: a list of what the plugin does not check, and advice to set addresses and the key as environment variables.
- README: "Nothing is stored at Opami" was too much. Opami keeps no text; it logs request facts: time, size and status.

### Requests that are refused now

Check before you upgrade. Monitor mode does not refuse these.

- `file_search`, also OpenAI's own: we cannot check what it finds. Instead, search in your application and send the text in the request.
- `vector_store_ids`, on a request, on a tool or in a model's settings. Instead, remove it and send the text you need in the request.
- Web search from every provider while `websearch_interception` is on for any provider, also `web_search_options`. Instead, turn the interception off, or search in your application.
- MCP tools the proxy runs itself, without `post_mcp_call` in `mode`. Instead, add `post_mcp_call` (the tool receives labels, not the real values, as in 0.2.2), or run the tool in your application.
- The `code_interpreter` tool while `code_interpreter_interception` is on. Instead, turn the interception off, or run the code in your application.
- LiteLLM skills (not tested, they need a code sandbox). Instead, run the code in your application.
- Your own `fallbacks` that hold anything but model names (a name, or `{"model": "..."}`). Instead, name the fallback models only, or set fallbacks in the proxy config.

LiteLLM also does not start now (a guardrail added while it runs refuses every request instead):

- With no API key, or one with a space, a line break or a non-ASCII character. Set the key as Opami gave it.
- With a setting it cannot have: an unknown choice, a number that is not above 0, a base URL that is not `http(s)`, a Redis address that cannot be read or has an unencoded `@`. Fix the value the log names (write `@` as `%40`).
- With a `mode` without `pre_call`, by tag in the `default` or in any tag. Add `pre_call`.

### Known limits

- Real values come back in the arguments of function tool calls, and of custom tool calls when the answer is not streamed. Shell, local shell and apply-patch calls, and streamed custom tool calls, keep the labels, as in 0.2.1: an agent that runs them runs the labels, so a shell command would run with `[PERSON_1]` in it. The history of these calls and their outputs is masked now, so a coding agent can see labels there and write them into its next command or patch.

## 0.2.2 - 2026-12-28

- **The caller gets their own spelling back.** Before, a label was always restored to the first spelling seen, so a longer name from the system prompt ("Ana Silva") could replace the one the user typed ("Ana"). Now a label is restored to the first spelling that stands in a user message, else to the first one in another text the caller can see (assistant, tool), remembered for the conversation. Names in Chinese, Japanese and Thai running text are found too. Streamed answers and tool call arguments follow the same rule.
- New setting `OPAMI_HIDE_SYSTEM_VALUES` (`hide_system_values`), `off` by default: `on` leaves the label for a value that stands only in the system or developer prompt.
- MCP tool call arguments are restored as before by default; with the setting on they follow the same rule as answers.

## 0.2.1 - 2026-12-21

- **Anthropic Messages API (`/v1/messages`), the route Claude Code uses:** streamed answers are now restored, text and tool input, with the same holdback as on the other routes, from the raw server-sent event bytes LiteLLM passes on (frames, labels and characters can be cut anywhere between two reads). What a content block holds back is released just before its `content_block_stop`. Before, LiteLLM ran its own check-only path for these streams and the answer reached the client with its labels. The plugin now sets LiteLLM's `mask_response_content`, which is what makes LiteLLM hand it these streams.
- Thinking blocks are passed on unchanged: the provider signs them.
- README: a Claude Code section. With a claude.ai subscription set `skip_system_message_in_guardrail: true`, or Anthropic refuses every request with a bare 429.
- `compat/`: an Anthropic Messages route (6 checks) in `run.py`, and `/v1/messages` in `fake_model.py`.

## 0.2.0 - 2026-12-19

**Upgrading from 0.1.0:** conversations stored by 0.1.0 are not found by 0.2.0 (the key format and the identity changed). They are ignored and expire by `OPAMI_CONVERSATION_TTL`; running conversations start again from `[PERSON_1]` and their history is billed again. Upgrade when the gateway is idle, or wait for the TTL. The Redis lock timeout is now 60 seconds (it was 130), because it follows the deadline.

Changed defaults:

- `OPAMI_DEADLINE` is now 30 seconds (it was 100). For the old value, set `OPAMI_DEADLINE=100`.
- A connection to the API that cannot be opened fails after 3 seconds (`OPAMI_CONNECT_TIMEOUT`), separately from the read timeout.

If Opami is slow or down:

- A circuit breaker per process: after 5 failures in a row (network errors, timeouts, 5xx) calls stop for 30 seconds and fail at once, then one call tests the API. `OPAMI_BREAKER=off` turns it off.
- `OPAMI_ON_ERROR=block|allow` (default `block`). `allow` sends a request unmasked when Opami cannot be reached, only for availability failures, with a warning per request and a `failed_open` counter.
- Every API call sends `User-Agent: opami-protect-litellm/<version>`.

Review fixes:

- An MCP call is recognised from what LiteLLM does (the MCP event it asks the guardrail about, or the call type of its own log object), not from keys in the request body.
- The caller is read only from what LiteLLM writes after authentication, never from the top of the request body. Keys are built from length-prefixed parts and identifiers are cleaned and capped.

Review fixes, second round:

- `pre_mcp_call` restores only labels that were shown to the model in the conversation. New `OPAMI_MCP_RESTORE=all|none|<names>` limits which tools receive real values (`server/tool`, `server/*`, `*/tool`, matched exactly against LiteLLM's own record of the call). A label that only appears as literal text in a tool result is never restored.
- A tool result that belongs to no conversation is masked in a label namespace of its own and never restored.
- Monitor mode keeps no label table, no answers and no shown labels, only the fingerprints of texts it has seen.
- Counters are added up in memory and written to Redis in the background with `HINCRBY`; the model and key names in rows are cleaned, capped and bounded to 500 rows a day.
- A result is refused when it carries the details of an MCP call but no state for it, or when LiteLLM lacks a hook the plugin needs (in protect mode). The text of an embedded text resource in a result is masked; images, audio and binary resources follow `OPAMI_ATTACHMENTS`.
- A 5xx or a connection error counts as the API being unreachable only when `GET /readyz` fails too; otherwise it is a refusal for that request and moves nothing. A recovery probe that meets a 429 is refused, not let through. `OPAMI_ON_ERROR=allow` is refused with `OPAMI_BREAKER=off`.
- Monitor mode and protect mode no longer read each other's records, so a conversation that moves from monitor to protect mode starts again instead of receiving empty strings.
- The background counter writer ends with its guardrail (`close()` stops it), and the request objects noted for an MCP event are dropped after a minute.
- Only a failure to reach the API (connection, 5xx) can be let through by `OPAMI_ON_ERROR=allow`, and only that counts toward the breaker, once per request. `OPAMI_ALLOW_MAX_SECONDS` bounds a long outage.

New in 0.2.0:

- MCP traffic: with `pre_mcp_call` and `post_mcp_call` in `mode`, labels in the arguments of an MCP tool call are put back to the real values before the tool, and the result of the tool is masked before it goes to the model, with the conversation's table when the call names its session. A call that cannot be tied to a conversation gets a table for that call only.
- Monitor mode (`OPAMI_MODE=monitor`): detects and counts, sends the original text on, restores nothing. `OPAMI_MONITOR_ON_ERROR=allow|block` sets what happens when Opami Protect fails.
- Counters in both modes: per UTC day, key, model and direction, numbers only, kept 100 days in the store.
- `python -m opami_guardrail report` and the `opami-protect-report` command: a plain text, HTML or JSON report from the counters in Redis.
- The caller is now identified by the value of its key, not by the name of the field it sits in. With no end user set, the same key is the same caller on chat, on the Responses API and on an MCP call. When the application sets an end user, the MCP call must carry the same end user to find the conversation; otherwise it belongs to none.

## 0.1.0 - 2026-12-19

First release.

- LiteLLM guardrail `opami_guardrail.OpamiProtect`: masks private data before the model call, restores it in the answer, streamed answers and tool-call arguments included.
- One label per person, company or project for the whole conversation. The label table and the masked messages stay in the gateway, in memory or in your Redis (encrypted).
- Only new text is sent to Opami Protect. The model's own answers are never sent.
- `OPAMI_ATTACHMENTS=block` refuses requests that carry a file or an image.
- Conversations are kept apart per LiteLLM key (and per end user when the application names one). A request with no key is found by its exact history only.
- Streamed answers and streamed tool-call arguments are restored on chat completions and the Responses API, with no half label. `previous_response_id` continues the conversation it names.
- One deadline (`OPAMI_DEADLINE`) for all the API calls of a request.
