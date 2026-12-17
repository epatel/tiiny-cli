"""Search engines behind the agent's ``web_search`` tool, picked by ``agent.search``.

- ``duckduckgo`` (default): DuckDuckGo's plain HTML page, no key or account. DuckDuckGo
  answers automated searches with a bot check (HTTP 202) now and then, sometimes for hours.
- ``brave``: the Brave Search API, key in BRAVE_API_KEY (environment, ./.env or ~/.config/tai/.env).
- a URL: a SearXNG instance, through its JSON API (``search.formats`` must include ``json``).

When search fails the error tells the model not to make up URLs: with no results it used to
guess documentation paths from memory, and most of those were 404s.
"""

from __future__ import annotations

# Boundary module: raw HTTP responses and HTML in, results out.
# aihealth: disable=primitive_obsession

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import parse_qs, urlparse

import httpx

from tai.agent.tools import ToolError
from tai.config import Env

DEFAULT = "duckduckgo"
DUCKDUCKGO_URL = "https://html.duckduckgo.com/html/"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
BRAVE_KEY = "BRAVE_API_KEY"
UNAVAILABLE = ("Search is unavailable right now. Don't make up URLs: fetch the front page of a site you "
               "know and follow the links listed at the end of its text, or ask the user.")
SETTING_HINT = "(The user can pick another search service with `tai config set agent.search brave|URL`.)"


@dataclass
class Result:
    title: str
    url: str
    snippet: str = ""


class Engine(Protocol):
    name: str

    def search(self, query: str, http: httpx.Client) -> list[Result]: ...


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _get(http: httpx.Client, engine: str, request: httpx.Request) -> httpx.Response:
    try:
        return http.send(request)
    except httpx.HTTPError as e:
        raise ToolError(f"Search failed ({engine}): {e}. {UNAVAILABLE}") from e


# ------------------------------------------------------------------ DuckDuckGo
class _ResultParser(HTMLParser):
    """Collects ``a.result__a`` (title + link) and ``.result__snippet`` from the results page."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[Result] = []
        self._field: str | None = None  # "title" | "snippet" while inside one

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "a" and "result__a" in classes:
            self.results.append(Result("", _real_url(a.get("href") or "")))
            self._field = "title"
        elif "result__snippet" in classes and self.results:
            self._field = "snippet"

    def handle_endtag(self, tag):
        if tag in ("a", "td", "div"):
            self._field = None

    def handle_data(self, data):
        if self._field:
            r = self.results[-1]
            setattr(r, self._field, getattr(r, self._field) + data)


def _real_url(href: str) -> str:
    """DuckDuckGo sometimes wraps links as //duckduckgo.com/l/?uddg=<target>."""
    if href.startswith("//"):
        href = "https:" + href
    u = urlparse(href)
    if u.netloc.endswith("duckduckgo.com") and u.path.startswith("/l/"):
        return parse_qs(u.query).get("uddg", [href])[0]
    return href


def parse_results(page: str) -> list[Result]:
    parser = _ResultParser()
    parser.feed(page)
    ads = ("duckduckgo.com/y.js", "/y.js?")
    return [Result(_clean(r.title), r.url, _clean(r.snippet)) for r in parser.results
            if r.url.startswith("http") and not any(a in r.url for a in ads)]


class DuckDuckGo:
    name = "DuckDuckGo"

    def search(self, query: str, http: httpx.Client) -> list[Result]:
        r = _get(http, self.name, http.build_request("POST", DUCKDUCKGO_URL, data={"q": query}))
        if r.status_code != 200:  # 202: the bot check page, not results
            raise ToolError(f"DuckDuckGo refused the search (HTTP {r.status_code}: it does that to automated "
                            f"searches, sometimes for hours). {UNAVAILABLE} {SETTING_HINT}")
        return parse_results(r.text)


# ------------------------------------------------------------------ Brave Search
@dataclass(frozen=True)
class Brave:
    key: str | None
    name = "Brave Search"

    def search(self, query: str, http: httpx.Client) -> list[Result]:
        if not self.key:
            raise ToolError(f"agent.search is brave, but {BRAVE_KEY} isn't set (environment, ./.env or "
                            f"~/.config/tai/.env). {UNAVAILABLE}")
        request = http.build_request("GET", BRAVE_URL, params={"q": query, "count": 20},
                                     headers={"X-Subscription-Token": self.key, "Accept": "application/json"})
        r = _get(http, self.name, request)
        if r.status_code in (401, 403, 422):
            raise ToolError(f"Brave Search refused the key (HTTP {r.status_code}): check {BRAVE_KEY}. {UNAVAILABLE}")
        if r.status_code != 200:
            raise ToolError(f"Brave Search failed (HTTP {r.status_code}). {UNAVAILABLE}")
        rows = (r.json().get("web") or {}).get("results") or []
        return [Result(_clean(x.get("title", "")), x.get("url", ""), _strip_tags(x.get("description", "")))
                for x in rows if x.get("url")]


def _strip_tags(text: str) -> str:
    return _clean(re.sub(r"<[^>]+>", "", text))


# ------------------------------------------------------------------ SearXNG
@dataclass(frozen=True)
class SearXNG:
    url: str
    name = "SearXNG"

    def search(self, query: str, http: httpx.Client) -> list[Result]:
        request = http.build_request("GET", self.url.rstrip("/") + "/search", params={"q": query, "format": "json"})
        r = _get(http, self.name, request)
        if r.status_code == 403:
            raise ToolError(f"SearXNG at {self.url} doesn't answer in JSON (HTTP 403): add `json` to "
                            f"search.formats in its settings.yml. {UNAVAILABLE}")
        if r.status_code != 200:
            raise ToolError(f"SearXNG at {self.url} failed (HTTP {r.status_code}). {UNAVAILABLE}")
        return [Result(_clean(x.get("title", "")), x.get("url", ""), _clean(x.get("content") or ""))
                for x in r.json().get("results") or [] if x.get("url")]


def engine(setting: str | None, env: Env | None = None) -> Engine:
    """The engine ``agent.search`` names: duckduckgo (also when unset), brave, or a SearXNG URL."""
    value = (setting or DEFAULT).strip()
    if value.startswith(("http://", "https://")):
        return SearXNG(value)
    if value == "brave":
        return Brave((env or Env()).first(BRAVE_KEY))
    return DuckDuckGo()
