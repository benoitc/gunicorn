#
# This file is part of gunicorn released under the MIT license.
# See the NOTICE for more information.

import io
import platform
import t
import pytest
from unittest import mock

from gunicorn import util
from gunicorn.http.body import Body, ChunkedReader, LengthReader, EOFReader
from gunicorn.http.wsgi import FileWrapper, Response
from gunicorn.http.unreader import Unreader, IterUnreader, SocketUnreader
from gunicorn.http.errors import (InvalidChunkSize, InvalidHeader, InvalidHeaderName,
                                  InvalidHTTPVersion, InvalidRequestLine, LimitRequestHeaders)
from gunicorn.http.message import TOKEN_RE


def test_method_pattern():
    assert TOKEN_RE.fullmatch("GET")
    assert TOKEN_RE.fullmatch("MKCALENDAR")
    assert not TOKEN_RE.fullmatch("GET:")
    assert not TOKEN_RE.fullmatch("GET;")
    RFC9110_5_6_2_TOKEN_DELIM = r'"(),/:;<=>?@[\]{}'
    for bad_char in RFC9110_5_6_2_TOKEN_DELIM:
        assert not TOKEN_RE.match(bad_char)


def assert_readline(payload, size, expected):
    body = Body(io.BytesIO(payload))
    assert body.readline(size) == expected


def test_readline_empty_body():
    assert_readline(b"", None, b"")
    assert_readline(b"", 1, b"")


def test_readline_zero_size():
    assert_readline(b"abc", 0, b"")
    assert_readline(b"\n", 0, b"")


def test_readline_new_line_before_size():
    body = Body(io.BytesIO(b"abc\ndef"))
    assert body.readline(4) == b"abc\n"
    assert body.readline() == b"def"


def test_readline_new_line_after_size():
    body = Body(io.BytesIO(b"abc\ndef"))
    assert body.readline(2) == b"ab"
    assert body.readline() == b"c\n"


def test_readline_no_new_line():
    body = Body(io.BytesIO(b"abcdef"))
    assert body.readline() == b"abcdef"
    body = Body(io.BytesIO(b"abcdef"))
    assert body.readline(2) == b"ab"
    assert body.readline(2) == b"cd"
    assert body.readline(2) == b"ef"


def test_readline_buffer_loaded():
    reader = io.BytesIO(b"abc\ndef")
    body = Body(reader)
    body.read(1) # load internal buffer
    reader.write(b"g\nhi")
    reader.seek(7)
    assert body.readline() == b"bc\n"
    assert body.readline() == b"defg\n"
    assert body.readline() == b"hi"


def test_readline_buffer_loaded_with_size():
    body = Body(io.BytesIO(b"abc\ndef"))
    body.read(1)  # load internal buffer
    assert body.readline(2) == b"bc"
    assert body.readline(2) == b"\n"
    assert body.readline(2) == b"de"
    assert body.readline(2) == b"f"


def test_http_header_encoding():
    """ tests whether http response headers are USASCII encoded """

    mocked_socket = mock.MagicMock()
    mocked_socket.sendall = mock.MagicMock()

    mocked_request = mock.MagicMock()
    response = Response(mocked_request, mocked_socket, None)

    # set umlaut header value - latin-1 is OK
    response.headers.append(('foo', 'häder'))
    response.send_headers()

    # set a-breve header value - unicode, non-latin-1 fails
    response = Response(mocked_request, mocked_socket, None)
    response.headers.append(('apple', 'măr'))
    with pytest.raises(UnicodeEncodeError):
        response.send_headers()

    # build our own header_str to compare against
    tosend = response.default_headers()
    tosend.extend(["%s: %s\r\n" % (k, v) for k, v in response.headers])
    header_str = "%s\r\n" % "".join(tosend)

    with pytest.raises(UnicodeEncodeError):
        mocked_socket.sendall(util.to_bytestring(header_str, "ascii"))


def test_http_invalid_response_header():
    """ tests whether http response headers are contains control chars """

    mocked_socket = mock.MagicMock()
    mocked_socket.sendall = mock.MagicMock()

    mocked_request = mock.MagicMock()
    response = Response(mocked_request, mocked_socket, None)

    with pytest.raises(InvalidHeader):
        response.start_response("200 OK", [('foo', 'essai\r\n')])

    response = Response(mocked_request, mocked_socket, None)
    with pytest.raises(InvalidHeaderName):
        response.start_response("200 OK", [('foo\r\n', 'essai')])


def test_unreader_read_when_size_is_none():
    unreader = Unreader()
    unreader.chunk = mock.MagicMock(side_effect=[b'qwerty', b'123456', b''])

    assert unreader.read(size=None) == b'qwerty'
    assert unreader.read(size=None) == b'123456'
    assert unreader.read(size=None) == b''


def test_unreader_unread():
    unreader = Unreader()
    unreader.unread(b'hi there')
    assert b'hi there' in unreader.read()


def test_unreader_unread_should_place_data_at_the_beginning_of_the_buffer():
    unreader = IterUnreader([b"abc", b"def"])
    ab = unreader.read(2)
    unreader.unread(ab)

    assert unreader.read(None) == b"abc"


def test_unreader_read_zero_size():
    unreader = Unreader()
    unreader.chunk = mock.MagicMock(side_effect=[b'qwerty', b'asdfgh'])

    assert unreader.read(size=0) == b''


def test_unreader_read_with_nonzero_size():
    unreader = Unreader()
    unreader.chunk = mock.MagicMock(side_effect=[
        b'qwerty', b'asdfgh', b'zxcvbn', b'123456', b'', b''
    ])

    assert unreader.read(size=5) == b'qwert'
    assert unreader.read(size=5) == b'yasdf'
    assert unreader.read(size=5) == b'ghzxc'
    assert unreader.read(size=5) == b'vbn12'
    assert unreader.read(size=5) == b'3456'
    assert unreader.read(size=5) == b''


def test_unreader_raises_excpetion_on_invalid_size():
    unreader = Unreader()
    with pytest.raises(TypeError):
        unreader.read(size='foobar')
    with pytest.raises(TypeError):
        unreader.read(size=3.14)
    with pytest.raises(TypeError):
        unreader.read(size=[])


def test_iter_unreader_chunk():
    iter_unreader = IterUnreader((b'ab', b'cd', b'ef'))

    assert iter_unreader.chunk() == b'ab'
    assert iter_unreader.chunk() == b'cd'
    assert iter_unreader.chunk() == b'ef'
    assert iter_unreader.chunk() == b''
    assert iter_unreader.chunk() == b''


def test_socket_unreader_chunk():
    fake_sock = t.FakeSocket(io.BytesIO(b'Lorem ipsum dolor'))
    sock_unreader = SocketUnreader(fake_sock, max_chunk=5)

    assert sock_unreader.chunk() == b'Lorem'
    assert sock_unreader.chunk() == b' ipsu'
    assert sock_unreader.chunk() == b'm dol'
    assert sock_unreader.chunk() == b'or'
    assert sock_unreader.chunk() == b''


def test_length_reader_read():
    unreader = IterUnreader((b'Lorem', b'ipsum', b'dolor', b'sit', b'amet'))
    reader = LengthReader(unreader, 13)
    assert reader.read(0) == b''
    assert reader.read(5) == b'Lorem'
    assert reader.read(6) == b'ipsumd'
    assert reader.read(4) == b'ol'
    assert reader.read(100) == b''

    reader = LengthReader(unreader, 10)
    assert reader.read(0) == b''
    assert reader.read(5) == b'orsit'
    assert reader.read(5) == b'amet'
    assert reader.read(100) == b''


class RecordingSocket(t.FakeSocket):
    """FakeSocket that remembers the size of every recv() call."""

    def __init__(self, data):
        super().__init__(io.BytesIO(data))
        self.recv_sizes = []
        self.received = []

    def recv(self, length=None):
        self.recv_sizes.append(length)
        data = super().recv(length)
        self.received.append(len(data))
        return data


def test_socket_unreader_chunk_size_hint():
    sock = RecordingSocket(b'x' * (4 * 1024 * 1024))
    unreader = SocketUnreader(sock, max_chunk=8192)
    unreader.chunk()
    unreader.chunk(100)
    unreader.chunk(64 * 1024)
    unreader.chunk(10 * 1024 * 1024)
    assert sock.recv_sizes == [8192, 8192, 64 * 1024, SocketUnreader.max_body_chunk]


def test_body_read_uses_large_recv_calls():
    # Every recv() releases the GIL; reading a body 8 KiB at a time made uploads
    # crawl when other threads of the worker were busy (one recv per 8 KiB).
    payload = bytes(range(256)) * (16 * 1024)       # 4 MiB
    sock = RecordingSocket(payload)
    body = Body(LengthReader(SocketUnreader(sock), len(payload)))
    assert body.read() == payload
    assert len(sock.recv_sizes) <= 8


def test_body_read_in_pieces_reads_ahead_within_the_body():
    # Django and Werkzeug read uploads 64 KiB at a time: the socket is still
    # read in large steps, and a step larger than the default 8 KiB never
    # reaches past the end of the body (bytes of a pipelined request read by
    # the default step stay buffered, as before).
    payload = b'a' * (3 * 1024 * 1024 + 123)
    pipelined = b'GET /next HTTP/1.1\r\n\r\n'
    sock = RecordingSocket(payload + pipelined)
    unreader = SocketUnreader(sock)
    body = Body(LengthReader(unreader, len(payload)))
    pieces = []
    while True:
        piece = body.read(64 * 1024)
        if not piece:
            break
        pieces.append(piece)
    assert b''.join(pieces) == payload
    assert len(sock.recv_sizes) <= 8
    consumed = 0
    for asked, got in zip(sock.recv_sizes, sock.received):
        assert asked <= max(8192, len(payload) - consumed)
        consumed += got
    assert unreader.read() == pipelined


@pytest.mark.skipif(platform.python_implementation() == "PyPy",
                    reason="tracemalloc is not available on PyPy")
def test_body_read_whole_body_memory_stays_close_to_body_size():
    # read() with no size reads the whole body: the readers' own buffers must
    # stay small, the only large allocation being the body handed back.
    import tracemalloc
    size = 8 * 1024 * 1024
    sock = t.FakeSocket(io.BytesIO(b'a' * size))
    body = Body(LengthReader(SocketUnreader(sock), size))
    tracemalloc.start()
    try:
        data = body.read()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(data) == size
    assert peak < 1.5 * size


def test_length_reader_read_invalid_size():
    reader = LengthReader(None, 5)
    with pytest.raises(TypeError):
        reader.read('100')
    with pytest.raises(TypeError):
        reader.read([100])
    with pytest.raises(ValueError):
        reader.read(-100)


def test_eof_reader_read():
    unreader = IterUnreader((b'Lorem', b'ipsum', b'dolor', b'sit', b'amet'))
    reader = EOFReader(unreader)

    assert reader.read(0) == b''
    assert reader.read(5) == b'Lorem'
    assert reader.read(5) == b'ipsum'
    assert reader.read(3) == b'dol'
    assert reader.read(3) == b'ors'
    assert reader.read(100) == b'itamet'
    assert reader.read(100) == b''


def test_eof_reader_read_invalid_size():
    reader = EOFReader(None)
    with pytest.raises(TypeError):
        reader.read('100')
    with pytest.raises(TypeError):
        reader.read([100])
    with pytest.raises(ValueError):
        reader.read(-100)


def test_invalid_http_version_error():
    assert str(InvalidHTTPVersion('foo')) == "Invalid HTTP Version: 'foo'"
    assert str(InvalidHTTPVersion((2, 1))) == 'Invalid HTTP Version: (2, 1)'


def _build_request_parser(payload):
    """Construct a RequestParser that drains the given bytes."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    parser = RequestParser(cfg, iter([payload]), None)
    next(iter(parser))
    return parser


def test_finish_body_drains_remainder():
    payload = (
        b"POST / HTTP/1.1\r\n"
        b"Host: example.com\r\n"
        b"Content-Length: 5\r\n"
        b"\r\n"
        b"hello"
    )
    parser = _build_request_parser(payload)
    assert parser.finish_body() is True


def test_finish_body_returns_false_when_byte_cap_exceeded():
    body = b"x" * (4096)
    payload = (
        b"POST / HTTP/1.1\r\n"
        b"Host: example.com\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
    )
    parser = _build_request_parser(payload)
    assert parser.finish_body(max_bytes=512) is False


def test_finish_body_no_cap_without_deadline():
    """Without a deadline, finish_body MUST drain the full body even when it
    exceeds _DRAIN_MAX_BYTES. The byte cap only applies under a deadline.

    Regression: a 64 KiB cap on every call silently desynced base_async/sync
    workers that iterate the parser via __next__ (which discards the return
    value), leading to the next request being misparsed from residual body
    bytes left on the wire.
    """
    body = b"x" * (128 * 1024)  # well over _DRAIN_MAX_BYTES
    payload = (
        b"POST / HTTP/1.1\r\n"
        b"Host: example.com\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
    )
    parser = _build_request_parser(payload)
    assert parser.finish_body() is True


def test_finish_body_applies_cap_only_under_deadline():
    """When a deadline is set and max_bytes is left at the default, the
    implicit _DRAIN_MAX_BYTES cap kicks in to defend against a slow client
    trickling under the deadline."""
    from gunicorn.http.parser import _DRAIN_MAX_BYTES

    body = b"x" * (_DRAIN_MAX_BYTES + 1024)
    payload = (
        b"POST / HTTP/1.1\r\n"
        b"Host: example.com\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
    )
    import time as _time
    far_future = _time.monotonic() + 60.0

    parser = _build_request_parser(payload)
    assert parser.finish_body(deadline=far_future) is False


def test_finish_body_returns_false_on_expired_deadline():
    payload = (
        b"POST / HTTP/1.1\r\n"
        b"Host: example.com\r\n"
        b"Content-Length: 100\r\n"
        b"\r\n"
        b"only-partial"
    )
    import time as _time

    parser = _build_request_parser(payload)
    # Force an already-elapsed deadline; the drain must abandon immediately.
    expired = _time.monotonic() - 1.0
    # IterUnreader has no socket; deadline path is exercised only when sock
    # is present. Stub a sock with gettimeout/settimeout to drive the branch.
    sock = mock.Mock()
    sock.gettimeout.return_value = None
    parser.unreader.sock = sock
    assert parser.finish_body(deadline=expired) is False
    sock.settimeout.assert_called_with(None)


def test_file_wrapper_iterable():
    """FileWrapper should support the iterator protocol per PEP 3333."""
    filelike = io.BytesIO(b"hello world")
    wrapper = FileWrapper(filelike, blksize=5)

    # Should be iterable
    assert hasattr(wrapper, '__iter__')
    assert hasattr(wrapper, '__next__')
    assert iter(wrapper) is wrapper

    # Should yield chunks via next()
    assert next(wrapper) == b"hello"
    assert next(wrapper) == b" worl"
    assert next(wrapper) == b"d"
    with pytest.raises(StopIteration):
        next(wrapper)

    # Also works with for loop
    filelike2 = io.BytesIO(b"abc")
    wrapper2 = FileWrapper(filelike2, blksize=2)
    chunks = list(wrapper2)
    assert chunks == [b"ab", b"c"]


def _make_response(method="GET", version=(1, 1), sendfile=False):
    sock = mock.MagicMock()
    req = mock.MagicMock()
    req.method = method
    req.version = version
    req.should_close.return_value = False
    cfg = mock.MagicMock()
    cfg.is_ssl = False
    cfg.sendfile = sendfile
    return Response(req, sock, cfg), sock


@pytest.mark.parametrize("status,method,expect_cl", [
    ("204 No Content", "GET", False),
    ("100 Continue", "GET", False),
    ("199 Custom", "GET", False),
    ("304 Not Modified", "GET", True),
    ("200 OK", "HEAD", True),
])
def test_no_body_response_strips_framing(status, method, expect_cl):
    """1xx/204 strip Content-Length; HEAD/304 keep app-supplied Content-Length."""
    resp, _ = _make_response(method=method)
    body_len = 12
    resp.start_response(status, [
        ("Content-Type", "text/plain"),
        ("Content-Length", str(body_len)),
    ])
    header_keys = [k.lower() for k, _ in resp.headers]
    if expect_cl:
        assert "content-length" in header_keys
        assert resp.response_length == body_len
    else:
        assert "content-length" not in header_keys
        assert resp.response_length is None
    assert resp.chunked is False
    assert resp._omits_body is True


def test_no_body_response_drops_body_and_warns(caplog):
    resp, _ = _make_response(method="GET")
    resp.start_response("204 No Content", [
        ("Content-Type", "text/plain"),
        ("Content-Length", "5"),
    ])
    with caplog.at_level("WARNING", logger="gunicorn.http.wsgi"):
        resp.write(b"hello")
        resp.write(b"again")
    assert resp.sent == 0
    assert sum(
        1 for r in caplog.records
        if "no-body response" in r.getMessage()
    ) == 1


@pytest.mark.parametrize("status,method,extra_headers", [
    ("200 OK", "HEAD", [("Content-Length", "0")]),
    ("204 No Content", "GET", []),
    ("304 Not Modified", "GET", []),
])
def test_no_body_sendfile_empty_file_does_not_warn(
        caplog, tmp_path, status, method, extra_headers):
    """An empty file wrapper has no body bytes to drop, so no warning."""
    path = tmp_path / "empty.txt"
    path.write_bytes(b"")
    resp, sock = _make_response(method=method, sendfile=True)
    resp.start_response(status, [("Content-Type", "text/plain")] + extra_headers)
    with open(path, "rb") as filelike:
        with caplog.at_level("WARNING", logger="gunicorn.http.wsgi"):
            resp.write_file(FileWrapper(filelike))
    assert resp.sent == 0
    sock.sendfile.assert_not_called()
    assert [
        r for r in caplog.records if "no-body response" in r.getMessage()
    ] == []


def test_no_body_sendfile_non_empty_file_warns_once(caplog, tmp_path):
    """A non-empty file wrapper really loses bytes, so it still warns once."""
    path = tmp_path / "data.txt"
    path.write_bytes(b"hello")
    resp, sock = _make_response(method="HEAD", sendfile=True)
    resp.start_response("200 OK", [
        ("Content-Type", "text/plain"),
        ("Content-Length", "5"),
    ])
    with open(path, "rb") as filelike:
        with caplog.at_level("WARNING", logger="gunicorn.http.wsgi"):
            resp.write_file(FileWrapper(filelike))
            resp.write_file(FileWrapper(filelike))
    assert resp.sent == 0
    sock.sendfile.assert_not_called()
    assert sum(
        1 for r in caplog.records
        if "no-body response" in r.getMessage()
    ) == 1


def test_normal_response_unaffected():
    resp, _ = _make_response(method="GET")
    resp.start_response("200 OK", [
        ("Content-Type", "text/plain"),
        ("Content-Length", "5"),
    ])
    assert resp._omits_body is False
    assert resp.response_length == 5
    resp.write(b"hello")
    assert resp.sent == 5


class _CountingUnreader(IterUnreader):
    """An unreader that hands out fixed-size reads and counts them."""

    def __init__(self, blocks):
        super().__init__(iter(blocks))
        self.reads = 0

    def read(self, size=None, read_ahead=None):
        self.reads += 1
        return super().read(size, read_ahead)


def _chunked_reader(unreader, field_size=8190, headers=8190 * 32):
    req = mock.Mock()
    req.limit_request_field_size = field_size
    req.max_buffer_headers = headers
    req.parse_headers.return_value = [("X-Sum", "1")]
    return req, ChunkedReader(req, unreader)


def test_chunk_size_line_is_bounded():
    """An endless chunk-size line is refused instead of read for ever."""
    unreader = _CountingUnreader([b"a" * 8192 for _ in range(1024)])   # 8MB, no CRLF
    _, reader = _chunked_reader(unreader)
    with pytest.raises(InvalidChunkSize):
        reader.parse_chunk_size(unreader)
    assert unreader.reads <= 3, "kept reading well past the limit"


def test_trailer_section_is_bounded():
    """An endless trailer section is refused instead of read for ever."""
    unreader = _CountingUnreader([b"x" * 8192 for _ in range(1024)])
    _, reader = _chunked_reader(unreader, headers=8190)
    with pytest.raises(LimitRequestHeaders):
        reader.parse_trailers(unreader, b"")
    assert unreader.reads <= 3, "kept reading well past the limit"


def test_chunked_message_split_across_reads():
    """Terminators straddling two reads are found, and long lines still parse.

    Delivered a byte at a time, so every chunk-size line, chunk terminator
    and the trailer section are split at every possible offset.
    """
    message = (b"1;padding=" + b"x" * 200 + b"\r\n"
               b"a\r\n"
               b"2\r\nbc\r\n"
               b"0\r\n"
               b"X-Sum: 1\r\n\r\n"
               b"leftover")
    unreader = IterUnreader(iter([message[i:i + 1] for i in range(len(message))]))
    req, reader = _chunked_reader(unreader)
    assert Body(reader).read(100) == b"abc"
    assert req.parse_headers.call_args[0][0] == b"X-Sum: 1"
    # Whatever followed the message is left for the next request
    assert b"".join(iter(unreader.read, b"")) == b"leftover"


def test_request_target_rejects_raw_nul_but_allows_percent_encoded():
    """Raw NUL in the request-target is 400; percent-encoded %00 is still a URI."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')

    parser = RequestParser(cfg, [b"GET /\x00 HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    with pytest.raises(InvalidRequestLine):
        next(parser)

    parser = RequestParser(cfg, [b"GET /%00 HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    req = next(parser)
    assert req.uri == "/%00"
    assert req.path == "/%00"


@pytest.mark.parametrize("ws", [b"\x0b", b"\x0c", b"\x85", b"\xa0"])
def test_transfer_encoding_non_http_whitespace_rejected(ws):
    """Only SP/HTAB are whitespace around Transfer-Encoding tokens."""
    from gunicorn.config import Config
    from gunicorn.http.errors import UnsupportedTransferCoding
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    data = (b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked" + ws
            + b"\r\n\r\n0\r\n\r\n")
    with pytest.raises((InvalidHeader, UnsupportedTransferCoding)):
        next(RequestParser(cfg, [data], None))


@pytest.mark.parametrize("status", [
    "200 OK\r\nSet-Cookie: x=1",
    "200 OK\nX: 1",
    "200 O\x00K",
    "20 OK",
    "2000 OK",
    "OK",
    "200  OK\r",
])
def test_http_invalid_response_status(status):
    """The status line is 3DIGIT then an optional reason phrase (RFC 9112 4)."""
    response = Response(mock.MagicMock(), mock.MagicMock(), None)
    with pytest.raises(ValueError):
        response.start_response(status, [])


@pytest.mark.parametrize("status", ["200 OK", "404 Not Found", "200", "599 \xe9t\xe9"])
def test_http_valid_response_status(status):
    response, _ = _make_response()
    response.start_response(status, [])
    assert response.status == status


def test_http_response_status_must_be_str():
    response = Response(mock.MagicMock(), mock.MagicMock(), None)
    with pytest.raises(TypeError):
        response.start_response(b"200 OK", [])


def test_one_empty_line_before_request_line_is_ignored():
    """RFC 9112 2.2, also when the CRLF is split across reads."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    chunks = [b"\r", b"\nGET /x HTTP/1.1\r\nHost: a\r\n\r\n"]
    req = next(RequestParser(cfg, chunks, None))
    assert req.path == "/x"


@pytest.mark.parametrize("http_parser", ["python", "fast"])
@pytest.mark.parametrize("lead", [b"", b"\r\n"])
@pytest.mark.parametrize("length,accepted", [(64, True), (65, False)])
def test_request_line_limit_after_empty_line(http_parser, lead, length, accepted):
    """limit_request_line measures the request line itself, also after the
    one empty line RFC 9112 2.2 allows before it, with both parsers."""
    from gunicorn.config import Config
    from gunicorn.http.errors import LimitRequestLine
    from gunicorn.http.parser import RequestParser

    if http_parser == "fast":
        pytest.importorskip("gunicorn_h1c")
    cfg = Config()
    cfg.set('http_parser', http_parser)
    cfg.set('limit_request_line', 64)
    target = b"/" + b"a" * (length - len(b"GET  HTTP/1.1") - 1)
    line = b"GET " + target + b" HTTP/1.1"
    assert len(line) == length
    data = lead + line + b"\r\nHost: a\r\n\r\n"
    parser = RequestParser(cfg, [data], None)
    if accepted:
        assert next(parser).path == target.decode()
    else:
        with pytest.raises(LimitRequestLine):
            next(parser)


def test_body_read_error_stops_the_connection():
    """A body that fails to read (here a repeated singleton field in the
    trailers) leaves the start of the next request unknown: the parser must
    not keep the connection alive or serve what follows."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    data = (b"POST /a HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nhello\r\n0\r\n"
            b"Content-Type: a\r\nContent-Type: b\r\n\r\n"
            b"GET /admin HTTP/1.1\r\nHost: x\r\n\r\n")
    parser = RequestParser(cfg, [data], None)
    req = next(parser)
    with pytest.raises(InvalidHeader):
        req.body.read()

    assert parser.finish_body() is False
    with pytest.raises(StopIteration):
        next(parser)


def test_repeated_headers_joined_in_order():
    """Repeated fields become one comma-joined environ value, in order."""
    from gunicorn.config import Config
    from gunicorn.http import wsgi
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    data = (b"GET / HTTP/1.1\r\nHost: x\r\n"
            b"X-A: 1\r\nCookie: c=1\r\nX-A: 2\r\nX-A: 3\r\n\r\n")
    req = next(RequestParser(cfg, [data], ('127.0.0.1', 1)))
    sock = mock.Mock()
    sock.getsockname.return_value = ('127.0.0.1', 8000)
    _, environ = wsgi.create(req, sock, ('127.0.0.1', 1), ('127.0.0.1', 8000), cfg)
    assert environ['HTTP_X_A'] == "1,2,3"
    assert environ['HTTP_COOKIE'] == "c=1"


@pytest.mark.parametrize("target", [b"/caf\xc3\xa9", b"/a\xe9", b"/?q=\xff"])
def test_request_target_rejects_non_ascii(target):
    """RFC 9112 3.2 / RFC 3986 2: non-ASCII must be percent-encoded."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    parser = RequestParser(cfg, [b"GET " + target + b" HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    with pytest.raises(InvalidRequestLine):
        next(parser)


def test_request_target_accepts_percent_encoded_non_ascii():
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    parser = RequestParser(cfg, [b"GET /caf%C3%A9 HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    assert next(parser).uri == "/caf%C3%A9"


class _RecordingSocket:
    """recv() from a fixed byte string, recording the size asked for."""

    def __init__(self, data):
        self.data = data
        self.asked = []

    def recv(self, n):
        self.asked.append(n)
        out, self.data = self.data[:n], self.data[n:]
        return out


def _chunked_request(chunks, after=b""):
    body = b"".join(b"%x\r\n%s\r\n" % (len(c), c) for c in chunks) + b"0\r\n\r\n"
    return (b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
            + body + after)


def test_chunked_body_reads_follow_chunk_size():
    """Chunk data is read in steps as large as the chunk (#2596), never past
    the end of the chunk."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    chunk = b"a" * (300 * 1024)
    sock = _RecordingSocket(_chunked_request([chunk]))
    req = next(RequestParser(cfg, sock, None))
    sock.asked.clear()
    assert req.body.read() == chunk
    assert max(sock.asked) > 8192
    assert max(sock.asked) <= len(chunk)


@pytest.mark.parametrize("chunks", [
    [b"x" * 7] * 500,
    [b"y" * (1 << 20), b"z" * 3],
], ids=["many-small", "few-large"])
def test_chunked_body_content_and_pipelined_request(chunks):
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    cfg = Config()
    cfg.set('http_parser', 'python')
    after = b"GET /next HTTP/1.1\r\nHost: x\r\n\r\n"
    sock = _RecordingSocket(_chunked_request(chunks, after))
    parser = RequestParser(cfg, sock, None)
    req = next(parser)
    assert req.body.read() == b"".join(chunks)
    assert next(parser).path == "/next"


@pytest.mark.parametrize("http_parser", ["python", "fast"])
def test_connect_ends_the_connection(http_parser):
    """RFC 9931 section 8: what follows a CONNECT is tunnel data; it is never
    served as another request, whatever the application answered."""
    from gunicorn.config import Config
    from gunicorn.http.parser import RequestParser

    if http_parser == "fast":
        pytest.importorskip("gunicorn_h1c")
    cfg = Config()
    cfg.set('http_parser', http_parser)
    data = (b"CONNECT no-such.example:443 HTTP/1.1\r\nHost: no-such.example:443\r\n\r\n"
            b"POST /upload HTTP/1.1\r\nHost: proxy.example\r\nContent-Length: 0\r\n\r\n")
    parser = RequestParser(cfg, [data], None)
    req = next(parser)
    assert req.method == "CONNECT"
    assert req.should_close()
    with pytest.raises(StopIteration):
        next(parser)


def test_invalid_response_header_value_not_in_error():
    """The error names the header but never carries its value, which may be
    sensitive (a cookie, a token)."""
    from gunicorn.http.errors import InvalidResponseHeader

    response = Response(mock.MagicMock(), mock.MagicMock(), None)
    with pytest.raises(InvalidResponseHeader) as info:
        response.start_response("200 OK", [("X-Token", "secret\r\nSet-Cookie: x=1")])
    assert "secret" not in str(info.value)
    assert "X-Token" in str(info.value)


def _proxy_v1_config():
    from gunicorn.config import Config

    cfg = Config()
    cfg.set("proxy_protocol", "v1")
    cfg.set("http_parser", "python")
    return cfg


def test_proxy_v1_unterminated_header_bounded():
    """WSGI _parse_proxy_protocol_v1 rejects unterminated headers at 107 bytes."""
    from gunicorn.http.errors import InvalidProxyLine
    from gunicorn.http.parser import RequestParser

    chunks_read = 0

    def chunk_stream():
        nonlocal chunks_read
        chunks_read += 1
        yield b"PROXY "
        for _ in range(100):
            chunks_read += 1
            yield b"A" * 16

    parser = RequestParser(_proxy_v1_config(), chunk_stream(), None)
    with pytest.raises(InvalidProxyLine, match="too long"):
        next(parser)
    assert chunks_read <= 8


def test_proxy_v1_oversized_line_rejected():
    """WSGI _parse_proxy_protocol_v1 rejects lines longer than 107 bytes."""
    from gunicorn.http.errors import InvalidProxyLine
    from gunicorn.http.parser import RequestParser

    line = b"PROXY UNKNOWN " + b"A" * 92 + b"\r\n"
    assert len(line) == 108
    parser = RequestParser(_proxy_v1_config(), [line + b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    with pytest.raises(InvalidProxyLine, match="too long"):
        next(parser)


@pytest.mark.parametrize("bad_header", [
    b"PROXY TCP4 192.168.0.1 192.168.0.11 56324 443\n",
    b"PROXY TCP4 192.168.0.1 192.168.0.11 56324\r443\r\n",
], ids=["bare-lf", "bare-cr"])
def test_proxy_v1_bare_lf_and_cr_rejected(bad_header):
    """WSGI _parse_proxy_protocol_v1 rejects bare LF and bare CR framing."""
    from gunicorn.http.errors import InvalidProxyLine
    from gunicorn.http.parser import RequestParser

    parser = RequestParser(_proxy_v1_config(), [bad_header + b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    with pytest.raises(InvalidProxyLine):
        next(parser)


@pytest.mark.parametrize("port", ["+80", "080", "8_0", "-0"])
def test_proxy_v1_strict_ports_rejected(port):
    """WSGI _parse_proxy_protocol_v1 rejects non-canonical port values."""
    from gunicorn.http.errors import InvalidProxyLine
    from gunicorn.http.parser import RequestParser

    line = f"PROXY TCP4 192.168.0.1 192.168.0.11 {port} 443\r\n".encode("ascii")
    parser = RequestParser(_proxy_v1_config(), [line + b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"], None)
    with pytest.raises(InvalidProxyLine, match="invalid port"):
        next(parser)


def test_proxy_v1_strict_ports_and_max_length_accepted():
    """WSGI _parse_proxy_protocol_v1 accepts port 0 and a split-CRLF 104-byte IPv6 header."""
    from gunicorn.http.parser import RequestParser

    ipv6 = (
        b"PROXY TCP6 "
        b"ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff "
        b"ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff "
        b"65535 65535\r\n"
    )
    assert len(ipv6) == 104
    parser = RequestParser(
        _proxy_v1_config(),
        [ipv6[:-1], b"\nGET / HTTP/1.1\r\nHost: x\r\n\r\n"],
        None,
    )
    req = next(parser)
    assert req.proxy_protocol_info["proxy_protocol"] == "TCP6"
    assert req.proxy_protocol_info["client_port"] == 65535

    zero_port = b"PROXY TCP4 192.168.0.1 192.168.0.11 0 443\r\nGET / HTTP/1.1\r\nHost: x\r\n\r\n"
    req_zero = next(RequestParser(_proxy_v1_config(), [zero_port], None))
    assert req_zero.proxy_protocol_info["client_port"] == 0
