"""Digest agent: reads filing PDFs and writes a 2-line factual summary + red-flag tags with
Claude. Also extracts people changes the regex missed. Prompt forbids recommendations."""
from __future__ import annotations
import io
import json
import re
from sqlalchemy import select
from .. import fetch, settings
from ..db import AgentRun, Filing, Session, Summary

FLAGS = ["auditor_resignation", "kmp_exit", "qualified_opinion", "pledge_increase", "related_party",
         "default_or_delay", "regulatory_action", "large_order", "capacity_expansion", "fund_raise",
         "guidance_change", "litigation"]
PRIORITY = ["results", "investor_meet", "concall_transcript", "kmp_change", "auditor", "deal",
            "pledge", "litigation", "order", "corporate_action", "credit_rating"]

PROMPT = """You summarise Indian stock-exchange filings for a public information website that is
NOT a SEBI-registered adviser. Rules: state facts from the filing only; no opinions on the stock,
no words like buy/sell/hold/target/undervalued/bullish/bearish/opportunity; no price predictions.

Return JSON only:
{{"summary": "<= 2 sentences, plain English, numbers with units>",
  "flags": [subset of {flags}],
  "people_changes": [{{"name": "...", "role": "...", "change": "start|end", "effective": "YYYY-MM-DD|null"}}],
  "event_date": "YYYY-MM-DD|null"}}

Company: {company}
Subject: {subject}
Filing text:
{text}"""

BANNED = re.compile(r"\b(buy|sell|hold|target price|undervalued|overvalued|multibagger|bullish|bearish|"
                    r"accumulate|must[- ]own|opportunity)\b", re.I)


def attachment_allowed(url: str) -> bool:
    from urllib.parse import urlparse
    p = urlparse(url or "")
    return p.scheme == "https" and (p.hostname or "") in settings.ATTACHMENT_HOSTS


def pdf_text(url: str, max_chars: int = 30000) -> str:
    from pypdf import PdfReader
    if not attachment_allowed(url):                       # SSRF: filing data is untrusted input
        raise fetch.Blocked(f"attachment host not allowed: {url[:80]}")
    data = fetch.get(url, check_robots=False, max_bytes=settings.MAX_ATTACHMENT_MB * 1024 * 1024).content
    reader = PdfReader(io.BytesIO(data))
    out = []
    for page in reader.pages[:25]:
        out.append(page.extract_text() or "")
        if sum(map(len, out)) > max_chars:
            break
    return "\n".join(out)[:max_chars]


def summarise(company: str, subject: str, text: str, client=None) -> dict:
    import anthropic
    client = client or anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
    msg = client.messages.create(model=settings.DIGEST_MODEL, max_tokens=700, messages=[{
        "role": "user", "content": PROMPT.format(flags=FLAGS, company=company, subject=subject, text=text)}])
    raw = msg.content[0].text
    data = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    data["flags"] = [f for f in data.get("flags", []) if f in FLAGS]
    if BANNED.search(data.get("summary", "")):           # belt and braces: never publish advice words
        data["summary"] = BANNED.sub("[removed]", data["summary"])
        data["flags"].append("needs_review")
    return data


def run(limit: int = 40) -> int:
    if not settings.ANTHROPIC_API_KEY:
        print("[digest] ANTHROPIC_API_KEY not set; skipping")
        return 0
    n = 0
    with Session() as s:
        done = select(Summary.filing_id)
        todo = s.scalars(select(Filing).where(Filing.pdf_url.is_not(None), Filing.id.not_in(done),
                                              Filing.category.in_(PRIORITY))
                         .order_by(Filing.filed_at.desc()).limit(limit)).all()
        for f in todo:
            try:
                d = summarise(f.symbol or f.isin or "", f.subject, pdf_text(f.pdf_url) or f.detail or "")
            except Exception as e:
                print(f"[digest] {f.id}: {e}")
                continue
            s.add(Summary(filing_id=f.id, model=settings.DIGEST_MODEL, summary=d["summary"],
                          flags=d["flags"] + ([f"people:{json.dumps(d['people_changes'])}"]
                                              if d.get("people_changes") else [])))
            n += 1
        s.add(AgentRun(agent="digest", rows=n))
        s.commit()
    return n
