"""Tests for MCP transport URL & spec parser (_parser.py & mcp_spec.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastmcp.client.auth.bearer import BearerAuth
from fastmcp.client.transports import (
    SSETransport,
    StdioTransport,
    StreamableHttpTransport,
)
from pydantic import SecretStr

from amrita_core.tools._parser import (
    SHORTHAND_SCHEMES,
    TRANSPORT_REGISTRY,
    resolve_transport,
)
from amrita_core.tools.mcp_spec import MCPServerSpec, sanitize_mcp_target


def _fastmcp_httpx():
    """The httpx flavour fastmcp's HTTP transports are built on.

    fastmcp 3.x uses ``httpx``, fastmcp 4.x moved to ``httpx2``; the ``auth``
    object attached to a transport has to come from the matching flavour.
    """
    module = sys.modules[SSETransport.__module__]
    return getattr(module, "httpx2", None) or module.httpx


class TestExtraProtocol:
    """Tests for the EXTRA+PROTOCOL://... pattern."""

    def test_sse_plus_http_basic(self):
        t = resolve_transport("sse+http://127.0.0.1:9178/sse")
        assert isinstance(t, SSETransport)

    def test_sse_plus_https(self):
        t = resolve_transport("sse+https://example.com/sse")
        assert isinstance(t, SSETransport)

    def test_sse_plus_http_no_port(self):
        t = resolve_transport("sse+http://localhost/mcp/sse")
        assert isinstance(t, SSETransport)

    def test_sse_plus_http_no_path(self):
        t = resolve_transport("sse+http://127.0.0.1:8080")
        assert isinstance(t, SSETransport)

    def test_sse_plus_http_with_basic_auth(self):
        t = resolve_transport("sse+http://admin:secret@host:8080/sse")
        assert isinstance(t, SSETransport)
        assert isinstance(t.auth, _fastmcp_httpx().BasicAuth)
        assert "secret" not in str(t.url)

    def test_sse_plus_http_with_user_only(self):
        t = resolve_transport("sse+http://token@host/sse")
        assert isinstance(t, SSETransport)
        assert isinstance(t.auth, BearerAuth)
        assert "token" not in str(t.url)

    def test_streamable_plus_http(self):
        t = resolve_transport("streamable+http://example.com/mcp")
        assert isinstance(t, StreamableHttpTransport)

    def test_streamable_plus_https(self):
        t = resolve_transport("streamable+https://example.com/mcp")
        assert isinstance(t, StreamableHttpTransport)

    def test_streamable_plus_https_bearer_token(self):
        t = resolve_transport("streamable+https://tok_123@example.com/mcp")
        assert isinstance(t, StreamableHttpTransport)
        assert isinstance(t.auth, BearerAuth)
        assert t.auth.token.get_secret_value() == "tok_123"
        assert str(t.url) == "https://example.com/mcp"


class TestShorthand:
    """Tests for shorthand schemes (e.g. sse:// -> sse+http://)."""

    def test_sse_shorthand_basic(self):
        t = resolve_transport("sse://127.0.0.1:9178/sse")
        assert isinstance(t, SSETransport)

    def test_sse_shorthand_with_auth(self):
        t = resolve_transport("sse://user:pwd@host/sse")
        assert isinstance(t, SSETransport)
        assert isinstance(t.auth, _fastmcp_httpx().BasicAuth)

    def test_sse_shorthand_no_port(self):
        t = resolve_transport("sse://example.com/sse")
        assert isinstance(t, SSETransport)

    def test_sse_shorthand_no_path(self):
        t = resolve_transport("sse://localhost:8080")
        assert isinstance(t, SSETransport)


class TestStdio:
    """Tests for the stdio:// transport."""

    def test_stdio_single_command(self):
        t = resolve_transport('stdio://["python","server.py"]')
        assert isinstance(t, StdioTransport)
        assert t.command == "python"
        assert t.args == ["server.py"]

    def test_stdio_with_args(self):
        t = resolve_transport(
            'stdio://["uvx","mcp-server-git","--verbose","--port","8080"]'
        )
        assert isinstance(t, StdioTransport)
        assert t.command == "uvx"
        assert t.args == ["mcp-server-git", "--verbose", "--port", "8080"]

    def test_stdio_npx(self):
        t = resolve_transport(
            'stdio://["npx","-y","@modelcontextprotocol/server-everything"]'
        )
        assert isinstance(t, StdioTransport)
        assert t.command == "npx"
        assert t.args == ["-y", "@modelcontextprotocol/server-everything"]

    def test_stdio_empty_payload_raises(self):
        with pytest.raises(ValueError, match="must contain a JSON list"):
            resolve_transport("stdio://")

    def test_stdio_non_list_payload_raises(self):
        with pytest.raises(ValueError, match="must be a non-empty JSON list"):
            resolve_transport('stdio://{"not":"a list"}')

    def test_stdio_empty_list_raises(self):
        with pytest.raises(ValueError, match="must be a non-empty JSON list"):
            resolve_transport("stdio://[]")


class TestPassThrough:
    """Tests for inputs that should pass through unchanged."""

    def test_http_passthrough(self):
        t = resolve_transport("http://example.com/mcp")
        assert t == "http://example.com/mcp"

    def test_https_passthrough(self):
        t = resolve_transport("https://example.com/mcp")
        assert t == "https://example.com/mcp"

    def test_file_path_resolves_to_path(self):
        t = resolve_transport("/home/user/my_script.py")
        assert t == Path("/home/user/my_script.py")

    def test_relative_path_resolves_to_path(self):
        t = resolve_transport("script.py")
        assert t == Path("script.py")

    def test_path_object_passthrough(self):
        p = Path("/tmp/my_server.py")
        assert resolve_transport(p) is p

    def test_client_transport_passthrough(self):
        transport = StreamableHttpTransport(url="https://example.com/mcp")
        assert resolve_transport(transport) is transport

    def test_unknown_extra_passthrough(self):
        t = resolve_transport("unknown+http://host/path")
        assert t == "unknown+http://host/path"


class TestMCPServerSpec:
    """Tests for structured MCPServerSpec validation and transport resolution."""

    def test_streamable_spec_with_secret_bearer_and_headers(self):
        def factory(**_kwargs):
            return None

        spec = MCPServerSpec(
            name="crm",
            transport="streamable",
            url="https://mcp.example.com/api/v1/mcp",
            auth=SecretStr("tok:with:colon@and@at"),
            headers={"X-Tenant": "acme"},
            httpx_client_factory=factory,
        )
        t = resolve_transport(spec)
        assert isinstance(t, StreamableHttpTransport)
        assert str(t.url) == "https://mcp.example.com/api/v1/mcp"
        assert isinstance(t.auth, BearerAuth)
        assert t.auth.token.get_secret_value() == "tok:with:colon@and@at"
        assert t.headers == {"X-Tenant": "acme"}
        assert t.httpx_client_factory is factory

    def test_sse_spec_with_basic_auth_tuple(self):
        spec = MCPServerSpec(
            transport="sse",
            url="https://mcp.example.com/sse",
            auth=("alice", "s3cr3t"),
        )
        t = resolve_transport(spec)
        assert isinstance(t, SSETransport)
        expected = _fastmcp_httpx().BasicAuth("alice", "s3cr3t")
        assert isinstance(t.auth, type(expected))
        assert vars(t.auth) == vars(expected)

    def test_stdio_spec(self):
        spec = MCPServerSpec(
            name="git",
            transport="stdio",
            command="uvx",
            args=["mcp-server-git"],
            env={"FOO": "bar"},
            cwd="/tmp",
        )
        t = resolve_transport(spec)
        assert isinstance(t, StdioTransport)
        assert t.command == "uvx"
        assert t.args == ["mcp-server-git"]
        assert t.env == {"FOO": "bar"}
        assert t.cwd == "/tmp"

    def test_auto_transport_infers_http_sse_and_stdio(self):
        sse_spec = MCPServerSpec(
            url="https://example.com/v1/sse",
            auth=SecretStr("tok"),
        )
        assert isinstance(resolve_transport(sse_spec), SSETransport)

        http_spec = MCPServerSpec(
            url="https://example.com/v1/mcp",
            auth=SecretStr("tok"),
        )
        assert isinstance(resolve_transport(http_spec), StreamableHttpTransport)

        bare_spec = MCPServerSpec(url="https://example.com/v1/mcp")
        assert resolve_transport(bare_spec) == "https://example.com/v1/mcp"

        stdio_spec = MCPServerSpec(command="python", args=["srv.py"])
        t = resolve_transport(stdio_spec)
        assert isinstance(t, StdioTransport)
        assert t.command == "python"

    def test_validation_errors(self):
        with pytest.raises(ValueError, match="stdio transport requires"):
            MCPServerSpec(transport="stdio")
        with pytest.raises(ValueError, match="streamable transport requires"):
            MCPServerSpec(transport="streamable")
        with pytest.raises(ValueError, match="sse transport requires"):
            MCPServerSpec(transport="sse")
        with pytest.raises(ValueError, match="exactly one of 'url' or 'command'"):
            MCPServerSpec()
        with pytest.raises(ValueError, match="exactly one of 'url' or 'command'"):
            MCPServerSpec(url="https://example.com/mcp", command="python")

    def test_identifier_and_sanitize_target(self):
        named = MCPServerSpec(name="billing", url="https://u:p@host/mcp")
        assert named.identifier == "billing"
        assert sanitize_mcp_target(named) == "billing"

        unnamed = MCPServerSpec(url="https://secret@host/mcp")
        assert unnamed.identifier == "https://***@host/mcp"
        assert "secret" not in sanitize_mcp_target(unnamed)

        assert (
            sanitize_mcp_target("streamable+https://tok@host/mcp")
            == "streamable+https://***@host/mcp"
        )
        assert sanitize_mcp_target(Path("srv.py")) == "srv.py"


class TestEdgeCases:
    """Edge case tests."""

    def test_whitespace_stripping(self):
        t = resolve_transport("  sse+http://127.0.0.1:9178/sse  ")
        assert isinstance(t, SSETransport)

    def test_sse_plus_http_ipv4(self):
        t = resolve_transport("sse+http://192.168.1.1:3000/sse")
        assert isinstance(t, SSETransport)

    def test_host_with_dashes(self):
        t = resolve_transport("sse+http://my-mcp-server.local/sse")
        assert isinstance(t, SSETransport)

    def test_streamable_with_auth_attaches_basic_auth(self):
        t = resolve_transport("streamable+http://user:pwd@host/mcp")
        assert isinstance(t, StreamableHttpTransport)
        expected = _fastmcp_httpx().BasicAuth("user", "pwd")
        assert isinstance(t.auth, type(expected))
        assert vars(t.auth) == vars(expected)


class TestRegistryIntegrity:
    """Verify registry / shorthand structures are consistent."""

    def test_sse_in_registry(self):
        assert "sse" in TRANSPORT_REGISTRY

    def test_streamable_in_registry(self):
        assert "streamable" in TRANSPORT_REGISTRY

    def test_sse_in_shorthands(self):
        assert "sse" in SHORTHAND_SCHEMES
        assert SHORTHAND_SCHEMES["sse"] == ("sse", "http")

    def test_all_shorthands_refer_to_valid_registry_entries(self):
        for extra, _proto in SHORTHAND_SCHEMES.values():
            assert extra in TRANSPORT_REGISTRY
