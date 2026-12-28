"""真实本机 Streamable HTTP MCP 协议端到端测试（验证 4 工具暴露与 PNG 图像透传）。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import socket

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

from collab_os.arbiter import ControlArbiter
from collab_os.executor import FakeExecutor
from collab_os.mcp_server import CollabMcpServer
from collab_os.models import ControlState, ErrorCode


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_mcp_loopback_streamable_http_four_tools_and_image_content() -> None:
    port = _pick_free_port()
    arbiter = ControlArbiter(driver_label="mcp_pytest", trial_label="mcp_roundtrip")
    executor = FakeExecutor(width=640, height=480)
    assert arbiter.attach_workspace("ws-mcp-1", executor, display_str=":99").ok

    server = CollabMcpServer(arbiter, host="127.0.0.1", port=port)
    server.start()
    try:
        async def _exercise() -> None:
            async with streamable_http_client(server.endpoint_url) as streams:
                if hasattr(streams, "read_stream"):
                    read_stream, write_stream = streams.read_stream, streams.write_stream
                else:
                    read_stream, write_stream = streams[0], streams[1]

                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()

                    # 1. 严格校验只暴露 4 个桌面工具
                    tools_res = await session.list_tools()
                    names = sorted(t.name for t in tools_res.tools)
                    assert names == ["click", "observe", "press", "type_text"]

                    # 2. 调用 observe，核对 JSON 元数据与真实可解码 PNG ImageContent
                    obs_call = await session.call_tool("observe", {"reason": "mcp_probe"})
                    assert len(obs_call.content) == 2
                    meta = json.loads(obs_call.content[0].text)  # type: ignore[union-attr]
                    assert meta["ok"] is True
                    assert meta["code"] == ErrorCode.OK.value
                    assert meta["state"] == ControlState.AGENT_RUNNING.value
                    vid = meta["data"]["view_id"]
                    gen = meta["generation"]

                    img_block = obs_call.content[1]
                    assert img_block.type == "image"
                    assert img_block.mime_type == "image/png"
                    png_raw = base64.b64decode(img_block.data)
                    img = Image.open(io.BytesIO(png_raw))
                    assert img.size == (640, 480)

                    # 3. 合法短文本写入成功
                    t_call = await session.call_tool(
                        "type_text",
                        {"view_id": vid, "text": "周五上午", "generation": gen},
                    )
                    t_meta = json.loads(t_call.content[0].text)  # type: ignore[union-attr]
                    assert t_meta["ok"] is True
                    assert executor.document_text == "周五上午"

                    # 4. 人工接管后通过 MCP 发起动作必须原样透传 HUMAN_IN_CONTROL
                    assert arbiter.request_takeover("mcp_test").ok
                    blocked_call = await session.call_tool(
                        "click",
                        {"view_id": vid, "x": 100, "y": 100, "generation": gen},
                    )
                    blocked_meta = json.loads(blocked_call.content[0].text)  # type: ignore[union-attr]
                    assert blocked_meta["ok"] is False
                    assert blocked_meta["code"] == ErrorCode.HUMAN_IN_CONTROL.value

                    # 5. 交还后投递旧 (vid, gen) 必须原样透传 STALE_GENERATION
                    assert arbiter.handback().ok
                    stale_call = await session.call_tool(
                        "press",
                        {"view_id": vid, "key": "Enter", "generation": gen},
                    )
                    stale_meta = json.loads(stale_call.content[0].text)  # type: ignore[union-attr]
                    assert stale_meta["ok"] is False
                    assert stale_meta["code"] == ErrorCode.STALE_GENERATION.value

        asyncio.run(_exercise())
    finally:
        server.stop()
