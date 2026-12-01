"""Polite HTTP: per-host rate limit, identifying User-Agent, robots.txt respected, retries.
Every agent goes through this so crawl behaviour is controlled in one place."""
from __future__ import annotations
import time
import urllib.robotparser as rp
from urllib.parse import urlparse
import requests
from . import settings

_last: dict[str, float] = {}
_robots: dict[str, rp.RobotFileParser] = {}
_sessions: dict[str, requests.Session] = {}


class Blocked(Exception):
    pass


def _allowed(url: str) -> bool:
    host = urlparse(url)
    base = f"{host.scheme}://{host.netloc}"
    if base not in _robots:
        r = rp.RobotFileParser()
        try:
            resp = requests.get(base + "/robots.txt", timeout=10,
                                headers={"User-Agent": settings.USER_AGENT})
            r.parse(resp.text.splitlines() if resp.ok else [])
        except requests.RequestException:
            r.parse([])
        _robots[base] = r
    return _robots[base].can_fetch(settings.USER_AGENT, url)


def session_for(host: str, warmup: str | None = None) -> requests.Session:
    if host not in _sessions:
        s = requests.Session()
        s.headers.update({"User-Agent": settings.USER_AGENT, "Accept": "*/*",
                          "Accept-Language": "en-IN,en;q=0.9"})
        if warmup:
            try:
                s.get(warmup, timeout=15)
            except requests.RequestException:
                pass
        _sessions[host] = s
    return _sessions[host]


def get(url: str, *, warmup: str | None = None, check_robots: bool = True, **kw) -> requests.Response:
    host = urlparse(url).netloc
    if check_robots and not _allowed(url):
        raise Blocked(f"robots.txt disallows {url}")
    wait = settings.FETCH_MIN_INTERVAL - (time.monotonic() - _last.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    s = session_for(host, warmup)
    for attempt in range(3):
        _last[host] = time.monotonic()
        try:
            r = s.get(url, timeout=kw.pop("timeout", 30), **kw)
            if r.status_code in (429, 503):
                time.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            return r
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"gave up on {url}")
