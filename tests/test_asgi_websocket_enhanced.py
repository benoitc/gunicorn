#
# This file is part of gunicorn released under the MIT license.
# See the NOTICE for more information.

"""
Enhanced WebSocket ASGI tests.

Tests for WebSocket message size limits, connection rejection,
subprotocol negotiation, and compression per ASGI 3.0 and RFC 6455.
"""

import struct
from unittest import mock

import pytest


# ============================================================================
# WebSocket Message Size Tests
# ============================================================================

class TestWebSocketMessageSizeLimits:
    """Test WebSocket message size limits and close code 1009."""

    def test_close_code_1009_defined(self):
        """Close code 1009 (message too big) should be defined."""
        from gunicorn.asgi.websocket import CLOSE_MESSAGE_TOO_BIG

        assert CLOSE_MESSAGE_TOO_BIG == 1009

    def test_control_frame_max_payload_125_bytes(self):
        """Control frames have max payload of 125 bytes (RFC 6455)."""
        # Close frame max reason: 125 - 2 (close code) = 123 bytes
        from gunicorn.asgi.websocket import CLOSE_NORMAL

        max_reason = "x" * 123
        payload = struct.pack("!H", CLOSE_NORMAL) + max_reason.encode("utf-8")

        assert len(payload) == 125

    @pytest.mark.asyncio
    async def test_close_reason_truncation_keeps_valid_utf8(self):
        """A truncated close reason remains valid UTF-8 (RFC 6455 §5.5.1)."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        transport = mock.Mock()
        protocol = WebSocketProtocol(transport, {}, mock.Mock(), mock.Mock())
        # 122 ASCII bytes followed by a two-byte character does not fit in
        # 123 bytes. The character must be dropped whole, not cut in half.
        await protocol._send_close(1000, "x" * 122 + "é")

        frame = transport.write.call_args.args[0]
        payload_len = frame[1] & 0x7f
        payload = frame[2:2 + payload_len]
        assert len(payload) <= 125
        assert payload[2:].decode("utf-8") == "x" * 122

    def test_text_message_encoding(self):
        """Text messages should be UTF-8."""
        # Large valid UTF-8 message
        large_text = "Hello " * 1000
        encoded = large_text.encode("utf-8")

        assert isinstance(encoded, bytes)
        assert len(encoded) == 6000

    def test_binary_message_allowed(self):
        """Binary messages can contain any bytes."""
        binary_data = bytes(range(256)) * 10

        assert len(binary_data) == 2560
        assert isinstance(binary_data, bytes)


# ============================================================================
# WebSocket Connection Rejection Tests
# ============================================================================

class TestWebSocketConnectionRejection:
    """Test WebSocket connection rejection responses."""

    def _create_protocol(self, scope=None):
        """Create a WebSocketProtocol instance."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        if scope is None:
            scope = {
                "type": "websocket",
                "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")],
            }

        transport = mock.Mock()

        return WebSocketProtocol(
            transport=transport,
            scope=scope,
            app=mock.AsyncMock(),
            log=mock.Mock(),
        )

    @pytest.mark.asyncio
    async def test_reject_before_accept_closes_connection(self):
        """Rejecting before accept should close with HTTP response."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        # Send close without accepting
        await protocol._send({"type": "websocket.close", "code": 1000})

        assert protocol.closed is True
        written = b"".join(c.args[0] for c in protocol.transport.write.call_args_list)
        assert written.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert b"\x88" not in written  # no WebSocket close frame
        protocol.transport.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_with_custom_code(self):
        """Close can specify custom close code."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        # Accept first
        await protocol._send({"type": "websocket.accept"})

        # Then close with custom code
        await protocol._send({
            "type": "websocket.close",
            "code": 4000,
            "reason": "Custom close"
        })

        assert protocol.closed is True
        # Verify close frame was sent (write called)
        assert protocol.transport.write.call_count >= 2

    @pytest.mark.asyncio
    async def test_close_with_reason(self):
        """Close can include reason string."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({"type": "websocket.accept"})
        await protocol._send({
            "type": "websocket.close",
            "code": 1000,
            "reason": "Normal closure"
        })

        assert protocol.closed is True
        # Close frame was written
        assert protocol.transport.write.call_count >= 2


# ============================================================================
# WebSocket Subprotocol Tests
# ============================================================================

class TestWebSocketSubprotocols:
    """Test WebSocket subprotocol negotiation."""

    def _create_protocol(self, subprotocols=None):
        """Create a WebSocketProtocol with optional subprotocols."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        headers = [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")]
        if subprotocols:
            headers.append((b"sec-websocket-protocol", ", ".join(subprotocols).encode()))

        scope = {
            "type": "websocket",
            "headers": headers,
            "subprotocols": subprotocols or [],
        }

        transport = mock.Mock()

        return WebSocketProtocol(
            transport=transport,
            scope=scope,
            app=mock.AsyncMock(),
            log=mock.Mock(),
        )

    @pytest.mark.asyncio
    async def test_accept_without_subprotocol(self):
        """Accept without subprotocol should work."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({"type": "websocket.accept"})

        assert protocol.accepted is True

    @pytest.mark.asyncio
    async def test_accept_with_subprotocol(self):
        """Accept with subprotocol should include it in response."""
        protocol = self._create_protocol(subprotocols=["graphql-ws", "chat"])
        protocol.transport.write = mock.Mock()

        await protocol._send({
            "type": "websocket.accept",
            "subprotocol": "graphql-ws"
        })

        assert protocol.accepted is True

    def test_subprotocol_in_scope(self):
        """Subprotocols should be available in scope."""
        protocol = self._create_protocol(subprotocols=["graphql-ws", "chat"])

        assert "subprotocols" in protocol.scope
        assert protocol.scope["subprotocols"] == ["graphql-ws", "chat"]


# ============================================================================
# WebSocket Accept Message Tests
# ============================================================================

class TestWebSocketAcceptMessage:
    """Test WebSocket accept message handling."""

    def _create_protocol(self):
        """Create a WebSocketProtocol instance."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        scope = {
            "type": "websocket",
            "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")],
        }

        transport = mock.Mock()

        return WebSocketProtocol(
            transport=transport,
            scope=scope,
            app=mock.AsyncMock(),
            log=mock.Mock(),
        )

    @pytest.mark.asyncio
    async def test_accept_sets_accepted_flag(self):
        """Accepting should set the accepted flag."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        assert protocol.accepted is False

        await protocol._send({"type": "websocket.accept"})

        assert protocol.accepted is True

    @pytest.mark.asyncio
    async def test_accept_with_headers(self):
        """Accept can include additional headers."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({
            "type": "websocket.accept",
            "headers": [
                (b"x-custom-header", b"custom-value"),
            ],
        })

        assert protocol.accepted is True

    @pytest.mark.asyncio
    async def test_double_accept_raises(self):
        """Accepting twice should raise RuntimeError."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({"type": "websocket.accept"})

        with pytest.raises(RuntimeError, match="already accepted"):
            await protocol._send({"type": "websocket.accept"})


# ============================================================================
# WebSocket Send Message Tests
# ============================================================================

class TestWebSocketSendMessages:
    """Test WebSocket send message handling."""

    def _create_protocol(self):
        """Create a WebSocketProtocol instance."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        scope = {
            "type": "websocket",
            "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")],
        }

        transport = mock.Mock()

        return WebSocketProtocol(
            transport=transport,
            scope=scope,
            app=mock.AsyncMock(),
            log=mock.Mock(),
        )

    @pytest.mark.asyncio
    async def test_send_text_message(self):
        """Sending text message should work after accept."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({"type": "websocket.accept"})
        await protocol._send({
            "type": "websocket.send",
            "text": "Hello, WebSocket!"
        })

        # Verify write was called (for accept and send)
        assert protocol.transport.write.call_count >= 2

    @pytest.mark.asyncio
    async def test_send_binary_message(self):
        """Sending binary message should work after accept."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({"type": "websocket.accept"})
        await protocol._send({
            "type": "websocket.send",
            "bytes": b"\x00\x01\x02\x03"
        })

        assert protocol.transport.write.call_count >= 2

    @pytest.mark.asyncio
    async def test_send_before_accept_raises(self):
        """Sending before accept should raise RuntimeError."""
        protocol = self._create_protocol()

        with pytest.raises(RuntimeError, match="not accepted"):
            await protocol._send({
                "type": "websocket.send",
                "text": "Hello"
            })

    @pytest.mark.asyncio
    async def test_send_after_close_raises(self):
        """Sending after close should raise RuntimeError."""
        protocol = self._create_protocol()
        protocol.transport.write = mock.Mock()

        await protocol._send({"type": "websocket.accept"})
        await protocol._send({"type": "websocket.close", "code": 1000})

        with pytest.raises(RuntimeError, match="closed"):
            await protocol._send({
                "type": "websocket.send",
                "text": "Hello"
            })


# ============================================================================
# WebSocket Frame Building Tests
# ============================================================================

class TestWebSocketFrameBuilding:
    """Test WebSocket frame construction."""

    def _create_protocol(self):
        """Create a WebSocketProtocol instance."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        scope = {
            "type": "websocket",
            "headers": [],
        }

        return WebSocketProtocol(
            transport=mock.Mock(),
            scope=scope,
            app=mock.AsyncMock(),
            log=mock.Mock(),
        )

    def test_frame_header_fin_bit(self):
        """FIN bit should be set for complete messages."""
        # FIN=1, opcode=1 (text) = 0b10000001 = 0x81
        first_byte = 0x81
        assert (first_byte >> 7) & 1 == 1  # FIN set
        assert first_byte & 0x0F == 1  # OPCODE text

    def test_frame_header_mask_bit(self):
        """Server frames should NOT have MASK bit set."""
        # Server to client: MASK=0
        # Length 5, no mask = 0b00000101 = 0x05
        second_byte = 0x05
        assert (second_byte >> 7) & 1 == 0  # MASK not set
        assert second_byte & 0x7F == 5  # Length

    def test_frame_length_encoding_small(self):
        """Small payloads (< 126) use 7-bit length."""
        length = 100
        second_byte = length
        assert second_byte & 0x7F == 100

    def test_frame_length_encoding_medium(self):
        """Medium payloads (126-65535) use 16-bit length."""
        length = 1000
        # Indicator byte
        indicator = 126
        # Extended length as big-endian 16-bit
        extended = struct.pack("!H", length)

        assert indicator == 126
        assert struct.unpack("!H", extended)[0] == 1000

    def test_frame_length_encoding_large(self):
        """Large payloads (> 65535) use 64-bit length."""
        length = 100000
        # Indicator byte
        indicator = 127
        # Extended length as big-endian 64-bit
        extended = struct.pack("!Q", length)

        assert indicator == 127
        assert struct.unpack("!Q", extended)[0] == 100000


# ============================================================================
# WebSocket Close Code Tests
# ============================================================================

class TestWebSocketCloseCodes:
    """Test WebSocket close code handling."""

    def test_all_close_codes_defined(self):
        """All standard close codes should be defined."""
        from gunicorn.asgi import websocket

        assert websocket.CLOSE_NORMAL == 1000
        assert websocket.CLOSE_GOING_AWAY == 1001
        assert websocket.CLOSE_PROTOCOL_ERROR == 1002
        assert websocket.CLOSE_UNSUPPORTED == 1003
        assert websocket.CLOSE_NO_STATUS == 1005
        assert websocket.CLOSE_ABNORMAL == 1006
        assert websocket.CLOSE_INVALID_DATA == 1007
        assert websocket.CLOSE_POLICY_VIOLATION == 1008
        assert websocket.CLOSE_MESSAGE_TOO_BIG == 1009
        assert websocket.CLOSE_MANDATORY_EXT == 1010
        assert websocket.CLOSE_INTERNAL_ERROR == 1011

    def test_close_code_payload_format(self):
        """Close frame payload should be code + optional reason."""
        from gunicorn.asgi.websocket import CLOSE_NORMAL

        # Just code
        payload_code_only = struct.pack("!H", CLOSE_NORMAL)
        assert len(payload_code_only) == 2

        # Code + reason
        reason = "Goodbye"
        payload_with_reason = struct.pack("!H", CLOSE_NORMAL) + reason.encode("utf-8")
        assert len(payload_with_reason) == 2 + len(reason)


# ============================================================================
# WebSocket Receive Queue Tests
# ============================================================================

class TestWebSocketReceiveQueue:
    """Test WebSocket receive queue handling."""

    def _create_protocol(self):
        """Create a WebSocketProtocol instance."""
        from gunicorn.asgi.websocket import WebSocketProtocol

        scope = {
            "type": "websocket",
            "headers": [],
        }

        return WebSocketProtocol(
            transport=mock.Mock(),
            scope=scope,
            app=mock.AsyncMock(),
            log=mock.Mock(),
        )

    @pytest.mark.asyncio
    async def test_receive_returns_from_queue(self):
        """Receive should return messages from the queue."""
        protocol = self._create_protocol()

        # Put a connect message on the queue
        await protocol._receive_queue.put({"type": "websocket.connect"})

        # Receive should return it
        message = await protocol._receive()
        assert message["type"] == "websocket.connect"

    @pytest.mark.asyncio
    async def test_receive_blocks_on_empty_queue(self):
        """Receive should block when queue is empty."""
        import asyncio
        protocol = self._create_protocol()

        # Start receive task
        receive_task = asyncio.create_task(protocol._receive())

        # Give it a moment
        await asyncio.sleep(0.01)

        # Should not be done yet (blocked)
        assert not receive_task.done()

        # Put a message
        await protocol._receive_queue.put({"type": "websocket.connect"})

        # Now should complete
        message = await asyncio.wait_for(receive_task, timeout=1.0)
        assert message["type"] == "websocket.connect"


# ============================================================================
# Client-initiated close
# ============================================================================


def _client_close_frame(code=1000):
    """A masked close frame, as a client sends it (RFC 6455 5.3, 5.5.1)."""
    payload = struct.pack("!H", code)
    mask = b"\x01\x02\x03\x04"
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes([0x88, 0x80 | len(payload)]) + mask + masked


@pytest.mark.asyncio
async def test_client_close_delivers_disconnect():
    """When the client closes, the app's next receive() returns
    websocket.disconnect with the client's code instead of waiting."""
    import asyncio
    from gunicorn.asgi.websocket import WebSocketProtocol

    received = []
    proto_ref = []

    async def app(scope, receive, send):
        received.append(await receive())
        await send({"type": "websocket.accept"})
        proto_ref[0].feed_data(_client_close_frame(1000))
        received.append(await asyncio.wait_for(receive(), timeout=2))

    scope = {
        "type": "websocket",
        "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")],
    }
    protocol = WebSocketProtocol(
        transport=mock.Mock(), scope=scope, app=app, log=mock.Mock())
    proto_ref.append(protocol)
    await asyncio.wait_for(protocol.run(), timeout=5)

    assert received[0] == {"type": "websocket.connect"}
    assert received[1]["type"] == "websocket.disconnect"
    assert received[1]["code"] == 1000


# ============================================================================
# Message size limit and backpressure
# ============================================================================


def _client_frame(opcode, payload=b"", fin=True, declared_len=None):
    """A masked client frame; ``declared_len`` overrides the length field."""
    length = len(payload) if declared_len is None else declared_len
    first = (0x80 if fin else 0) | opcode
    if length < 126:
        header = bytes([first, 0x80 | length])
    elif length < 65536:
        header = bytes([first, 0x80 | 126]) + struct.pack("!H", length)
    else:
        header = bytes([first, 0x80 | 127]) + struct.pack("!Q", length)
    mask = b"\x01\x02\x03\x04"
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return header + mask + masked


def _close_codes(transport):
    """Close codes in the frames the server wrote."""
    codes = []
    for call in transport.write.call_args_list:
        data = call.args[0]
        if data[:1] == b"\x88" and len(data) >= 4:
            codes.append(struct.unpack("!H", data[2:4])[0])
    return codes


async def _run_ws(frames, max_message_size=1024, receive_all=True):
    """Accept, feed ``frames``, and collect what the app receives."""
    import asyncio
    from gunicorn.asgi.websocket import WebSocketProtocol

    received = []
    ref = []

    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        for frame in frames:
            ref[0].feed_data(frame)
        if not receive_all:
            await asyncio.sleep(0.05)
            return
        while True:
            message = await asyncio.wait_for(receive(), timeout=2)
            received.append(message)
            if message["type"] == "websocket.disconnect":
                return

    transport = mock.Mock()
    protocol = WebSocketProtocol(
        transport=transport,
        scope={"type": "websocket",
               "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")]},
        app=app, log=mock.Mock(), max_message_size=max_message_size)
    ref.append(protocol)
    await asyncio.wait_for(protocol.run(), timeout=10)
    return protocol, transport, received


@pytest.mark.asyncio
async def test_frame_over_limit_closes_1009_before_reading():
    """A frame declaring 1 TiB is refused from its header alone."""
    protocol, transport, received = await _run_ws(
        [_client_frame(0x2, b"x" * 10, declared_len=1 << 40)])
    assert 1009 in _close_codes(transport)
    assert received[-1]["type"] == "websocket.disconnect"
    assert not any(m["type"] == "websocket.receive" for m in received)


@pytest.mark.asyncio
async def test_fragmented_message_over_limit_closes_1009():
    frames = [_client_frame(0x2, b"a" * 600, fin=False),
              _client_frame(0x0, b"b" * 600, fin=True)]
    _, transport, received = await _run_ws(frames)
    assert 1009 in _close_codes(transport)
    assert not any(m["type"] == "websocket.receive" for m in received)


@pytest.mark.asyncio
async def test_message_at_limit_is_delivered():
    frames = [_client_frame(0x2, b"a" * 1024), _client_frame(0x8, struct.pack("!H", 1000))]
    _, _, received = await _run_ws(frames)
    assert received[0] == {"type": "websocket.receive", "bytes": b"a" * 1024}


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", [
    _client_frame(0x9, b"p" * 126),
    _client_frame(0x9, b"ping", fin=False),
], ids=["ping-over-125", "fragmented-ping"])
async def test_invalid_control_frame_closes_1002(frame):
    """RFC 6455 5.5: control frames are unfragmented, at most 125 bytes."""
    _, transport, _ = await _run_ws([frame])
    assert 1002 in _close_codes(transport)


@pytest.mark.asyncio
async def test_frame_larger_than_read_buffer_is_read():
    """Pausing the socket must not stop a frame bigger than the pause
    threshold from being read."""
    from gunicorn.asgi.websocket import READ_BUFFER_HIGH_WATER
    payload = b"z" * (READ_BUFFER_HIGH_WATER * 3)
    frames = [_client_frame(0x2, payload), _client_frame(0x8, struct.pack("!H", 1000))]
    _, transport, received = await _run_ws(frames, max_message_size=0)
    assert received[0] == {"type": "websocket.receive", "bytes": payload}
    assert transport.pause_reading.called


@pytest.mark.asyncio
async def test_unread_messages_are_bounded():
    """An app that stops calling receive() does not make the queue grow
    without bound, and the socket is paused."""
    from gunicorn.asgi.websocket import RECEIVE_QUEUE_HIGH_WATER
    frames = [_client_frame(0x2, b"m" * 100) for _ in range(5000)]
    frames.append(_client_frame(0x8, struct.pack("!H", 1000)))
    protocol, transport, _ = await _run_ws(frames, receive_all=False)
    assert protocol._receive_queue.qsize() <= RECEIVE_QUEUE_HIGH_WATER + 1
    assert transport.pause_reading.called


# ============================================================================
# RFC 6455 frame rules
# ============================================================================


def _raw_client_frame(first, length_bytes, payload):
    """A masked frame with a hand-built length field."""
    mask = b"\x01\x02\x03\x04"
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes([first]) + length_bytes + mask + masked


_CLOSE_1000 = _client_frame(0x8, struct.pack("!H", 1000))


@pytest.mark.asyncio
@pytest.mark.parametrize("frames, code", [
    # 5.4: a new data frame while a fragmented message is unfinished
    ([_client_frame(0x1, b"he", fin=False), _client_frame(0x1, b"llo")], 1002),
    # 5.2: reserved opcodes
    ([_client_frame(0x3, b"x")], 1002),
    ([_client_frame(0xB, b"x")], 1002),
    # 5.2: non-minimal 16-bit length, non-minimal 64-bit length, MSB set
    ([_raw_client_frame(0x82, bytes([0x80 | 126]) + struct.pack("!H", 5), b"hello")], 1002),
    ([_raw_client_frame(0x82, bytes([0x80 | 127]) + struct.pack("!Q", 5), b"hello")], 1002),
    ([_raw_client_frame(0x82, bytes([0x80 | 127]) + struct.pack("!Q", 1 << 63), b"")], 1002),
    # 5.5.1 / 7.4: close body of one byte, reserved or out-of-range codes
    ([_client_frame(0x8, b"\x03")], 1002),
    ([_client_frame(0x8, struct.pack("!H", 1005))], 1002),
    ([_client_frame(0x8, struct.pack("!H", 999))], 1002),
    ([_client_frame(0x8, struct.pack("!H", 2000))], 1002),
    # 8.1: invalid UTF-8 in a close reason or a text message
    ([_client_frame(0x8, struct.pack("!H", 1000) + b"\xff")], 1007),
    ([_client_frame(0x1, b"\xff\xfe"), _CLOSE_1000], 1007),
], ids=["interleaved", "opcode-3", "opcode-b", "len16-minimal", "len64-minimal",
        "len64-msb", "close-1-byte", "close-1005", "close-999", "close-2000",
        "close-reason-utf8", "text-utf8"])
async def test_invalid_frames_fail_the_connection(frames, code):
    _, transport, received = await _run_ws(frames, max_message_size=0)
    assert _close_codes(transport)[-1] == code, _close_codes(transport)
    assert not any(m["type"] == "websocket.receive" for m in received)


@pytest.mark.asyncio
@pytest.mark.parametrize("close, reply", [
    (_client_frame(0x8, struct.pack("!H", 1000)), 1000),
    (_client_frame(0x8, struct.pack("!H", 4001) + b"bye"), 4001),
    (_client_frame(0x8, b""), 1000),
], ids=["1000", "4001-with-reason", "empty"])
async def test_valid_close_is_answered(close, reply):
    """A valid client close is echoed as before; an empty one gets 1000,
    since 1005 must never be sent."""
    _, transport, received = await _run_ws([close], max_message_size=0)
    assert _close_codes(transport) == [reply]
    assert received[-1]["type"] == "websocket.disconnect"


@pytest.mark.asyncio
async def test_fragmented_text_with_control_frame_between_is_delivered():
    """A ping between fragments is allowed (5.4); the message arrives whole."""
    frames = [_client_frame(0x1, b"hel", fin=False), _client_frame(0x9, b"p"),
              _client_frame(0x0, b"lo"), _CLOSE_1000]
    _, _, received = await _run_ws(frames, max_message_size=0)
    assert received[0] == {"type": "websocket.receive", "text": "hello"}


@pytest.mark.asyncio
@pytest.mark.parametrize("behaviour, status", [
    ("return", b"403"), ("raise", b"500"),
], ids=["returns-without-accept", "raises-before-accept"])
async def test_app_ending_before_accept_gets_http_response(behaviour, status):
    """ASGI: a handshake the app never accepts is refused with HTTP."""
    import asyncio
    from gunicorn.asgi.websocket import WebSocketProtocol

    async def app(scope, receive, send):
        await receive()
        if behaviour == "raise":
            raise ValueError("boom")

    transport = mock.Mock()
    protocol = WebSocketProtocol(
        transport=transport,
        scope={"type": "websocket",
               "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")]},
        app=app, log=mock.Mock())
    await asyncio.wait_for(protocol.run(), timeout=2)
    written = b"".join(c.args[0] for c in transport.write.call_args_list)
    assert written.startswith(b"HTTP/1.1 " + status), written


@pytest.mark.asyncio
async def test_send_waits_while_the_client_is_not_reading():
    """websocket.send waits for the transport to drain, like an HTTP
    response, so a slow client does not grow the write buffer."""
    import asyncio
    from gunicorn.asgi.protocol import FlowControl
    from gunicorn.asgi.websocket import WebSocketProtocol

    transport = mock.Mock()
    flow = FlowControl(transport)
    protocol = WebSocketProtocol(
        transport=transport,
        scope={"type": "websocket",
               "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")]},
        app=mock.AsyncMock(), log=mock.Mock(), drain=flow.drain)
    await protocol._send({"type": "websocket.accept"})
    writes = transport.write.call_count

    flow.pause_writing()
    send = asyncio.ensure_future(protocol._send({"type": "websocket.send", "bytes": b"x"}))
    await asyncio.sleep(0.01)
    assert not send.done()
    assert transport.write.call_count == writes

    flow.resume_writing()
    await asyncio.wait_for(send, timeout=1)
    assert transport.write.call_count == writes + 1


@pytest.mark.asyncio
async def test_send_after_close_raises_an_oserror_that_is_still_a_runtimeerror():
    """ASGI 2.4: send on a closed connection raises an OSError subclass;
    it stays a RuntimeError for code written against older gunicorn."""
    from gunicorn.asgi.protocol import ClientDisconnected
    from gunicorn.asgi.websocket import WebSocketProtocol

    protocol = WebSocketProtocol(
        transport=mock.Mock(),
        scope={"type": "websocket",
               "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")]},
        app=mock.AsyncMock(), log=mock.Mock())
    await protocol._send({"type": "websocket.accept"})
    protocol.closed = True
    with pytest.raises(ClientDisconnected) as info:
        await protocol._send({"type": "websocket.send", "text": "x"})
    assert isinstance(info.value, OSError)
    assert isinstance(info.value, RuntimeError)


@pytest.mark.asyncio
async def test_send_after_close_escaping_the_app_is_not_logged_as_error():
    import asyncio
    from gunicorn.asgi.websocket import WebSocketProtocol

    ref = []

    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        ref[0].closed = True
        await send({"type": "websocket.send", "text": "late"})

    log = mock.Mock()
    protocol = WebSocketProtocol(
        transport=mock.Mock(),
        scope={"type": "websocket",
               "headers": [(b"sec-websocket-key", b"dGhlIHNhbXBsZSBub25jZQ==")]},
        app=app, log=log)
    ref.append(protocol)
    await asyncio.wait_for(protocol.run(), timeout=2)
    log.exception.assert_not_called()
