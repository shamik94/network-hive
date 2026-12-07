import asyncio

import httpx
import pytest

from app import crawl
from tests.sitemock import mock_client


def run(url: str, requested: list[str]) -> crawl.CrawlResult:
    async def go() -> crawl.CrawlResult:
        async with mock_client(requested) as client:
            return await crawl.crawl(url, client=client, delay=0)

    return asyncio.run(go())


@pytest.mark.parametrize(
    ("raw", "root", "domain"),
    [
        ("acme.ai", "https://acme.ai", "acme.ai"),
        ("https://www.Acme.ai/pricing?x=1#top", "https://acme.ai", "acme.ai"),
        ("http://app.acme.ai/", "https://app.acme.ai", "app.acme.ai"),
    ],
)
def test_normalize_url(raw, root, domain):
    assert crawl.normalize_url(raw) == (root, domain)


def test_crawl_fixture_site():
    requested: list[str] = []
    result = run("https://www.acme.ai/some/page", requested)
    assert result.domain == "acme.ai"
    types = [p.page_type for p in result.pages]
    assert types == ["home", "pricing", "customers", "about", "imprint"]  # careers: robots
    assert len(result.pages) <= crawl.MAX_PAGES

    # robots.txt fetched first; disallowed, login, LinkedIn and PDF links never fetched.
    assert requested[0] == "https://acme.ai/robots.txt"
    assert not any("karriere" in u for u in requested)
    assert not any("login" in u or "linkedin" in u or ".pdf" in u for u in requested)
    assert not any(u.startswith("https://app.acme.ai") for u in requested)

    home = result.pages[0].text
    assert "[img: Siemens]" in home and "[img: BVG]" in home
    assert "window.tracking" not in home and "Pricing\n" not in home  # script, nav stripped
    assert "Torstraße 1" in home  # footer kept on the homepage
    about = next(p for p in result.pages if p.page_type == "about")
    assert about.url == "https://acme.ai/team"  # team preferred over /about
    assert all(len(p.text) <= crawl.MAX_CHARS for p in result.pages)


def test_user_agent_sent():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(
            200, text="<html><body>hi</body></html>", headers={"content-type": "text/html"}
        )

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await crawl.crawl("acme.ai", client=client, delay=0)

    asyncio.run(go())
    assert seen and all(ua == crawl.USER_AGENT for ua in seen)


def test_linkedin_refused_without_request():
    requested: list[str] = []
    with pytest.raises(crawl.CrawlError):
        run("https://www.linkedin.com/company/acme", requested)
    assert requested == []


def test_robots_disallow_all_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await crawl.crawl("acme.ai", client=client, delay=0)

    with pytest.raises(crawl.CrawlError):
        asyncio.run(go())


def test_password_page_skipped():
    html = '<html><body><form><input type="password"></form></body></html>'
    assert crawl.has_password_field(html)


def test_delay_between_requests(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(crawl.asyncio, "sleep", fake_sleep)
    requested: list[str] = []

    async def go() -> None:
        async with mock_client(requested) as client:
            await crawl.crawl("acme.ai", client=client, delay=1.0)

    asyncio.run(go())
    assert sleeps == [1.0] * (len(requested) - 1)
