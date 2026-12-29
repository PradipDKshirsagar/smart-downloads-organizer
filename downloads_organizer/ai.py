"""Gemini, used only for files the rules can't place. Only filenames are sent."""

from __future__ import annotations

from pydantic import BaseModel

from .rules import DEFAULT_RULES, OTHER

MODEL = "gemini-3.5-flash-lite"
AI_BATCH_SIZE = 100
# google-genai 3.x defaults to the "v1" API; pin the endpoint this tool is built and tested against.
API_VERSION = "v1beta"


def make_client():
    """A Gemini client. Reads GEMINI_API_KEY (or GOOGLE_API_KEY) from the environment."""
    from google import genai
    from google.genai import types

    return genai.Client(http_options=types.HttpOptions(api_version=API_VERSION))


class FileCategory(BaseModel):
    filename: str
    category: str


def classify_with_ai(filenames: list[str], folders: list[str] | None = None) -> dict[str, str]:
    """Ask Gemini to place unknown files into one of `folders`. Filenames only."""
    from google.genai import types

    folders = folders or DEFAULT_RULES.folders
    client = make_client()
    results: dict[str, str] = {}

    for i in range(0, len(filenames), AI_BATCH_SIZE):
        batch = filenames[i : i + AI_BATCH_SIZE]
        prompt = (
            f"Assign each filename to exactly one of these folders: {', '.join(folders)}. "
            f"Use '{OTHER}' if unsure. Filenames:\n" + "\n".join(batch)
        )
        response = client.models.generate_content(
            model=MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=list[FileCategory],
            ),
        )
        for item in response.parsed or []:
            # Guardrail: only accept known filenames and allowed folders
            if item.filename in batch and item.category in folders:
                results[item.filename] = item.category

    return results
