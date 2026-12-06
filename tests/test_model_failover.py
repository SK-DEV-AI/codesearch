"""The codesearch model lane must survive a retired model name.

`_DEFAULT_MODEL` used to be `reflection/beam:free`, a name the gateway retired
(403 "The free Beam 1.0 tier has ended"). Nothing here noticed, because a 403 is
not a 429 and the fallback chain only walked GATEWAYS. These tests pin the free
failover list and the per-name rotation, with no network calls.
"""

import asyncio

import llm


def test_every_failover_name_is_free():
    for name in llm._FAILOVER:
        assert name.endswith(":free"), name


def test_default_model_is_the_head_of_the_list():
    assert llm._DEFAULT_MODEL == llm._FAILOVER[0]
    assert llm._DEFAULT_MODEL.endswith(":free")


def test_pinned_model_wins_and_the_rest_follow(monkeypatch):
    monkeypatch.setenv("DISTILL_MODEL", "vendor/pinned:free")
    monkeypatch.setenv("DISTILL_MODEL_FALLBACKS", "vendor/second:free")
    names = llm.models()
    assert names[:2] == ["vendor/pinned:free", "vendor/second:free"]
    assert llm._FAILOVER[0] in names
    assert len(names) == len(set(names))


def test_model_unavailable_only_fires_on_the_name():
    assert llm.model_unavailable(403, "The free Beam 1.0 tier has ended.")
    assert llm.model_unavailable(404, "nope")
    assert llm.model_unavailable(400, '{"error":"model not found"}')
    assert not llm.model_unavailable(400, "invalid temperature")
    assert not llm.model_unavailable(429, "slow down")
    assert not llm.model_unavailable(500, "boom")


class _Resp:
    def __init__(self, status, text, payload=None):
        self.status_code = status
        self.text = text
        self._payload = payload or {}

    def json(self):
        return self._payload


class _Client:
    def __init__(self, responses):
        self.responses = list(responses)
        self.models = []

    async def post(self, url, headers=None, json=None, timeout=None):
        self.models.append(json["model"])
        return self.responses.pop(0)


def test_a_retired_name_rotates_to_the_next(monkeypatch):
    client = _Client([
        _Resp(403, "The free Beam 1.0 tier has ended."),
        _Resp(200, "", {"choices": [{"message": {"content": "answer"},
                                     "finish_reason": "stop"}]}),
    ])
    ep = {"provider": "local", "base_url": "http://x/v1",
          "model": "reflection/beam:free",
          "models": ["reflection/beam:free", "reflection/beam-contributor:free"],
          "api_key": "k", "rotate": False}
    text, _finish, err, _att = asyncio.run(
        llm._one(ep, [{"role": "user", "content": "hi"}], max_tokens=64,
                 attempts=2, timeout=5, temperature=0, client=client))
    assert text == "answer" and not err
    assert client.models == ["reflection/beam:free",
                             "reflection/beam-contributor:free"]


def test_the_proxy_name_is_not_the_dead_one():
    # `beam-free` no longer exists on the proxy (HTTP 400, protocol mismatch).
    assert llm._PROXY_MODEL != "beam-free"
    assert llm._PROXY_MODEL in llm._PROXY_MODELS
