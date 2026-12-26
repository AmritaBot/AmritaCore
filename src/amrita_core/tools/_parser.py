"""MCP transport URL & spec parser — resolves inputs to fastmcp transports."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastmcp.client.transports import (
    ClientTransport,
    SSETransport,
    StdioTransport,
    StreamableHttpTransport,
)
from pydantic import SecretStr

from .mcp_spec import MCPServerInput, MCPServerSpec

# Transport factories


def _httpx_module() -> Any:
    """Return the ``httpx`` flavour fastmcp's HTTP transports are built on.

    fastmcp 3.x drives its transports with ``httpx``; fastmcp 4.x moved to
    ``httpx2`` and hands the ``auth`` object straight to the new client, so a
    mismatched flavour is only rejected once the connection is opened.
    """
    transports_module = sys.modules.get(SSETransport.__module__)
    httpx2 = (
        getattr(transports_module, "httpx2", None)
        if transports_module is not None
        else None
    )
    if httpx2 is not None:
        return httpx2

    import httpx

    return httpx


def _auth(username: str | None, password: str | None) -> Any:
    """Basic auth for a user and password, a bearer token for a user alone."""
    if username and password:
        return _httpx_module().BasicAuth(username, password)
    return username or None


def _make_sse_transport(
    url: str, username: str | None, password: str | None
) -> SSETransport:
    return SSETransport(url=url, auth=_auth(username, password))


def _make_streamable_transport(
    url: str, username: str | None, password: str | None
) -> StreamableHttpTransport:
    return StreamableHttpTransport(url=url, auth=_auth(username, password))


# Registry: extra -> factory(url, username, password)
TRANSPORT_REGISTRY: dict[
    str, Callable[[str, str | None, str | None], SSETransport | StreamableHttpTransport]
] = {
    "sse": _make_sse_transport,
    "streamable": _make_streamable_transport,
}

# Shorthand: scheme -> (extra, protocol), e.g. sse://host -> sse+http://host
SHORTHAND_SCHEMES: dict[str, tuple[str, str]] = {
    "sse": ("sse", "http"),
}

ResolvedTransport = str | Path | ClientTransport

# Compiled regexes

_EXTRA_PROTO_RE = re.compile(
    r"^(?P<extra>[a-z][a-z0-9-]*)\+(?P<protocol>[a-z][a-z0-9.+-]*)://"
    r"((?P<user>[^:@]+)(:(?P<password>[^@]+))?@)?"
    r"(?P<host>[^:/]+)(:(?P<port>\d+))?"
    r"(?P<path>/.*)?$",
    re.IGNORECASE,
)

_SHORTHAND_RE = re.compile(
    r"^(?P<shorthand>[a-z][a-z0-9-]*)://"
    r"((?P<user>[^:@]+)(:(?P<password>[^@]+))?@)?"
    r"(?P<host>[^:/]+)(:(?P<port>\d+))?"
    r"(?P<path>/.*)?$",
    re.IGNORECASE,
)


def _resolve_spec(spec: MCPServerSpec) -> ResolvedTransport:
    """Build a fastmcp transport from a structured :class:`MCPServerSpec`."""
    if spec.transport == "stdio" or (spec.transport == "auto" and spec.command):
        assert spec.command is not None
        return StdioTransport(
            command=spec.command,
            args=list(spec.args),
            env=spec.env,
            cwd=spec.cwd,
        )

    assert spec.url is not None
    url = spec.url.strip()
    kwargs: dict[str, Any] = {}
    if spec.auth is not None:
        if isinstance(spec.auth, SecretStr):
            kwargs["auth"] = spec.auth.get_secret_value()
        elif isinstance(spec.auth, tuple) and len(spec.auth) == 2:
            username, password = spec.auth
            kwargs["auth"] = _httpx_module().BasicAuth(username, password)
        else:
            kwargs["auth"] = spec.auth
    if spec.headers is not None:
        kwargs["headers"] = dict(spec.headers)
    if spec.httpx_client_factory is not None:
        kwargs["httpx_client_factory"] = spec.httpx_client_factory
    if spec.verify is not None:
        kwargs["verify"] = spec.verify

    if spec.transport == "sse":
        return SSETransport(url=url, **kwargs)
    if spec.transport == "streamable":
        return StreamableHttpTransport(url=url, **kwargs)

    # transport == "auto" with URL
    if not kwargs:
        return resolve_transport(url)
    parsed_path = urlparse(url).path.rstrip("/").lower()
    if parsed_path.endswith("/sse"):
        return SSETransport(url=url, **kwargs)
    return StreamableHttpTransport(url=url, **kwargs)


def resolve_transport(server_script: MCPServerInput) -> ResolvedTransport:
    """Resolve a URL, path, :class:`MCPServerSpec`, or ``ClientTransport``.

    **Structured spec** (recommended)::

        MCPServerSpec(name="crm", transport="streamable", url="https://...", auth=SecretStr("..."))

    **Pre-built transport**::

        StreamableHttpTransport(url="https://...", auth=...)

    **extra+protocol** (legacy string)::

        EXTRA+PROTOCOL://[user:pwd@]host[:port]/path

    **Shorthand** (backward compat)::

        SHORTHAND://[user:pwd@]host[:port]/path

    **Stdio**::

        stdio://["cmd","arg1",...]

    Any remaining string without a ``://`` scheme is taken to be a local script
    path and returned as a :class:`~pathlib.Path`, which makes fastmcp build an
    explicit ``StdioTransport``.  ``http://``/``https://`` and unrecognised
    schemes pass through unchanged for fastmcp to interpret.
    """
    if isinstance(server_script, ClientTransport):
        return server_script
    if isinstance(server_script, MCPServerSpec):
        return _resolve_spec(server_script)
    if isinstance(server_script, Path):
        return server_script

    script = str(server_script).strip()

    # stdio://[...]
    if script.startswith("stdio://"):
        payload = script[len("stdio://") :]
        if not payload:
            raise ValueError(
                'stdio:// URL must contain a JSON list, e.g. stdio://["uvx","mcp-server-git"]'
            )
        cmd_list: list[str] = json.loads(payload)
        if not cmd_list or not isinstance(cmd_list, list):
            raise ValueError(
                f"stdio:// payload must be a non-empty JSON list, got: {payload!r}"
            )
        command, *args = cmd_list
        return StdioTransport(command=command, args=args)

    # Shorthand: sse://... -> sse+http://...
    if m := _SHORTHAND_RE.match(script):
        shorthand = m.group("shorthand")
        if shorthand in SHORTHAND_SCHEMES and "+" not in script.split("://")[0]:
            extra, proto = SHORTHAND_SCHEMES[shorthand]
            script = f"{extra}+{proto}://" + m.group(0)[len(shorthand) + 3 :]

    # extra+protocol
    if m := _EXTRA_PROTO_RE.match(script):
        extra = m.group("extra")
        if extra not in TRANSPORT_REGISTRY:
            return script
        port = m.group("port") or ""
        port_part = f":{port}" if port else ""
        path = m.group("path") or ""
        real_url = f"{m.group('protocol')}://{m.group('host')}{port_part}{path}"
        return TRANSPORT_REGISTRY[extra](real_url, m.group("user"), m.group("password"))

    # Local script path
    if "://" not in script:
        return Path(script)

    # Pass-through
    return script
