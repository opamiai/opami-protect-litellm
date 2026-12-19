# Opami Protect for LiteLLM

A plugin for the [LiteLLM gateway](https://docs.litellm.ai). It replaces private and sensitive data with labels such as `[PERSON_1]` before a request reaches the model, and puts the real values back in the answer.

What it does:

- **One label per person, company or project for the whole conversation.** `[PERSON_1]` in the first message is the same person in the twentieth, from the first call to the last.
- **What the conversation already knows is masked the same way everywhere.** A name seen once keeps its label in every later message, even when the detector types it differently that time or misses it.
- **Short forms follow the full name.** "Marta" takes the label of "Marta Kowalczyk", "Mr Solberg" that of "Henrik Solberg", when exactly one known name matches. If two names match, the short form gets a label of its own.
- **Answers come back with the real values**, streamed answers included, and tool-call arguments too.
- **Only new text is sent to Opami Protect.** Messages the plugin has already masked are served from its memory, and the model's own answers are never sent. You are billed for new text only.
- **Nothing is stored at Opami.** The table of labels and the masked messages stay in your gateway: in memory, or encrypted in your own Redis. With each new text the plugin sends the conversation's table to the Opami Protect API, which names the labels and returns the updated table. The API keeps none of it.

It does not catch everything, and we show how much on [OpamiBench](https://bench.opami.ai/opamibench/). Labels are pseudonymisation, not anonymity: what the detector misses stays in the text, and the rest of the text can still identify a person.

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

Set these as environment variables on the gateway.

| Variable | Default | What it does |
|---|---|---|
| `OPAMI_API_KEY` | none | Your Opami Protect API key. Required. |
| `OPAMI_REDIS_URL` | not set | A Redis address, for example `redis://redis:6379/0`. Set it when you run more than one gateway worker or machine. |
| `OPAMI_CONVERSATION_TTL` | `3600` | Seconds a conversation's labels and cache are kept after its last request. |
| `OPAMI_EXCLUDE` | not set | Types of data to leave unchanged, separated by commas. |
| `OPAMI_MODEL` | `protect-v1` | The detection model. |
| `OPAMI_BASE_URL` | `https://api-protect.opami.ai` | The API address. |
| `OPAMI_CONCURRENCY` | `4` | Calls to the API this gateway process makes at the same time. |
| `OPAMI_DEADLINE` | `100` | Seconds the calls to the API of one request may take, all together, retries included. Beyond it the request is refused. |
| `OPAMI_ATTACHMENTS` | `allow` | What to do with a request that carries a file or an image: `allow` lets it through unchanged, `block` refuses the request. See Limits. |

## Conversations

The plugin needs to know which requests belong together.

- **Send a conversation id.** LiteLLM's own field does it: add `"litellm_session_id": "<your id>"` to the request body. Use one id per conversation. This is the reliable way, and the only one that works when your application shortens the history or sends only the new turn.
- **Without an id,** the plugin recognises a conversation by its own history: a request that starts with all the messages of an earlier request continues that conversation. This works for applications that resend the full history each turn. If the history is shortened or edited, the plugin sees a new conversation: labels start again and the text counts as new.

**Who is kept apart.** The plugin keeps the conversations of different LiteLLM keys apart: a conversation is found only with the key that made it, so key A and key B can send the same session id, or A's response id, and never see each other's labels. It does not keep apart two end users who share one key and send the same session id, or a response id that one of them knows. If your application passes an end-user id (the OpenAI `user` field, or LiteLLM's end user), that id is part of the conversation's identity too, and two end users of one key are kept apart. This holds only when your application sets that id: a client that can choose its own id is not kept apart by it. Otherwise, treat one key as one trust domain. A request that carries no key at all (authentication switched off) is found only by its exact history: a session id or a response id it names is not honoured, and the gateway logs one warning. Only labels that a request showed to the model are put back in its answer: a label from another request, or one a user typed by hand, stays as it is. Inside one conversation, a short form such as a first name takes the label of the one full name that it matches there, so a first name can pull that full name's label.

## More than one gateway worker

In memory, each worker has its own labels, so a conversation that moves between workers would get different labels. Set `OPAMI_REDIS_URL` and every worker and machine shares them. Redis 6.2 or later is needed (the plugin uses `GETEX`). A conversation is locked while a request works on it, for longer than `OPAMI_DEADLINE`; a request that cannot get the lock in that time is refused.

What Redis receives is encrypted with AES-256-GCM, with a key derived from your Opami API key. Key names are fingerprints. Redis holds no name, no value and no readable text. All workers must use the same Opami API key.

## What it does when something goes wrong

- **Opami Protect cannot be reached, or answers with an error:** the request is refused. Nothing reaches the model.
- **The calls to Opami Protect for one request take longer than `OPAMI_DEADLINE`** (a slow API, many retries, a long queue): the request is refused.
- **The gateway restarts, or a conversation is idle past its limit (memory mode):** its labels are gone. The next request starts again from `[PERSON_1]`, and its text counts as new.
- **The model changes or invents a label** (for example `[PERSON_9]` when there is none): that label stays in the answer as it is.

## Limits

- Pronouns and descriptions ("she", "the customs lead") are not linked to a name. Nicknames with no word in common with the name are not linked either.
- A typo makes a different spelling, so a different label.
- A person mentioned by a first name that matches exactly one known name takes that name's label, even if it is somebody else. Their full name, when it appears, gets its own label.
- A label is restored to the first spelling seen for it.
- A text over 18,000 characters is processed in pieces. Names are linked across the pieces by their spelling.
- **Files and images are not masked.** The plugin works on text. An attached PDF, a picture or a screenshot reaches the model as it is. If that is not acceptable, set `OPAMI_ATTACHMENTS=block`: requests that carry a file or an image are then refused, an image alone included. Text pasted into a message is always masked.
- Numbers inside tool-call arguments are not masked. Text values are.
- The Opami Protect API runs 4 detections per account at a time. The plugin waits its turn beyond that (`OPAMI_CONCURRENCY`, default 4), so many conversations starting at the same moment queue up.
- Strings of 1 or 2 characters inside tool-call arguments are not sent to the API, so they are not masked. Longer strings and the keys of the arguments are masked. Arguments that are not valid JSON are masked as one text.
- LiteLLM's setting `skip_system_message_in_guardrail`, when you switch it on, keeps the system prompt away from every guardrail: it then reaches the model unmasked.
- A first name that matches one full name inside a conversation takes that name's label, also for a different person with the same first name.
- When a conversation without a session id is edited and resent, the part that matches an earlier call continues that call's labels and the rest starts a copy: the two branches never share labels added after the split. The copy is cut back to what the plugin knew at that call, which is exact when the label table only grows.
- On chat completions and the Responses API the plugin takes over the streaming of the answer from LiteLLM's guardrail layer. The applied-guardrails header and the guardrail entry in LiteLLM's logs are kept. Streams of other routes (for example `/v1/messages`) go through LiteLLM's own handling, which is not covered by the checks.
- A known spelling is found again by exact case and whole words, and only when it has 4 or more characters.

## Compatibility

Tested with real LiteLLM proxies and local stand-ins for the Opami Protect API and the model (`compat/`, full results in [`compat/RESULTS.md`](https://github.com/opamiai/opami-protect-litellm/blob/main/compat/RESULTS.md)). Python 3.12 on macOS. The unit tests run in CI on Python 3.10 to 3.13; Python 3.14 is not tested. LiteLLM versions other than the four below were not tested.

| LiteLLM | Chat completions | Responses API |
|---|---|---|
| 1.112.9 | 10 of 10 checks pass | 13 of 13 checks pass |
| 1.113.7 | 10 of 10 | 13 of 13 |
| 1.114.1 | 10 of 10 | 13 of 13 |
| 1.114.2 | 10 of 10 | 13 of 13 |

All checks pass on all four versions.

## Responses API

The plugin also works on LiteLLM's `/v1/responses` route. What we measured:

- **Works:** plain answers, streamed answers, non-streamed and streamed tool-call arguments, a second turn that sends the full history (only the new text goes to Opami Protect), a request with an image refused with `OPAMI_ATTACHMENTS=block`, and the request fails closed when the API is down.
- **`previous_response_id`:** the provider keeps the history, so a request holds only the new turn. The plugin saves the conversation's memory under the id of each response it returns, and finds it again by `previous_response_id`. Labels stay distinct across turns, the labels of the earlier turns are restored in the answer, and only the new text is sent. A `litellm_session_id`, when you send one, takes precedence. The id belongs to the caller: another LiteLLM key that sends it finds nothing.
- **Limit:** after a gateway restart in memory mode, or after `OPAMI_CONVERSATION_TTL`, the id finds nothing and the labels start again, so the model can see one label for two people. Use Redis, or send `litellm_session_id`.

## Check it

```shell
python test_opami_guardrail.py
```

runs the checks of the plugin against a stand-in for the API. They need no network. The label rules themselves are part of the Opami Protect API and are tested there.

To run the checks against a real LiteLLM proxy, install one version of LiteLLM in a virtual environment and run `compat/run.py` with its Python. See `compat/RESULTS.md`.
