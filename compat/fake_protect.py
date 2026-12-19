"""A local stand-in for the Opami Protect API, for the compatibility checks.

Implements POST /v1/detect with `output: placeholders` and a `labels` table in and out.
It masks a fixed list of names. It answers 401 without a bearer key.
GET /_log returns every detect call received. Standard library only.

    python fake_protect.py --port 8801
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAMES = {"Marta Kowalczyk": "person.name.full", "Henrik Solberg": "person.name.full", "marta@example.com": "contact.email"}
WORD = {"person.name.full": "PERSON", "contact.email": "EMAIL"}
LOG = []


def detect(text, table):
    entries = list((table or {}).get("entries") or [])
    for name, ty in NAMES.items():
        if name in text and not any(e["text"] == name for e in entries):
            used = [int(e["placeholder"].strip("[]").rsplit("_", 1)[1]) for e in entries
                    if e["placeholder"].startswith("[" + WORD[ty] + "_")]
            entries.append({"placeholder": f"[{WORD[ty]}_{1 + max(used or [0])}]", "text": name, "type": ty})
    masked = text
    for e in entries:
        masked = masked.replace(e["text"], e["placeholder"])
    return {"placeholder_text": masked, "labels": {"language": "en", "entries": entries},
            "usage": {"characters": len(text)}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/_log":
            return self._send(200, LOG)
        if self.path == "/readyz":  # the health request of the plugin: content-free, no key
            return self._send(200, {"status": "ok"})
        self._send(404, {"error": {"code": "not_found"}})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        if self.path != "/v1/detect":
            return self._send(404, {"error": {"code": "not_found"}})
        if not (self.headers.get("authorization") or "").startswith("Bearer ") or len(self.headers["authorization"]) < 10:
            return self._send(401, {"error": {"code": "unauthorized"}})
        if body.get("output") != "placeholders" or not isinstance(body.get("text"), str):
            return self._send(422, {"error": {"code": "invalid_request"}})
        LOG.append({"text": body["text"], "labels": body.get("labels") or {}})
        self._send(200, detect(body["text"], body.get("labels")))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to be reached from a container")
    args = ap.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
