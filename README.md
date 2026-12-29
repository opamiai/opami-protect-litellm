# Opami Protect for LiteLLM

A plugin for the [LiteLLM gateway](https://docs.litellm.ai). It replaces private and sensitive data with labels such as `[PERSON_1]` before a request reaches the model, and puts the real values back in the answer.

What it does:

- **One label per person, company or project for the whole conversation.** `[PERSON_1]` in the first message is the same person in the twentieth, from the first call to the last.
- **What the conversation already knows is masked the same way everywhere.** A name seen once keeps its label in every later message, even when the detector types it differently that time or misses it.
- **Short forms follow the full name.** "Marta" takes the label of "Marta Kowalczyk", "Mr Solberg" that of "Henrik Solberg", when exactly one known name matches. If two names match, the short form gets a label of its own.
- **Answers come back with the real values**, streamed answers included, and so do the arguments of function tool calls (not of every kind of tool call, see Limits).
- **Only new text is sent to Opami Protect.** Messages the plugin has already masked are served from its memory, and the model's own answers are never sent. You are billed for new text, with one exception: a request with no text in a user or assistant message, but with a system prompt or tool result beside a document or tool call, has that document or tool call sent, and billed, twice.
- **Opami keeps no text. It logs request facts: time, size and status.** The table of labels and the masked messages stay in your gateway: in memory, or encrypted in your own Redis. With each new text the plugin sends the conversation's table to the Opami Protect API, which names the labels and returns the updated table. The API keeps no text of it.

It does not catch everything, and we show how much on [OpamiBench](https://bench.opami.ai/opamibench/). Labels are pseudonymisation, not anonymity: what the detector misses stays in the text, and the rest of the text can still identify a person.

## Routes that send your text unmasked

The plugin works only where LiteLLM runs guardrails: chat completions, messages, responses, completions and the other routes it guards. **On these routes LiteLLM never calls it, and your text goes to the provider as typed:**

- token counting: `/v1/messages/count_tokens`, `:countTokens`, `/utils/token_counter?call_endpoint=true`, `/v1/responses/input_tokens`. Coding tools may call these on their own.
- pass-through: `/anthropic/*`, `/openai/*` and the other provider pass-through routes
- `/v1/moderations` and image generation
- `/v1/responses/compact`
- vector store search

**Documents and tools LiteLLM runs itself.** LiteLLM can search your documents and run MCP tools on its own, and give what comes back to the model. In protect mode the plugin refuses a request that has any of these:

- `vector_store_ids`: on the request, on any tool whatever its type, or in the model's settings in `config.yaml`
- a `file_search` tool, on the request or in the model's settings, also one the provider runs itself: we cannot check what it finds
- an MCP tool this proxy runs itself (`"server_url": "litellm_proxy/..."`, or the address of one of its own MCP servers) while `post_mcp_call` is not in the `mode`
- web search, when `websearch_interception` is on (also `web_search_options`)
- the `code_interpreter` tool, when `code_interpreter_interception` is on
- a LiteLLM skill (`container.skills` with a `litellm_skill_` id, or the `litellm_code_execution` tool). We could not test skills, because they need a code sandbox, so the plugin refuses them

- your own `fallbacks` (also `context_window_fallbacks` and `content_policy_fallbacks`) that hold anything but model names

It looks for the tools in `tools`, in `extra_body`, and in `input` items of type `additional_tools` or `configuration_update`. MCP tools the proxy runs are allowed with `post_mcp_call` in `mode`, which masks their results. Such a tool receives labels (`[PERSON_1]`), not the real values. Real values reach only tools that your own application runs, or calls through the gateway (see "MCP tool calls").

To switch off most of them, give your applications [virtual keys](https://docs.litellm.ai/docs/proxy/virtual_keys) that name the routes they may call (this needs LiteLLM's database). The master key is not limited by this.

```shell
curl http://localhost:4000/key/generate -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" \
  -d '{"allowed_routes": ["/v1/chat/completions", "/v1/messages", "/v1/responses"]}'
```

Tested on LiteLLM 1.115.1: such a key gets `403` on `/utils/token_counter`, `:countTokens`, pass-through, moderations, image generation and vector store search. It **still reaches** `/v1/messages/count_tokens`, `/v1/responses/input_tokens` and `/v1/responses/compact`, because they sit under allowed paths, and `disable_token_counter: true` did not stop them either. Block those three in a reverse proxy in front of LiteLLM (not tested by us).

## What the plugin does not check

**This list names what we know of, and is not complete.** LiteLLM gives the plugin the text of messages, not every field. These go to the model as typed, so put no personal data there:

- tool descriptions and schemas, and response format schemas
- `user`, `stop`, `prediction`, a message's `name`, the search location, `suffix` on completions, `documents` on rerank
- `extra_body` and prompt variables
- reasoning and thinking blocks, reasoning summaries, `reasoning_content`, `refusal`
- on chat, the arguments in the old `function_call` field
- on `/v1/messages`, the query of a `server_tool_use` block
- on `/v1/messages`, what the provider's own tools send and return (code execution, web search and fetch, `compaction`)
- citations and annotation titles, and tool definitions in the `input` of `/v1/responses`
- field names in tool items (their values are masked), and the name of an attached file

This list names what we know of. It is not complete: a field or item type that is not text of a message or a result of your own tools may go to the model as typed.

On `/v1/responses`, the tool calls and tool outputs sent back as history are masked, of every type: all their text except types, ids, names, statuses and file or image contents.

A LiteLLM administrator can switch the plugin off for a key or a team (`disable_global_guardrails`, `opted_out_global_guardrails`). LiteLLM then says nothing, and that traffic is not masked.

## A wrong setup stops the gateway

These stop LiteLLM at start, with a line in the log that says which:

- no API key, or a key with a space, a line break or a non-ASCII character
- a value a setting cannot have, in `config.yaml` or the environment: a word that is not one of its choices, a number that is not above 0, a base URL that is not `http://` or `https://`, a Redis address that cannot be read
- a `mode` without `pre_call`, because text is masked at `pre_call` only. With `mode` set by tag, the `default` and every tag need `pre_call`; tags need LiteLLM Enterprise, and without a licence every request fails with `500`

Before 0.2.3 LiteLLM skipped the plugin on a missing key or a wrong value and served every request unmasked.

**These show only at the first request:** a wrong API key, a wrong address that looks right, a Redis that cannot be reached. The requests are refused. One exception: with `OPAMI_ON_ERROR=allow` a wrong API address counts as Opami being unreachable, and requests go to the model unmasked.

**These are not noticed:** a misspelled setting name is ignored. So send a test request after a change.

With two or more uvicorn workers the gateway that stops this way ends with **exit code 0**. Use the restart rule `always` (not `on-failure`), or watch the health route.

While the gateway is running it is never stopped. A guardrail added or changed over LiteLLM's API with a wrong setup stays in place and **refuses every request it is asked about**, until it is fixed or deleted.

Add this guardrail in `config.yaml`. Adding it over LiteLLM's API or UI is different:

- On LiteLLM 1.114.2 and, going by its code, earlier versions, the API answers `200` but never loads the plugin: **requests go to the model unmasked.**
- On 1.115.1 the API refuses it with `400`, unless `config.yaml` lists it under `custom_guardrail_classes: ["opami_guardrail.OpamiProtect"]`. Then it works as described above.

LiteLLM also skips any guardrail whose own fields it cannot read, before the plugin is called, and logs `Skipping guardrail`. A guardrail with `default_on: false` runs only for requests that name it.

## Install

1. Install the package in the environment that runs LiteLLM:

   ```shell
   pip install opami-protect-litellm
   ```

   For more than one gateway worker, add Redis: `pip install "opami-protect-litellm[redis]"`.
   The package needs Python 3.10 or later and LiteLLM 1.112 or later.

2. Set your key:

   ```shell
   export OPAMI_API_KEY="opk_..."
   ```

3. Add the guardrail to `config.yaml`:

   ```yaml
   guardrails:
     - guardrail_name: "opami-protect"
       litellm_params:
         guardrail: opami_guardrail.OpamiProtect
         mode: [pre_call, post_call]
         api_key: os.environ/OPAMI_API_KEY
         default_on: true
   ```

4. Start LiteLLM as usual.

Both modes are needed: `pre_call` masks the request, `post_call` restores the answer.

**With Docker,** or when you cannot install packages, copy `opami_guardrail.py` from this repository next to your `config.yaml` instead, and mount it:

```shell
-v $(pwd)/opami_guardrail.py:/app/opami_guardrail.py
```

The image needs `httpx` and `cryptography` (LiteLLM already ships both), and `redis` if you set `OPAMI_REDIS_URL`.

## Options

Set these as environment variables on the gateway. Do not write `redis_url`, `api_base` or the key into `config.yaml`: LiteLLM shows values from that file to signed-in users in its guardrail list, a password inside an address included.

| Variable | Default | What it does |
|---|---|---|
| `OPAMI_API_KEY` | none | Your Opami Protect API key. Required. |
| `OPAMI_REDIS_URL` | not set | A Redis address, for example `redis://redis:6379/0`. Set it when you run more than one gateway worker or machine. |
| `OPAMI_CONVERSATION_TTL` | `3600` | Seconds a conversation's labels and cache are kept after its last request. |
| `OPAMI_EXCLUDE` | not set | Types of data to leave unchanged, separated by commas. |
| `OPAMI_MODEL` | `protect-v1` | The detection model. |
| `OPAMI_BASE_URL` | `https://api-protect.opami.ai` | The API address. |
| `OPAMI_CONCURRENCY` | `4` | Calls to the API this gateway process makes at the same time. |
| `OPAMI_DEADLINE` | `30` | Seconds the calls to the API of one request may take, all together, retries included. Beyond it the request is refused. |
| `OPAMI_CONNECT_TIMEOUT` | `3` | Seconds to open a connection to the API. |
| `OPAMI_BREAKER` | `on` | `on` stops calling the API for 30 seconds after 5 requests in a row could not reach it, then lets one request through to test it. `off` always tries. |
| `OPAMI_ALLOW_MAX_SECONDS` | `300` | With `OPAMI_ON_ERROR=allow`: after the breaker has been open this long, requests are refused again until the API answers. |
| `OPAMI_HIDE_SYSTEM_VALUES` | `off` | `on` keeps the label for a value that stands only in the system or developer prompt, instead of putting the value into the answer. See Limits. |
| `OPAMI_MCP_RESTORE` | `all` | Which MCP tools your application calls through the gateway may receive real values in their arguments: `all`, `none`, or a comma list of `server/tool`, `server/*` and `*/tool`. See "MCP tool calls". |
| `OPAMI_ON_ERROR` | `block` | What protect mode does when Opami cannot be reached. `block` refuses the request. `allow` sends it to the model **unmasked**. See "If Opami is unreachable". |
| `OPAMI_MODE` | `protect` | `protect` masks and restores. `monitor` detects and counts, and sends the original text on. See "See what leaves first". |
| `OPAMI_MONITOR_ON_ERROR` | `allow` | Monitor mode only: what to do when Opami Protect fails. `allow` lets the request through, `block` refuses it. |
| `OPAMI_ATTACHMENTS` | `allow` | What to do with a request that carries a file or an image: `allow` lets it through unchanged, `block` refuses the request. See Limits. |

## See what leaves first (monitor mode)

If you are not ready to mask, first look at what private data goes through your gateway. In monitor mode the plugin asks Opami Protect about each new text as in protect mode, counts what it finds, and sends the **original** text on. It masks nothing and restores nothing.

```shell
export OPAMI_MODE=monitor
export OPAMI_REDIS_URL=redis://redis:6379/0   # the counters are read from Redis
```

- **What it keeps.** No label table, no model answer, no list of labels shown. It keeps, for the conversation, the fingerprint of each text it has already sent for detection (an HMAC keyed with your Opami API key: it holds no text, and only someone with that key could confirm a guess; it also shows how many messages a conversation has), so a history that is sent again each turn is not sent to Opami again, and not counted twice. MCP results are checked and counted, and nothing of them is kept. So monitor mode stores less than protect mode. What monitor mode wrote is never read in protect mode: switching a running conversation to protect mode starts it again.
- **If Opami Protect fails**, monitor mode lets the request through by default (`OPAMI_MONITOR_ON_ERROR=allow`): monitoring must not take a gateway down. Set `OPAMI_MONITOR_ON_ERROR=block` if you want the request refused instead. The report counts both. `OPAMI_ON_ERROR` is not used in monitor mode.
- **Files and images** are not refused in monitor mode, whatever `OPAMI_ATTACHMENTS` says.
- **The counters** exist in both modes. What is stored, exactly: per UTC day, one row for each combination of key, model and direction (`request`, `tool_result`), with whole numbers: requests checked, requests with private data, details found per type of private data (the type names of the API, such as `contact.email`), characters sent to Opami Protect, characters of private data found, requests refused, errors let through, requests sent on unmasked. The row names are the key's alias (a name you gave the key in LiteLLM) or the first 8 characters of its hash, and the model name as LiteLLM knows it (`other` when LiteLLM's model names can be read and it is not one of them, `mcp` for tool results). No text, no value, no sample. At most 500 rows a day per gateway process; the rest are counted in one row `other`. They are kept for 100 days.
- **Where they are written.** Each gateway process adds the numbers up in memory and writes them to Redis every few seconds in the background (one hash per day, `HINCRBY` per number, with an expiry), so no request waits for Redis. A write that fails or takes more than 3 seconds is dropped, with one warning a minute at most, and a last write is tried when the gateway stops. The row names are encrypted in Redis. Without Redis the counters stay inside the gateway process.
- **The report** is read from Redis:

  ```shell
  python -m opami_guardrail report --days 7                       # text, to the screen
  python -m opami_guardrail report --days 7 --format html --out weekly.html
  opami-protect-report --days 7 --format json                      # the same command, installed with the package
  ```

  It needs `OPAMI_REDIS_URL` and `OPAMI_API_KEY` set to the values of the gateway. Without Redis the counters live inside the running gateway process, LiteLLM gives a guardrail no clean way to serve a route, and no report can be made from them: monitor reports need Redis.

A cron line for a weekly report on Monday morning:

```shell
0 7 * * 1  OPAMI_REDIS_URL=redis://redis:6379/0 OPAMI_API_KEY=... python -m opami_guardrail report --days 7 --out /var/reports/opami-$(date +\%F).txt
```

A sample, made from invented counters:

```text
Opami Protect report: 2026-12-13 to 2026-12-19 (7 days)

Requests checked:                 3,970
Requests with private data:       972 (24.5%), +11.1 points against the period before (13.4%)
Private details found:            2,716, +145% on the period before (1,110)
Sent for detection:               4,490,000 characters
Requests refused:                 2
Errors let through (monitor):     0
Sent on unmasked, Opami down:     0

Most common types of private data
     1,606  person.name.full
       812  contact.email
       164  contact.phone
       134  finance.iban

By key
                                requests  with data   share   details
  sales-bot                        1,560        782   50.1%     2,451
  support                          2,410        190    7.9%       265

By model
                                requests  with data   share   details
  gpt-4o                           1,180        402   34.1%     1,311
  mcp                                380        380  100.0%     1,140
  gpt-4o-mini                      2,410        190    7.9%       265

By direction
                                requests  with data   share   details
  request                          3,590        592   16.5%     1,576
  tool_result                        380        380  100.0%     1,140

What masking would have changed
  Masking would send no more text than this report: the 4,490,000 characters were already sent to Opami Protect for detection. It would have kept 41,100 characters of private data (2,716 details) away from the models.
```

## MCP tool calls

**Tools the proxy runs itself** (`server_url: litellm_proxy/...` in a model request) receive labels (`[PERSON_1]`), not the real values. 0.2.2 did the same. Their results are masked with `post_mcp_call`. What follows about real values is about MCP calls your own application sends through the gateway.

**Read this first.** Restoring the arguments of a tool call means **the tool receives real personal data**. The model writes the arguments with labels (`[PERSON_1]`), and the plugin puts the real values back before the tool runs. A model that has been manipulated by text in a document, a web page or a tool result can ask for a tool to be called with labels, and the plugin will then hand the real values to that tool. Limit restoring to tools you trust and could give that data to anyway. `OPAMI_MCP_RESTORE` is the server-side control:

| `OPAMI_MCP_RESTORE` | What it does |
|---|---|
| `all` (default) | Every MCP tool your application calls may receive real values in its arguments. |
| `none` | No tool does: labels stay in the arguments as they are. Results are still masked. |
| `crm/lookup_customer,wiki/*,*/search` | Only what is listed. `server/tool` is one tool of one server, `server/*` is a whole server, `*/tool` is a tool of that name on any server. No other form is accepted, and a bad entry stops the gateway at start. |

The tool and the server are taken from LiteLLM's own record of the call it is about to run, never from the request body, and the match is exact on both names (`a_b/c` and `a/b_c` are different tools). If LiteLLM's record cannot be found, nothing is restored.

Even then, only labels that were shown to the model somewhere in this conversation are restored (chat restores the labels shown in the request it answers; the tool call can come in a later request). A label that is in the table but was never shown, or that only appears as literal text in a tool result, stays as it is.

LiteLLM can proxy MCP servers and run guardrails on that traffic. Add the two MCP modes:

```yaml
guardrails:
  - guardrail_name: "opami-protect"
    litellm_params:
      guardrail: opami_guardrail.OpamiProtect
      mode: [pre_call, post_call, pre_mcp_call, post_mcp_call]
      api_key: os.environ/OPAMI_API_KEY
      default_on: true
```

- **Before the tool (`pre_mcp_call`):** see above. Nothing is sent to Opami Protect for this.
- **After the tool (`post_mcp_call`):** every text block of the result, and every string in its structured content, is masked with the conversation's table before it goes back to the model. This is new text and is billed once. If Opami Protect cannot be reached the result is withheld and the call fails. The tool has already run by then: only its result is held back.
- **How the plugin knows a call is an MCP call:** from what LiteLLM does, never from the request body. LiteLLM asks the guardrail whether to run for the `pre_mcp_call` or `post_mcp_call` event, naming the request object, and the plugin notes that object. A chat or Responses body that carries `mcp_tool_name`, `call_type` or similar keys is masked like any chat request.
- **Which conversation:** an MCP call carries no conversation of its own. The plugin ties it to a conversation by the session id the call names (`litellm_session_id`, the same value you send on the chat requests), under the same LiteLLM key and end user. The key and the end user are read from the fields LiteLLM writes, on both paths. If the call finds no such conversation, it belongs to none.
- **A call that belongs to no conversation** (no session id, an unknown key, an end user that differs from the chat's): the result is masked with a table that lives for that call only, and its labels get a namespace of their own (`[PERSON_c9f2_1]`). Such a label is never restored to anyone's value, in an answer or in a tool call. Nothing is restored in the arguments. Send the session id on the MCP call to get one table for the chat and the tools.
- **If LiteLLM changes inside:** at start the plugin checks the hooks it needs and logs one ERROR line when one is missing, and in protect mode it then refuses MCP results. A result that looks like an MCP result but cannot be tied to a call is refused, never passed on untouched.
- **Checked** through the proxy's REST route for tool calls (`/mcp-rest/tools/call`), with `litellm_session_id` in the body, on the four LiteLLM versions below. The `/mcp` transport runs the same LiteLLM hooks; we did not run the session id through it.
- **LiteLLM versions:** all four tested versions run `pre_mcp_call` and `post_mcp_call` guardrails. On a LiteLLM that does not, the plugin logs a warning at start and MCP traffic is not covered.
- **Text resources in a result:** LiteLLM gives a guardrail only the plain text blocks, so the text of an embedded resource is masked through the hook LiteLLM calls with the whole result, as any result text is. If that fails (the API is down, say) the block is replaced by a short text: it never goes on unmasked. Links to resources (the tool names a URI only) carry no text to mask.
- **Images, audio, files and binary resources in a result:** LiteLLM gives a guardrail only the text of a result. With `OPAMI_ATTACHMENTS=block` the plugin replaces such a block with a short text (through the hook LiteLLM calls with the result's content); with `allow` it goes on. The descriptions and schemas of MCP tools are passed as they are. Strings of 1 or 2 plain Latin letters or digits in a result are not masked. A result whose structured content has a key or a number that a masking rule matches is refused by LiteLLM. `during_mcp_call` is not used.

## Conversations

The plugin needs to know which requests belong together.

- **Send a conversation id.** LiteLLM's own field does it: add `"litellm_session_id": "<your id>"` to the request body. Use one id per conversation. This is the reliable way, and the only one that works when your application shortens the history or sends only the new turn.
- **Without an id,** the plugin recognises a conversation by its own history: a request that starts with all the messages of an earlier request continues that conversation. This works for applications that resend the full history each turn. If the history is shortened or edited, the plugin sees a new conversation: labels start again and the text counts as new.

**Who is kept apart.** The plugin keeps the conversations of different LiteLLM keys apart: a conversation is found only with the key that made it, so key A and key B can send the same session id, or A's response id, and never see each other's labels. It does not keep apart two end users who share one key and send the same session id, or a response id that one of them knows. If your application passes an end-user id (the OpenAI `user` field, or LiteLLM's end user), that id is part of the conversation's identity too, and two end users of one key are kept apart. This holds only when your application sets that id: a client that can choose its own id is not kept apart by it. Otherwise, treat one key as one trust domain. A request that carries no key at all (authentication switched off) is found only by its exact history: a session id or a response id it names is not honoured, and the gateway logs one warning. Only labels that a request showed to the model are put back in its answer: a label from another request, or one a user typed by hand, stays as it is. Inside one conversation, a short form such as a first name takes the label of the one full name that it matches there, so a first name can pull that full name's label.

## More than one gateway worker

In memory, each worker has its own labels, so a conversation that moves between workers would get different labels. Set `OPAMI_REDIS_URL` and every worker and machine shares them. Redis 6.2 or later is needed (the plugin uses `GETEX`). A conversation is locked while a request works on it, for longer than `OPAMI_DEADLINE`; a request that cannot get the lock in that time is refused.

What Redis receives is encrypted with AES-256-GCM, with a key derived from your Opami API key. Key names are fingerprints. Redis holds no name, no value and no readable text. All workers must use the same Opami API key.

## If Opami is unreachable

By default (`OPAMI_ON_ERROR=block`) a request is refused when Opami Protect cannot be reached, and nothing reaches the model. A request waits at most `OPAMI_DEADLINE` seconds (30 by default; it was 100 in 0.1.0, set `OPAMI_DEADLINE=100` for the old value) and a connection that cannot be opened fails after `OPAMI_CONNECT_TIMEOUT` seconds (3).

**What "could not reach" means.** A connection that cannot be opened, or a 5xx answer, counts only when a second, content-free request confirms that the API itself is down: `GET /readyz` on the API, with no key and a 2-second timeout, its answer kept for 5 seconds so it cannot be used to hammer the API. If that request is answered, the failure belongs to that request's own content (a record that makes the API fail, for example): the request is refused, also with `OPAMI_ON_ERROR=allow`, and the breaker does not move. A read timeout, a 429 and every 4xx say nothing about reachability and never count. A hung API that accepts the connection and never answers is a read timeout: every request waits up to `OPAMI_DEADLINE` and is refused, and `allow` does not apply.

**Circuit breaker.** After 5 requests in a row that could not reach the API (as defined above, once per request, not once per retry), the gateway stops calling it for 30 seconds and refuses at once, then lets one request through as a probe. Only that probe's own 2xx answer closes the breaker. A probe that gets a 429 stays the probe and is refused, not let through; a probe that gets a 4xx gives its slot up and changes nothing else. The breaker is one per gateway process. `OPAMI_BREAKER=off` turns it off, and is refused together with `OPAMI_ON_ERROR=allow`, because the breaker is what times the outage that `OPAMI_ALLOW_MAX_SECONDS` limits.

`OPAMI_ON_ERROR=allow` is an explicit choice for gateways where availability matters more than protection. **With `allow`, personal data reaches the model for every request that arrives while Opami cannot be reached.** Use `block` for regulated data.

- `allow` applies only when the API itself could not be reached: a connection that cannot be opened or a 5xx, confirmed by the health request, or the breaker open for that. These always refuse, also with `allow`: waiting for a free slot of this gateway (`OPAMI_CONCURRENCY`), a 429 (rate or concurrency limit, with or without a Retry-After), a read timeout, a bad key (401), no credit (402), a refused key (403), a payload the API will not take (413, 422), a malformed answer, and `OPAMI_ATTACHMENTS=block`. A 5xx that the health request does not confirm refuses too. So a tenant that floods the gateway, or sends content that makes the API fail, cannot make other tenants' requests go unmasked, and an expired key does not switch protection off without anyone noticing.
- **A bound on the outage.** When the breaker has been open for more than `OPAMI_ALLOW_MAX_SECONDS` (300 by default) without a success in between, `allow` stops: requests are refused again until a probe succeeds, with one ERROR line in the log.
- The gateway logs one WARNING line per affected request with its LiteLLM call id and no text, and counts it as `failed_open` in the counters (the report shows it as "Sent on unmasked, Opami down").
- Nothing is restored in the answer of such a request, and its text is not remembered as masked: the next request masks it as new text, also when the application sends it again in the history.
- It is set on the server only. A request cannot switch it on with its metadata.
- In monitor mode `OPAMI_MONITOR_ON_ERROR` decides, as before, and `OPAMI_ON_ERROR` is not used.

## What it does when something goes wrong

- **Opami Protect cannot be reached, or answers with an error:** the request is refused, and nothing reaches the model. The one exception is `OPAMI_ON_ERROR=allow`: see "If Opami is unreachable".
- **The calls to Opami Protect for one request take longer than `OPAMI_DEADLINE`** (a slow API, many retries, a long queue): the request is refused, or sent unmasked if you chose `OPAMI_ON_ERROR=allow`.
- **The gateway restarts, or a conversation is idle past its limit (memory mode):** its labels are gone. The next request starts again from `[PERSON_1]`, and its text counts as new.
- **The model changes or invents a label** (for example `[PERSON_9]` when there is none): that label stays in the answer as it is.

## Upgrading from 0.1.0

0.2.0 changes how conversations are keyed and who is taken to be the caller, so **conversations stored by 0.1.0 are not found by 0.2.0**. Nothing leaks: they are simply ignored and expire by `OPAMI_CONVERSATION_TTL`. Running conversations start again from `[PERSON_1]` and their whole history is sent to Opami Protect and billed once more. For a conversation that continues with `previous_response_id`, the provider still holds the old labels while the plugin starts a new table, so a new person can get `[PERSON_1]` again in it. Upgrade when the gateway is idle, or wait for the TTL.

Other changes to know: the default `OPAMI_DEADLINE` is 30 seconds (it was 100; set `OPAMI_DEADLINE=100` for the old value), the Redis lock timeout follows it (60 seconds, it was 130), the counters are on by default and write `opami:stats:*` keys to Redis, and the plugin now lists the MCP events among the events it supports.

## Claude Code

Claude Code talks to the gateway over the Anthropic Messages API (`/v1/messages`). Answers, streamed answers and the input of tool calls are restored there; the text of tool results (file contents, command output) is masked before the model like any other text.

- **With a claude.ai subscription** (Claude Code's own login, forwarded by LiteLLM), set `skip_system_message_in_guardrail: true` on the guardrail. Anthropic refuses a subscription request whose Claude Code system prompt was changed, with a bare `429 rate_limit_error`, and Claude Code retries it again and again. The system prompt then reaches the model unmasked; it holds Claude Code's instructions and details of the machine, such as folder paths and the git user.

  ```yaml
  guardrails:
    - guardrail_name: "opami-protect"
      litellm_params:
        guardrail: opami_guardrail.OpamiProtect
        mode: [pre_call, post_call]
        api_key: os.environ/OPAMI_API_KEY
        default_on: true
        skip_system_message_in_guardrail: true
  ```

- File names and paths can be taken for private details and masked, so the model may not see the name of a file it was asked to use. Leave such types unchanged with `OPAMI_EXCLUDE`.

## Limits

- Real values come back in the arguments of function tool calls, and of custom tool calls when the answer is not streamed. Shell, local shell and apply-patch calls, and streamed custom tool calls, keep the labels, as in 0.2.1: an agent that runs them runs the labels, so a shell command would run with `[PERSON_1]` in it.
- LiteLLM's own log callbacks see labels in requests, but real names in most answers. To keep messages and answers out of them, set `turn_off_message_logging: true` under `litellm_settings` in `config.yaml`.
- Pronouns and descriptions ("she", "the customs lead") are not linked to a name. Nicknames with no word in common with the name are not linked either.
- A typo makes a different spelling, so a different label.
- A person mentioned by a first name that matches exactly one known name takes that name's label, even if it is somebody else. Their full name, when it appears, gets its own label.
- The answer uses your caller's own spelling. A label comes back as the first spelling in a user message (ask about "Ana" and you read "Ana", also when the system prompt, an earlier answer or a tool result says "Ana Silva"). Without one, it is the first spelling in another text the caller can see, such as an assistant or tool text. A value that stands only in the system or developer prompt comes back with the first spelling seen. If your users must never see such a value, set `OPAMI_HIDE_SYSTEM_VALUES=on`: its label then stays, in answers and in tool call arguments. So does any label the plugin finds in no text the caller sent. By default an MCP tool call through the gateway gets the real value as before; with the setting on, it gets what an answer would.
- A text over 18,000 characters is processed in pieces. Names are linked across the pieces by their spelling.
- **Files and images are not masked.** The plugin works on text. An attached PDF, a picture or a screenshot reaches the model as it is. If that is not acceptable, set `OPAMI_ATTACHMENTS=block`: requests that carry a file or an image are then refused, an image alone included. Text in a message is masked, and so is a text document or a search result on `/v1/messages`. See "What the plugin does not check".
- Numbers inside tool-call arguments are not masked. Text values are, except in chat's old `function_call` field.
- The Opami Protect API runs 4 detections per account at a time. The plugin waits its turn beyond that (`OPAMI_CONCURRENCY`, default 4), so many conversations starting at the same moment queue up.
- Strings of 1 or 2 plain Latin letters or digits inside tool-call arguments are not sent to the API, so they are not masked. Longer strings and the keys of the arguments are masked. Arguments that are not valid JSON are masked as one text.
- LiteLLM's setting `skip_system_message_in_guardrail`, when you switch it on, keeps the system prompt away from every guardrail: it then reaches the model unmasked.
- A first name that matches one full name inside a conversation takes that name's label, also for a different person with the same first name.
- When a conversation without a session id is edited and resent, the part that matches an earlier call continues that call's labels and the rest starts a copy: the two branches never share labels added after the split. The copy is cut back to what the plugin knew at that call, which is exact when the label table only grows.
- On chat completions, the Responses API and the Anthropic Messages API (`/v1/messages`) the plugin takes over the streaming of the answer from LiteLLM's guardrail layer. For `/v1/messages` LiteLLM does this only for a guardrail that rewrites answers, so the plugin sets LiteLLM's `mask_response_content` itself. The applied-guardrails header and the guardrail entry in LiteLLM's logs are kept. Streams of other routes (for example Gemini's) go through LiteLLM's own handling, which is not covered by the checks.
- The thinking blocks of an Anthropic answer are passed on as they are, labels included: the provider signs them and checks them when they come back in the next request.
- Images, audio and files in an MCP tool result are handled by `OPAMI_ATTACHMENTS` (block replaces them with a short text, allow passes them), not masked.
- Counters are written in the background, every few seconds. A gateway that is killed can lose the last few seconds of them.
- A known spelling is found again by exact case and whole words, and only when it has 4 or more characters.

## Compatibility

Tested with real LiteLLM proxies, a real Redis and local stand-ins for the Opami Protect API, the model and an MCP server (`compat/`, full results in [`compat/RESULTS.md`](https://github.com/opamiai/opami-protect-litellm/blob/main/compat/RESULTS.md)). Python 3.12 on macOS. The unit tests run in CI on Python 3.10 to 3.13; Python 3.14 is not tested. LiteLLM versions other than the ones below were not tested. The Anthropic Messages checks were added on 21 Dec 2026 and run on 1.113.6; CI runs them on the other versions.

| LiteLLM | Chat completions | Responses API | Anthropic Messages | MCP tool calls | Counters and report (Redis) | Monitor mode |
|---|---|---|---|---|---|---|
| 1.112.9 | 10 of 10 | 13 of 13 | not run | 9 of 9 | 1 of 1 | 5 of 5 |
| 1.113.6 | 10 of 10 | 13 of 13 | 6 of 6 | 9 of 9 | 1 of 1 | 5 of 5 |
| 1.113.7 | 10 of 10 | 13 of 13 | not run | 9 of 9 | 1 of 1 | 5 of 5 |
| 1.114.1 | 10 of 10 | 13 of 13 | not run | 9 of 9 | 1 of 1 | 5 of 5 |
| 1.114.2 | 10 of 10 | 13 of 13 | not run | 9 of 9 | 1 of 1 | 5 of 5 |

All checks that were run pass on every version. The MCP checks use LiteLLM's REST route for tool calls (`/mcp-rest/tools/call`), not the `/mcp` transport.

## Responses API

The plugin also works on LiteLLM's `/v1/responses` route. What we measured:

- **Works:** plain answers, streamed answers, non-streamed and streamed tool-call arguments, a second turn that sends the full history (only the new text goes to Opami Protect), a request with an image refused with `OPAMI_ATTACHMENTS=block`, and the request fails closed when the API is down.
- **`previous_response_id`:** the provider keeps the history, so a request holds only the new turn. The plugin saves the conversation's memory under the id of each response it returns, and finds it again by `previous_response_id`. Labels stay distinct across turns, the labels of the earlier turns are restored in the answer, and only the new text is sent. A `litellm_session_id`, when you send one, takes precedence. The id belongs to the caller: another LiteLLM key that sends it finds nothing.
- **Limit:** after a gateway restart in memory mode, or after `OPAMI_CONVERSATION_TTL`, the id finds nothing and the labels start again, so the model can see one label for two people. Use Redis, or send `litellm_session_id`.

## Check it

```shell
python test_opami_guardrail.py
```

runs the checks of the plugin against a stand-in for the API. The tests are plain functions run by that script (there is no pytest in this repository). They need no network. The label rules themselves are part of the Opami Protect API and are tested there.

To run the checks against a real LiteLLM proxy, install one version of LiteLLM in a virtual environment and run `compat/run.py` with its Python. See `compat/RESULTS.md`.
