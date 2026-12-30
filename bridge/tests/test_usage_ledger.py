"""Pin the parse and the ledger's durability rules.

The numbers below are the shape Anthropic actually sends: `message_start`
carries the input side, the closing `message_delta` carries the output side,
and neither alone is the answer.
"""

import json
import os

from usage_ledger import (
    Usage,
    UsageLedger,
    UsageTally,
    aggregate,
    classify_source,
    filter_records,
    infer_provider,
    normalize_record,
    read_ledger,
    shanghai_day,
    stats_summary,
    usage_from_obj,
)


def _start(inp=120, cache_read=9000, cache_write=0, model="DeepSeek-V4.1-Flash"):
    return (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"model":"'
        + model
        + '","usage":{"input_tokens":'
        + str(inp)
        + ',"output_tokens":1,"cache_read_input_tokens":'
        + str(cache_read)
        + ',"cache_creation_input_tokens":'
        + str(cache_write)
        + "}}}\n\n"
    ).encode()


def _delta(out=340):
    return (
        "event: message_delta\n"
        'data: {"type":"message_delta","usage":{"output_tokens":'
        + str(out)
        + "}}\n\n"
    ).encode()


def test_stream_needs_both_events():
    t = UsageTally()
    t.feed(_start())
    # message_start's output_tokens is a placeholder, not the answer
    assert t.usage.output_tokens == 1
    assert t.usage.input_tokens == 120
    t.feed(_delta())
    assert t.usage.output_tokens == 340
    # the input side survives the delta, which never repeats it
    assert t.usage.input_tokens == 120
    assert t.usage.cache_read_input_tokens == 9000
    assert t.model == "DeepSeek-V4.1-Flash"


def test_partial_event_is_not_parsed():
    """A chunk ending mid-JSON must not report a partial count."""
    t = UsageTally()
    whole = _delta(340)
    cut = whole.index(b'"output_tokens":') + 5
    t.feed(whole[:cut])
    assert t.usage.output_tokens == 0
    t.feed(whole[cut:])
    assert t.usage.output_tokens == 340


def test_events_split_across_arbitrary_boundaries():
    """Byte-at-a-time feeding gives the same total as one whole chunk."""
    payload = _start() + b"event: ping\n\n" + _delta()
    one = UsageTally()
    one.feed(payload)
    many = UsageTally()
    for i in range(len(payload)):
        many.feed(payload[i : i + 1])
    assert many.usage.output_tokens == one.usage.output_tokens == 340
    assert many.usage.input_tokens == one.usage.input_tokens == 120


def test_cumulative_delta_replaces_not_sums():
    """message_delta.usage is cumulative: three deltas of 100/200/340 is 340."""
    t = UsageTally()
    t.feed(_start())
    for n in (100, 200, 340):
        t.feed(_delta(n))
    assert t.usage.output_tokens == 340


def test_crlf_framing():
    t = UsageTally()
    t.feed(_start().replace(b"\n\n", b"\r\n\r\n"))
    t.feed(_delta().replace(b"\n\n", b"\r\n\r\n"))
    assert t.usage.output_tokens == 340


def test_non_stream_reply():
    body = json.dumps(
        {
            "model": "MiniMax-M3.1-Flash",
            "usage": {"input_tokens": 50, "output_tokens": 70},
        }
    ).encode()
    t = UsageTally()
    t.absorb_json(body)
    assert t.usage.input_tokens == 50
    assert t.usage.output_tokens == 70
    assert t.model == "MiniMax-M3.1-Flash"


def test_cache_tokens_count_as_input():
    u = Usage(input_tokens=10, output_tokens=5, cache_read_input_tokens=1000)
    # a total that leaves the cache out reads as a nearly-free session
    assert u.billed_input == 1010
    assert u.total == 1015


def test_usage_from_obj_rejects_absence_and_zeroes():
    assert usage_from_obj({}) is None
    assert usage_from_obj(None) is None
    assert usage_from_obj({"usage": {}}) is None
    assert usage_from_obj({"usage": {"input_tokens": 0, "output_tokens": 0}}) is None
    u = usage_from_obj({"usage": {"input_tokens": 3, "service_tier": "standard"}})
    assert u.input_tokens == 3
    assert u.extra["service_tier"] == "standard"


def test_unknown_usage_keys_are_kept_but_not_totalled():
    t = UsageTally()
    t.absorb_json(
        b'{"model":"m","usage":{"input_tokens":1,"output_tokens":2,"server_tool_use":{"web_search_requests":1}}}'
    )
    assert t.usage.total == 3
    assert t.usage.extra["server_tool_use"] == {"web_search_requests": 1}


def test_ledger_appends_one_line_per_request(tmp_path):
    p = tmp_path / "usage.jsonl"
    led = UsageLedger(p)
    led.record(provider="deepseek", model="a", usage=Usage(input_tokens=1, output_tokens=2))
    led.record(provider="deepseek", model="a", usage=Usage(input_tokens=3, output_tokens=4))
    lines = p.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["total"] == 3
    assert json.loads(lines[1])["total"] == 7


def test_ledger_mode_is_private(tmp_path):
    p = tmp_path / "usage.jsonl"
    UsageLedger(p).record(provider="p", model="m", usage=Usage(input_tokens=1))
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"


def test_empty_usage_is_not_written(tmp_path):
    p = tmp_path / "usage.jsonl"
    led = UsageLedger(p)
    led.record(provider="p", model="m", usage=Usage())
    led.record(provider="p", model="m", usage=None)
    assert not p.exists()


def test_unwritable_path_does_not_raise(tmp_path):
    """A full disk must not take down the proxy carrying the conversation."""
    led = UsageLedger(tmp_path / "nope" / "usage.jsonl")
    os.chmod(tmp_path, 0o500)
    try:
        led.record(provider="p", model="m", usage=Usage(input_tokens=1))
    finally:
        os.chmod(tmp_path, 0o700)


def test_corrupt_line_is_skipped(tmp_path):
    p = tmp_path / "usage.jsonl"
    p.write_text('{"ts":"2026-10-24T00:00:00+00:00","total":5}\nnot json\n\n')
    assert len(read_ledger(p)) == 1


def test_shanghai_day_buckets_utc_boundary():
    # 16:00 UTC is midnight in Shanghai (UTC+8): the date rolls over there.
    assert shanghai_day("2026-12-29T15:59:59+00:00") == "2026-12-29"
    assert shanghai_day("2026-12-29T16:00:00+00:00") == "2026-12-30"


def test_aggregate_by_day_and_model(tmp_path):
    p = tmp_path / "usage.jsonl"
    led = UsageLedger(p)
    led.record(provider="deepseek", model="a", usage=Usage(input_tokens=10, output_tokens=1))
    led.record(provider="trae", model="b", usage=Usage(input_tokens=20, output_tokens=2))
    recs = read_ledger(p)
    by_model = aggregate(recs, "model")
    assert set(by_model) == {"a", "b"}
    assert by_model["a"].total == 11
    by_provider = aggregate(recs, "provider")
    assert by_provider["trae"].total == 22
    by_day = aggregate(recs, "day")
    assert sum(b.total for b in by_day.values()) == 33


def test_usage_from_obj_reconciles_openai_shape_without_double_counting():
    """Real LiteLLM shape: cache_read populated, Anthropic input/output 0, OpenAI in extra."""
    u = usage_from_obj(
        {
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_input_tokens": 105716,
                "prompt_tokens": 106541,
                "completion_tokens": 1345,
                "prompt_tokens_details": {"cached_tokens": 105716, "text_tokens": 825},
                "completion_tokens_details": {"reasoning_tokens": 200, "text_tokens": 1145},
            }
        }
    )
    assert u is not None
    assert u.input_tokens == 825
    assert u.cache_read_input_tokens == 105716
    assert u.output_tokens == 1345
    assert u.reasoning_tokens == 200
    assert u.billed_input == 106541
    assert u.total == 107886


def test_normalize_record_recovers_historical_extra_and_provider():
    raw = {
        "ts": "2026-12-29T12:22:57+00:00",
        "provider": "",
        "model": "main",
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 0,
        "total": 1000,
        "extra": {
            "prompt_tokens": 1250,
            "completion_tokens": 400,
            "prompt_tokens_details": {"cached_tokens": 1000},
            "opencode": {"allowance": 0.0012, "tokens": {"reasoning": 150}},
        },
        "status": 200,
        "total_ms": 2000,
    }
    rec = normalize_record(raw, {"main": "group"})
    assert rec["input_tokens"] == 250
    assert rec["output_tokens"] == 400
    assert rec["reasoning_tokens"] == 150
    assert rec["total"] == 1650
    assert rec["provider"] == "opencode"  # extra.opencode beats group alias
    assert rec["allowance"] == 0.0012
    assert rec["recovered_from_extra"] is True
    assert infer_provider({"model": "main"}, {"main": "group"}) == "group"


def test_record_error_and_stats_summary(tmp_path):
    p = tmp_path / "usage.jsonl"
    led = UsageLedger(p)
    led.record(
        provider="group",
        model="main",
        usage=Usage(input_tokens=100, output_tokens=50, cache_read_input_tokens=900),
        status=200,
        total_ms=1000,
        requested_model="main",
        upstream_model="anthropic/muse-ember-1.1",
        attempted_fallbacks=1,
    )
    led.record_error(
        provider="ark",
        model="ark-deepseek-v4.1-flash",
        status=429,
        error="quota exceeded",
        total_ms=300,
    )
    recs = read_ledger(p)
    s = stats_summary(recs)
    assert s["requests"] == 2
    assert s["errors"] == 1
    assert s["fallbacks"] == 1
    assert s["total"] == 1050
    assert s["cache_hit_pct"] == 90.0
    by_up = aggregate(recs, "upstream_model")
    assert "anthropic/muse-ember-1.1" in by_up


def test_classify_source_and_filtering():
    assert classify_source({"X-CCP-Source": "ccp-ping"}) == "ccp-ping"
    assert classify_source({"User-Agent": "claude-cli/2.1.0"}) == "claude-code"
    assert classify_source({"User-Agent": "python-httpx/0.28"}) == "httpx"
    assert classify_source({"User-Agent": "curl/8.5.0"}) == "curl"
    assert classify_source({}) == "unknown"
    # Hermes: OpenAI SDK on chat_completions, or its own Anthropic UA.
    oa = {"User-Agent": "OpenAI/Python 1.99.1"}
    assert classify_source(oa, endpoint="/v1/chat/completions") == "hermes"
    assert classify_source(oa, endpoint="/v1/messages") == "openai-sdk"
    assert classify_source({"User-Agent": "HermesAgent/0.9.0"}) == "hermes"


def test_legacy_rows_without_source_are_inferred_not_unknown():
    openai_row = {"model": "main", "extra": {"prompt_tokens": 10, "completion_tokens": 2}}
    anth_row = {"model": "main", "input_tokens": 5, "output_tokens": 1}
    assert normalize_record(openai_row, {})["source"] == "hermes:inferred"
    assert normalize_record(anth_row, {})["source"] == "legacy:untracked"
    assert normalize_record({**anth_row, "source": "curl"}, {})["source"] == "curl"

    recs = [
        {"source": "ccp-ping", "endpoint": "/v1/messages", "input_tokens": 10, "output_tokens": 5},
        {"source": "claude-code", "endpoint": "/v1/messages", "input_tokens": 100, "output_tokens": 50},
    ]
    assert len(filter_records(recs, exclude_probes=True)) == 1
    assert filter_records(recs, source="claude")[0]["source"] == "claude-code"
    assert set(aggregate(recs, "source")) == {"ccp-ping", "claude-code"}
    assert set(aggregate(recs, "endpoint")) == {"/v1/messages"}
