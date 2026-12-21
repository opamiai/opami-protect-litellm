"""A local OpenAI-compatible stand-in for a model provider, for the compatibility checks.

POST /v1/chat/completions, POST /v1/responses and POST /v1/messages (Anthropic). The reply names the labels found in the last
user message. Streamed replies come in 3-character chunks. When `tools` is sent, the reply is a
tool call whose arguments hold those labels. GET /_log returns every request received.
Standard library only.

    python fake_model.py --port 8802
"""
import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LABEL = re.compile(r"\[[A-Z_]+_\d+\]")
LOG = []
STORED = {}  # response id -> input text, for previous_response_id
CHUNK = 3


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def labels_in(text):
    return list(dict.fromkeys(LABEL.findall(text)))


def reply_text(last):
    found = labels_in(last)
    if not found:
        return "Noted, I will take care of it."
    return f"Noted. This concerns {', '.join(found)}. I will follow up with {found[0]} today."


def chunks(s):
    return [s[i:i + CHUNK] for i in range(0, len(s), CHUNK)]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # a streamed body ends when the connection closes

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse_start(self):
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

    def _sse(self, obj, event=None):
        if event:
            self.wfile.write(f"event: {event}\n".encode())
        data = obj if isinstance(obj, str) else json.dumps(obj)
        self.wfile.write(f"data: {data}\n\n".encode())
        self.wfile.flush()

    def do_GET(self):
        if self.path == "/_log":
            return self._json(LOG)
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        LOG.append({"path": self.path, "body": body})
        if self.path.endswith("/chat/completions"):
            return self.chat(body)
        if self.path.endswith("/responses"):
            return self.responses_route(body)
        if self.path.endswith("/messages"):
            return self.messages(body)
        self._json({"error": "not found"}, 404)

    # ---- chat completions

    def chat(self, body):
        msgs = body.get("messages") or []
        last = next((text_of(m.get("content")) for m in reversed(msgs) if m.get("role") == "user"), "")
        base = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "created": 1, "model": body.get("model", "fake")}
        if body.get("tools"):
            found = labels_in(last)
            args = json.dumps({"to": found[0] if found else "nobody", "note": last})
            call = {"id": "call_1", "type": "function", "function": {"name": body["tools"][0]["function"]["name"], "arguments": args}}
            if not body.get("stream"):
                return self._json({**base, "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
            self._sse_start()
            first = {"index": 0, "id": "call_1", "type": "function", "function": {"name": call["function"]["name"], "arguments": ""}}
            self._sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [first]}, "finish_reason": None}]})
            for piece in chunks(args):
                self._sse({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": piece}}]}, "finish_reason": None}]})
            self._sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
            return self._sse("[DONE]")
        text = reply_text(last)
        if not body.get("stream"):
            return self._json({**base, "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        self._sse_start()
        self._sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
        for piece in chunks(text):
            self._sse({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
        self._sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        self._sse("[DONE]")

    # ---- responses

    def responses_route(self, body):
        inp = body.get("input")
        if isinstance(inp, str):
            last = inp
        else:
            last = next((text_of(m.get("content")) for m in reversed(inp or []) if isinstance(m, dict) and m.get("role") == "user"), "")
        rid = f"resp_fake_{len(LOG)}"
        STORED[rid] = last
        found = labels_in(last)
        base = {"id": rid, "object": "response", "created_at": 1, "model": body.get("model", "fake"), "status": "completed",
                "previous_response_id": body.get("previous_response_id")}
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        if body.get("tools"):
            args = json.dumps({"to": found[0] if found else "nobody", "note": last})
            item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": body["tools"][0]["name"],
                    "arguments": args, "status": "completed"}
            output = [item]
        else:
            text = reply_text(last)
            item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}]}
            output = [item]
        if not body.get("stream"):
            return self._json({**base, "output": output, "usage": usage})
        self._sse_start()
        self._sse({"type": "response.created", "response": {**base, "status": "in_progress", "output": []}}, "response.created")
        if body.get("tools"):
            self._sse({"type": "response.output_item.added", "output_index": 0, "item": {**item, "arguments": ""}}, "response.output_item.added")
            for piece in chunks(item["arguments"]):
                self._sse({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0, "delta": piece}, "response.function_call_arguments.delta")
            self._sse({"type": "response.function_call_arguments.done", "item_id": "fc_1", "output_index": 0, "arguments": item["arguments"]}, "response.function_call_arguments.done")
        else:
            self._sse({"type": "response.output_item.added", "output_index": 0, "item": {**item, "content": [], "status": "in_progress"}}, "response.output_item.added")
            self._sse({"type": "response.content_part.added", "item_id": "msg_1", "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}}, "response.content_part.added")
            for piece in chunks(text):
                self._sse({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": piece}, "response.output_text.delta")
            self._sse({"type": "response.output_text.done", "item_id": "msg_1", "output_index": 0, "content_index": 0, "text": text}, "response.output_text.done")
        self._sse({"type": "response.output_item.done", "output_index": 0, "item": item}, "response.output_item.done")
        self._sse({"type": "response.completed", "response": {**base, "output": output, "usage": usage}}, "response.completed")

    # ---- Anthropic messages

    def messages(self, body):
        msgs = body.get("messages") or []
        last = next((text_of(m.get("content")) for m in reversed(msgs) if m.get("role") == "user"), "")
        found = labels_in(last)
        base = {"id": "msg_fake", "type": "message", "role": "assistant", "model": body.get("model", "fake")}
        usage = {"input_tokens": 1, "output_tokens": 1}
        if body.get("tools"):
            block = {"type": "tool_use", "id": "toolu_1", "name": body["tools"][0]["name"],
                     "input": {"to": found[0] if found else "nobody", "note": last}}
            stop, start, pieces = "tool_use", {**block, "input": {}}, chunks(json.dumps(block["input"]))
            delta = lambda p: {"type": "input_json_delta", "partial_json": p}
        else:
            block = {"type": "text", "text": reply_text(last)}
            stop, start, pieces = "end_turn", {"type": "text", "text": ""}, chunks(block["text"])
            delta = lambda p: {"type": "text_delta", "text": p}
        if not body.get("stream"):
            return self._json({**base, "content": [block], "stop_reason": stop, "stop_sequence": None, "usage": usage})
        self._sse_start()
        self._sse({"type": "message_start", "message": {**base, "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}}, "message_start")
        self._sse({"type": "content_block_start", "index": 0, "content_block": start}, "content_block_start")
        self._sse({"type": "ping"}, "ping")
        for piece in pieces:
            self._sse({"type": "content_block_delta", "index": 0, "delta": delta(piece)}, "content_block_delta")
        self._sse({"type": "content_block_stop", "index": 0}, "content_block_stop")
        self._sse({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}, "message_delta")
        self._sse({"type": "message_stop"}, "message_stop")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    args = ap.parse_args()
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
