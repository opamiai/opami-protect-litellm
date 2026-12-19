"""A tiny MCP server for the compatibility checks (streamable HTTP, needs the `mcp` package that LiteLLM brings).

One tool, `lookup_customer(name, city)`: it writes the arguments it received to the file named by
FAKE_MCP_LOG (one JSON line per call) and answers with structured content that holds the name it was
given, an account manager and an email address.

    FAKE_MCP_LOG=calls.jsonl python fake_mcp.py --port 8803
"""
import argparse
import json
import os

import base64

from mcp.server.mcpserver import Image, MCPServer

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def build(port):
    mcp = MCPServer("fake-crm")

    @mcp.tool()
    def lookup_customer(name: str, city: str = "") -> dict:
        """Find a customer by name."""
        with open(os.environ["FAKE_MCP_LOG"], "a") as f:
            f.write(json.dumps({"name": name, "city": city}) + "\n")
        return {"summary": f"Customer record for {name}, account manager Henrik Solberg.",
                "contacts": [{"email": "marta@example.com", "label": name}]}

    @mcp.tool()
    def get_chart() -> Image:
        """A picture, to see how an image block in a result is handled."""
        return Image(data=PNG, format="png")

    @mcp.tool()
    def get_note():
        """A note, as an embedded text resource."""
        from mcp.types import EmbeddedResource, TextResourceContents
        return [EmbeddedResource(type="resource", resource=TextResourceContents(uri="note://1", mimeType="text/plain", text="The account manager is Henrik Solberg."))]
    return mcp


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    args = ap.parse_args()
    build(args.port).run(transport="streamable-http", host="127.0.0.1", port=args.port)
