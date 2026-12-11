"""Truthful, cached capability preflight for CodeSearch."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx

_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_TTL = 600.0

_NETWORK_LANES = [
    ("stackexchange", "Stack Exchange Q&A", "https://api.stackexchange.com/2.3/info?site=stackoverflow"),
    ("hackernews", "Hacker News discussion", "https://hn.algolia.com/api/v1/search?query=rust&hitsPerPage=1"),
    ("papers", "Academic papers (Semantic Scholar, arXiv, OpenAlex, CORE)", "https://api.semanticscholar.org/graph/v1/paper/search?query=rust&limit=1"),
    ("documentation", "Documentation (ReadTheDocs, DevDocs, llms.txt, Context7)", "https://devdocs.io/docs.json"),
    ("registries", "Package registries (npm, PyPI, crates.io)", "https://registry.npmjs.org/express"),
    ("code_search", "Public code search and package source browsing", "https://sourcegraph.com/.api/graphql"),
    ("searchcode", "Per-repository SearchCode intelligence", "https://searchcode.com/api/v1/code_search/"),
    ("vulnerabilities", "Vulnerability data (Sonatype + OSV/GHSA/NVD/KEV)", "https://api.osv.dev/v1/query"),
    ("enrichment", "Result enrichment and reranking", "https://api.github.com"),
]

_SEARCH_ALL_LANES = [
    ("github_search", "search_all authenticated GitHub code", "github", "GITHUB_TOKEN or GH_TOKEN"),
    ("deepwiki", "search_all repo architecture Q&A", "owner and repo inputs; network probe not included", "Pass both owner and repo to search_all."),
    ("codewiki", "search_all repository discovery", "outbound HTTPS", "No setup required."),
    ("so_qna", "search_all Stack Exchange Q&A", "outbound HTTPS; optional SE_API_KEY", "Optional SE_API_KEY for higher quota."),
    ("sofa_search", "search_all Stack Overflow for Agents", "SOFA_KEY", "Export SOFA_KEY=<key>."),
    ("hn_search", "search_all Hacker News", "outbound HTTPS", "No setup required."),
    ("libraries_search", "search_all Libraries.io", "LI_KEY", "Export LI_KEY=<key>."),
    ("npm_search", "search_all npm registry", "outbound HTTPS", "No setup required."),
    ("crates_search", "search_all crates.io", "outbound HTTPS", "No setup required."),
    ("devdocs_search", "search_all DevDocs", "outbound HTTPS", "No setup required."),
    ("sourcegraph_search", "search_all Sourcegraph public code", "outbound HTTPS", "No setup required."),
    ("semantic_scholar", "search_all Semantic Scholar papers", "outbound HTTPS; optional S2_API_KEY", "Optional S2_API_KEY for higher quota."),
    ("openalex", "search_all OpenAlex papers", "outbound HTTPS; optional OPENALEX_API_KEY", "Optional OPENALEX_API_KEY for higher quota."),
    ("core_search", "search_all CORE papers", "CORE_API_KEY", "Export CORE_API_KEY=<key>."),
    ("tavily_search", "search_all Tavily search", "TAVILY_KEY or TAVILY_KEYS", "Export TAVILY_KEY=<key>."),
    ("context7_resolve", "search_all Context7 library resolution", "library input; optional CONTEXT7_API_KEY", "Pass library=...; optional CONTEXT7_API_KEY."),
]


def _has(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def _safe_model_name(model: Any) -> str:
    value = str(model or "")
    for key in ("DISTILL_API_KEY", "GROQ_API_KEYS", "SOFA_KEY", "LI_KEY", "OSS_TOKEN",
                "CONTEXT7_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "TAVILY_KEY", "TAVILY_KEYS",
                "NV_KEY", "CORE_API_KEY", "SE_API_KEY"):
        secret = os.environ.get(key, "")
        if secret:
            for item in secret.split(","):
                if item.strip():
                    value = value.replace(item.strip(), "[redacted]")
    return value[:120]


async def _probe(url: str, client: Any) -> tuple[bool, str]:
    try:
        response = await client.get(url, timeout=4.0)
        # Any HTTP response proves connectivity; endpoint method/auth are not
        # implied by a health GET and are described in the lane note.
        # HTTP response means the service is reachable; 4xx can be expected
        # for a root path or unauthenticated health GET (not a lane outage).
        return True, f"HTTP {response.status_code} (endpoint reachable; query/auth not tested)"
    except Exception as exc:  # a single unreachable endpoint must not abort doctor
        return False, type(exc).__name__


async def _model_probe() -> dict[str, Any]:
    import llm

    endpoints = llm.endpoints()
    if not endpoints:
        return {"checked": False, "ok": False, "error": "no model endpoint configured"}
    endpoint = endpoints[0]
    try:
        text, _finish, _error, _attempts = await llm.chat(
            [{"role": "user", "content": "Reply with the single word ok."}],
            # 20 s, not 5: a reasoning model on the free lane routinely needs
            # 2-3 s warm and longer cold, and a short timeout turned a healthy
            # lane into an intermittent "needs_setup". attempts=1 because a
            # health probe should fail fast and say so, not retry quietly.
            max_tokens=128, attempts=1, timeout=20, kind="doctor", temperature=0.0)
        # `llm.chat` returns upstream failures in `_error` rather than raising, so
        # an empty result with a 403 "model retired" must say THAT, not the
        # generic "completion returned no text".
        reason = "" if text else (str(_error or "").strip()
                                   or "completion returned no text")
        return {"checked": True, "ok": bool(text), "configured": True, "provider": str(llm.last_provider() or endpoint.get("provider", ""))[:40],
                "model": _safe_model_name(llm.last_model() or endpoint.get("model", "")), "error": reason}
    except Exception as exc:
        return {"checked": True, "ok": False, "configured": True, "provider": str(endpoint.get("provider", ""))[:40],
                "model": _safe_model_name(endpoint.get("model", "")), "error": type(exc).__name__}


def _lane(id: str, name: str, live: bool | None, requires: str, setup: str, note: str) -> dict[str, Any]:
    status = "live" if live is True else "needs_setup" if live is None else "off"
    return {"id": id, "name": name, "status": status, "requires": requires,
            "how_to_enable": setup, "note": note}


async def preflight(*, force: bool = False, probe_network: bool = True) -> dict[str, Any]:
    now = time.monotonic()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _TTL:
        result = dict(_CACHE["data"])
        result["cached"] = True
        return result

    lanes: list[dict[str, Any]] = []
    # Network results are cached per doctor call. Partial endpoint failures remain
    # attached to their lane rather than making the whole report fail.
    network: dict[str, tuple[bool, str]] = {}
    if probe_network:
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                outcomes = await asyncio.gather(*(_probe(url, client) for _, _, url in _NETWORK_LANES), return_exceptions=True)
            for (ident, _name, _url), outcome in zip(_NETWORK_LANES, outcomes):
                network[ident] = outcome if isinstance(outcome, tuple) else (False, f"probe failed: {type(outcome).__name__}")
        except Exception as exc:
            network = {ident: (False, f"probe failed: {type(exc).__name__}") for ident, _, _ in _NETWORK_LANES}

    for ident, name, _url in _NETWORK_LANES:
        if ident == "papers":
            requires = "outbound HTTPS; optional S2_API_KEY or CORE_API_KEY raises service limits"
            setup = "Optional: set S2_API_KEY and/or CORE_API_KEY; keyless providers remain available."
        elif ident == "documentation":
            requires = "outbound HTTPS; optional CONTEXT7_API_KEY for Context7"
            setup = "Optional: export CONTEXT7_API_KEY=<key> to enable authenticated Context7 access."
        elif ident == "stackexchange":
            requires = "outbound HTTPS; optional SE_API_KEY"
            setup = "Optional: export SE_API_KEY=<key> for higher Stack Exchange quota."
        elif ident == "registries":
            requires, setup = "outbound HTTPS", "No setup needed; check network/DNS if unreachable."
        elif ident == "vulnerabilities":
            requires = "outbound HTTPS; optional OSS_TOKEN for Sonatype; OSV fallback is keyless"
            setup = "Optional: export OSS_TOKEN=<token> for Sonatype; keyless OSV remains available."
        elif ident == "enrichment":
            requires = "outbound HTTPS; optional GITHUB_TOKEN, GITHITS_API_TOKEN, NV_KEY"
            setup = "Optional: set GITHUB_TOKEN / GITHITS_API_TOKEN / NV_KEY for higher limits or embeddings."
        else:
            requires = "outbound HTTPS; no key required for basic access"
            setup = "No setup needed; check network/proxy/DNS if unreachable."
        outcome = network.get(ident)
        if outcome:
            ok, detail = outcome
            lanes.append(_lane(ident, name, ok if ok else None, requires, setup,
                               detail if ok else f"Probe failed: {detail}"))
        else:
            lanes.append(_lane(ident, name, None, requires, setup, "Network probe skipped; configured capability not verified."))

    keys = {
        "github": _has("GITHUB_TOKEN") or _has("GH_TOKEN"),
        "sofa": _has("SOFA_KEY"), "libraries": _has("LI_KEY"),
        "context7": _has("CONTEXT7_API_KEY"), "sonatype": _has("OSS_TOKEN"),
        "tavily": _has("TAVILY_KEY") or _has("TAVILY_KEYS"),
        "groq": _has("GROQ_API_KEYS"), "s2": _has("S2_API_KEY"),
        "core": _has("CORE_API_KEY"), "nvidia": _has("NV_KEY"),
        "openalex": _has("OPENALEX_API_KEY"), "githits": _has("GITHITS_API_TOKEN"),
    }
    lanes.extend([
        _lane("sofa", "Stack Overflow for Agents (SOFA)", keys["sofa"], "SOFA_KEY", "Export SOFA_KEY=<key>.", "Configured" if keys["sofa"] else "Optional lane; Stack Exchange Q&A remains available."),
        _lane("libraries_io", "Libraries.io dependency metadata", keys["libraries"], "LI_KEY", "Export LI_KEY=<key>.", "Configured" if keys["libraries"] else "Optional; registry/package queries remain available."),
        _lane("github", "Authenticated GitHub enrichment/search", keys["github"], "GITHUB_TOKEN or GH_TOKEN", "Export GITHUB_TOKEN=<token>.", "Token presence only; token value is never returned." if keys["github"] else "Optional; keyless public code lanes remain available."),
        _lane("githits", "Githits API-backed public code search", keys["githits"], "GITHITS_API_TOKEN", "Export GITHITS_API_TOKEN=<token>.", "Configured by presence only; token value withheld." if keys["githits"] else "Optional; keyless Sourcegraph remains available."),
        _lane("openalex_key", "OpenAlex API quota", keys["openalex"], "OPENALEX_API_KEY", "Export OPENALEX_API_KEY=<key>.", "Configured by presence only; key value withheld." if keys["openalex"] else "Optional; keyless OpenAlex remains available."),
        _lane("nvidia_embedding", "NVIDIA embedding lane", keys["nvidia"], "NV_KEY", "Export NV_KEY=<key>.", "Configured by presence only; key value withheld." if keys["nvidia"] else "Optional; lexical ranking remains available."),
        _lane("tavily", "Tavily search lane", keys["tavily"] if keys["tavily"] else False, "TAVILY_KEY or TAVILY_KEYS", "Export TAVILY_KEY=<key>.", "Optional lane." if not keys["tavily"] else "Configured; key value is never returned."),
        _lane("model", "In-tool model completion for search_all synthesis", None, "A configured local/proxy/Groq endpoint (DISTILL_API_KEY, local Jcode gateway, or GROQ_API_KEYS)", "Configure a working OpenAI-compatible endpoint or GROQ_API_KEYS.", "Probe skipped offline."),
    ])
    lanes.append(_lane("reranker", "Optional local cross-encoder reranking", None,
                       "Optional RERANKER_WORKER and model files",
                       "Install/configure the optional local reranker worker.",
                       "Not independently probed by doctor; search falls back to blended ranking if unavailable."))

    # Per search_all lane availability makes absent optional sources explicit,
    # while requirements distinguish runtime inputs from API-key setup.
    live_keyless = {
        "deepwiki": None,
        "codewiki": network.get("enrichment", (None, ""))[0] if probe_network else None,
        "so_qna": network.get("stackexchange", (None, ""))[0] if probe_network else None,
        "hn_search": network.get("hackernews", (None, ""))[0] if probe_network else None,
        "npm_search": network.get("registries", (None, ""))[0] if probe_network else None,
        "crates_search": network.get("registries", (None, ""))[0] if probe_network else None,
        "devdocs_search": network.get("documentation", (None, ""))[0] if probe_network else None,
        "sourcegraph_search": network.get("code_search", (None, ""))[0] if probe_network else None,
        "semantic_scholar": network.get("papers", (None, ""))[0] if probe_network else None,
        "openalex": network.get("papers", (None, ""))[0] if probe_network else None,
        "context7_resolve": network.get("documentation", (None, ""))[0] if probe_network else None,
    }
    for ident, name, requirement, setup in _SEARCH_ALL_LANES:
        if ident == "github_search":
            live = keys["github"]
        elif ident == "sofa_search":
            live = keys["sofa"]
        elif ident == "libraries_search":
            live = keys["libraries"]
        elif ident == "core_search":
            live = keys["core"]
        elif ident == "tavily_search":
            live = keys["tavily"]
        else:
            live = live_keyless.get(ident, False)
        if ident in ("github_search", "sofa_search", "libraries_search", "core_search", "tavily_search"):
            note = "Enabled; only credential presence is checked." if live else "Optional keyed lane is not configured; other search_all lanes still run."
        elif ident == "deepwiki":
            note = "Runs only when owner and repo inputs are provided; it is not a default fan-out lane."
        elif live is None:
            note = "Network probe skipped; lane not verified."
        else:
            note = "Endpoint reachable; query-specific results are not tested." if live else "Required upstream endpoint did not verify."
        lanes.append(_lane(ident, name, live if live is not None else None, requirement, setup, note))

    try:
        model = await _model_probe() if probe_network else {"checked": False, "ok": False, "error": "probe skipped"}
    except Exception as exc:
        model = {"checked": True, "ok": False, "error": type(exc).__name__}
    # By id, not by position: the search_all lanes are appended AFTER the model
    # lane, so `lanes[-1]` used to write the model verdict onto whichever lane
    # happened to be last (context7_resolve) and leave the model lane saying
    # "probe skipped". A mislabelled lane is worse than a missing one.
    model_lane = next(l for l in lanes if l["id"] == "model")
    # Two states, not three: the in-tool lane is either answering or it needs
    # work. It has no "deliberately disabled" mode, so reporting `off` for a
    # retired name or a spent quota would tell a caller to stop asking when the
    # real instruction is "fix this".
    model_lane["status"] = "live" if model["ok"] else "needs_setup"
    model_lane["note"] = (f"Completion succeeded via {model.get('provider')} / {_safe_model_name(model.get('model'))}." if model["ok"] else f"Completion did not verify ({model.get('error', 'probe skipped')}); credentials and response bodies are withheld.")

    summary = {status: sum(l["status"] == status for l in lanes) for status in ("live", "needs_setup", "off")}
    result = {"summary": summary, "lanes": lanes, "keys_present": [name for name, present in keys.items() if present],
              "model_probe": {k: (_safe_model_name(v) if k == "model" else v)
                              for k, v in model.items() if k != "api_key"}, "cached": False}
    _CACHE.update(ts=time.monotonic(), data=result)
    return result
