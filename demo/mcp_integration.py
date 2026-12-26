"""
MCP (Model Context Protocol) Integration Example for AmritaCore

This example demonstrates how to integrate MCP clients with AmritaCore
using explicit MCPServerSpec and MultiClientManager lifecycle management.
"""

import asyncio

from pydantic import SecretStr

from amrita_core import (
    AmritaConfig,
    MCPServerSpec,
    MultiClientManager,
    MultiToolsManager,
    ToolsManager,
    create_agent,
    minimal_init,
)


async def mcp_integration_example():
    """Demonstrate explicit MCP client integration."""
    print("🔌 MCP Integration Example")
    print("-" * 30)

    await minimal_init(AmritaConfig())

    # Configure MCP servers explicitly via MCPServerSpec
    mcp_specs = [
        MCPServerSpec(
            name="weather",
            transport="stdio",
            command="python",
            args=["./mcp-scripts/weather.py"],
        ),
        MCPServerSpec(
            name="crm",
            transport="streamable",
            url="https://mcp.example.com/api/v1/mcp",
            auth=SecretStr("your-bearer-token"),
        ),
    ]

    agent = create_agent(
        base_url="https://api.example.com",
        api_key="your-api-key",
        model="gpt-4",
        model_config={"temperature": 0.7, "stream": True},
    )

    async with MultiClientManager(tools_manager=ToolsManager()) as client_manager:
        await client_manager.initialize_scripts_all(mcp_specs)

        print("💬 Starting conversation with MCP-enabled agent:")
        print()

        weather_input = "What's the weather like in New York today?"
        print(f"👤 User: {weather_input}")
        print("🤖 Assistant: ", end="")

        chat = agent.get_chatobject(weather_input)
        async with chat.begin():
            async for message in chat.io_stream.get_response_generator():
                content = (
                    message if isinstance(message, str) else message.get_content()
                )
                print(content, end="")

        print("\n")

        db_input = "Query our customer database for users in California."
        print(f"👤 User: {db_input}")
        print("🤖 Assistant: ", end="")

        chat2 = agent.get_chatobject(db_input)
        async with chat2.begin():
            async for message in chat2.io_stream.get_response_generator():
                content = (
                    message if isinstance(message, str) else message.get_content()
                )
                print(content, end="")

        print("\n")
        print("✅ MCP integration example completed!")


async def isolated_mcp_setup():
    """Demonstrate isolated per-session MultiClientManager + MultiToolsManager setup."""
    print("\n🔧 Isolated MCP Client Setup")
    print("-" * 30)

    session_tools = MultiToolsManager()
    specs = [
        MCPServerSpec(
            name="local_tools",
            transport="stdio",
            command="python",
            args=["/path/to/your/server.py"],
        ),
    ]

    try:
        async with MultiClientManager(tools_manager=session_tools) as client_manager:
            await client_manager.initialize_scripts_all(specs)
            print("MCP clients initialized successfully!")
            print("Available servers:", [s.identifier for s in specs])
    except Exception as e:
        print(f"MCP setup failed: {e}")


if __name__ == "__main__":
    asyncio.run(mcp_integration_example())
    asyncio.run(isolated_mcp_setup())
