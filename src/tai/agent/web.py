"""Agent tools for the web: ``web_search`` (engines in ``search.py``) and ``web_fetch``.

Fetch turns HTML into plain text with the stdlib parser and lists the page's links after
it, so the model can go from a site's front page to the page it wants instead of guessing
paths (guessed documentation URLs were mostly 404s). A URL that was 404 is refused for the
rest of the run: the model retried the same dead URL up to ten times. Both tools send
something out of this machine (the query, the URL), so both ask first, as one "web" group.
"""

from __future__ import annotations

# Boundary module: raw HTTP responses and HTML in, text for the model out.
# aihealth: disable=primitive_obsession

import re
from dataclasses import dataclass
from typing import NamedTuple
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlparse

import httpx

from tai.agent.search import DuckDuckGo, Engine, Result
from tai.agent.tools import Preview, Tool, ToolContext, ToolError, truncate

USER_AGENT = "tai-agent (+https://github.com/epatel/tiiny-cli)"
MAX_RESULTS = 10
MAX_PAGE = 20_000  # characters of page text returned per fetch (offset reads further)
MAX_LINKS = 150  # links listed after a page's text
MAX_DOWNLOAD = 5 * 1024**2
TIMEOUT = 20.0
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml")
GONE = (404, 410)


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True)


def search(query: str, engine: Engine | None = None, http: httpx.Client | None = None) -> list[Result]:
    return (engine or DuckDuckGo()).search(query, http or _client())


def format_results(results: list[Result], limit: int) -> str:
    if not results:
        return "No results"
    return "\n\n".join(f"{i}. {r.title}\n   {r.url}" + (f"\n   {r.snippet}" if r.snippet else "")
                       for i, r in enumerate(results[:limit], 1))


# ------------------------------------------------------------------ fetch
class _TextParser(HTMLParser):
    """Visible text of an HTML page: drops scripts/styles, breaks lines at block elements."""
    SKIP = {"script", "style", "noscript", "svg", "template", "head", "nav", "aside"}  # incl. site menus
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "section",
             "article", "header", "footer", "blockquote", "table", "ul", "ol", "dt", "dd"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._pre = 0  # inside <pre>: keep the source's line breaks
        self._in_title = False
        self.links: list[list[str]] = []  # [href, text], also from menus (skipped as text)
        self._in_link = False

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href") if tag == "a" else None
        if href:
            self.links.append([href, ""])
        self._in_link = bool(href) or self._in_link and tag != "a"
        self._skip += tag in self.SKIP
        self._pre += tag == "pre"
        self._in_title = self._in_title or tag == "title"
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag):
        self._skip -= tag in self.SKIP and self._skip > 0
        self._pre -= tag == "pre" and self._pre > 0
        self._in_title = self._in_title and tag != "title"
        self._in_link = self._in_link and tag != "a"
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_link:
            self.links[-1][1] += data
        if self._in_title:
            self.title += data
        elif self._pre:
            self.parts.append(data)
        elif not self._skip:
            text = re.sub(r"\s+", " ", data)  # like a browser: whitespace runs are one space
            after_space = not self.parts or self.parts[-1].endswith((" ", "\n"))
            self.parts.append(text.lstrip() if after_space else text)


class Html(NamedTuple):
    title: str
    text: str
    links: list[tuple[str, str]]  # (href as written, link text)


def html_text(page: str) -> Html:
    """Title, visible text and links of an HTML page."""
    parser = _TextParser()
    parser.feed(page)
    lines = (_tidy(line) for line in "".join(parser.parts).split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(line for line in lines if line != "-")).strip()
    return Html(_clean(parser.title), text, [(href, _clean(t)) for href, t in parser.links])


def link_list(links: list[tuple[str, str]], base: str) -> str:
    """The page's links as "- text: URL", absolute, without fragments, each URL once."""
    seen, rows = {urldefrag(base).url}, []
    for href, text in links:
        url = urldefrag(urljoin(base, href.strip())).url
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        rows.append(f"- {text[:80]}: {url}" if text else f"- {url}")
    if not rows:
        return ""
    more = f"\n(and {len(rows) - MAX_LINKS} more)" if len(rows) > MAX_LINKS else ""
    return "\n\nLinks on this page:\n" + "\n".join(rows[:MAX_LINKS]) + more


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _tidy(line: str) -> str:
    """Trailing space off; one leading space (left by a block break) off, while the deeper
    indentation of <pre> code stays. A bullet with nothing after it (icon links) becomes "-"."""
    line = line.rstrip()
    return line[1:] if line.startswith(" ") and not line.startswith("  ") else line


def _check_url(url: str) -> str:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ToolError(f"Only http(s) URLs can be fetched, not {url!r}")
    return url


@dataclass(frozen=True)
class Page:
    url: str
    kind: str  # content type without parameters, e.g. text/html ("" if not sent)
    body: str

    @property
    def is_html(self) -> bool:
        return "html" in self.kind or (not self.kind and "<html" in self.body[:500].lower())


class Gone(ToolError):
    """The page doesn't exist (404, 410)."""


def fetch(url: str, http: httpx.Client | None = None) -> Page:
    """The page (its URL after redirects); at most MAX_DOWNLOAD bytes are read."""
    http = http or _client()
    try:
        with http.stream("GET", _check_url(url)) as r:
            kind = _text_kind(r, url)
            return Page(str(r.url), kind, _read_body(r).decode(r.encoding or "utf-8", errors="replace"))
    except httpx.HTTPError as e:
        raise ToolError(f"Fetch failed: {e}") from e


def _text_kind(r: httpx.Response, url: str) -> str:
    """The response's content type; a ToolError unless it is a text page that exists."""
    if r.status_code in GONE:
        raise Gone(f"HTTP {r.status_code} for {url}: this page doesn't exist. "
                   + _NO_GUESSING.format(origin=_origin(url)))
    if r.status_code >= 400:
        raise ToolError(f"HTTP {r.status_code} for {url}")
    kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind and not kind.startswith(TEXT_TYPES):
        raise ToolError(f"{url} is {kind}, not a text page")
    return kind


def _read_body(r: httpx.Response) -> bytes:
    body = b""
    for chunk in r.iter_bytes():
        body += chunk
        if len(body) >= MAX_DOWNLOAD:
            break
    return body


_NO_GUESSING = ("Don't guess other paths: fetch the site's front page ({origin}/) and follow the links "
                "listed at the end of its text, or search.")


def _origin(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}"


def page_text(page: Page, offset: int = 0) -> str:
    url = page.url
    if page.is_html:
        title, text, links = html_text(page.body)
        text += link_list(links, url)
    else:
        title, text = "", page.body
    part = text[offset:offset + MAX_PAGE]
    rest = len(text) - offset - len(part)
    head = f"{title}\n{url}\n\n" if title else f"{url}\n\n"
    more = f"\n\n… {rest} more characters; fetch again with offset={offset + len(part)}" if rest > 0 else ""
    return truncate(head + part + more)


# ------------------------------------------------------------------ tools
class Fetcher:
    """``web_fetch`` for one run: remembers the URLs that don't exist and refuses them."""

    def __init__(self) -> None:
        self.gone: set[str] = set()

    def run(self, args: dict, ctx: ToolContext) -> str:
        url = args["url"]
        key = url.rstrip("/")
        if key in self.gone:
            raise ToolError(f"Already tried: {url} doesn't exist (HTTP 404). {_NO_GUESSING.format(origin=_origin(url))}")
        try:
            page = fetch(url)
        except Gone:
            self.gone.add(key)
            raise
        return page_text(page, max(0, int(args.get("offset") or 0)))


def web_tools(engine: Engine | None = None) -> dict[str, Tool]:
    engine = engine or DuckDuckGo()

    def run_search(args: dict, ctx: ToolContext) -> str:
        limit = max(1, min(int(args.get("max_results") or MAX_RESULTS), 25))
        return format_results(search(args["query"], engine), limit)

    tools = [
        Tool("web_search", f"Search the web ({engine.name}). Returns titles, URLs and snippets. "
                           "Use web_fetch to read a result.",
             {"query": {"type": "string"},
              "max_results": {"type": "integer", "description": f"Default {MAX_RESULTS}, at most 25"}},
             run_search, lambda a, c: Preview("Search the web", a["query"], "command"), grant="web",
             required=["query"]),
        Tool("web_fetch", "Fetch a web page (http/https) and return its text, without scripts and styles, "
                          "followed by the page's links. Follow those links rather than guessing URLs. "
                          f"Long pages come in parts of {MAX_PAGE} characters; pass offset for the next part.",
             {"url": {"type": "string"},
              "offset": {"type": "integer", "description": "Character offset to continue from"}},
             Fetcher().run, lambda a, c: Preview("Fetch a web page", a["url"], "command"), grant="web",
             required=["url"]),
    ]
    return {t.name: t for t in tools}
