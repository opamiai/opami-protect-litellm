"""Checks of the plugin. Run: python test_opami_guardrail.py
The label rules themselves live in the Opami Protect API and are tested there; here the API is a stub."""
import asyncio
import json
import os
import re
from datetime import datetime, timezone
from types import SimpleNamespace as NS

os.environ.setdefault("OPAMI_API_KEY", "opk_test")
from opami_guardrail import RedisStore, OpamiProtect, __version__, _get, holdback, note_spellings, restore, split_text, values_of

NAMES = {"Marta Kowalczyk": "person.name.full", "Henrik Solberg": "person.name.full", "marta@example.com": "contact.email"}
WORD = {"person.name.full": "PERSON", "contact.email": "EMAIL"}


def plugin():
    """A plugin whose API is a stub: it masks the names above, keeps the table's labels, and records its calls."""
    g = OpamiProtect(api_key="opk_test")
    g.calls = []

    async def detect(text, table):
        g.calls.append((text, table))
        entries = list((table or {}).get("entries") or [])
        for name, ty in NAMES.items():
            if name in text and not any(e["text"] == name for e in entries):
                n = 1 + max([int(e["placeholder"].strip("[]").rsplit("_", 1)[1]) for e in entries
                             if e["placeholder"].startswith("[" + WORD[ty] + "_")] or [0])
                entries.append({"placeholder": f"[{WORD[ty]}_{n}]", "text": name, "type": ty})
        masked = text
        for e in entries:
            masked = masked.replace(e["text"], e["placeholder"])
        return {"placeholder_text": masked, "labels": {"language": "en", "entries": entries}}

    g._detect = detect
    return g


def turn(g, messages, answer, session=None):
    """One call through the plugin: returns (what the model receives, what the application gets back)."""
    async def go():
        req = {"messages": messages, "metadata": {"user_api_key_hash": "k1"}}
        if session:
            req["litellm_session_id"] = session
        sent = await g.apply_guardrail({"texts": [m["content"] for m in messages]}, req, "request")
        got = await g.apply_guardrail({"texts": [answer(sent["texts"])]}, req, "response")
        return sent["texts"], got["texts"][0]
    return asyncio.run(go())


def test_only_new_text_is_sent_and_the_table_travels_with_it():
    g = plugin()
    m1 = [{"role": "user", "content": "Marta Kowalczyk wrote to us."}]
    sent, back = turn(g, m1, lambda t: "I will answer [PERSON_1] today.")
    assert sent == ["[PERSON_1] wrote to us."] and back == "I will answer Marta Kowalczyk today."
    assert [c[0] for c in g.calls] == ["Marta Kowalczyk wrote to us."] and g.calls[0][1] == {}
    m2 = m1 + [{"role": "assistant", "content": back}, {"role": "user", "content": "Copy Henrik Solberg and Marta Kowalczyk."}]
    sent, back = turn(g, m2, lambda t: "Done, [PERSON_2] is in copy.")
    assert sent == ["[PERSON_1] wrote to us.", "I will answer [PERSON_1] today.", "Copy [PERSON_2] and [PERSON_1]."]
    assert back == "Done, Henrik Solberg is in copy."
    # the second turn sent one text only (not the history, not the model's answer), with the first turn's table
    assert [c[0] for c in g.calls[1:]] == ["Copy Henrik Solberg and Marta Kowalczyk."]
    assert [e["text"] for e in g.calls[1][1]["entries"]] == ["Marta Kowalczyk"]


def test_an_answer_without_labels_is_not_sent_when_it_comes_back_as_history():
    g = plugin()
    m1 = [{"role": "user", "content": "What should we check first?"}]
    _, back = turn(g, m1, lambda t: "Check the booking number.")
    turn(g, m1 + [{"role": "assistant", "content": back}, {"role": "user", "content": "And then?"}], lambda t: "Call the carrier.")
    assert [c[0] for c in g.calls] == ["What should we check first?", "And then?"]


def test_without_a_session_id_the_conversation_is_found_by_its_own_history():
    g = plugin()
    a = [{"role": "user", "content": "Marta Kowalczyk wrote to us."}]
    b = [{"role": "user", "content": "Henrik Solberg called."}]
    assert turn(g, a, lambda t: "ok")[0] == ["[PERSON_1] wrote to us."]
    assert turn(g, b, lambda t: "ok")[0] == ["[PERSON_1] called."]          # another conversation: its own table
    a2 = a + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "Henrik Solberg too."}]
    assert turn(g, a2, lambda t: "ok")[0][-1] == "[PERSON_2] too."          # the first conversation goes on
    assert turn(g, b, lambda t: "Tell [PERSON_1].")[1] == "Tell Henrik Solberg."
    n = len(g.calls)
    turn(g, a2, lambda t: "ok")                                             # the same call again: nothing new to send
    assert len(g.calls) == n


def test_two_callers_who_start_the_same_way_never_share_what_came_after():
    g = plugin()
    hi = [{"role": "user", "content": "Hi"}]
    _, back = turn(g, hi, lambda t: "Hello.")
    rest = hi + [{"role": "assistant", "content": back}]
    turn(g, rest + [{"role": "user", "content": "Marta Kowalczyk wrote to us."}], lambda t: "ok")
    # a second caller with the same opening: its table starts from the shared opening only
    sent, got = turn(g, rest + [{"role": "user", "content": "Henrik Solberg called."}], lambda t: "Tell [PERSON_1] and [PERSON_2].")
    assert sent[-1] == "[PERSON_1] called." and got == "Tell Henrik Solberg and [PERSON_2]."
    assert all("Marta" not in e["text"] for e in g.calls[-1][1].get("entries", []))


def test_only_labels_shown_to_the_model_in_this_call_are_put_back():
    g = plugin()
    turn(g, [{"role": "user", "content": "Marta Kowalczyk wrote to us."}], lambda t: "ok", session="s1")
    # the same session, a call that does not carry that message: the label was not shown, it stays
    assert turn(g, [{"role": "user", "content": "Any news?"}], lambda t: "Ask [PERSON_1].", session="s1")[1] == "Ask [PERSON_1]."
    # a label the user typed is not a label the plugin made
    assert turn(g, [{"role": "user", "content": "Who is [PERSON_1]?"}], lambda t: "[PERSON_1] is unknown.", session="s1")[1] == "[PERSON_1] is unknown."


def test_a_session_id_keeps_two_conversations_apart():
    g = plugin()
    m = [{"role": "user", "content": "Henrik Solberg called."}]
    turn(g, [{"role": "user", "content": "Marta Kowalczyk wrote to us."}], lambda t: "ok", session="s1")
    assert turn(g, m, lambda t: "Tell [PERSON_1].", session="s2") == (["[PERSON_1] called."], "Tell Henrik Solberg.")
    assert turn(g, m, lambda t: "ok", session="s1")[0] == ["[PERSON_2] called."]


def test_an_api_that_returns_no_table_is_refused():
    g = OpamiProtect(api_key="opk_test")

    class Old:
        status_code, headers = 200, {}

        def json(self):
            return {"placeholder_text": "x", "placeholders": []}

    async def post(*a, **k):
        return Old()
    g.http.post = post
    try:
        asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, {"messages": [], "metadata": {}}, "request"))
    except Exception as e:
        assert "label table" in str(e)
    else:
        raise AssertionError("not refused")


def test_files_and_images_pass_by_default_and_are_refused_when_the_gateway_says_so():
    msgs = [{"role": "user", "content": [{"type": "text", "text": "Who is in this picture?"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]

    def call(g):
        return asyncio.run(g.apply_guardrail({"texts": ["Who is in this picture?"]}, {"messages": msgs, "metadata": {}}, "request"))
    assert call(plugin())["texts"] == ["Who is in this picture?"]
    g = plugin()
    g.attachments = "block"
    try:
        call(g)
    except Exception as e:
        assert "file or an image" in str(e) and not g.calls        # refused before anything is sent
    else:
        raise AssertionError("not refused")
    pdf = [{"role": "user", "content": [{"type": "file", "file": {"file_id": "f_1"}}]}]
    try:
        asyncio.run(g.apply_guardrail({"texts": ["x y z"]}, {"messages": pdf, "metadata": {}}, "request"))
    except Exception as e:
        assert "file or an image" in str(e)
    else:
        raise AssertionError("not refused")
    # an image alone, with no text, and an image inside a tool result are refused too
    for bad in ([{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}],
                [{"role": "user", "content": [{"type": "tool_result", "content": [{"type": "image", "source": {"data": "AAAA"}}]}]}]):
        try:
            asyncio.run(g.apply_guardrail({"texts": []}, {"messages": bad, "metadata": {}}, "request"))
        except Exception as e:
            assert "file or an image" in str(e)
        else:
            raise AssertionError("not refused")
    text_only = [{"role": "user", "content": [{"type": "text", "text": "Marta Kowalczyk wrote to us."}]}]
    assert asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote to us."]}, {"messages": text_only, "metadata": {}}, "request"))["texts"] == ["[PERSON_1] wrote to us."]


def test_restore_uses_the_first_entry_of_a_label_and_leaves_unknown_labels():
    table = {"entries": [{"placeholder": "[PERSON_1]", "text": "Marta Kowalczyk", "type": "person.name.full"},
                         {"placeholder": "[PERSON_1]", "text": "Marta", "type": "person.name.first"},
                         {"placeholder": "[EMAIL_1]", "text": "marta@example.com", "type": "contact.email"}]}
    assert restore("Reply to [PERSON_1] at [EMAIL_1], copy [PERSON_9] and [person_1].", values_of(table)) == \
        "Reply to Marta Kowalczyk at marta@example.com, copy [PERSON_9] and Marta Kowalczyk."
    assert restore("no table", values_of(None)) == "no table"


def test_holdback_keeps_a_half_streamed_label_back():
    assert holdback("I will call [PERS") == 5
    assert holdback("I will call [PERSON_1") == 9
    assert holdback("I will call [PERSON_1]") == 0
    assert holdback("plain text") == 0
    values = {"[PERSON_1]": "Ana"}
    sent, answer = "", "Hello [PERSON_1], welcome."
    for i in range(1, len(answer) + 1):  # one character per chunk: nothing already sent may change
        r = restore(answer[:i], values)
        keep = len(r) - (holdback(r) if i < len(answer) else 0)
        assert r[:keep].startswith(sent)
        sent = r[:keep]
    assert sent == "Hello Ana, welcome."


def test_long_text_is_split_under_the_limit():
    parts = split_text("word " * 10_000, limit=18_000)
    assert "".join(parts) == "word " * 10_000 and all(len(p) <= 18_000 for p in parts) and len(parts) == 3
    assert not re.search(r"\S$", parts[0])  # cut at a space


def test_a_stream_holds_back_a_label_split_across_deltas_and_escapes_values_in_json():
    from opami_guardrail import _Stream
    values = {"[PERSON_1]": 'Ana "the boss" Lima'}
    s = _Stream(values)
    out = [s.feed(d) for d in ["Hi [PE", "RSON", "_1], bye [", "x"]] + [s.flush()]
    assert "".join(out) == 'Hi Ana "the boss" Lima, bye [x' and not any("[PE" in o or "RSON" in o for o in out[:3])
    j = _Stream(values, as_json=True)
    args = '{"to": "[PERSON_1]"}'
    assert json.loads("".join(j.feed(args[i:i + 3]) for i in range(0, len(args), 3)) + j.flush()) == {"to": 'Ana "the boss" Lima'}


def chunk(content=None, args=None, finish=None, index=0, tindex=0):
    tc = [NS(index=tindex, function=NS(arguments=args))] if args is not None else None
    return NS(choices=[NS(index=index, finish_reason=finish, delta=NS(content=content, tool_calls=tc))])


def opened(g, text, **extra):
    """A request that went through the request phase, for the stream tests."""
    req = {"messages": [{"role": "user", "content": text}], "metadata": {"user_api_key_hash": "k1"}, "stream": True, **extra}
    asyncio.run(g.apply_guardrail({"texts": [text]}, req, "request"))
    return req


async def run_stream(g, items, request_data):
    async def source():
        for i in items:
            yield i
    return [i async for i in g.async_post_call_streaming_iterator_hook(None, source(), request_data)]


def test_streamed_chat_answers_and_tool_call_arguments_are_restored_without_a_half_label():
    g = plugin()
    req = opened(g, "Marta Kowalczyk wrote to us.")
    answer = "Call [PERSON_1] now."
    chunks = [chunk(content=answer[i:i + 3]) for i in range(0, len(answer), 3)] + [chunk(finish="stop")]
    got = asyncio.run(run_stream(g, chunks, req))
    texts = [c.choices[0].delta.content or "" for c in got]
    assert "".join(texts) == "Call Marta Kowalczyk now." and not any("[" in t or "PERSON" in t for t in texts)
    req = opened(g, "Marta Kowalczyk wrote to us.")
    args = '{"to": "[PERSON_1]", "n": 2}'
    chunks = [chunk(args=args[i:i + 3]) for i in range(0, len(args), 3)] + [chunk(finish="tool_calls")]
    got = asyncio.run(run_stream(g, chunks, req))
    pieces = [c.choices[0].delta.tool_calls[0].function.arguments for c in got if c.choices[0].delta.tool_calls]
    assert json.loads("".join(pieces)) == {"to": "Marta Kowalczyk", "n": 2} and not any("[" in t and "]" not in t for t in pieces)
    # the streamed answer comes back as history later: it is remembered, so it is not sent to the API
    req = opened(g, "Marta Kowalczyk wrote to us.")
    asyncio.run(run_stream(g, [chunk(content="Call [PERSON_1] now."), chunk(finish="stop")], req))
    req2 = {"messages": req["messages"] + [{"role": "assistant", "content": "Call Marta Kowalczyk now."}, {"role": "user", "content": "Thanks."}], "metadata": {"user_api_key_hash": "k1"}}
    n = len(g.calls)
    asyncio.run(g.apply_guardrail({"texts": [m["content"] for m in req2["messages"]]}, req2, "request"))
    assert [c[0] for c in g.calls[n:]] == ["Thanks."]


def test_streamed_responses_events_are_restored_and_the_response_is_linked():
    g = plugin()
    req = opened(g, "Marta Kowalczyk wrote.")
    answer = "Ask [PERSON_1] today."
    ev = lambda t, **k: {"type": t, **k}
    events = [ev("response.created", response={"id": "resp_1", "output": []})]
    events += [ev("response.output_text.delta", item_id="m", content_index=0, delta=answer[i:i + 3]) for i in range(0, len(answer), 3)]
    events += [ev("response.output_text.done", item_id="m", content_index=0, text=answer),
               ev("response.completed", response={"id": "resp_1", "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]},
                                                                            {"type": "function_call", "arguments": '{"to": "[PERSON_1]"}'}]})]
    got = asyncio.run(run_stream(g, events, req))
    deltas = [e["delta"] for e in got if e["type"] == "response.output_text.delta"]
    assert "".join(deltas) == "Ask Marta Kowalczyk today." and not any("[" in d for d in deltas)
    assert got[-2]["text"] == "Ask Marta Kowalczyk today."
    out = got[-1]["response"]["output"]
    assert out[0]["content"][0]["text"] == "Ask Marta Kowalczyk today." and json.loads(out[1]["arguments"]) == {"to": "Marta Kowalczyk"}
    # the id of this response leads to this conversation
    req2 = {"input": "Henrik Solberg signed.", "previous_response_id": "resp_1", "metadata": {"user_api_key_hash": "k1"}}
    sent = asyncio.run(g.apply_guardrail({"texts": ["Henrik Solberg signed."]}, req2, "request"))
    assert sent["texts"] == ["[PERSON_2] signed."]


def sse_frame(data):
    return f"event: {data['type']}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def sse_events(items):
    """The events of the byte chunks a stream hook yielded, parsed back."""
    raw = b"".join(i if isinstance(i, bytes) else i.encode() for i in items).decode()
    return [json.loads(line[6:]) for frame in raw.split("\n\n") for line in frame.split("\n") if line.startswith("data: ")]


def anthropic_stream(answer, args, thinking):
    """An Anthropic Messages stream: a thinking block, a text block and a tool call, in 3-character deltas."""
    ev = [{"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": []}},
          {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}]
    ev += [{"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": thinking}},
           {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
           {"type": "content_block_stop", "index": 0},
           {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}, {"type": "ping"}]
    ev += [{"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": answer[i:i + 3]}} for i in range(0, len(answer), 3)]
    ev += [{"type": "content_block_stop", "index": 1},
           {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "send", "input": {}}}]
    ev += [{"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": args[i:i + 3]}} for i in range(0, len(args), 3)]
    ev += [{"type": "content_block_stop", "index": 2},
           {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}}, {"type": "message_stop"}]
    raw = b"".join(sse_frame(e) for e in ev)
    return [raw[i:i + 7] for i in range(0, len(raw), 7)]  # transport reads that cut frames, labels and characters


def test_streamed_anthropic_messages_answers_and_tool_use_input_are_restored():
    g = plugin()
    req = opened(g, "Marta Kowalczyk wrote to us.")
    answer, args, thinking = "Call [PERSON_1] now — ok.", '{"to": "[PERSON_1]", "n": 2}', "The user means [PERSON_1]."
    got = asyncio.run(run_stream(g, anthropic_stream(answer, args, thinking), req))
    assert all(isinstance(i, bytes) for i in got)
    events = sse_events(got)
    text = [e["delta"]["text"] for e in events if e["type"] == "content_block_delta" and e["index"] == 1]
    assert "".join(text) == "Call Marta Kowalczyk now — ok." and not any("[" in t or "PERSON" in t for t in text)
    parts = [e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta" and e["index"] == 2]
    assert json.loads("".join(parts)) == {"to": "Marta Kowalczyk", "n": 2}
    # thinking is signed by the provider and goes back to it as it is: never changed
    assert [e["delta"].get("thinking") for e in events if e["type"] == "content_block_delta" and e["index"] == 0][0] == thinking
    # every block ends after all of its text, and the order of the other events is kept
    kinds = [(e["type"], e.get("index")) for e in events if e["type"] != "content_block_delta"]
    assert kinds == [("message_start", None), ("content_block_start", 0), ("content_block_stop", 0), ("content_block_start", 1),
                     ("ping", None), ("content_block_stop", 1), ("content_block_start", 2), ("content_block_stop", 2),
                     ("message_delta", None), ("message_stop", None)]
    last = max(i for i, e in enumerate(events) if e.get("index") == 1 and e["type"] == "content_block_delta")
    assert events[last + 1] == {"type": "content_block_stop", "index": 1}
    # the streamed answer comes back as history: it is remembered, so only the new text goes to the API
    req2 = {"messages": req["messages"] + [{"role": "assistant", "content": "Call Marta Kowalczyk now — ok."}, {"role": "user", "content": "Thanks."}],
            "metadata": {"user_api_key_hash": "k1"}}
    n = len(g.calls)
    asyncio.run(g.apply_guardrail({"texts": [m["content"] for m in req2["messages"]]}, req2, "request"))
    assert [c[0] for c in g.calls[n:]] == ["Thanks."]


def test_an_anthropic_stream_cut_off_mid_frame_releases_what_it_held():
    g = plugin()
    req = opened(g, "Marta Kowalczyk wrote to us.")
    head = [sse_frame({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            sse_frame({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Ask [PERSON_1"}})]
    got = asyncio.run(run_stream(g, head + [b'event: content_block_delta\ndata: {"type": "content_blo'], req))
    events = sse_events(got[:-1])
    assert "".join(e["delta"]["text"] for e in events if e["type"] == "content_block_delta") == "Ask [PERSON_1"  # no closing bracket: not a label
    assert got[-1] == b'event: content_block_delta\ndata: {"type": "content_blo'  # an unfinished frame is passed on as it came
    # frames the plugin cannot read pass on unchanged, and do not stop the stream
    odd = [b'event: content_block_delta\ndata: {"type": "content_block_delta", "index": 0, "delta": "x"}\n\n',
           b'event: content_block_start\ndata: {"type": "content_block_start", "index": 1, "content_block": null}\n\n',
           b"data: not json\n\n", b": a comment\n\n"]
    req = opened(g, "Marta Kowalczyk wrote to us.")
    assert asyncio.run(run_stream(g, odd, req)) == odd


def test_the_plugin_takes_over_streams_that_litellm_would_only_check():
    # LiteLLM hands a guardrail's own stream hook the streams of routes it translates (such as /v1/messages)
    # only when the guardrail rewrites answers; otherwise it runs a check-only path that drops the restore
    assert plugin().mask_response_content is True


def responses_turn(g, text, answer, prev=None, rid=None, owner="k1"):
    async def go():
        req = {"input": text, "metadata": {"user_api_key_hash": owner}}
        if prev:
            req["previous_response_id"] = prev
        sent = await g.apply_guardrail({"texts": [text]}, req, "request")
        req["response"] = NS(id=rid)
        got = await g.apply_guardrail({"texts": [answer(sent["texts"])]}, req, "response")
        return sent["texts"], got["texts"][0]
    return asyncio.run(go())


def test_a_previous_response_id_finds_the_conversation_and_only_its_own_caller_can_use_it():
    g = plugin()
    assert responses_turn(g, "Marta Kowalczyk sent it.", lambda t: "ok [PERSON_1]", rid="resp_1") == (["[PERSON_1] sent it."], "ok Marta Kowalczyk")
    sent, back = responses_turn(g, "Henrik Solberg signed it.", lambda t: "[PERSON_2] and [PERSON_1] agree", prev="resp_1", rid="resp_2")
    assert sent == ["[PERSON_2] signed it."] and back == "Henrik Solberg and Marta Kowalczyk agree"
    assert [c[0] for c in g.calls] == ["Marta Kowalczyk sent it.", "Henrik Solberg signed it."]
    # a third turn continues from the second response
    assert responses_turn(g, "Marta Kowalczyk again.", lambda t: "[PERSON_1]!", prev="resp_2", rid="resp_3")[0] == ["[PERSON_1] again."]
    # another key that sends the same id finds nothing, and a lookup creates nothing
    other = responses_turn(g, "Henrik Solberg signed it.", lambda t: "[PERSON_1]", prev="resp_1", rid="resp_x1", owner="k2")
    assert other == (["[PERSON_1] signed it."], "Henrik Solberg")
    # a session id wins over the response id: the memory is the session's, which is empty here
    req = {"input": "Henrik Solberg signed it.", "previous_response_id": "resp_1", "litellm_session_id": "s9", "metadata": {"user_api_key_hash": "k1"}}
    assert asyncio.run(g.apply_guardrail({"texts": ["Henrik Solberg signed it."]}, req, "request"))["texts"] == ["[PERSON_1] signed it."]
    s = plugin()
    assert asyncio.run(s.store.load("nothing")) is None and "nothing" not in s.store.data


def test_an_image_alone_is_refused_by_the_attachment_check_that_litellm_makes_for_every_request():
    g = plugin()
    data = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]}
    asyncio.run(g.async_scan_request_attachments(data=data, call_type="completion"))  # allowed by default
    g.attachments = "block"
    try:
        asyncio.run(g.async_scan_request_attachments(data=data, call_type="completion"))
    except Exception as e:
        assert "file or an image" in str(e)
    else:
        raise AssertionError("not refused")
    asyncio.run(g.async_scan_request_attachments(data={"messages": [{"role": "user", "content": "hi"}]}, call_type="completion"))


# ---- isolation

def call(g, texts, answer, meta=None, litellm_meta=None, session=None, end_user=None, **extra):
    """A request and its answer through the plugin, with the metadata LiteLLM would have written."""
    async def go():
        req = {"messages": [{"role": "user", "content": t} for t in texts], **extra}
        if meta is not None:
            req["metadata"] = dict(meta)
        if litellm_meta is not None:
            req["litellm_metadata"] = dict(litellm_meta)
        if session:
            req["litellm_session_id"] = session
        sent = await g.apply_guardrail({"texts": texts}, req, "request")
        got = await g.apply_guardrail({"texts": [answer(sent["texts"])]}, req, "response")
        return sent["texts"], got["texts"][0]
    return asyncio.run(go())


def test_two_keys_with_the_same_session_id_never_share_labels_on_either_metadata_shape():
    g = plugin()
    shapes = [lambda k: {"meta": {"user_api_key_hash": k}},                       # chat completions
              lambda k: {"litellm_meta": {"user_api_key_hash": k}},               # other routes
              lambda k: {"meta": {}, "litellm_meta": {"user_api_key_token": k}}]  # the token only
    for i, shape in enumerate(shapes):
        s = f"same{i}"
        assert call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", session=s, **shape("A"))[0] == ["[PERSON_1] wrote."]
        sent, back = call(g, ["Henrik Solberg called."], lambda t: "Tell [PERSON_1].", session=s, **shape("B"))
        assert sent == ["[PERSON_1] called."] and back == "Tell Henrik Solberg."   # B starts with an empty table
        assert call(g, ["Any news?"], lambda t: "Ask [PERSON_1].", session=s, **shape("B"))[1] == "Ask [PERSON_1]."  # A's name is not B's
    # a value forged in the other metadata dict gives an identity of its own, not A's
    forged = call(g, ["Henrik Solberg called."], lambda t: "x", session="same0", meta={"user_api_key_hash": "B"}, litellm_meta={"user_api_key_hash": "A"})
    assert forged[0] == ["[PERSON_1] called."]


def test_the_same_key_with_two_end_users_and_the_same_session_id_is_kept_apart_when_the_end_user_is_named():
    g = plugin()
    meta = lambda u: {"user_api_key_hash": "A", "user_api_key_end_user_id": u}
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", session="s", meta=meta("u1"))
    assert call(g, ["Henrik Solberg called."], lambda t: "x", session="s", meta=meta("u2"))[0] == ["[PERSON_1] called."]
    # without an end user id they share the session: that is the limit the README states
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", session="t", meta={"user_api_key_hash": "A"})
    assert call(g, ["Henrik Solberg called."], lambda t: "x", session="t", meta={"user_api_key_hash": "A"})[0] == ["[PERSON_2] called."]


def test_a_request_with_no_key_shares_nothing_but_its_exact_history_and_a_warning_is_logged_once():
    import logging
    records = []

    class H(logging.Handler):
        def emit(self, r):
            records.append(r.getMessage())
    logging.getLogger("opami_guardrail").addHandler(H())
    g = plugin()
    one = call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={}, session="s")
    two = call(g, ["Henrik Solberg called."], lambda t: "Tell [PERSON_1].", meta={}, session="s")
    assert one[0] == ["[PERSON_1] wrote."] and two == (["[PERSON_1] called."], "Tell Henrik Solberg.")  # the session id is not honoured
    assert len([r for r in records if "no LiteLLM key" in r]) == 1 and not any("Marta" in r or "Henrik" in r for r in records)
    # another process gets another anonymous identity
    h = plugin()
    assert call(h, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={})[0] == ["[PERSON_1] wrote."] and h.anon != g.anon


def test_fields_the_client_writes_in_the_metadata_are_never_trusted():
    g = plugin()
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "A"}, session="s")
    ident = g._identity({"metadata": {"user_api_key_hash": "A"}})
    victim = g._key("s", ident.owner, ident.who, "s")

    async def go():
        req = {"messages": [{"role": "user", "content": "Any news?"}], "metadata": {"user_api_key_hash": "B", "opami_conv": victim,
                                                                                   "opami_shown": ["[PERSON_1]"]}}
        sent = await g.apply_guardrail({"texts": ["Any news?"]}, req, "request")
        return (await g.apply_guardrail({"texts": ["Ask [PERSON_1]."]}, req, "response"))["texts"][0]
    assert asyncio.run(go()) == "Ask [PERSON_1]."


def test_a_pointer_that_leads_to_another_callers_memory_is_not_followed():
    g = plugin()
    responses_turn(g, "Marta Kowalczyk sent it.", lambda t: "ok", rid="resp_1", owner="A")
    # a forged pointer of B to A's memory, as an attacker who could write the store would make it
    victim = next(iter(g.store.data))
    ident_b = g._identity({"metadata": {"user_api_key_hash": "B"}})
    forged = g._response_key(ident_b, "resp_9")
    asyncio.run(g.store.save(forged, {"ptr": victim, "o": g._tag(ident_b)}))
    assert responses_turn(g, "Henrik Solberg signed it.", lambda t: "x", prev="resp_9", rid="resp_10", owner="B")[0] == ["[PERSON_1] signed it."]


# ---- fail closed

def test_tool_call_arguments_are_masked_whatever_their_shape():
    g = plugin()
    tc = lambda a: {"function": {"name": "f", "arguments": a}}
    inputs = {"texts": ["hi"], "tool_calls": [tc('{"to": "Marta Kowalczyk"'), tc(json.dumps({"Marta Kowalczyk": ["Henrik Solberg", 3]})), tc("Marta Kowalczyk, not JSON")]}
    req = {"messages": [], "metadata": {"user_api_key_hash": "k"}}
    out = asyncio.run(g.apply_guardrail(inputs, req, "request"))
    args = [t["function"]["arguments"] for t in out["tool_calls"]]
    assert "Marta" not in "".join(args) and "Henrik" not in "".join(args)
    assert json.loads(args[1]) == {"[PERSON_1]": ["[PERSON_2]", 3]}
    # the answer's arguments come back with the keys and the values restored
    back = {"texts": ["x"], "tool_calls": [tc(json.dumps({"[PERSON_1]": ["[PERSON_2]", 3]})), tc("see [PERSON_1]")]}
    got = asyncio.run(g.apply_guardrail(back, req, "response"))
    assert json.loads(got["tool_calls"][0]["function"]["arguments"]) == {"Marta Kowalczyk": ["Henrik Solberg", 3]}
    assert got["tool_calls"][1]["function"]["arguments"] == "see Marta Kowalczyk"


def test_strings_of_two_characters_or_less_are_not_sent_to_the_api():
    g = plugin()
    tc = {"function": {"name": "f", "arguments": json.dumps({"to": "Jo"})}}
    out = asyncio.run(g.apply_guardrail({"texts": ["hi"], "tool_calls": [tc]}, {"messages": [], "metadata": {}}, "request"))
    assert json.loads(out["tool_calls"][0]["function"]["arguments"]) == {"to": "Jo"} and "Jo" not in [c[0] for c in g.calls]


class Reply:
    def __init__(self, status=200, headers=None, body=None):
        self.status_code, self.headers, self.body = status, headers or {"content-type": "application/json"}, body

    def json(self):
        if self.body is None:
            raise ValueError("no json")
        return self.body


GOOD = {"placeholder_text": "[PERSON_1] wrote.", "labels": {"entries": []}}


def stub_health(g, down=True):
    """The health request of the plugin: GET /readyz fails while `g.api_down`."""
    import httpx
    g.api_down, g.health_requests = down, []

    async def get(url, headers=None, timeout=None):
        g.health_requests.append((url, headers, timeout))
        if g.api_down:
            raise httpx.ConnectError("down")
        return Reply(200)
    g.http.get = get
    return g


def with_replies(replies, down=True, **opts):
    """A plugin whose HTTP client answers with `replies` in turn, and the seconds it was asked to sleep. `down`: whether
    the health request of the plugin fails (a real outage) or answers (a failure that is about the call's own content)."""
    g = stub_health(OpamiProtect(api_key="opk_test", **opts), down)
    g.sent, waits = [], []
    queue = g.queue = list(replies)

    async def post(url, json=None, headers=None, timeout=None):
        g.sent.append(json)
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    g.http.post = post
    real = asyncio.sleep

    async def sleep(t, *a):
        waits.append(t)
        await real(0)
    return g, waits, sleep


def detect_once(g, sleep):
    import opami_guardrail as og
    real, og.asyncio.sleep = asyncio.sleep, sleep

    async def one_request():
        og._reach_marks.set([])  # what apply_guardrail does for each request
        og._probe_owner.set(None)
        return await g._detect("Marta Kowalczyk wrote.", {})
    try:
        return asyncio.run(one_request())
    except Exception as e:
        return e
    finally:
        og.asyncio.sleep = real


def test_the_retry_paths_of_the_api_calls():
    import httpx
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone
    # 429 with seconds, then 5xx, then success
    g, waits, sleep = with_replies([Reply(429, {"retry-after": "2"}), Reply(503), Reply(200, body=GOOD)])
    assert detect_once(g, sleep) == GOOD and [round(w, 2) for w in waits] == [2.0, 0.6]
    # 429 with an HTTP date, a wait longer than the cap is cut, a date in the past waits not at all
    later = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=3600), usegmt=True)
    past = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=60), usegmt=True)
    g, waits, sleep = with_replies([Reply(429, {"retry-after": later}), Reply(429, {"retry-after": past}), Reply(429, {"retry-after": "garbage"}), Reply(200, body=GOOD)])
    assert detect_once(g, sleep) == GOOD and [round(w, 2) for w in waits] == [5, 0, 0.9]
    # always busy: refused with a clean message, no data in it
    g, waits, sleep = with_replies([Reply(429, {"retry-after": "1"})] * 8)
    e = detect_once(g, sleep)
    assert "busy" in str(e) and "Marta" not in str(e) and len(g.sent) == 8
    # a timeout twice is retried, a third time refuses
    g, waits, sleep = with_replies([httpx.ReadTimeout("t")] * 3)
    e = detect_once(g, sleep)
    assert "could not be reached" in str(e) and "Marta" not in str(e) and len(g.sent) == 3
    g, waits, sleep = with_replies([httpx.ReadTimeout("t"), Reply(200, body=GOOD)])
    assert detect_once(g, sleep) == GOOD
    # an answer of 4xx is not retried and names its code only
    g, waits, sleep = with_replies([Reply(401, body={"error": {"code": "unauthorized"}})])
    assert "401 unauthorized" in str(detect_once(g, sleep)) and len(g.sent) == 1
    # an answer that is not JSON at all is refused, not crashed on
    g, waits, sleep = with_replies([Reply(200, body=None)])
    assert "label table" in str(detect_once(g, sleep))


def test_the_calls_of_one_request_share_one_deadline():
    g, waits, sleep = with_replies([Reply(503)] * 8, deadline_seconds=0.001)
    import time
    time.sleep(0.01)
    import opami_guardrail as og
    token = og._deadline.set(time.monotonic() - 1)
    try:
        e = detect_once(g, sleep)
    finally:
        og._deadline.reset(token)
    assert "time allowed" in str(e) and g.sent == []


def test_exclude_is_sent_to_the_api_and_the_model_name_too():
    g, waits, sleep = with_replies([Reply(200, body=GOOD)], exclude="health, finance")
    detect_once(g, sleep)
    assert g.sent[0]["exclude"] == ["health", "finance"] and g.sent[0]["model"] == "protect-v1" and g.sent[0]["output"] == "placeholders"


def test_wait_reads_both_forms_of_retry_after():
    g = plugin()
    assert g._wait(Reply(429, {"retry-after": "nan"}), 1) == 0.6 and g._wait(Reply(429, {}), 0) == 0.3
    assert g._wait(Reply(429, {"retry-after": "-5"}), 0) == 0 and g._wait(Reply(429, {"retry-after": "inf"}), 0) == 5


# ---- streams

def test_a_chat_stream_that_ends_without_a_finish_chunk_or_with_an_error_releases_what_it_held():
    g = plugin()
    got = asyncio.run(run_stream(g, [chunk(content="Call [PERSON_1] and see [1")], opened(g, "Marta Kowalczyk wrote to us.")))
    assert "".join(c.choices[0].delta.content or "" for c in got) == "Call Marta Kowalczyk and see [1"

    async def broken():
        yield chunk(content="Hi [PERSON_1] and [PE")
        raise RuntimeError("upstream broke")

    req = opened(g, "Marta Kowalczyk wrote to us.")

    async def collect():
        out = []
        try:
            async for c in g.async_post_call_streaming_iterator_hook(None, broken(), req):
                out.append(c)
        except RuntimeError:
            out.append("error")
        return out
    out = asyncio.run(collect())
    assert out[-1] == "error" and "".join(c.choices[0].delta.content or "" for c in out[:-1]) == "Hi Marta Kowalczyk and [PE"


def test_two_choices_and_interleaved_tool_calls_keep_their_own_holdback():
    g = plugin()
    req = opened(g, "Marta Kowalczyk wrote to us.")
    got = asyncio.run(run_stream(g, [chunk(content="A [PERS", index=0), chunk(content="B [PERSON_1] ok", index=1), chunk(content="ON_1]!", index=0),
                                       chunk(finish="stop", index=0), chunk(finish="stop", index=1)], req))
    by = {0: "", 1: ""}
    for c in got:
        for ch in c.choices:
            by[ch.index] += ch.delta.content or ""
    assert by == {0: "A Marta Kowalczyk!", 1: "B Marta Kowalczyk ok"}
    req = opened(g, "Marta Kowalczyk wrote to us.")
    parts = [chunk(args='{"to": "[PER', tindex=0), chunk(args='{"cc": "[PER', tindex=1), chunk(args='SON_1]"}', tindex=0), chunk(args='SON_1]"}', tindex=1), chunk(finish="tool_calls")]
    got = asyncio.run(run_stream(g, parts, req))
    args = {0: "", 1: ""}
    for c in got:
        for tc in c.choices[0].delta.tool_calls or []:
            args[tc.index] += tc.function.arguments or ""
    assert json.loads(args[0]) == {"to": "Marta Kowalczyk"} and json.loads(args[1]) == {"cc": "Marta Kowalczyk"}


def test_responses_events_an_unknown_event_an_interleaved_event_and_reasoning_summaries():
    g = plugin()
    req = opened(g, "Marta Kowalczyk wrote.")
    ev = lambda t, **k: {"type": t, **k}
    events = [ev("response.created", response={"id": "resp_7", "output": []}),
              ev("response.brand_new_event", whatever=1, item={"id": "x"}),                       # unknown: passed as it is
              ev("response.output_text.delta", item_id="m", content_index=0, delta="Ask [PE"),
              ev("response.reasoning_summary_text.delta", item_id="r", summary_index=0, delta="Thinking of [PERS"),
              ev("response.output_text.delta", item_id="m", content_index=0, delta="RSON_1] now."),   # the other item's event came between
              ev("response.reasoning_summary_text.delta", item_id="r", summary_index=0, delta="ON_1]."),
              ev("response.reasoning_summary_text.done", item_id="r", summary_index=0, text="Thinking of [PERSON_1]."),
              ev("response.output_text.done", item_id="m", content_index=0, text="Ask [PERSON_1] now."),
              ev("response.output_item.done", item={"id": "r", "type": "reasoning", "summary": [{"text": "Thinking of [PERSON_1]."}]}),
              ev("response.completed", response={"id": "resp_7", "output": []})]
    got = asyncio.run(run_stream(g, events, req))
    assert got[1] == {"type": "response.brand_new_event", "whatever": 1, "item": {"id": "x"}}
    text = "".join(e["delta"] for e in got if e["type"] == "response.output_text.delta")
    summary = "".join(e["delta"] for e in got if e["type"] == "response.reasoning_summary_text.delta")
    assert text == "Ask Marta Kowalczyk now." and summary == "Thinking of Marta Kowalczyk."
    assert not any("[" in e.get("delta", "") for e in got)
    done = {e["type"]: e for e in got}
    assert done["response.reasoning_summary_text.done"]["text"] == "Thinking of Marta Kowalczyk."
    assert done["response.output_item.done"]["item"]["summary"][0]["text"] == "Thinking of Marta Kowalczyk."
    # a held end is released by the item's own done event, before it
    events = [ev("response.output_text.delta", item_id="m", content_index=0, delta="Last [PE"), ev("response.output_text.done", item_id="m", content_index=0, text="Last [PE")]
    got = asyncio.run(run_stream(g, events, opened(g, "Marta Kowalczyk wrote.")))
    assert [e.get("delta") for e in got[:-1]] == ["Last ", "[PE"] and got[-1]["type"] == "response.output_text.done"


# ---- memory

def test_expired_entries_are_dropped_when_the_store_is_used_and_locks_that_are_held_stay():
    from opami_guardrail import MemoryStore

    async def go():
        s = MemoryStore(ttl=0.05, max_conversations=3, max_pointers=2)
        for k in "abc":
            await s.save(k, {"table": {}, "msgs": {}})
        await s.save("p1", {"ptr": "a"}); await s.save("p2", {"ptr": "a"}); await s.save("p3", {"ptr": "a"})
        assert sorted(s.data) == ["a", "b", "c"] and sorted(s.ptrs) == ["p2", "p3"]          # separate caps
        await s.save("d", {"table": {}, "msgs": {}})
        assert sorted(s.data) == ["b", "c", "d"]                                              # the oldest is evicted
        async with s.lock("b"):
            await asyncio.sleep(0.1)
            assert await s.load("zzz") is None                                                # any use sweeps
            assert not s.data and not s.ptrs and "b" in s.locks                              # expired values are gone, the held lock stays
        assert await s.load("b") is None and "zzz" not in s.data
    asyncio.run(go())


def test_a_conversation_without_a_session_id_is_stored_once_and_a_fork_never_shares_later_labels():
    g = plugin()
    meta = {"user_api_key_hash": "k"}
    hist = []
    for i in range(12):
        hist.append("Marta Kowalczyk message %d" % i)
        call(g, list(hist), lambda t: "ok answer", meta=meta)
        hist.append("ok answer")
    assert len(g.store.data) == 1 and len(g.store.ptrs) == 12
    one = g.store.data[next(iter(g.store.data))][1]
    assert len(json.dumps(one)) < 4000
    # a fork: the same first two messages, a different continuation, then the first branch goes on
    base = ["Marta Kowalczyk wrote.", "ok", "Henrik Solberg joined."]
    g = plugin()
    call(g, base[:1], lambda t: "ok", meta=meta)
    call(g, base, lambda t: "ok", meta=meta)                                  # branch A knows Henrik Solberg
    sent, _ = call(g, base[:2] + ["Henrik Solberg left."], lambda t: "ok", meta=meta)   # not a continuation of A: a fork from the first turn
    assert sent[-1] == "[PERSON_2] left."                                       # branch B names him afresh, A's later labels are not shared
    assert len(g.store.data) == 2
    # branch A is unchanged
    sent, _ = call(g, base + ["ok", "Marta Kowalczyk again."], lambda t: "ok", meta=meta)
    assert sent[-1] == "[PERSON_1] again." and sent[2] == "[PERSON_2] joined."


class FakeRedis:
    """The few commands the Redis store uses."""

    def __init__(self):
        self.kv, self.ttls, self.lock_ok, self.release_fails, self.hashes = {}, {}, True, False, {}

    async def getex(self, key, ex=None):
        if key in self.kv:
            self.ttls[key] = ex
        return self.kv.get(key)

    async def set(self, key, value, ex=None):
        self.kv[key], self.ttls[key] = value, ex

    async def get(self, key):
        return self.kv.get(key)

    def pipeline(self, transaction=False):
        outer, ops = self, []

        class Pipe:
            def hsetnx(self, name, field, value):
                ops.append(("hsetnx", name, field, value))

            def hincrby(self, name, field, n):
                ops.append(("hincrby", name, field, n))

            def expire(self, name, ttl):
                ops.append(("expire", name, ttl))

            async def execute(self):
                for op, name, a, *rest in ops:
                    if op == "hsetnx":
                        outer.hashes.setdefault(name, {}).setdefault(a, rest[0])
                    elif op == "hincrby":
                        h = outer.hashes.setdefault(name, {})
                        h[a] = h.get(a, 0) + rest[0]
                    else:
                        outer.ttls[name] = a
                ops.clear()
        return Pipe()

    async def hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    def lock(self, name, timeout=None, blocking_timeout=None):
        outer = self
        outer.lock_args = (name, timeout, blocking_timeout)

        class L:
            async def acquire(self):
                return outer.lock_ok

            async def release(self):
                if outer.release_fails:
                    raise RuntimeError("lock not owned")
        return L()


def test_the_redis_store_encrypts_sets_a_ttl_and_handles_its_lock():
    from opami_guardrail import LockTimeout, RedisStore
    r = FakeRedis()
    store = RedisStore(None, 600, b"opk_test", lock_timeout=130, client=r)

    async def go():
        await store.save("c1", {"table": {"entries": [{"placeholder": "[PERSON_1]", "text": "Marta Kowalczyk"}]}, "msgs": {}})
        assert await store.load("c1") == {"table": {"entries": [{"placeholder": "[PERSON_1]", "text": "Marta Kowalczyk"}]}, "msgs": {}}
        assert await store.load("nothing") is None and list(r.kv) == ["opami:c1:s"] and r.ttls["opami:c1:s"] == 600
        assert b"Marta" not in r.kv["opami:c1:s"] and b"PERSON" not in r.kv["opami:c1:s"]
        async with store.lock("c1"):
            pass
        assert r.lock_args == ("opami:c1:lock", 130, 130)
        r.release_fails = True
        async with store.lock("c1"):   # a lock lost before release does not hide the work, and not a real error either
            pass
        try:
            async with store.lock("c1"):
                raise KeyError("real")
        except KeyError:
            pass
        else:
            raise AssertionError("the real error was hidden")
        r.lock_ok = False
        try:
            async with store.lock("c1"):
                pass
        except LockTimeout:
            pass
        else:
            raise AssertionError("no timeout")
    asyncio.run(go())
    # a plugin on this store refuses a busy conversation instead of waiting for ever
    g = plugin()
    g.store = store
    try:
        call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k"})
    except Exception as e:
        assert "busy" in str(e)
    else:
        raise AssertionError("not refused")
    assert plugin().deadline == 30 and RedisStore(None, 1, b"k", client=r).lock_timeout > plugin().deadline


# ---- MCP tool calls

def mcp_call(g, texts, input_type, session=None, key="k1", logging_obj=True, extra=None, record=None):
    """What LiteLLM hands the guardrail for an MCP call: the arguments (request) or the result (response)."""
    details = {"litellm_params": {"metadata": {"user_api_key_hash": key}, **({"litellm_session_id": session} if session else {})},
               **({"mcp_tool_call_metadata": record} if record is not None else {})}
    data = {"mcp_tool_name": "lookup_customer", "litellm_metadata": {"user_api_key_token": key}, **(extra or {})} if input_type == "request" \
        else {**details, "call_type": "call_mcp_tool", "mcp_tool_call_metadata": {"name": "lookup_customer"}}
    lo = NS(call_type="call_mcp_tool", model_call_details=details) if logging_obj else None
    g.should_run_guardrail(data=data, event_type="pre_mcp_call" if input_type == "request" else "post_mcp_call")  # LiteLLM asks first
    inputs = {"texts": list(texts)}
    if input_type == "request":
        inputs["tools"] = [{"type": "function"}]
    return asyncio.run(g.apply_guardrail(inputs, data, input_type, lo))["texts"]


def test_labels_in_the_arguments_of_an_mcp_call_are_put_back_before_the_tool_and_nothing_is_sent_to_the_api():
    g = plugin()
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
    n = len(g.calls)
    assert mcp_call(g, ["Find a customer by name.", "[PERSON_1]", "Lisbon"], "request", session="s") == ["Find a customer by name.", "Marta Kowalczyk", "Lisbon"]
    assert len(g.calls) == n
    # another key, no session, or a label the conversation never made: left as it is
    assert mcp_call(g, ["[PERSON_1]"], "request", session="s", key="k2") == ["[PERSON_1]"]
    assert mcp_call(g, ["[PERSON_1]"], "request") == ["[PERSON_1]"]
    assert mcp_call(g, ["[PERSON_7]"], "request", session="s") == ["[PERSON_7]"]


def test_the_result_of_an_mcp_tool_is_masked_with_the_conversations_table_and_comes_back_as_history_without_a_new_call():
    g = plugin()
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
    result = ["Record for Marta Kowalczyk, manager Henrik Solberg.", "ok", "marta@example.com"]
    out = mcp_call(g, result, "response", session="s")
    assert out == ["Record for [PERSON_1], manager [PERSON_2].", "ok", "[EMAIL_1]"]
    # the model asks about them: the application sends the tool result back as a message. It is known, and its labels are restored
    n = len(g.calls)
    sent, back = call(g, [out[0]], lambda t: "Write to [PERSON_2].", meta={"user_api_key_hash": "k1"}, session="s")
    assert sent == [out[0]] and back == "Write to Henrik Solberg." and len(g.calls) == n


def test_an_mcp_call_that_cannot_be_tied_to_a_conversation_gets_a_table_for_that_call_only():
    g = plugin()
    a = mcp_call(g, ["Marta Kowalczyk and Henrik Solberg"], "response")
    b = mcp_call(g, ["Henrik Solberg"], "response")
    assert re.fullmatch(r"\[PERSON_c[0-9a-f]{4}_1\] and \[PERSON_c[0-9a-f]{4}_2\]", a[0]) and re.fullmatch(r"\[PERSON_c[0-9a-f]{4}_1\]", b[0])
    assert not g.store.data and not g.store.ptrs                   # nothing is kept, and the labels are in a namespace of their own
    # a caller whose key is unknown is never tied to a session
    assert re.fullmatch(r"\[PERSON_c[0-9a-f]{4}_1\]", mcp_call(g, ["Marta Kowalczyk"], "response", key="")[0]) and not g.store.data
    # and such a label is never restored, in an answer or in a tool call, whoever's it looks like
    call(g, ["Henrik Solberg wrote."], lambda t: "x", meta={"user_api_key_hash": "k1"}, session="s")
    label = re.search(r"\[PERSON_c[0-9a-f]{4}_1\]", a[0]).group(0)
    assert call(g, ["Any news?"], lambda t: f"Ask {label}.", meta={"user_api_key_hash": "k1"}, session="s")[1] == f"Ask {label}."
    assert mcp_call(g, [label], "request", session="s") == [label]


def test_the_result_of_an_mcp_tool_fails_closed():
    g = OpamiProtect(api_key="opk_test")

    async def down(*a, **k):
        import httpx
        raise httpx.ConnectError("down")
    g.http.post = down
    import opami_guardrail as og
    real, og.asyncio.sleep = asyncio.sleep, (lambda t, *a: real(0))
    try:
        mcp_call(g, ["Marta Kowalczyk"], "response", session="s")
    except Exception as e:
        assert "could not be reached" in str(e) and "Marta" not in str(e)
    else:
        raise AssertionError("the result got through")
    finally:
        og.asyncio.sleep = real


def test_the_scan_of_a_tool_description_calls_nothing():
    g = plugin()
    assert mcp_call(g, ["Find a customer by name."], "request", logging_obj=False) == ["Find a customer by name."] and not g.calls


def test_an_mcp_call_is_recognised_only_from_what_the_proxy_did_never_from_the_request_body():
    g = plugin()
    body = {"mcp_tool_name": "x", "mcp_tool_call_metadata": {}, "call_type": "call_mcp_tool"}   # what a client can write
    assert not g._is_mcp(dict(body), None) and not g._is_mcp(dict(body), {"call_type": "call_mcp_tool"})
    data = {}
    g.should_run_guardrail(data=data, event_type="pre_call")                       # a model call: no MCP event
    assert not g._is_mcp(data, None)
    g.should_run_guardrail(data=data, event_type="post_mcp_call")                  # LiteLLM asked an MCP event about this object
    assert g._is_mcp(data, None) and not g._is_mcp({}, None)                       # not about an equal, other object
    assert g._is_mcp({}, NS(call_type="call_mcp_tool")) and not g._is_mcp({}, NS(call_type="acompletion"))


def test_a_chat_or_responses_request_that_claims_to_be_an_mcp_call_is_still_masked():
    forged = {"mcp_tool_name": "lookup", "mcp_tool_call_metadata": {"name": "lookup"}, "call_type": "call_mcp_tool",
              "metadata": {"user_api_key_hash": "k1"}}
    for route in ({"messages": [{"role": "user", "content": "Marta Kowalczyk wrote."}]}, {"input": "Marta Kowalczyk wrote."}):
        g = plugin()
        req = {**route, **forged}
        out = asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, req, "request"))
        assert out["texts"] == ["[PERSON_1] wrote."] and [c[0] for c in g.calls] == ["Marta Kowalczyk wrote."]
        # and its answer is restored as a model answer is, from this call's own state
        back = asyncio.run(g.apply_guardrail({"texts": ["Call [PERSON_1]."]}, req, "response"))
        assert back["texts"] == ["Call Marta Kowalczyk."]
    # a logging object that is a plain dict (a client cannot make a real one) does not make it MCP either
    g = plugin()
    out = asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request", {"call_type": "call_mcp_tool"}))
    assert out["texts"] == ["[PERSON_1] wrote."]


def test_the_caller_is_read_only_from_what_litellm_writes_never_from_the_top_of_the_request_body():
    g = plugin()
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "A"}, session="s")
    # B has its own key and writes A's key, alias and end user in the body, at the top and in a dict LiteLLM does not own
    forged = {"user_api_key_hash": "A", "user_api_key_token": "A", "user_api_key_alias": "A", "user_api_key_end_user_id": "A"}
    sent, back = call(g, ["Henrik Solberg called."], lambda t: "Tell [PERSON_1].", meta={"user_api_key_hash": "B"}, session="s", **forged)
    assert sent == ["[PERSON_1] called."] and back == "Tell Henrik Solberg."          # B's own, empty memory
    sent, _ = call(g, ["Marta Kowalczyk again."], lambda t: "x", meta={"user_api_key_hash": "B", "user_api_key_token": "A"}, session="s")
    assert sent == ["[PERSON_2] again."] or sent == ["[PERSON_1] again."]              # a forged value in metadata gives B a third identity
    assert g._identity({"user_api_key_hash": "A"}).known is False                       # with no key from LiteLLM, the body gives none
    # a caller with no key of its own cannot become A by writing A's key at the top
    sent, _ = call(g, ["Henrik Solberg called."], lambda t: "x", session="s", **forged)
    assert sent == ["[PERSON_1] called."]
    sent, back = call(g, ["Any news?"], lambda t: "Ask [PERSON_1].", session="s", **forged)
    assert back == "Ask [PERSON_1]."                                                    # nothing of A's was restored


def test_a_session_id_with_the_separator_or_control_characters_cannot_address_another_callers_memory():
    g = plugin()
    assert g._key("s", "o", "w", "x\x1fy") != g._key("s", "o", "w\x1fx", "y") and g._key("a", "bc") != g._key("ab", "c")
    assert g._session({"litellm_session_id": "a\x1fb\x00c\nd"}) == "abcd"
    long = g._session({"litellm_session_id": "x" * 5000})
    assert long.startswith("h:") and len(long) < 40 and g._session({"litellm_session_id": "\x1f\x1e"}) is None
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "A"}, session="sid")
    for sess in ("sid\x1f", "\x1fsid", "x\x1fsid", "sid" + "\x1e" * 3):
        sent, _ = call(g, ["Henrik Solberg called."], lambda t: "x", meta={"user_api_key_hash": "B"}, session=sess)
        assert sent == ["[PERSON_1] called."]
    # the same caller: the cleaned id is the same id, as is the id it sent without the control character
    sent, _ = call(g, ["Henrik Solberg again."], lambda t: "x", meta={"user_api_key_hash": "A"}, session="s\x1fid")
    assert sent == ["[PERSON_2] again."]


def test_an_mcp_call_has_the_same_caller_as_chat_through_the_fields_litellm_writes_and_only_those():
    g = plugin()
    chat = {"metadata": {"user_api_key_hash": "k1", "user_api_key_user_id": "u1"}, "litellm_metadata": {"user_api_key_token": "k1"}}
    details = {"litellm_params": {"metadata": {"user_api_key_hash": "k1", "user_api_key_user_id": "u1"}}}
    lo = NS(call_type="call_mcp_tool", model_call_details=details)
    mcp_pre = {"litellm_metadata": {"user_api_key_token": "k1"}, "metadata": {"user_api_key_user_id": "u1"}}
    mcp_post = dict(details)
    a = g._identity(chat)
    for req in (mcp_pre, mcp_post):
        b = g._identity(req, lo, True)
        assert (a.owner, a.who) == (b.owner, b.who) and b.known
    # the top of a request is not a source, for an MCP call either
    forged = g._identity({"user_api_key_hash": "k1", "user_api_key_user_id": "u1", "litellm_metadata": {"user_api_key_token": "k2"}}, None, True)
    assert json.loads(forged.owner) == ["k2"] and json.loads(forged.who) == []
    # so an MCP call under k2 restores nothing of k1's conversation
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
    assert mcp_call(g, ["[PERSON_1]"], "request", session="s", key="k2", extra={"user_api_key_hash": "k1"}) == ["[PERSON_1]"]


# ---- counters and monitor mode

def fake_api_post(g):
    """The API as a stub behind the real _detect, so that the counters see real answers."""
    g.sent = []

    async def post(url, json=None, headers=None, timeout=None):
        g.sent.append(json["text"])
        entries = list((json["labels"] or {}).get("entries") or [])
        text = json["text"]
        for name, ty in NAMES.items():
            if name in text and not any(e["text"] == name for e in entries):
                n = 1 + max([int(e["placeholder"].strip("[]").rsplit("_", 1)[1]) for e in entries if e["placeholder"].startswith("[" + WORD[ty] + "_")] or [0])
                entries.append({"placeholder": f"[{WORD[ty]}_{n}]", "text": name, "type": ty})
        for e in entries:
            text = text.replace(e["text"], e["placeholder"])
        return Reply(200, body={"placeholder_text": text, "labels": {"language": "en", "entries": entries}, "usage": {"characters": len(json["text"])}})
    g.http.post = post
    return g


def api_plugin(**opts):
    return fake_api_post(stub_health(OpamiProtect(api_key="opk_test", **opts)))


def stats(g):
    return g.store.stats[next(iter(g.store.stats))]


def test_monitor_mode_sends_the_original_text_on_restores_nothing_and_still_sends_only_new_text_to_the_api():
    g = api_plugin(mode_of_work="monitor")
    meta = {"user_api_key_hash": "k1"}
    sent, back = call(g, ["Marta Kowalczyk wrote."], lambda t: "Ask [PERSON_1].", meta=meta, session="s")
    assert sent == ["Marta Kowalczyk wrote."] and back == "Ask [PERSON_1]."           # original on, nothing restored
    sent, _ = call(g, ["Marta Kowalczyk wrote.", "Henrik Solberg too."], lambda t: "x", meta=meta, session="s")
    assert sent == ["Marta Kowalczyk wrote.", "Henrik Solberg too."]
    assert g.sent == ["Marta Kowalczyk wrote.", "Henrik Solberg too."]               # each new text once, as in protect mode
    # tool-call arguments too
    tc = {"function": {"name": "f", "arguments": json.dumps({"to": "Marta Kowalczyk"})}}
    out = asyncio.run(g.apply_guardrail({"texts": ["hi"], "tool_calls": [tc]}, {"messages": [], "metadata": meta}, "request"))
    assert json.loads(out["tool_calls"][0]["function"]["arguments"]) == {"to": "Marta Kowalczyk"}
    # an image is not refused in monitor mode, and a stream passes as it is
    g.attachments = "block"
    img = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]}
    asyncio.run(g.async_scan_request_attachments(data=img, call_type="completion"))
    got = asyncio.run(run_stream(g, [chunk(content="Hi [PERSON_1]"), chunk(finish="stop")], {"messages": [], "metadata": meta, "stream": True}))
    assert got[0].choices[0].delta.content == "Hi [PERSON_1]"
    # an MCP result is detected and counted, and goes on unchanged
    assert mcp_call(g, ["Henrik Solberg"], "response") == ["Henrik Solberg"] and mcp_call(g, ["[PERSON_1]"], "request", session="s") == ["[PERSON_1]"]


def test_the_counters_hold_numbers_by_day_key_model_and_direction_and_no_value():
    g = api_plugin()
    meta = {"user_api_key_hash": "abcdef0123456789", "user_api_key_alias": "sales-bot"}
    call(g, ["Marta Kowalczyk, marta@example.com wrote."], lambda t: "ok", meta=meta, session="s", model="gpt-x")
    call(g, ["Nothing private here at all."], lambda t: "ok", meta=meta, session="t", model="gpt-x")
    mcp_call(g, ["Henrik Solberg"], "response", session="s")
    day = next(iter(g.store.stats))
    assert day == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = g.store.stats[day]
    req = rows["sales-bot\x1fgpt-x\x1frequest"]
    assert (req["requests"], req["flagged"], req["detections"]) == (2, 1, 2) and req["types"] == {"person.name.full": 1, "contact.email": 1}
    assert req["chars"] == len("Marta Kowalczyk, marta@example.com wrote.") + len("Nothing private here at all.") and req["private_chars"] == len("Marta Kowalczyk") + len("marta@example.com")
    assert [r for r in rows if r.endswith("tool_result")] and sum(r["detections"] for k, r in rows.items() if k.endswith("tool_result")) == 1
    blob = json.dumps(g.store.stats)
    assert not any(v in blob for v in ("Marta", "Henrik", "marta@", "wrote", "abcdef0123456789"))
    # without an alias the key is shown as the first 8 characters of its hash
    call(g, ["Henrik Solberg called."], lambda t: "ok", meta={"user_api_key_hash": "abcdef0123456789"}, model="gpt-y")
    assert any(k.startswith("abcdef01\x1fgpt-y") for k in g.store.stats[day])


def test_refusals_and_errors_are_counted_and_each_error_setting_does_what_it_says():
    import httpx
    import opami_guardrail as og
    real, og.asyncio.sleep = asyncio.sleep, (lambda t, *a: real(0))

    async def down(*a, **k):
        raise httpx.ConnectError("down")
    try:
        def run(**opts):
            g = OpamiProtect(api_key="opk_test", **opts)
            g.http.post = down
            req = {"messages": [], "metadata": {"user_api_key_hash": "k1"}, "model": "m"}
            try:
                out = asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, req, "request"))
            except Exception as e:
                return g, e
            return g, out
        g, e = run()                                                             # protect: refused, and counted
        assert "could not be reached" in str(e) and next(iter(stats(g).values()))["refused"] == 1
        g, out = run(mode_of_work="monitor")                                     # monitor, default: let through
        assert out == {"texts": ["Marta Kowalczyk wrote."]} and next(iter(stats(g).values()))["errors"] == 1
        g, e = run(mode_of_work="monitor", monitor_on_error="block")             # monitor, block: refused
        assert "could not be reached" in str(e) and next(iter(stats(g).values()))["refused"] == 1
        g, out = run(mode_of_work="monitor", monitor_on_error="allow")
        assert out["texts"] == ["Marta Kowalczyk wrote."]
    finally:
        og.asyncio.sleep = real
    for bad in ({"mode_of_work": "watch"}, {"monitor_on_error": "maybe"}):
        try:
            OpamiProtect(api_key="opk_test", **bad)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted " + str(bad))
    assert OpamiProtect(api_key="opk_test").mode == "protect" and OpamiProtect(api_key="opk_test").monitor_on_error == "allow"


def test_the_counters_are_kept_100_days_in_memory_and_in_redis_encrypted():
    from opami_guardrail import MemoryStore, RedisStore, new_tally
    one = {"k\x1fm\x1frequest": {**new_tally(), "requests": 1, "types": {"person.name.full": 2}}}

    async def go():
        m = MemoryStore(60)
        for i in range(105):
            await m.stats_add(f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", one)
        assert len(m.stats) == 100 and "2026-01-01" not in m.stats and "2026-04-17" in m.stats
        await m.stats_add("2026-04-17", one)
        assert m.stats["2026-04-17"]["k\x1fm\x1frequest"]["requests"] == 2 and m.stats["2026-04-17"]["k\x1fm\x1frequest"]["types"] == {"person.name.full": 4}
        r = FakeRedis()
        s = RedisStore(None, 600, b"opk_test", client=r)
        await s.stats_add("2026-12-19", one)
        await s.stats_add("2026-12-19", one)
        assert r.ttls["opami:stats:2026-12-19"] == 101 * 86400 and r.ttls["opami:statsrows:2026-12-19"] == 101 * 86400
        assert all(b"request" not in v for v in r.hashes["opami:statsrows:2026-12-19"].values())    # the row names are encrypted
        assert any(f.endswith(":requests") and n == 2 for f, n in r.hashes["opami:stats:2026-12-19"].items())
        assert (await s.stats_read(["2026-12-19", "2026-12-18"])) == {"2026-12-19": {"k\x1fm\x1frequest": {**new_tally(), "requests": 2, "types": {"person.name.full": 4}}}}
    asyncio.run(go())


def fixed_counters():
    t = lambda **k: {**__import__("opami_guardrail").new_tally(), **k}
    rows = {"2026-12-18": {"sales-bot\x1fgpt-x\x1frequest": t(requests=100, flagged=30, detections=70, chars=40000, private_chars=900, types={"person.name.full": 50, "contact.email": 20}),
                           "abcdef01\x1fgpt-y\x1frequest": t(requests=20, flagged=2, detections=2, chars=3000, private_chars=40, refused=1, types={"contact.email": 2}),
                           "sales-bot\x1fMCP: lookup\x1ftool_result": t(requests=10, flagged=10, detections=30, chars=8000, private_chars=600, types={"person.name.full": 30})},
            "2026-12-10": {"sales-bot\x1fgpt-x\x1frequest": t(requests=100, flagged=10, detections=20, chars=30000, private_chars=300, types={"person.name.full": 20})}}
    return rows


def test_the_report_on_fixed_counters():
    from datetime import date
    from opami_guardrail import build_report, render_report, render_text
    rep = build_report(fixed_counters(), 7, date(2026, 12, 19))
    assert rep["period"] == {"from": "2026-12-13", "to": "2026-12-19", "days": 7}
    cur, prev = rep["current"]["total"], rep["previous"]["total"]
    assert (cur["requests"], cur["flagged"], cur["detections"], cur["chars"], cur["refused"]) == (130, 42, 102, 51000, 1) and (prev["requests"], prev["detections"]) == (100, 20)
    text = render_text(rep)
    assert "Opami Protect report: 2026-12-13 to 2026-12-19 (7 days)" in text
    assert "Requests checked:                 130" in text
    assert "Requests with private data:       42 (32.3%), +22.3 points against the period before (10.0%)" in text
    assert "Private details found:            102, +410% on the period before (20)" in text
    assert "Sent for detection:               51,000 characters" in text
    types = text.split("Most common types of private data\n")[1].split("\n\n")[0].split("\n")
    assert types[0].strip().endswith("person.name.full") and "80" in types[0] and "contact.email" in types[1]
    assert "sales-bot" in text and "abcdef01" in text and "MCP: lookup" in text and "tool_result" in text
    assert "kept 1,540 characters of private data (102 details) away from the models" in text
    assert json.loads(render_report(rep, "json"))["current"]["total"]["requests"] == 130
    assert render_report(rep, "html").startswith("<!doctype html>") and "&" not in render_report(rep, "html").split("<pre")[1].split("</pre>")[0].replace("&amp;", "").replace("&lt;", "").replace("&gt;", "")
    # no earlier data
    assert "no earlier data" in render_text(build_report(fixed_counters(), 7, date(2026, 12, 24)))
    assert "(1 day)" in render_text(build_report(fixed_counters(), 1, date(2026, 12, 18)))


def test_the_report_command_needs_redis_and_reads_the_counters_from_it():
    import io
    import opami_guardrail as og
    from contextlib import redirect_stderr, redirect_stdout
    env = {k: os.environ.pop(k, None) for k in ("OPAMI_REDIS_URL",)}
    err = io.StringIO()
    with redirect_stderr(err):
        assert og.main(["report", "--days", "7"]) == 2
    assert "Redis" in err.getvalue()
    os.environ["OPAMI_REDIS_URL"] = "redis://x"
    fake = FakeRedis()
    real = og.RedisStore.__init__

    def init(self, url, ttl, secret, lock_timeout=130, client=None):
        real(self, url, ttl, secret, lock_timeout, client=fake)
    og.RedisStore.__init__ = init
    try:
        store = og.RedisStore(None, 600, b"opk_test")
        today = datetime.now(timezone.utc).date().isoformat()
        asyncio.run(store.stats_add(today, {"k\x1fm\x1frequest": {**og.new_tally(), "requests": 4, "flagged": 1, "detections": 2, "chars": 100, "types": {"contact.email": 2}}}))
        out = io.StringIO()
        with redirect_stdout(out):
            assert og.main(["report", "--days", "7", "--format", "json"]) == 0
        assert json.loads(out.getvalue())["current"]["total"]["detections"] == 2
        with redirect_stderr(io.StringIO()) as e2:
            assert og.main(["report", "--days", "90"]) == 2
    finally:
        og.RedisStore.__init__ = real
        os.environ.pop("OPAMI_REDIS_URL", None)
        for k, v in env.items():
            if v is not None:
                os.environ[k] = v


# ---- when Opami is slow or down

def failing_api(g, fail=lambda body: False, status=None):
    """`g`'s API as a stub that fails (or answers `status`) while `fail(body)` says so."""
    import httpx
    up = fake_api_post(g).http.post
    g.attempts = []

    async def post(url, json=None, headers=None, timeout=None):
        g.attempts.append((headers, timeout))
        if fail(json):
            if status:
                return Reply(status, body={"error": {"code": "x"}})
            raise httpx.ConnectError("down")
        return await up(url, json=json, headers=headers, timeout=timeout)
    g.http.post = post
    return g


def quick(fn):
    """Runs `fn` with asyncio.sleep made instant, and gives back what it returned."""
    import opami_guardrail as og
    real, og.asyncio.sleep = asyncio.sleep, (lambda t, *a: real(0))
    try:
        return fn()
    finally:
        og.asyncio.sleep = real


def test_the_defaults_are_a_short_deadline_and_a_short_connect_timeout_and_every_call_names_the_plugin():
    g = stub_health(OpamiProtect(api_key="opk_test"))
    assert g.deadline == 30 and g.connect_timeout == 3 and g.breaker.on and g.on_error == "block"
    assert OpamiProtect(api_key="opk_test", deadline_seconds=100).deadline == 100          # the old value, one setting away
    failing_api(g)
    asyncio.run(g._detect("Marta Kowalczyk wrote.", {}))
    headers, timeout = g.attempts[0]
    assert headers == {"Authorization": "Bearer opk_test", "User-Agent": f"opami-protect-litellm/{__version__}"}
    assert timeout.connect == 3 and 0 < timeout.read <= 30
    for bad in ({"on_error": "maybe"}, {"breaker": "sometimes"}):
        try:
            OpamiProtect(api_key="opk_test", **bad)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted " + str(bad))


def test_the_breaker_opens_after_five_requests_in_a_row_could_not_reach_the_api_fails_at_once_and_closes_on_a_good_probe():
    import httpx
    g, waits, sleep = with_replies([httpx.ConnectError("x")] * 15)         # five requests, three tries each
    for i in range(4):
        detect_once(g, sleep)
        assert g.breaker.opened is None and g.breaker.fails == i + 1
    e = detect_once(g, sleep)
    assert e.opami_unavailable and g.breaker.opened is not None and len(g.sent) == 13       # opened on its first failed try: no second try
    e = detect_once(g, sleep)
    assert "paused" in str(e) and e.opami_unavailable and len(g.sent) == 13               # at once: nothing sent
    g.breaker.opened -= 31                                                                 # the pause is over: one probe
    g.queue.append(httpx.ConnectError("x"))
    e = detect_once(g, sleep)
    assert len(g.sent) == 14 and g.breaker.opened is not None and "paused" in str(e)       # it failed: open again, no second try
    g.breaker.opened -= 31
    g.queue[:] = [Reply(200, body=GOOD)] * 2
    assert detect_once(g, sleep) == GOOD and g.breaker.opened is None and g.breaker.fails == 0   # a good probe closes it
    assert detect_once(g, sleep) == GOOD


def test_only_a_connection_that_cannot_be_opened_and_a_5xx_count_toward_the_breaker_once_per_request():
    import httpx
    # (d) many failures inside one request count once
    g, waits, sleep = with_replies([Reply(503)] * 8)
    detect_once(g, sleep)
    assert g.breaker.fails == 1 and len(g.sent) == 8
    g, waits, sleep = with_replies([httpx.ConnectError("x")] * 3)
    detect_once(g, sleep)
    assert g.breaker.fails == 1
    # (c) a read timeout, a write error and a 429 never count, however often
    for replies in ([httpx.ReadTimeout("t")] * 3, [httpx.WriteTimeout("t")] * 3, [Reply(429, {"retry-after": "1"})] * 8):
        g, waits, sleep = with_replies(replies * 4)
        for _ in range(4):
            g.queue[:] = list(replies)
            detect_once(g, sleep)
        assert g.breaker.fails == 0 and g.breaker.opened is None
    # (f) a tenant that sends oversized or malformed requests cannot open it, and does not reset a count either
    for code in (400, 401, 402, 403, 413, 422):
        g, waits, sleep = with_replies([Reply(code, body={"error": {"code": "x"}})] * 20)
        g.breaker.fails = 3
        for _ in range(10):
            assert str(code) in str(detect_once(g, sleep))
        assert g.breaker.fails == 3 and g.breaker.opened is None
    g, waits, sleep = with_replies([Reply(200, body={"nothing": 1})] * 10)               # a bad answer body is no failure either
    for _ in range(10):
        detect_once(g, sleep)
    assert g.breaker.opened is None
    g, waits, sleep = with_replies([Reply(503)] * 8, breaker="off")                      # off: it never opens
    for _ in range(8):
        g.queue[:] = [Reply(503)] * 8
        detect_once(g, sleep)
    assert g.breaker.opened is None


def test_with_on_error_allow_only_an_unavailable_opami_lets_the_request_through_unmasked():
    import logging
    records = []

    class H(logging.Handler):
        def emit(self, r):
            records.append(r.getMessage())
    logging.getLogger("opami_guardrail").addHandler(H())
    g = failing_api(api_plugin(on_error="allow"), fail=lambda body: True)
    tc = {"function": {"name": "f", "arguments": json.dumps({"to": "Henrik Solberg"})}}
    req = {"messages": [], "metadata": {"user_api_key_hash": "k1"}, "litellm_call_id": "call-77", "model": "m"}
    out = quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."], "tool_calls": [tc]}, req, "request")))
    assert out["texts"] == ["Marta Kowalczyk wrote."] and json.loads(out["tool_calls"][0]["function"]["arguments"]) == {"to": "Henrik Solberg"}
    warn = [r for r in records if "sent unmasked" in r]
    assert len(warn) == 1 and "call-77" in warn[0] and "Marta" not in warn[0] and "Henrik" not in warn[0]
    assert next(iter(stats(g).values()))["failed_open"] == 1 and next(iter(stats(g).values()))["refused"] == 0
    # nothing of this call is kept, so nothing is restored in its answer
    back = asyncio.run(g.apply_guardrail({"texts": ["Call [PERSON_1]."]}, req, "response"))
    assert back["texts"] == ["Call [PERSON_1]."] and not g.store.data
    # a request that fails after masking some of its strings goes on whole and original
    g = failing_api(api_plugin(on_error="allow"), fail=lambda body: "Henrik" in body["text"])
    out = quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."], "tool_calls": [tc]}, dict(req), "request")))
    assert out["texts"] == ["Marta Kowalczyk wrote."] and json.loads(out["tool_calls"][0]["function"]["arguments"]) == {"to": "Henrik Solberg"}


def test_an_answer_that_is_not_about_availability_blocks_even_with_on_error_allow():
    for status in (401, 402, 403, 413, 422):
        g = failing_api(api_plugin(on_error="allow"), fail=lambda body: True, status=status)
        req = {"messages": [], "metadata": {"user_api_key_hash": "k1"}}
        try:
            quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, req, "request")))
        except Exception as e:
            assert str(status) in str(e) and len(g.attempts) == 1
        else:
            raise AssertionError(f"{status} let the request through")
        assert next(iter(stats(g).values()))["refused"] == 1 and next(iter(stats(g).values()))["failed_open"] == 0
    # a payload the plugin cannot use, and a file or an image under OPAMI_ATTACHMENTS=block
    g = api_plugin(on_error="allow")
    g.http.post = (lambda *a, **k: _bad_body())
    try:
        asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request"))
    except Exception as e:
        assert "label table" in str(e)
    else:
        raise AssertionError("a bad answer let the request through")
    g = api_plugin(on_error="allow", attachments="block")
    img = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}], "metadata": {"user_api_key_hash": "k1"}}
    for call_it in (lambda: asyncio.run(g.apply_guardrail({"texts": ["hi there"]}, img, "request")),
                    lambda: asyncio.run(g.async_scan_request_attachments(data=img, call_type="completion"))):
        try:
            call_it()
        except Exception as e:
            assert "file or an image" in str(e)
        else:
            raise AssertionError("an attachment got through")
    # the setting is the server's: a request cannot switch it on, and monitor mode keeps its own setting
    g = failing_api(api_plugin(), fail=lambda body: True)
    req = {"messages": [], "metadata": {"user_api_key_hash": "k1", "opami_on_error": "allow", "on_error": "allow"}, "on_error": "allow", "opami_on_error": "allow"}
    try:
        quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, req, "request")))
    except Exception as e:
        assert "could not be reached" in str(e)
    else:
        raise AssertionError("a request switched OPAMI_ON_ERROR on")
    g = failing_api(api_plugin(mode_of_work="monitor", on_error="allow", monitor_on_error="block"), fail=lambda body: True)
    try:
        quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request")))
    except Exception as e:
        assert "could not be reached" in str(e)
    else:
        raise AssertionError("monitor mode used OPAMI_ON_ERROR")


async def _bad_body():
    return Reply(200, body={"nothing": 1})


def test_after_a_request_was_let_through_unmasked_the_next_call_masks_everything_including_its_text_in_history():
    state = {"down": True}
    g = failing_api(api_plugin(on_error="allow"), fail=lambda body: state["down"])
    meta = {"user_api_key_hash": "k1"}
    first = "Marta Kowalczyk asked for a refund."
    sent, back = quick(lambda: call(g, [first], lambda t: "Answer for Marta Kowalczyk.", meta=meta))
    assert sent == [first] and back == "Answer for Marta Kowalczyk."           # it went unmasked, and nothing was restored or kept
    assert not g.sent and not g.store.data
    state["down"] = False
    history = [first, "Answer for Marta Kowalczyk.", "Henrik Solberg will call."]       # the app sends the whole turn again
    sent, back = call(g, history, lambda t: "Tell [PERSON_2].", meta=meta)
    assert sent == ["[PERSON_1] asked for a refund.", "Answer for [PERSON_1].", "[PERSON_2] will call."]
    assert g.sent == history and back == "Tell Henrik Solberg."                  # all three went to the API, none was taken for masked
    assert all("Marta" not in t and "Henrik" not in t for t in sent)


def test_with_allow_only_a_real_reachability_failure_goes_through_never_back_pressure_a_429_or_a_read_timeout():
    import httpx
    import time
    req = lambda: {"messages": [], "metadata": {"user_api_key_hash": "k1"}}

    def run(g, texts=("Marta Kowalczyk wrote.",)):
        try:
            return quick(lambda: asyncio.run(g.apply_guardrail({"texts": list(texts)}, req(), "request")))
        except Exception as e:
            return e
    # a connection that cannot be opened, a 5xx: through
    assert run(failing_api(api_plugin(on_error="allow"), fail=lambda b: True))["texts"] == ["Marta Kowalczyk wrote."]
    g = api_plugin(on_error="allow")
    g.http.post = lambda *a, **k: _always(Reply(503))
    assert run(g)["texts"] == ["Marta Kowalczyk wrote."] and next(iter(stats(g).values()))["failed_open"] == 1
    # (a) waiting for a free slot of this gateway: blocked
    g = api_plugin(on_error="allow", deadline_seconds=0.05)
    g.in_flight = asyncio.Semaphore(0)
    e = run(g)
    assert "busy" in str(e) and not e.opami_unavailable and next(iter(stats(g).values()))["failed_open"] == 0
    # (b) a 429 that never ends: blocked
    g = api_plugin(on_error="allow")
    g.http.post = lambda *a, **k: _always(Reply(429, {"retry-after": "1"}))
    e = run(g)
    assert "busy" in str(e) and not e.opami_unavailable and next(iter(stats(g).values()))["refused"] == 1
    # a read timeout (a large text the API is slow to answer): blocked, and it does not count
    g = api_plugin(on_error="allow")

    async def slow(*a, **k):
        raise httpx.ReadTimeout("slow")
    g.http.post = slow
    e = run(g)
    assert "could not be reached" in str(e) and not e.opami_unavailable and g.breaker.fails == 0
    # the deadline that runs out after a read timeout is no reachability failure either
    g = api_plugin(on_error="allow", deadline_seconds=0.3)
    g.http.post = slow
    real = asyncio.sleep
    import opami_guardrail as og
    og.asyncio.sleep = lambda t, *a: real(0.2)
    try:
        e = run(g)
    finally:
        og.asyncio.sleep = real
    assert not e.opami_unavailable


async def _always(reply):
    return reply


def test_after_the_breaker_has_been_open_for_allow_max_seconds_allow_blocks_until_a_probe_succeeds():
    import logging
    import time
    import httpx
    records = []

    class H(logging.Handler):
        def emit(self, r):
            records.append((r.levelname, r.getMessage()))
    logging.getLogger("opami_guardrail").addHandler(H())
    state = {"down": True}
    g = failing_api(api_plugin(on_error="allow", allow_max_seconds=300), fail=lambda b: state["down"])
    req = lambda: {"messages": [], "metadata": {"user_api_key_hash": "k1"}}

    def run(text="Marta Kowalczyk wrote."):
        try:
            return quick(lambda: asyncio.run(g.apply_guardrail({"texts": [text]}, req(), "request")))
        except Exception as e:
            return e
    for _ in range(5):
        assert run()["texts"] == ["Marta Kowalczyk wrote."]          # let through while the outage is young
    assert g.breaker.opened is not None
    g.breaker.open_since -= 301                                      # open for more than 300 seconds
    e = run()
    assert isinstance(e, Exception) and "paused" in str(e)           # blocked again
    run()
    assert len([r for r in records if r[0] == "ERROR"]) == 1 and "300" in [r for r in records if r[0] == "ERROR"][0][1]   # one ERROR line
    g.breaker.opened -= 31                                           # a probe, and the API is back
    state["down"] = False
    assert run()["texts"] == ["[PERSON_1] wrote."] and g.breaker.opened is None
    state["down"] = True
    assert run("Henrik Solberg called.")["texts"] == ["Henrik Solberg called."]   # allow works again for a new, short outage


def test_only_a_2xx_to_the_probe_closes_the_breaker_and_a_4xx_never_resets_the_outage_timer():
    import httpx
    import time

    def opened():
        g, waits, sleep = with_replies([httpx.ConnectError("x")] * 15)
        for _ in range(5):
            detect_once(g, sleep)
        assert g.breaker.opened is not None
        return g, sleep
    # (a) during an open breaker a 4xx changes neither the state nor the time the outage has lasted
    g, sleep = opened()
    g.breaker.open_since -= 200
    since = g.breaker.open_since
    for code in (400, 401, 403, 422):
        g.queue[:] = [Reply(code, body={"error": {"code": "x"}})]
        e = detect_once(g, sleep)                                   # blocked at the gate: it never reaches the API
        assert "paused" in str(e) and g.breaker.open_since == since and g.breaker.opened is not None
    g.breaker.opened -= 31                                          # the pause is over: this request is the probe
    g.queue[:] = [Reply(422, body={"error": {"code": "invalid_request"}})]
    detect_once(g, sleep)
    assert g.breaker.opened is not None and g.breaker.open_since == since and g.breaker.fails >= 5   # (c) a 4xx on the probe: still open, same timer
    assert g.breaker.probe_at is None                               # and the probe slot is free again
    # (c) so the next request becomes the probe
    g.queue[:] = [Reply(200, body=GOOD)]
    assert detect_once(g, sleep) == GOOD and g.breaker.opened is None and g.breaker.open_since is None
    # (b) a 2xx that is not the probe's (a request that began before the breaker opened) does not close it
    g, sleep = opened()
    async def finish_late():
        import opami_guardrail as og
        og._probe_owner.set(None)
        g.breaker.ok()                                              # what a late 200 does
    asyncio.run(finish_late())
    assert g.breaker.opened is not None
    # the allow timer survives a 4xx: after 300 s open, allow blocks even though a tenant keeps drawing 4xx
    g2 = failing_api(api_plugin(on_error="allow", allow_max_seconds=300), fail=lambda b: True)
    g2.breaker.fails, g2.breaker.opened, g2.breaker.open_since = 5, time.monotonic(), time.monotonic() - 301
    assert g2._allow_open() is False
    g2.breaker.release()
    assert g2._allow_open() is False and g2.breaker.open_for() > 300


# ---- review findings: restore only what was shown, counters that cannot hurt, fail closed, monitor keeps nothing

def conversation_with_hidden_label(g):
    """A conversation whose table holds [PERSON_9] that no request ever showed to the model."""
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
    entry = next(k for k, v in g.store.data.items() if v[1].get("shown"))
    mem = g.store.data[entry][1]
    mem["table"]["entries"].append({"placeholder": "[PERSON_9]", "text": "Secret Person", "type": "person.name.full"})
    return mem


def test_an_mcp_call_restores_only_labels_that_were_shown_to_the_model_in_the_conversation():
    g = plugin()
    mem = conversation_with_hidden_label(g)
    assert mem["shown"] == ["[PERSON_1]"]
    assert mcp_call(g, ["[PERSON_1]", "[PERSON_9]"], "request", session="s") == ["Marta Kowalczyk", "[PERSON_9]"]
    # a tool result that holds a literal label of the table (never shown) is not a label Opami issued for it
    out = mcp_call(g, ["See [PERSON_9] and Henrik Solberg."], "response", session="s")
    assert out == ["See [PERSON_9] and [PERSON_10]."]
    assert set(mem["shown"]) == {"[PERSON_1]", "[PERSON_10]"}
    # it comes back to the plugin as a message: the label it issued is shown, the literal one is not
    sent, back = call(g, out, lambda t: "Write to [PERSON_10] and [PERSON_9].", meta={"user_api_key_hash": "k1"}, session="s")
    assert sent == out and back == "Write to Henrik Solberg and [PERSON_9]."
    # and a call to another tool does not turn it into somebody's name either
    assert mcp_call(g, ["[PERSON_9]"], "request", session="s") == ["[PERSON_9]"]


def test_opami_mcp_restore_says_which_tools_may_receive_real_values_by_what_litellm_records_of_the_call():
    def restored(setting, server, tool, body=None, record=True):
        g = plugin()
        g.mcp_restore = OpamiProtect(api_key="opk_test", mcp_restore=setting).mcp_restore
        call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
        got = mcp_call(g, ["[PERSON_1]"], "request", session="s", extra=body,
                       record={"name": tool, "mcp_server_name": server} if record else None)
        return got == ["Marta Kowalczyk"]
    assert restored("all", "crm", "t1") and not restored("none", "crm", "t1")
    assert restored("crm/t1", "crm", "t1") and not restored("crm/t2", "crm", "t1") and not restored("wiki/t1", "crm", "t1")
    assert restored("crm/*", "crm", "anything") and not restored("crm/*", "wiki", "t1")           # a whole server
    assert restored("*/search", "wiki", "search") and restored("*/search", "crm", "search") and not restored("*/search", "crm", "lookup")
    assert restored("other/x, crm/t1", "crm", "t1") and restored("crm/a/b", "crm", "a/b")          # split on the first slash
    # the body names an allowed tool, LiteLLM's record names another: no restore
    body = {"mcp_tool_name": "allowed", "mcp_server_name": "crm", "mcp_tool_call_metadata": {"name": "allowed", "mcp_server_name": "crm"}}
    assert not restored("crm/allowed", "crm", "other", body=body) and restored("crm/allowed", "crm", "allowed", body=body)
    # joined names cannot collide: server a_b + tool c is not server a + tool b_c
    assert not restored("a/b_c", "a_b", "c") and not restored("a_b/c", "a", "b_c") and restored("a_b/c", "a_b", "c") and restored("a/b_c", "a", "b_c")
    # no record of the call, or an incomplete one: no restore, however the body is written
    assert not restored("crm/t1", "crm", "t1", body={"mcp_tool_name": "t1", "mcp_server_name": "crm"}, record=False)
    g = plugin()
    g.mcp_restore = OpamiProtect(api_key="opk_test", mcp_restore="crm/t1").mcp_restore
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
    for rec in ({"name": "t1"}, {"mcp_server_name": "crm"}, {"name": 5, "mcp_server_name": "crm"}, {}):
        assert mcp_call(g, ["[PERSON_1]"], "request", session="s", record=rec) == ["[PERSON_1]"]
    # a bad entry is an error at start
    for bad in ("crm", "crm-t1", "/t1", "crm/", "*/*", "crm/t1,wiki"):
        try:
            OpamiProtect(api_key="opk_test", mcp_restore=bad)
        except ValueError as e:
            assert "OPAMI_MCP_RESTORE" in str(e) and bad.split(",")[-1].strip() in str(e)
        else:
            raise AssertionError("accepted " + bad)
    assert OpamiProtect(api_key="opk_test").mcp_restore == "all" and OpamiProtect(api_key="opk_test", mcp_restore=" NONE ").mcp_restore == "none"


def test_a_tool_result_for_a_call_with_no_conversation_is_masked_in_a_label_namespace_of_its_own_and_nothing_is_stored():
    g = plugin()
    # the end user is set on chat but cannot be found on the MCP call: it finds no conversation
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1", "user_api_key_end_user_id": "u1"}, session="s")
    before = json.dumps(sorted(g.store.data))
    out = mcp_call(g, ["Henrik Solberg joined."], "response", session="s")
    assert re.fullmatch(r"\[PERSON_c[0-9a-f]{4}_1\] joined\.", out[0]) and json.dumps(sorted(g.store.data)) == before
    assert mcp_call(g, ["[PERSON_1]"], "request", session="s") == ["[PERSON_1]"]


def test_monitor_mode_keeps_no_table_no_answers_and_no_shown_labels_only_fingerprints_of_what_it_has_seen():
    g = api_plugin(mode_of_work="monitor")
    meta = {"user_api_key_hash": "k1"}
    call(g, ["Marta Kowalczyk, marta@example.com wrote."], lambda t: "Answer for Marta Kowalczyk, Henrik Solberg.", meta=meta, session="s")
    call(g, ["Marta Kowalczyk, marta@example.com wrote.", "Answer for Marta Kowalczyk, Henrik Solberg.", "Henrik Solberg too."], lambda t: "x", meta=meta, session="s")
    blob = json.dumps(list(g.store.data.values()) + list(g.store.ptrs.values()))
    assert not any(v in blob for v in ("Marta", "Henrik", "marta@", "Answer for", "PERSON_", "EMAIL_", "wrote"))
    for entry in g.store.data.values():
        assert entry[1]["table"] == {} and not any(entry[1]["msgs"].values()) and not entry[1].get("shown") and not entry[1].get("own")
    assert g.sent == ["Marta Kowalczyk, marta@example.com wrote.", "Henrik Solberg too."] or g.sent.count("Marta Kowalczyk, marta@example.com wrote.") == 1
    assert "Answer for Marta Kowalczyk, Henrik Solberg." not in g.sent[2:]       # the answer is known history: not sent again
    mcp_call(g, ["Henrik Solberg"], "response", session="s")
    assert json.dumps(list(g.store.data.values())).count("Henrik") == 0


def test_an_mcp_result_is_refused_not_passed_on_when_the_plugin_cannot_tell_which_call_it_is():
    g = plugin()
    unknown = {"call_type": "call_mcp_tool", "litellm_call_id": "x", "metadata": {"user_api_key_hash": "k1"}}   # no event noted, no state
    try:
        asyncio.run(g.apply_guardrail({"texts": ["Henrik Solberg is the manager."]}, dict(unknown), "response"))
    except Exception as e:
        assert "MCP" in str(e) and "Henrik" not in str(e)
    else:
        raise AssertionError("the result went on unmasked")
    m = api_plugin(mode_of_work="monitor")
    assert asyncio.run(m.apply_guardrail({"texts": ["Henrik Solberg is the manager."]}, dict(unknown), "response")) == {"texts": ["Henrik Solberg is the manager."]}
    # a LiteLLM that lacks what the plugin needs: results are refused in protect mode
    g = plugin()
    g.mcp_broken = True
    try:
        mcp_call(g, ["Henrik Solberg is the manager."], "response", session="s")
    except Exception as e:
        assert "lacks something" in str(e)
    else:
        raise AssertionError("a result went on although the plugin cannot cover MCP")
    import opami_guardrail as og
    assert plugin()._missing_for_mcp() == [] and og.OpamiProtect._missing_for_mcp() == []


def test_an_image_or_a_file_in_an_mcp_result_follows_opami_attachments():
    g = plugin()
    g.attachments = "block"
    blocks = [{"type": "text", "text": "hello"}, {"type": "image", "data": "AAAA"}, {"type": "audio", "data": "BBBB"}]
    resp = NS(mcp_tool_call_response=list(blocks))
    out = asyncio.run(g.async_post_mcp_tool_call_hook({"litellm_params": {"metadata": {"user_api_key_hash": "k1"}}, "model": "m"}, resp, None, None))
    kinds = [b["type"] if isinstance(b, dict) else b.type for b in out.mcp_tool_call_response]
    assert kinds == ["text", "text", "text"] and "removed" in str(out.mcp_tool_call_response[1])
    only_text = NS(mcp_tool_call_response=[{"type": "text", "text": "hello"}])
    assert asyncio.run(g.async_post_mcp_tool_call_hook({}, only_text, None, None)) is None
    g.attachments = "allow"
    assert asyncio.run(g.async_post_mcp_tool_call_hook({}, NS(mcp_tool_call_response=list(blocks)), None, None)) is None
    g.attachments, g.monitor = "block", True
    assert asyncio.run(g.async_post_mcp_tool_call_hook({}, NS(mcp_tool_call_response=list(blocks)), None, None)) is None


def test_a_long_mcp_result_is_masked_in_pieces_and_put_together():
    g = plugin()
    text = "marta@example.com,\n" * 3000                  # whole words only: a cut falls between them
    assert len(text) > 40_000
    out = mcp_call(g, [text], "response", session="s")
    assert all(len(c[0]) <= 18_000 for c in g.calls) and len(g.calls) >= 3
    assert "marta" not in out[0] and out[0].count(",\n") == 3000 and len(set(re.findall(r"\[EMAIL_c[0-9a-f]{4}_1\]", out[0]))) == 1


def test_no_choice_of_key_end_user_and_session_strings_makes_two_callers_share_a_key():
    g = plugin()
    k = g._key
    assert k("s", '["k"]', "[]", "E1\x1fS1") != k("s", '["k"]', '["E1"]', "S1")
    assert k("s", "a", "b\x1fc", "d") != k("s", "a", "b", "c\x1fd") and k("s", "ab", "c") != k("s", "a", "bc")
    # a key holder with no end user cannot reach the conversation of one with an end user
    call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1", "user_api_key_end_user_id": "E1"}, session="S1")
    sent, _ = call(g, ["Henrik Solberg called."], lambda t: "x", meta={"user_api_key_hash": "k1"}, session="E1\x1fS1")
    assert sent == ["[PERSON_1] called."]


def test_hostile_model_alias_and_key_strings_cannot_split_inflate_or_fill_the_counters():
    g = api_plugin()
    base = {"messages": [], "litellm_metadata": {"user_api_key_alias": "evil\x1falias\x00" + "x" * 10_000}}

    async def go():
        for text, model in (("hello there", "evil\x1fmodel\nrequest"), ("hello there", "m" * 10_000_000), ("hello there", "")):
            req = dict(base, metadata={"user_api_key_hash": "k1"}, model=model)
            await g.apply_guardrail({"texts": [text]}, req, "request")
        for i in range(2000):                                      # 2000 distinct models, one request each
            await g.apply_guardrail({"texts": ["hello there"]}, dict(base, metadata={"user_api_key_hash": f"key{i}"}, model=f"model-{i}"), "request")
        await g.flush_stats()
    asyncio.run(go())
    rows = next(iter(g.store.stats.values()))
    assert len(rows) <= 501 and "other\x1fother\x1frequest" in rows
    for row in rows:
        parts = row.split("\x1f")
        assert len(parts) == 3 and parts[2] in ("request", "tool_result") and len(parts[0]) <= 64 and len(parts[1]) <= 64
        assert not re.search(r"[\x00-\x1e\x7f]", parts[0] + parts[1])
    assert sum(r["requests"] for r in rows.values()) == 2003


def test_counters_are_written_in_the_background_and_a_slow_or_failing_store_never_slows_a_request():
    import time
    g = api_plugin()
    calls = []

    async def hang(day, inc):
        calls.append(day)
        await asyncio.sleep(60)
    g.store.stats_add = hang
    import opami_guardrail as og
    og.STATS_TIMEOUT = 0.05
    try:
        async def go():
            for _ in range(5):                                      # each returns although the store would hang for a minute
                await g.apply_guardrail({"texts": ["hello there"]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request")
            assert not calls and g.pending_stats                    # nothing was written on the request path
            await g.flush_stats()                                  # the flush times out and is dropped
            assert calls and not g.pending_stats
        asyncio.run(go())
    finally:
        og.STATS_TIMEOUT = 3
    # a store that raises: dropped, with one warning at most per minute
    import logging
    records = []

    class H(logging.Handler):
        def emit(self, r):
            records.append(r.getMessage())
    logging.getLogger("opami_guardrail").addHandler(H())
    g = api_plugin()

    async def boom(day, inc):
        raise RuntimeError("redis is gone")
    g.store.stats_add = boom

    async def twice():
        for _ in range(2):
            await g.apply_guardrail({"texts": ["hello there"]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request")
            await g.flush_stats()
    asyncio.run(twice())
    assert len([r for r in records if "could not be written" in r]) == 1 and not any("hello" in r for r in records)
    # at shutdown the counters held in memory are written
    g = api_plugin()
    asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request"))
    assert sum(r["requests"] for rows in g.store.stats.values() for r in rows.values()) == 1


# ---- second review

def content_5xx_plugin(**opts):
    """An API that answers 503 to a text with POISON in it and works for any other, and a health request that answers."""
    g = api_plugin(**opts)
    stub_health(g, down=False)
    up = g.http.post

    async def post(url, json=None, headers=None, timeout=None):
        if "POISON" in json["text"]:
            return Reply(503)
        return await up(url, json=json, headers=headers, timeout=timeout)
    g.http.post = post
    return g


def test_a_5xx_caused_by_one_calls_content_never_opens_the_breaker_and_never_fails_open():
    g = content_5xx_plugin(on_error="allow")
    evil = lambda: {"messages": [], "metadata": {"user_api_key_hash": "evil"}}
    victim = {"messages": [], "metadata": {"user_api_key_hash": "victim"}}
    for _ in range(6):
        try:
            quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["a POISON record"]}, evil(), "request")))
        except Exception as e:
            assert "503" in str(e) and not e.opami_unavailable           # refused, also with allow
        else:
            raise AssertionError("a content-caused 5xx failed open")
    assert g.breaker.fails == 0 and g.breaker.opened is None
    assert len(g.health_requests) == 1                                  # the answer is kept: it cannot be used to hammer the API
    url, headers, timeout = g.health_requests[0]
    assert url.endswith("/readyz") and "Authorization" not in (headers or {}) and timeout.read <= 2
    out = quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, victim, "request")))
    assert out["texts"] == ["[PERSON_1] wrote."]                        # another caller is masked as ever
    assert next(iter(stats(g).values()))["failed_open"] == 0
    # a connection error while the health request answers is no outage either
    import httpx
    g = api_plugin(on_error="allow")
    stub_health(g, down=False)

    async def refused(*a, **k):
        raise httpx.ConnectError("one connection failed")
    g.http.post = refused
    try:
        quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, victim, "request")))
    except Exception as e:
        assert not e.opami_unavailable and g.breaker.fails == 0
    else:
        raise AssertionError("failed open")


def test_a_real_outage_a_5xx_and_a_failing_health_request_still_opens_the_breaker_and_allow_works():
    g, waits, sleep = with_replies([Reply(503)] * 40, down=True, on_error="allow")
    req = lambda k: {"messages": [], "metadata": {"user_api_key_hash": k}}
    for i in range(5):
        out = quick(lambda: asyncio.run(g.apply_guardrail({"texts": [f"Marta Kowalczyk wrote {i}."]}, req("k1"), "request")))
        assert out["texts"] == [f"Marta Kowalczyk wrote {i}."]         # let through: the API really is down
    assert g.breaker.opened is not None and next(iter(stats(g).values()))["failed_open"] == 5


def test_a_monitor_conversation_that_goes_on_in_protect_mode_is_masked_not_sent_empty():
    m = api_plugin(mode_of_work="monitor")
    meta = {"user_api_key_hash": "k1"}
    sent, _ = call(m, ["Marta Kowalczyk wrote."], lambda t: "ok", meta=meta, session="s")
    assert sent == ["Marta Kowalczyk wrote."]
    p = api_plugin()                                       # the same store, the same conversation, now protect mode
    p.store = m.store
    sent, back = call(p, ["Marta Kowalczyk wrote.", "ok", "Henrik Solberg too."], lambda t: "Tell [PERSON_2].", meta=meta, session="s")
    assert sent == ["[PERSON_1] wrote.", "ok", "[PERSON_2] too."] and back == "Tell Henrik Solberg."
    assert "" not in sent
    # and the other way: what protect mode wrote is not read by monitor mode
    m2 = api_plugin(mode_of_work="monitor")
    m2.store = p.store
    sent, _ = call(m2, ["Marta Kowalczyk wrote."], lambda t: "ok", meta=meta, session="s")
    assert sent == ["Marta Kowalczyk wrote."] and m2.sent == ["Marta Kowalczyk wrote."]


def test_a_recovery_probe_that_meets_a_429_is_not_failed_open_and_keeps_its_slot_for_the_next_request():
    import time
    g, waits, sleep = with_replies([Reply(429, {"retry-after": "1"}), Reply(200, body={"placeholder_text": "[PERSON_1] wrote.", "labels": {"entries": [{"placeholder": "[PERSON_1]", "text": "Marta Kowalczyk", "type": "person.name.full"}]}})],
                     down=True, on_error="allow")
    g.breaker.fails, g.breaker.opened, g.breaker.open_since = 5, time.monotonic() - 40, time.monotonic() - 40
    req = {"messages": [], "metadata": {"user_api_key_hash": "k1"}}
    out = quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, req, "request")))
    assert out["texts"] == ["[PERSON_1] wrote."] and g.breaker.opened is None and next(iter(stats(g).values()))["failed_open"] == 0
    # a probe that only ever gets 429: refused, the outage goes on as it was, the slot is free again
    g, waits, sleep = with_replies([Reply(429, {"retry-after": "1"})] * 8, down=True, on_error="allow")
    g.breaker.fails, g.breaker.opened, g.breaker.open_since = 5, time.monotonic() - 40, time.monotonic() - 40
    since = g.breaker.open_since
    try:
        quick(lambda: asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk wrote."]}, req, "request")))
    except Exception as e:
        assert "busy" in str(e) and not e.opami_unavailable
    else:
        raise AssertionError("a 429 on the probe failed open")
    assert g.breaker.opened is not None and g.breaker.open_since == since and g.breaker.fails == 5


def test_allow_needs_the_breaker_because_the_breaker_times_the_outage():
    try:
        OpamiProtect(api_key="opk_test", on_error="allow", breaker="off")
    except ValueError as e:
        assert "OPAMI_BREAKER" in str(e)
    else:
        raise AssertionError("allow without a breaker was accepted")
    OpamiProtect(api_key="opk_test", on_error="block", breaker="off")


def resource_block(text, kind="resource"):
    return {"type": kind, "resource": {"uri": "note://1", "text": text}} if text is not None else {"type": "resource", "resource": {"uri": "note://2", "blob": "AAAA"}}


def test_the_text_of_an_embedded_resource_in_an_mcp_result_is_masked_and_a_binary_one_follows_attachments():
    meta = {"litellm_params": {"metadata": {"user_api_key_hash": "k1"}, "litellm_session_id": "s"}, "model": "m"}
    for setting in ("allow", "block"):
        g = plugin()
        g.attachments = setting
        call(g, ["Marta Kowalczyk wrote."], lambda t: "ok", meta={"user_api_key_hash": "k1"}, session="s")
        resp = NS(mcp_tool_call_response=[{"type": "text", "text": "hi"}, resource_block("The manager is Henrik Solberg."), resource_block(None)])
        out = asyncio.run(g.async_post_mcp_tool_call_hook(dict(meta), resp, None, None))
        blocks = out.mcp_tool_call_response
        assert blocks[1]["resource"]["text"] == "The manager is [PERSON_2]." and "Henrik" not in json.dumps(blocks[1])
        assert (_get(blocks[2], "type") == "text") == (setting == "block")        # binary: removed with block, as it is with allow
    # the API being down: the resource is replaced, never passed on
    g = OpamiProtect(api_key="opk_test")
    stub_health(g)

    async def down(*a, **k):
        import httpx
        raise httpx.ConnectError("down")
    g.http.post = down
    resp = NS(mcp_tool_call_response=[resource_block("The manager is Henrik Solberg.")])
    out = quick(lambda: asyncio.run(g.async_post_mcp_tool_call_hook(dict(meta), resp, None, None)))
    assert _get(out.mcp_tool_call_response[0], "type") == "text" and "Henrik" not in str(out.mcp_tool_call_response)  # an object when mcp is installed
    # monitor mode leaves it alone, and so does a guardrail that was not chosen for the call
    g = plugin()
    g.monitor = True
    assert asyncio.run(g.async_post_mcp_tool_call_hook(dict(meta), NS(mcp_tool_call_response=[resource_block("Henrik Solberg")]), None, None)) is None
    g = plugin()
    g.should_run_guardrail = lambda data, event_type: False
    assert asyncio.run(g.async_post_mcp_tool_call_hook(dict(meta), NS(mcp_tool_call_response=[resource_block("Henrik Solberg")]), None, None)) is None
    g = plugin()
    g.attachments = "block"
    g.should_run_guardrail = lambda data, event_type: False
    assert asyncio.run(g.async_post_mcp_tool_call_hook(dict(meta), NS(mcp_tool_call_response=[{"type": "image", "data": "A"}]), None, None)) is None


def test_request_objects_noted_for_an_mcp_event_are_dropped_when_they_get_old_and_the_writer_ends_with_its_guardrail():
    import gc
    import time
    import opami_guardrail as og
    g = plugin()
    old = {"mcp_tool_name": "x", "secret": "arguments and headers"}
    g.should_run_guardrail(data=old, event_type="pre_mcp_call")
    g.mcp_seen[id(old)] = (old, "pre_mcp_call", time.monotonic() - og.SEEN_TTL - 1)
    assert not g._is_mcp({}, None) and not g.mcp_seen                     # swept on a lookup, not only on an insert
    # the background writer holds the guardrail weakly and close() stops it
    async def go():
        h = api_plugin()
        await h.apply_guardrail({"texts": ["hello there"]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request")
        task = h.flusher
        await h.close()
        assert task.done() and sum(r["requests"] for rows in h.store.stats.values() for r in rows.values()) == 1
        k = api_plugin()
        await k.apply_guardrail({"texts": ["hello there"]}, {"messages": [], "metadata": {"user_api_key_hash": "k1"}}, "request")
        task = k.flusher
        og.STATS_FLUSH = 0.05
        del k
        gc.collect()
        await asyncio.wait_for(task, 10)                          # it ends at its next wake-up, because nothing holds the guardrail
        return task
    try:
        task = asyncio.run(go())
    finally:
        og.STATS_FLUSH = 5
    assert task.done()


# ---- the caller gets their own spelling back

def ana_plugin(**opts):
    """A stub API that gives "Ana" the label of "Ana Silva", as the real API does with a short form."""
    g = OpamiProtect(api_key="opk_test", **opts)

    async def detect(text, table):
        entries = list((table or {}).get("entries") or [])
        rx = re.compile(r"\b(?:Ana Silva|Ana)\b")
        for name in rx.findall(text):
            if not any(e["text"] == name for e in entries):
                entries.append({"placeholder": "[PERSON_1]", "text": name, "type": "person.name.full"})
        return {"placeholder_text": rx.sub("[PERSON_1]", text), "labels": {"language": "en", "entries": entries}}

    g._detect = detect
    return g


SYSTEM = {"role": "system", "content": "Patient on file: Ana Silva."}


def ask(g, messages, texts=None, stream=False, answer="[PERSON_1] is a patient.", **extra):
    """One call of a caller whose request has `messages`; returns the answer the caller gets."""
    req = {"messages": messages, "metadata": {"user_api_key_hash": "k1"}, "litellm_call_id": os.urandom(4).hex(), **extra}
    if texts is None:
        texts = [m["content"] for m in messages]

    async def go():
        await g.apply_guardrail({"texts": texts}, req, "request")
        if not stream:
            return (await g.apply_guardrail({"texts": [answer]}, req, "response"))["texts"][0]
        got = await run_stream(g, [chunk(content=answer[i:i + 3]) for i in range(0, len(answer), 3)] + [chunk(finish="stop")], {**req, "stream": True})
        return "".join(c.choices[0].delta.content or "" for c in got)
    return asyncio.run(go())


def user(text):
    return {"role": "user", "content": text}


def test_the_caller_gets_their_own_spelling_back_streamed_or_not():
    for strict in ("off", "on"):
        for stream in (False, True):
            g = ana_plugin(hide_system_values=strict)
            assert ask(g, [SYSTEM, user("Who is Ana?")], stream=stream) == "Ana is a patient."


def test_the_callers_spelling_on_the_anthropic_and_responses_shapes():
    system, msgs = SYSTEM["content"], [{"role": "user", "content": [{"type": "text", "text": "Who is Ana?"}]}]
    assert ask(ana_plugin(), msgs, texts=[system, "Who is Ana?"], system=system) == "Ana is a patient."
    g = ana_plugin()
    req = {"system": system, "messages": msgs, "metadata": {"user_api_key_hash": "k1"}, "stream": True}

    async def go():
        await g.apply_guardrail({"texts": [system, "Who is Ana?"]}, req, "request")
        return await run_stream(g, anthropic_stream("[PERSON_1] is a patient.", '{"to": "[PERSON_1]"}', "x"), req)
    events = sse_events(asyncio.run(go()))
    deltas = [e["delta"] for e in events if e["type"] == "content_block_delta"]
    assert "".join(d.get("text", "") for d in deltas) == "Ana is a patient."
    assert json.loads("".join(d.get("partial_json", "") for d in deltas)) == {"to": "Ana"}
    for extra in ({"instructions": system, "input": "Who is Ana?"},
                  {"input": [{"role": "developer", "content": system}, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Who is Ana?"}]}]}):
        assert ask(ana_plugin(), None, texts=[system, "Who is Ana?"], **extra) == "Ana is a patient."


def test_a_name_that_stands_only_in_the_system_prompt_comes_back_unless_the_gateway_hides_it():
    for role in ("system", "developer"):
        msgs = [{"role": role, "content": SYSTEM["content"]}, user("Who is on file?")]
        assert ask(ana_plugin(), msgs) == "Ana Silva is a patient."
        for stream in (False, True):
            assert ask(ana_plugin(hide_system_values="on"), msgs, stream=stream) == "[PERSON_1] is a patient."
    assert ana_plugin(hide_system_values=True).hide_system_values and not ana_plugin(hide_system_values=False).hide_system_values
    assert not ana_plugin().hide_system_values
    try:
        ana_plugin(hide_system_values="maybe")
    except ValueError as e:
        assert "OPAMI_HIDE_SYSTEM_VALUES" in str(e)
    else:
        raise AssertionError("accepted")


def test_a_later_turn_keeps_the_callers_spelling():
    for session in (None, "s"):
        g, extra = ana_plugin(), {"litellm_session_id": session} if session else {}
        first = [SYSTEM, user("Who is Ana?")]
        back = ask(g, first, **extra)
        assert ask(g, first + [{"role": "assistant", "content": back}, user("Since when?")], **extra) == "Ana is a patient."
    # the short form arrives in the second turn, after the system spelling is already first in the table
    g = ana_plugin(hide_system_values="on")
    first = [SYSTEM, user("Hello.")]
    ask(g, first, answer="Hi.")
    assert ask(g, first + [{"role": "assistant", "content": "Hi."}, user("Who is Ana?")]) == "Ana is a patient."


def test_of_two_spellings_the_caller_typed_the_first_one_comes_back():
    for first, then in (("Ana Silva", "Ana"), ("Ana", "Ana Silva")):
        g = ana_plugin()
        m = [SYSTEM, user(f"Who is {first}?")]
        assert ask(g, m, litellm_session_id="s") == f"{first} is a patient."
        # also when the later call no longer carries the first message
        assert ask(g, [user(f"And {then}?")], litellm_session_id="s") == f"{first} is a patient."
    assert ask(ana_plugin(), [SYSTEM, user("Is Ana the same as Ana Silva?")]) == "Ana is a patient."


def test_a_tool_result_the_caller_sends_is_a_text_the_caller_sees():
    msgs = [SYSTEM, user("Look it up."), {"role": "tool", "content": "Found: Ana Silva."}]
    assert ask(ana_plugin(hide_system_values="on"), msgs) == "Ana Silva is a patient."


def test_a_fork_never_takes_the_spelling_typed_on_the_other_branch():
    g = ana_plugin()
    start = [SYSTEM, user("Hello.")]
    ask(g, start, answer="Hi.")
    rest = start + [{"role": "assistant", "content": "Hi."}]
    assert ask(g, rest + [user("Who is Ana?")]) == "Ana is a patient."
    assert ask(g, rest + [user("Who is on file?")]) == "Ana Silva is a patient."


def seen_by_the_api(g):
    seen, detect = [], g._detect

    async def spy(text, table):
        seen.append(text)
        return await detect(text, table)
    g._detect = spy
    return seen


def test_monitor_mode_still_detects_the_new_turn_of_a_forked_conversation():
    g = ana_plugin(mode_of_work="monitor")
    seen = seen_by_the_api(g)
    start = [SYSTEM, user("Hello.")]
    ask(g, start, answer="Hi.")
    rest = start + [{"role": "assistant", "content": "Hi."}]
    ask(g, rest + [user("Who is Ana?")])
    ask(g, rest + [user("Who is on file?")])
    assert seen[-1] == "Who is on file?"


def test_a_conversation_stored_by_the_previous_release_goes_on_and_can_fork():
    g = ana_plugin()
    start = [SYSTEM, user("Hello.")]
    ask(g, start, answer="Hi.")
    for _, record in [*g.store.data.values(), *g.store.ptrs.values()]:  # as 0.2.1 wrote them
        record.pop("typed", None)
        record.pop("y", None)
    rest = start + [{"role": "assistant", "content": "Hi."}]
    assert ask(g, rest + [user("Who is Ana?")]) == "Ana is a patient."
    assert ask(g, rest + [user("Who is on file?")]) == "Ana Silva is a patient."


def test_an_mcp_call_gets_the_real_value_unless_system_values_are_hidden():
    for hide, question, want in (("off", "Who is on file?", "Ana Silva"), ("off", "Who is Ana?", "Ana Silva"),
                                 ("on", "Who is on file?", "[PERSON_1]"), ("on", "Who is Ana?", "Ana")):
        g = ana_plugin(hide_system_values=hide)
        ask(g, [SYSTEM, user(question)], litellm_session_id="s")
        assert mcp_call(g, ["[PERSON_1]"], "request", session="s") == [want], (hide, question)


def route_turn(g, route, history, stream, **extra):
    """One call on a route, `history` being (role, text) pairs, role "tool" for a tool result: what the caller gets."""
    system, answer = SYSTEM["content"], "[PERSON_1]."
    if route == "chat":
        messages = [SYSTEM] + [{"role": r, "content": t} for r, t in history]
        body = {"messages": messages}
    elif route == "messages":
        messages = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": t}]} if r == "tool"
                    else {"role": r, "content": t} for r, t in history]
        body = {"system": system, "messages": messages}
    else:
        body = {"instructions": system, "input": [{"type": "function_call_output", "call_id": "c", "output": t} if r == "tool"
                                                  else {"role": r, "content": t} for r, t in history]}
    req = {**body, "metadata": {"user_api_key_hash": "k1"}, "litellm_call_id": os.urandom(4).hex(), "stream": stream, **extra}

    async def go():
        await g.apply_guardrail({"texts": [system] + [t for _, t in history]}, req, "request")
        if not stream:
            return (await g.apply_guardrail({"texts": [answer]}, req, "response"))["texts"][0]
        parts = [answer[i:i + 3] for i in range(0, len(answer), 3)]
        if route == "chat":
            got = await run_stream(g, [chunk(content=p) for p in parts] + [chunk(finish="stop")], req)
            return "".join(c.choices[0].delta.content or "" for c in got)
        if route == "messages":
            got = await run_stream(g, anthropic_stream(answer, "{}", "x"), req)
            return "".join(e["delta"].get("text", "") for e in sse_events(got) if e["type"] == "content_block_delta")
        events = [{"type": "response.output_text.delta", "item_id": "i", "delta": p} for p in parts]
        got = await run_stream(g, events + [{"type": "response.output_text.done", "item_id": "i", "text": answer}], req)
        return "".join(e["delta"] for e in got if e["type"].endswith(".delta"))
    return asyncio.run(go())


ROUTES = [(route, stream) for route in ("chat", "messages", "responses") for stream in (False, True)]


def test_a_spelling_the_user_types_later_replaces_the_one_an_answer_or_a_tool_result_showed():
    first = [("user", "Who is on file?")]
    for route, stream in ROUTES:
        for session in (None, "s"):
            extra = {"litellm_session_id": session} if session else {}
            g = ana_plugin()
            assert route_turn(g, route, first, stream, **extra) == "Ana Silva."
            second = first + [("assistant", "Ana Silva."), ("user", "Who is Ana?")]
            assert route_turn(g, route, second, stream, **extra) == "Ana.", (route, stream, session)
            assert route_turn(g, route, second + [("assistant", "Ana."), ("user", "Since when?")], stream, **extra) == "Ana."
        # a tool result comes first; a history that 0.2.1 answered; a greeting with the long name
        for history in ([("user", "Look it up."), ("tool", "Ana Silva"), ("user", "Who is Ana?")],
                        [("user", "Hi."), ("assistant", "Hello Ana Silva"), ("user", "I am Ana")]):
            for hide in ("off", "on"):
                assert route_turn(ana_plugin(hide_system_values=hide), route, history, stream) == "Ana.", (route, history)
        g = ana_plugin()
        assert route_turn(g, route, [("user", "Look it up."), ("tool", "Ana Silva")], stream) == "Ana Silva."
        assert route_turn(g, route, [("user", "Look it up."), ("tool", "Ana Silva"), ("user", "Who is Ana?")], stream) == "Ana."
        # a fork after an answer that showed the long name
        g = ana_plugin()
        shared = first + [("assistant", "Ana Silva.")]
        route_turn(g, route, first, stream)
        assert route_turn(g, route, shared + [("user", "Since when?")], stream) == "Ana Silva."
        assert route_turn(g, route, shared + [("user", "Who is Ana?")], stream) == "Ana."


def test_a_name_in_running_text_without_spaces_is_found_as_typed():
    for name, sentence in (("张伟", "张伟是谁？"), ("さくら", "今日はさくらさんに会う"), ("สมชาย", "คุณสมชายอยู่ไหน"), ("Ana", "Ana是谁？")):
        typed = {}
        note_spellings({"entries": [{"placeholder": "[PERSON_1]", "text": name}]}, [sentence], typed)
        assert typed == {"[PERSON_1]": name}, sentence
    typed = {}
    note_spellings({"entries": [{"placeholder": "[PERSON_1]", "text": "Ana"}]}, ["Banana, Anabel"], typed)
    assert typed == {}


def test_the_spelling_search_is_quick_with_many_names_and_a_long_history():
    table = {"entries": [{"placeholder": f"[PERSON_{i}]", "text": f"Name{i} Silva", "type": "person.name.full"} for i in range(200)]}
    texts = [("a line about the order and the delivery date, then Name7 Silva. " * 16)[:1000]] * 200
    import time
    start, seen = time.process_time(), {}  # processor time: a busy machine does not count against it
    note_spellings(table, texts, seen)
    assert time.process_time() - start < 0.2 and seen == {"[PERSON_7]": "Name7 Silva"}


def test_a_setting_in_the_config_beats_the_environment_also_when_it_is_off():
    os.environ["OPAMI_HIDE_SYSTEM_VALUES"] = "on"
    try:
        assert ana_plugin().hide_system_values
        assert not ana_plugin(hide_system_values=False).hide_system_values  # YAML reads a bare off as False
        assert not ana_plugin(hide_system_values="off").hide_system_values
    finally:
        del os.environ["OPAMI_HIDE_SYSTEM_VALUES"]


# ---- a wrong setup never leaves the proxy running without the guardrail

BAD_SETUPS = ({"api_key": None}, {"on_error": "blok"}, {"mcp_restore": "crm"}, {"breaker": "maybe"}, {"attachments": "blok"},
              {"mode_of_work": "monitr"}, {"monitor_on_error": False}, {"on_error": False}, {"deadline_seconds": "soon"})


def from_litellm(fn):
    """Runs `fn` with no key in the environment."""
    key = os.environ.pop("OPAMI_API_KEY")
    try:
        return fn()
    finally:
        os.environ["OPAMI_API_KEY"] = key


def guardrail_as_litellm_makes_it(settings):
    return OpamiProtect(**{"api_key": "opk_test", "guardrail_name": "opami-protect", "default_on": True, **settings})


def proxy_startup_event(settings):  # the name of LiteLLM's startup function
    return guardrail_as_litellm_makes_it(settings)


def test_a_wrong_setup_stops_the_proxy_at_start_with_an_error_that_litellm_does_not_catch():
    for bad in BAD_SETUPS:
        try:
            from_litellm(lambda: proxy_startup_event(bad))
        except SystemExit as e:
            assert "does not start" in str(e) and "Opami Protect" in str(e), e
        else:
            raise AssertionError(bad)


def test_a_wrong_setup_while_the_proxy_runs_refuses_the_requests_and_stops_nothing():
    for bad in BAD_SETUPS + ({"event_hook": "pre_cal"},):
        g = from_litellm(lambda: guardrail_as_litellm_makes_it(bad))
        if not g.broken:
            assert "event_hook" in bad  # only LiteLLM knows the modes
            continue
        for direction in ("request", "response"):
            try:
                asyncio.run(g.apply_guardrail({"texts": ["Marta Kowalczyk"]}, {"messages": []}, direction))
            except Exception as e:
                assert "not set up correctly" in str(e)
            else:
                raise AssertionError(bad)


def test_breaker_off_in_the_config_is_off():
    assert OpamiProtect(api_key="opk_test", breaker=False).breaker.on is False
    assert OpamiProtect(api_key="opk_test", breaker=True).breaker.on is True


def test_a_broken_guardrail_lets_no_block_of_an_mcp_result_through():
    for monitor in (None, "monitor"):  # a setup that asked for monitor mode and is wrong somewhere else
        g = from_litellm(lambda: guardrail_as_litellm_makes_it({"mode_of_work": monitor, "on_error": "blok"}))
        g.should_run_guardrail = lambda data, event_type: True
        resp = NS(mcp_tool_call_response=[{"type": "text", "text": "hi"}, resource_block("Henrik Solberg"), {"type": "image", "data": "A"}])
        blocks = asyncio.run(g.async_post_mcp_tool_call_hook({}, resp, None, None)).mcp_tool_call_response
        assert [_get(b, "type") for b in blocks] == ["text"] * 3 and _get(blocks[0], "text") == "hi"
        assert "Henrik" not in str(blocks) and "removed" in str(blocks[1])
        g.should_run_guardrail = lambda data, event_type: False  # not chosen for this call: not its result to change
        assert asyncio.run(g.async_post_mcp_tool_call_hook({}, NS(mcp_tool_call_response=[resource_block("x")]), None, None)) is None


SECRET = "s3cretPW"
BAD_SECRETS = (("OPAMI_REDIS_URL", {"redis_url": f"redis://user:{SECRET}/ss@host:6379/0"}),
               ("OPAMI_REDIS_URL", {"redis_url": f"redis://:{SECRET}#x@host"}),
               ("OPAMI_REDIS_URL", {"redis_url": f"redis://:12/{SECRET}@host"}),
               ("OPAMI_BASE_URL", {"api_base": f"http://user:{SECRET}/ss@host"}),
               ("OPAMI_API_KEY", {"api_key": f"opk_{SECRET}\n"}),
               ("OPAMI_API_KEY", {"api_key": f"opk_{SECRET}é"}),
               ("OPAMI_DEADLINE", {"deadline_seconds": SECRET}),
               ("OPAMI_CONVERSATION_TTL", {"conversation_ttl_seconds": SECRET}))


def test_no_secret_reaches_the_start_error_its_traceback_or_the_log():
    import io
    import logging
    import traceback
    for name, bad in BAD_SECRETS:
        for start in (True, False):
            said = io.StringIO()
            handler = logging.StreamHandler(said)
            logging.getLogger("opami_guardrail").addHandler(handler)
            try:
                from_litellm(lambda: (proxy_startup_event if start else guardrail_as_litellm_makes_it)(bad))
                assert not start, bad
            except SystemExit as e:
                said.write("".join(traceback.format_exception(e)))
                assert e.__cause__ is None and e.__context__ is None
            finally:
                logging.getLogger("opami_guardrail").removeHandler(handler)
            text = said.getvalue()
            assert name in text and SECRET not in text, (name, text[-300:])
            assert name != "OPAMI_REDIS_URL" or "%2F" in text


def stops_at_start(settings):
    try:
        from_litellm(lambda: proxy_startup_event(settings))
    except SystemExit as e:
        return str(e)
    return ""


def test_a_mode_without_pre_call_masks_nothing_so_it_stops_the_start():
    for mode in ("post_call", "logging_only", "pre_mcp_call", ["post_call", "pre_mcp_call", "post_mcp_call"], [],
                 NS(tags={"a": "post_call"}, default=None)):
        assert "pre_call" in stops_at_start({"event_hook": mode}), mode
        g = from_litellm(lambda: guardrail_as_litellm_makes_it({"event_hook": mode}))  # added while running
        assert g.broken and getattr(g, "event_hook", None) is None  # it is asked about every event, and refuses
    for mode in ("pre_call", ["pre_call", "post_call"], None):
        assert stops_at_start({"event_hook": mode}) == "", mode


def test_a_mode_by_tag_needs_pre_call_in_the_default_and_in_every_tag():
    for tags, default, named in (({"a": "pre_call"}, None, "default"), ({"a": "pre_call"}, "post_call", "default"),
                                 ({"a": "pre_call", "batch": "post_call"}, "pre_call", "batch"),
                                 ({"batch": ["post_call", "pre_mcp_call"]}, ["pre_call"], "batch"), ({"batch": []}, "pre_call", "batch")):
        said = stops_at_start({"event_hook": NS(tags=tags, default=default)})
        assert "pre_call" in said and named in said, (tags, default, said)
    assert stops_at_start({"event_hook": NS(tags={"a": "pre_call"}, default=["pre_call", "post_call"])}) == ""


def test_a_request_that_has_litellm_search_documents_is_refused():
    for extra in ({"tools": [{"type": "file_search", "vector_store_ids": ["vs_1"]}]}, {"vector_store_ids": ["vs_1"]}):
        g = plugin()
        req = {"messages": [], "metadata": {}, **extra}
        for go in (g.apply_guardrail({"texts": ["salary?"]}, req, "request"), g.async_scan_request_attachments(req)):
            try:
                asyncio.run(go)
            except Exception as e:
                assert "file_search" in str(e) and "unmasked" in str(e), e
            else:
                raise AssertionError(extra)
        assert not g.calls
    g = plugin()
    g.monitor = True
    asyncio.run(g.async_scan_request_attachments({"tools": [{"type": "file_search"}]}))


def test_numbers_not_above_zero_and_addresses_that_are_not_http_stop_the_start():
    for name, key in (("OPAMI_CONVERSATION_TTL", "conversation_ttl_seconds"), ("OPAMI_DEADLINE", "deadline_seconds"),
                      ("OPAMI_CONNECT_TIMEOUT", "connect_timeout"), ("OPAMI_ALLOW_MAX_SECONDS", "allow_max_seconds")):
        for value in (-1, 0, "0", "nan", "inf", False):
            assert name in stops_at_start({key: value}), (name, value)
        assert stops_at_start({key: 5}) == ""
    for value in ("0", "-1"):
        os.environ["OPAMI_CONCURRENCY"] = value
        try:
            assert "OPAMI_CONCURRENCY" in stops_at_start({}), value
        finally:
            del os.environ["OPAMI_CONCURRENCY"]
    for url in ("localhost:8000", "api-protect.opami.ai", "ftp://host", "https://"):
        assert "OPAMI_BASE_URL" in stops_at_start({"api_base": url}), url
    assert stops_at_start({"api_base": "http://127.0.0.1:1"}) == ""


def test_a_redis_address_with_an_unencoded_at_sign_stops_the_start():
    for url in ("redis://user:a@b@host:6379/0", "redis://:x@host/a@b", "rediss://:p@ss/w@host", "redis://host/0?x=a@b"):
        assert "%40" in stops_at_start({"redis_url": url}), url


def test_a_redis_error_is_told_as_our_own_refusal_with_its_type_only():
    import traceback

    class Broken(FakeRedis):
        async def getex(self, *a, **k):
            raise ConnectionError(f"Error connecting to redis://:{SECRET}@host")

    g = plugin()
    g.store = RedisStore("redis://unused", 60, b"secret", client=Broken(), refuse=g._refuse)
    try:
        asyncio.run(g.apply_guardrail({"texts": ["hello there"]}, {"messages": [], "metadata": {}}, "request"))
    except Exception as e:
        text = "".join(traceback.format_exception(e))
        assert "Opami Protect: Redis cannot be used (ConnectionError)" in str(e) and SECRET not in text, text[-400:]
    else:
        raise AssertionError("not refused")


def refusal(request, monitor=False, hook="apply", modes=None, mcp_broken=False):
    """What the plugin says when it refuses this request, or "" when it lets it through."""
    g = plugin()
    g.monitor, g.mcp_broken = monitor, mcp_broken
    if modes:
        g.event_hook, g.default_on = modes, True
    req = {"messages": [], "metadata": {}, **request}
    go = (g.apply_guardrail({"texts": ["salary?"]}, req, "request") if hook == "apply" else
          g.async_scan_request_attachments(req) if hook == "scan" else g.async_pre_call_deployment_hook(req, None))
    try:
        asyncio.run(go)
    except Exception as e:
        assert not g.calls
        return str(e)
    return ""


def test_every_tool_a_request_defines_is_looked_at():
    search, ids = {"type": "file_search"}, {"type": "function", "vector_store_ids": ["vs_1"]}
    item = lambda tool: {"type": "additional_tools", "role": "developer", "tools": [tool]}
    update = {"type": "configuration_update", "tools": {"add": [{"definition": search}]}}
    for request in ({"tools": [ids]}, {"tools": [{"vector_store_ids": ["vs_1"]}]}, {"input": [item(search)]}, {"input": [item(ids)]},
                    {"input": [update]}, {"extra_body": {"tools": [search]}}, {"extra_body": {"vector_store_ids": ["vs_1"]}},
                    {"extra_body": {"input": [item(search)]}}):
        for hook in ("apply", "scan", "deployment"):
            assert "vector_store_ids" in refusal(request, hook=hook), (request, hook)
    for request in ({"tools": [{"type": "function"}]}, {"input": [item({"type": "function"})], "extra_body": {"seed": 1}}):
        assert refusal(request) == "", request


def test_mcp_tools_the_proxy_runs_are_allowed_only_when_their_results_are_masked():
    import opami_guardrail as m

    async def runs(tools):
        return any(t["server_url"].startswith("litellm_proxy") for t in tools)

    real, m._proxy_runs = getattr(m, "_proxy_runs", None), runs
    try:
        ours = {"type": "mcp", "server_url": "litellm_proxy/mcp/crm"}
        for request in ({"tools": [ours]}, {"input": [{"type": "additional_tools", "tools": [ours]}]}, {"extra_body": {"tools": [ours]}}):
            for modes in (["pre_call", "post_call"], ["pre_call", "post_call", "pre_mcp_call"]):
                assert "add post_mcp_call" in refusal(request, modes=modes), (request, modes)
            for modes in (["pre_call", "post_call", "pre_mcp_call", "post_mcp_call"], ["pre_call", "post_mcp_call"]):
                for hook in ("apply", "scan", "deployment"):
                    assert refusal(request, modes=modes, hook=hook) == "", (request, modes, hook)
        assert refusal({"tools": [ours]}, modes=["pre_call", "post_mcp_call"], mcp_broken=True)
        assert refusal({"tools": [{"type": "mcp", "server_url": "https://mcp.example.com"}]}) == ""
        assert refusal({"tools": [ours]}, monitor=True) == ""
    finally:
        m._proxy_runs = real


def test_tools_that_litellm_runs_itself_are_refused():
    import opami_guardrail as m
    on = set()
    real = getattr(m, "_intercepts", None), getattr(m, "_is_web_search", None)
    m._intercepts = lambda module, name: module in on
    m._is_web_search = lambda t: str(t.get("type")).startswith("web_search")
    search, code = {"tools": [{"type": "web_search"}]}, {"tools": [{"type": "code_interpreter"}]}
    options = {"web_search_options": {}}
    skills = ({"tools": [{"type": "function", "function": {"name": "litellm_code_execution"}}]},
              {"container": {"skills": [{"skill_id": "litellm_skill_1"}]}},
              {"extra_body": {"container": {"skills": [{"skill_id": "litellm_skill_1"}]}}})
    try:
        for request in (search, code, options):
            assert refusal(request) == "", request  # LiteLLM is not set to run them: the provider does
        on.update({"websearch_interception", "code_interpreter_interception"})
        for request, named in ((search, "web search"), (options, "web search"), (code, "code_interpreter"),
                               *((r, "skill") for r in skills)):
            for hook in ("apply", "scan", "deployment"):
                said = refusal(request, hook=hook)
                assert named in said and "cannot be checked" in said, (request, hook, said)
        assert refusal({"container": {"skills": [{"skill_id": "pptx"}]}, "tools": [{"type": "function"}]}) == ""
    finally:
        m._intercepts, m._is_web_search = real


def test_a_store_or_tool_set_on_the_model_is_refused_when_litellm_picks_the_model():
    for settings in ({"vector_store_ids": ["vs_1"]}, {"tools": [{"type": "file_search"}]}):
        assert "vector_store_ids" in refusal(settings, hook="deployment"), settings
        assert refusal(settings, hook="deployment", monitor=True) == ""
    assert refusal({"model": "openai/x"}, hook="deployment") == ""


def sent_on(g, request, texts=("Marta Kowalczyk wrote.",)):
    """The request as the plugin leaves it for the model."""
    req = {"metadata": {"user_api_key_hash": "k1"}, **request}
    asyncio.run(g.apply_guardrail({"texts": list(texts)}, req, "request"))
    return req


def test_arguments_of_earlier_tool_calls_on_responses_are_masked_with_the_conversations_labels():
    items = lambda: [{"role": "user", "content": "Marta Kowalczyk wrote."},
                     {"type": "function_call", "call_id": "1", "name": "f", "arguments": json.dumps({"to": "Marta Kowalczyk", "cc": ["Henrik Solberg"], "n": 3})},
                     {"type": "custom_tool_call", "call_id": "2", "name": "g", "input": "mail Henrik Solberg"},
                     {"type": "mcp_call", "name": "h", "arguments": '{"q": "Henrik Solberg"}', "output": "Henrik Solberg, Lisbon", "error": "no Henrik Solberg"},
                     {"type": "local_shell_call_output", "output": "Henrik Solberg"}]
    out = sent_on(plugin(), {"input": items()})["input"]
    assert json.loads(out[1]["arguments"]) == {"to": "[PERSON_1]", "cc": ["[PERSON_2]"], "n": 3}
    assert out[2]["input"] == "mail [PERSON_2]" and json.loads(out[3]["arguments"]) == {"q": "[PERSON_2]"}
    assert out[3]["output"] == "[PERSON_2], Lisbon" and out[3]["error"] == "no [PERSON_2]" and out[4]["output"] == "[PERSON_2]"
    g = plugin()
    g.monitor = True
    assert sent_on(g, {"input": items()})["input"] == items() and g.calls


def test_the_conversation_is_still_found_by_its_history_when_it_has_tool_calls():
    g = plugin()
    call = {"type": "function_call", "call_id": "1", "name": "f", "arguments": '{"to": "Henrik Solberg"}'}
    first = [{"role": "user", "content": "Marta Kowalczyk wrote."}]
    sent_on(g, {"input": [*first, dict(call)]})
    out = sent_on(g, {"input": [*first, dict(call), {"role": "user", "content": "And?"}]}, ("Marta Kowalczyk wrote.", "And?"))
    assert out["input"][1]["arguments"] == '{"to": "[PERSON_2]"}'
    assert [c[0] for c in g.calls] == ["Marta Kowalczyk wrote.", "Henrik Solberg", "And?"]  # nothing is sent twice


def test_text_documents_are_masked_also_inside_a_tool_result():
    doc = lambda: {"type": "document", "title": "Henrik Solberg", "context": "from Henrik Solberg",
                   "source": {"type": "text", "media_type": "text/plain", "data": "Henrik Solberg earns."}}
    blocks = {"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": "Henrik Solberg"}]}}
    plain = {"type": "document", "source": {"type": "content", "content": "Henrik Solberg"}}
    result = {"type": "search_result", "source": "crm/Henrik Solberg", "title": "Henrik Solberg", "content": [{"type": "text", "text": "Henrik Solberg"}]}
    messages = [{"role": "user", "content": [doc(), blocks, plain, result, {"type": "tool_result", "tool_use_id": "1", "content": [doc()]}]}]
    out = sent_on(plugin(), {"messages": messages}, ())["messages"]
    assert "Henrik" not in json.dumps(out) and json.dumps(out).count("[PERSON_1]") == 11, out


def test_a_callers_own_fallbacks_that_carry_messages_are_refused():
    text = [{"role": "user", "content": "Marta Kowalczyk"}]
    for request in ({"fallbacks": [{"model": "b", "messages": text}]}, {"context_window_fallbacks": [{"a": [{"model": "b", "input": "x"}]}]},
                    {"content_policy_fallbacks": [{"model": "b", "messages": text}]}, {"extra_body": {"fallbacks": [{"model": "b", "input": text}]}}):
        assert "fallbacks" in refusal(request), request
        assert refusal(request, monitor=True) == ""
    assert refusal({"fallbacks": ["b", {"model": "c"}]}) == ""


def test_every_string_of_a_tool_item_of_any_type_is_masked_but_not_what_the_protocol_matches_on():
    n = "Henrik Solberg"
    items = [{"type": "invented_call", "id": n, "call_id": n, "name": n, "status": n, "deep": {"a": [n, {"b": n}]}, "encrypted_content": n},
             {"type": "shell_call", "call_id": "1", "action": {"commands": ["mail " + n], "type": "exec"}},
             {"type": "shell_call_output", "call_id": "1", "output": [{"stdout": n, "stderr": n, "outcome": {"type": "exit", "exit_code": 0}}]},
             {"type": "apply_patch_call", "call_id": "2", "operation": {"type": "create_file", "path": n, "diff": "+" + n}},
             {"type": "local_shell_call", "call_id": "3", "action": {"type": "exec", "command": ["echo", n], "env": {"WHO": n}}},
             {"type": "computer_call_output", "call_id": "4", "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64," + n}},
             {"type": "reasoning", "id": "r", "encrypted_content": n, "summary": []}]
    out = sent_on(plugin(), {"input": [{"role": "user", "content": "Marta Kowalczyk wrote."}, *json.loads(json.dumps(items))]})["input"][1:]
    assert out[0] == {**items[0], "deep": {"a": ["[PERSON_2]", {"b": "[PERSON_2]"}]}}, out[0]
    assert out[1]["action"] == {"commands": ["mail [PERSON_2]"], "type": "exec"} and out[2]["output"][0]["stderr"] == "[PERSON_2]"
    assert out[3]["operation"] == {"type": "create_file", "path": "[PERSON_2]", "diff": "+[PERSON_2]"}
    assert out[4]["action"]["env"] == {"WHO": "[PERSON_2]"} and out[5:] == items[5:]


def test_custom_tool_calls_on_chat_are_masked():
    call = {"id": "1", "type": "custom", "custom": {"name": "Henrik Solberg", "input": "mail Henrik Solberg"}}
    out = sent_on(plugin(), {"messages": [{"role": "assistant", "tool_calls": [call]}]})["messages"]
    assert out[0]["tool_calls"][0]["custom"] == {"name": "Henrik Solberg", "input": "mail [PERSON_2]"}


def test_a_request_whose_only_text_is_a_document_or_a_tool_call_is_masked_when_litellm_scans_it():
    doc = [{"role": "user", "content": [{"type": "document", "source": {"type": "text", "data": "Henrik Solberg"}}]}]
    call = [{"type": "function_call", "call_id": "1", "name": "f", "arguments": '{"to": "Henrik Solberg"}'}]
    for request in ({"messages": doc}, {"input": call}):
        g = plugin()
        req = {"metadata": {"user_api_key_hash": "k1"}, **json.loads(json.dumps(request))}
        asyncio.run(g.async_scan_request_attachments(req))
        assert "Henrik" not in json.dumps(req) and "[PERSON_1]" in json.dumps(req), req
    g = plugin()
    req = {"input": [{"role": "user", "content": "hello"}, *call]}
    asyncio.run(g.async_scan_request_attachments(req))
    assert not g.calls  # apply_guardrail does it


def test_a_callers_own_fallbacks_may_name_models_only():
    for extra in ({"prompt": "x"}, {"system": "x"}, {"instructions": "x"}, {"extra_body": {"a": "x"}}, {"temperature": 0}):
        assert "fallbacks" in refusal({"fallbacks": [{"model": "b", **extra}]}), extra
    for value in ([{"a": ["b"]}], [["b"]], {"model": "b"}, "b"):
        assert "fallbacks" in refusal({"context_window_fallbacks": value}), value
    assert refusal({"fallbacks": ["b", {"model": "c"}], "content_policy_fallbacks": []}) == ""


def test_only_a_whole_base64_data_address_is_left_alone():
    texts = ["data: Henrik Solberg", "data:\n  owner: Henrik Solberg", "data:text/plain,Henrik Solberg", "data:text/plain;base64,aGk= Henrik Solberg.", "data:text/plain;base64,Henrik Solberg"]
    items = [{"type": "shell_call_output", "output": [{"stdout": t}]} for t in texts]
    items.append({"type": "shell_call_output", "output": [{"stdout": "data:image/png;base64,aGVsbG8gd29ybGQgaGVsbG8gd29ybGQgaGVsbG8="}]})
    out = sent_on(plugin(), {"input": items})["input"]
    assert "Henrik" not in json.dumps(out) and out[-1]["output"][0]["stdout"] == "data:image/png;base64,aGVsbG8gd29ybGQgaGVsbG8gd29ybGQgaGVsbG8="


def test_protocol_keys_inside_free_objects_are_masked():
    n = "Henrik Solberg"
    inside = {"id": n, "type": n, "detail": n, "file_id": n, "signature": n, "tools": [n]}
    items = [{"type": "tool_search_call", "call_id": "1", "arguments": dict(inside)},
             {"type": "file_search_call", "results": [{"attributes": dict(inside)}]},
             {"type": "function_call_output", "call_id": "2", "output": [{"type": "input_file", "file_id": "file-abc12345xyz"}]}]
    out = sent_on(plugin(), {"input": items})["input"]
    assert n not in json.dumps(out), out
    assert out[2]["output"][0] == {"type": "input_file", "file_id": "file-abc12345xyz"}


def test_a_request_with_both_or_neither_of_messages_and_input_is_masked_by_the_scan():
    call = {"type": "function_call", "call_id": "1", "name": "f", "arguments": '{"to": "Henrik Solberg"}'}
    g = plugin()
    req = {"metadata": {"user_api_key_hash": "k1"}, "messages": [{"role": "user", "content": "hi"}], "input": [call]}
    asyncio.run(g.async_scan_request_attachments(req))
    assert "Henrik" not in json.dumps(req)


def test_short_names_that_are_not_ascii_are_masked():
    import opami_guardrail as m
    m_names = {"李明": "person.name.full"}
    NAMES.update(m_names)
    try:
        doc = {"type": "document", "title": "李明", "source": {"type": "text", "data": "李明"}}
        items = [{"type": "function_call", "call_id": "1", "name": "f", "arguments": '{"to": "李明", "cc": "ab"}'}]
        g = plugin()
        out = sent_on(g, {"input": items})["input"]
        assert "李明" not in json.dumps(out, ensure_ascii=False) and '"ab"' in out[0]["arguments"]
        out = sent_on(plugin(), {"messages": [{"role": "user", "content": [doc]}]}, ())["messages"]
        assert "李明" not in json.dumps(out, ensure_ascii=False), out
        g = plugin()
        out = asyncio.run(g.apply_guardrail({"texts": ["李明"]}, {"metadata": {"user_api_key_hash": "k1"}, "mcp_tool_name": "f", "call_type": "call_mcp_tool"},
                                            "response", NS(call_type="call_mcp_tool", model_call_details={})))
        assert out["texts"] != ["李明"], out
    finally:
        del NAMES["李明"]


def two_passes(g, request, texts):
    """The scan and then LiteLLM's own call, on one request object, as the proxy does them."""
    req = {"metadata": {"user_api_key_hash": "k1"}, **request}

    async def go():
        await g.async_scan_request_attachments(req)
        sent = await g.apply_guardrail({"texts": texts(req)}, req, "request")
        return sent["texts"]
    return req, asyncio.run(go())


def test_a_request_scanned_and_then_masked_has_one_label_table():
    doc = {"type": "document", "source": {"type": "text", "data": "Marta Kowalczyk"}}
    g = plugin()
    req, sent = two_passes(g, {"messages": [{"role": "user", "content": [doc]}]}, lambda r: ["Henrik Solberg"])
    marta = req["messages"][0]["content"][0]["source"]["data"]
    assert sorted([sent[0], marta]) == ["[PERSON_1]", "[PERSON_2]"] and not g.first_pass, (sent, marta)
    back = asyncio.run(g.apply_guardrail({"texts": [marta]}, req, "response"))["texts"]
    assert back == ["Marta Kowalczyk"], back
    assert "Marta" not in json.dumps(req), req  # LiteLLM logs the request after the answer
    # an answer that comes without a second pass leaves the request masked too
    g = plugin()
    req = {"metadata": {"user_api_key_hash": "k1"}, "messages": [{"role": "user", "content": [json.loads(json.dumps(doc))]}]}
    req["messages"][0]["content"][0]["source"]["data"] = "Marta Kowalczyk"

    async def scan_then_answer():
        await g.async_scan_request_attachments(req)
        await g.apply_guardrail({"texts": ["ok then"]}, req, "response")
    asyncio.run(scan_then_answer())
    assert "Marta" not in json.dumps(req) and not g.first_pass, req
    # a text LiteLLM reads after the scan is one the scan replaced already
    out = {"type": "custom_tool_call_output", "call_id": "1", "output": "Marta Kowalczyk"}
    g = plugin()
    req, sent = two_passes(g, {"input": [out]}, lambda r: ["Henrik Solberg", r["input"][0]["output"]])
    assert sorted(sent) == ["[PERSON_1]", "[PERSON_2]"] and req["input"][0]["output"] == sent[1], (sent, req)
    back = asyncio.run(g.apply_guardrail({"texts": [sent[1]]}, req, "response"))["texts"]
    assert back == ["Marta Kowalczyk"], back


def test_the_originals_of_a_scan_are_forgotten():
    import opami_guardrail as m
    call = {"type": "function_call", "call_id": "1", "name": "f", "arguments": '{"to": "Henrik Solberg"}'}
    ttl, m.SEEN_TTL = m.SEEN_TTL, 0.01
    try:
        async def go():
            g = plugin()
            req = {"metadata": {"user_api_key_hash": "k1"}, "input": [dict(call)]}
            await g.async_scan_request_attachments(req)
            assert len(g.first_pass) == 1
            await asyncio.sleep(0.05)  # refused, cancelled or failed: nothing else comes
            assert not g.first_pass
            m.SEEN_TTL = 60
            await g.async_scan_request_attachments(req)
            await g.apply_guardrail({"texts": []}, req, "response")  # the answer
            assert not g.first_pass
        asyncio.run(go())
    finally:
        m.SEEN_TTL = ttl


def test_a_custom_tool_call_without_a_type_is_masked():
    call = {"id": "1", "custom": {"name": "g", "input": "mail Henrik Solberg"}}
    out = sent_on(plugin(), {"messages": [{"role": "assistant", "tool_calls": [call]}]})["messages"]
    assert "Henrik" not in json.dumps(out)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
