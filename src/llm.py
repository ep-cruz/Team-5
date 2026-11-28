"""Provider-agnostic LLM client: any OpenAI-compatible chat-completions endpoint with tool calling.

.env:  LLM_API_KEY=...   LLM_BASE_URL=https://ai-gateway.vercel.sh/v1   LLM_MODEL=<provider/model>
(Vercel AI Gateway, OpenRouter, OpenAI, Azure, Ollama, vLLM ... all speak this protocol.)
"""
import json
import time

import httpx

from . import config


class LLM:
    def __init__(self, model=None):
        if not config.LLM_API_KEY:
            raise RuntimeError("LLM_API_KEY is not set in .env")
        self.model = model or config.LLM_MODEL
        self.http = httpx.Client(
            base_url=config.LLM_BASE_URL,
            headers={"Authorization": f"Bearer {config.LLM_API_KEY}"},
            timeout=120,
        )

    def chat(self, messages, tools=None, **extra):
        body = {"model": self.model, "messages": messages, **extra}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        last = None
        for attempt in range(4):
            try:
                r = self.http.post("/chat/completions", json=body)
                if r.status_code in (429, 500, 502, 503, 504):
                    last = r.text[:200]
                    time.sleep(1.5 * 2**attempt)
                    continue
                r.raise_for_status()
                return r.json()["choices"][0]["message"]
            except httpx.HTTPStatusError as e:
                raise RuntimeError(f"LLM error {e.response.status_code}: {e.response.text[:300]}")
            except httpx.HTTPError as e:
                last = str(e)
                time.sleep(1.5 * 2**attempt)
        raise RuntimeError(f"LLM unavailable: {last}")

    def models(self):
        r = self.http.get("/models")
        r.raise_for_status()
        return [m["id"] for m in r.json().get("data", [])]


def to_openai_tool(schema: dict) -> dict:
    return {"type": "function", "function": {"name": schema["name"], "description": schema["description"], "parameters": schema["input_schema"]}}


def parse_args(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except Exception:
        return {}


def extract_json(text: str):
    """Tolerant JSON extraction from a model reply (handles ```json fences)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    start, end = t.find("{"), t.rfind("}")
    return json.loads(t[start : end + 1])
