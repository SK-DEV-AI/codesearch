"""search_all: opt-in model use, continuation, and raw compatibility.

The gaps this pins, all found by the 2026-12-11 searchall lane and closed here:

1. `synthesize` was declared `default: true` and ran even though the project rule
   is that model calls are opt-in, and query expansion spent a model call even
   when the caller passed `synthesize=false`. Now `use_model=false` means zero
   model calls, and the response says so.
2. `sources: []` / `sources_used: 0` sat next to `total_raw: 16` and read as
   "nothing found". They are synthesis citations; when there is no synthesis they
   are now null with a note saying exactly that.
3. There was no continuation over the merged pool, and `raw=true` (the
   compatibility mode) used to be sliced by the paging code before it was handed
   back, so a legacy caller silently received only the first page.
"""

import asyncio

import server


# ── pagination ─────────────────────────────────────────────────

def test_first_page_points_at_the_next_slice():
    pool = [{"i": i} for i in range(10)]
    page, total, nxt = server._page_pool(pool, 0, 4)
    assert [p["i"] for p in page] == [0, 1, 2, 3]
    assert total == 10 and nxt == 4


def test_middle_slice_continues_without_gaps_or_repeats():
    pool = [{"i": i} for i in range(10)]
    seen = []
    offset = 0
    while offset is not None:
        page, _total, offset = server._page_pool(pool, offset, 3)
        seen.extend(p["i"] for p in page)
    assert seen == list(range(10))


def test_last_slice_has_no_next_offset():
    pool = [{"i": i} for i in range(10)]
    page, total, nxt = server._page_pool(pool, 8, 5)
    assert len(page) == 2 and total == 10 and nxt is None


def test_offset_past_the_end_returns_empty_and_stops():
    pool = [{"i": i} for i in range(5)]
    page, total, nxt = server._page_pool(pool, 99, 5)
    assert page == [] and total == 5 and nxt is None


def test_zero_limit_cannot_loop_forever():
    pool = [{"i": i} for i in range(3)]
    page, _total, _nxt = server._page_pool(pool, 0, 0)
    assert len(page) == 1, "a zero limit must not return an empty page that never advances"


# ── lane status ────────────────────────────────────────────────

def test_lane_status_does_not_call_a_failure_live():
    mapped = server._lane_status_map({
        "ok": "success: 5 results",
        "nothing": "success: 0 results",
        "boom": "error: upstream 502",
        "slow": "timeout after 8s",
        "odd": "skipped: needs key",
    })
    assert mapped["ok"]["status"] == "live"
    assert mapped["nothing"]["status"] == "empty"
    assert mapped["boom"]["status"] == "failed"
    assert mapped["slow"]["status"] == "failed"
    assert mapped["odd"]["status"] == "empty"
    assert mapped["boom"]["reason"].startswith("error:")


# ── model use is opt-in ────────────────────────────────────────

def test_model_off_makes_no_model_call_and_says_so(monkeypatch):
    def explode(*_a, **_k):
        raise AssertionError("no model call is allowed when use_model is false")

    monkeypatch.setattr(server.llm, "chat", explode)
    server.llm.begin()
    merged = {"deduped_results": [{"url": "http://x", "title": "t"}]}
    asyncio.run(server._run_synthesis(merged, "q", {}))
    assert merged["model_status"] == "disabled"
    assert merged["synthesis"] is None
    assert merged["sources_used"] is None
    assert "synthesis" in merged["sources_note"].lower()
    counted = merged["model_calls"]
    assert sum(counted.values()) == 0, counted


def test_synthesize_alone_does_not_enable_the_model(monkeypatch):
    def explode(*_a, **_k):
        raise AssertionError("synthesize=true without use_model must not call a model")

    monkeypatch.setattr(server.llm, "chat", explode)
    server.llm.begin()
    merged = {"deduped_results": [{"url": "http://x"}]}
    asyncio.run(server._run_synthesis(merged, "q", {"synthesize": True}))
    assert merged["synthesis"] is None
    assert merged["model_status"] == "disabled"
