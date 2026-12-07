"""An httpx MockTransport serving the saved fixture site at https://acme.ai."""

from pathlib import Path

import httpx

FIXTURES = Path(__file__).parent / "fixtures" / "acme"

ROUTES = {
    "/": "home.html",
    "/pricing": "pricing.html",
    "/customers": "customers.html",
    "/team": "team.html",
    "/about": "team.html",
    "/impressum": "impressum.html",
    "/karriere": "karriere.html",
}


def make_transport(requested: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        host = request.url.host
        if host == "www.acme.ai":
            return httpx.Response(301, headers={"location": f"https://acme.ai{request.url.path}"})
        if host != "acme.ai":
            return httpx.Response(404)
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text=(FIXTURES / "robots.txt").read_text())
        name = ROUTES.get(path)
        if name is None:
            return httpx.Response(404, text="not found")
        return httpx.Response(
            200,
            text=(FIXTURES / name).read_text(),
            headers={"content-type": "text/html; charset=utf-8"},
        )

    return httpx.MockTransport(handler)


def mock_client(requested: list[str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=make_transport(requested), follow_redirects=True)
