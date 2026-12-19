"""Compatibility checks of the plugin against one installed LiteLLM version.

Run it with the Python of the environment that has LiteLLM installed:

    .venvs/1.114.1/bin/python compat/run.py [--json results.json]

It starts the two stand-ins (fake_protect.py, fake_model.py) and a LiteLLM proxy with the plugin,
on free ports, then sends requests through the proxy: the chat completions route first, then the
OpenAI Responses route. One line per check. Exit code 1 when a check fails. It stops what it
started by process id. No real API and no key is used.
"""
import argparse
import json
import secrets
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
TOOL_RESP = [{"type": "function", "name": "send_note", "parameters": {"type": "object", "properties": {"to": {"type": "string"}, "note": {"type": "string"}}}}]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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
    def __init__(self):
        self.procs = []
        self.tmp = tempfile.TemporaryDirectory()
        self.protect_port, self.model_port, self.proxy_port = free_port(), free_port(), free_port()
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
        self.procs += [self.protect, model]
        wait_for(self.protect_url + "/_log", self.procs)
        wait_for(self.model_url + "/_log", self.procs)
        # the documented install: the plugin file sits next to the config
        cfg = Path(self.tmp.name)
        (cfg / "opami_guardrail.py").symlink_to(ROOT / "opami_guardrail.py")
        (cfg / "compat_auth.py").write_text(f"""from litellm.proxy._types import UserAPIKeyAuth

KEYS = {{{", ".join(f'"{v}": "hash-{k}"' for k, v in self.keys.items())}}}


async def user_api_key_auth(request, api_key):
    token = api_key.removeprefix("Bearer ")
    if token not in KEYS:
        raise Exception("unknown key")
    return UserAPIKeyAuth(api_key=KEYS[token], user_id="user-" + KEYS[token])
""")
        (cfg / "config.yaml").write_text(f"""general_settings:
  custom_auth: compat_auth.user_api_key_auth

model_list:
  - model_name: fake
    litellm_params:
      model: openai/fake-model
      api_base: {self.model_url}/v1
      api_key: not-a-key

guardrails:
  - guardrail_name: "opami-protect"
    litellm_params:
      guardrail: opami_guardrail.OpamiProtect
      mode: [pre_call, post_call]
      api_key: os.environ/OPAMI_API_KEY
      default_on: true
""")
        env = {"PATH": str(Path(py).parent) + ":/usr/bin:/bin", "HOME": self.tmp.name, "OPAMI_API_KEY": "opk_test_key_000",
               "OPAMI_BASE_URL": self.protect_url, "OPAMI_ATTACHMENTS": "block", "LITELLM_MODE": "PRODUCTION", "LITELLM_MASTER_KEY": self.master,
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
        first = "Marta Kowalczyk asked for a refund."
        r1 = http.post(url, json=body(first))
        if r1.status_code != 200:
            return f"status {r1.status_code}"
        a1 = text_in_chat(r1.json()) if chat else text_in_resp(r1.json())
        new = "Henrik Solberg will call back."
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="write the results to this file")
    ap.add_argument("--expect-known-limits", action="store_true",
                    help="exit 1 only for a failure that is not a known limit, or a known limit that now passes")
    args = ap.parse_args()
    import litellm  # noqa: F401  (fails early when LiteLLM is not installed)
    from importlib.metadata import version
    ver = version("litellm")
    print(f"LiteLLM {ver}", flush=True)
    rig = Rig()
    results = []
    try:
        rig.start()
        run_route(rig, "chat", results)
        run_route(rig, "responses", results)
        # last: the API is down, the request must fail closed
        rig.protect.terminate()
        rig.protect.wait(10)
        for route, url, payload in (("chat", "/v1/chat/completions", {"model": "fake", "messages": [{"role": "user", "content": "Marta Kowalczyk is on the phone."}]}),
                                    ("responses", "/v1/responses", {"model": "fake", "input": "Marta Kowalczyk is on the phone."})):
            n = len(rig.model_log())
            r = httpx.post(rig.proxy_url + url, json=payload, timeout=60, headers={"Authorization": f"Bearer {rig.key}"})
            ok = r.status_code >= 400 and len(rig.model_log()) == n
            note = "" if ok else f"status {r.status_code}, requests reaching the model: {len(rig.model_log()) - n}"
            results.append({"route": route, "check": "API down: request fails closed", "ok": ok, "note": note})
            print(f"{'PASS' if ok else 'FAIL'} [{route}] API down: request fails closed" + (f": {note}" if note else ""), flush=True)
    finally:
        rig.stop()
    if args.json:
        Path(args.json).write_text(json.dumps({"litellm": ver, "results": results}, indent=1))
    failed = [r for r in results if not r["ok"]]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    if args.expect_known_limits:
        surprise = [r for r in results if (not r["ok"]) != ((r["route"], r["check"]) in KNOWN_LIMITS)]
        for r in surprise:
            print(f"UNEXPECTED [{r['route']}] {r['check']}: {'failed' if not r['ok'] else 'now passes'}")
        sys.exit(1 if surprise else 0)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
