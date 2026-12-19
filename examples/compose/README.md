# Quickstart: LiteLLM with Opami Protect, in Docker

This starts a LiteLLM gateway with the Opami Protect plugin, a Redis, and a small model that **answers with exactly the text it received**. The model is a stand-in: it lets you see what a real model would see behind the gateway.

You need Docker with Compose, and an Opami Protect API key. The key is the only secret. It is read from your shell, and no file in this folder holds a key. The LiteLLM master key in `docker-compose.yml` is an obvious placeholder for use on your own machine only.

## Start

```shell
export OPAMI_API_KEY="opk_..."
docker compose up --build -d
```

The first build installs LiteLLM and takes a few minutes. The gateway listens on `127.0.0.1:4000` only.

The plugin is installed from PyPI by version (`opami-protect-litellm[redis]==0.2.0`, set in `litellm/Dockerfile`). To use the plugin file of this repository instead:

```shell
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build -d
```

## First request

The `litellm_session_id` ties the requests of one conversation together:

```shell
curl -s http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer sk-placeholder-for-the-quickstart-change-me-0123456789" \
  -H "Content-Type: application/json" \
  -d '{"model": "echo", "litellm_session_id": "demo-1",
       "messages": [{"role": "user", "content": "Please email Marta Kowalczyk about the invoice."}]}'
```

The answer holds the real name, because the plugin puts it back:

```text
"content": "Please email Marta Kowalczyk about the invoice."
```

Look at what the model saw:

```shell
docker compose logs echo-model
```

```text
[echo-model] the model received: Please email [PERSON_1] about the invoice.
```

The label went in, and the real name came back.

## Second request: the same label

Send another request with the same session id:

```shell
curl -s http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer sk-placeholder-for-the-quickstart-change-me-0123456789" \
  -H "Content-Type: application/json" \
  -d '{"model": "echo", "litellm_session_id": "demo-1",
       "messages": [{"role": "user", "content": "Did Marta Kowalczyk answer?"}]}'
```

```text
[echo-model] the model received: Did [PERSON_1] answer?
```

The same person has the same label across the conversation. A different `litellm_session_id` starts again from `[PERSON_1]`.

The exact label words depend on the type of data Opami Protect finds in your text.

## See what leaves first (monitor mode)

Monitor mode detects and counts, and sends the original text on:

```shell
OPAMI_MODE=monitor docker compose up -d litellm
```

Send the first request again with a new session id. The model now receives `Marta Kowalczyk` as it is, and the answer is unchanged. After a few seconds (the counters are written to Redis every 5 seconds), read the report:

```shell
docker compose exec litellm python -m opami_guardrail report --days 1
```

It shows how many requests carried private data and which types, as numbers only. To go back, run `docker compose up -d litellm` without `OPAMI_MODE`.

## Stop

```shell
docker compose down
```

Nothing is written to disk: Redis runs without persistence, so the conversations and counters are gone after `down`.

## Trying it without a key

You can point the gateway at an Opami Protect API on your machine, for example the stand-in in `compat/fake_protect.py` (start it with `--host 0.0.0.0 --port 18877`):

```shell
OPAMI_API_KEY=any-text OPAMI_BASE_URL=http://host.docker.internal:18877 docker compose up --build -d
```

Do not use a made-up key against the real API: it answers 401 and every request is refused.
