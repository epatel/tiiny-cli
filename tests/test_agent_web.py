"""web_search (DuckDuckGo, Brave, SearXNG) and web_fetch (text + links, dead URLs), over mocked HTTP."""

import httpx
import pytest
import respx

from tai.agent import search, web
from tai.agent.command import load_extensions
from tai.agent.tools import ToolContext, ToolError
from tai.config import Env

RESULTS = """<html><body>
<div class="result results_links"><h2 class="result__title">
  <a rel="nofollow" class="result__a" href="https://textual.textualize.io/guide/screens/">Textual - <b>Screens</b></a></h2>
  <a class="result__snippet" href="https://textual.textualize.io/guide/screens/"><b>Textual</b> is a TUI framework.</a></div>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1&rut=x">Wrapped</a></div>
<div class="result result--ad"><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">An ad</a></div>
</body></html>"""

PAGE = """<html><head><title>Docs  page</title><style>p{color:red}</style><script>var x=1;</script></head>
<body><h1>Install</h1><p>Run   <code>pip install x</code>.</p><ul><li>one</li><li>two</li></ul></body></html>"""


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(tmp_path)


def test_results_are_parsed_unwrapped_and_ads_dropped():
    results = search.parse_results(RESULTS)
    assert [(r.title, r.url) for r in results] == [
        ("Textual - Screens", "https://textual.textualize.io/guide/screens/"),
        ("Wrapped", "https://example.com/a?b=1")]
    assert results[0].snippet == "Textual is a TUI framework."


@respx.mock
def test_search_tool(ctx):
    route = respx.post(search.DUCKDUCKGO_URL).mock(return_value=httpx.Response(200, text=RESULTS))
    out = web.web_tools()["web_search"].run({"query": "textual screens", "max_results": 1}, ctx)
    assert out == ("1. Textual - Screens\n   https://textual.textualize.io/guide/screens/\n"
                   "   Textual is a TUI framework.")
    assert route.calls[0].request.content == b"q=textual+screens"


@respx.mock
def test_search_rate_limit_is_a_tool_error(ctx):
    respx.post(search.DUCKDUCKGO_URL).mock(return_value=httpx.Response(202, text="anomaly"))
    with pytest.raises(ToolError, match="HTTP 202") as e:
        web.web_tools()["web_search"].run({"query": "x"}, ctx)
    assert "Don't make up URLs" in str(e.value) and "agent.search" in str(e.value)


def test_engine_follows_the_setting(monkeypatch):
    monkeypatch.setenv(search.BRAVE_KEY, "k1")
    assert isinstance(search.engine(None), search.DuckDuckGo)
    assert isinstance(search.engine("duckduckgo"), search.DuckDuckGo)
    assert search.engine("brave", Env()) == search.Brave("k1")
    assert search.engine("https://sx.example") == search.SearXNG("https://sx.example")
    assert "(Brave Search)" in web.web_tools(search.Brave("k"))["web_search"].description


@respx.mock
def test_brave_search(ctx):
    route = respx.get(search.BRAVE_URL).mock(return_value=httpx.Response(200, json={"web": {"results": [
        {"title": "Riverpod", "url": "https://riverpod.dev/", "description": "A <strong>reactive</strong> cache"},
        {"title": "no url"}]}}))
    out = web.web_tools(search.Brave("k1"))["web_search"].run({"query": "riverpod"}, ctx)
    assert out == "1. Riverpod\n   https://riverpod.dev/\n   A reactive cache"
    assert route.calls[0].request.headers["X-Subscription-Token"] == "k1"
    assert route.calls[0].request.url.params["q"] == "riverpod"
    respx.get(search.BRAVE_URL).mock(return_value=httpx.Response(401))
    with pytest.raises(ToolError, match="refused the key"):
        web.web_tools(search.Brave("bad"))["web_search"].run({"query": "x"}, ctx)
    with pytest.raises(ToolError, match="BRAVE_API_KEY isn't set"):
        web.web_tools(search.Brave(None))["web_search"].run({"query": "x"}, ctx)


@respx.mock
def test_searxng_search(ctx):
    route = respx.get("https://sx.example/search").mock(return_value=httpx.Response(200, json={"results": [
        {"title": "Flutter  architecture", "url": "https://docs.flutter.dev/app-architecture", "content": "Guide"}]}))
    out = web.web_tools(search.SearXNG("https://sx.example/"))["web_search"].run({"query": "flutter"}, ctx)
    assert out == "1. Flutter architecture\n   https://docs.flutter.dev/app-architecture\n   Guide"
    assert route.calls[0].request.url.params["format"] == "json"
    respx.get("https://sx.example/search").mock(return_value=httpx.Response(403))
    with pytest.raises(ToolError, match="search.formats"):
        web.web_tools(search.SearXNG("https://sx.example"))["web_search"].run({"query": "x"}, ctx)


@respx.mock
def test_fetch_html_as_text(ctx):
    respx.get("https://docs.example/x").mock(
        return_value=httpx.Response(200, text=PAGE, headers={"content-type": "text/html; charset=utf-8"}))
    out = web.web_tools()["web_fetch"].run({"url": "https://docs.example/x"}, ctx)
    assert out == "Docs page\nhttps://docs.example/x\n\nInstall\n\nRun pip install x.\n\n- one\n\n- two"


LINKED = """<html><body><nav><a href="/guide/">Guide</a> <a href="#top">Top</a></nav>
<p>See <a href="state/intro.html#part">the  intro</a>, <a href="https://pub.dev/x">pub</a>
and <a href="/guide/#again">the guide again</a>. <a href="mailto:a@b.c">mail</a> <a href="/docs/">here</a></p></body></html>"""


@respx.mock
def test_fetch_lists_the_links_after_the_text(ctx):
    respx.get("https://docs.example/docs").mock(return_value=httpx.Response(301, headers={"location": "/docs/"}))
    respx.get("https://docs.example/docs/").mock(
        return_value=httpx.Response(200, text=LINKED, headers={"content-type": "text/html"}))
    out = web.web_tools()["web_fetch"].run({"url": "https://docs.example/docs"}, ctx)
    assert out.startswith("https://docs.example/docs/\n\nSee the intro, pub and the guide again.")
    assert out.endswith("Links on this page:\n- Guide: https://docs.example/guide/\n"
                        "- the intro: https://docs.example/docs/state/intro.html\n- pub: https://pub.dev/x")


@respx.mock
def test_a_missing_page_is_tried_once(ctx):
    route = respx.get("https://docs.example/gone/").mock(return_value=httpx.Response(404))
    fetch = web.web_tools()["web_fetch"]
    with pytest.raises(web.Gone, match=r"doesn't exist\. Don't guess .*https://docs\.example/\)"):
        fetch.run({"url": "https://docs.example/gone/"}, ctx)
    for again in ("https://docs.example/gone/", "https://docs.example/gone"):
        with pytest.raises(ToolError, match="Already tried"):
            fetch.run({"url": again}, ctx)
    assert route.call_count == 1


@respx.mock
def test_fetch_long_page_in_parts_and_rejects(ctx, monkeypatch):
    monkeypatch.setattr(web, "MAX_PAGE", 10)
    respx.get("https://a.example/t").mock(
        return_value=httpx.Response(200, text="0123456789abcdefghij!", headers={"content-type": "text/plain"}))
    first = web.web_tools()["web_fetch"].run({"url": "https://a.example/t"}, ctx)
    assert "0123456789" in first and "11 more characters; fetch again with offset=10" in first
    assert web.web_tools()["web_fetch"].run({"url": "https://a.example/t", "offset": 20}, ctx).endswith("!")
    respx.get("https://a.example/img").mock(
        return_value=httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}))
    with pytest.raises(ToolError, match="image/png"):
        web.fetch("https://a.example/img")
    with pytest.raises(ToolError, match="Only http"):
        web.fetch("file:///etc/passwd")


def test_both_ask_as_one_web_group_and_are_offered(tmp_path):
    tools = web.web_tools()
    assert {t.grant for t in tools.values()} == {"web"}
    assert tools["web_fetch"].preview({"url": "https://x"}, None).body == "https://x"
    assert {"web_search", "web_fetch"} <= set(load_extensions(tmp_path, use_mcp=False).tools)
