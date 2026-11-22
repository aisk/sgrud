"""Serve the TUI to a browser with textual-serve.

textual-serve starts a fresh ``sgrud PID`` per browser connection, so
the terminal interface is reused as is. The server only decides which
pid that command attaches to and where the page is reachable.

The websocket drives a session that can read everything sgrud shows and
run the probe inside the target, so the server guards every route with
two checks textual-serve does not make on its own:

- A request that carries an ``Origin`` header must come from the same
  host and port it was sent to, and a websocket upgrade must carry one.
  Browsers do not apply the same-origin policy to websockets, so without
  this any page the user visits could open ``ws://127.0.0.1:8000/ws``.
- Each run makes a random access token and prints the page URL with it
  as ``?token=``. The page response stores it in a ``SameSite=Strict``
  cookie, which the browser then sends along with the page's own static
  files, websocket and downloads. textual.js appends its own query
  string to the websocket URL, so the cookie is what carries the token
  there. The token also stops DNS rebinding, where a hostile name that
  resolves to 127.0.0.1 makes the attacker's page same-origin with the
  server and so passes the ``Origin`` check.
"""

from __future__ import annotations

import argparse
import secrets
import shlex
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import aiohttp_jinja2
from aiohttp import web
from textual_serve.server import LOGO, Server
from yarl import URL

from . import __name__ as _pkg
from .monitor import Monitor

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", ""})
TOKEN_PARAM = "token"

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Characters that cannot appear in a plain host[:port] but would let a
# crafted Host header parse as something else, such as userinfo.
_BAD_HOST_CHARS = frozenset("/\\@?#")

# Yama's default ptrace_scope only lets a process read the memory of its
# descendants. The browser sessions are siblings of a target started with
# ``run``, so the target opts in with PR_SET_PTRACER_ANY before exec'ing
# the real command. The flag survives exec and stays limited to this uid.
_ALLOW_PTRACE = (
    "import ctypes,os,sys;"
    "ctypes.CDLL(None).prctl(0x59616D61,ctypes.c_ulong(-1),0,0,0);"
    "os.execvp(sys.argv[1],sys.argv[1:])"
)


def allow_ptrace(argv: Sequence[str]) -> list[str]:
    """Wrap a ``run -- CMD`` command so sibling processes may inspect it.

    Only Linux has Yama, elsewhere the command is returned unchanged.
    """
    if sys.platform != "linux":
        return list(argv)
    return [sys.executable, "-S", "-c", _ALLOW_PTRACE, *argv]


def web_command(args: argparse.Namespace, pid: int) -> list[str]:
    """The ``sgrud PID`` invocation that serves one browser session.

    It attaches to ``pid`` with the terminal options carried over and
    never spawns anything itself.
    """
    argv = [sys.executable, "-m", _pkg, str(pid), "-n", str(args.interval)]
    argv += ["--rate", str(args.rate), "--mode", args.mode]
    for flag in ("stacks", "tasks", "gc", "children", "ipc", "native"):
        if getattr(args, f"no_{flag}"):
            argv.append(f"--no-{flag}")
    return argv


def _shell_join(argv: Sequence[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


# The template decorator keeps the undecorated coroutine, which builds the
# page context from ``self.public_url``.
_index_context = Server.handle_index.__wrapped__  # ty: ignore[unresolved-attribute]


def same_origin(origin: str, host: str) -> bool:
    """Whether an ``Origin`` header names the host and port in ``host``.

    ``host`` is the request's Host header. The comparison ignores the
    scheme, since a TLS-terminating proxy turns ``https://`` into plain
    HTTP on the way in, and a port left out on either side is the default
    one for the origin's scheme. ``null``, non-HTTP schemes and anything
    with userinfo or a path never match.
    """
    if not host or _BAD_HOST_CHARS.intersection(host):
        return False
    try:
        sent = URL(origin)
        served = URL(f"http://{host}")
    except ValueError:
        return False
    default = _DEFAULT_PORTS.get(sent.scheme)
    if default is None or not sent.raw_host or sent.user is not None or sent.path not in ("", "/"):
        return False
    if not served.raw_host:
        return False
    return (sent.raw_host.lower(), sent.explicit_port or default) == (
        served.raw_host.lower(),
        served.explicit_port or default,
    )


_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class _Server(Server):
    """textual-serve's server with page URLs taken from each request.

    The stock server bakes ``http://HOST:PORT`` into the page, which the
    browser cannot reach when HOST is a wildcard such as 0.0.0.0. Using
    the Host header instead makes the page work from whatever address
    the browser actually used, including behind a reverse proxy that
    passes the original Host header on.

    Every route also goes through the checks described in the module
    docstring. ``token`` is the access token, or None to serve without
    one; the ``Origin`` check is always on.
    """

    def __init__(self, *args: Any, token: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.token = token
        # Cookies are scoped to a host but not to a port, so two servers on
        # the same machine need different names to keep their tokens apart.
        self.cookie_name = f"sgrud_token_{self.port}"

    async def _make_app(self) -> web.Application:
        app = await super()._make_app()
        app.middlewares.append(self._guard)
        app.on_response_prepare.append(self._harden)
        return app

    @property
    def access_url(self) -> str:
        """The page URL to print, with the token when there is one."""
        if self.token is None:
            return f"{self.public_url}/"
        return f"{self.public_url}/?{TOKEN_PARAM}={self.token}"

    def _token_matches(self, value: str | None) -> bool:
        assert self.token is not None
        return value is not None and secrets.compare_digest(value, self.token)

    @web.middleware
    async def _guard(self, request: web.Request, handler: _Handler) -> web.StreamResponse:
        origin = request.headers.get("Origin")
        upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if origin is None and upgrade:
            raise web.HTTPForbidden(text="sgrud: websocket without an Origin header\n")
        if origin is not None and not same_origin(origin, request.host):
            raise web.HTTPForbidden(text="sgrud: cross-origin request refused\n")
        if self.token is None:
            return await handler(request)
        from_query = self._token_matches(request.query.get(TOKEN_PARAM))
        if not from_query and not self._token_matches(request.cookies.get(self.cookie_name)):
            raise web.HTTPForbidden(
                text="sgrud: missing or wrong access token, open the URL sgrud printed\n"
            )
        response = await handler(request)
        if from_query and request.path == "/" and not response.prepared:
            response.set_cookie(
                self.cookie_name,
                self.token,
                path="/",
                httponly=True,
                samesite="Strict",
                secure=request.headers.get("X-Forwarded-Proto", request.scheme) == "https",
            )
        return response

    async def _harden(self, request: web.Request, response: web.StreamResponse) -> None:
        # The page must not be framed by another site, which could steer
        # keystrokes into it, and its URL holds the token, so it must not
        # leak through the Referer header either.
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        response.headers.setdefault("Referrer-Policy", "no-referrer")

    async def on_startup(self, app: web.Application) -> None:
        self.console.print(LOGO, highlight=False)
        self.console.print(f"Serving {self.command!r}")
        self.console.print(f"Open {self.access_url}", soft_wrap=True)
        self.console.print("\n[cyan]Press Ctrl+C to quit")

    @aiohttp_jinja2.template("app_index.html")
    async def handle_index(self, request: web.Request) -> dict[str, Any]:
        scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
        self.public_url = f"{scheme}://{request.host}"
        return await _index_context(self, request)


def serve(monitor: Monitor, args: argparse.Namespace) -> int:
    """Serve the TUI over HTTP until interrupted.

    ``monitor`` stays open for the whole run. With ``run -- CMD`` it owns
    the child, so every browser tab attaches to that one process instead
    of spawning another, and the child goes away when the server does.
    """
    token = None if getattr(args, "no_token", False) else secrets.token_urlsafe(24)
    if token is None:
        print(
            "sgrud: serving without an access token, any process or page that can reach "
            f"{args.host}:{args.port} can inspect the target",
            file=sys.stderr,
        )
    elif args.host not in LOOPBACK_HOSTS:
        print(
            f"sgrud: serving on {args.host} over plain HTTP, the access token can be read "
            "by anyone who sees the traffic",
            file=sys.stderr,
        )
    shown = "localhost" if args.host in WILDCARD_HOSTS else args.host
    if ":" in shown:
        shown = f"[{shown}]"  # an IPv6 address
    server = _Server(
        _shell_join(web_command(args, monitor.pid)),
        host=args.host,
        port=args.port,
        title=f"sgrud {monitor.pid}",
        public_url=f"http://{shown}:{args.port}",
        token=token,
    )
    try:
        with monitor:
            server.serve()
    except KeyboardInterrupt:
        pass
    return 0
