"""Skills and plugins.

skill  = instructions in Markdown. Only name + description sit in the system prompt;
         the body is loaded on demand with the load_skill tool.
plugin = a new callable tool: Python that runs in the sandbox, or an HTTPS GET template.

The model can only PROPOSE them (status 'draft'). Approval exists solely as an HTTP endpoint
used by the UI, never as a tool, so injected text cannot grant itself new abilities.
"""
import json
import re

import jsonschema

from . import db, files, safe_http, sandbox

NAME = re.compile(r"[a-z][a-z0-9_]{2,39}")
PREFIX = "plugin_"


def _common(name, description):
    if not NAME.fullmatch(name or ""):
        raise ValueError("name must match [a-z][a-z0-9_]{2,39}")
    if not 5 <= len(description or "") <= 500:
        raise ValueError("description must be 5-500 characters")


def propose_skill(uid, name, description, instructions):
    _common(name, description)
    if not 10 <= len(instructions or "") <= 20_000:
        raise ValueError("instructions must be 10-20000 characters")
    return db.add_extension(uid, "skill", name, description, {"instructions": instructions})


def parse_schema(text):
    if len(text) > 8000 or "$ref" in text or "$dynamicRef" in text:
        raise ValueError("schema too large or uses $ref")
    try:
        schema = json.loads(text)
        jsonschema.Draft202012Validator.check_schema(schema)
    except (json.JSONDecodeError, jsonschema.SchemaError) as e:
        raise ValueError(f"invalid parameters schema: {str(e)[:300]}") from None
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("parameters schema must have type 'object'")
    schema.setdefault("properties", {})
    return schema


def validate_args(schema, args):
    try:
        jsonschema.Draft202012Validator(schema).validate(args)
    except jsonschema.ValidationError as e:
        raise ValueError(f"invalid arguments: {e.message[:300]}") from None


def check_template(url, schema):
    host_part = url.split("/", 3)[2] if url.count("/") >= 2 else ""
    if "{" in host_part or "}" in host_part:
        raise ValueError("placeholders are not allowed in the host")
    names = set(re.findall(r"{(\w+)}", url))
    if not names <= set(schema["properties"]) or not names <= set(schema.get("required", [])):
        raise ValueError("every {placeholder} must be a required property")
    safe_http.check_url(re.sub(r"{\w+}", "x", url))


async def propose_plugin(uid, cid, name, description, runtime, parameters_json, source, test_args_json):
    """Validates and test-runs a plugin before a human is asked to approve it."""
    _common(name, description)
    if db.one("SELECT 1 FROM extensions WHERE name=%s AND user_id=%s", name, uid):
        raise ValueError(f"name '{name}' already exists; pick another name")
    if not source or len(source) > 20_000:
        raise ValueError("source must be 1-20000 characters")
    schema = parse_schema(parameters_json)
    try:
        test_args = json.loads(test_args_json)
    except json.JSONDecodeError:
        raise ValueError("test_args_json is not valid JSON") from None
    validate_args(schema, test_args)
    spec = {"runtime": runtime, "parameters": schema, "source": source}
    test = None
    if runtime == "http":
        # Not test-called: no request leaves the machine before the user approves the host.
        check_template(source, schema)
    elif runtime == "python":
        test, _ = await run_plugin(cid, spec, test_args)
        if test["exit_code"] != 0:
            raise ValueError(f"plugin test run failed: {test['stderr'][-1500:]}")
    else:
        raise ValueError("runtime must be 'python' or 'http'")
    return db.add_extension(uid, "plugin", name, description, spec), test


async def run_plugin(cid, spec, args):
    """Returns (result for the model, new files)."""
    validate_args(spec["parameters"], args)
    if spec["runtime"] == "http":
        return await safe_http.get(safe_http.fill(spec["source"], args)), {}
    code = (spec["source"] + "\n\nimport json as _json\n"
            f"print(_json.dumps(run(**_json.loads({json.dumps(args)!r})), ensure_ascii=False, default=str))\n")
    r = await sandbox.run_python(code, {p.name: p.read_bytes() for p in files.list_files(cid)})
    return r, r.pop("files")
