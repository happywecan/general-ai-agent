"""The only module that talks to Gemini. Swap this file to support another provider."""
from functools import lru_cache

from google import genai
from google.genai import types as T

from . import config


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
