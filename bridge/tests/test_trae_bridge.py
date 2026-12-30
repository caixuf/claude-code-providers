"""Guards for the Trae adapter (bridge/trae_bridge.py).

Every rule here exists because violating it is silent or unhelpful:

* a tool's ``parameters`` sent as an object gets HTTP 500 with the bare body
  ``Internal Server Error`` — the most expensive detail in the protocol to
  rediscover;
* dropping or double-flattening a user turn rewrites the prompt (this shipped
  once, as every prompt became the literal string "typetext");
* the event kinds are Trae's own names (``token_usage``, not ``usage``);
* SSE without chunked framing never terminates for a strict HTTP/1.1 client,
  which is what Claude Code is — the turn hangs instead of returning.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BRIDGE))

import trae_bridge as tb  # noqa: E402


# ── message translation ────────────────────────────────────────────────────

def test_plain_string_user_message_survives_intact():
    """A string message must not be iterated per character.

    The bug this guards shipped real: the content was wrapped as a
    {"type":"text"} dict and re-flattened, so the model received the *keys*
    of that dict — every prompt arrived as "typetext".
    """
    out = tb.anthropic_to_trae([{"role": "user", "content": "What is 17*23?"}], None)
    assert out == [{"role": "user",
                    "content": [{"type": "text", "text": "What is 17*23?"}]}]


def test_content_block_list_coalesces_into_one_user_turn():
    """Several blocks in one Anthropic turn are one Trae turn.

    Splitting them would send Trae a conversation with more user messages than
    the client has — the prompt shape must survive the translation.
    """
    out = tb.anthropic_to_trae(
        [{"role": "user", "content": [{"type": "text", "text": "hi"},
                                      {"type": "text", "text": " there"}]}], None)
    assert len(out) == 1
    assert out[0]["content"] == [{"type": "text", "text": "hi"},
                                 {"type": "text", "text": " there"}]


def test_system_prompt_leads_the_conversation():
    out = tb.anthropic_to_trae([{"role": "user", "content": "hi"}], "Be terse.")
    assert out[0] == {"role": "system",
                      "content": [{"type": "text", "text": "Be terse."}]}
    assert out[1]["role"] == "user"


def test_empty_system_prompt_is_dropped():
    out = tb.anthropic_to_trae([{"role": "user", "content": "hi"}], "")
    assert [m["role"] for m in out] == ["user"]


def test_tool_use_and_result_round_trip_into_traes_shape():
    out = tb.anthropic_to_trae([
        {"role": "assistant", "content": [
            {"type": "text", "text": " "},
            {"type": "tool_use", "id": "t1", "name": "get_weather",
             "input": {"city": "Beijing"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "22C"}]},
    ], None)
    call = out[0]["tool_calls"][0]
    # Trae nests the call under `function_call` (singular), not `function`.
    assert call["function_call"]["name"] == "get_weather"
    assert json.loads(call["function_call"]["arguments"]) == {"city": "Beijing"}
    assert out[1]["role"] == "tool"
    assert out[1]["tool_call_id"] == "t1"


def test_tool_result_inside_a_mixed_user_turn_is_split_out():
    out = tb.anthropic_to_trae([
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "42"},
            {"type": "text", "text": "and then?"}]},
    ], None)
    assert out[0]["role"] == "tool"
    assert out[1]["role"] == "user" and out[1]["content"][0]["text"] == "and then?"


def test_image_and_text_coalesce_into_one_user_turn():
    """Trae emits a pasted image as image_url *inside* the user turn.

    Splitting it into two user messages would change the conversation shape
    Trae itself produces.
    """
    out = tb.anthropic_to_trae([{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image", "source": {"type": "base64",
                                     "media_type": "image/png",
                                     "data": "iVBORw0KGgo="}}]}], None)
    assert len(out) == 1
    assert out[0]["role"] == "user"
    assert out[0]["content"][0] == {"type": "text", "text": "what is this?"}
    assert out[0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}


def test_url_image_source_is_passed_through():
    out = tb.anthropic_to_trae([{"role": "user", "content": [
        {"type": "image", "source": {"type": "url",
                                     "url": "https://x/y.png"}}]}], None)
    assert out[0]["content"][0]["image_url"]["url"] == "https://x/y.png"


def test_untranslatable_image_says_so_instead_of_vanishing():
    """A dropped image would silently answer a question about nothing."""
    out = tb.anthropic_to_trae([{"role": "user", "content": [
        {"type": "text", "text": "look:"},
        {"type": "image", "source": {"type": "file", "file_id": "f1"}}]}], None)
    texts = [p["text"] for p in out[0]["content"] if p["type"] == "text"]
    assert any("omitted" in t for t in texts)


def test_tool_result_image_rides_on_its_own_user_turn():
    """An image cannot go on a `role: tool` message.

    Claude Code's Read on a .png produces exactly this shape: text plus an
    image inside one tool_result.
    """
    out = tb.anthropic_to_trae([
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Read",
             "input": {"file_path": "p.png"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "image/png file read: p.png"},
                {"type": "image", "source": {"type": "base64",
                                             "media_type": "image/png",
                                             "data": "AAAA"}}]}]}], None)
    assert [m["role"] for m in out] == ["assistant", "tool", "user"]
    # The tool message carries the text only — no "[image]" placeholder, since
    # the pixels travel on the next turn.
    assert out[1]["content"] == [{"type": "text",
                                  "text": "image/png file read: p.png"}]
    assert out[2]["content"][0]["image_url"]["url"] == "data:image/png;base64,AAAA"


def test_text_of_notes_images_only_where_requested():
    content = [{"type": "text", "text": "a"},
               {"type": "image", "source": {"type": "url", "url": "u"}}]
    assert tb._text_of(content) == "a[image]"
    assert tb._text_of(content, images_as_placeholder=False) == "a"


# ── automatic GLM image parsing for text-only models ──────────────────────

def _img(data):
    return {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": data}}


def test_textualize_images_replaces_pixels_inside_user_and_tool_result():
    msgs = [
        {"role": "user", "content": [
            {"type": "text", "text": "what is this?"}, _img("AAAA")]},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "image/png file read: p.png"}, _img("BBBB")]}]},
    ]
    seen = []

    def describe(block):
        seen.append(block)
        return "截图里有一个红色报错框"

    out = tb._textualize_images(msgs, describe)
    assert len(seen) == 2
    # Original payload must not be mutated: account-failover retries reuse it.
    assert msgs[0]["content"][1]["type"] == "image"
    assert out[0]["content"][0] == {"type": "text", "text": "what is this?"}
    assert out[0]["content"][1]["type"] == "text"
    assert "红色报错框" in out[0]["content"][1]["text"]
    assert tb.VISION_PARSER_MODEL in out[0]["content"][1]["text"]
    tool_blocks = out[2]["content"][0]["content"]
    assert tool_blocks[0] == {"type": "text", "text": "image/png file read: p.png"}
    assert tool_blocks[1]["type"] == "text"
    assert "红色报错框" in tool_blocks[1]["text"]


def test_untranslatable_image_is_left_for_the_normal_placeholder():
    unsupported = {"type": "image", "source": {"type": "file", "file_id": "f1"}}
    msgs = [{"role": "user", "content": [unsupported]}]
    assert tb._has_image_blocks(msgs) is False
    out = tb._textualize_images(msgs, lambda _b: "should not run")
    assert out[0]["content"][0] == unsupported


def test_image_description_cache_reuses_same_pixels(monkeypatch):
    tb._VISION_CACHE.clear()
    calls = []

    def fake_describe(auth, block, verbose=False):
        calls.append(block)
        return "红色图片"

    monkeypatch.setattr(tb, "_describe_image", fake_describe)
    try:
        assert tb._describe_image_cached(None, _img("SAME")) == "红色图片"
        assert tb._describe_image_cached(None, _img("SAME")) == "红色图片"
        assert len(calls) == 1
        assert tb._describe_image_cached(None, _img("DIFF")) == "红色图片"
        assert len(calls) == 2
    finally:
        tb._VISION_CACHE.clear()


def test_image_cache_key_distinguishes_media_type_and_payload():
    a = tb._image_key(_img("AAAA"))
    b = tb._image_key(_img("AAAA"))
    c = tb._image_key(_img("BBBB"))
    assert a == b and a != c


# ── tool translation ───────────────────────────────────────────────────────

def test_tool_parameters_are_a_json_string():
    """The one detail that fails with an otherwise-correct request."""
    tools = tb.anthropic_tools_to_trae([{
        "name": "get_weather", "description": "Get weather",
        "input_schema": {"type": "object",
                         "properties": {"city": {"type": "string"}},
                         "required": ["city"]}}])
    params = tools[0]["function"]["parameters"]
    assert isinstance(params, str), "Trae answers HTTP 500 for an object here"
    assert json.loads(params) == {
        "type": "object", "properties": {"city": {"type": "string"}},
        "required": ["city"]}


def test_tool_without_schema_still_gets_valid_json():
    tools = tb.anthropic_tools_to_trae([{"name": "ping"}])
    assert json.loads(tools[0]["function"]["parameters"]) == {
        "type": "object", "properties": {}}


def test_nameless_tools_are_dropped_rather_than_sent_broken():
    assert tb.anthropic_tools_to_trae([{"description": "no name"}]) == []


def test_tool_parameters_json_is_deterministically_sorted():
    """Deterministic json key ordering protects upstream prompt prefix cache."""
    schema = {"z": 1, "a": 2, "m": 3}
    tools = tb.anthropic_tools_to_trae([{"name": "test", "input_schema": schema}])
    raw = tools[0]["function"]["parameters"]
    assert raw == '{"a": 2, "m": 3, "z": 1}'


# ── response translation ───────────────────────────────────────────────────

def test_stop_reason_maps_trae_finish_reasons():
    assert tb._stop_reason("stop", False) == "end_turn"
    assert tb._stop_reason("length", False) == "max_tokens"
    # A tool call wins over Trae's own finish_reason: it is frequently empty.
    assert tb._stop_reason("", True) == "tool_use"


def test_stop_reason_is_end_turn_without_tools():
    assert tb._stop_reason("", False) == "end_turn"


# ── stream consumption ─────────────────────────────────────────────────────

class _Queue:
    """A queue stub that raises if anyone asks for more than was queued.

    That is exactly how the terminator bug showed up: the reader fetched one
    event past `eof` and blocked forever on an empty queue.

    ``take`` mirrors ``_messages``: the caller pulls the first event to decide
    the HTTP status, and hands that already-consumed event to ``_drain``.
    """
    def __init__(self, items):
        self.items = list(items)

    def get(self):
        if not self.items:
            raise AssertionError("read past the end of the stream")
        return self.items.pop(0)

    def take(self):
        """Peek like the handler does, then return (queue, first_event)."""
        return self, self.get()


def test_drain_parses_every_event_then_stops_at_eof():
    events = [("metadata", json.dumps({"model": "glm-5.3"})),
              ("output", {"response": "hi"}),
              ("token_usage", json.dumps({"prompt_tokens": 7,
                                          "completion_tokens": 2})),
              ("done", json.dumps({"finish_reason": "stop"})),
              ("eof", None)]
    q, first = _Queue(events).take()
    got = list(tb.Handler._drain(q, first))
    assert [k for k, _ in got] == ["metadata", "output", "token_usage", "done"]


def test_drain_stops_on_error_without_reading_further():
    events = [("error", "boom"), ("output", {"response": "unreachable"})]
    q, first = _Queue(events).take()
    assert list(tb.Handler._drain(q, first)) == []


def test_drain_tolerates_unparseable_payloads():
    events = [("token_usage", "not json"), ("output", {"response": "ok"}),
              ("eof", None)]
    q, first = _Queue(events).take()
    got = list(tb.Handler._drain(q, first))
    assert [k for k, _ in got] == ["output"]


def test_token_usage_event_name_is_the_one_trae_sends():
    """`usage` never matches; the producer emits `token_usage`.

    With the typo, usage silently stayed at zero for every response.
    """
    src = (BRIDGE / "trae_bridge.py").read_text()
    assert 'elif event in ("done", "token_usage", "metadata")' in src
    assert src.count('if kind == "token_usage":') == 2
    assert 'if kind == "usage":' not in src


def test_token_usage_preserves_prompt_cache_tokens():
    """Cache read and creation input tokens must be preserved in usage."""
    events = [("token_usage", json.dumps({
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 10,
    })), ("eof", None)]
    q, first = _Queue(events).take()
    drained = list(tb.Handler._drain(q, first))
    data = drained[0][1]
    assert data.get("cache_read_input_tokens") == 80
    assert data.get("cache_creation_input_tokens") == 10


def test_trae_stream_adopts_metadata_session_id():
    stream = tb.TraeStream(
        auth=None, model="test", messages=[], system=None, tools=[],
        metadata={"session_id": "sess-xyz-123"}
    )
    assert stream.metadata.get("session_id") == "sess-xyz-123"



# ── SSE framing ────────────────────────────────────────────────────────────

def test_stream_response_declares_chunked_framing():
    """Claude Code's client hangs without it.

    `Connection: keep-alive` with neither Content-Length nor chunked encoding
    makes a strict HTTP/1.1 reader wait for an EOF that never arrives: the
    events show up but the turn never completes.
    """
    src = (BRIDGE / "trae_bridge.py").read_text()
    assert 'self.send_header("Transfer-Encoding", "chunked")' in src
    assert 'self.send_header("Connection", "keep-alive")' not in src


def test_sse_frames_each_event_as_its_own_chunk():
    h = _FakeHandler()
    h._chunked = True
    h._sse("message_stop", {"type": "message_stop"})
    # "<hex length>\r\n" + payload + "\r\n", with the length matching the
    # payload exactly — a wrong count desynchronises the whole stream.
    body = h.written.split(b"\r\n", 1)[1]
    assert h.written.startswith(b"34\r\n")          # 52 bytes = the event
    assert body == b'event: message_stop\ndata: {"type": "message_stop"}\n\n\r\n'
    assert len(body) - 2 == 52


def test_sse_without_chunked_framing_writes_the_bare_event():
    h = _FakeHandler()
    h._sse("message_stop", {"type": "message_stop"})
    assert h.written.startswith(b"event: message_stop")


def test_terminating_chunk_is_written_only_when_chunked():
    plain = _FakeHandler()
    plain._end_chunked()
    assert plain.written == b""

    chunked = _FakeHandler()
    chunked._chunked = True
    chunked._end_chunked()
    assert chunked.written == b"0\r\n\r\n"


class _FakeHandler(tb.Handler):
    """Exercise the framing helpers without a socket."""

    class _W:
        def __init__(self):
            self.data = b""

        def write(self, b):
            self.data += b

        def flush(self):
            pass

    def __init__(self):
        self.wfile = self._W()
        self._chunked = False
        self.status_code = None
        self.headers_sent = []

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, keyword, value):
        self.headers_sent.append((keyword, value))

    def end_headers(self):
        pass

    @property
    def written(self):
        return self.wfile.data

    def log_message(self, *a):
        pass


def _parse_chunked_sse(raw: bytes) -> list[tuple[str, dict]]:
    """Decode Transfer-Encoding: chunked SSE bytes written by _FakeHandler."""
    pos = 0
    buf = bytearray()
    while pos < len(raw):
        end_len = raw.index(b"\r\n", pos)
        size = int(raw[pos:end_len], 16)
        pos = end_len + 2
        if size == 0:
            break
        buf.extend(raw[pos:pos + size])
        pos += size + 2
    events = []
    for frame in buf.decode().strip().split("\n\n"):
        if not frame:
            continue
        ev, data = "", {}
        for line in frame.splitlines():
            if line.startswith("event: "):
                ev = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        events.append((ev, data))
    return events


def test_streaming_splits_parallel_tool_calls_reusing_index_zero_different_tools():
    events = [
        ("output", {"tool_calls": [
            {"index": 0, "id": "call_1", "function_call": {"name": "durable_roster", "arguments": "{}"}},
            {"index": 0, "id": "call_2", "function_call": {"name": "terminal", "arguments": '{"command":"ping -c 1 127.0.0.1"}'}},
        ]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._streaming(q, first, "trae-glm-5.3-flashx")
    parsed = _parse_chunked_sse(h.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    stops = [d for ev, d in parsed if ev == "content_block_stop"]
    assert [(s["index"], s["content_block"]["id"], s["content_block"]["name"]) for s in starts] == [
        (0, "call_1", "durable_roster"),
        (1, "call_2", "terminal"),
    ]
    assert [s["index"] for s in stops] == [0, 1]
    args_by_idx = {0: "", 1: ""}
    for ev, d in parsed:
        if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta":
            args_by_idx[d["index"]] += d["delta"]["partial_json"]
    assert json.loads(args_by_idx[0]) == {}
    assert json.loads(args_by_idx[1]) == {"command": "ping -c 1 127.0.0.1"}
    delta_stop = [d["delta"]["stop_reason"] for ev, d in parsed if ev == "message_delta"]
    assert delta_stop == ["tool_use"]


def test_streaming_splits_parallel_same_tool_calls_reusing_index_zero_once_json_closes():
    events = [
        ("output", {"tool_calls": [{"index": 0, "id": "call_a", "function_call": {"name": "durable_submit", "arguments": '{"role":"ops",'}}]}),
        ("output", {"tool_calls": [{"index": 0, "id": "", "function_call": {"arguments": '"goal":"check {a}"}'}}]}),
        ("output", {"tool_calls": [{"index": 0, "id": "call_b", "function_call": {"name": "durable_submit", "arguments": '{"role":"test","goal":"check b"}'}}]}),
        ("done", json.dumps({"finish_reason": ""})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._streaming(q, first, "trae-glm-5.3-flashx")
    parsed = _parse_chunked_sse(h.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    assert [(s["index"], s["content_block"]["id"], s["content_block"]["name"]) for s in starts] == [
        (0, "call_a", "durable_submit"),
        (1, "call_b", "durable_submit"),
    ]
    args_by_idx = {0: "", 1: ""}
    for ev, d in parsed:
        if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta":
            args_by_idx[d["index"]] += d["delta"]["partial_json"]
    assert json.loads(args_by_idx[0]) == {"role": "ops", "goal": "check {a}"}
    assert json.loads(args_by_idx[1]) == {"role": "test", "goal": "check b"}


def test_streaming_keeps_single_tool_call_fragments_together_even_if_name_repeated():
    events = [
        ("output", {"tool_calls": [{"index": 0, "id": "call_1", "function_call": {"name": "durable_roster", "arguments": '{"a":'}}]}),
        ("output", {"tool_calls": [{"index": 0, "id": "call_1", "function_call": {"name": "durable_roster", "arguments": "1}"}}]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._streaming(q, first, "trae-glm-5.3-flashx")
    parsed = _parse_chunked_sse(h.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    assert len(starts) == 1
    assert starts[0]["content_block"]["id"] == "call_1"
    assembled = "".join(
        d["delta"]["partial_json"]
        for ev, d in parsed
        if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta"
    )
    assert json.loads(assembled) == {"a": 1}


def test_streaming_keeps_fresh_id_fragment_with_empty_name_on_same_slot():
    """Providers that rotate id on empty-name continuation chunks must not split."""
    events = [
        ("output", {"tool_calls": [{"index": 0, "id": "call_1", "function_call": {"name": "terminal", "arguments": '{"command":'}}]}),
        ("output", {"tool_calls": [{"index": 0, "id": "call_frag_2", "function_call": {"arguments": '"ls"}'}}]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._streaming(q, first, "trae-glm-5.3-flashx")
    parsed = _parse_chunked_sse(h.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    assert len(starts) == 1
    assembled = "".join(
        d["delta"]["partial_json"]
        for ev, d in parsed
        if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta"
    )
    assert json.loads(assembled) == {"command": "ls"}


def test_streaming_splits_zero_arg_calls_with_distinct_ids_on_index_zero():
    events = [
        ("output", {"tool_calls": [
            {"index": 0, "id": "call_1", "function_call": {"name": "durable_roster"}},
            {"index": 0, "id": "call_2", "function_call": {"name": "durable_roster", "arguments": "{}"}},
        ]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._streaming(q, first, "trae-glm-5.3-flashx")
    parsed = _parse_chunked_sse(h.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    assert [(s["index"], s["content_block"]["id"], s["content_block"]["name"]) for s in starts] == [
        (0, "call_1", "durable_roster"),
        (1, "call_2", "durable_roster"),
    ]


def test_non_streaming_splits_parallel_tool_calls_reusing_index_zero():
    events = [
        ("output", {"tool_calls": [
            {"index": 0, "id": "call_1", "function_call": {"name": "durable_roster", "arguments": "{}"}},
            {"index": 0, "id": "call_2", "function_call": {"name": "terminal", "arguments": '{"command":"uptime"}'}},
        ]}),
        ("done", json.dumps({"finish_reason": "stop"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._non_streaming(q, first, "trae-glm-5.3-flashx")
    body = json.loads(h.written.decode())
    assert body["stop_reason"] == "tool_use"
    assert body["content"] == [
        {"type": "tool_use", "id": "call_1", "name": "durable_roster", "input": {}},
        {"type": "tool_use", "id": "call_2", "name": "terminal", "input": {"command": "uptime"}},
    ]


_SPLICE_TEST_TOOLS = [
    {"name": "durable_roster", "input_schema": {"type": "object", "properties": {}}},
    {"name": "lan_node_probe", "input_schema": {
        "type": "object",
        "properties": {"host": {"type": "string"}},
        "required": ["host"],
    }},
    {"name": "durable_submit", "input_schema": {
        "type": "object",
        "properties": {"role": {"type": "string"}, "goal": {"type": "string"}},
        "required": ["role", "goal"],
    }},
]


def test_streaming_and_non_streaming_split_glm_spliced_calls_and_drop_phantom():
    events = [
        ("output", {"tool_calls": [
            {"index": 1, "id": "call_r1", "type": "function",
             "function_call": {"name": "durable_roster", "arguments": '{"host":"guanguan"}{}'}},
            {"index": 0, "id": "", "type": "",
             "function_call": {"name": "", "arguments": ""}},
            {"index": 2, "id": "call_p2", "type": "function",
             "function_call": {"name": "lan_node_probe", "arguments": '{"host":"emily"}'}},
        ]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    # Streaming path
    h_stream = _FakeHandler()
    q_s, first_s = _Queue(events).take()
    h_stream._streaming(q_s, first_s, "trae-glm-5.3-flashx", _SPLICE_TEST_TOOLS)
    parsed = _parse_chunked_sse(h_stream.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    stops = [d for ev, d in parsed if ev == "content_block_stop"]
    assert len(starts) == 3
    assert [s["index"] for s in stops] == [0, 1, 2]
    assert [s["content_block"]["name"] for s in starts] == [
        "lan_node_probe", "durable_roster", "lan_node_probe",
    ]
    assert "tool" not in [s["content_block"]["name"] for s in starts]
    ids = [s["content_block"]["id"] for s in starts]
    assert len(set(ids)) == 3
    args_by_idx = {0: "", 1: "", 2: ""}
    for ev, d in parsed:
        if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta":
            args_by_idx[d["index"]] += d["delta"]["partial_json"]
    assert [json.loads(args_by_idx[i]) for i in range(3)] == [
        {"host": "guanguan"}, {}, {"host": "emily"},
    ]

    # Non-streaming path
    h_json = _FakeHandler()
    q_n, first_n = _Queue(events).take()
    h_json._non_streaming(q_n, first_n, "trae-glm-5.3-flashx", _SPLICE_TEST_TOOLS)
    body = json.loads(h_json.written.decode())
    assert body["stop_reason"] == "tool_use"
    assert [(b["name"], b["input"]) for b in body["content"]] == [
        ("lan_node_probe", {"host": "guanguan"}),
        ("durable_roster", {}),
        ("lan_node_probe", {"host": "emily"}),
    ]
    assert len({b["id"] for b in body["content"]}) == 3


def test_streaming_splits_concatenated_same_tool_json_objects():
    events = [
        ("output", {"tool_calls": [
            {"index": 0, "id": "call_sub", "type": "function",
             "function_call": {
                 "name": "durable_submit",
                 "arguments": '{"role":"ops","goal":"a"}{"role":"test","goal":"b"}',
             }},
        ]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._streaming(q, first, "trae-glm-5.3-flashx", _SPLICE_TEST_TOOLS)
    parsed = _parse_chunked_sse(h.written)
    starts = [d for ev, d in parsed if ev == "content_block_start"]
    assert [s["content_block"]["name"] for s in starts] == ["durable_submit", "durable_submit"]
    assert len({s["content_block"]["id"] for s in starts}) == 2
    args_by_idx = {0: "", 1: ""}
    for ev, d in parsed:
        if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta":
            args_by_idx[d["index"]] += d["delta"]["partial_json"]
    assert json.loads(args_by_idx[0]) == {"role": "ops", "goal": "a"}
    assert json.loads(args_by_idx[1]) == {"role": "test", "goal": "b"}


def test_ambiguous_spliced_fragment_is_dropped_without_breaking_valid_piece():
    conflicting_tools = [
        {"name": "durable_roster", "input_schema": {"type": "object", "properties": {}}},
        {"name": "probe_a", "input_schema": {
            "type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"],
        }},
        {"name": "probe_b", "input_schema": {
            "type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"],
        }},
    ]
    events = [
        ("output", {"tool_calls": [
            {"index": 0, "id": "call_keep", "type": "function",
             "function_call": {"name": "durable_roster", "arguments": '{"host":"guanguan"}{}'}},
        ]}),
        ("done", json.dumps({"finish_reason": "tool_calls"})),
        ("eof", None),
    ]
    h = _FakeHandler()
    q, first = _Queue(events).take()
    h._non_streaming(q, first, "trae-glm-5.3-flashx", conflicting_tools)
    body = json.loads(h.written.decode())
    assert body["content"] == [
        {"type": "tool_use", "id": "call_keep", "name": "durable_roster", "input": {}},
    ]


# ── catalogue ──────────────────────────────────────────────────────────────

def test_placeholder_rows_are_not_offered_as_models():
    """`summary` and `custom_model_placeholder` are internal rows.

    Both carry a model_name, so a model_name-only filter lets them through and
    they end up in the registry as if they were models to pick from.
    """
    payload = {"config_info_list": [
        {"config_name": "glm-5.3",
         "model_detail_list": [{"model_name": "glm-5.3__dev",
                                "prompt_max_tokens": 168000,
                                "max_tokens": 32000}],
         "display_config": {"display_name": "GLM-5.3", "multimodal": False}},
        {"config_name": "summary",
         "model_detail_list": [{"model_name": "Doubao_1_6",
                                "prompt_max_tokens": 40000,
                                "max_tokens": 4096}],
         "display_config": {}},
        {"config_name": "custom_model_placeholder",
         "model_detail_list": [{"model_name": "custom_model_placeholder__v2",
                                "prompt_max_tokens": 30000,
                                "max_tokens": 8192}],
         "display_config": {}},
        {"config_name": "retired-model",
         "model_detail_list": [{}],
         "display_config": {}},
    ]}
    cat = tb._catalogue_from(payload)
    assert [e["config_name"] for e in cat] == ["glm-5.3"]
    assert cat[0]["ctx"] == 168000 and cat[0]["max_output"] == 32000


def test_catalogue_defaults_are_used_when_the_row_is_sparse():
    payload = {"config_info_list": [
        {"config_name": "x", "model_detail_list": [{"model_name": "x__v2"}],
         "display_config": {}}]}
    assert tb._catalogue_from(payload)[0] == {
        "config_name": "x", "model_name": "x__v2", "display_name": "x",
        "ctx": 128000, "max_output": 8192, "vision": False}

# ── the [1m] marker ────────────────────────────────────────────────────────
# Trae is native, so `[1m]` — ccp's LiteLLM-side spelling for "1M window" —
# reaches the adapter verbatim. It used to miss every catalogue row and fall
# back to a *different* model, silently: asking for qwen3.8-max[1m] answered as
# DeepSeek-V4.1-Flash. A wrong model beats no model only if it is announced.


class _FakeAuth:
    CATALOGUE = [
        {"config_name": "qwen3.8-max", "model_name": "qwen3.8-max",
         "display_name": "Qwen3.8-Max", "ctx": 1000000, "max_output": 32000,
         "vision": True},
        {"config_name": "DeepSeek-V4.1-Flash", "model_name": "DeepSeek-V4.1-Flash",
         "display_name": "DeepSeek-V4.1-Flash", "ctx": 1000000,
         "max_output": 32000, "vision": False},
    ]

    def catalogue(self, refresh=False):
        return self.CATALOGUE


def _stream_with_model(name):
    s = tb.TraeStream.__new__(tb.TraeStream)
    s.auth = _FakeAuth()
    s.model = name
    s.verbose = False
    return s


@pytest.mark.parametrize("spelling", ["qwen3.8-max[1m]", "qwen3.8-max[1M]"])
def test_1m_marker_resolves_to_the_model_it_names(spelling):
    """`[1m]` must not change which model answers."""
    got = _stream_with_model(spelling).resolve()
    assert got["config_name"] == "qwen3.8-max"


def test_model_name_without_the_marker_still_resolves():
    assert _stream_with_model("qwen3.8-max").resolve()["config_name"] == "qwen3.8-max"


def test_unknown_model_falls_back_but_says_so(capsys):
    """Silently answering with another model is the failure mode worth guarding."""
    got = _stream_with_model("gpt-5.5").resolve()
    assert got["config_name"] == "DeepSeek-V4.1-Flash"  # still usable...
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "gpt-5.5" in err
    assert "qwen3.8-max" in err  # ...and it lists what it could have been


def test_parse_pats_splits_and_deduplicates():
    assert tb.parse_pats("") == []
    assert tb.parse_pats(None) == []
    assert tb.parse_pats("trae-lt-aaa") == ["trae-lt-aaa"]
    assert tb.parse_pats("trae-lt-aaa, trae-lt-bbb\ntrae-lt-aaa, 'trae-lt-ccc'") == [
        "trae-lt-aaa", "trae-lt-bbb", "trae-lt-ccc"
    ]


def test_pool_round_robin_and_cooldown():
    accs = [tb.TraeAuth(pat="trae-lt-111111"),
            tb.TraeAuth(pat="trae-lt-222222"),
            tb.TraeAuth(pat="trae-lt-333333")]
    pool = tb.TraeAuthPool(accs)

    picks = [pool.pick()[0] for _ in range(6)]
    assert picks == [0, 1, 2, 0, 1, 2]

    pool.mark_cooldown(1, 60.0, "HTTP 429")
    assert pool.status() == {"total": 3, "healthy": 2, "cooldown": 1}
    picks_after = [pool.pick()[0] for _ in range(4)]
    assert 1 not in picks_after
    assert picks_after == [0, 2, 0, 2]

    pool.clear_cooldown(1)
    assert pool.status() == {"total": 3, "healthy": 3, "cooldown": 0}


def test_pool_jwt_survives_partial_failure():
    class StubAuth(tb.TraeAuth):
        def __init__(self, pat, fail=False):
            super().__init__(pat=pat)
            self._fail = fail

        def jwt(self, force=False):
            if self._fail:
                raise SystemExit("bad pat")
            return "jwt-" + self.pat

    pool = tb.TraeAuthPool([
        StubAuth("trae-lt-bad111", fail=True),
        StubAuth("trae-lt-good22", fail=False),
    ])
    res = pool.jwt()
    assert res[0][1] is False
    assert res[1][1] is True
    assert pool.status() == {"total": 2, "healthy": 1, "cooldown": 1}
    # Next pick prefers the healthy account (#1).
    idx, _ = pool.pick()
    assert idx == 1


def test_pool_jwt_survives_a_slow_account():
    """One slow PAT must not block the bridge; the healthy account starts."""
    class SlowAuth(tb.TraeAuth):
        def __init__(self, pat, slow=False):
            super().__init__(pat=pat)
            self._slow = slow

        def jwt(self, force=False):
            if self._slow:
                raise TimeoutError("token exchange timed out")
            return "jwt-" + self.pat

    pool = tb.TraeAuthPool([
        SlowAuth("trae-lt-slow11", slow=True),
        SlowAuth("trae-lt-good22", slow=False),
    ])
    res = pool.jwt()
    assert res[0][1] is False
    assert res[1][1] is True
    assert "timed out" in res[0][2]
    assert pool.status() == {"total": 2, "healthy": 1, "cooldown": 1}


def test_handler_fails_over_on_429_and_does_not_retry_on_400():
    accs = [tb.TraeAuth(pat="trae-lt-aaaaaa"), tb.TraeAuth(pat="trae-lt-bbbbbb")]
    pool = tb.TraeAuthPool(accs)

    h = _FakeHandler()
    h.pool = pool
    h.auth = pool.primary()

    calls = []

    def fake_run_with_auth(auth, payload):
        calls.append(auth.pat)
        q = tb.queue.Queue()
        if auth.pat == "trae-lt-aaaaaa":
            runner = type("R", (), {"last_http_status": 429})()
            first = ("error", "Trae upstream HTTP 429: rate limit")
        else:
            runner = type("R", (), {"last_http_status": None})()
            first = ("output", {"response": "ok"})
            q.put(("done", {"finish_reason": "stop"}))
            q.put(("eof", None))
        return runner, q, first

    h._run_with_auth = fake_run_with_auth
    h._messages({"model": "DeepSeek-V4.1-Flash", "messages": [{"role": "user", "content": "hi"}]})

    assert calls == ["trae-lt-aaaaaa", "trae-lt-bbbbbb"]
    assert h.status_code == 200
    assert json.loads(h.wfile.data)["content"][0]["text"] == "ok"
    assert pool.status()["cooldown"] == 1

    # Now test 400: must fail immediately without trying the second account.
    calls.clear()
    h2 = _FakeHandler()
    h2.pool = tb.TraeAuthPool([tb.TraeAuth(pat="trae-lt-cccccc"), tb.TraeAuth(pat="trae-lt-dddddd")])
    h2.auth = h2.pool.primary()

    def fake_400(auth, payload):
        calls.append(auth.pat)
        runner = type("R", (), {"last_http_status": 400})()
        return runner, tb.queue.Queue(), ("error", "Trae upstream HTTP 400: bad request")

    h2._run_with_auth = fake_400
    h2._messages({"model": "DeepSeek-V4.1-Flash", "messages": [{"role": "user", "content": "hi"}]})
    assert calls == ["trae-lt-cccccc"]
    assert h2.status_code == 400


def test_run_with_auth_detects_an_eof_only_stream(monkeypatch):
    """A dead account answers 200 with no events at all.

    It must not become a successful empty assistant turn: Claude Code renders
    that as a finished turn with no content and never retries or falls back.
    """
    class StubStream:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            return _Queue([("eof", None)])

    monkeypatch.setattr(tb, "TraeStream", StubStream)
    h = _FakeHandler()
    h.verbose = False
    payload = {"model": "glm-5.3-flashx", "messages": [{"role": "user", "content": "hi"}]}
    _, _, first = tb.Handler._run_with_auth(
        h, tb.TraeAuth(pat="trae-lt-aaaaaa"), payload)
    assert first[0] == "empty"
    assert "empty event stream" in first[1]


def test_handler_retries_an_empty_stream_on_another_account():
    accs = [tb.TraeAuth(pat="trae-lt-aaaaaa"), tb.TraeAuth(pat="trae-lt-bbbbbb")]
    pool = tb.TraeAuthPool(accs)

    h = _FakeHandler()
    h.pool = pool
    h.auth = pool.primary()

    calls = []

    def fake_run_with_auth(auth, payload):
        calls.append(auth.pat)
        q = tb.queue.Queue()
        if auth.pat == "trae-lt-aaaaaa":
            runner = type("R", (), {"last_http_status": None})()
            return runner, q, ("empty", "Trae upstream returned an empty event stream")
        runner = type("R", (), {"last_http_status": None})()
        q.put(("done", {"finish_reason": "stop"}))
        q.put(("eof", None))
        return runner, q, ("output", {"response": "ok"})

    h._run_with_auth = fake_run_with_auth
    h._messages({"model": "DeepSeek-V4.1-Flash", "messages": [{"role": "user", "content": "hi"}]})

    assert calls == ["trae-lt-aaaaaa", "trae-lt-bbbbbb"]
    assert h.status_code == 200
    assert json.loads(h.wfile.data)["content"][0]["text"] == "ok"
    assert pool.status()["cooldown"] == 1


def test_handler_reports_502_when_every_account_returns_an_empty_stream():
    accs = [tb.TraeAuth(pat="trae-lt-aaaaaa"), tb.TraeAuth(pat="trae-lt-bbbbbb")]
    pool = tb.TraeAuthPool(accs)

    h = _FakeHandler()
    h.pool = pool
    h.auth = pool.primary()

    def fake_run_with_auth(auth, payload):
        runner = type("R", (), {"last_http_status": None})()
        return runner, tb.queue.Queue(), (
            "empty", "Trae upstream returned an empty event stream")

    h._run_with_auth = fake_run_with_auth
    h._messages({"model": "DeepSeek-V4.1-Flash", "messages": [{"role": "user", "content": "hi"}]})

    assert h.status_code == 502
    payload = json.loads(h.wfile.data)
    assert payload["error"]["type"] == "api_error"
    assert "empty event stream" in payload["error"]["message"]
    assert pool.status()["cooldown"] == 2
