"""Tests for the menu download checks (redirects, private addresses, file types).

Run with: python -m pytest tests (needs httpx, beautifulsoup4 and pytest).
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
from pathlib import Path
import sys

import httpx
import pytest

# Load menu.py on its own so the tests do not need Home Assistant installed.
_spec = importlib.util.spec_from_file_location(
    "schoolsoft_menu", Path(__file__).parents[1] / "custom_components/schoolsoft_plus/menu.py"
)
menu = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = menu
_spec.loader.exec_module(menu)

PDF = b"%PDF-1.4 test"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
DNS = {
    "school.example": "93.184.216.34",
    "files.example": "93.184.216.35",
    "evil.example": "192.168.1.10",
    "meta.example": "169.254.169.254",
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    async def resolve(host, port):
        if host not in DNS:
            raise OSError("unknown host")
        return [ipaddress.ip_address(DNS[host])]

    monkeypatch.setattr(menu, "_async_resolve", resolve)


def run(handler, link="https://school.example/menu.pdf"):
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            return await menu.async_download(client, link, "")

    try:
        return asyncio.run(go()), seen
    except ValueError as err:
        err.seen = seen
        raise


def test_pdf_download():
    result, seen = run(lambda r: httpx.Response(200, content=PDF))
    assert result.content_type == "application/pdf"
    assert seen == ["https://school.example/menu.pdf"]


def test_png_ignores_declared_type():
    result, _ = run(lambda r: httpx.Response(200, content=PNG, headers={"content-type": "text/plain"}))
    assert result.content_type == "image/png"
    assert result.is_image


def test_public_redirect_is_followed():
    def handler(r):
        if r.url.host == "school.example":
            return httpx.Response(302, headers={"location": "https://files.example/x.pdf"})
        return httpx.Response(200, content=PDF)

    result, seen = run(handler)
    assert result.content_type == "application/pdf"
    assert seen == ["https://school.example/menu.pdf", "https://files.example/x.pdf"]


def test_relative_redirect_is_followed():
    def handler(r):
        if r.url.path == "/menu.pdf":
            return httpx.Response(301, headers={"location": "/real.pdf"})
        return httpx.Response(200, content=PDF)

    _, seen = run(handler)
    assert seen[-1] == "https://school.example/real.pdf"


@pytest.mark.parametrize(
    "link",
    [
        "http://127.0.0.1:8123/api/",
        "http://192.168.1.1/",
        "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://100.64.0.1/",
        "https://evil.example/menu.pdf",
        "https://meta.example/",
    ],
)
def test_private_targets_are_refused(link):
    with pytest.raises(ValueError, match="local or private") as exc:
        run(lambda r: httpx.Response(200, content=PDF), link)
    assert exc.value.seen == []


@pytest.mark.parametrize(
    "location", ["http://127.0.0.1:8123/", "http://192.168.1.1/admin", "https://evil.example/x"]
)
def test_redirect_to_private_target_is_refused(location):
    def handler(r):
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(ValueError, match="local or private") as exc:
        run(handler)
    assert exc.value.seen == ["https://school.example/menu.pdf"]


@pytest.mark.parametrize("link", ["file:///etc/passwd", "ftp://school.example/menu.pdf", "https:///nohost"])
def test_non_http_links_are_refused(link):
    with pytest.raises(ValueError, match="not an http"):
        run(lambda r: httpx.Response(200, content=PDF), link)


def test_redirect_loop_is_limited():
    def handler(r):
        return httpx.Response(302, headers={"location": str(r.url)})

    with pytest.raises(ValueError, match="redirected more than"):
        run(handler)


def test_unresolvable_host_is_refused():
    with pytest.raises(ValueError, match="Could not resolve"):
        run(lambda r: httpx.Response(200, content=PDF), "https://nowhere.example/")


@pytest.mark.parametrize(
    ("body", "ctype"),
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "image/svg+xml"),
        (b"<html>hi</html>", "image/png"),
        (b"just text", ""),
    ],
)
def test_unsafe_file_types_are_refused(body, ctype):
    with pytest.raises(ValueError, match="not a PDF"):
        run(lambda r: httpx.Response(200, content=body, headers={"content-type": ctype}))


def test_html_page_gives_sharing_hint():
    with pytest.raises(ValueError, match="web page"):
        run(lambda r: httpx.Response(200, content=b"<html></html>", headers={"content-type": "text/html"}))


def test_svg_menu_is_not_an_image():
    stored = menu.SchoolMenu(
        link="", label="", content=b"<svg/>", content_type="image/svg+xml", filename="", digest="", fetched=None
    )
    assert not stored.is_image
