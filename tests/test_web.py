"""Tests for the access checks in front of ``--web``."""

from collections.abc import AsyncIterator

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from sgrud.web import TOKEN_PARAM, _Server, same_origin

TOKEN = "s3cret-token"
HOST = "box.example:9000"


class _HandshakeServer(_Server):
    """The server with a websocket that closes right after the handshake.

    textual-serve would start a session process for every accepted
    websocket and never wait for it, and the checks under test all run
    before the handler anyway.
    """

    async def handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        await websocket.close()
        return websocket


async def _client(token: str | None) -> AsyncIterator[TestClient]:
    # A wildcard bind, so the page URLs can only come from the Host header.
    server = _HandshakeServer("true", host="0.0.0.0", port=8000, token=token)
    async with TestClient(TestServer(await server._make_app())) as client:
        yield client


@pytest_asyncio.fixture
async def client() -> AsyncIterator[TestClient]:
    async for client in _client(TOKEN):
        yield client


@pytest_asyncio.fixture
async def open_client() -> AsyncIterator[TestClient]:
    async for client in _client(None):
        yield client


async def _handshake(client: TestClient, **headers: str) -> int:
    """Open /ws with ``headers`` and return the status of the handshake."""
    try:
        ws = await client.ws_connect("/ws", headers=headers)
    except aiohttp.WSServerHandshakeError as error:
        return error.status
    await ws.close()
    return 101


@pytest.mark.parametrize(
    ("origin", "host", "expected"),
    [
        ("http://box.example:9000", "box.example:9000", True),
        ("https://box.example:9000", "box.example:9000", True),
        ("HTTP://Box.Example:9000", "box.example:9000", True),
        ("http://box.example", "box.example", True),
        ("http://box.example:80", "box.example", True),
        ("https://box.example", "box.example", True),
        ("http://[::1]:8000", "[::1]:8000", True),
        ("http://box.example:9001", "box.example:9000", False),
        ("http://evil.example:9000", "box.example:9000", False),
        ("http://box.example", "box.example:443", False),
        ("null", "box.example:9000", False),
        ("file://", "box.example:9000", False),
        ("chrome-extension://abc", "abc", False),
        ("http://box.example:9000/path", "box.example:9000", False),
        ("http://user@box.example:9000", "box.example:9000", False),
        ("http://box.example:9000", "evil.example@box.example:9000", False),
        ("http://box.example:9000", "", False),
    ],
)
def test_same_origin(origin: str, host: str, expected: bool):
    assert same_origin(origin, host) is expected


@pytest.mark.asyncio
async def test_page_needs_the_token(client: TestClient):
    resp = await client.get("/", headers={"Host": HOST})
    assert resp.status == 403
    resp = await client.get("/", params={TOKEN_PARAM: "wrong"}, headers={"Host": HOST})
    assert resp.status == 403


@pytest.mark.asyncio
async def test_tokened_page_sets_the_cookie_and_follows_the_host_header(client: TestClient):
    resp = await client.get("/", params={TOKEN_PARAM: TOKEN}, headers={"Host": HOST})
    assert resp.status == 200
    html = await resp.text()
    assert 'src="http://box.example:9000/static/js/textual.js"' in html
    assert 'websocket-url="ws://box.example:9000/ws"' in html
    cookie = resp.cookies["sgrud_token_8000"]
    assert cookie.value == TOKEN
    assert cookie["httponly"]
    assert cookie["samesite"] == "Strict"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    # The browser now sends the cookie, so the static files load without
    # the token in their URL.
    resp = await client.get("/static/js/textual.js", headers={"Host": HOST})
    assert resp.status == 200


@pytest.mark.asyncio
async def test_static_files_and_downloads_need_the_token(client: TestClient):
    assert (await client.get("/static/js/textual.js")).status == 403
    assert (await client.get("/download/x")).status == 403
    assert (await client.get("/download/x", params={TOKEN_PARAM: TOKEN})).status == 404


@pytest.mark.asyncio
async def test_same_origin_websocket_with_the_cookie_is_accepted(client: TestClient):
    await client.get("/", params={TOKEN_PARAM: TOKEN})
    host = f"127.0.0.1:{client.port}"
    assert await _handshake(client, Origin=f"http://{host}", Host=host) == 101


@pytest.mark.asyncio
async def test_same_origin_websocket_with_the_token_in_the_query_is_accepted(
    client: TestClient,
):
    host = f"127.0.0.1:{client.port}"
    ws = await client.ws_connect(
        f"/ws?{TOKEN_PARAM}={TOKEN}&width=80&height=24",
        headers={"Origin": f"http://{host}", "Host": host},
    )
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_without_the_token_is_refused(client: TestClient):
    host = f"127.0.0.1:{client.port}"
    assert await _handshake(client, Origin=f"http://{host}", Host=host) == 403
    client.session.cookie_jar.update_cookies({"sgrud_token_8000": "wrong"})
    assert await _handshake(client, Origin=f"http://{host}", Host=host) == 403


@pytest.mark.asyncio
async def test_cross_origin_websocket_is_refused_even_with_the_token(client: TestClient):
    await client.get("/", params={TOKEN_PARAM: TOKEN})
    host = f"127.0.0.1:{client.port}"
    assert await _handshake(client, Origin="http://evil.example", Host=host) == 403
    assert await _handshake(client, Origin="null", Host=host) == 403
    # A websocket upgrade has to say where it comes from.
    assert await _handshake(client, Host=host) == 403


@pytest.mark.asyncio
async def test_cross_origin_page_request_is_refused(client: TestClient):
    resp = await client.get(
        "/", params={TOKEN_PARAM: TOKEN}, headers={"Host": HOST, "Origin": "http://evil.example"}
    )
    assert resp.status == 403


@pytest.mark.asyncio
async def test_without_a_token_only_the_origin_is_checked(open_client: TestClient):
    resp = await open_client.get("/", headers={"Host": HOST})
    assert resp.status == 200
    assert "sgrud_token_8000" not in resp.cookies
    host = f"127.0.0.1:{open_client.port}"
    assert await _handshake(open_client, Origin=f"http://{host}", Host=host) == 101
    assert await _handshake(open_client, Origin="http://evil.example", Host=host) == 403
    assert await _handshake(open_client, Host=host) == 403


def test_access_url_carries_the_token():
    server = _Server("true", public_url="http://localhost:8000", token=TOKEN)
    assert server.access_url == f"http://localhost:8000/?{TOKEN_PARAM}={TOKEN}"
    assert _Server("true", public_url="http://localhost:8000").access_url == (
        "http://localhost:8000/"
    )
