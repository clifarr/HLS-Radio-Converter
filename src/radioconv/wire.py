"""Names shared between the HTTP routes and the listener wire adapter.

The live-audio response is the only thing in this service that is not an
ordinary HTTP/1.1 request/response.  The route marks the *request scope* with
:data:`WIRE_PROFILE_SCOPE_KEY` once it knows the response is a successful live
stream, and the protocol adapter in :mod:`radioconv.wire_h11` reads that mark
when the response headers are serialized.  A scope key is used rather than a
header so the marker can never reach a client, and this module is deliberately
free of uvicorn/h11 imports so importing the API does not pay for them at
start-up.
"""

from __future__ import annotations

#: ASGI scope extension set by the stream route and consumed by the protocol
#: adapter.  Namespaced so it cannot collide with anything the server or a
#: middleware puts in the scope.
WIRE_PROFILE_SCOPE_KEY = "radioconv.wire_profile"

#: The conventional Icecast 2.4.4 listener profile: an HTTP/1.0 status line
#: with a connection-delimited body (no chunking, no Content-Length).
WIRE_PROFILE_ICECAST = "icecast"
