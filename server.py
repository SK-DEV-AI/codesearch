from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from typing import Any

logger = logging.getLogger("codesearch")

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from config import GH_TOKEN, SOFA_KEY, LI_KEY, close_http_client, get_http_client, api_error
import llm
import doctor
from embed import _embed, _dedup_rank, _hybrid_rank
from code_expand import expand_code_query
from context7 import context7_resolve, search_llms_txt, context7_add_repo
from github_api import search_github
from deepwiki import deepwiki_fetch, deepwiki_ask
from codewiki import codewiki_fetch_repo, codewiki_search_repos, codewiki_ask_repo
from pkgseer import (
    search as pkgseer_search,
    code_files as pkgseer_code_files,
    code_read as pkgseer_code_read,
    code_grep as pkgseer_code_grep,
    pkg_deps as pkgseer_pkg_deps,
    jsdelivr_list_files,
    jsdelivr_read_file,
)
from analyze import analyze_repo
from searchcode import (
    analyze as searchcode_analyze,
    search as searchcode_search,
    file_tree as searchcode_file_tree,
    get_file as searchcode_get_file,
    findings as searchcode_findings,
)
from stack_exchange import (search_so, so_similar, so_tags_info, so_tags_wikis,
    get_questions_by_ids, search_users, search_tags, get_question_comments,
    get_answers_by_ids, get_questions_by_sort, get_users_by_ids)
from sofa import search_sofa
from hackernews import search_hn, hn_get_item, hn_firebase_stories, hn_get_user
from libraries_io import (search_libraries_io, libraries_io_search, get_versions,
    get_dependencies, get_dependents, get_github_repo, get_github_dependencies,
    li_list_platforms, li_list_licenses, li_keyword_projects)
from oss_index import (scan_vulnerabilities, get_vulnerability_detail, get_component_latest_version,
                       analyze_license)
from ghsa import ghsa_search as _ghsa_search
from nvd import attach_nvd as _attach_nvd
from grep_mcp import grep_mcp_search
from sourcegraph import search_sourcegraph
from scorecard import scorecard_score
from readthedocs import (search_readthedocs, readthedocs_project_info, readthedocs_versions,
    readthedocs_translations, readthedocs_subprojects, readthedocs_builds)
from registries import (search_package, npm_search, crates_search, get_npm_versions,
    get_npm_time, get_crates_versions,
    get_pypi_version, get_pypi_versions,
    npm_get_version, crates_get_version, crates_get_readme, crates_get_summary)
from devdocs import (devdocs_list_docs, devdocs_fetch, devdocs_fetch_content,
    devdocs_search, devdocs_meta, devdocs_toc)
from semantic_scholar import (search_papers, get_paper_details,
    get_papers_batch, get_paper_citations, get_paper_references,
    get_paper_recommendations, search_authors, get_author_papers,
    autocomplete_papers, s2_author_by_id, s2_bulk_search,
    s2_recommendations_with_negatives)
from core_api import search_core_works, CORE_API_AVAILABLE
from depsdev import get_resolved_dependencies, get_package_info as get_depsdev_package_info, get_advisory, query_by_hash
from reranker import rerank as _rerank, killswitch_active
from tavily_search import tavily_search
from enrich import enrich_results
from pkg_utils import (get_pkg_changelog, get_pkg_upgrade_review,
    list_package_files, read_package_file, resolve_package)
from openalex import search_openalex, search_openalex_authors, search_openalex_topics, search_openalex_institutions, search_openalex_sources

INSTRUCTIONS = """# CodeSearch MCP

Public-data code/package/docs/paper search server. Searches the public internet
(packages, docs, papers, public repos). NOT a local repo indexer — for your own
working tree use ripgrep/ast-grep/serena MCPs instead.

## When to use what

- **search_all** (flagship): broad multi-source discovery (up to 18 lanes, depending
  on which optional keys/inputs are configured) with embedding
  dedup + hybrid rank + rerank + optional synthesis. Start here for open-ended
  questions.
- **analyze**: deep single-repo understanding.
- GitHub data: search_all includes a github code lane; for issue/PR/repo queries
  prefer the authenticated `gh` CLI (`gh issue view`, `gh pr view --diff`,
  `gh search code/repos/issues`). gh also does mutations.
- **searchcode**: per-repo code quality analysis. **code_search/code_files/code_read**
  for per-package source browsing (PkgSeer) + global public-code search (Sourcegraph,
  keyless).
- **docs**: API/library docs (ReadTheDocs -> DevDocs -> llms.txt -> Context7, Context7
  last to stretch its 1000/mo quota). **wiki**: repo architecture Q&A.
- **papers**: academic research (Semantic Scholar -> arXiv -> OpenAlex -> CORE).
  **so_search**: community Q&A. **hn**: tech discussion.
- **pkg**: composite package info (Libraries.io + Sonatype/OSV vulns + Scorecard).
  **search_package**: fast single-registry lookups. **search_libraries**: dependency
  metadata. **vulns**: vulnerability scanning (Sonatype Guide + keyless OSV.dev
  fallback; GHSA enrichment; CISA KEV). **enrich**: fetch+rerank results you have.
- **ping**: connectivity check.

Tool list (17): ping, wiki, search_all, search_package, so_search, hn,
search_libraries, vulns, docs, papers, searchcode, code_search, code_files,
code_read, pkg, enrich, analyze.

## Model path (synthesis)

Free-first: local reflection/beam:free route is tried first, Groq (openai/gpt-oss-120b)
is the fallback. Synthesis works without GROQ_API_KEYS via the local route; with no
endpoint configured it is skipped and raw results are returned. `model_calls` in the
response reports what ran. Set synthesize=false for raw results only.

## Pipeline (search_all)

search_all -> multi-source -> dedup -> hybrid rank -> reranker -> synthesis (free-first).

## Params

- `language`: always pass known languages
- `tags`: SO queries — scope to ecosystem (python, react, rust)
- `owner`/`repo`: GitHub-specific queries
- `accepted=true`: so_search for resolved/verified answers
- `fields_of_study`: papers domain filter (Computer Science, Physics, etc.)
- `min_points`/`min_comments`: HN quality floor
- `synthesize=true`: get a summarized answer (free-first; no-op only when no endpoint
  is configured). default on for search_all; off for searchcode/code tools.
"""
# Query->tag/platform/domain detection helpers for search_all precision
_SE_TAGS = re.compile(r"(?i)\b(react|typescript|javascript|python|rust|golang?|docker|kubernetes|postgresql|mysql|sql|aws|git|node\.?js|angular|vue|django|flask|fastapi|spring|jvm|scala|kotlin|swift|ruby|rails|php|laravel|lua|c\+\+|csharp|dotnet|unity|unreal|tensorflow|pytorch|jax|linux|bash|shell|nix|nixos|ansible|terraform|graphql|rest|grpc|websocket|redis|mongodb|sqlite|svelte|next\.?js|nuxt|deno|bun)\b")
_LI_PLATFORM = re.compile(r"(?i)\b(python|javascript|typescript|rust|golang?|java|ruby|php|swift|kotlin|lua|c\+\+|csharp|dart|elixir|haskell|scala|perl|r)\b")
_LI_PLATFORM_MAP = {"python":"pypi","javascript":"npm","typescript":"npm","rust":"cargo","golang":"go","java":"maven","ruby":"rubygems","php":"packagist","swift":"swift","kotlin":"maven","csharp":"nuget","dart":"pub","elixir":"hex","haskell":"hackage","scala":"maven","perl":"cpan"}
_SEARCH_ALL_POOL_CACHE: dict[tuple, tuple[float, list, dict]] = {}
_SEARCH_ALL_POOL_TTL = 120


def safe_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def safe_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ───────────────────── structured results ─────────────────────
# `structuredContent` is ADDITIVE: the text block is the same bytes it always
# was, so a client that only reads text is unaffected. A successful call
# mirrors its own text payload exactly (the text is parsed back, so the two
# can never drift); a failed call always carries one uniform
# {success, error, fix, detail} envelope so a model does not have to parse
# prose to learn that nothing worked.
#
# `outputSchema` is declared ONLY where the shape is enforced for every
# success path AND the error envelope: a strict client validates error results
# against the same schema, so a success-only schema would reject a real error.
#
# Tools that deliberately get no schema: `doctor` (its success payload has no
# `success` discriminator, and adding one would change the text block),
# `search_all` (per-lane arrays change per release), and every other tool with
# several unrelated success shapes. They still return structured content.

_ERROR_OUTPUT_PROPERTIES = {
    "success": {"type": "boolean"},
    "error": {"type": "string"},
    "fix": {"type": "string"},
    "detail": {"type": "object"},
}

_PING_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "all_reachable": {"type": "boolean"},
        "connectivity": {"type": "object"},
        **_ERROR_OUTPUT_PROPERTIES,
    },
    "required": ["success"],
    "additionalProperties": True,
}

_SEARCH_PACKAGE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "name": {"type": "string"},
        "version": {"type": "string"},
        "versions": {"type": "array"},
        "total": {"type": "integer"},
        "dist_tags": {"type": "object"},
        "time": {"type": "object"},
        "cached": {"type": "boolean"},
        "results": {},
        "data": {},
        "owners": {"type": "array"},
        "nodes": {"type": "array"},
        "edges": {"type": "array"},
        "total_dependencies": {"type": "integer"},
        **_ERROR_OUTPUT_PROPERTIES,
    },
    "required": ["success"],
    "additionalProperties": True,
}

_VULNS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "cached": {"type": "boolean"},
        "reports": {"type": "array"},
        "vulnerability": {"type": "object"},
        "result": {"type": "object"},
        "results": {"type": "array"},
        **_ERROR_OUTPUT_PROPERTIES,
    },
    "required": ["success"],
    "additionalProperties": True,
}


def _error_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """One error shape for every failure, whatever the tool's own payload was.

    `detail` keeps the original payload so a structured reader loses nothing.
    """
    fix = payload.get("fix") or payload.get("hint") or ""
    if isinstance(fix, (list, tuple)):
        fix = "; ".join(str(item) for item in fix)
    error = payload.get("error") or payload.get("message") or "tool call failed"
    return {"success": False, "error": str(error), "fix": str(fix),
            "detail": payload}


def _result(data: Any, *, is_error: bool) -> CallToolResult:
    """Build a CallToolResult whose structured content can never disagree with
    its text block: structured content is the parsed text payload itself."""
    text = json.dumps(data, default=str)
    structured = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        structured = _error_envelope(parsed) if is_error else parsed
    return CallToolResult(content=[TextContent(type="text", text=text)],
                          structured_content=structured, is_error=is_error)


async def handle_list_tools(ctx, params) -> ListToolsResult:
    return ListToolsResult(tools=[
        Tool(
            name="ping",
            description="Lightweight connectivity check — verifies internet and key API endpoints are reachable. Returns success=true only if at least one target is reachable (all_reachable reports whether every target was reachable). Use before expensive calls when connectivity is uncertain. No params needed. e.g. ping()",
            input_schema={
                "type": "object",
                "properties": {},
            },
            output_schema=_PING_OUTPUT_SCHEMA,
        ),
        Tool(
            name="doctor",
            description="Report which CodeSearch capability lanes are live, need setup, or are unavailable. Network and in-tool model probes are cached for about 10 minutes; keys are reported by name only, never value.",
            input_schema={"type": "object", "properties": {"refresh": {"type": "boolean", "default": False, "description": "Force fresh probes instead of using the 10-minute cache."}}},
        ),
        Tool(
            name="wiki",
            description="Repo architecture and wiki via DeepWiki + CodeWiki. For single-repo queries use owner+repo; for multi-repo questions pass repos (array of owner/repo strings, max 10). e.g. wiki(owner='torvalds', repo='linux', question='How does the scheduler work?')",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "fetch", "ask", "architecture"]},
                    "owner": {"type": "string"},
                    "repo": {"type": "string"},
                    "repos": {"type": "array", "items": {"type": "string"}, "description": "Array of owner/repo strings for multi-repo queries (DeepWiki ask supports up to 10)"},
                    "question": {"type": "string"},
                    "wiki_name": {"type": "string"},
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "default": 5},
                    "offset": {"type": "integer", "default": 0},
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="search_all",
            description="Unified search across 14+ sources with embedding dedup and reranking. Use for broad multi-source discovery; for surgical single-source work call so_search/hn/papers/code_search directly. e.g. search_all(query='rust async runtime', language='rust')",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "library": {"type": "string"},
                    "version": {"type": "string"},
                    "owner": {"type": "string"},
                    "repo": {"type": "string"},
                    "language": {"type": "string"},
                    "count": {"type": "integer", "default": 5, "description": "Results per source (max 50). Default 5 keeps payload under budget; raise explicitly for depth."},
                    "fields_of_study": {"type": "string", "description": "S2 papers domain filter (default: all fields)"},
                    "so_sort": {"type": "string", "default": "votes", "description": "Stack Exchange sort: votes/activity/creation/relevance"},
                    "fromdate": {"type": "string", "description": "Stack Exchange results older than ISO date"},
                    "todate": {"type": "string", "description": "Stack Exchange results newer than ISO date"},
                    "synthesize": {"type": "boolean", "default": True, "description": "Request synthesis only when use_model=true; otherwise ignored."},
                    "use_model": {"type": "boolean", "default": False, "description": "Opt in to model query expansion and synthesis. Off by default; reports zero model calls."},
                    "raw": {"type": "boolean", "default": False, "description": "Compatibility mode: return the existing exhaustive lane arrays and fields."},
                    "offset": {"type": "integer", "default": 0, "minimum": 0, "description": "Starting index in the cached, deduplicated ranked pool."},
                    "limit": {"type": "integer", "description": "Page size in the deduplicated ranked pool; defaults to today's result count (count*2, max 50)."},
                    "compact": {"type": "boolean", "default": False, "description": "Compact payload mode. The merged pool is cached briefly per process for continuation calls."},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="search_package",
            description="Raw single-registry package queries (npm/PyPI/crates + deps.dev). Use for fast version/dependency lookups on ONE registry. For composite intelligence (Libraries.io + Sonatype/OSV vulns + Scorecard), use `pkg` instead.",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "registry": {"type": "string", "default": "auto"},
                    "action": {"type": "string", "enum": ["npm_versions","pypi_versions","crates_versions","npm_dist_tags","npm_get_version","pypi_get_version","crates_get_version","crates_get_readme","crates_summary","depsdev_dependencies","depsdev_info","depsdev_advisory","depsdev_query","npm_time","crates_downloads","crates_reverse_deps","crates_owners","crates_categories","crates_keywords","npm_search","crates_search"], "description": "REQUIRED: which query to run. list versions: npm_versions|pypi_versions|crates_versions; one version: npm_get_version|pypi_get_version|crates_get_version (version='latest' OK); npm_dist_tags; crates_get_readme|crates_summary; depsdev_dependencies|depsdev_info|depsdev_advisory|depsdev_query. Omitting it used to fall through to a generic search across every configured registry, which is not what this tool promises. Full metadata: use pkg."},
                    "version": {"type": "string", "description": "Package version (required for version-specific queries; 'latest' resolves to newest)"},
                    "advisory_id": {"type": "string", "description": "OSV advisory ID for depsdev_advisory"},
                    "hash_type": {"type": "string", "description": "Hash type for depsdev_query: SHA1, SHA256, etc"},
                    "hash_value": {"type": "string", "description": "Base64-encoded hash value for depsdev_query"},
                },
                "required": ["name", "action"],
            },
            output_schema=_SEARCH_PACKAGE_OUTPUT_SCHEMA,
        ),
        Tool(
            name="so_search",
            description="Stack Overflow: Stack Exchange API (free, 300 req/day, resolved/accepted answers with score/tags) or SOFA (Stack Overflow for Agents, beta, agent-contributed content with trust scores, requires SOFA_KEY env). Use stackexchange for authoritative resolved answers, sofa for fresher agent-contributed content. e.g. so_search(query='python async', tags='python', accepted=true)",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["stackexchange", "sofa", "questions_by_ids", "search_users", "search_tags", "question_comments", "questions", "answers", "users"], "default": "stackexchange", "description": "stackexchange=official API (free, 300 req/day, resolved answers, score/tags/views/activity). sofa=Stack Overflow for Agents (beta, agent-contributed, trust scores, needs SOFA_KEY). questions_by_ids/search_users/search_tags/question_comments/questions/answers/users are Stack Exchange sub-actions"},
                    "query": {"type": "string"},
                    "count": {"type": "integer", "default": 5},
                    "tags": {"type": "string"},
                    "accepted": {"type": "boolean"},
                    "closed": {"type": "boolean"},
                    "sort": {"type": "string", "default": "relevance"},
                    "type": {"type": "string", "default": "search", "enum": ["search", "excerpts", "faq", "answers", "similar", "tags_info", "tags_wikis"]},
                    "site": {"type": "string", "default": "stackoverflow"},
                    "question_id": {"type": "integer"},
                    "ids": {"type": "string", "description": "Comma-separated IDs for questions_by_ids / answers_by_ids / users_by_ids"},
                    "page": {"type": "integer", "default": 1, "description": "Page number for pagination"},
                    "fromdate": {"type": "string", "description": "Unix timestamp or date string for earliest creation date"},
                    "todate": {"type": "string", "description": "Unix timestamp or date string for latest creation date"},
                    "views": {"type": "integer", "default": 0, "description": "Minimum view count"},
                    "answers": {"type": "integer", "default": 0, "description": "Minimum answer count"},
                    "content_type": {"type": "string", "default": "question", "description": "SOFA only: question|til|blueprint|playbook"},
                    "post_id": {"type": "string", "description": "SOFA only: get post by ID instead of searching"},
                    "steering": {"type": "string", "description": "SOFA only: curation steering parameter"},
                },
            },
        ),
        Tool(
            name="hn",
            description="Hacker News: search, item detail, user profile, or story lists (top/new/best/ask/show). Use for tech-community discussion and sentiment; for resolved Q&A use so_search. e.g. hn(query='rust', tags='story', min_points=50)",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search","item","stories","user"]},
                    "query": {"type": "string"},
                    "count": {"type": "integer", "default": 5},
                    "sort_by_date": {"type": "boolean"},
                    "tags": {"type": "string", "default": "story", "description": "story|comment|poll|front_page|ask_hn|show_hn"},
                    "min_points": {"type": "integer", "default": 0},
                    "min_comments": {"type": "integer", "default": 0},
                    "item_id": {"type": "integer"},
                    "firebase_type": {"type": "string"},
                    "username": {"type": "string"},
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="search_libraries",
            description="Libraries.io dependency metadata and source rank. Use to compare dependency candidates or find the repo behind a package; for registry versions/vulns use search_package/pkg/vulns. e.g. search_libraries(name='lodash', platform='npm')",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "platform": {"type": "string", "default": ""},
                    "query": {"type": "string"},
                    "sort": {"type": "string"},
                    "languages": {"type": "string"},
                    "licenses": {"type": "string"},
                    "keywords": {"type": "string"},
                    "action": {"type": "string", "enum": ["versions","dependencies","dependents","github_repo","github_dependencies","platforms","licenses","keywords"], "description": "versions|dependencies|dependents|github_repo|github_dependencies|platforms|licenses|keywords (omit for project search)"},
                    "version": {"type": "string"},
                    "owner": {"type": "string"},
                    "repo": {"type": "string"},
                    "keyword": {"type": "string", "description": "Keyword for keywords action"},
                    "count": {"type": "integer", "default": 10},
                },
            },
        ),
        Tool(
            name="vulns",
            description="Sonatype Guide + OSV.dev fallback: scan packages, vulnerability details, latest version, or license analysis by PURL. scan needs platform+name+version (or coordinates) — on Sonatype 401/429/quota errors it falls back to keyless OSV.dev automatically. detail accepts Sonatype ids, GHSA-* (GitHub Advisory enrichment), or CVE-* ids. latest_version/license need purl. e.g. vulns(action='scan', name='lodash', version='4.17.20')",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["scan", "detail", "latest_version", "license"]},
                    "platform": {"type": "string"},
                    "name": {"type": "string"},
                    "version": {"type": "string"},
                    "coordinates": {"type": "string"},
                    "vuln_id": {"type": "string"},
                    "purl": {"type": "string"},
                },
                "required": [],
            },
            output_schema=_VULNS_OUTPUT_SCHEMA,
        ),
        Tool(
            name="docs",
            description="Documentation operations. Default action runs smart fallback (ReadTheDocs→DevDocs→llms.txt→Context7, quota-free sources first). After finding docs, use fetch(url) to read full pages or devdocs_fetch_content for structured content. e.g. docs(query='authentication', library='express')",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "devdocs_search", "devdocs_fetch", "devdocs_fetch_content", "devdocs_list", "devdocs_meta", "devdocs_toc", "rtd_search", "rtd_info", "rtd_versions", "rtd_builds", "rtd_translations", "rtd_subprojects", "context7_add_repo"], "default": "search"},
                    "query": {"type": "string"},
                    "library": {"type": "string"},
                    "library_id": {"type": "string", "description": "Context7 library ID (skip search)"},
                    "version": {"type": "string"},
                    "fast": {"type": "boolean"},
                    "slug": {"type": "string"},
                    "path": {"type": "string"},
                    "project": {"type": "string"},
                    "provider": {"type": "string", "description": "Git provider for context7_add_repo (github, gitlab)"},
                    "repo_url": {"type": "string", "description": "Repository URL for context7_add_repo"},
                },
            },
        ),
        Tool(
            name="papers",
            description="Academic papers from Semantic Scholar, CORE API, and arXiv. Prefer action=search for topic queries (multi-source S2→arXiv→OpenAlex→CORE fallback); arxiv_search is single-source and rate-limited. e.g. papers(query='transformer attention', fields_of_study='Computer Science')",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "details", "batch", "citations", "references", "recommendations", "author_search", "author_papers", "autocomplete", "core_search", "author_by_id", "bulk_search", "recommendations_negatives", "arxiv_search"]},
                    "query": {"type": "string"},
                    "paper_id": {"type": "string"},
                    "paper_ids": {"type": "string", "description": "Comma-separated paper IDs for batch action"},
                    "author_id": {"type": "string"},
                    "count": {"type": "integer", "default": 10},
                    "offset": {"type": "integer", "default": 0, "description": "Result offset for pagination (search and core_search actions)"},
                    "year": {"type": "string"},
                    "fields_of_study": {"type": "string"},
                    "open_access": {"type": "boolean"},
                    "positive_ids": {"type": "string", "description": "Comma-separated positive paper IDs for recommendations_negatives"},
                    "negative_ids": {"type": "string", "description": "Comma-separated negative paper IDs for recommendations_negatives"},
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="searchcode",
            description="Per-repo code intelligence via SearchCode (free, no auth). Use analyze for instant repo overview (languages, complexity, tech stack, credentials), search for searching code within a repo, findings for code quality issues, file_tree to list files, or get_file to read a file. No rate limits. e.g. searchcode(action='analyze', repository='https://github.com/expressjs/express')",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["analyze", "search", "findings", "file_tree", "get_file"], "description": "analyze=repo overview, search=search code, findings=quality issues, file_tree=list files, get_file=read file"},
                    "repository": {"type": "string", "description": "Git URL or owner/repo — REQUIRED for every searchcode action (e.g. https://github.com/expressjs/express)"},
                    "query": {"type": "string", "description": "Search query (for search action)"},
                    "path": {"type": "string", "description": "Subdirectory path filter (for analyze/findings/file_tree)"},
                    "language": {"type": "string", "description": "Language filter (for analyze action)"},
                    "detail_level": {"type": "string", "enum": ["summary", "full"], "default": "summary", "description": "Response verbosity (for analyze action)"},
                    "symbol_name": {"type": "string", "description": "Function/class name to extract (for get_file action)"},
                    "case_sensitive": {"type": "boolean", "default": False, "description": "Case-sensitive search (for search action)"},
                    "context_lines": {"type": "integer", "default": 2, "description": "Context lines around matches (for search action)"},
                    "max_results": {"type": "integer", "default": 10, "description": "Max results (for search/findings)"},
                    "severity": {"type": "string", "enum": ["error", "warning", "info"], "description": "Filter by severity (for findings action)"},
                    "category": {"type": "string", "enum": ["security", "deprecated", "safety", "correctness", "maintainability", "accessibility", "modernization", "performance", "concurrency"], "description": "Filter findings by category (for findings action)"},
                    "start_line": {"type": "integer", "default": 1, "description": "Start line (for get_file without symbol_name)"},
                    "end_line": {"type": "integer", "description": "End line (for get_file without symbol_name)"},
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="code_search",
            description="Search code, docs, and symbols across indexed dependencies and public repositories. Package scope (npm:express, pypi:requests) via PkgSeer; global public-code search via Sourcegraph (keyless). Supports qualifiers like kind:, category:, lang:. e.g. code_search(query='handleAuth', target='npm:express')",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query supporting implicit AND, OR, parens, -exclude, and qualifiers (kind:, lang:, path:)"},
                    "target": {"type": "string", "description": "Package scope: registry:name[@version] (npm:express, pypi:requests, crates:serde). PkgSeer indexes npm/pypi/crates only. Omit target for global public-repo search via Sourcegraph (keyless). For single GitHub repos use `searchcode` (repository=URL) or `analyze`."},
                    "source": {"type": "string", "enum": ["docs", "code", "symbol"], "description": "Restrict results to a specific source type"},
                    "lang": {"type": "string", "description": "Programming language filter"},
                    "limit": {"type": "integer", "default": 10, "description": "Max results (1-100)"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="code_files",
            description="List files in an indexed dependency by package-scoped path (e.g. npm:express/src/). PkgSeer + jsDelivr; indexes npm/pypi/crates ONLY (github: specs rejected). e.g. code_files(spec='npm:express')",
            input_schema={
                "type": "object",
                "properties": {
                    "spec": {"type": "string", "description": "Package spec: registry:name[@version] (e.g. npm:express, pypi:requests)"},
                    "path_prefix": {"type": "string", "description": "Optional path prefix filter (e.g. src/)"},
                },
                "required": ["spec"],
            },
        ),
        Tool(
            name="code_read",
            description="Read a file from an indexed dependency by package-scoped path. PkgSeer + jsDelivr; indexes npm/pypi/crates ONLY (github: specs rejected). e.g. code_read(spec='npm:express', path='src/index.js')",
            input_schema={
                "type": "object",
                "properties": {
                    "spec": {"type": "string", "description": "Package spec: registry:name[@version] (e.g. npm:express)"},
                    "path": {"type": "string", "description": "File path within the package (e.g. src/index.js)"},
                },
                "required": ["spec", "path"],
            },
        ),
        Tool(
            name="pkg",
            description="Package intelligence: info (composite metadata — Libraries.io + Sonatype + PkgSeer), changelog (release notes), upgrade_review (vulns+changelog+deps diff between versions), files (list source files), read (read a source file). For raw single-source registry queries (npm versions, crates categories), use `search_package` instead. e.g. pkg(name='express', action='info')",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["info", "changelog", "upgrade_review", "files", "read"], "default": "info"},
                    "name": {"type": "string"},
                    "registry": {"type": "string", "default": "auto"},
                    "version": {"type": "string", "description": "Package version (default: latest)"},
                    "current_version": {"type": "string", "description": "Current version for upgrade_review"},
                    "target_version": {"type": "string", "description": "Target version for upgrade_review"},
                    "from_version": {"type": "string", "description": "Start of version range for changelog (optional)"},
                    "to_version": {"type": "string", "description": "End of version range for changelog (optional)"},
                    "path": {"type": "string", "description": "File path filter (files) or exact path (read)"},
                    "count": {"type": "integer", "default": 10, "description": "Max changelog entries"},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="enrich",
            description="Fetch full content for a list of search results, deduplicate, and rerank by relevance. Give it results from any search tool plus the original query. e.g. enrich(query='rust async', results=[{'url':'...','title':'...'}])",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "Page URL to fetch content from"},
                                "title": {"type": "string", "description": "Page title"},
                                "text": {"type": "string", "description": "Page text or snippet"},
                                "snippet": {"type": "string", "description": "Search snippet if full text not available"},
                                "source": {"type": "string", "description": "Engine or source name (e.g. github, hn)"},
                            },
                        },
                        "description": "List of result objects to enrich (url, title, text/snippet, source)",
                    },
                    "top_k": {"type": "integer", "default": 20, "description": "Max enriched results to return"},
                    "max_fetch_size": {"type": "integer", "default": 50, "description": "Max results to fetch content for"},
                    "max_urls": {"type": "integer", "default": 5, "description": "Cap on number of URLs fetched (payload budget guard)"},
                    "max_chars": {"type": "integer", "default": 4000, "description": "Per-URL content char cap; longer content is truncated and flagged"},
                    "include_html": {"type": "boolean", "default": False, "description": "Include raw HTML in content (default strips to text)"},
                },
                "required": ["query", "results"],
            },
        ),
        Tool(
            name="analyze",
            description="Deep repo analysis: parallel-fetch GitHub metadata + SearchCode code quality + DeepWiki architecture + CodeWiki sections in one call. Start here for unfamiliar repos before surgical wiki/searchcode calls. Accepts GitHub URLs or owner/repo strings. May take 10-15s (parallel API calls). e.g. analyze(repository='sst/opencode')",
            input_schema={
                "type": "object",
                "properties": {
                    "repository": {"type": "string", "description": "GitHub repo: URL (https://github.com/owner/repo) or owner/repo string"},
                },
                "required": ["repository"],
            },
        ),
    ])


def _to_year(v):
    try:
        return int(str(v)[:4])
    except (ValueError, TypeError):
        return None


def _norm_arxiv(p: dict) -> dict:
    pid = p.get("paper_id", "")
    return {
        "paperId": f"arXiv:{pid}" if pid else "", "title": p.get("title", ""),
        "year": _to_year(p.get("published", "")), "abstract": p.get("summary", ""),
        "citationCount": 0, "url": f"https://arxiv.org/abs/{pid}" if pid else "",
        "venue": ", ".join(p.get("categories", [])), "publicationDate": (p.get("published", "") or "")[:10],
        "authors": p.get("authors", []), "externalIds": {"ArXiv": pid} if pid else {},
        "tldr": "", "isOpenAccess": True, "openAccessPdf": p.get("pdf_url", "") or None,
        "s2FieldsOfStudy": [], "publicationTypes": [], "referenceCount": 0,
        "influentialCitationCount": 0, "source": "arxiv",
    }


def _norm_openalex(w: dict) -> dict:
    url = w.get("url", "")
    return {
        "paperId": url, "title": w.get("title", ""),
        "year": _to_year(w.get("year")), "abstract": w.get("snippet", ""),
        "citationCount": w.get("citations", 0), "url": w.get("doi", "") or url,
        "venue": "", "publicationDate": "", "authors": w.get("authors", []),
        "externalIds": {"DOI": w["doi"]} if w.get("doi") else {}, "tldr": "",
        "isOpenAccess": False, "openAccessPdf": None, "s2FieldsOfStudy": [],
        "publicationTypes": [w["type"]] if w.get("type") else [], "referenceCount": 0,
        "influentialCitationCount": 0, "source": "openalex",
    }


def _norm_core(w: dict) -> dict:
    doi = w.get("doi", "")
    url = w.get("downloadUrl", "") or (f"https://doi.org/{doi}" if doi else "")
    return {
        "paperId": f"CORE:{w['id']}" if w.get("id", "") else "", "title": w.get("title", ""),
        "year": _to_year(w.get("year")), "abstract": w.get("abstract", ""),
        "citationCount": 0, "url": url, "venue": w.get("publisher", ""),
        "publicationDate": "", "authors": w.get("authors", []),
        "externalIds": {"DOI": doi} if doi else {}, "tldr": "",
        "isOpenAccess": bool(w.get("downloadUrl")), "openAccessPdf": w.get("downloadUrl", "") or None,
        "s2FieldsOfStudy": [], "publicationTypes": [], "referenceCount": 0,
        "influentialCitationCount": 0, "source": "core",
    }


async def _arxiv_search(query: str, count: int) -> dict:
    """Keyless arXiv search. Shared by the arxiv_search action and the search fallback chain."""
    import xml.etree.ElementTree as ET
    try:
        c = get_http_client()
        params = {"search_query": f"all:{query}", "max_results": count,
                  "sortBy": "relevance", "sortOrder": "descending"}
        resp = await c.get("https://export.arxiv.org/api/query", params=params, timeout=15)
        if resp.status_code == 429:
            return {"success": False, "error": "arXiv rate-limited (HTTP 429) — wait ~30s and retry, or use action=search which falls back across S2/arXiv/OpenAlex/CORE"}
        if resp.status_code == 200:
            papers = []
            root = ET.fromstring(resp.content)
            ns = {"a": "http://www.w3.org/2005/Atom",
                  "arxiv": "http://arxiv.org/schemas/atom"}
            for entry in root.findall("a:entry", ns):
                pid = entry.find("a:id", ns)
                title = entry.find("a:title", ns)
                summary = entry.find("a:summary", ns)
                published = entry.find("a:published", ns)
                cats = [c.get("term", "") for c in entry.findall("arxiv:primary_category", ns)]
                authors = [a.find("a:name", ns).text if a.find("a:name", ns) is not None else ""
                           for a in entry.findall("a:author", ns)]
                pdf_link = ""
                for link in entry.findall("a:link", ns):
                    if link.get("title") == "pdf":
                        pdf_link = link.get("href", "")
                        break
                papers.append({
                    "paper_id": pid.text.strip().split("/")[-1] if pid is not None and pid.text else "",
                    "title": title.text.strip() if title is not None and title.text else "",
                    "summary": summary.text.strip()[:500] if summary is not None and summary.text else "",
                    "published": published.text.strip()[:10] if published is not None and published.text else "",
                    "authors": authors,
                    "categories": cats,
                    "pdf_url": pdf_link,
                })
            return {"success": True, "total": len(papers), "papers": papers}
        return {"success": False, "error": api_error("arXiv returned", resp)}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def _papers_search(query: str, limit: int, year: str = "", fields_of_study: str = "",
                         open_access: bool = False, offset: int = 0) -> dict:
    """papers action=search: S2 first, then arXiv -> OpenAlex -> CORE.
    One source's outage (e.g. S2 429 with no API key) no longer fails the call."""
    r = await search_papers(query, limit, year, fields_of_study, open_access, offset)
    if r.get("success"):
        r["source"] = "semantic_scholar"
        return r
    s2_error = r.get("error", "unknown")
    errors = {"semantic_scholar": s2_error}
    empty_ok: dict | None = None
    ar = await _arxiv_search(query, min(limit, 50))
    if ar.get("success"):
        if ar.get("papers"):
            papers = [_norm_arxiv(p) for p in ar["papers"][:limit]]
            return {"success": True, "source": "arxiv", "s2_error": s2_error,
                    "results": papers, "total": ar.get("total", len(papers)), "offset": 0}
        empty_ok = empty_ok or {"success": True, "source": "arxiv", "s2_error": s2_error,
                                "results": [], "total": 0, "offset": 0}
    else:
        errors["arxiv"] = ar.get("error", "unknown")
    oa = await search_openalex(query, limit)
    if oa.get("success"):
        if oa.get("results"):
            papers = [_norm_openalex(w) for w in oa["results"][:limit]]
            return {"success": True, "source": "openalex", "s2_error": s2_error,
                    "results": papers, "total": oa.get("total", len(papers)), "offset": 0}
        empty_ok = empty_ok or {"success": True, "source": "openalex", "s2_error": s2_error,
                                "results": [], "total": 0, "offset": 0}
    else:
        errors["openalex"] = oa.get("error", "unknown")
    if CORE_API_AVAILABLE:
        co = await search_core_works(query, limit)
        if co.get("success"):
            if co.get("results"):
                papers = [_norm_core(w) for w in co["results"][:limit]]
                return {"success": True, "source": "core", "s2_error": s2_error,
                        "results": papers, "total": co.get("totalHits", len(papers)), "offset": 0}
            empty_ok = empty_ok or {"success": True, "source": "core", "s2_error": s2_error,
                                    "results": [], "total": 0, "offset": 0}
        else:
            errors["core"] = co.get("error", "unknown")
    else:
        errors["core"] = "CORE_API_KEY not set"
    if empty_ok is not None:
        return empty_ok
    return {"success": False, "error": "all paper sources failed", "errors": errors}


def _availability_status(result) -> str:
    """Classify one search_all lane result into a caller-visible status string.

    Never collapse to a bare "failed": a lane that returned
    {"success": false, "error": ...} must surface that reason, and an
    exception that stringifies to "" must still name its type.
    """
    if isinstance(result, BaseException):
        if isinstance(result, asyncio.TimeoutError):
            return "timed_out"
        # include the message — bare type names hide root causes, and some
        # exceptions (httpx read errors, asyncio cancellations) stringify to "".
        _msg = str(result).strip()
        return (f"error: {type(result).__name__}: {_msg}" if _msg
                else f"error: {type(result).__name__} (no message)")
    if isinstance(result, dict) and result.get("success"):
        # A lane that answered successfully but contributed nothing is not
        # productive — surface that instead of a bare "success".
        _count = None
        for _key in ("total", "total_raw", "total_chars", "count",
                     "results", "items", "papers", "hits", "matches"):
            if _key in result:
                _v = result.get(_key)
                if isinstance(_v, list):
                    _count = len(_v)
                elif isinstance(_v, (int, float)):
                    _count = int(_v)
                break
        if _count == 0:
            return "success (0 results)"
        return "success"
    if isinstance(result, dict) and result.get("skipped"):
        # Not applicable to this request (e.g. PkgSeer without a target).
        # Reporting that as "failed" sends callers chasing a phantom bug.
        _why = (result.get("summary") or "skipped").strip()
        return _why if _why.startswith("skipped") else f"skipped: {_why}"
    if isinstance(result, dict):
        # Propagate the real reason (and any status/code the lane gives).
        _err = (result.get("error") or result.get("message")
                or result.get("reason") or "").strip()
        _extra = ""
        if result.get("status") is not None:
            _extra += f" status={result.get('status')}"
        if result.get("code") is not None:
            _extra += f" code={result.get('code')}"
        if _err:
            _msg = f"{_err}{_extra}".strip()
            return f"failed: {_msg[:160]}" if len(_msg) > 160 else f"failed: {_msg}"
        return "failed (no error message)"
    return "failed"


def _lane_status_map(status: dict) -> dict:
    """One readable status per search_all lane, instead of raw strings.

    Extracted so the cached-continuation path and the fresh path cannot drift:
    they used to build this shape with two slightly different rules.
    """
    out = {}
    for name, status in (status or {}).items():
        low = str(status).lower()
        # "failed: ..." is the prefix the lanes actually emit; matching only the
        # bare words "error"/"timeout" turned a dead lane into "empty", which
        # reads as "try a different query" when the truth is "this lane is down".
        if (low.startswith(("failed", "error", "timeout"))
                or "timed_out" in low or "timeout" in low
                or "error" in low or "http 4" in low or "http 5" in low):
            verdict = "failed"
        elif "0 results" in low or "no results" in low:
            verdict = "empty"
        elif low.startswith("success"):
            verdict = "live"
        else:
            verdict = "empty"
        out[name] = {"status": verdict, "reason": str(status)[:160]}
    return out


def _page_pool(pool: list, offset: int, limit: int) -> tuple[list, int, int | None]:
    """Slice the ranked pool for continuation. Returns (page, total, next_offset).

    `next_offset` is None when the slice reaches the end, and an offset past the
    end returns an empty page with `next_offset` None - not a repeat of page 1,
    which is how a caller walks a list forever.
    """
    total = len(pool)
    start = max(0, int(offset or 0))
    size = max(1, int(limit or 1))
    page = pool[start:start + size]
    nxt = start + len(page)
    return page, total, (nxt if page and nxt < total else None)


async def _run_synthesis(merged, query, arguments):
    """Run the optional synthesis step, mutating `merged` in place."""
    PROMPT_VERSION = "codesearch-synthesis-2026-10-30.1"
    merged.setdefault("synthesis", None)
    use_model = bool(arguments.get("use_model", False))
    want_synth = use_model and bool(arguments.get("synthesize", True))
    if not use_model:
        merged["model_status"] = "disabled"
        merged["synthesis"] = None
        merged["sources"] = []
        merged["sources_used"] = None
        merged["sources_note"] = "sources/sources_used are synthesis citations and are unavailable because use_model=false"
        merged["model_calls"] = llm.counts()
        return
    if not llm.endpoints() and bool(arguments.get("synthesize", False)):
        merged["synthesis"] = ("synthesis skipped: no model endpoint configured "
                                "— returning raw results; set DISTILL_API_KEY/GROQ_API_KEYS or pass synthesize=false")
        merged["synthesis_error"] = merged["synthesis"]
        merged["finish_reason"] = None
        merged["truncated"] = False
        merged["sources"] = []
        merged["prompt_version"] = PROMPT_VERSION
        merged["sources_used"] = 0
        merged["engine_answers_used"] = 0
        merged["sources_dropped_by_pool_cap"] = 0
        merged["sources_dropped_by_domain_cap"] = 0
        merged["raw_available_via"] = "search_all(..., synthesize=false)"
        merged["model_calls"] = llm.counts()
        return
    if merged.get("deduped_results") and want_synth:
        try:
            top = merged["deduped_results"][:8]
            dropped_pool = max(0, len(merged["deduped_results"]) - len(top))
            from collections import Counter
            doms = Counter()
            for x in top:
                url = x.get("url", "") or ""
                domain = url.split("/")[2] if "://" in url else (x.get("source", "") or "")
                doms[domain] += 1
            dropped_domain = sum(v - 2 for v in doms.values() if v > 2)
            ctx = "\n\n".join(f"[{i+1}] (source: {x.get('source','?')}) {x.get('title','')}: {(x.get('text','') or x.get('snippet','') or '')[:1500]}"
                             for i, x in enumerate(top))
            text, finish, err, _att = await llm.chat(
                [{"role": "system", "content": "Answer concisely about code/libraries from sources. Use [N] citations like [1][2]."},
                 {"role": "user", "content": f"Query: {query}\n\nSources:\n{ctx}"}],
                max_tokens=1024, attempts=2, timeout=15, kind="synthesis", temperature=0.0,
            )
            sources = [{"n": i + 1, "title": x.get("title", "") or x.get("url", ""),
                        "url": x.get("url", ""),
                        "kind": "page",
                        "engine": x.get("engine", "") or x.get("source", "")}
                       for i, x in enumerate(top)]
            merged["sources"] = sources
            merged["finish_reason"] = finish
            merged["truncated"] = (finish == "length")
            merged["prompt_version"] = PROMPT_VERSION
            merged["sources_used"] = len(top)
            # codesearch has no engine-answer lanes; the field exists so the
            # payload matches websearch's shape.
            merged["engine_answers_used"] = 0
            merged["sources_dropped_by_pool_cap"] = dropped_pool
            merged["sources_dropped_by_domain_cap"] = dropped_domain
            merged["raw_available_via"] = "search_all(..., synthesize=false)"
            merged["temperature"] = 0.0
            merged["max_tokens"] = 1024
            if text:
                merged["synthesis"] = text
                merged["synthesis_provider"] = llm.last_provider() or (llm.endpoints()[0]["provider"] if llm.endpoints() else "")
                merged["synthesis_model"] = llm.last_model() or (llm.endpoints()[0]["model"] if llm.endpoints() else "")
            elif err:
                merged["synthesis_error"] = err
                # No text and an error: there is no finish reason to report.
                merged["finish_reason"] = None
                merged["truncated"] = False
        except Exception as e:  # noqa: BLE001
            logger.warning("synthesis failed: %s", e)
            merged["synthesis_error"] = str(e)
            merged["finish_reason"] = None
            merged["truncated"] = False
            merged["sources"] = merged.get("sources", [])
            merged["prompt_version"] = PROMPT_VERSION
    else:
        merged.setdefault("sources", [])
        merged.setdefault("finish_reason", None)
        merged.setdefault("truncated", False)
        merged["prompt_version"] = PROMPT_VERSION
        merged.setdefault("sources_used", 0)
        merged.setdefault("engine_answers_used", 0)
        merged.setdefault("sources_dropped_by_pool_cap", 0)
        merged.setdefault("sources_dropped_by_domain_cap", 0)
        merged.setdefault("raw_available_via", "search_all(..., synthesize=false)")
    merged["model_calls"] = llm.counts()


async def handle_call_tool(ctx, params) -> CallToolResult:
    name = params.name
    arguments = params.arguments or {}
    if not isinstance(arguments, dict):
        return _result({"error": "arguments must be a dict"}, is_error=True)

    def _res(data, ok=True):
        return _result(data, is_error=not ok)

    try:
        if name == "doctor":
            return _res(await doctor.preflight(force=bool(arguments.get("refresh", False))))
        if name == "ping":
            c = get_http_client()
            results = {}
            all_reachable = True
            any_reachable = False
            for target, url in [("cloudflare", "https://1.1.1.1"), ("google", "https://www.google.com"), ("github", "https://api.github.com")]:
                try:
                    r = await c.get(url, timeout=5)
                    results[target] = {"reachable": True, "status": r.status_code, "ms": int(r.elapsed.total_seconds() * 1000) if hasattr(r, 'elapsed') else None}
                    any_reachable = True
                except Exception as e:
                    results[target] = {"reachable": False, "error": str(e)[:60]}
                    all_reachable = False
            # Honest: success reflects whether any target was reachable.
            return _res({"success": any_reachable, "all_reachable": all_reachable,
                         "connectivity": results}, any_reachable)

        elif name == "wiki":
            action = str(arguments.get("action", ""))
            if action == "search":
                r = await codewiki_search_repos(
                    query=str(arguments.get("query", "")),
                    limit=int(arguments.get("limit", 5)),
                    offset=int(arguments.get("offset", 0)),
                )
                return _res(r, r.get("success", False))
            elif action == "fetch":
                r = await codewiki_fetch_repo(
                    owner=str(arguments.get("owner", "")),
                    repo=str(arguments.get("repo", "")),
                )
                return _res(r, r.get("success", False))
            elif action == "ask":
                owner = str(arguments.get("owner", ""))
                repo = str(arguments.get("repo", ""))
                question = str(arguments.get("question", ""))
                repos = arguments.get("repos")
                if isinstance(repos, list) and repos:
                    deep_repos = repos[:10]
                    fallback_repo = repos[0]
                    fallback_owner = ""
                    fallback_repo_name = ""
                    if "/" in fallback_repo:
                        parts = fallback_repo.split("/", 1)
                        fallback_owner, fallback_repo_name = parts[0], parts[1]
                    else:
                        fallback_owner, fallback_repo_name = owner, fallback_repo
                else:
                    deep_repos = None
                    fallback_owner, fallback_repo_name = owner, repo
                try:
                    r = await asyncio.wait_for(deepwiki_ask(owner=owner, repo=repo, question=question, repos=deep_repos), timeout=60)
                except asyncio.TimeoutError:
                    logger.warning("DeepWiki timeout for %s/%s", owner, repo)
                    r = {"success": False, "error": "DeepWiki timeout"}
                else:
                    if r.get("success"):
                        r = dict(r)
                        r["answered_by"] = "deepwiki"
                        r["fallback"] = False
                        return _res(r)
                r2 = await codewiki_ask_repo(fallback_owner, fallback_repo_name, question)
                if isinstance(r2, dict):
                    r2 = dict(r2)
                    r2["answered_by"] = "codewiki"
                    r2["fallback"] = True
                return _res(r2, r2.get("success", False) if isinstance(r2, dict) else False)
            elif action == "architecture":
                r = await deepwiki_fetch(
                    owner=str(arguments.get("owner", "")),
                    repo=str(arguments.get("repo", "")),
                    wiki_name=str(arguments.get("wiki_name", "")),
                )
                return _res(r, r.get("success", False))
            else:
                return _res({"error": f"unknown wiki action: {action}"}, False)

        elif name == "search_package":
            action_type = str(arguments.get("action", ""))
            if not action_type:
                # Omitting the action used to fall through to `search_package(type="")`,
                # which tries every configured registry - the opposite of this tool's
                # "ONE registry" promise. Say what is wrong instead of guessing.
                return _res({
                    "success": False,
                    "error": "search_package needs `action` (it selects the query; "
                             "omitting it used to search every registry). Pick one: "
                             "npm_versions, pypi_versions, crates_versions, "
                             "npm_dist_tags, npm_get_version, pypi_get_version, "
                             "crates_get_version, crates_get_readme, crates_summary, "
                             "depsdev_dependencies, depsdev_info, depsdev_advisory, "
                             "depsdev_query, npm_time, crates_downloads, "
                             "crates_reverse_deps, crates_owners, crates_categories, "
                             "crates_keywords, npm_search, crates_search",
                    "hint": "set registry too (npm|pypi|crates|auto) when the action "
                            "does not imply one",
                }, False)
            pkg_name = str(arguments.get("name", ""))
            if action_type == "npm_get_version":
                r = await npm_get_version(name=pkg_name, version=str(arguments.get("version","")))
            elif action_type == "pypi_versions":
                r = await get_pypi_versions(name=pkg_name)
            elif action_type == "crates_get_version":
                r = await crates_get_version(name=pkg_name, version=str(arguments.get("version","")))
            elif action_type == "pypi_get_version":
                r = await get_pypi_version(name=pkg_name, version=str(arguments.get("version","")))
            elif action_type == "crates_get_readme":
                r = await crates_get_readme(name=pkg_name, version=str(arguments.get("version","")))
            elif action_type == "crates_summary":
                r = await crates_get_summary()
            elif action_type == "depsdev_dependencies":
                _purl = pkg_name
                if _purl.startswith("pkg:"):
                    _purl = _purl[4:]
                if "@" in _purl:
                    _purl, ver = _purl.rsplit("@", 1)
                    arguments["version"] = ver  # surface parsed version
                parts = _purl.split("/", 1)
                system = parts[0] if len(parts) > 1 else "npm"
                pkg = parts[1] if len(parts) > 1 else _purl
                r = await get_resolved_dependencies(system, pkg, str(arguments.get("version", "")))
            elif action_type == "depsdev_info":
                _purl = pkg_name
                if _purl.startswith("pkg:"):
                    _purl = _purl[4:]
                parts = _purl.split("/", 1)
                system = parts[0] if len(parts) > 1 else "npm"
                pkg = parts[1] if len(parts) > 1 else _purl
                r = await get_depsdev_package_info(system, pkg)
            elif action_type == "depsdev_advisory":
                r = await get_advisory(advisory_id=str(arguments.get("advisory_id","")))
            elif action_type == "depsdev_query":
                r = await query_by_hash(
                    hash_type=str(arguments.get("hash_type","SHA256")),
                    hash_value=str(arguments.get("hash_value","")))
            else:
                r = await search_package(
                    name=pkg_name,
                    registry=str(arguments.get("registry", "auto")),
                    type=action_type,
                )
            return _res(r, r.get("success", False))

        elif name == "pkg":
            action = str(arguments.get("action", "info"))
            pkg_name = str(arguments.get("name", ""))
            registry = str(arguments.get("registry", "auto"))
            if action == "changelog":
                r = await get_pkg_changelog(
                    name=pkg_name, registry=registry,
                    from_version=str(arguments.get("from_version", "")),
                    to_version=str(arguments.get("to_version", "")),
                    count=int(arguments.get("count", 10)))
            elif action == "upgrade_review":
                r = await get_pkg_upgrade_review(
                    name=pkg_name, registry=registry,
                    current_version=str(arguments.get("current_version", "")),
                    target_version=str(arguments.get("target_version", "")))
            elif action == "files":
                r = await list_package_files(
                    name=pkg_name, registry=registry,
                    version=str(arguments.get("version", "")),
                    path_filter=str(arguments.get("path", "")))
            elif action == "read":
                r = await read_package_file(
                    name=pkg_name, registry=registry,
                    path=str(arguments.get("path", "")),
                    version=str(arguments.get("version", "")))
            else:  # info
                pkg_info = await resolve_package(registry, pkg_name)
                r = pkg_info
                enrichment_errors: list[str] = []
                if pkg_info.get("success"):
                    try:
                        lib_info = await search_libraries_io(
                            name=pkg_name, platform=pkg_info["registry"])
                        if lib_info.get("success"):
                            r["libraries_io"] = lib_info
                    except Exception as e:
                        enrichment_errors.append(f"libraries_io: {type(e).__name__}: {e}")
                    try:
                        # M5: pass the resolved version — version-less PURLs always
                        # return empty from Sonatype Guide, so the count was 0.
                        vname = pkg_name
                        if pkg_info.get("version"):
                            vname = f"{pkg_name}@{pkg_info['version']}"
                        vuln_info = await scan_vulnerabilities(
                            platform=pkg_info["registry"], name=vname)
                        if vuln_info.get("success"):
                            vulns_list = (vuln_info.get("reports") or [{}])[0].get("vulnerabilities", [])
                            r["vulnerabilities"] = len(vulns_list)
                            if vuln_info.get("fallback"):
                                r["vuln_source"] = vuln_info["fallback"]
                            # Surface the worst severity + KEV-exploited ids.
                            sev_rank = {"critical": 4, "high": 3, "medium": 2, "low": 1}
                            worst = max(vulns_list,
                                        key=lambda v: sev_rank.get(str(v.get("severity", "")).lower(), 0),
                                        default=None)
                            if worst:
                                r["worst_severity"] = worst.get("severity", "")
                            exploited = [v.get("id", "") for v in vulns_list if v.get("exploited")]
                            if exploited:
                                r["exploited"] = exploited
                    except Exception as e:
                        enrichment_errors.append(f"vulnerabilities: {type(e).__name__}: {e}")
                    try:
                        # GHSA severity enrichment for the package ecosystem.
                        eco_map = {"npm": "npm", "pypi": "pip", "crates": "rust"}
                        eco = eco_map.get(pkg_info["registry"], "")
                        if eco:
                            g = await _ghsa_search(ecosystem=eco, count=5)
                            if g.get("success") and g.get("advisories"):
                                r["ghsa_recent"] = [
                                    {"id": a.get("ghsa_id", ""), "cve": a.get("cve_id", ""),
                                     "severity": a.get("severity", ""),
                                     "summary": (a.get("summary", "") or "")[:200]}
                                    for a in g["advisories"][:5]]
                    except Exception as e:
                        enrichment_errors.append(f"ghsa: {type(e).__name__}: {e}")
                    try:
                        # OpenSSF Scorecard health when the package maps to GitHub.
                        owner = pkg_info.get("repo_owner", "")
                        repo_name = pkg_info.get("repo_name", "")
                        if owner and repo_name:
                            sc = await scorecard_score(owner, repo_name)
                            if sc.get("success"):
                                card = sc["scorecard"]
                                r["scorecard"] = {
                                    "score": card.get("score", 0),
                                    "date": card.get("date", ""),
                                    "checks": [
                                        {"name": c.get("name", ""), "score": c.get("score", 0)}
                                        for c in card.get("checks", [])][:10],
                                }
                    except Exception as e:
                        enrichment_errors.append(f"scorecard: {type(e).__name__}: {e}")
                if enrichment_errors:
                    r["enrichment_errors"] = enrichment_errors
            return _res(r, r.get("success", False))

        elif name == "so_search":
            action = str(arguments.get("action", "stackexchange"))
            if action == "sofa":
                r = await search_sofa(
                    query=str(arguments.get("query", "")),
                    count=int(arguments.get("count", 5)),
                    content_type=str(arguments.get("content_type", "question")),
                    page=int(arguments.get("page", 1)),
                    post_id=str(arguments.get("post_id", "")),
                    steering=str(arguments.get("steering", "")),
                )
            elif action == "questions_by_ids":
                ids_str = str(arguments.get("ids", ""))
                ids = [int(x.strip()) for x in ids_str.split(",") if x.strip().isdigit()]
                r = await get_questions_by_ids(ids, site=str(arguments.get("site", "stackoverflow")))
            elif action == "search_users":
                r = await search_users(
                    query=str(arguments.get("query", "")),
                    site=str(arguments.get("site", "stackoverflow")),
                    count=int(arguments.get("count", 10)),
                )
            elif action == "search_tags":
                r = await search_tags(
                    query=str(arguments.get("query", "")),
                    site=str(arguments.get("site", "stackoverflow")),
                    count=int(arguments.get("count", 10)),
                )
            elif action == "question_comments":
                r = await get_question_comments(
                    question_id=int(arguments.get("question_id", 0)),
                    site=str(arguments.get("site", "stackoverflow")),
                    count=int(arguments.get("count", 20)),
                )
            elif action == "questions":
                r = await get_questions_by_sort(sort=str(arguments.get("sort","hot")),
                    tagged=str(arguments.get("tags","")),
                    site=str(arguments.get("site","stackoverflow")),
                    count=int(arguments.get("count",10)))
            elif action == "answers":
                ids_raw = str(arguments.get("ids",""))
                ids_list = [int(x) for x in ids_raw.split(",") if x.strip().isdigit()]
                r = await get_answers_by_ids(ids_list, site=str(arguments.get("site","stackoverflow")))
            elif action == "users":
                ids_raw = str(arguments.get("ids",""))
                ids_list = [int(x) for x in ids_raw.split(",") if x.strip().isdigit()]
                r = await get_users_by_ids(ids_list, site=str(arguments.get("site","stackoverflow")))
            else:
                r = await search_so(
                    query=str(arguments.get("query", "")),
                    count=int(arguments.get("count", 5)),
                    tags=str(arguments.get("tags", "")),
                    accepted=arguments.get("accepted") if arguments.get("accepted") is not None else None,
                    fromdate=str(arguments.get("fromdate", "")),
                    todate=str(arguments.get("todate", "")),
                    closed=arguments.get("closed") if arguments.get("closed") is not None else None,
                    sort=str(arguments.get("sort", "relevance")),
                    views=int(arguments.get("views", 0)),
                    answers=int(arguments.get("answers", 0)),
                    type=str(arguments.get("type", "search")),
                    site=str(arguments.get("site", "stackoverflow")),
                    question_id=int(arguments.get("question_id", 0)),
                    page=int(arguments.get("page", 1)),
                )
            return _res(r, r.get("success", False))

        elif name == "hn":
            action = str(arguments.get("action", ""))
            if action == "item":
                r = await hn_get_item(int(arguments.get("item_id", 0)))
            elif action == "stories":
                r = await hn_firebase_stories(story_type=str(arguments.get("firebase_type", "top")),
                    count=int(arguments.get("count", 10)))
            elif action == "user":
                r = await hn_get_user(str(arguments.get("username", "")))
            elif action == "search":
                r = await search_hn(
                    query=str(arguments.get("query", "")),
                    count=int(arguments.get("count", 5)),
                    sort_by_date=bool(arguments.get("sort_by_date", False)),
                    tags=str(arguments.get("tags", "story")),
                    min_points=int(arguments.get("min_points", 0)),
                    min_comments=int(arguments.get("min_comments", 0)),
                )
            else:
                return _res({"error": f"unknown hn action: {action}"}, False)
            return _res(r, r.get("success", False))

        elif name == "search_libraries":
            action = str(arguments.get("action", ""))
            q = str(arguments.get("query", ""))
            n = str(arguments.get("name", ""))
            platform = str(arguments.get("platform", ""))
            if action == "platforms":
                r = await li_list_platforms(count=int(arguments.get("count",50)))
            elif action == "licenses":
                r = await li_list_licenses(count=int(arguments.get("count",50)))
            elif action == "keywords":
                r = await li_keyword_projects(keyword=str(arguments.get("keyword","")),
                    count=int(arguments.get("count",10)))
            elif action == "versions":
                r = await get_versions(platform, n)
            elif action == "dependencies":
                r = await get_dependencies(platform, n, version=str(arguments.get("version", "")))
            elif action == "dependents":
                r = await get_dependents(platform, n)
            elif action == "github_repo":
                r = await get_github_repo(str(arguments.get("owner", "")), str(arguments.get("repo", "")))
            elif action == "github_dependencies":
                r = await get_github_dependencies(str(arguments.get("owner", "")), str(arguments.get("repo", "")))
            elif q and not n:
                sort = str(arguments.get("sort", ""))
                languages = str(arguments.get("languages", ""))
                licenses = str(arguments.get("licenses", ""))
                keywords = str(arguments.get("keywords", ""))
                r = await libraries_io_search(q, platform=platform,
                                              sort=sort, languages=languages, licenses=licenses, keywords=keywords)
            else:
                r = await search_libraries_io(n or q, platform=platform)
            return _res(r, r.get("success", False))

        elif name == "vulns":
            action = str(arguments.get("action", ""))
            if action == "detail":
                _vid = str(arguments.get("vuln_id", ""))
                r = await get_vulnerability_detail(vuln_id=_vid)
                # NVD (NIST) enrichment — additive: adds an `nvd` section and
                # fills empty fields of `vulnerability`. Never breaks the base
                # Sonatype/OSV/GHSA result (nvd_enrich swallows all failures).
                r = await _attach_nvd(r, _vid)
            elif action == "latest_version":
                r = await get_component_latest_version(purl=str(arguments.get("purl", "")))
            elif action == "license":
                r = await analyze_license(purl=str(arguments.get("purl", "")))
            else:
                r = await scan_vulnerabilities(
                    platform=str(arguments.get("platform", "")),
                    name=str(arguments.get("name", "")),
                    version=str(arguments.get("version", "")),
                    coordinates=str(arguments.get("coordinates", "")),
                )
            return _res(r, r.get("success", False))

        elif name == "docs":
            action = str(arguments.get("action", "search"))
            if action == "search":
                query = str(arguments.get("query", ""))
                library = str(arguments.get("library", "") or (query.split()[0] if query.strip() else ""))
                version = str(arguments.get("version", ""))
                fast = bool(arguments.get("fast", False))
                library_id = str(arguments.get("library_id", ""))
                # Quota-free sources first (RTD/DevDocs/llms.txt); Context7 last
                # (free 1000 calls/mo) unless an explicit library_id pins it.
                if library_id:
                    resolved = await context7_resolve(
                        library if library else query,
                        version=version, fast=fast, library_id=library_id,
                    )
                    if resolved.get("success"):
                        result = resolved["docs"]
                        result["resolved_library_id"] = resolved["library"]["id"]
                        if version:
                            result["version_pinned"] = version
                        result["library"] = resolved["library"]
                        result["source"] = "context7"
                        if resolved.get("candidates"):
                            result["candidates"] = resolved["candidates"]
                        return _res(result)
                    if resolved.get("candidates"):
                        return _res({
                            "success": False,
                            "source": "context7",
                            "candidates": resolved["candidates"],
                            "error": resolved.get("error", "ambiguous library"),
                            "hint": "Use library_id param to pick the right library",
                        })
                rtd = await search_readthedocs(library, query)
                if rtd.get("success") and rtd.get("results"):
                    rtd["source"] = "readthedocs"
                    return _res(rtd)
                base = library.lower().replace('_', '-').replace(' ', '-')
                dd = await devdocs_search(base, query)
                if dd.get("success") and dd.get("results"):
                    dd["source"] = "devdocs"
                    return _res(dd)
                domains = [
                    f"{base}.dev", f"docs.{base}.io", f"{base}.readthedocs.io",
                    f"docs.{base}.org", f"{base}.docs.org", f"{base}.docs.dev", f"www.{base}.dev",
                ]
                llms_results = await asyncio.gather(
                    *(search_llms_txt(d, query) for d in domains), return_exceptions=True)
                llms = next((r for r in llms_results
                             if isinstance(r, dict) and r.get("success") and r.get("results")), None)
                if llms:
                    llms["source"] = "llms.txt"
                    llms["domain"] = domains[llms_results.index(llms)]
                if llms and llms.get("success") and llms.get("results"):
                    return _res(llms)
                resolved = await context7_resolve(
                    library if library else query,
                    version=version, fast=fast, library_id=library_id,
                )
                if resolved.get("success"):
                    result = resolved["docs"]
                    result["resolved_library_id"] = resolved["library"]["id"]
                    if version:
                        result["version_pinned"] = version
                    result["library"] = resolved["library"]
                    result["source"] = "context7"
                    if resolved.get("candidates"):
                        result["candidates"] = resolved["candidates"]
                    return _res(result)
                if resolved.get("candidates"):
                    return _res({
                        "success": False,
                        "source": "context7",
                        "candidates": resolved["candidates"],
                        "error": resolved.get("error", "ambiguous library"),
                        "hint": "Use library_id param to pick the right library",
                    })
                return _res({
                    "success": False,
                    "source": "none",
                    "error": f"Could not find docs for '{library}' in readthedocs, devdocs, llms.txt, or context7",
                    "hint": "Try wiki, or fetch(url) for this library",
                })
            elif action == "devdocs_list":
                r = await devdocs_list_docs()
            elif action == "devdocs_search":
                r = await devdocs_search(slug=str(arguments.get("slug", "")),
                                         query=str(arguments.get("query", "")))
            elif action == "devdocs_fetch":
                r = await devdocs_fetch(slug=str(arguments.get("slug", "")))
            elif action == "devdocs_fetch_content":
                r = await devdocs_fetch_content(slug=str(arguments.get("slug", "")),
                                                path=str(arguments.get("path", "")))
            elif action == "devdocs_meta":
                r = await devdocs_meta(slug=str(arguments.get("slug", "")))
            elif action == "devdocs_toc":
                r = await devdocs_toc(doc=str(arguments.get("slug","")),
                    version=str(arguments.get("version","")))
            elif action == "context7_add_repo":
                r = await context7_add_repo(provider=str(arguments.get("provider","github")),
                    repo_url=str(arguments.get("repo_url","")))
            elif action == "rtd_info":
                r = await readthedocs_project_info(str(arguments.get("project", "")))
            elif action == "rtd_versions":
                r = await readthedocs_versions(str(arguments.get("project", "")))
            elif action == "rtd_search":
                r = await search_readthedocs(str(arguments.get("project", "")),
                                             str(arguments.get("query", "")),
                                             version=str(arguments.get("version", "")))
            elif action == "rtd_translations":
                r = await readthedocs_translations(str(arguments.get("project", "")))
            elif action == "rtd_subprojects":
                r = await readthedocs_subprojects(str(arguments.get("project", "")))
            elif action == "rtd_builds":
                r = await readthedocs_builds(str(arguments.get("project", "")))
            else:
                return _res({"error": f"unknown docs action: {action}"}, False)
            return _res(r, r.get("success", False))

        elif name == "search_all":
            llm.begin()
            query = str(arguments.get("query", ""))
            library = str(arguments.get("library", ""))
            version = str(arguments.get("version", ""))
            owner = str(arguments.get("owner", ""))
            repo = str(arguments.get("repo", ""))
            language = str(arguments.get("language", ""))
            cnt = min(max(safe_int(arguments.get("count", 5)), 1), 50)
            compact = bool(arguments.get("compact", False))
            raw_mode = bool(arguments.get("raw", False))
            offset = max(0, safe_int(arguments.get("offset", 0)))
            page_limit = min(max(safe_int(arguments.get("limit", cnt * 2), cnt * 2), 1), 100)
            if compact:
                cnt = min(cnt, 3)
            lib = library or (query.split()[0] if query.strip() else "")
            fields_of_study = str(arguments.get("fields_of_study", "")).strip()

            use_model = bool(arguments.get("use_model", False))
            expanded = await expand_code_query(query) if use_model else [query]
            code_q = expanded[1] if len(expanded) > 1 else query

            cache_inputs = (query, library, version, owner, repo, language, cnt,
                            fields_of_study, str(arguments.get("so_sort", "votes")),
                            str(arguments.get("fromdate", "")), str(arguments.get("todate", "")),
                            compact, use_model)
            cached = _SEARCH_ALL_POOL_CACHE.get(cache_inputs)
            if not raw_mode and cached and time.monotonic() - cached[0] < _SEARCH_ALL_POOL_TTL:
                ranked_pool, cached_status, cached_total_raw = cached[1], cached[2], cached[3]
                page, total, next_offset = _page_pool(ranked_pool, offset, page_limit)
                data = {
                    "results": page, "total": total, "returned": len(page),
                    "next_offset": next_offset,
                    "counts_note": ("total = items you can page through; "
                                    "total_deduped = after merge+dedup; "
                                    "total_raw = lane items before merge"),
                    "total_raw": cached_total_raw, "total_deduped": total,
                    "lane_status": _lane_status_map(cached_status),
                    "source_availability": cached_status, "model_status": "disabled",
                    "model_calls": llm.counts(), "sources": [], "sources_used": None,
                    "sources_note": "sources/sources_used are synthesis-only citations",
                    "continued_from_cache": True,
                }
                return _res(data, bool(cached_total_raw))
            tasks = []
            task_names = []

            if lib.strip():
                tasks.append(context7_resolve(lib, version=version))
                task_names.append("context7")

            if GH_TOKEN:
                tasks.append(search_github(query, "code", cnt, owner, repo, language))
                task_names.append("github")

            if owner and repo:
                tasks.append(deepwiki_ask(owner=owner, repo=repo, question=query))
                task_names.append("deepwiki")

            tasks.append(codewiki_search_repos(query, cnt // 3 + 1))
            task_names.append("codewiki")

            _so_tags_t = ";".join(_SE_TAGS.findall(query))
            _so_sort = str(arguments.get("so_sort", "votes"))
            _so_from = str(arguments.get("fromdate", ""))
            _so_to = str(arguments.get("todate", ""))
            tasks.append(search_so(query, cnt // 3 + 1, tags=_so_tags_t, sort=_so_sort,
                                   fromdate=_so_from, todate=_so_to))
            task_names.append("so")

            if SOFA_KEY:
                sc = cnt // 5 + 1
                for ct in ("question", "til", "blueprint"):
                    tasks.append(search_sofa(query, sc, content_type=ct))
                    task_names.append(f"sofa_{ct}")

            tasks.append(search_hn(query, cnt // 3 + 1, min_points=50))
            task_names.append("hn")

            if LI_KEY:
                _li_p = _LI_PLATFORM_MAP.get(next(iter(_LI_PLATFORM.findall(query) or []), "").lower(), "")
                tasks.append(libraries_io_search(query, platform=_li_p, per_page=cnt))
                task_names.append("libraries_io")

            tasks.append(npm_search(query, cnt))
            task_names.append("npm")

            tasks.append(crates_search(query, cnt))
            task_names.append("crates")

            tasks.append(devdocs_search(lib, query) if lib else devdocs_list_docs())
            task_names.append("devdocs")

            # PkgSeer single-vendor de-risk: keyless Sourcegraph public-code lane.
            tasks.append(search_sourcegraph(code_q, lang=language or "", count=cnt))
            task_names.append("sourcegraph")

            tasks.append(search_papers(query, cnt, fields_of_study=fields_of_study or None))
            task_names.append("s2_papers")

            tasks.append(search_openalex(query, cnt))
            task_names.append("openalex")

            # CORE demoted to last papers lane (weakest: token quotas, no citation graph).
            if CORE_API_AVAILABLE:
                tasks.append(search_core_works(query, cnt))
                task_names.append("core_papers")

            tasks.append(tavily_search(code_q, cnt, include_domains=["github.com", "docs.*", "dev.to", "stackoverflow.com"]))
            task_names.append("tavily")

            async def _gather_with_deadline(tks, names, dl):
                sem = asyncio.Semaphore(15)
                async def _run(task):
                    async with sem:
                        return await task
                wrapped = [asyncio.create_task(_run(t)) for t in tks]
                done, pending = await asyncio.wait(wrapped, timeout=dl)
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                res = {}
                for n, w in zip(names, wrapped):
                    if w in done:
                        try:
                            res[n] = w.result()
                        except asyncio.CancelledError:
                            # killed by our p.cancel() above — report, don't drop
                            res[n] = TimeoutError(f"{n} cancelled at {dl}s deadline")
                        except Exception as e:
                            res[n] = e
                    else:
                        res[n] = TimeoutError(f"{n} exceeded {dl}s deadline")
                return res

            results = await _gather_with_deadline(tasks, task_names, 30)

            source_availability: dict[str, str] = {}
            for name_, result in results.items():
                source_availability[name_] = _availability_status(result)

            # "failed" here means "this lane contributed nothing usable" -
            # timed_out and error: lanes count too, which is the point: ok must
            # not be true on a partial fan-out the caller cannot see.
            not_ok = [n for n, st in source_availability.items() if st != "success"]
            merged: dict[str, Any] = {
                "source_availability": source_availability,
                "lanes_total": len(source_availability),
                "lanes_not_ok": len(not_ok),
                "lanes_not_ok_names": not_ok,
            }
            if "success" not in source_availability.values():
                return _res({"error": "all search sources failed (check source_availability)",
                             "source_availability": source_availability}, False)
            flat_items: list[dict] = []
            for name_, result in results.items():
                if isinstance(result, BaseException):
                    continue
                if not isinstance(result, dict) or not result.get("success"):
                    continue
                if name_ == "context7":
                    merged["docs"] = result["docs"]
                    merged["library"] = result["library"]
                    merged["docs_source"] = "context7"
                    for s in (result.get("docs", {}).get("snippets", []) or []):
                        flat_items.append({"source": "context7_doc", "title": s.get("title", ""), "text": s.get("content", ""), "url": s.get("url", "")})
                    for cs in (result.get("docs", {}).get("code_snippets", []) or []):
                        flat_items.append({"source": "context7_code", "title": cs.get("title", ""), "text": cs.get("code", ""), "language": cs.get("language", "")})
                elif name_ == "github":
                    merged["code_examples"] = result["results"]
                    for cr in (result.get("results", []) or []):
                        flat_items.append({"source": "github_code", "title": cr.get("file", ""), "text": cr.get("snippet", ""), "repo": cr.get("repo", ""), "url": cr.get("url", "")})
                elif name_ == "deepwiki":
                    dw_answer = result.get("answer", "")
                    dw_url = f"https://deepwiki.com/{owner}/{repo}" if owner and repo else ""
                    merged["architecture"] = {"url": dw_url, "answer": dw_answer[:2000]}
                    flat_items.append({"source": "deepwiki", "title": f"architecture Q&A: {owner}/{repo}", "text": dw_answer[:3000], "url": dw_url})
                elif name_ == "codewiki":
                    merged["ai_wikis"] = result["results"]
                    for wr in (result.get("results", []) or []):
                        flat_items.append({"source": "codewiki", "title": wr.get("full_name", ""), "text": wr.get("description", ""), "url": wr.get("url", "")})
                elif name_ == "so":
                    merged["stackoverflow"] = result["results"]
                    for sr in (result.get("results", []) or []):
                        flat_items.append({"source": "stackoverflow", "title": sr.get("title", ""), "text": f"{sr.get('body','')} {sr.get('top_answer','')}", "url": sr.get("url", ""), "accepted": sr.get("accepted", False), "score": sr.get("score", 0), "answer_count": sr.get("answer_count", 0)})
                elif name_ in ("sofa_question", "sofa_til", "sofa_blueprint"):
                    content_type_map = {"sofa_question": "question", "sofa_til": "til", "sofa_blueprint": "blueprint"}
                    ct = content_type_map.get(name_, "question")
                    sofa_key = f"sofa_{ct}"
                    if sofa_key not in merged:
                        merged[sofa_key] = []
                    merged[sofa_key].extend(result.get("results", []))
                    if result.get("steering"):
                        merged["sofa_steering"] = result["steering"]
                    for sr in (result.get("results", []) or []):
                        flat_items.append({"source": f"sofa_{ct}", "title": sr.get("title", ""), "text": sr.get("body", ""), "url": sr.get("url", "")})
                elif name_ == "hn":
                    merged["hackernews"] = result["results"]
                    for hr in (result.get("results", []) or []):
                        flat_items.append({"source": "hackernews", "title": hr.get("title", ""), "text": hr.get("title", ""), "url": hr.get("url", ""), "points": hr.get("points", 0), "num_comments": hr.get("num_comments", 0)})
                elif name_ == "libraries_io":
                    merged["libraries_io"] = result["results"]
                    for lr in (result.get("results", []) or []):
                        flat_items.append({"source": "libraries_io", "title": lr.get("name", ""), "text": lr.get("description", ""), "url": lr.get("url", "")})
                elif name_ == "npm":
                    merged["npm"] = result["results"]
                    for nr in (result.get("results", []) or []):
                        flat_items.append({"source": "npm", "title": nr.get("name", ""), "text": nr.get("description", ""), "url": nr.get("links", {}).get("npm", "")})
                elif name_ == "crates":
                    merged["crates"] = result["results"]
                    for cr in (result.get("results", []) or []):
                        flat_items.append({"source": "crates", "title": cr.get("name", ""), "text": cr.get("description", ""), "url": cr.get("homepage", "") or cr.get("repository", "")})
                elif name_ == "devdocs":
                    merged["devdocs"] = result.get("results", [])
                elif name_ == "s2_papers":
                    merged["semantic_scholar"] = result.get("results", [])
                    for pr in (result.get("results", []) or []):
                        flat_items.append({"source": "semantic_scholar", "title": pr.get("title", ""), "text": pr.get("abstract", ""), "url": pr.get("url", ""), "citation_count": pr.get("citationCount", 0), "year": pr.get("year"), "venue": pr.get("venue", ""), "tldr": pr.get("tldr", "")})
                elif name_ == "core_papers":
                    merged["core_papers"] = result.get("results", [])
                    for cr in (result.get("results", []) or []):
                        flat_items.append({"source": "core", "title": cr.get("title", ""), "text": cr.get("abstract", ""), "url": cr.get("downloadUrl", "") or "", "year": cr.get("datePublished", "")[:4] if cr.get("datePublished") else None, "authors": ", ".join(cr.get("authors", []))[:200]})
                elif name_ == "openalex":
                    merged["openalex"] = result.get("results", [])
                    for pr in (result.get("results", []) or []):
                        flat_items.append({"source": "openalex", "title": pr.get("title", ""), "text": pr.get("snippet", ""), "url": pr.get("url", ""), "citations": pr.get("citations", 0), "year": pr.get("year"), "doi": pr.get("doi", "")})
                elif name_ == "tavily":
                    merged["tavily"] = result.get("results", [])
                    for tr in (result.get("results", []) or []):
                        flat_items.append({"source": "tavily", "title": tr.get("title", ""), "text": tr.get("snippet", ""), "url": tr.get("url", "")})
                elif name_ == "sourcegraph":
                    merged["sourcegraph"] = result.get("results", [])
                    for sr in (result.get("results", []) or []):
                        flat_items.append({"source": "sourcegraph", "title": sr.get("title", "") or sr.get("file", ""), "text": sr.get("text", ""), "url": sr.get("url", ""), "repo": sr.get("repo", ""), "file": sr.get("file", "")})

            merged["total_raw"] = len(flat_items)

            query_embed = await _embed([query], "query") if flat_items else None
            query_emb = query_embed[0] if query_embed else None
            if query_emb and flat_items:
                texts_to_embed = [fi.get("text", fi.get("title", ""))[:500] for fi in flat_items]
                embeds = await _embed(texts_to_embed, "passage")
                if embeds:
                    for fi, emb in zip(flat_items, embeds):
                        fi["_embedding"] = emb
            # Rank unconditionally. It used to run only when a query embedding
            # came back, so with embeddings unavailable `deduped_results` was
            # never built at all: the canonical response returned an empty
            # `results` list while 18 raw lane results sat next to it, and
            # synthesis had nothing to summarise. _dedup_rank handles a None
            # query embedding (title-only dedup) by design.
            if flat_items:
                deduped = _dedup_rank(flat_items, query_emb)
                deduped = _hybrid_rank(deduped, query)
                merged["deduped_results"] = deduped
                merged["total_deduped"] = len(deduped)
                if not query_emb:
                    merged["ranking"] = ("lexical only: no query embedding was "
                                         "available, so results are deduped and "
                                         "hybrid-ranked without vectors")
            if merged.get("deduped_results"):
                _before_rerank = len(merged["deduped_results"])
                try:
                    merged["deduped_results"] = await _rerank(query, merged["deduped_results"], top_k=min(cnt * 2, 50))
                except Exception as e:
                    logger.warning("reranker failed: %s", e)
                # The reranker prunes to `count*2`, so the pageable pool is
                # smaller than the deduped pool. Say which is which instead of
                # leaving a caller to find `total` smaller than `total_deduped`
                # with no explanation.
                merged["total_before_rerank"] = _before_rerank
                if len(merged["deduped_results"]) < _before_rerank:
                    merged["pool_capped_by"] = ("reranker: kept the best "
                                                f"{len(merged['deduped_results'])} of {_before_rerank} "
                                                "(count*2, max 50). Ask with a bigger count "
                                                "or raw=true for the whole pool.")
            if compact and merged.get("deduped_results"):
                trimmed = []
                for it in merged["deduped_results"][:10]:
                    it = dict(it)
                    if "text" in it and isinstance(it["text"], str):
                        it["text"] = it["text"][:300]
                    if "snippet" in it and isinstance(it["snippet"], str):
                        it["snippet"] = it["snippet"][:300]
                    trimmed.append(it)
                merged["deduped_results"] = trimmed
            if killswitch_active():
                merged["reranker"] = "disabled — results are engine-ranked only (not reranked). " \
                    "Enable with: rm ~/.local/share/reranker-rust/disabled"

            if merged.get("deduped_results") and not raw_mode:
                _SEARCH_ALL_POOL_CACHE[cache_inputs] = (
                    time.monotonic(), [dict(item) for item in merged["deduped_results"]],
                    source_availability, merged["total_raw"])
                for key, value in list(_SEARCH_ALL_POOL_CACHE.items()):
                    if time.monotonic() - value[0] >= _SEARCH_ALL_POOL_TTL:
                        _SEARCH_ALL_POOL_CACHE.pop(key, None)
                while len(_SEARCH_ALL_POOL_CACHE) > 32:
                    _SEARCH_ALL_POOL_CACHE.pop(next(iter(_SEARCH_ALL_POOL_CACHE)))
            pool = merged.get("deduped_results", [])
            total = len(pool)
            if raw_mode:
                # Compatibility mode returns the WHOLE pool. Slicing first and
                # stripping the paging keys afterwards silently returned only the
                # first page to every legacy caller.
                merged["model_status"] = "disabled" if not use_model else merged.get("model_status")
            else:
                page, total, next_offset = _page_pool(pool, offset, page_limit)
                merged["total"] = total
                merged["counts_note"] = ("total = items you can page through; "
                                         "total_deduped = after merge+dedup; "
                                         "total_raw = lane items before merge")
                merged["returned"] = len(page)
                merged["next_offset"] = next_offset
                merged["deduped_results"] = page
                if not use_model:
                    merged["model_status"] = "disabled"
            await _run_synthesis(merged, query, arguments)
            merged["model_calls"] = llm.counts()

            if raw_mode:
                # Compatibility mode preserves the historical exhaustive shape.
                merged.pop("total", None)
                merged.pop("returned", None)
                merged.pop("next_offset", None)
            else:
                merged["results"] = merged.pop("deduped_results", [])
                merged["lane_status"] = _lane_status_map(source_availability)
                merged["sources_note"] = "sources/sources_used are synthesis-only citations"
                if not use_model:
                    merged["sources_used"] = None

            ok = bool(merged.get("total_raw", 0)) or bool(merged.get("results", merged.get("deduped_results")))
            return _res(merged, ok)

        elif name == "papers":
            action = str(arguments.get("action", ""))
            if action == "details":
                r = await get_paper_details(paper_id=str(arguments.get("paper_id", "")))
            elif action == "batch":
                raw = str(arguments.get("paper_ids", ""))
                ids = [x.strip() for x in raw.split(",") if x.strip()]
                r = await get_papers_batch(ids)
            elif action == "core_search":
                r = await search_core_works(query=str(arguments.get("query", "")),
                    limit=int(arguments.get("count", 10)),
                    offset=int(arguments.get("offset", 0)))
            elif action == "citations":
                r = await get_paper_citations(
                    paper_id=str(arguments.get("paper_id", "")),
                    limit=int(arguments.get("count", 20)))
            elif action == "references":
                r = await get_paper_references(
                    paper_id=str(arguments.get("paper_id", "")),
                    limit=int(arguments.get("count", 20)))
            elif action == "recommendations":
                r = await get_paper_recommendations(
                    paper_id=str(arguments.get("paper_id", "")),
                    limit=int(arguments.get("count", 10)))
            elif action == "author_search":
                r = await search_authors(
                    query=str(arguments.get("query", "")),
                    limit=int(arguments.get("count", 10)))
            elif action == "author_papers":
                r = await get_author_papers(
                    author_id=str(arguments.get("author_id", "")),
                    limit=int(arguments.get("count", 10)))
            elif action == "autocomplete":
                r = await autocomplete_papers(
                    query=str(arguments.get("query", "")))
            elif action == "author_by_id":
                r = await s2_author_by_id(author_id=str(arguments.get("author_id","")))
            elif action == "bulk_search":
                raw = str(arguments.get("paper_ids",""))
                ids = [x.strip() for x in raw.split(",") if x.strip()]
                r = await s2_bulk_search(ids)
            elif action == "recommendations_negatives":
                pos_raw = str(arguments.get("positive_ids",""))
                pos_ids = [x.strip() for x in pos_raw.split(",") if x.strip()]
                neg_raw = str(arguments.get("negative_ids",""))
                neg_ids = [x.strip() for x in neg_raw.split(",") if x.strip()]
                r = await s2_recommendations_with_negatives(pos_ids, neg_ids or None,
                    limit=int(arguments.get("count",10)))
            elif action == "arxiv_search":
                r = await _arxiv_search(str(arguments.get("query", "")),
                                        min(int(arguments.get("count", 10)), 50))
            else:
                r = await _papers_search(
                    query=str(arguments.get("query", "")),
                    limit=int(arguments.get("count", 10)),
                    year=str(arguments.get("year", "")),
                    fields_of_study=str(arguments.get("fields_of_study", "")),
                    open_access=bool(arguments.get("open_access", False)),
                    offset=int(arguments.get("offset", 0)),
                )
            return _res(r, r.get("success", False))

        elif name == "searchcode":
            action = str(arguments.get("action", ""))
            repo = str(arguments.get("repository", ""))
            # Accept owner/repo shorthand; strip gh:/github: prefixes
            if repo.startswith(("gh:", "github:")):
                repo = repo.split(":", 1)[1]
            if repo and not repo.startswith("http") and "/" in repo:
                repo = f"https://github.com/{repo}"
            if not repo:
                return _res({"error": "repository is required for searchcode — pass repository='https://github.com/owner/repo' or 'owner/repo'. Use action=analyze for a first look at a repo."}, False)
            if action == "analyze":
                r = await searchcode_analyze(
                    repo, language=str(arguments.get("language", "")),
                    path=str(arguments.get("path", "")),
                    detail_level=str(arguments.get("detail_level", "summary")))
            elif action == "search":
                r = await searchcode_search(
                    repo, query=str(arguments.get("query", "")),
                    max_results=int(arguments.get("max_results", 10)),
                    context_lines=int(arguments.get("context_lines", 2)),
                    case_sensitive=bool(arguments.get("case_sensitive", False)))
            elif action == "findings":
                r = await searchcode_findings(
                    repo, path=str(arguments.get("path", "")),
                    severity=str(arguments.get("severity", "")),
                    category=str(arguments.get("category", "")),
                    max_results=int(arguments.get("max_results", 10)))
            elif action == "file_tree":
                r = await searchcode_file_tree(
                    repo, path_filter=str(arguments.get("path", "")),
                    query=str(arguments.get("query", "")))
            elif action == "get_file":
                r = await searchcode_get_file(
                    repo, path=str(arguments.get("path", "")),
                    symbol_name=str(arguments.get("symbol_name", "")),
                    start_line=int(arguments.get("start_line", 1)),
                    end_line=int(arguments.get("end_line", 0)))
            else:
                return _res({"error": f"unknown searchcode action: {action}"}, False)
            return _res(r, r.get("success", False))

        elif name == "code_search":
            query = str(arguments.get("query", ""))
            target = str(arguments.get("target", ""))
            source = str(arguments.get("source", ""))
            lang = str(arguments.get("lang", ""))
            limit = int(arguments.get("limit", 10))
            if target:
                # Package-scoped search via PkgSeer (npm/pypi/crates).
                r = await pkgseer_search(query=query, target=target,
                                         source=source, lang=lang, limit=limit)
                return _res(r, r.get("success", False))
            # No target: global public-repo search. grep.app MCP is primary
            # (keyless, <1s, bypasses the REST bot-wall); Sourcegraph second.
            # PkgSeer is NOT called here: its GraphQL search requires a
            # registry+name target, so an unscoped call always errors out and
            # used to surface as a phantom "failed" lane. Reported as skipped
            # instead, so a caller sees exactly which lanes actually ran.
            gm_task = grep_mcp_search(query, language=[lang] if lang else None,
                                      timeout=30)
            sg_task = search_sourcegraph(query, lang=lang, count=limit)
            gm, sg = await asyncio.gather(gm_task, sg_task,
                                          return_exceptions=True)
            gm = {} if isinstance(gm, BaseException) else gm
            sg = {} if isinstance(sg, BaseException) else sg
            pk = {"success": False, "skipped": True,
                  "summary": "skipped: PkgSeer needs target=<registry>:<name>"}
            gm_results = [{"source": "grep-mcp", "repo": h.get("repo", ""),
                           "file": h.get("file", ""), "url": h.get("url", ""),
                           "title": f"{h.get('repo', '')}: {h.get('file', '')}",
                           "matches": h.get("matches", []),
                           "text": "; ".join(m.get("preview", "")
                                             for m in h.get("matches", [])[:3]),
                           "language": lang or ""}
                          for h in (gm.get("hits", []) if gm.get("success") else [])]
            sg_results = sg.get("results", []) if sg.get("success") else []
            pk_results = pk.get("results", []) if pk.get("success") else []
            if source:
                pk_results = [x for x in pk_results
                              if str(x.get("source", "")).lower() == source.lower()
                              or not x.get("source")]
            if lang:
                sg_results = [x for x in sg_results
                              if not x.get("language")
                              or str(x.get("language", "")).lower() == lang.lower()]
            combined = gm_results + sg_results + pk_results
            if not (gm.get("success") or sg.get("success") or pk.get("success")):
                return _res({"success": False,
                             "error": gm.get("error", "") or sg.get("error", "") or pk.get("error", "") or "all code lanes failed",
                             "lanes": {"grep-mcp": gm.get("error", "ok") if not gm.get("success") else "ok",
                                         "sourcegraph": sg.get("error", "ok") if not sg.get("success") else "ok",
                                         "pkgseer": pk.get("error", "ok") if not pk.get("success") else "ok"},
                             "lane_status": {"grep-mcp": _availability_status(gm),
                                             "sourcegraph": _availability_status(sg),
                                             "pkgseer": _availability_status(pk)},
                             "truncated": False}, False)
            out = {"success": True, "results": combined[:limit],
                   "total": len(combined),
                   "truncated": len(combined) > limit,
                   "lanes": {"grep-mcp": len(gm_results),
                             "sourcegraph": len(sg_results),
                             "pkgseer": len(pk_results)},
                   "lane_status": {"grep-mcp": _availability_status(gm),
                                   "sourcegraph": _availability_status(sg),
                                   "pkgseer": _availability_status(pk)}}
            # Both global lanes narrow a long query until something matches.
            # Say so, so a caller does not mistake loose hits for exact ones.
            if gm.get("query_relaxed") or sg.get("query_relaxed"):
                out["query_relaxed"] = True
                out["query_requested"] = query
                out["queries_used"] = {k: v.get("query", "")
                                       for k, v in (("grep-mcp", gm),
                                                    ("sourcegraph", sg))
                                       if v.get("query_relaxed")}
            return _res(out, True)

        elif name == "code_files":
            spec = str(arguments.get("spec", ""))
            # Try jsDelivr first for npm (faster, no auth)
            if spec.startswith("npm:") or ":" not in spec:
                jr = await jsdelivr_list_files(spec)
                if jr.get("success"):
                    return _res(jr)
            r = await pkgseer_code_files(
                spec=spec,
                path_prefix=str(arguments.get("path_prefix", "")),
            )
            return _res(r, r.get("success", False))

        elif name == "code_read":
            spec = str(arguments.get("spec", ""))
            path = str(arguments.get("path", ""))
            # Try jsDelivr CDN first for npm (faster, CDN-served)
            if spec.startswith("npm:") or ":" not in spec:
                jr = await jsdelivr_read_file(spec, path)
                if jr.get("success"):
                    out = dict(jr)
                    out.setdefault("truncated", False)
                    if "total_chars" in out and "original_length" not in out:
                        out["original_length"] = out.get("total_chars")
                    return _res(out)
            r = await pkgseer_code_read(
                spec=spec,
                path=path,
            )
            if isinstance(r, dict) and r.get("success"):
                out = dict(r)
                # Surface truncation when the reader returned a partial slice.
                total_lines = out.get("totalLines", out.get("total_lines"))
                end_line = out.get("endLine", out.get("end_line"))
                start_line = out.get("startLine", out.get("start_line"))
                if total_lines is not None and end_line is not None:
                    try:
                        out["truncated"] = int(end_line) < int(total_lines)
                    except (TypeError, ValueError):
                        out.setdefault("truncated", False)
                    if out.get("truncated"):
                        try:
                            out["next_offset"] = int(end_line) + 1
                        except (TypeError, ValueError):
                            pass
                else:
                    out.setdefault("truncated", out.get("truncated", False))
                if "original_length" not in out:
                    if total_lines is not None:
                        out["original_length"] = total_lines
                    elif "total_chars" in out:
                        out["original_length"] = out.get("total_chars")
                if "truncated" not in out:
                    out["truncated"] = False
                return _res(out, r.get("success", False))
            return _res(r, r.get("success", False) if isinstance(r, dict) else False)

        elif name == "enrich":
            query = str(arguments.get("query", ""))
            raw_results = arguments.get("results", [])
            top_k = int(arguments.get("top_k", 20))
            max_fetch = int(arguments.get("max_fetch_size", 50))
            include_html = bool(arguments.get("include_html", False))
            if not raw_results or not isinstance(raw_results, list):
                return _res({"error": "results must be a non-empty list"}, False)
            r = await enrich_results(query, raw_results, top_k=top_k,
                                     max_fetch_size=max_fetch, max_urls=int(arguments.get("max_urls", 5)),
                                     max_chars=int(arguments.get("max_chars", 4000)),
                                     include_html=include_html)
            return _res(r, r.get("success", False))

        elif name == "analyze":
            repo_str = str(arguments.get("repository", ""))
            r = await analyze_repo(repo_str)
            return _res(r, r.get("success", False))


        else:
            return _res({"error": f"unknown tool: {name}"}, False)

    except asyncio.CancelledError:
        raise
    except ValueError as e:
        return _res({"error": str(e)}, False)
    except KeyError as e:
        return _res({"error": f"Missing required argument: {e}"}, False)
    except TypeError as e:
        return _res({"error": str(e)}, False)
    except RuntimeError as e:
        return _res({"error": str(e)}, False)
    except Exception as e:
        return _res({"error": f"{type(e).__name__}: {e}"}, False)
    except BaseException as e:
        return _res({"error": f"handler interrupted: {type(e).__name__}"}, False)


server = Server("codesearch", instructions=INSTRUCTIONS,
    on_list_tools=handle_list_tools,
    on_call_tool=handle_call_tool,
)


async def _parent_watchdog():
    import os
    while True:
        await asyncio.sleep(2)
        if os.getppid() == 1:
            import sys
            sys.exit(0)

async def main():
    asyncio.create_task(_parent_watchdog())
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await close_http_client()


if __name__ == "__main__":
    asyncio.run(main())


def cli_main():
    """Console-script entry point (sync wrapper around the async main).

    Used by the packaged distribution: `codesearch-mcp` on PATH, and by MCP
    clients that launch the module as a stdio server.
    """
    import asyncio
    asyncio.run(main())
