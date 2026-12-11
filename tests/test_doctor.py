import asyncio

import doctor


def test_probe_outcomes_statuses_caching_and_no_secrets(monkeypatch):
    async def fake_probe(url, client):
        if "sourcegraph" in url:
            return False, "ConnectError: test unavailable"
        return True, "HTTP 200"

    async def fake_model():
        return {"checked": True, "ok": False, "provider": "local", "model": "retired", "error": "HTTP 404: bad model"}

    monkeypatch.setattr(doctor, "_probe", fake_probe)
    monkeypatch.setattr(doctor, "_model_probe", fake_model)
    monkeypatch.setenv("SOFA_KEY", "SO_SECRET_SHOULD_NEVER_LEAK")
    doctor._CACHE.update(ts=0, data=None)
    first = asyncio.run(doctor.preflight(force=True))
    by_id = {lane["id"]: lane for lane in first["lanes"]}
    assert by_id["registries"]["status"] == "live"
    assert by_id["code_search"]["status"] == "needs_setup"
    assert "ConnectError" in by_id["code_search"]["note"]
    assert by_id["sofa"]["status"] == "live"
    assert by_id["model"]["status"] == "needs_setup"
    assert set(first["summary"]) == {"live", "needs_setup", "off"}
    assert sum(first["summary"].values()) == len(first["lanes"])
    assert "SO_SECRET_SHOULD_NEVER_LEAK" not in repr(first)

    async def should_not_probe(url, client):
        raise AssertionError("cache missed")

    monkeypatch.setattr(doctor, "_probe", should_not_probe)
    cached = asyncio.run(doctor.preflight())
    assert cached["cached"] is True


def test_probe_skipped_is_not_reported_live(monkeypatch):
    async def fake_model():
        return {"checked": False, "ok": False, "error": "probe skipped"}

    monkeypatch.setattr(doctor, "_model_probe", fake_model)
    doctor._CACHE.update(ts=0, data=None)
    report = asyncio.run(doctor.preflight(force=True, probe_network=False))
    model = next(lane for lane in report["lanes"] if lane["id"] == "model")
    assert model["status"] == "needs_setup"
    assert all(lane["status"] == "needs_setup" for lane in report["lanes"][:len(doctor._NETWORK_LANES)])
