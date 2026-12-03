#
# This file is part of gunicorn released under the MIT license.
# See the NOTICE for more information.

"""ASGI WebSocket Denial Response extension, over both HTTP/1 parsers."""

import asyncio
from unittest import mock

import pytest

from gunicorn.asgi.protocol import ASGIProtocol
from gunicorn.asgi.websocket import WebSocketProtocol, WebSocketDisconnected
from gunicorn.http.errors import InvalidResponseHeader, InvalidResponseHeaderName
from test_asgi_keepalive_smuggling import (
    _FakeTransport, _build_worker, http_parser,  # noqa: F401 (fixture)
)


REQUEST = (
    b"GET /ws HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\n"
    b"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
)


def make_protocol(drain=None):
    return WebSocketProtocol(
        _FakeTransport(), {"type": "websocket", "headers": []},
        mock.AsyncMock(), mock.Mock(), drain=drain,
    )


async def request(app, parser):
    protocol = ASGIProtocol(_build_worker(asyncio.get_running_loop(), app, parser))
    transport = _FakeTransport()
    protocol.connection_made(transport)
    protocol.data_received(REQUEST)
    await asyncio.wait_for(protocol._task, 2)
    return transport


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404])
async def test_denial_status_headers_and_body(http_parser, status):
    scopes = []

    async def app(scope, receive, send):
        scopes.append(scope)
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.http.response.start", "status": status,
                    "headers": [(b"content-length", b"13"),
                                (b"set-cookie", b"a=1"), (b"set-cookie", b"b=2")]})
        await send({"type": "websocket.http.response.body", "body": b"Token expired"})

    transport = await request(app, http_parser)
    assert scopes[0]["extensions"] == {"websocket.http.response": {}}
    assert transport.written.startswith(b"HTTP/1.1 %d " % status)
    assert transport.written.endswith(b"\r\n\r\nToken expired")
    assert b"set-cookie: a=1\r\nset-cookie: b=2\r\n" in transport.written
    assert b"Connection: close\r\n" in transport.written
    assert transport.closed


@pytest.mark.asyncio
async def test_streamed_denial_ignores_application_transfer_encoding(http_parser):
    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.http.response.start", "status": 401,
                    "headers": [(b"transfer-encoding", b"gzip"),
                                (b"connection", b"keep-alive")]})
        await send({"type": "websocket.http.response.body", "body": b"token ",
                    "more_body": True})
        await send({"type": "websocket.http.response.body", "body": b"expired"})

    transport = await request(app, http_parser)
    assert b"Transfer-Encoding: chunked\r\n" in transport.written
    assert b"gzip" not in transport.written
    assert b"keep-alive" not in transport.written
    assert transport.written.endswith(b"\r\n\r\n6\r\ntoken \r\n7\r\nexpired\r\n0\r\n\r\n")
    assert transport.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 205, 304])
async def test_denial_without_content(status):
    protocol = make_protocol()
    await protocol._send({"type": "websocket.http.response.start", "status": status,
                          "headers": [(b"content-length", b"7")]})
    await protocol._send({"type": "websocket.http.response.body", "body": b"ignored"})
    headers, body = protocol.transport.written.split(b"\r\n\r\n", 1)
    assert body == b""
    assert b"Transfer-Encoding" not in headers
    if status == 204:
        assert b"content-length" not in headers.lower()
    if status == 205:
        assert b"content-length: 0" in headers.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    {"type": "websocket.http.response.body"},
    {"type": "websocket.http.response.start", "status": 101},
    {"type": "websocket.http.response.start", "status": 600},
    {"type": "websocket.http.response.start", "status": 401,
     "headers": [(b"bad\r\nname", b"value")]},
    {"type": "websocket.http.response.start", "status": 401,
     "headers": [(b"x-test", b"bad\r\nvalue")]},
    {"type": "websocket.http.response.start", "status": 401,
     "headers": [(b"content-length", b"-1")]},
    {"type": "websocket.http.response.start", "status": 401,
     "headers": [(b"content-length", b"1"), (b"content-length", b"2")]},
])
async def test_invalid_denial_does_not_write(message):
    protocol = make_protocol()
    with pytest.raises((RuntimeError, ValueError, InvalidResponseHeader, InvalidResponseHeaderName)):
        await protocol._send(message)
    assert protocol.transport.written == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", [
    "websocket.accept", "websocket.send", "websocket.close", "websocket.http.response.start",
])
async def test_only_denial_body_allowed_after_start(message_type):
    protocol = make_protocol()
    await protocol._send({"type": "websocket.http.response.start", "status": 401})
    before = protocol.transport.written
    with pytest.raises(RuntimeError):
        await protocol._send({"type": message_type, "status": 401})
    assert protocol.transport.written == before


@pytest.mark.asyncio
async def test_denial_not_allowed_after_accept():
    protocol = make_protocol()
    protocol.accepted = True
    with pytest.raises(RuntimeError):
        await protocol._send({"type": "websocket.http.response.start", "status": 401})
    assert protocol.transport.written == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"too long", b"x"])
async def test_denial_checks_content_length(body):
    protocol = make_protocol()
    await protocol._send({"type": "websocket.http.response.start", "status": 401,
                          "headers": [(b"content-length", b"2")]})
    with pytest.raises(RuntimeError):
        await protocol._send({"type": "websocket.http.response.body", "body": body})
    assert protocol.transport.closed
    assert len(protocol.transport.written.split(b"\r\n\r\n", 1)[1]) <= 2


@pytest.mark.asyncio
async def test_denial_drains_and_detects_disconnect():
    protocol = make_protocol()

    async def disconnect():
        protocol.feed_eof()

    protocol._drain = disconnect
    await protocol._send({"type": "websocket.http.response.start", "status": 401})
    before = protocol.transport.written
    with pytest.raises(WebSocketDisconnected):
        await protocol._send({"type": "websocket.http.response.body", "body": b"lost"})
    assert protocol.transport.written == before


@pytest.mark.asyncio
async def test_incomplete_denial_closes_without_second_response(http_parser):
    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.http.response.start", "status": 401})
        raise ValueError("application failed after response start")

    transport = await request(app, http_parser)
    assert transport.written.count(b"HTTP/1.1") == 1
    assert transport.written.startswith(b"HTTP/1.1 401")
    assert transport.closed


@pytest.mark.asyncio
async def test_receive_after_denial_returns_disconnect():
    protocol = make_protocol()
    await protocol._send({"type": "websocket.http.response.start", "status": 401})
    await protocol._send({"type": "websocket.http.response.body"})
    assert (await asyncio.wait_for(protocol._receive(), 1))["type"] == "websocket.disconnect"
    with pytest.raises(WebSocketDisconnected):
        await protocol._send({"type": "websocket.http.response.body"})


@pytest.mark.asyncio
async def test_denial_wakes_pending_receive():
    protocol = make_protocol()
    pending = asyncio.create_task(protocol._receive())
    await asyncio.sleep(0)
    await protocol._send({"type": "websocket.http.response.start", "status": 401})
    await protocol._send({"type": "websocket.http.response.body"})
    assert (await asyncio.wait_for(pending, 1))["type"] == "websocket.disconnect"


@pytest.mark.asyncio
async def test_disconnect_before_handshake_wakes_application():
    protocol = make_protocol()
    received = []

    async def app(scope, receive, send):
        await receive()
        protocol.feed_eof()
        received.append(await receive())

    protocol.app = app
    await asyncio.wait_for(protocol.run(), 1)
    assert received == [{"type": "websocket.disconnect", "code": 1006}]


@pytest.mark.asyncio
async def test_denial_body_waits_for_write_backpressure():
    ready = asyncio.Event()
    entered = asyncio.Event()

    async def drain():
        entered.set()
        await ready.wait()

    protocol = make_protocol(drain)
    await protocol._send({"type": "websocket.http.response.start", "status": 401})
    before = protocol.transport.written
    pending = asyncio.create_task(protocol._send(
        {"type": "websocket.http.response.body", "body": b"denied"}))
    await asyncio.wait_for(entered.wait(), 1)
    assert not pending.done()
    assert protocol.transport.written == before
    ready.set()
    await asyncio.wait_for(pending, 1)
    assert protocol.transport.written.endswith(b"6\r\ndenied\r\n0\r\n\r\n")


@pytest.mark.asyncio
async def test_no_websocket_frames_during_denial():
    protocol = make_protocol()

    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.http.response.start", "status": 401})
        # A masked ping must not get a WebSocket pong in an HTTP response.
        protocol.feed_data(b"\x89\x81abcd\x19")
        await asyncio.sleep(0)
        await send({"type": "websocket.http.response.body", "body": b"denied"})

    protocol.app = app
    await asyncio.wait_for(protocol.run(), 1)
    assert protocol.transport.written.endswith(b"\r\n\r\n6\r\ndenied\r\n0\r\n\r\n")


@pytest.mark.asyncio
async def test_denial_over_tcp(http_parser):
    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.http.response.start", "status": 401})
        await send({"type": "websocket.http.response.body", "body": b"denied"})

    loop = asyncio.get_running_loop()
    worker = _build_worker(loop, app, http_parser)
    server = await loop.create_server(lambda: ASGIProtocol(worker), "127.0.0.1", 0)
    async with server:
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        try:
            writer.write(REQUEST)
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 2)
        finally:
            writer.close()
            await writer.wait_closed()
    assert response.startswith(b"HTTP/1.1 401 Unauthorized\r\n")
    assert response.endswith(b"\r\n\r\n6\r\ndenied\r\n0\r\n\r\n")
