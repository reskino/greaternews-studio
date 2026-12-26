"""How the small servers GreaterNews runs on this PC (render receiver, voice helper, Deep Dive Studio) get their port.

This PC lets Windows use any port from 1024 up for ordinary outgoing connections, so one of them can sit on ours at
the moment a server starts (Dec 26: a render stopped at once with "WinError 10013" on 5198).
"""

import socket
import time
from http.server import ThreadingHTTPServer


class LocalServer(ThreadingHTTPServer):
    # Windows lets a second copy bind the same port (SO_REUSEADDR) and then requests land on the OLD copy's code:
    # refuse to start twice instead (2026-11-26: a stale resolver served old TTS).
    allow_reuse_address = False


def answers(port):
    """Is a server of ours already listening there?"""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


def free_port(preferred=0):
    """`preferred` when nothing holds it right now, else any free port."""
    for port in (preferred, 0):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise OSError("no free port")


def open_server(port, handler, wait=3600):
    """A server on `port`. A connection that holds it goes away again, so keep trying for `wait` seconds; when
    another copy of the server answers there, stop at once."""
    until = time.time() + wait
    while True:
        try:
            return LocalServer(("127.0.0.1", port), handler)
        except OSError:
            if answers(port) or time.time() >= until:
                raise
            time.sleep(2)
