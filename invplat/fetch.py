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


# A host that keeps hanging up or never answering doesn't want this server: stop asking for a while instead of
# knocking every few minutes, and never change how we introduce ourselves to get in.
_silent: dict[str, tuple[int, float]] = {}          # host -> (failed requests in a row, when the last one failed)
PATIENCE, PAUSE = 2, 3 * 3600


def _check_pause(host: str) -> None:
    n, at = _silent.get(host, (0, 0.0))
    if n >= PATIENCE and time.monotonic() - at < PAUSE:
        raise Blocked(f"{host} isn't answering this server; trying again within {PAUSE // 3600} hours")


def _guard(url: str):
    """SSRF guard for every outbound fetch: http(s) only, public hosts only."""
    from .security import is_public_host
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise Blocked(f"refusing non-http(s) URL: {url[:80]}")
    if not is_public_host(p.hostname):
        raise Blocked(f"refusing private/internal host: {p.hostname}")


def _allowed(url: str) -> bool:
    host = urlparse(url)
    base = f"{host.scheme}://{host.netloc}"
    if base not in _robots:
        r = rp.RobotFileParser()
        try:
            at = base + "/robots.txt"
            for _ in range(3):                      # follow redirects ourselves: each hop is checked (SSRF)
                resp = requests.get(at, timeout=10, headers={"User-Agent": settings.USER_AGENT}, allow_redirects=False)
                if not resp.is_redirect:
                    break
                at = requests.compat.urljoin(at, resp.headers.get("location", ""))
                _guard(at)
            r.parse(resp.text.splitlines() if resp.ok else [])
        except (requests.RequestException, Blocked):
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


def get(url: str, *, warmup: str | None = None, check_robots: bool = True, max_bytes: int | None = None,
        **kw) -> requests.Response:
    _guard(url)
    host = urlparse(url).netloc
    _check_pause(host)
    if check_robots and not _allowed(url):
        raise Blocked(f"robots.txt disallows {url}")
    wait = settings.FETCH_MIN_INTERVAL - (time.monotonic() - _last.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    s = session_for(host, warmup)
    for attempt in range(3):
        _last[host] = time.monotonic()
        try:
            r = s.get(url, timeout=kw.get("timeout", 30), stream=max_bytes is not None,
                      allow_redirects=False, **{k: v for k, v in kw.items() if k != "timeout"})
            if r.is_redirect:                      # follow redirects ourselves so each hop is SSRF-checked
                url = requests.compat.urljoin(url, r.headers.get("location", ""))
                _guard(url)
                if check_robots and not _allowed(url):
                    raise Blocked(f"robots.txt disallows {url}")
                continue
            if r.status_code in (429, 503):
                time.sleep(10 * (attempt + 1))
                continue
            _silent.pop(host, None)
            r.raise_for_status()
            if max_bytes is not None:              # cap download size (PDF bombs, runaway responses)
                body = bytearray()
                for chunk in r.iter_content(65536):
                    body += chunk
                    if len(body) > max_bytes:
                        r.close()
                        raise Blocked(f"response over {max_bytes} bytes: {url[:80]}")
                r._content = bytes(body)
            return r
        except requests.RequestException as e:
            if attempt == 2:
                if isinstance(e, (requests.Timeout, requests.ConnectionError)):
                    _silent[host] = (_silent.get(host, (0, 0.0))[0] + 1, time.monotonic())
                raise
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"gave up on {url}")
