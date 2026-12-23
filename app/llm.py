"""The only module that talks to Gemini. Swap this file to support another provider."""
from datetime import datetime
from functools import lru_cache

from google import genai
from google.genai import types as T

from . import config, telemetry


@lru_cache(maxsize=1)
def client() -> genai.Client:
    if not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing from .env")
    return genai.Client(api_key=config.GEMINI_API_KEY, http_options=T.HttpOptions(
        timeout=120_000, retry_options=T.HttpRetryOptions(attempts=3)))


def declare(name, description, schema) -> T.FunctionDeclaration:
    return T.FunctionDeclaration(name=name, description=description, parameters_json_schema=schema)


async def stream(model, level, system, contents, declarations):
    cfg = T.GenerateContentConfig(
        system_instruction=system,
        tools=[T.Tool(function_declarations=declarations)],
        automatic_function_calling=T.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=T.ThinkingConfig(thinking_level=level, include_thoughts=True),
    )
    async for chunk in await client().aio.models.generate_content_stream(
            model=model, contents=contents, config=cfg):
        yield chunk


SEARCH_PROMPT = """Current time: {now:%A %Y-%m-%d %H:%M UTC%z}.
Search the web and report what the sources say about the question.
- Give the full date, including the year, for every fact. Check it: pages from the same day of an earlier year \
are a common trap, and an event later than the current time cannot have happened yet.
- If nothing matches the requested date, say that clearly and give the latest real information with its date.
Question: {query}"""


async def google_search(ctx, query):
    model = config.SEARCH_MODEL
    r = await client().aio.models.generate_content(
        model=model, contents=SEARCH_PROMPT.format(now=datetime.now().astimezone(), query=query),
        config=T.GenerateContentConfig(tools=[T.Tool(google_search=T.GoogleSearch())]))
    if u := r.usage_metadata:
        price_in, price_out = config.MODELS[model]["price"]
        ctx.extra_cost += ((u.prompt_token_count or 0) * price_in + (
            (u.candidates_token_count or 0) + (u.thoughts_token_count or 0)) * price_out) / 1e6
    return r


async def embed(texts: list[str]) -> list[list[float]]:
    """One vector per text. Each text needs its own Content: this model merges a plain list of
    strings into a single vector without any error."""
    with telemetry.span(f"embeddings {config.EMBEDDING_MODEL}", gen_ai__operation__name="embeddings",
                        gen_ai__provider__name="gcp.gemini", gen_ai__request__model=config.EMBEDDING_MODEL):
        r = await client().aio.models.embed_content(
            model=config.EMBEDDING_MODEL, contents=[T.Content(parts=[T.Part(text=t)]) for t in texts],
            config=T.EmbedContentConfig(output_dimensionality=768))
    if len(r.embeddings or []) != len(texts):
        raise RuntimeError(f"expected {len(texts)} embeddings, got {len(r.embeddings or [])}")
    return [e.values for e in r.embeddings]


async def generate_image(prompt, source: tuple[bytes, str] | None = None):
    parts = [T.Part.from_text(text=prompt)]
    if source:
        parts.append(T.Part.from_bytes(data=source[0], mime_type=source[1]))
    r = await client().aio.models.generate_content(
        model=config.IMAGE_MODEL, contents=T.Content(role="user", parts=parts))
    for cand in r.candidates or []:
        for p in (cand.content.parts if cand.content else None) or []:
            if p.inline_data and p.inline_data.data and not p.thought:
                return p.inline_data.data, p.inline_data.mime_type
    raise ValueError("no image returned (the prompt may have been blocked by safety filters)")
