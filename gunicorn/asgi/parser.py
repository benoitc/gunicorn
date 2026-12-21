#
# This file is part of gunicorn released under the MIT license.
# See the NOTICE for more information.

"""
HTTP parser for ASGI workers.

Provides callback-based parsing using either the fast C parser (gunicorn_h1c)
or the pure Python PythonProtocol fallback.
"""

import re
import socket
import struct
from enum import IntEnum

from gunicorn.http.body import CHUNK_EXT_RE


class ParseError(Exception):
    """Base error raised during HTTP parsing."""


class InvalidProxyLine(ParseError):
    """Invalid PROXY protocol v1 line."""


class InvalidProxyHeader(ParseError):
    """Invalid PROXY protocol v2 header."""


# PROXY protocol v2 constants
PP_V2_SIGNATURE = b"\x0D\x0A\x0D\x0A\x00\x0D\x0A\x51\x55\x49\x54\x0A"


# RFC 9110 section 6.5.1: fields forbidden in trailers because they alter
# routing, framing, or authentication.
RFC9110_6_5_1_FORBIDDEN_TRAILER = frozenset((
    b"host",
    b"content-length",
    b"transfer-encoding",
    b"trailer",
    b"authorization",
    b"te",
))


class PPCommand(IntEnum):
    """PROXY protocol v2 commands."""
    LOCAL = 0x0
    PROXY = 0x1


class PPFamily(IntEnum):
    """PROXY protocol v2 address families."""
    UNSPEC = 0x0
    INET = 0x1   # IPv4
    INET6 = 0x2  # IPv6
    UNIX = 0x3


class PPProtocol(IntEnum):
    """PROXY protocol v2 transport protocols."""
    UNSPEC = 0x0
    STREAM = 0x1  # TCP
    DGRAM = 0x2   # UDP


class LimitRequestLine(ParseError):
    """Request line exceeds configured limit."""


class LimitRequestHeaders(ParseError):
    """Too many headers or header field too large."""


class InvalidRequestLine(ParseError):
    """Invalid request line."""


class InvalidRequestMethod(ParseError):
    """Invalid HTTP method."""


class InvalidHTTPVersion(ParseError):
    """Invalid HTTP version."""


class InvalidHeaderName(ParseError):
    """Invalid header name."""


class InvalidHeader(ParseError):
    """Invalid header value."""


class UnsupportedTransferCoding(ParseError):
    """Unsupported Transfer-Encoding value."""


class InvalidChunkSize(ParseError):
    """Invalid chunk size in chunked transfer encoding."""


class InvalidChunkExtension(ParseError):
    """Invalid chunk extension per RFC 9112."""


class ChunkMissingTerminator(ParseError):
    """Chunk data not followed by the required CRLF per RFC 9112."""


# RFC 9110 section 5.3: fields whose grammar admits only a single member, so a
# second occurrence cannot be merged and makes the message ambiguous. Lowercase
# because that is how _finalize_headers() stores names. content-length belongs
# to this class too but is validated separately, alongside its value.
RFC9110_5_3_SINGLETON_FIELDS = frozenset((
    b'host',
    b'content-type',
))

# RFC 9112 section 3.2: the request-target uses the URI grammar of RFC 3986,
# whose characters are printable ASCII (section 2); anything else must be
# percent-encoded (section 2.1). Controls, DEL and bytes 0x80-0xFF are refused.
RFC9112_TARGET_INVALID = re.compile(rb"[^\x21-\x7e]")

# Bounds used while waiting for a line terminator when the matching limit is
# 0 (unlimited): the same values the WSGI parser and the C parser fall back to.
MAX_UNLIMITED_REQUEST_LINE = 1024 * 1024
DEFAULT_MAX_FIELD_LINE = 8190
DEFAULT_MAX_FIELDS = 32768


class PythonProtocol:
    """Callback-based HTTP/1.1 parser (pure Python fallback).

    Mirrors H1CProtocol interface for seamless switching between
    the C extension and pure Python implementations.

    Callbacks:
        on_message_begin: () -> None - Called when request starts
        on_url: (url: bytes) -> None - Called with request URL/path
        on_header: (name: bytes, value: bytes) -> None - Called for each header
        on_headers_complete: () -> bool - Called when headers done (return True to skip body)
        on_body: (chunk: bytes) -> None - Called with body data chunks
        on_message_complete: () -> None - Called when request is complete
    """

    __slots__ = (
        '_on_message_begin', '_on_url', '_on_header',
        '_on_headers_complete', '_on_body', '_on_message_complete',
        '_state', '_buffer', '_headers_list',
        'method', 'path', 'http_version', 'headers',
        'content_length', 'is_chunked', 'should_keep_alive', 'is_complete',
        '_body_remaining', '_skip_body',
        '_chunk_state', '_chunk_size', '_chunk_remaining',
        '_limit_request_line', '_limit_request_fields', '_limit_request_field_size',
        '_permit_unconventional_http_method', '_permit_unconventional_http_version',
        '_header_count', '_scan_from', '_empty_line_skipped',
        '_proxy_protocol', '_proxy_protocol_info', '_proxy_protocol_done',
    )

    def __init__(
        self,
        on_message_begin=None,
        on_url=None,
        on_header=None,
        on_headers_complete=None,
        on_body=None,
        on_message_complete=None,
        limit_request_line=8190,
        limit_request_fields=100,
        limit_request_field_size=8190,
        permit_unconventional_http_method=False,
        permit_unconventional_http_version=False,
        proxy_protocol='off',
    ):
        self._on_message_begin = on_message_begin
        self._on_url = on_url
        self._on_header = on_header
        self._on_headers_complete = on_headers_complete
        self._on_body = on_body
        self._on_message_complete = on_message_complete

        # Store limits
        self._limit_request_line = limit_request_line
        self._limit_request_fields = limit_request_fields
        self._limit_request_field_size = limit_request_field_size
        self._permit_unconventional_http_method = permit_unconventional_http_method
        self._permit_unconventional_http_version = permit_unconventional_http_version
        self._header_count = 0
        self._scan_from = 0
        self._empty_line_skipped = False

        # Proxy protocol
        self._proxy_protocol = proxy_protocol
        self._proxy_protocol_info = None
        self._proxy_protocol_done = proxy_protocol == 'off'

        # Parser state: proxy_protocol, request_line, headers, body, chunked_size, chunked_data, complete
        self._state = 'proxy_protocol' if proxy_protocol != 'off' else 'request_line'
        self._buffer = bytearray()
        self._headers_list = []

        # Request info (populated during parsing)
        self.method = None
        self.path = None
        self.http_version = None
        self.headers = []
        self.content_length = None
        self.is_chunked = False
        self.should_keep_alive = True
        self.is_complete = False

        # Body state
        self._body_remaining = 0
        self._skip_body = False

        # Chunked transfer state
        self._chunk_state = 'size'  # size, data, trailer
        self._chunk_size = 0
        self._chunk_remaining = 0

    def feed(self, data):
        """Process data, fire callbacks synchronously.

        Args:
            data: bytes or bytearray of incoming data

        Raises:
            ParseError: If the HTTP request is malformed
        """
        self._buffer.extend(data)

        while self._buffer:
            if self._state == 'proxy_protocol':
                if not self._parse_proxy_protocol():
                    break
            elif self._state == 'request_line':
                if not self._parse_request_line():
                    break
            elif self._state == 'headers':
                if not self._parse_headers():
                    break
            elif self._state == 'body':
                if not self._parse_body():
                    break
            elif self._state == 'chunked':
                if not self._parse_chunked_body():
                    break
            else:
                break

    def remaining(self):
        """Bytes fed after the completed message (b'' if none or not complete).

        Matches the accessor H1CProtocol gained in 0.6.8, so a caller does not
        have to know which parser it holds. Nothing extra is buffered here:
        feed() leaves the state loop once the message completes, and both the
        content-length and chunked paths delete what they consume.
        """
        if not self.is_complete:
            return b''
        return bytes(self._buffer)

    @property
    def remaining_truncated(self):
        """Always False: this parser keeps the whole tail, uncapped."""
        return False

    @property
    def proxy_protocol_info(self):
        """Return proxy protocol info if parsed."""
        return self._proxy_protocol_info

    def reset(self):
        """Reset for next request (keepalive)."""
        self._state = 'request_line'
        self._buffer.clear()
        self._headers_list = []
        self.method = None
        self.path = None
        self.http_version = None
        self.headers = []
        self.content_length = None
        self.is_chunked = False
        self.should_keep_alive = True
        self.is_complete = False
        self._body_remaining = 0
        self._skip_body = False
        self._chunk_state = 'size'
        self._chunk_size = 0
        self._chunk_remaining = 0
        self._header_count = 0
        self._scan_from = 0
        self._empty_line_skipped = False

    def finish(self):
        """Mark parsing complete for EOF handling.

        Call when no more data will be received. Handles edge cases like
        chunked encoding without final trailer CRLF.
        """
        if self._state == 'chunked' and self._chunk_state == 'trailer':
            # All body data received, just missing final CRLF
            self._state = 'complete'
            self.is_complete = True
            if self._on_message_complete:
                self._on_message_complete()

    def _parse_proxy_protocol(self):
        """Parse PROXY protocol header if enabled.

        Returns True if parsing is complete (or not applicable),
        False if more data is needed.
        """
        # Need at least 12 bytes to detect v2 signature or check for v1 prefix
        if len(self._buffer) < 12:
            return False

        mode = self._proxy_protocol

        # Check for v2 signature first
        if mode in ('v2', 'auto') and self._buffer[:12] == PP_V2_SIGNATURE:
            return self._parse_proxy_protocol_v2()

        # Check for v1 prefix
        if mode in ('v1', 'auto') and self._buffer[:6] == b'PROXY ':
            return self._parse_proxy_protocol_v1()

        # Not proxy protocol - continue with normal parsing
        self._proxy_protocol_done = True
        self._state = 'request_line'
        return True

    def _parse_proxy_protocol_v1(self):
        """Parse PROXY protocol v1 (text format).

        Format: PROXY <PROTO> <SRC_ADDR> <DST_ADDR> <SRC_PORT> <DST_PORT>\r\n
        """
        # Find end of line
        idx = self._buffer.find(b'\r\n')
        if idx == -1:
            # Need more data - v1 header can be up to 107 bytes
            if len(self._buffer) > 107:
                raise InvalidProxyLine("PROXY v1 header too long")
            return False

        line = bytes(self._buffer[:idx]).decode('latin-1')
        del self._buffer[:idx + 2]

        # Parse the line
        parts = line.split(' ')
        if len(parts) < 2:
            raise InvalidProxyLine("Invalid PROXY v1 line")

        proto = parts[1].upper()

        if proto == 'UNKNOWN':
            # Unknown protocol - no address info
            self._proxy_protocol_info = {
                'proxy_protocol': 'UNKNOWN',
                'client_addr': None,
                'client_port': None,
                'proxy_addr': None,
                'proxy_port': None,
            }
        elif proto in ('TCP4', 'TCP6'):
            if len(parts) != 6:
                raise InvalidProxyLine("Invalid PROXY v1 line for %s" % proto)

            s_addr = parts[2]
            d_addr = parts[3]

            # Validate addresses with the appropriate family.  WSGI does the
            # same in gunicorn/http/message.py:_parse_proxy_protocol_v1.
            af = socket.AF_INET if proto == 'TCP4' else socket.AF_INET6
            try:
                socket.inet_pton(af, s_addr)
                socket.inet_pton(af, d_addr)
            except (OSError, ValueError):
                raise InvalidProxyLine("Invalid PROXY v1 %s address" % proto)

            try:
                s_port = int(parts[4])
                d_port = int(parts[5])
            except ValueError as e:
                raise InvalidProxyLine("Invalid PROXY v1 port: %s" % e)

            if not (0 <= s_port <= 65535 and 0 <= d_port <= 65535):
                raise InvalidProxyLine("Invalid PROXY v1 port range")

            self._proxy_protocol_info = {
                'proxy_protocol': proto,
                'client_addr': s_addr,
                'client_port': s_port,
                'proxy_addr': d_addr,
                'proxy_port': d_port,
            }
        else:
            raise InvalidProxyLine("Unknown PROXY v1 protocol: %s" % proto)

        self._proxy_protocol_done = True
        self._state = 'request_line'
        return True

    def _parse_proxy_protocol_v2(self):
        """Parse PROXY protocol v2 (binary format)."""
        # Need at least 16 bytes for header
        if len(self._buffer) < 16:
            return False

        # Parse header
        ver_cmd = self._buffer[12]
        fam_prot = self._buffer[13]
        length = struct.unpack('>H', bytes(self._buffer[14:16]))[0]

        # Check version
        version = (ver_cmd & 0xF0) >> 4
        if version != 2:
            raise InvalidProxyHeader("Unsupported PROXY v2 version: %d" % version)

        # Check command
        command = ver_cmd & 0x0F
        if command not in (PPCommand.LOCAL, PPCommand.PROXY):
            raise InvalidProxyHeader("Unsupported PROXY v2 command: %d" % command)

        # Check if we have the complete header
        total_size = 16 + length
        if len(self._buffer) < total_size:
            return False

        # Extract address data
        addr_data = bytes(self._buffer[16:total_size])
        del self._buffer[:total_size]

        # Handle LOCAL command
        if command == PPCommand.LOCAL:
            self._proxy_protocol_info = {
                'proxy_protocol': 'LOCAL',
                'client_addr': None,
                'client_port': None,
                'proxy_addr': None,
                'proxy_port': None,
            }
            self._proxy_protocol_done = True
            self._state = 'request_line'
            return True

        # Parse address family and protocol
        family = (fam_prot & 0xF0) >> 4
        protocol = fam_prot & 0x0F

        # gunicorn is an HTTP server; only TCP (STREAM) makes sense.  WSGI
        # rejects non-STREAM at gunicorn/http/message.py:_parse_proxy_protocol_v2.
        if family in (PPFamily.INET, PPFamily.INET6) and protocol != PPProtocol.STREAM:
            raise InvalidProxyHeader(
                "PROXY v2: only TCP (STREAM) protocol is supported"
            )

        if family == PPFamily.INET:
            # IPv4
            if len(addr_data) < 12:
                raise InvalidProxyHeader("Invalid PROXY v2 IPv4 address data")
            s_addr = '.'.join(str(b) for b in addr_data[:4])
            d_addr = '.'.join(str(b) for b in addr_data[4:8])
            s_port = struct.unpack('>H', addr_data[8:10])[0]
            d_port = struct.unpack('>H', addr_data[10:12])[0]
            proto = 'TCP4'

        elif family == PPFamily.INET6:
            # IPv6
            if len(addr_data) < 36:
                raise InvalidProxyHeader("Invalid PROXY v2 IPv6 address data")
            # Format IPv6 addresses
            s_words = struct.unpack('>8H', addr_data[:16])
            d_words = struct.unpack('>8H', addr_data[16:32])
            s_addr = ':'.join('%x' % w for w in s_words)
            d_addr = ':'.join('%x' % w for w in d_words)
            s_port = struct.unpack('>H', addr_data[32:34])[0]
            d_port = struct.unpack('>H', addr_data[34:36])[0]
            proto = 'TCP6'

        elif family == PPFamily.UNSPEC:
            # Unspecified address family
            self._proxy_protocol_info = {
                'proxy_protocol': 'UNSPEC',
                'client_addr': None,
                'client_port': None,
                'proxy_addr': None,
                'proxy_port': None,
            }
            self._proxy_protocol_done = True
            self._state = 'request_line'
            return True

        else:
            raise InvalidProxyHeader("Unsupported PROXY v2 address family: %d" % family)

        self._proxy_protocol_info = {
            'proxy_protocol': proto,
            'client_addr': s_addr,
            'client_port': s_port,
            'proxy_addr': d_addr,
            'proxy_port': d_port,
        }

        self._proxy_protocol_done = True
        self._state = 'request_line'
        return True

    def _find_line(self, limit, error):
        """Return the index of the next CRLF in the buffer, or -1.

        Only bytes not scanned on a previous call are scanned again, and a
        buffer that can no longer hold a line of at most ``limit`` bytes
        raises ``error`` instead of growing until a terminator arrives.
        """
        idx = self._buffer.find(b'\r\n', self._scan_from)
        # RFC 9112 section 2.2: lines end with CRLF. An LF before the first
        # CRLF (or with none yet) ends a line on its own; reject it, as
        # gunicorn_h1c does, instead of waiting for a CRLF that may never
        # come. Bytes before _scan_from were checked on an earlier call.
        if self._buffer.find(b'\n', self._scan_from,
                             idx if idx != -1 else len(self._buffer)) != -1:
            raise ParseError(
                "Bare LF as line terminator, CRLF required (RFC 9112 section 2.2)")
        if idx == -1:
            if len(self._buffer) > limit + 1:
                raise error
            # keep a trailing CR: it may be the start of the terminator
            self._scan_from = max(len(self._buffer) - 1, 0)
            return -1
        self._scan_from = 0
        return idx

    def _line_limit(self):
        return self._limit_request_field_size or DEFAULT_MAX_FIELD_LINE

    def _parse_request_line(self):
        """Parse request line, return True if complete."""
        # RFC 9112 section 2.2: ignore one empty line (CRLF) received before
        # the request line, as gunicorn_h1c does. Only one, and only CRLF.
        if not self._empty_line_skipped:
            if self._buffer[:1] == b'\r' and len(self._buffer) < 2:
                return False
            if self._buffer[:2] == b'\r\n':
                del self._buffer[:2]
                self._scan_from = 0
            self._empty_line_skipped = True

        idx = self._find_line(
            self._limit_request_line or MAX_UNLIMITED_REQUEST_LINE,
            LimitRequestLine("Request line is too large"))
        if idx == -1:
            return False

        # Check request line length limit
        if self._limit_request_line > 0 and idx > self._limit_request_line:
            raise LimitRequestLine("Request line is too large")

        line = bytes(self._buffer[:idx])
        del self._buffer[:idx + 2]

        # Parse: METHOD PATH HTTP/x.y
        parts = line.split(b' ', 2)
        if len(parts) != 3:
            raise InvalidRequestLine("Invalid request line")

        self.method = parts[0]
        self.path = parts[1]

        # RFC 9112 3.2 / RFC 3986 2: printable ASCII only, the rest must be
        # percent-encoded.
        if RFC9112_TARGET_INVALID.search(self.path):
            raise InvalidRequestLine("Invalid request line")

        # Validate method
        if not self._permit_unconventional_http_method:
            if not self._is_valid_method(self.method):
                raise InvalidRequestMethod(self.method.decode('latin-1'))

        # RFC 9112 section 3.2.4: asterisk-form is only valid with OPTIONS.
        if self.path == b'*' and self.method != b'OPTIONS':
            raise InvalidRequestLine("Invalid request line")

        # RFC 9112 section 3.2.3: authority-form is only valid with CONNECT.
        if (self.method != b'CONNECT'
                and self.path != b'*'
                and not self.path.startswith(b'/')
                and b'://' not in self.path):
            raise InvalidRequestLine("Invalid request line")

        # Parse version
        version = parts[2]
        if version == b'HTTP/1.1':
            self.http_version = (1, 1)
        elif version == b'HTTP/1.0':
            self.http_version = (1, 0)
        else:
            if not self._permit_unconventional_http_version:
                raise InvalidHTTPVersion(version.decode('latin-1'))
            # Try to parse other HTTP/1.x versions if permitted
            if version.startswith(b'HTTP/1.'):
                try:
                    minor = int(version[7:])
                    self.http_version = (1, minor)
                except ValueError:
                    raise InvalidHTTPVersion(version.decode('latin-1'))
            else:
                raise InvalidHTTPVersion(version.decode('latin-1'))

        if self._on_message_begin:
            self._on_message_begin()
        if self._on_url:
            self._on_url(self.path)

        self._state = 'headers'
        return True

    def _parse_headers(self):
        """Parse headers, return True if headers are complete."""
        while True:
            idx = self._find_line(
                self._line_limit(),
                LimitRequestHeaders("Request header field is too large"))
            if idx == -1:
                return False

            line = bytes(self._buffer[:idx])
            del self._buffer[:idx + 2]

            if not line:
                # Empty line = end of headers
                self._finalize_headers()
                return True

            # Check header field size limit (include CRLF in size to match WSGI parser)
            if self._limit_request_field_size > 0 and len(line) + 2 > self._limit_request_field_size:
                raise LimitRequestHeaders("Request header field is too large")

            # Check header count limit
            self._header_count += 1
            if self._limit_request_fields > 0 and self._header_count > self._limit_request_fields:
                raise LimitRequestHeaders("Too many headers")

            # Parse header
            colon = line.find(b':')
            if colon == -1:
                raise InvalidHeader("Missing colon in header")

            # RFC 9112 section 5.1: no whitespace is allowed between the field
            # name and the colon, and a server must reject a message that has
            # it. Do not strip the name: a stripped "Transfer-Encoding :" or a
            # leading-space " Content-Length:" would be read as a framing header
            # here while the WSGI parser (TOKEN_RE) and a well-behaved proxy
            # reject or fold it, which desyncs the two and smuggles a request.
            # _is_valid_token already rejects SP/HTAB, so leaving them in place
            # makes such a name fail validation instead of being accepted.
            name = line[:colon]
            if not self._is_valid_token(name):
                raise InvalidHeaderName(name.decode('latin-1'))

            value = line[colon + 1:].strip(b" \t")
            if self._has_invalid_header_chars(value):
                raise InvalidHeader("Invalid characters in header value")

            # Store lowercase name for internal use
            name_lower = name.lower()
            self._headers_list.append((name_lower, value))

            if self._on_header:
                self._on_header(name_lower, value)

    def _finalize_headers(self):
        """Called when all headers received.

        Validates headers for request smuggling vulnerabilities:
        - Rejects duplicate Content-Length headers
        - Rejects duplicate Host and Content-Type headers
        - Rejects requests with both Content-Length and Transfer-Encoding
        - Rejects chunked Transfer-Encoding in HTTP/1.0
        - Rejects stacked chunked encoding
        - Validates Transfer-Encoding values
        """
        self.headers = self._headers_list

        # Extract and validate content-length and transfer-encoding
        content_length = None
        chunked = False
        transfer_encoding = False
        seen_singletons = set()

        for name, value in self.headers:
            # RFC 9110 section 5.3: these admit a single member only, so a
            # repeat cannot be merged and leaves the message ambiguous.
            # content-length is handled separately just below.
            if name in RFC9110_5_3_SINGLETON_FIELDS:
                if name in seen_singletons:
                    raise InvalidHeader(
                        "Duplicate %s header" % name.decode('latin-1'))
                seen_singletons.add(name)

            if name == b'content-length':
                # Reject duplicate Content-Length headers (request smuggling vector)
                if content_length is not None:
                    raise InvalidHeader("Duplicate Content-Length header")
                # RFC 9110 section 8.6: Content-Length = 1*DIGIT. int() on
                # its own also takes a sign and underscores, which a proxy
                # framing by the same header will not.
                if not value.isdigit():
                    raise InvalidHeader("Invalid Content-Length value")
                content_length = int(value)

            elif name == b'transfer-encoding':
                transfer_encoding = True
                # Properly parse comma-separated Transfer-Encoding values
                # per RFC 9112 Section 6.1
                vals = [v.strip(b" \t") for v in value.split(b',')]
                for val in vals:
                    val_lower = val.lower()
                    if val_lower == b'chunked':
                        # Reject stacked chunked encoding (request smuggling vector)
                        if chunked:
                            raise InvalidHeader("Stacked chunked encoding")
                        chunked = True
                    elif val_lower == b'identity':
                        # identity after chunked is invalid
                        if chunked:
                            raise InvalidHeader("Invalid Transfer-Encoding after chunked")
                    elif val_lower in (b'compress', b'deflate', b'gzip'):
                        # Compression after chunked is invalid
                        if chunked:
                            raise InvalidHeader("Invalid Transfer-Encoding after chunked")
                        # Mark connection for close (unsupported but valid)
                        self.should_keep_alive = False
                    else:
                        # Reject unknown transfer codings
                        raise UnsupportedTransferCoding(val.decode('latin-1'))

            elif name == b'connection':
                val = value.lower()
                if b'close' in val:
                    self.should_keep_alive = False
                elif b'keep-alive' in val:
                    self.should_keep_alive = True

        # RFC 9112 section 6.3: a request whose Transfer-Encoding does not
        # end with chunked has no length that can be determined; it MUST be
        # answered with 400, whatever Content-Length says.
        if transfer_encoding and not chunked:
            raise InvalidHeader("Transfer-Encoding does not end with chunked")

        # Security checks for request smuggling prevention
        if chunked:
            # Reject chunked in HTTP/1.0 (RFC 9112 Section 6.1)
            if self.http_version < (1, 1):
                raise InvalidHeader("Chunked encoding not allowed in HTTP/1.0")
            # Reject Content-Length with Transfer-Encoding (request smuggling vector)
            if content_length is not None:
                raise InvalidHeader("Content-Length with Transfer-Encoding")
            self.is_chunked = True
            self.content_length = None
            self._body_remaining = -1  # Chunked mode
        elif content_length is not None:
            self.content_length = content_length
            self._body_remaining = content_length
        else:
            # No body
            self.content_length = None
            self._body_remaining = 0

        # HTTP/1.0 defaults to close
        if self.http_version == (1, 0) and self.should_keep_alive:
            # Only keep-alive if explicitly requested
            has_keepalive = any(
                name == b'connection' and b'keep-alive' in value.lower()
                for name, value in self.headers
            )
            if not has_keepalive:
                self.should_keep_alive = False

        if self._on_headers_complete:
            self._skip_body = self._on_headers_complete()

        # Determine next state
        if self._skip_body:
            self._state = 'complete'
            self.is_complete = True
            if self._on_message_complete:
                self._on_message_complete()
        elif self.is_chunked:
            self._state = 'chunked'
            self._chunk_state = 'size'
        elif self.content_length and self.content_length > 0:
            self._state = 'body'
        else:
            # No body
            self._state = 'complete'
            self.is_complete = True
            if self._on_message_complete:
                self._on_message_complete()

    def _parse_body(self):
        """Parse Content-Length delimited body."""
        if not self._buffer or self._body_remaining <= 0:
            return False

        chunk_size = min(len(self._buffer), self._body_remaining)
        chunk = bytes(self._buffer[:chunk_size])
        del self._buffer[:chunk_size]
        self._body_remaining -= chunk_size

        if self._on_body:
            self._on_body(chunk)

        if self._body_remaining <= 0:
            self._state = 'complete'
            self.is_complete = True
            if self._on_message_complete:
                self._on_message_complete()

        return True

    def _parse_chunked_body(self):
        """Parse chunked transfer encoding."""
        while self._buffer:
            if self._chunk_state == 'size':
                # Looking for chunk size line
                idx = self._find_line(
                    self._line_limit(),
                    InvalidChunkSize("chunk size line has no terminator"))
                if idx == -1:
                    return False

                size_line = bytes(self._buffer[:idx])
                del self._buffer[:idx + 2]

                # Handle chunk extensions (e.g., "5;ext=value")
                semicolon = size_line.find(b';')
                chunk_ext = None
                if semicolon != -1:
                    # RFC 9112: chunk-ext must not contain bare CR
                    chunk_ext = size_line[semicolon:]
                    if b'\r' in chunk_ext:
                        raise InvalidChunkExtension("bare CR not allowed")
                    # RFC 9112 section 7.1.1: BWS may come before the ";"
                    # of an extension, so only there may the size be
                    # followed by SP or HTAB.
                    size_line = size_line[:semicolon].rstrip(b' \t')

                # Strict validation: reject leading/trailing whitespace
                # to prevent parser desync (request smuggling vector)
                if size_line != size_line.strip():
                    raise InvalidChunkSize("Whitespace in chunk size")
                if not size_line:
                    raise InvalidChunkSize("Empty chunk size")

                # Validate hex characters only (0-9, a-f, A-F)
                for c in size_line:
                    if c not in b'0123456789abcdefABCDEF':
                        raise InvalidChunkSize("Invalid character in chunk size")

                try:
                    self._chunk_size = int(size_line, 16)
                except ValueError:
                    raise InvalidChunkSize("Invalid chunk size")

                # After the size, so a bad size is reported as such.
                if chunk_ext is not None and not CHUNK_EXT_RE.fullmatch(chunk_ext):
                    raise InvalidChunkExtension("invalid chunk extension")

                if self._chunk_size == 0:
                    # Final chunk - skip trailers
                    self._chunk_state = 'trailer'
                else:
                    self._chunk_remaining = self._chunk_size
                    self._chunk_state = 'data'

            elif self._chunk_state == 'data':
                # Reading chunk data
                if not self._buffer:
                    return False

                to_read = min(len(self._buffer), self._chunk_remaining)
                chunk = bytes(self._buffer[:to_read])
                del self._buffer[:to_read]
                self._chunk_remaining -= to_read

                if self._on_body:
                    self._on_body(chunk)

                if self._chunk_remaining == 0:
                    # Need to consume trailing CRLF
                    self._chunk_state = 'crlf'

            elif self._chunk_state == 'crlf':
                # RFC 9112 7.1: chunk-data is terminated by CRLF. Accepting
                # anything else here lets a peer frame the body one way while a
                # strict upstream frames it another (request smuggling vector),
                # so the two bytes must be exactly CRLF.
                if len(self._buffer) < 2:
                    return False
                if self._buffer[:2] != b'\r\n':
                    raise ChunkMissingTerminator(
                        "chunk data not terminated by CRLF")
                del self._buffer[:2]  # Skip \r\n
                self._chunk_state = 'size'

            elif self._chunk_state == 'trailer':
                # Skip trailer headers
                idx = self._find_line(
                    self._line_limit(),
                    LimitRequestHeaders("Request trailer field is too large"))
                if idx == -1:
                    return False

                line = bytes(self._buffer[:idx])
                del self._buffer[:idx + 2]

                if not line:
                    # Empty line = end of trailers
                    self._state = 'complete'
                    self.is_complete = True
                    if self._on_message_complete:
                        self._on_message_complete()
                    return True

                # Trailer lines count against the same field limit as headers.
                self._header_count += 1
                if self._header_count > (self._limit_request_fields or DEFAULT_MAX_FIELDS):
                    raise LimitRequestHeaders("Too many trailer fields")

                # RFC 9112 section 7.1.2: a trailer section is a sequence
                # of field lines, so validate each one exactly like a
                # header field line (RFC 9110 sections 5.1 and 5.5, and
                # RFC 9112 section 5.1: no whitespace before the colon).
                # Skipping malformed lines here would let this parser
                # frame a message the WSGI parser rejects.
                colon = line.find(b':')
                if colon == -1:
                    raise InvalidHeader("Missing colon in trailer field")
                name = line[:colon]
                if not self._is_valid_token(name):
                    raise InvalidHeaderName(name.decode('latin-1'))
                value = line[colon + 1:].strip(b" \t")
                if self._has_invalid_header_chars(value):
                    raise InvalidHeader("Invalid characters in trailer value")

                # RFC 9110 section 6.5.1: reject fields that must not appear
                # in trailers.
                if name.lower() in RFC9110_6_5_1_FORBIDDEN_TRAILER:
                    raise InvalidHeaderName(name.decode('latin-1'))

        return False

    def _is_valid_method(self, method):
        """Check if method is valid token with conventional restrictions."""
        if not method:
            return False
        # Check length (3-20 chars)
        if not 3 <= len(method) <= 20:
            return False
        # Check for lowercase or # (unconventional)
        for c in method:
            if c in b'abcdefghijklmnopqrstuvwxyz#':
                return False
        return self._is_valid_token(method)

    def _is_valid_token(self, data):
        """Check if data contains only RFC 9110 token characters."""
        if not data:
            return False
        for c in data:
            if c < 0x21 or c > 0x7e:
                return False
            # RFC 9110 delimiters: "(),/:;<=>?@[\]{}
            if c in b'"(),/:;<=>?@[\\]{}"':
                return False
        return True

    def _has_invalid_header_chars(self, value):
        """RFC 9110 section 5.5: only VCHAR, SP, HTAB, and obs-text allowed."""
        for c in value:
            if c <= 0x08 or 0x0a <= c <= 0x1f or c == 0x7f:
                return True
        return False


_UNKNOWN = object()


class CallbackRequest:
    """Request object built from callback parser state.

    Works with both H1CProtocol (C extension) and PythonProtocol.
    """

    __slots__ = (
        'method', 'uri', 'path', 'query', 'fragment', 'version',
        '_headers', 'headers_bytes', 'scheme', 'raw_path',
        'content_length', 'chunked', 'must_close',
        'proxy_protocol_info', '_expect_100_continue',
        '_connection', '_has_upgrade',
    )

    def __init__(self):
        self.method = None
        self.uri = None
        self.path = None
        self.query = None
        self.fragment = None
        self.version = None
        self._headers = []
        self.headers_bytes = []
        self.scheme = "http"
        self.raw_path = b''
        self.content_length = 0
        self.chunked = False
        self.must_close = False
        self.proxy_protocol_info = None
        self._expect_100_continue = False
        # Set by from_parser() from its pass over the headers. They are used
        # only while nothing has read (and so could have changed) the str
        # headers; otherwise those are scanned as before.
        self._connection = _UNKNOWN
        self._has_upgrade = True

    @property
    def headers(self):
        """The headers as (UPPER-CASE name, value) str pairs.

        Built from headers_bytes the first time something reads them:
        serving a request needs only the bytes, and building this copy
        costs two decodes and an upper() per header.
        """
        headers = self._headers
        if headers is None:
            headers = self._headers = [
                (name.decode('latin-1').upper(), value.decode('latin-1'))
                for name, value in self.headers_bytes]
        return headers

    @headers.setter
    def headers(self, value):
        self._headers = value

    @classmethod
    def from_parser(cls, parser, is_ssl=False):
        """Build request from callback parser state.

        Args:
            parser: H1CProtocol or PythonProtocol instance
            is_ssl: Whether connection is SSL/TLS

        Returns:
            CallbackRequest instance
        """
        from urllib.parse import unquote_to_bytes

        req = cls()
        req.method = parser.method.decode('ascii')

        # Parse path and query from URL
        # Per ASGI spec:
        # - path: percent-decoded UTF-8 string
        # - raw_path: original bytes as received
        raw_url = parser.path
        if RFC9112_TARGET_INVALID.search(raw_url):
            raise InvalidRequestLine("Invalid request line")
        if b'?' in raw_url:
            path_part, query_part = raw_url.split(b'?', 1)
            req.query = query_part.decode('latin-1')
        else:
            path_part = raw_url
            req.query = ''
        req.raw_path = path_part  # Store original bytes
        # Without '%' there is nothing to decode: unquote_to_bytes() would
        # return the same bytes.
        if b'%' in path_part:
            path_part = unquote_to_bytes(path_part)
        req.path = path_part.decode('utf-8', errors='replace')

        req.uri = raw_url.decode('latin-1')
        req.fragment = ''
        req.version = parser.http_version

        # Headers - store both bytes (for ASGI scope) and strings (for compatibility)
        # Use asgi_headers (lowercase names) if available (fast parser >= 0.6.2),
        # otherwise fall back to headers (Python parser already uses lowercase)
        asgi_headers = getattr(parser, 'asgi_headers', None)
        if asgi_headers is not None or isinstance(parser, PythonProtocol):
            req.headers_bytes = headers_bytes = list(asgi_headers or parser.headers)
        else:
            # gunicorn_h1c < 0.6.2 keeps the names as received.
            req.headers_bytes = headers_bytes = [
                (name.lower(), value) for name, value in parser.headers]

        # One pass over the lower-cased headers runs the checks that need
        # every field and notes what serving the request needs, so the str
        # copy (CallbackRequest.headers) is only built if something reads it.
        #
        # RFC 9110 section 5.3, enforced here because this is where both
        # parsers converge. Both reject these on their own now (PythonProtocol
        # in _finalize_headers(), H1CProtocol since 0.6.6), so this is a
        # backstop: the pip requirement is not enforced at runtime, and an
        # older gunicorn_h1c would otherwise let duplicates through.
        seen_singletons = set()
        expect_continue = False
        connection = None
        has_upgrade = False
        transfer_encoding = False
        for name, value in headers_bytes:
            if name in RFC9110_5_3_SINGLETON_FIELDS:
                if name in seen_singletons:
                    raise InvalidHeader(
                        "Duplicate %s header" % name.decode('latin-1'))
                seen_singletons.add(name)
            elif name == b'connection':
                if connection is None:
                    connection = value.decode('latin-1')
            elif name == b'upgrade':
                has_upgrade = True
            elif name == b'transfer-encoding':
                transfer_encoding = True
            elif name == b'expect' and value.lower() == b'100-continue':
                expect_continue = True
        # RFC 9112 section 6.3: Transfer-Encoding must end with chunked.
        # gunicorn_h1c before 0.6.14 framed such a body as empty, and the
        # pip floor is not enforced at runtime.
        if transfer_encoding and not parser.is_chunked:
            raise InvalidHeader("Transfer-Encoding does not end with chunked")
        req._headers = None
        req._connection = connection
        req._has_upgrade = has_upgrade
        # RFC 9110 section 10.1.1: "A server that receives a 100-continue
        # expectation in an HTTP/1.0 request MUST ignore that expectation."
        req._expect_100_continue = (
            expect_continue and req.version is not None and req.version >= (1, 1))

        req.scheme = 'https' if is_ssl else 'http'
        req.content_length = parser.content_length or 0
        req.chunked = parser.is_chunked
        req.must_close = not parser.should_keep_alive

        return req

    def should_close(self):
        """Check if connection should be closed after this request."""
        if self.must_close:
            return True
        # RFC 9931 section 8: after a CONNECT the bytes on the connection are
        # tunnel data whatever the application answered, never another
        # HTTP/1.1 request to serve.
        if self.method == "CONNECT":
            return True
        connection = self._connection
        if connection is _UNKNOWN or self._headers is not None:
            connection = None
            for name, value in self.headers:
                if name == "CONNECTION":
                    connection = value
                    break
        if connection is not None:
            v = connection.lower().strip(" \t")
            if v == "close":
                return True
            elif v == "keep-alive":
                return False
        return self.version <= (1, 0)

    def may_upgrade(self):
        """False only when the request is known to carry no Upgrade field."""
        return self._has_upgrade or self._headers is not None

    def get_header(self, name):
        """Get a header value by name (case-insensitive)."""
        name = name.upper()
        for h, v in self.headers:
            if h == name:
                return v
        return None
