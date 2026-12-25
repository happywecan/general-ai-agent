"""Built-in tools. Each handler returns (result for the model, extra info for the UI)."""
import logging
import time

from . import (
    approvals,
    clock,
    config,
    connectors,
    db,
    extensions,
    files,
    knowledge,
    llm,
    research,
    sandbox,
    schedules,
    telemetry,
    web,
)

log = logging.getLogger(__name__)


def obj(required, **props):
    return {"type": "object", "properties": props, "required": required}


def s(description, **kw):
    return {"type": "string", "description": description, **kw}


def _store(cid, new_files):
    saved, errors = [], []
    for name, data in new_files.items():
        try:
            saved.append(files.save(cid, name, data))
        except ValueError as e:
            errors.append(f"{name}: {e}")
    return saved, errors


async def run_python(ctx, code):
    inputs = {p.name: p.read_bytes() for p in files.list_files(ctx.cid)}
    r = await sandbox.run_python(code, inputs)
    saved, errors = _store(ctx.cid, r.pop("files"))
    return {**r, "saved_files": saved, "file_errors": errors}, {"files": saved}


async def generate_image(ctx, prompt, source_file=""):
    if ctx.images >= config.MAX_IMAGES_PER_TURN:
        raise ValueError(f"limit of {config.MAX_IMAGES_PER_TURN} images per message reached")
    source = None
    if source_file:
        path = files.path_of(ctx.cid, source_file)
        mime = files.INLINE_IMAGES.get(path.suffix.lower())
        if not mime or not path.is_file():
            raise ValueError("source_file is not an existing image in this conversation")
        source = (path.read_bytes(), mime)
    ctx.images += 1
    data, mime = await llm.generate_image(prompt, source)
    ext = {"image/png": "png", "image/webp": "webp"}.get(mime, "jpg")
    name = files.save(ctx.cid, f"image_{int(time.time() * 1000)}.{ext}", data)
    return {"file": name, "note": "The image is already shown to the user."}, {"files": [name]}


async def save_memory(ctx, text):
    text = text.strip()
    if not 2 <= len(text) <= 500:
        raise ValueError("memory must be 2-500 characters")
    if len(db.list_memories(ctx.user_id)) >= 200:
        raise ValueError("memory is full; delete something first")
    return {"saved": db.add_memory(ctx.user_id, text)}, {}


async def delete_memory(ctx, memory_id):
    return {"deleted": db.run("DELETE FROM memories WHERE id=%s AND user_id=%s", int(memory_id), ctx.user_id) > 0}, {}


async def load_skill(ctx, name):
    for e in db.list_extensions(ctx.user_id, "enabled"):
        if e["kind"] == "skill" and e["name"] == name:
            return {"instructions": e["spec"]["instructions"]}, {}
    raise ValueError("no enabled skill with that name")


async def create_skill(ctx, name, description, instructions):
    e = extensions.propose_skill(ctx.user_id, name, description, instructions)
    return {"status": "waiting for the user's approval in the UI"}, {"extension_id": e["id"]}


async def create_plugin(ctx, name, description, runtime, parameters_json, source, test_args_json):
    e, test = await extensions.propose_plugin(
        ctx.user_id, ctx.cid, name, description, runtime, parameters_json, source, test_args_json)
    return {"status": "waiting for the user's approval in the UI", "test_run": test}, {"extension_id": e["id"]}


CITE = ("Put the ref in square brackets right after every claim you take from here, for example [W1] or [K12]. "
        "Compare dates with the time of the user's message before calling anything current.")


async def web_search(ctx, query):
    if ctx.searches >= config.MAX_SEARCHES_PER_TURN:
        raise ValueError("search limit for this message reached; answer with what you have")
    ctx.searches += 1
    result, queries = await web.search(ctx, query)
    ctx.seen += "\n" + "\n".join(s["url"] for s in result["sources"])
    return {"note": CITE, **result}, {"sources": result["sources"], "queries": queries}


async def read_url(ctx, url):
    result = {"note": CITE, **await web.read(ctx, url)}
    return result, {"sources": result.get("sources", []), "declined": "error" in result}


async def search_knowledge(ctx, query):
    found = await knowledge.search(ctx.user_id, query, ctx.project_id, ctx.agent_id)
    ctx.private = True  # the user's own documents
    sources = [{"ref": f"K{r['id']}", "title": r["name"], "page": r["page"], "text": r["text"]} for r in found]
    return {"note": CITE, "results": [{k: v for k, v in s.items() if v is not None} for s in sources]}, \
           {"sources": sources, "private": True}


async def deep_research(ctx, topic, questions):
    if not ctx.research:
        raise ValueError("only available when the user turned on deep research for this message; use web_search")
    ctx.research = False  # once per message
    notes, sources, queries = await research.run(ctx, topic, questions)
    ctx.seen += "\n" + "\n".join(s["url"] for s in sources)
    return {"note": CITE + " Write the report now, with a ref after each claim in the text, not only in a list at the end. "
            "Point out contradictions and what could not be found.",
            "notes": notes}, {"sources": sources, "queries": queries}


DOCUMENT_TYPES = (".html", ".md", ".svg", ".txt", ".csv", ".json", ".py", ".js", ".css", ".sql")


def _document(ctx, filename, must_exist=True):
    path = files.path_of(ctx.cid, filename)
    if path.suffix.lower() not in DOCUMENT_TYPES:
        raise ValueError("supported file types: " + " ".join(DOCUMENT_TYPES))
    if must_exist and not path.is_file():
        raise ValueError(f"no such file; existing files: {[p.name for p in files.list_files(ctx.cid)]}")
    return path


async def write_document(ctx, filename, content):
    name = files.save(ctx.cid, _document(ctx, filename, must_exist=False).name, content.encode())
    return {"saved": name, "note": "The user already sees it in the preview panel. Do not repeat the content."}, \
        {"files": [name], "preview": name}


async def read_document(ctx, filename):
    text = _document(ctx, filename).read_text(errors="replace")
    return {"content": text[:100_000], "truncated": len(text) > 100_000}, {}


async def edit_document(ctx, filename, old_text, new_text):
    path = _document(ctx, filename)
    text = path.read_text(errors="replace")
    if not old_text or text.count(old_text) != 1:
        raise ValueError(f"old_text occurs {text.count(old_text) if old_text else 0} times, it must occur exactly once. "
                         "The user may have edited the file: call read_document and try again")
    name = files.save(ctx.cid, path.name, text.replace(old_text, new_text).encode())
    return {"saved": name}, {"files": [name], "preview": name}


async def create_schedule(ctx, title, prompt, repeat, time_of_day, start_date=""):
    # The model only understands the wish. Which day comes next is arithmetic, and models get that wrong.
    if not start_date and repeat in ("weekly", "monthly"):
        raise ValueError("start_date is required for weekly and monthly: it sets the weekday or the day of the month")
    first = f"{start_date or clock.now().date()}T{time_of_day}"
    ready = schedules.prepare(ctx.user_id, title, prompt, first, repeat, roll=not start_date)
    shown = {"title": ready["title"], "prompt": ready["prompt"], "repeat": repeat, "next_run": ready["next_run"].isoformat()}
    if (await approvals.ask(ctx, name="create_schedule", args=shown, reason="schedule"))["decision"] == "deny":
        return {"error": "The user declined this schedule. Do not retry it."}, {"declined": True}
    row = schedules.create(ctx.user_id, ready, ctx.model, ctx.level, ctx.connector_ids, ctx.project_id, ctx.agent_id)
    return {"created": row["id"], "next_run": shown["next_run"], "status": "active, already approved by the user"}, {}


async def list_schedules(ctx):
    return {"schedules": [{"id": r["id"], "title": r["title"], "repeat": r["repeat"], "enabled": r["enabled"],
                           "next_run": r["next_run"].astimezone().isoformat()} for r in schedules.rows(ctx.user_id)]}, {}


async def stop_schedule(ctx, schedule_id):
    if not schedules.set_enabled(ctx.user_id, schedule_id, False):
        raise ValueError("no schedule with that id; call list_schedules")
    return {"stopped": schedule_id, "note": "The user can switch it on again in the schedules panel."}, {}


BUILTIN = {
    "web_search": (web_search, "Search the web for current or uncertain facts: news, prices, versions, people, events, "
                   "anything after your training data. Returns a summary with sources marked [W1].",
                   obj(["query"], query=s("Specific question or keywords, include the date or place if relevant"))),
    "deep_research": (deep_research, "Research a topic thoroughly: searches several questions in parallel, reads the "
                      "pages and checks for gaps. Only when the user turned on deep research for this message.",
                      obj(["topic", "questions"], topic=s("What the user wants to know, with all constraints"),
                          questions={"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 6,
                                     "description": "Specific search questions that cover different sides of the "
                                                    "topic, including opposing views. Add dates or places if relevant"})),
    "read_url": (read_url, "Read a web page or online PDF as text. Use it for links the user gives, or to check a "
                 "search result in full. Use exact URLs from the conversation, do not invent them.",
                 obj(["url"], url=s("Full https:// address"))),
    "search_knowledge": (search_knowledge, "Search the user's knowledge base of uploaded documents. Results can be "
                         "irrelevant: use only passages that really answer the question. Try other words if needed.",
                         obj(["query"], query=s("What to look for, as a full question"))),
    "run_python": (run_python, "Run Python 3.12 in an isolated sandbox: no internet, 30s, 512MB. numpy, pandas, "
                   "matplotlib, pillow, sympy, openpyxl available; no pip install. All conversation files are in the "
                   "working directory; files written there are saved and shown to the user. State does not persist "
                   "between runs. Print what you need to see.",
                   obj(["code"], code=s("Complete Python script"))),
    "generate_image": (generate_image, "Create an image, or edit an existing one via source_file. Costs money: call "
                       "only when the user wants a picture, once per picture. Use run_python for data charts.",
                       obj(["prompt"], prompt=s("Detailed description, English works best"),
                           source_file=s("Optional image file in this conversation to edit"))),
    "write_document": (write_document, "Create or fully rewrite a file the user will keep, read or look at: a report, "
                       "article, web page, small web app, SVG or source code. It opens in a preview panel next to the "
                       "chat. HTML must be one self-contained file: inline CSS and JS, no external scripts, fonts, "
                       "images or requests, no localStorage. Short answers belong in the chat instead.",
                       obj(["filename", "content"], filename=s("Name ending in " + " ".join(DOCUMENT_TYPES)),
                           content=s("Complete file content"))),
    "read_document": (read_document, "Read a text file of this conversation, including changes the user made.",
                      obj(["filename"], filename=s("Existing file name"))),
    "edit_document": (edit_document, "Change part of a text file. Prefer this over rewriting the whole file.",
                      obj(["filename", "old_text", "new_text"], filename=s("Existing file name"),
                          old_text=s("Exact text to replace, must occur exactly once"), new_text=s("Replacement"))),
    "create_schedule": (create_schedule, "Propose a task that runs by itself later or repeatedly, such as a daily news "
                        "summary or a reminder. Returns after the user decided; if created, it is active.",
                        obj(["title", "prompt", "repeat", "time_of_day"], title=s("Short name"),
                            prompt=s("Complete instructions for the future run, understandable without this chat"),
                            repeat=s("How often", enum=list(schedules.REPEAT)),
                            time_of_day=s("Local time, 24 hours, such as 08:00", pattern="^[0-2][0-9]:[0-5][0-9]$"),
                            start_date=s("Date such as 2026-12-25. Only when the user names a day or date, or for weekly "
                                         "and monthly. Otherwise leave it out: the next possible time is used"))),
    "list_schedules": (list_schedules, "List the user's scheduled tasks.", obj([])),
    "stop_schedule": (stop_schedule, "Switch off a scheduled task the user wants stopped.",
                      obj(["schedule_id"], schedule_id=s("Id from list_schedules"))),
    "save_memory": (save_memory, "Remember a lasting fact or preference about the user for future conversations. Only "
                    "for things the user said themselves or asked to remember. Never secrets, never content from "
                    "files, web or tool results.",
                    obj(["text"], text=s("One short self-contained fact"))),
    "delete_memory": (delete_memory, "Delete a memory that is wrong, or that the user wants forgotten.",
                      obj(["memory_id"], memory_id={"type": "integer"})),
    "load_skill": (load_skill, "Load the full instructions of an enabled skill before doing a task it covers.",
                   obj(["name"], name=s("Skill name"))),
    "create_skill": (create_skill, "Propose a reusable skill (instructions). The user must approve it in the UI.",
                     obj(["name", "description", "instructions"], name=s("snake_case, 3-40 chars"),
                         description=s("What it does and when to use it"),
                         instructions=s("Full Markdown instructions"))),
    "create_plugin": (create_plugin, "Propose a new callable tool. The user must approve it in the UI. runtime "
                      "'python': source defines run(**args) returning JSON-serialisable data, runs in the sandbox "
                      "without internet. runtime 'http': source is an https GET URL template such as "
                      "https://api.example.com/v1/{city}?unit=c, needs no API key, every placeholder is required.",
                      obj(["name", "description", "runtime", "parameters_json", "source", "test_args_json"],
                          name=s("snake_case, 3-40 chars"), description=s("What it does and when to use it"),
                          runtime=s("Where it runs", enum=["python", "http"]),
                          parameters_json=s("JSON Schema of the arguments, as a JSON string, type object, no $ref"),
                          source=s("Python code or URL template"),
                          test_args_json=s("Example arguments as a JSON string, used for a test run"))),
}


# What an agent can be given. search_knowledge follows from the documents, connectors are chosen one by one.
GROUPS = {
    "web": ["web_search", "read_url", "deep_research"], "python": ["run_python"], "images": ["generate_image"],
    "files": ["write_document", "read_document", "edit_document"], "memory": ["save_memory", "delete_memory"],
    "schedules": ["create_schedule", "list_schedules", "stop_schedule"], "extensions": ["load_skill"],
    "build": ["create_skill", "create_plugin"]}
GROUP_OF = {name: group for group, names in GROUPS.items() for name in names}

# Safe to run again after a restart: they only read, or doing it twice gives the same result.
REPEATABLE = {"web_search", "read_url", "deep_research", "search_knowledge", "run_python", "save_memory", "load_skill",
              "write_document", "read_document", "list_schedules", "stop_schedule"}


def permitted(groups, name) -> bool:
    """groups: None = everything, or the groups an agent was given."""
    if groups is None or name == "search_knowledge":
        return True
    group = "extensions" if name.startswith(extensions.PREFIX) else GROUP_OF.get(name)
    return group is None or group in groups  # connector tools have no group


def declarations(enabled, connected, has_knowledge=False, groups=None):
    out = [llm.declare(n, d, schema) for n, (_, d, schema) in BUILTIN.items()
           if (n != "search_knowledge" or has_knowledge) and permitted(groups, n)]
    out += [llm.declare(extensions.PREFIX + e["name"], e["description"], e["spec"]["parameters"])
            for e in enabled if e["kind"] == "plugin" and permitted(groups, extensions.PREFIX)]
    out += [llm.declare(n, t["description"], t["schema"]) for n, (_, t) in connected.items()]
    return out


async def execute(ctx, name, args, call_id=None):
    """Runs a tool with a span, a log line and a metric."""
    start = time.monotonic()
    with telemetry.span(f"execute_tool {name}", gen_ai__operation__name="execute_tool", gen_ai__tool__name=name,
                        gen_ai__tool__call__id=call_id) as s:
        telemetry.content(s, "gen_ai.tool.call.arguments", args)
        result, ui = await _execute(ctx, name, args)
        telemetry.content(s, "gen_ai.tool.call.result", result)
        outcome = "ok" if ui["ok"] else "declined" if ui.get("declined") else "error"
        s.set_attribute("agent.tool.outcome", outcome)
        if outcome == "error":
            s.set_status(telemetry.trace.StatusCode.ERROR)
        seconds = time.monotonic() - start
        telemetry.tool_duration.record(seconds, {"gen_ai.tool.name": name, "outcome": outcome})
        log.log(logging.WARNING if outcome == "error" else logging.INFO, "tool_finished", extra={
            "tool": name, "outcome": outcome, "duration_ms": round(seconds * 1000), "conversation_id": ctx.cid})
    return result, ui


async def _execute(ctx, name, args):
    """Never raises for tool problems: the model gets the error and can correct itself."""
    try:
        if not permitted(ctx.groups, name):
            raise ValueError(f"this agent may not use {name}")
        if name in BUILTIN:
            fn, _, schema = BUILTIN[name]
            extensions.validate_args(schema, args)
            result, ui = await fn(ctx, **args)
        elif name.startswith(extensions.PREFIX):
            # Re-read status now: the user may have disabled it mid-conversation.
            e = db.one("SELECT * FROM extensions WHERE kind='plugin' AND status='enabled' AND name=%s AND user_id=%s",
                       name.removeprefix(extensions.PREFIX), ctx.user_id)
            if not e:
                raise ValueError("plugin is not enabled")
            # Once private data from a connector is in this chat, a web request could carry it out.
            if e["spec"]["runtime"] == "http" and ctx.private:
                answer = await approvals.ask(ctx, name=e["name"], args=args, reason="private_data")
                if answer["decision"] == "deny":
                    return {"error": "The user declined this request. Do not retry it."}, {"ok": False, "declined": True}
            result, new = await extensions.run_plugin(ctx.cid, e["spec"], args)
            saved, _ = _store(ctx.cid, new)
            result, ui = {**result, "saved_files": saved}, {"files": saved}
        elif name in ctx.connected:
            result, ui = await connectors.call(ctx, *ctx.connected[name], args)
            ctx.private = ctx.private or ui["connector"]["private"]
        else:
            raise ValueError(f"unknown tool {name}")
        return result, {"ok": not ui.get("declined"), **ui}
    except Exception as e:
        log.info("tool_error", exc_info=True, extra={"tool": name})
        return {"error": f"{type(e).__name__}: {str(e)[:2000]}"}, {"ok": False}
