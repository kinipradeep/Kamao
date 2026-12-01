"""Pluggable LLM providers: Anthropic, Google Gemini, OpenAI (+ an offline lexicon fallback).

Configure in .env.private:
  ANTHROPIC_API_KEY, ANTHROPIC_MODEL      (default claude-haiku-5-5 for bulk scoring)
  GEMINI_API_KEY,    GEMINI_MODEL         (set to the Gemini model you want)
  OPENAI_API_KEY,    OPENAI_MODEL         (set to the OpenAI model you want)
  SENTIMENT_PROVIDER=anthropic            which one scores news/filings
  OVERLAY_PROVIDERS=anthropic,gemini,openai   which ones give a per-stock view (tracked live)

Every provider returns parsed JSON. Nothing here decides trades; outputs are features or opinions
whose accuracy is measured on the live scoreboard before they influence anything.
"""
from __future__ import annotations
import json
import os
import re
from dataclasses import dataclass


def _env(k, d=""):
    return os.getenv(k, d).strip()


def parse_json(text: str):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=0)
    end = max(text.rfind("}"), text.rfind("]")) + 1
    return json.loads(text[start:end])


@dataclass
class Provider:
    name: str
    model: str

    @property
    def id(self) -> str:
        return f"{self.name}:{self.model}"

    def complete_json(self, system: str, user: str, max_tokens: int = 2000):
        raise NotImplementedError


class Anthropic(Provider):
    def complete_json(self, system, user, max_tokens=2000):
        import anthropic
        c = anthropic.Anthropic(api_key=_env("ANTHROPIC_API_KEY"))
        msg = c.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                messages=[{"role": "user", "content": user}])
        return parse_json("".join(b.text for b in msg.content if getattr(b, "type", "") == "text"))


class OpenAI(Provider):
    def complete_json(self, system, user, max_tokens=2000):
        import openai
        c = openai.OpenAI(api_key=_env("OPENAI_API_KEY"))
        r = c.chat.completions.create(model=self.model, response_format={"type": "json_object"},
                                      max_completion_tokens=max_tokens,
                                      messages=[{"role": "system", "content": system},
                                                {"role": "user", "content": user}])
        return parse_json(r.choices[0].message.content)


class Gemini(Provider):
    def complete_json(self, system, user, max_tokens=2000):
        from google import genai
        c = genai.Client(api_key=_env("GEMINI_API_KEY"))
        r = c.models.generate_content(model=self.model, contents=user,
                                      config={"system_instruction": system, "max_output_tokens": max_tokens,
                                              "response_mime_type": "application/json"})
        return parse_json(r.text)


POS = {"beat", "beats", "record", "surge", "jumps", "rises", "wins", "bags", "order", "upgrade", "approval",
       "profit", "growth", "expansion", "dividend", "bonus", "buyback", "strong", "higher", "gains", "soars"}
NEG = {"miss", "misses", "falls", "drops", "plunge", "loss", "losses", "downgrade", "resigns", "resignation",
       "fraud", "probe", "penalty", "default", "pledge", "weak", "lower", "slump", "cuts", "raid", "ban", "sebi order"}


class Lexicon(Provider):
    """Offline fallback: crude word counts. Good enough for tests and when no API key is set."""

    def score(self, text: str) -> float:
        words = re.findall(r"[a-z]+", text.lower())
        p = sum(w in POS for w in words)
        n = sum(w in NEG for w in words)
        return 0.0 if p + n == 0 else (p - n) / (p + n)


KINDS = {"anthropic": Anthropic, "openai": OpenAI, "gemini": Gemini}
DEFAULT_MODELS = {"anthropic": "claude-haiku-5-5", "openai": "", "gemini": ""}
_OVERRIDE: dict[str, Provider] = {}           # tests inject fakes here


def get(name: str) -> Provider:
    if name in _OVERRIDE:
        return _OVERRIDE[name]
    if name == "lexicon":
        return Lexicon("lexicon", "v1")
    if name not in KINDS:
        raise ValueError(f"Unknown provider {name!r}; choose from {', '.join(KINDS)} or lexicon")
    model = _env(f"{name.upper()}_MODEL", DEFAULT_MODELS[name])
    if not model:
        raise ValueError(f"Set {name.upper()}_MODEL in .env.private")
    if not _env(f"{name.upper()}_API_KEY"):
        raise ValueError(f"Set {name.upper()}_API_KEY in .env.private")
    return KINDS[name](name, model)


def configured(names_env: str, default: str) -> list[Provider]:
    out = []
    for n in [x.strip() for x in _env(names_env, default).split(",") if x.strip()]:
        try:
            out.append(get(n))
        except ValueError as e:
            import logging
            logging.getLogger("llm").warning("%s skipped: %s", n, e)
    return out
