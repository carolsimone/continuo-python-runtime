"""A server that stands in for a warehouse, for the cases that lose it or wait for it."""
import contextlib
import socket
import threading

import pytest


@pytest.fixture
def warehouse_address():
    """The address of a ping/pong server."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                while conn.recv(4) == b"ping":
                    conn.sendall(b"pong")

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()
    with server, contextlib.suppress(OSError):
        # Wakes the accept() on Linux; macOS refuses shutdown() on a listener.
        server.shutdown(socket.SHUT_RDWR)
