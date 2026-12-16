"""The listener-facing HTTP/1.0 wire adapter.

Why this exists
---------------
A conventional Icecast 2.4.4 listener response is not an HTTP/1.1 message:

.. code-block:: text

    HTTP/1.0 200 OK
    Server: Icecast 2.4.4
    Connection: Close
    Content-Type: audio/mpeg
    Cache-Control: no-cache, no-store
    ...

    <raw audio until the connection closes>

There is no ``Transfer-Encoding``, no ``Content-Length`` and no chunk
terminator: the body ends when the connection does.  Uvicorn's normal h11 path
cannot produce that for an HTTP/1.1 request.  h11 *can* serialize a
connection-delimited body when it believes the peer is HTTP/1.0 (its
``http/1.0`` body writer), but its response writer always emits an
``HTTP/1.1`` status line and, for an HTTP/1.1 peer, chooses ``chunked``.

This adapter is deliberately narrow:

* The FastAPI app and the existing listener generator are untouched.  The
  route marks a successful live response in the ASGI *scope* (see
  :mod:`radioconv.wire`); the marker is never a header and never reaches a
  client.
* Only the response-header writer and the body-framing decision are adapted.
  The request parser, the state machine, backpressure, disconnect handling and
  every ordinary API response remain Uvicorn/h11's own.
* The h11 state machine is told the peer is HTTP/1.0 for *that response only*,
  so it selects its connection-close body writer.  The request itself was
  parsed normally, and the connection is closed afterwards because the response
  carries ``Connection: close``.
* A small h11 response writer emits the ``HTTP/1.0`` status line.  It does not
  rewrite body bytes and does not touch any other response.

Version support
---------------
The private h11 pieces used here (``WRITERS``, ``write_any_response``,
``write_headers``, ``DEFAULT_MAX_INCOMPLETE_EVENT_SIZE``, and
``Headers._full_items`` for the byte-exact ICY writer) are present in h11 0.14
through 0.16 and are pinned in ``pyproject.toml``. ``_full_items`` is only read,
and only to preserve each field's raw spelling and value bytes; h11 has already
validated them, so no header can reach the wire unvalidated.  Uvicorn's
``H11Protocol`` has exposed the same constructor and ``conn``/``scope``
attributes since 0.27, which is the project's existing floor.  Both are
exercised by ``tests/test_icecast_wire.py``.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Type

import h11
from h11._connection import DEFAULT_MAX_INCOMPLETE_EVENT_SIZE
from h11._state import SERVER
from h11._writers import WRITERS, write_any_response, write_headers
from uvicorn.protocols.http.h11_impl import H11Protocol

from .wire import (
    ICY_FORMAT_LEGACY,
    WIRE_ICY_FORMAT_SCOPE_KEY,
    WIRE_PROFILE_ICECAST,
    WIRE_PROFILE_SCOPE_KEY,
)


def _write_icy_headers(headers: Any, write: Callable[[bytes], Any]) -> None:
    """Write *headers* with Icecast's no-space ``icy-*`` formatting.

    A stock Icecast emits its forwarded station fields as ``icy-name:Radio 4``
    - no space after the colon. h11's writer always inserts one, and the value
    is a legal HTTP field either way (RFC 9112 allows optional whitespace), so
    this is a compatibility experiment rather than a correctness fix.

    Only the separator differs, and only for names h11 has already validated
    and normalised: the raw spelling is preserved for every field, the value
    bytes are passed through untouched, and h11 has already rejected CR, LF
    and anything else that could split a response. Nothing here re-parses or
    rewrites a value.
    """
    for raw_name, name, value in headers._full_items:
        if name.startswith(b"icy-"):
            write(b"%s:%s\r\n" % (raw_name, value))
        else:
            write(b"%s: %s\r\n" % (raw_name, value))
    write(b"\r\n")


def _write_http10_response(
    response: h11.Response,
    write: Callable[[bytes], Any],
    *,
    legacy_icy_format: bool = False,
) -> None:
    """Serialize *response* with an ``HTTP/1.0`` status line.

    The reason phrase is the one Uvicorn supplied (``OK`` for 200), so the
    first line is byte-for-byte the conventional Icecast shape rather than the
    ``HTTP/1.1`` line h11 would otherwise write.
    """
    status = str(response.status_code).encode("ascii")
    write(b"HTTP/1.0 " + status + b" " + response.reason + b"\r\n")
    if legacy_icy_format:
        _write_icy_headers(response.headers, write)
    else:
        write_headers(response.headers, write)


class _IcecastConnection(h11.Connection):
    """An h11 connection that can emit one connection-delimited HTTP/1.0 reply.

    The profile is selected per *request* from the ASGI scope, not per server:
    a health check or a settings page on the same listener uses the ordinary
    HTTP/1.1 path with chunked or content-length framing.
    """

    def __init__(self, *args: Any, protocol: Optional[Any] = None, **kwargs: Any) -> None:
        # Set before ``super().__init__`` because h11 asks for the initial
        # writer during construction.
        self._protocol = protocol
        super().__init__(*args, **kwargs)

    def _icecast_profile(self) -> bool:
        """Is the response currently being serialized a marked live stream?"""
        scope = getattr(self._protocol, "scope", None)
        return bool(scope) and scope.get(WIRE_PROFILE_SCOPE_KEY) == WIRE_PROFILE_ICECAST

    def _legacy_icy_format(self) -> bool:
        """Should this response's ``icy-*`` fields use Icecast's spacing?"""
        scope = getattr(self._protocol, "scope", None)
        return bool(scope) and scope.get(WIRE_ICY_FORMAT_SCOPE_KEY) == ICY_FORMAT_LEGACY

    def _clean_up_response_headers_for_sending(self, response: h11.Response) -> h11.Response:
        # h11 chooses the body framing from ``their_http_version``.  Telling it
        # "HTTP/1.0" here is what makes it select the connection-close writer
        # and drop any Content-Length/Transfer-Encoding it might otherwise add.
        # This is scoped to the marked response and the connection is closed
        # afterwards, so no later request can inherit the peer version.
        if self._icecast_profile() and response.status_code == 200:
            self.their_http_version = b"1.0"
            # Uvicorn can inject its own ``Server: uvicorn`` before the ASGI
            # response headers. The live block already carries the truthful
            # project identity, and two Server headers are worse than one.
            # Keep raw names for every other header so the conventional casing
            # survives into the wire block.
            items = response.headers._full_items
            kept = [
                (raw_name, value)
                for raw_name, name, value in items
                if name != b"server" or value.startswith(b"HLS-Radio-Converter/")
            ]
            if len(kept) != len(items):
                response = h11.Response(
                    status_code=response.status_code,
                    headers=kept,
                    reason=response.reason,
                    http_version=response.http_version,
                )
        return super()._clean_up_response_headers_for_sending(response)

    def _get_io_object(
        self,
        role: Any,
        event: Optional[h11.Event],
        io_dict: Any,
    ) -> Optional[Callable[..., Any]]:
        obj = super()._get_io_object(role, event, io_dict)
        # Replace only the response-head writer, and only for the marked
        # response.  Body writers (including h11's Http10Writer) are untouched.
        if io_dict is WRITERS and role is SERVER and obj is write_any_response:
            return self._write_response
        return obj

    def _write_response(self, response: h11.Response, write: Callable[[bytes], Any]) -> None:
        if self._icecast_profile() and response.status_code == 200:
            _write_http10_response(response, write, legacy_icy_format=self._legacy_icy_format())
        else:
            write_any_response(response, write)


class IcecastH11Protocol(H11Protocol):
    """Uvicorn's h11 protocol with the listener-facing adapter installed.

    ``radioconv serve`` selects this class explicitly.  It is not a fork of
    Uvicorn: everything except the connection object is the stock protocol.
    """

    def __init__(
        self,
        config: Any,
        server_state: Any,
        app_state: Any,
        _loop: Any = None,
    ) -> None:
        super().__init__(config, server_state, app_state, _loop)
        limit = config.h11_max_incomplete_event_size
        if limit is None:
            limit = DEFAULT_MAX_INCOMPLETE_EVENT_SIZE
        self.conn = _IcecastConnection(h11.SERVER, limit, protocol=self)


def listener_wire_protocol() -> Type[IcecastH11Protocol]:
    """The protocol class to hand to :class:`uvicorn.Config`.

    A function rather than a bare import at the CLI's module top so the
    cold-start path still imports uvicorn only when ``serve`` actually runs.
    """
    return IcecastH11Protocol


__all__: List[str] = ["IcecastH11Protocol", "listener_wire_protocol"]
