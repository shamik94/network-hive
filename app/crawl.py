"""Polite, minimal crawler: homepage plus up to 5 key pages on the same site.

- Respects robots.txt, sends a clear User-Agent, waits between requests.
- Never fetches linkedin.com or pages that look like a login.
- Returns main-content text per page (image alt texts kept, so customer logos survive),
  capped at MAX_CHARS.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node

from app.models import Page, PageType

USER_AGENT = os.environ.get(
    "CRAWLER_USER_AGENT", "NetworkHiveBot/0.1 (internal research crawler; respects robots.txt)"
)
MAX_PAGES = 6
MAX_CHARS = 8000
TIMEOUT = 10.0
DELAY = 1.0

BLOCKED_HOSTS = ("linkedin.com",)
LOGIN_PATH = re.compile(
    r"/(login|log-in|signin|sign-in|signup|sign-up|register|account|auth|sso|dashboard)(/|$|\?)",
    re.I,
)
SKIP_EXT = re.compile(r"\.(pdf|jpe?g|png|gif|svg|webp|zip|mp4|mp3|docx?|xlsx?|pptx?)$", re.I)

# Order matters: earlier keywords win within a type; types are filled in this order.
PAGE_KEYWORDS: dict[PageType, tuple[str, ...]] = {
    "pricing": ("pricing", "preise", "prices", "plans", "tarife"),
    "customers": (
        "customers", "case-studies", "case-study", "success-stories", "kunden",
        "referenzen", "clients",
    ),
    "about": ("team", "about", "ueber-uns", "uber-uns", "über-uns", "about-us"),
    "imprint": ("impressum", "imprint", "legal-notice"),
    "careers": ("careers", "jobs", "karriere", "join-us"),
}  # fmt: skip


class CrawlError(Exception):
    pass


@dataclass
class CrawlResult:
    domain: str
    root_url: str
    pages: list[Page] = field(default_factory=list)


def bare_host(host: str) -> str:
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def normalize_url(url: str) -> tuple[str, str]:
    """'Acme.ai/pricing?x=1' -> ('https://acme.ai', 'acme.ai')."""
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    host = urlsplit(url).hostname
    if not host:
        raise CrawlError(f"invalid URL: {url!r}")
    domain = bare_host(host)
    return f"https://{domain}", domain


def is_blocked(url: str) -> bool:
    host = bare_host(urlsplit(url).hostname or "")
    return any(host == b or host.endswith("." + b) for b in BLOCKED_HOSTS)


def looks_like_login(url: str) -> bool:
    return bool(LOGIN_PATH.search(urlsplit(url).path + "?"))


def html_to_text(html: str, include_footer: bool = True) -> str:
    """Main-content text. Image alt texts become '[img: ...]' so logos are kept."""
    tree = HTMLParser(html)
    for sel in ("script", "style", "noscript", "template", "iframe", "svg", "nav", "form"):
        for node in tree.css(sel):
            node.decompose()
    for img in tree.css("img"):
        alt = (img.attributes.get("alt") or "").strip()
        if alt:
            img.replace_with(f" [img: {alt}] ")
        else:
            img.decompose()

    body = tree.body or tree.root
    main = tree.css_first("main") or tree.css_first("article") or tree.css_first('[role="main"]')
    parts: list[Node] = []
    if main is not None and len(main.text(strip=True)) >= 300:
        parts.append(main)
        footer = tree.css_first("footer")
        if include_footer and footer is not None:
            parts.append(footer)
    elif body is not None:
        parts.append(body)

    text = "\n".join(p.text(separator=" ") for p in parts)
    lines = (re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines())
    text = "\n".join(ln for ln in lines if ln)
    return text[:MAX_CHARS]


def has_password_field(html: str) -> bool:
    return HTMLParser(html).css_first('input[type="password"]') is not None


def classify_link(url: str, anchor_text: str) -> PageType | None:
    path = urlsplit(url).path.lower()
    segments = [s for s in path.split("/") if s]
    text = anchor_text.strip().lower()
    for page_type, words in PAGE_KEYWORDS.items():
        for w in words:
            if any(
                seg == w or seg.startswith(w + "-") or seg.endswith("-" + w) for seg in segments
            ):
                return page_type
            if text and (text == w or text.replace(" ", "-") == w):
                return page_type
    return None


def find_links(html: str, base_url: str, site: str) -> dict[PageType, str]:
    """Pick at most one URL per page type, same site only, shortest path first."""
    candidates: dict[PageType, list[str]] = {}
    for a in HTMLParser(html).css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        url = urldefrag(urljoin(base_url, href))[0]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or bare_host(parts.hostname or "") != site:
            continue
        if is_blocked(url) or looks_like_login(url) or SKIP_EXT.search(parts.path):
            continue
        page_type = classify_link(url, a.text(strip=True))
        if page_type:
            candidates.setdefault(page_type, []).append(url)
    return {
        t: min(urls, key=lambda u: (len(urlsplit(u).path), u)) for t, urls in candidates.items()
    }


class Crawler:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        delay: float = DELAY,
        max_pages: int = MAX_PAGES,
    ) -> None:
        self._own_client = client is None
        self.client = client or httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT,
            follow_redirects=True,
        )
        self.client.headers["User-Agent"] = USER_AGENT
        self.delay = delay
        self.max_pages = max_pages
        self._first_request = True

    async def aclose(self) -> None:
        if self._own_client:
            await self.client.aclose()

    async def _get(self, url: str) -> httpx.Response | None:
        if not self._first_request and self.delay:
            await asyncio.sleep(self.delay)
        self._first_request = False
        try:
            return await self.client.get(url, timeout=TIMEOUT)
        except httpx.HTTPError:
            return None

    async def _robots(self, root_url: str) -> RobotFileParser:
        rp = RobotFileParser()
        resp = await self._get(root_url + "/robots.txt")
        if resp is None or resp.status_code >= 500 or resp.status_code == 404:
            rp.parse([])  # unreachable or missing: allow all
        elif resp.status_code in (401, 403):
            rp.disallow_all = True
        else:
            rp.parse(resp.text.splitlines())
        return rp

    async def _fetch_html(self, url: str, robots: RobotFileParser) -> tuple[str, str] | None:
        """Returns (final_url, html) or None if not allowed / not usable."""
        if is_blocked(url) or looks_like_login(url) or not robots.can_fetch(USER_AGENT, url):
            return None
        resp = await self._get(url)
        if resp is None or resp.status_code != 200:
            return None
        final = str(resp.url)
        if is_blocked(final) or looks_like_login(final):
            return None
        if "html" not in resp.headers.get("content-type", "text/html"):
            return None
        html = resp.text
        if has_password_field(html):
            return None
        return final, html

    async def crawl(self, url: str) -> CrawlResult:
        root_url, domain = normalize_url(url)
        if is_blocked(root_url):
            raise CrawlError(f"refusing to crawl blocked host: {domain}")
        robots = await self._robots(root_url)
        home = await self._fetch_html(root_url + "/", robots)
        if home is None:
            raise CrawlError(f"could not fetch homepage of {domain} (blocked, robots or error)")
        home_url, home_html = home

        # Follow a redirect to another host (e.g. acme.ai -> acme.com) for the rest.
        site = bare_host(urlsplit(home_url).hostname or domain)
        if site != domain:
            if is_blocked(home_url):
                raise CrawlError(f"homepage redirected to blocked host: {site}")
            domain = site
            root_url = f"https://{site}"
            robots = await self._robots(root_url)

        result = CrawlResult(domain=domain, root_url=root_url)
        result.pages.append(Page(url=home_url, page_type="home", text=html_to_text(home_html)))

        seen = {home_url.rstrip("/")}
        links = find_links(home_html, home_url, site)
        for page_type in PAGE_KEYWORDS:
            link = links.get(page_type)
            if link is None:
                continue
            if len(result.pages) >= self.max_pages:
                break
            if link.rstrip("/") in seen:
                continue
            seen.add(link.rstrip("/"))
            fetched = await self._fetch_html(link, robots)
            if fetched is None:
                continue
            final, html = fetched
            text = html_to_text(html, include_footer=page_type == "imprint")
            result.pages.append(Page(url=final, page_type=page_type, text=text))
        return result


async def crawl(
    url: str, client: httpx.AsyncClient | None = None, delay: float = DELAY
) -> CrawlResult:
    crawler = Crawler(client=client, delay=delay)
    try:
        return await crawler.crawl(url)
    finally:
        await crawler.aclose()
