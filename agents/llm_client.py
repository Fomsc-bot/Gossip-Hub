"""100% Free Multi-Provider LLM Router (Groq Free Tier -> Gemini Free Tier -> None).

Uses only REST calls over requests so there is no paid service or fragile SDK lock-in.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

import requests

GROQ_MODELS = (
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
)

GEMINI_MODELS = (
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-1.5-flash",
)


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    text = raw.strip()
    # Strip markdown code fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _call_groq_json(system_prompt: str, user_prompt: str, temperature: float = 0.65) -> dict[str, Any] | None:
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        return None

    custom_model = (os.getenv("GROQ_MODEL") or "").strip()
    models = (custom_model,) + GROQ_MODELS if custom_model else GROQ_MODELS

    for model in models:
        for attempt in range(2):
            try:
                resp = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": temperature,
                        "max_completion_tokens": 3000,
                    },
                    timeout=45,
                )
                if resp.status_code in {408, 429, 500, 502, 503, 504}:
                    time.sleep(2 * (attempt + 1))
                    continue
                if resp.status_code == 400 and "json_validate_failed" in resp.text:
                    continue
                if not resp.ok:
                    break
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = _extract_json_object(content)
                if parsed is not None:
                    return parsed
            except Exception as exc:
                print(f"[LLM-GROQ] {model} attempt {attempt + 1} failed: {exc}", flush=True)
                time.sleep(1)
    return None


def _call_gemini_json(system_prompt: str, user_prompt: str, temperature: float = 0.65) -> dict[str, Any] | None:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None

    combined_prompt = f"{system_prompt}\n\n{user_prompt}\n\nReturn ONLY a valid raw JSON object."
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        for attempt in range(2):
            try:
                resp = requests.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": combined_prompt}]}],
                        "generationConfig": {
                            "temperature": temperature,
                            "responseMimeType": "application/json",
                            "maxOutputTokens": 3000,
                        },
                    },
                    timeout=45,
                )
                if resp.status_code in {408, 429, 500, 502, 503, 504}:
                    time.sleep(2 * (attempt + 1))
                    continue
                if not resp.ok:
                    break
                candidates = resp.json().get("candidates") or []
                if not candidates:
                    continue
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(part.get("text", "") for part in parts)
                parsed = _extract_json_object(text)
                if parsed is not None:
                    return parsed
            except Exception as exc:
                print(f"[LLM-GEMINI] {model} attempt {attempt + 1} failed: {exc}", flush=True)
                time.sleep(1)
    return None


def generate_json(system_prompt: str, user_prompt: str, temperature: float = 0.65) -> dict[str, Any] | None:
    """Query free LLM providers in priority order, returning None if unavailable."""
    result = _call_groq_json(system_prompt, user_prompt, temperature=temperature)
    if result is not None:
        return result
    result = _call_gemini_json(system_prompt, user_prompt, temperature=temperature)
    if result is not None:
        return result
    return None
