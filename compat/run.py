"""Compatibility checks of the plugin against one installed LiteLLM version.

Run it with the Python of the environment that has LiteLLM installed:

    .venvs/1.114.1/bin/python compat/run.py [--json results.json]

It starts the two stand-ins (fake_protect.py, fake_model.py) and a LiteLLM proxy with the plugin,
on free ports, then sends requests through the proxy: the chat completions route first, then the
OpenAI Responses route, then the Anthropic Messages route (/v1/messages). One line per check. Exit code 1 when a check fails. It stops what it
started by process id. No real API and no key is used.
"""
import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
TOOL_CHAT = [{"type": "function", "function": {"name": "send_note", "parameters": {"type": "object", "properties": {"to": {"type": "string"}, "note": {"type": "string"}}}}}]
TOOL_MSG = [{"name": "send_note", "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "note": {"type": "string"}}}}]
TOOL_RESP = [{"type": "function", "name": "send_note", "parameters": {"type": "object", "properties": {"to": {"type": "string"}, "note": {"type": "string"}}}}]


def free_ports(n):
    """n different free ports: all are held open until every one is chosen, so the system cannot give the same one twice."""
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def free_port():
    return free_ports(1)[0]


def wait_for(url, procs, seconds=120):
    end = time.time() + seconds
    while time.time() < end:
        for p in procs:
            if p.poll() is not None:
                raise RuntimeError(f"a process stopped early (exit {p.returncode})")
        try:
            if httpx.get(url, timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"{url} did not come up in {seconds}s")


class Rig:
    def __init__(self, mode="protect"):
        self.mode = mode
        self.procs = []
        self.tmp = tempfile.TemporaryDirectory()
        self.protect_port, self.model_port, self.proxy_port, self.mcp_port, self.redis_port = free_ports(5)
        self.redis_url = None
        self.mcp_log = Path(self.tmp.name) / "mcp_calls.jsonl"
        self.protect_url = f"http://127.0.0.1:{self.protect_port}"
        self.model_url = f"http://127.0.0.1:{self.model_port}"
        self.proxy_url = f"http://127.0.0.1:{self.proxy_port}"
        self.protect = None
        self.master = "sk-compat-master-" + secrets.token_hex(8)  # the proxy refuses to start without a master key
        # Two callers without a database: a custom_auth function (general_settings) that knows two keys. It gives
        # each its own api_key, which LiteLLM writes into the request as user_api_key_hash, as for a virtual key.
        self.keys = {"a": "sk-compat-a-" + secrets.token_hex(8), "b": "sk-compat-b-" + secrets.token_hex(8)}
        self.key = self.keys["a"]

    def start(self):
        py = sys.executable
        self.protect = subprocess.Popen([py, str(HERE / "fake_protect.py"), "--port", str(self.protect_port)])
        model = subprocess.Popen([py, str(HERE / "fake_model.py"), "--port", str(self.model_port)])
        mcp = subprocess.Popen([py, str(HERE / "fake_mcp.py"), "--port", str(self.mcp_port)],
                               env={**os.environ, "FAKE_MCP_LOG": str(self.mcp_log)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs += [self.protect, model, mcp]
        if shutil.which("redis-server"):  # a real Redis for the conversations and the counters
            port = self.redis_port
            self.procs.append(subprocess.Popen([shutil.which("redis-server"), "--port", str(port), "--bind", "127.0.0.1", "--save", "", "--appendonly", "no"],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            self.redis_url = f"redis://127.0.0.1:{port}/0"
            end = time.time() + 20
            while time.time() < end:
                try:
                    socket.create_connection(("127.0.0.1", port), 1).close()
                    break
                except OSError:
                    time.sleep(0.2)
        wait_for(self.protect_url + "/_log", self.procs)
        wait_for(self.model_url + "/_log", self.procs)
        wait_for(f"http://127.0.0.1:{self.mcp_port}/mcp", self.procs)
        # the documented install: the plugin file sits next to the config
        cfg = Path(self.tmp.name)
        (cfg / "opami_guardrail.py").symlink_to(ROOT / "opami_guardrail.py")
        (cfg / "compat_auth.py").write_text(f"""from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth

KEYS = {{{", ".join(f'"{v}": "hash-{k}"' for k, v in self.keys.items())}}}


async def user_api_key_auth(request, api_key):
    token = api_key.removeprefix("Bearer ")
    if token not in KEYS:
        raise Exception("unknown key")
    return UserAPIKeyAuth(api_key=KEYS[token], user_id="user-" + KEYS[token], user_role=LitellmUserRoles.PROXY_ADMIN)
""")
        (cfg / "config.yaml").write_text(f"""general_settings:
  custom_auth: compat_auth.user_api_key_auth

model_list:
  - model_name: fake
    litellm_params:
      model: openai/fake-model
      api_base: {self.model_url}/v1
      api_key: not-a-key
  - model_name: fake-anthropic
    litellm_params:
      model: anthropic/fake-model
      api_base: {self.model_url}
      api_key: not-a-key

mcp_servers:
  crm:
    url: "http://127.0.0.1:{self.mcp_port}/mcp"
    transport: "http"

guardrails:
  - guardrail_name: "opami-protect"
    litellm_params:
      guardrail: opami_guardrail.OpamiProtect
      mode: [pre_call, post_call, pre_mcp_call, post_mcp_call]
      api_key: os.environ/OPAMI_API_KEY
      default_on: true
""")
        env = {"PATH": str(Path(py).parent) + ":/usr/bin:/bin", "HOME": self.tmp.name, "OPAMI_API_KEY": "opk_test_key_000",
               "OPAMI_BASE_URL": self.protect_url, "OPAMI_ATTACHMENTS": "block", "OPAMI_MODE": self.mode, **({"OPAMI_REDIS_URL": self.redis_url} if self.redis_url else {}), "LITELLM_MODE": "PRODUCTION", "LITELLM_MASTER_KEY": self.master,
               "LITELLM_LOG": "ERROR", "DISABLE_SCHEMA_UPDATE": "true"}
        proxy = subprocess.Popen([str(Path(py).parent / "litellm"), "--config", str(cfg / "config.yaml"), "--host", "127.0.0.1",
                                  "--port", str(self.proxy_port)], env=env, cwd=self.tmp.name,
                                 stdout=open(cfg / "proxy.log", "w"), stderr=subprocess.STDOUT)
        self.procs.append(proxy)
        self.proxy_log = cfg / "proxy.log"
        try:
            wait_for(self.proxy_url + "/health/liveliness", self.procs, 180)
        except RuntimeError:
            print("proxy log tail:\n" + "".join(self.proxy_log.read_text().splitlines(True)[-25:]), file=sys.stderr)
            raise

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        self.tmp.cleanup()

    def model_log(self):
        return httpx.get(self.model_url + "/_log").json()

    def protect_log(self):
        return httpx.get(self.protect_url + "/_log").json()


# ---- checks. Each returns None when it passes, or a short reason when it fails.

def text_in_chat(r):
    return r["choices"][0]["message"]["content"]


def text_in_resp(r):
    return "".join(c.get("text", "") for it in r.get("output", []) if it.get("type") == "message" for c in it.get("content", []))


def sse(resp):
    for line in resp.iter_lines():
        if line.startswith("data: ") and line[6:] != "[DONE]":
            yield json.loads(line[6:])


def sent_to_model(rig, n_before):
    return json.dumps(rig.model_log()[n_before:], ensure_ascii=False)


def run_route(rig, route, results):
    http = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})
    chat = route == "chat"
    url = "/v1/chat/completions" if chat else "/v1/responses"

    def body(text, **extra):
        if chat:
            return {"model": "fake", "messages": [{"role": "user", "content": text}], **extra}
        return {"model": "fake", "input": text, **extra}

    def check(name, fn):
        try:
            why = fn()
        except Exception as e:  # a crash is a failed check
            why = f"{type(e).__name__}: {e}"
        results.append({"route": route, "check": name, "ok": why is None, "note": why or ""})
        print(f"{'PASS' if why is None else 'FAIL'} [{route}] {name}" + (f": {why}" if why else ""), flush=True)

    def plain():
        n = len(rig.model_log())
        r = http.post(url, json=body("Marta Kowalczyk wrote to us about invoice 41."))
        if r.status_code != 200:
            return f"status {r.status_code} {r.text[:200]}"
        out = text_in_chat(r.json()) if chat else text_in_resp(r.json())
        sent = sent_to_model(rig, n)
        if "Marta" in sent or "[PERSON_1]" not in sent:
            return f"the model received: {sent[:200]}"
        if "Marta Kowalczyk" not in out or "[PERSON" in out:
            return f"answer: {out!r}"

    def streamed():
        n = len(rig.model_log())
        with http.stream("POST", url, json=body("Henrik Solberg moved the meeting to Friday.", stream=True)) as r:
            if r.status_code != 200:
                return f"status {r.status_code}"
            deltas = []
            for ev in sse(r):
                if chat:
                    for c in ev.get("choices") or []:
                        deltas.append((c.get("delta") or {}).get("content") or "")
                elif ev.get("type") == "response.output_text.delta":
                    deltas.append(ev["delta"])
        out = "".join(deltas)
        if "Marta" in sent_to_model(rig, n) or "Henrik" in sent_to_model(rig, n):
            return "a real name reached the model"
        if "Henrik Solberg" not in out:
            return f"streamed answer: {out!r}"
        if any("[" in d or "PERSON" in d for d in deltas):
            return f"a chunk holds a half or whole label: {[d for d in deltas if '[' in d or 'PERSON' in d][:3]}"

    def tool_call():
        n = len(rig.model_log())
        extra = {"tools": TOOL_CHAT if chat else TOOL_RESP}
        r = http.post(url, json=body("Email Henrik Solberg about the delay.", **extra))
        if r.status_code != 200:
            return f"status {r.status_code} {r.text[:200]}"
        j = r.json()
        if chat:
            args = j["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
        else:
            args = next(it["arguments"] for it in j["output"] if it.get("type") == "function_call")
        if "Henrik" in sent_to_model(rig, n):
            return "a real name reached the model"
        parsed = json.loads(args)
        if parsed.get("to") != "Henrik Solberg" or "[PERSON" in args:
            return f"arguments: {args}"

    def tool_call_streamed():
        extra = {"tools": TOOL_CHAT if chat else TOOL_RESP, "stream": True}
        parts, done = [], []
        with http.stream("POST", url, json=body("Email Marta Kowalczyk about the refund.", **extra)) as r:
            if r.status_code != 200:
                return f"status {r.status_code}"
            for ev in sse(r):
                if chat:
                    for c in ev.get("choices") or []:
                        for tc in (c.get("delta") or {}).get("tool_calls") or []:
                            parts.append(((tc.get("function") or {}).get("arguments")) or "")
                elif ev.get("type") == "response.function_call_arguments.delta":
                    parts.append(ev["delta"])
                elif ev.get("type") == "response.function_call_arguments.done":
                    done.append(ev["arguments"])
        joined = "".join(parts)
        if any("[" in p or "PERSON" in p for p in parts):
            return f"a delta holds a half or whole label: {[p for p in parts if '[' in p or 'PERSON' in p][:3]}"
        try:
            parsed = json.loads(joined)
        except ValueError:
            return f"the assembled arguments are not JSON: {joined[:200]!r}"
        if parsed.get("to") != "Marta Kowalczyk" or "[PERSON" in joined:
            return f"streamed arguments: {joined[:200]!r}"
        if done and (json.loads(done[0]).get("to") != "Marta Kowalczyk"):
            return f"the final arguments event: {done[0][:200]!r}"

    def second_turn():
        first = f"Marta Kowalczyk asked for a refund ({route})."
        r1 = http.post(url, json=body(first))
        if r1.status_code != 200:
            return f"status {r1.status_code}"
        a1 = text_in_chat(r1.json()) if chat else text_in_resp(r1.json())
        new = f"Henrik Solberg will call back ({route})."
        history = [{"role": "user", "content": first}, {"role": "assistant", "content": a1}, {"role": "user", "content": new}]
        n_model, n_protect = len(rig.model_log()), len(rig.protect_log())
        payload = {"model": "fake", "messages": history} if chat else {"model": "fake", "input": history}
        r2 = http.post(url, json=payload)
        if r2.status_code != 200:
            return f"status {r2.status_code} {r2.text[:200]}"
        sent_texts = [c["text"] for c in rig.protect_log()[n_protect:]]
        if sent_texts != [new]:
            return f"the API received {sent_texts}"
        up = sent_to_model(rig, n_model)
        if "Marta" in up or "Henrik" in up:
            return "a real name reached the model"
        out = text_in_chat(r2.json()) if chat else text_in_resp(r2.json())
        if "Henrik Solberg" not in out:
            return f"answer: {out!r}"

    def image_refused():
        n_model, n_protect = len(rig.model_log()), len(rig.protect_log())
        if chat:
            content = [{"type": "text", "text": "What is on this picture?"}, {"type": "image_url", "image_url": {"url": PNG}}]
            r = http.post(url, json={"model": "fake", "messages": [{"role": "user", "content": content}]})
        else:
            content = [{"type": "input_text", "text": "What is on this picture?"}, {"type": "input_image", "image_url": PNG}]
            r = http.post(url, json={"model": "fake", "input": [{"role": "user", "content": content}]})
        if r.status_code < 400 or "Opami Protect" not in r.text:
            return f"status {r.status_code}: {r.text[:200]}"
        if len(rig.model_log()) != n_model:
            return "the request reached the model"

    def image_only_refused():
        n_model = len(rig.model_log())
        if chat:
            content = [{"type": "image_url", "image_url": {"url": PNG}}]
            r = http.post(url, json={"model": "fake", "messages": [{"role": "user", "content": content}]})
        else:
            content = [{"type": "input_image", "image_url": PNG}]
            r = http.post(url, json={"model": "fake", "input": [{"role": "user", "content": content}]})
        if r.status_code < 400 or "Opami Protect" not in r.text:
            return f"status {r.status_code}: {r.text[:200]}"
        if len(rig.model_log()) != n_model:
            return "the request reached the model"

    check("plain answer restored", plain)
    check("streamed answer restored, no half label", streamed)
    check("tool-call arguments restored", tool_call)
    check("streamed tool-call arguments restored", tool_call_streamed)
    check("second turn with full history sends only the new text", second_turn)
    check("image refused with OPAMI_ATTACHMENTS=block", image_refused)
    check("image with no text refused with OPAMI_ATTACHMENTS=block", image_only_refused)

    def two_keys_one_session():
        """Key A and key B send the same litellm_session_id. B must start with an empty table, and A's
        name must never be sent to the API with B's text."""
        other = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.keys['b']}"})
        sid = f"shared-{route}"
        ra = http.post(url, json=body("Marta Kowalczyk joined the call.", litellm_session_id=sid))
        n_model, n_protect = len(rig.model_log()), len(rig.protect_log())
        rb = other.post(url, json=body("Henrik Solberg joined the call.", litellm_session_id=sid))
        if ra.status_code != 200 or rb.status_code != 200:
            return f"status {ra.status_code} / {rb.status_code}"
        calls = rig.protect_log()[n_protect:]
        if [c["labels"] for c in calls] != [{}]:
            return f"B's text reached the API with a table: {[c['labels'] for c in calls]}"
        up = sent_to_model(rig, n_model)
        if "Marta" in up or "[PERSON_1]" not in up or "[PERSON_2]" in up:
            return f"the model received: {up[:200]}"
        out = text_in_chat(rb.json()) if chat else text_in_resp(rb.json())
        if "Henrik Solberg" not in out or "Marta" in out:
            return f"B's answer: {out!r}"
        # and A still has its own label table
        n_protect = len(rig.protect_log())
        http.post(url, json=body("Marta Kowalczyk left.", litellm_session_id=sid))
        mine = rig.protect_log()[n_protect:]
        if [e["text"] for e in mine[0]["labels"].get("entries", [])] != ["Marta Kowalczyk"]:
            return f"A's table: {mine[0]['labels']}"

    check("two keys with the same session id do not share labels", two_keys_one_session)

    def stream_header():
        """Overriding LiteLLM's stream hook must not lose the applied-guardrails response header."""
        with http.stream("POST", url, json=body("Henrik Solberg moved the meeting.", stream=True)) as r:
            header = r.headers.get("x-litellm-applied-guardrails", "")
            list(r.iter_lines())
        if "opami-protect" not in header:
            return f"header: {header!r}"

    check("streamed response keeps the applied-guardrails header", stream_header)

    if not chat:
        def previous_response(session, stream_first=False):
            def f():
                extra = {"litellm_session_id": session} if session else {}
                text1 = "Marta Kowalczyk sent the contract." if not stream_first else "Marta Kowalczyk sent the invoice."
                if stream_first:
                    rid = None
                    with http.stream("POST", url, json=body(text1, stream=True, **extra)) as r1:
                        for ev in sse(r1):
                            if ev.get("type") == "response.completed":
                                rid = ev["response"]["id"]
                    if not rid:
                        return "no response id in the streamed first turn"
                else:
                    r1 = http.post(url, json=body(text1, **extra))
                    if r1.status_code != 200:
                        return f"turn 1 status {r1.status_code}"
                    rid = r1.json()["id"]
                n_model, n_protect = len(rig.model_log()), len(rig.protect_log())
                r2 = http.post(url, json=body("Henrik Solberg signed it.", previous_response_id=rid, **extra))
                if r2.status_code != 200:
                    return f"turn 2 status {r2.status_code} {r2.text[:200]}"
                up = sent_to_model(rig, n_model)
                sent_texts = [c["text"] for c in rig.protect_log()[n_protect:]]
                out = text_in_resp(r2.json())
                if "Henrik" in up:
                    return "a real name reached the model"
                if sent_texts != ["Henrik Solberg signed it."]:
                    return f"the API received {sent_texts}"
                if "Henrik Solberg" not in out:
                    return f"answer: {out!r}"
                if "[PERSON_2]" not in up:
                    return ("turn 2 shows Henrik Solberg to the model as [PERSON_1], the label the provider already holds "
                            "for Marta Kowalczyk from turn 1: the two people share one label")
                # the label of turn 1 is restored too: the provider replays that history to the model
                r3 = http.post(url, json=body("Marta Kowalczyk again.", previous_response_id=r2.json()["id"], **extra))
                out3 = text_in_resp(r3.json()) if r3.status_code == 200 else ""
                if "Marta Kowalczyk" not in out3 or "[PERSON" in out3:
                    return f"turn 3 answer: {out3!r}"
            return f
        check("previous_response_id, second turn: masked, restored, only new text sent", previous_response(None))
        check("previous_response_id with litellm_session_id: labels stay distinct", previous_response("compat-session-1"))
        check("previous_response_id after a streamed first turn: labels stay distinct", previous_response(None, True))


# Failures that are findings about LiteLLM or the plugin's limits (see RESULTS.md), not regressions.
KNOWN_LIMITS = set()


def run_messages(rig, results):
    """The Anthropic Messages route (/v1/messages): the one Claude Code uses. LiteLLM sends its streams to the
    plugin as raw server-sent event bytes."""
    route, url = "messages", "/v1/messages"
    http = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})

    def body(content, **extra):
        msgs = content if isinstance(content, list) else [{"role": "user", "content": content}]
        return {"model": "fake-anthropic", "max_tokens": 200, "messages": msgs, **extra}

    def text_of(j):
        return "".join(b.get("text", "") for b in j.get("content") or [] if b.get("type") == "text")

    def check(name, fn):
        try:
            why = fn()
        except Exception as e:  # a crash is a failed check
            why = f"{type(e).__name__}: {e}"
        results.append({"route": route, "check": name, "ok": why is None, "note": why or ""})
        print(f"{'PASS' if why is None else 'FAIL'} [{route}] {name}" + (f": {why}" if why else ""), flush=True)

    def deltas(text, field, **extra):
        """The deltas of one streamed answer, and every event in order."""
        out, events = [], []
        with http.stream("POST", url, json=body(text, stream=True, **extra)) as r:
            if r.status_code != 200:
                raise RuntimeError(f"status {r.status_code}")
            for ev in sse(r):
                events.append(ev)
                if ev.get("type") == "content_block_delta" and field in (ev.get("delta") or {}):
                    out.append(ev["delta"][field])
        return out, events

    def plain():
        n = len(rig.model_log())
        r = http.post(url, json=body("Marta Kowalczyk wrote to us about invoice 41."))
        if r.status_code != 200:
            return f"status {r.status_code} {r.text[:200]}"
        sent = sent_to_model(rig, n)
        if "Marta" in sent or "[PERSON_1]" not in sent:
            return f"the model received: {sent[:200]}"
        out = text_of(r.json())
        if "Marta Kowalczyk" not in out or "[PERSON" in out:
            return f"answer: {out!r}"

    def streamed():
        n = len(rig.model_log())
        parts, events = deltas("Henrik Solberg moved the meeting to Friday.", "text")
        if "Henrik" in sent_to_model(rig, n):
            return "a real name reached the model"
        if "Henrik Solberg" not in "".join(parts):
            return f"streamed answer: {''.join(parts)!r}"
        if any("[" in d or "PERSON" in d for d in parts):
            return f"a delta holds a half or whole label: {[d for d in parts if '[' in d or 'PERSON' in d][:3]}"
        kinds = [e.get("type") for e in events if e.get("type") != "content_block_delta"]
        if kinds[-3:] != ["content_block_stop", "message_delta", "message_stop"] or kinds[0] != "message_start":
            return f"events out of order: {kinds}"

    def tool_call():
        n = len(rig.model_log())
        r = http.post(url, json=body("Email Henrik Solberg about the delay.", tools=TOOL_MSG))
        if r.status_code != 200:
            return f"status {r.status_code} {r.text[:200]}"
        if "Henrik" in sent_to_model(rig, n):
            return "a real name reached the model"
        use = next(b for b in r.json()["content"] if b.get("type") == "tool_use")
        if use["input"].get("to") != "Henrik Solberg" or "[PERSON" in json.dumps(use["input"]):
            return f"input: {use['input']}"

    def tool_call_streamed():
        parts, _ = deltas("Email Marta Kowalczyk about the refund.", "partial_json", tools=TOOL_MSG)
        joined = "".join(parts)
        if any("[" in p or "PERSON" in p for p in parts):
            return f"a delta holds a half or whole label: {[p for p in parts if '[' in p or 'PERSON' in p][:3]}"
        parsed = json.loads(joined)
        if parsed.get("to") != "Marta Kowalczyk":
            return f"streamed input: {joined[:200]!r}"

    def second_turn():
        first = "Marta Kowalczyk asked for a refund (messages)."
        parts, _ = deltas(first, "text")
        a1 = "".join(parts)
        new = "Henrik Solberg will call back (messages)."
        history = [{"role": "user", "content": first}, {"role": "assistant", "content": [{"type": "text", "text": a1}]},
                   {"role": "user", "content": [{"type": "text", "text": new}]}]
        n_model, n_protect = len(rig.model_log()), len(rig.protect_log())
        r2 = http.post(url, json=body(history))
        if r2.status_code != 200:
            return f"status {r2.status_code} {r2.text[:200]}"
        sent_texts = [c["text"] for c in rig.protect_log()[n_protect:]]
        if sent_texts != [new]:
            return f"the API received {sent_texts}"
        up = sent_to_model(rig, n_model)
        if "Marta" in up or "Henrik" in up:
            return "a real name reached the model"
        if "Henrik Solberg" not in text_of(r2.json()):
            return f"answer: {text_of(r2.json())!r}"

    check("plain answer restored", plain)
    check("streamed answer restored, no half label, events in order", streamed)
    check("tool_use input restored", tool_call)
    check("streamed tool_use input restored", tool_call_streamed)
    check("second turn after a streamed answer sends only the new text", second_turn)


def mcp_call(rig, http, args, session=None, name="lookup_customer"):
    body = {"server_id": "crm", "name": name, "arguments": args}
    if session:
        body["litellm_session_id"] = session
    return http.post("/mcp-rest/tools/call", json=body)


def tool_text(r):
    return " ".join(c.get("text", "") for c in (r.json().get("content") or []))


def tool_calls_seen(rig):
    return [json.loads(line) for line in rig.mcp_log.read_text().splitlines()] if rig.mcp_log.exists() else []


def run_mcp(rig, results):
    """MCP tool calls through the proxy's REST route (the same guardrail hooks as the /mcp transport)."""
    http = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})

    def check(name, fn):
        try:
            why = fn()
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        results.append({"route": "mcp", "check": name, "ok": why is None, "note": why or ""})
        print(f"{'PASS' if why is None else 'FAIL'} [mcp] {name}" + (f": {why}" if why else ""), flush=True)

    session = "mcp-conv-1"

    def restored_and_masked():
        chat = http.post("/v1/chat/completions", json={"model": "fake", "litellm_session_id": session,
                                                       "messages": [{"role": "user", "content": "Marta Kowalczyk asked about her account."}]})
        if chat.status_code != 200:
            return f"chat status {chat.status_code}"
        n_tool, n_protect = len(tool_calls_seen(rig)), len(rig.protect_log())
        r = mcp_call(rig, http, {"name": "[PERSON_1]", "city": "Lisbon"}, session)
        if r.status_code != 200:
            return f"status {r.status_code}: {r.text[:200]}"
        got = tool_calls_seen(rig)[n_tool:]
        if [g["name"] for g in got] != ["Marta Kowalczyk"]:
            return f"the tool received {got}"
        text = tool_text(r)
        if "Henrik" in text or "marta@example.com" in text or "Marta" in text:
            return f"the model would receive: {text[:200]}"
        if "[PERSON_1]" not in text or "[PERSON_2]" not in text or "[EMAIL_1]" not in text:
            return f"labels of the conversation are missing: {text[:200]}"
        sent = [c["text"] for c in rig.protect_log()[n_protect:]]
        if any("[PERSON_1]" in t for t in sent) or not any("Henrik Solberg" in t for t in sent):
            return f"the API received {[t[:60] for t in sent]}"

    def structured_text_masked():
        r = mcp_call(rig, http, {"name": "[PERSON_1]"}, session)
        body = json.dumps(r.json())
        if "Henrik" in body or "marta@example.com" in body:
            return "a value reached the model side in structured content"

    def no_session():
        n_tool = len(tool_calls_seen(rig))
        r = mcp_call(rig, http, {"name": "[PERSON_1]"})
        if r.status_code != 200 or [g["name"] for g in tool_calls_seen(rig)[n_tool:]] != ["[PERSON_1]"]:
            return f"the tool received {tool_calls_seen(rig)[n_tool:]}"
        text = tool_text(r)
        if "Henrik" in text or "marta@example.com" in text or "[PERSON_c" not in text or "[PERSON_1]" in text:
            return f"result: {text[:200]}"

    def other_key():
        other = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.keys['b']}"})
        n_tool = len(tool_calls_seen(rig))
        mcp_call(rig, other, {"name": "[PERSON_1]"}, session)
        if [g["name"] for g in tool_calls_seen(rig)[n_tool:]] != ["[PERSON_1]"]:
            return f"another key got the conversation's value: {tool_calls_seen(rig)[n_tool:]}"

    def forged_flags():
        """A client that writes MCP keys into a chat or Responses body is still masked as chat."""
        forged = {"mcp_tool_name": "lookup_customer", "mcp_tool_call_metadata": {"name": "x"}, "call_type": "call_mcp_tool"}
        n = len(rig.model_log())
        r1 = http.post("/v1/chat/completions", json={"model": "fake", "messages": [{"role": "user", "content": "Greta Berg's friend Marta Kowalczyk asked."}], **forged})
        r2 = http.post("/v1/responses", json={"model": "fake", "input": "Henrik Solberg asked.", **forged})
        up = sent_to_model(rig, n)
        if r1.status_code != 200 or r2.status_code != 200 or "Marta" in up or "Henrik" in up or "[PERSON_" not in up:
            return f"status {r1.status_code}/{r2.status_code}, the model received: {up[:200]}"

    def image_in_result():
        r = mcp_call(rig, http, {}, session, name="get_chart")
        kinds = [c.get("type") for c in (r.json().get("content") or [])]
        if r.status_code != 200 or "image" in kinds:
            return f"status {r.status_code}, the model would receive blocks of type {kinds}"

    def hidden_label_stays():
        """A label of the table that was never shown is not restored in a tool call."""
        n_tool = len(tool_calls_seen(rig))
        mcp_call(rig, http, {"name": "[PERSON_9]"}, session)
        if [g["name"] for g in tool_calls_seen(rig)[n_tool:]] != ["[PERSON_9]"]:
            return f"the tool received {tool_calls_seen(rig)[n_tool:]}"

    def resource_text():
        """The text of an embedded resource is text: it is masked before the model, with the conversation's labels."""
        r = mcp_call(rig, http, {}, session, name="get_note")
        body = json.dumps(r.json())
        if r.status_code != 200 or "Henrik" in body or "[PERSON_" not in body:
            return f"status {r.status_code}: {body[:240]}"

    check("the text of an embedded resource in a result is masked", resource_text)
    check("a chat or Responses body that claims to be an MCP call is still masked", forged_flags)
    check("an image in a tool result is removed with OPAMI_ATTACHMENTS=block", image_in_result)
    check("a label that was never shown to the model is not restored in a tool call", hidden_label_stays)
    check("arguments restored before the tool, result masked before the model", restored_and_masked)
    check("structured content of the result is masked too", structured_text_masked)
    check("a call with no session gets a table of its own and nothing is restored", no_session)
    check("another key with the same session id restores nothing", other_key)


def run_monitor(rig, results):
    """Monitor mode: the original text goes to the model, nothing is restored, the API is still asked once per new text."""
    http = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})

    def check(name, fn):
        try:
            why = fn()
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        results.append({"route": "monitor", "check": name, "ok": why is None, "note": why or ""})
        print(f"{'PASS' if why is None else 'FAIL'} [monitor] {name}" + (f": {why}" if why else ""), flush=True)

    def original_goes_on():
        n = len(rig.model_log())
        r = http.post("/v1/chat/completions", json={"model": "fake", "messages": [{"role": "user", "content": "Marta Kowalczyk wrote to us about invoice 7."}]})
        up = sent_to_model(rig, n)
        if r.status_code != 200 or "Marta Kowalczyk" not in up or "[PERSON" in up:
            return f"status {r.status_code}, the model received: {up[:200]}"

    def streamed_and_responses():
        n = len(rig.model_log())
        with http.stream("POST", "/v1/chat/completions", json={"model": "fake", "stream": True, "messages": [{"role": "user", "content": "Henrik Solberg called."}]}) as r:
            list(r.iter_lines())
        r2 = http.post("/v1/responses", json={"model": "fake", "input": "Henrik Solberg called again."})
        up = sent_to_model(rig, n)
        if r2.status_code != 200 or "[PERSON" in up or up.count("Henrik Solberg") < 2:
            return f"the model received: {up[:200]}"

    def new_text_only():
        n = len(rig.protect_log())
        first = "Marta Kowalczyk asked for a refund."
        r1 = http.post("/v1/chat/completions", json={"model": "fake", "messages": [{"role": "user", "content": first}]})
        a1 = text_in_chat(r1.json())
        new = "Henrik Solberg will call back."
        http.post("/v1/chat/completions", json={"model": "fake", "messages": [{"role": "user", "content": first}, {"role": "assistant", "content": a1}, {"role": "user", "content": new}]})
        sent = [c["text"] for c in rig.protect_log()[n:]]
        if sent != [first, new]:
            return f"the API received {sent}"

    def mcp_unchanged():
        n = len(tool_calls_seen(rig))
        r = mcp_call(rig, http, {"name": "[PERSON_1]"}, "mon-1")
        text = tool_text(r)
        if [g["name"] for g in tool_calls_seen(rig)[n:]] != ["[PERSON_1]"] or "Henrik Solberg" not in text or "marta@example.com" not in text:
            return f"the tool received {tool_calls_seen(rig)[n:]}, the model would receive: {text[:200]}"

    def api_down_goes_on():
        rig.protect.terminate()
        rig.protect.wait(10)
        n = len(rig.model_log())
        r = http.post("/v1/chat/completions", json={"model": "fake", "messages": [{"role": "user", "content": "Marta Kowalczyk is on the phone."}]})
        if r.status_code != 200 or len(rig.model_log()) != n + 1:
            return f"status {r.status_code}, requests reaching the model: {len(rig.model_log()) - n}"
        if "Marta Kowalczyk" not in sent_to_model(rig, n):
            return "the model did not receive the original text"

    check("the original text goes on, nothing is masked", original_goes_on)
    check("streamed chat and Responses go on unchanged", streamed_and_responses)
    check("only new text is sent to the API, the answer is known history", new_text_only)
    check("MCP arguments and result go on unchanged", mcp_unchanged)
    check("the API being down lets the request through (OPAMI_MONITOR_ON_ERROR=allow)", api_down_goes_on)


def run_report(rig, results):
    """The counters were written to Redis in the background, and the report command reads them: numbers only, no value."""
    if not rig.redis_url:
        print("SKIP [report] no redis-server found: counters and report not exercised", flush=True)
        return
    env = {**os.environ, "OPAMI_REDIS_URL": rig.redis_url, "OPAMI_API_KEY": "opk_test_key_000"}
    why, out = "no counters after 15 s", ""
    end = time.time() + 15
    while time.time() < end:
        done = subprocess.run([sys.executable, str(ROOT / "opami_guardrail.py"), "report", "--days", "7", "--format", "json"], env=env, capture_output=True, text=True)
        out = done.stdout
        try:
            total = json.loads(out)["current"]["total"]
        except ValueError:
            total = None
        if total and total["requests"] > 0 and total["detections"] > 0 and total["refused"] > 0:
            why = None
            break
        time.sleep(1)
    if why is None:
        text = subprocess.run([sys.executable, str(ROOT / "opami_guardrail.py"), "report", "--days", "7"], env=env, capture_output=True, text=True).stdout
        if any(v in out + text for v in ("Marta", "Henrik", "marta@example.com", "Kowalczyk", "Solberg")):
            why = "the report holds a value"
        elif "person.name.full" not in text:
            why = "no type in the report"
    results.append({"route": "report", "check": "counters are written to Redis and the report reads them, with no value", "ok": why is None, "note": why or ""})
    print(f"{'PASS' if why is None else 'FAIL'} [report] counters are written to Redis and the report reads them, with no value" + (f": {why}" if why else ""), flush=True)


def run_protect(rig, results, mcp_supported):
    run_route(rig, "chat", results)
    run_route(rig, "responses", results)
    run_messages(rig, results)
    if mcp_supported:
        run_mcp(rig, results)
    else:
        print("SKIP [mcp] this LiteLLM has no post_mcp_call hook: MCP traffic is not covered", flush=True)
    run_report(rig, results)
    # last: the API is down, the request must fail closed
    rig.protect.terminate()
    rig.protect.wait(10)
    if mcp_supported:
        http = httpx.Client(base_url=rig.proxy_url, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})
        n_tool = len(tool_calls_seen(rig))
        r = mcp_call(rig, http, {"name": "Zed Quinn"}, "mcp-conv-1")  # a result the plugin has not seen: it needs the API
        body = r.text
        ok = (r.status_code >= 400 or r.json().get("isError")) and "Henrik" not in body and "marta@example.com" not in body
        note = "" if ok else f"status {r.status_code}: {body[:200]}"
        results.append({"route": "mcp", "check": "API down: the tool result is blocked", "ok": bool(ok), "note": note})
        print(f"{'PASS' if ok else 'FAIL'} [mcp] API down: the tool result is blocked" + (f": {note}" if note else ""), flush=True)
    for route, url, payload in (("chat", "/v1/chat/completions", {"model": "fake", "messages": [{"role": "user", "content": "Marta Kowalczyk is on the phone."}]}),
                                ("responses", "/v1/responses", {"model": "fake", "input": "Marta Kowalczyk is on the phone."}),
                                ("messages", "/v1/messages", {"model": "fake-anthropic", "max_tokens": 50, "messages": [{"role": "user", "content": "Marta Kowalczyk is on the phone."}]})):
        n = len(rig.model_log())
        r = httpx.post(rig.proxy_url + url, json=payload, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})
        ok = r.status_code >= 400 and len(rig.model_log()) == n
        note = "" if ok else f"status {r.status_code}, requests reaching the model: {len(rig.model_log()) - n}"
        results.append({"route": route, "check": "API down: request fails closed", "ok": ok, "note": note})
        print(f"{'PASS' if ok else 'FAIL'} [{route}] API down: request fails closed" + (f": {note}" if note else ""), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="write the results to this file")
    ap.add_argument("--monitor", action="store_true", help="run the checks of monitor mode instead of protect mode")
    ap.add_argument("--expect-known-limits", action="store_true",
                    help="exit 1 only for a failure that is not a known limit, or a known limit that now passes")
    args = ap.parse_args()
    import litellm  # noqa: F401  (fails early when LiteLLM is not installed)
    from importlib.metadata import version
    ver = version("litellm")
    print(f"LiteLLM {ver}", flush=True)
    from litellm.proxy.utils import ProxyLogging
    mcp_supported = hasattr(ProxyLogging, "post_mcp_call_hook")
    rig = Rig("monitor" if args.monitor else "protect")
    results = []
    try:
        rig.start()
        if args.monitor:
            run_monitor(rig, results)
        else:
            run_protect(rig, results, mcp_supported)
    finally:
        rig.stop()
    sys.exit(_finish(results, ver, args))


def _finish(results, ver, args):
    if args.json:
        Path(args.json).write_text(json.dumps({"litellm": ver, "results": results}, indent=1))
    failed = [r for r in results if not r["ok"]]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    if args.expect_known_limits:
        surprise = [r for r in results if (not r["ok"]) != ((r["route"], r["check"]) in KNOWN_LIMITS)]
        for r in surprise:
            print(f"UNEXPECTED [{r['route']}] {r['check']}: {'failed' if not r['ok'] else 'now passes'}")
        return 1 if surprise else 0
    return 1 if failed else 0


if __name__ == "__main__":
    main()
