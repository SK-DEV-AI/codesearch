"""`structuredContent` is additive and can never disagree with the text block.

Every result keeps its exact text payload; successful calls mirror that payload
as structured content, and failed calls carry the uniform
{success, error, fix, detail} envelope. Declared schemas are validated against
both a success and an error shape, because a strict client validates error
results against the declared schema too.
"""

import asyncio
import json

import jsonschema

import server


def test_output_schema_only_on_stable_tools():
    listed = asyncio.run(server.handle_list_tools(None, None))
    schemas = {t.name: t.output_schema for t in listed.tools}
    assert schemas["ping"] is not None
    assert schemas["search_package"] is not None
    assert schemas["vulns"] is not None
    # doctor has no `success` discriminator in its success payload, and
    # search_all's per-lane arrays change per release: no schema, by design.
    assert schemas["doctor"] is None
    assert schemas["search_all"] is None


def test_success_structured_content_mirrors_the_text_payload():
    payload = {"success": True, "name": "express", "versions": ["4.18.2"],
               "total": 1}
    result = server._result(payload, is_error=False)
    assert result.is_error is False
    assert json.loads(result.content[0].text) == payload
    assert result.structured_content == payload
    jsonschema.validate(result.structured_content, server._SEARCH_PACKAGE_OUTPUT_SCHEMA)


def test_error_envelope_is_uniform_and_leaves_text_untouched():
    payload = {"success": False, "error": "purl required", "hint": "pass a purl"}
    result = server._result(payload, is_error=True)
    assert result.is_error is True
    assert json.loads(result.content[0].text) == payload
    structured = result.structured_content
    assert set(structured) == {"success", "error", "fix", "detail"}
    assert structured["success"] is False
    assert structured["error"] == "purl required"
    assert structured["fix"] == "pass a purl"
    assert structured["detail"] == payload
    for schema in (server._PING_OUTPUT_SCHEMA,
                   server._SEARCH_PACKAGE_OUTPUT_SCHEMA,
                   server._VULNS_OUTPUT_SCHEMA):
        jsonschema.validate(structured, schema)


def test_missing_action_is_a_structured_error_through_the_handler():
    class Params:
        name = "search_package"
        arguments = {}

    result = asyncio.run(server.handle_call_tool(None, Params()))
    assert result.is_error is True
    text_payload = json.loads(result.content[0].text)
    assert text_payload["success"] is False
    assert result.structured_content["success"] is False
    assert result.structured_content["error"] == text_payload["error"]
    assert result.structured_content["detail"] == text_payload
    jsonschema.validate(result.structured_content,
                        server._SEARCH_PACKAGE_OUTPUT_SCHEMA)
