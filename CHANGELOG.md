# Changelog

## 0.1.0 - 2026-12-19

First release.

- LiteLLM guardrail `opami_guardrail.OpamiProtect`: masks private data before the model call, restores it in the answer, streamed answers and tool-call arguments included.
- One label per person, company or project for the whole conversation. The label table and the masked messages stay in the gateway, in memory or in your Redis (encrypted).
- Only new text is sent to Opami Protect. The model's own answers are never sent.
- `OPAMI_ATTACHMENTS=block` refuses requests that carry a file or an image.
- Conversations are kept apart per LiteLLM key (and per end user when the application names one). A request with no key is found by its exact history only.
- Streamed answers and streamed tool-call arguments are restored on chat completions and the Responses API, with no half label. `previous_response_id` continues the conversation it names.
- One deadline (`OPAMI_DEADLINE`) for all the API calls of a request.
