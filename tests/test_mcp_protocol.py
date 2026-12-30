"""真实本机 Streamable HTTP MCP 协议端到端测试（验证 Bearer 鉴权、4 工具暴露与 PNG 图像透传）。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import stat
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from PIL import Image

from collab_os.arbiter import ControlArbiter
from collab_os.executor import FakeExecutor
from collab_os.mcp_server import MCP_TOKEN_ENV_VAR, CollabMcpServer
from collab_os.models import ControlState, ErrorCode


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _init_payload() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "unauth-verify", "version": "0.0.1"},
        },
    }


def test_mcp_loopback_streamable_http_four_tools_and_image_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(MCP_TOKEN_ENV_VAR, raising=False)
    port = _pick_free_port()
    audit_log = tmp_path / "audit.jsonl"
    arbiter = ControlArbiter(
        driver_label="mcp_pytest",
        trial_label="mcp_roundtrip",
        log_path=str(audit_log),
    )
    executor = FakeExecutor(width=640, height=480)
    assert arbiter.attach_workspace("ws-mcp-1", executor, display_str=":99").ok

    server = CollabMcpServer(arbiter, host="127.0.0.1", port=port)
    assert len(server.auth_token) >= 40
    server.start()
    try:
        async def _exercise() -> None:
            auth_headers = {"Authorization": f"Bearer {server.auth_token}"}
            async with create_mcp_http_client(headers=auth_headers) as http_client:
                async with streamable_http_client(server.endpoint_url, http_client=http_client) as streams:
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

        # Bearer 令牌绝不出现在审计日志或事件流中
        audit_text = audit_log.read_text(encoding="utf-8")
        assert server.auth_token not in audit_text
        for ev in arbiter.recent_events():
            assert server.auth_token not in ev.to_json()
    finally:
        server.stop()


def test_mcp_rejects_unauthenticated_and_invalid_bearer_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MCP_TOKEN_ENV_VAR, raising=False)
    port = _pick_free_port()
    arbiter = ControlArbiter(driver_label="mcp_pytest", trial_label="mcp_auth_reject")
    executor = FakeExecutor(width=640, height=480)
    assert arbiter.attach_workspace("ws-mcp-auth", executor, display_str=":99").ok

    server = CollabMcpServer(arbiter, host="127.0.0.1", port=port)
    server.start()
    try:
        base_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        with (
            patch.object(arbiter, "observe", wraps=arbiter.observe) as spy_observe,
            patch.object(arbiter, "click", wraps=arbiter.click) as spy_click,
            patch.object(arbiter, "type_text", wraps=arbiter.type_text) as spy_type_text,
            patch.object(arbiter, "press", wraps=arbiter.press) as spy_press,
            httpx.Client(timeout=5.0) as client,
        ):
            # 1. 无 Authorization 头发起 POST initialize -> 401 且无 mcp-session-id
            resp = client.post(server.endpoint_url, headers=base_headers, json=_init_payload())
            assert resp.status_code == 401
            assert resp.headers.get("www-authenticate") == "Bearer"
            assert "mcp-session-id" not in resp.headers
            assert server.auth_token not in resp.text

            # 2. 无认证的 GET 与 DELETE 同样必须 401
            for method in ("GET", "DELETE"):
                r = client.request(method, server.endpoint_url)
                assert r.status_code == 401
                assert r.headers.get("www-authenticate") == "Bearer"

            # 3. 错误令牌、畸形方案、空令牌均返回 401
            bad_auth_values = [
                "Bearer wrong-token",
                "",
                "Bearer",
                f"Basic {server.auth_token}",
                f"Bearer {server.auth_token} extra",
                server.auth_token,
            ]
            for auth_val in bad_auth_values:
                r = client.post(
                    server.endpoint_url,
                    headers={**base_headers, "Authorization": auth_val},
                    json=_init_payload(),
                )
                assert r.status_code == 401, f"expected 401 for {auth_val!r}"
                assert r.headers.get("www-authenticate") == "Bearer"
                assert "mcp-session-id" not in r.headers

            # 4. 重复 Authorization 头（含一个有效、一个无效）也必须拒绝
            dup_headers = [
                ("Accept", "application/json, text/event-stream"),
                ("Content-Type", "application/json"),
                ("Authorization", f"Bearer {server.auth_token}"),
                ("Authorization", "Bearer wrong-token"),
            ]
            r_dup = client.post(server.endpoint_url, headers=dup_headers, json=_init_payload())
            assert r_dup.status_code == 401
            assert r_dup.headers.get("www-authenticate") == "Bearer"

            # 5. 合法 initialize 建立会话后，携带该 mcp-session-id 但不带有效 Bearer 仍被 401 拦截
            ok_init = client.post(
                server.endpoint_url,
                headers={**base_headers, "Authorization": f"Bearer {server.auth_token}"},
                json=_init_payload(),
            )
            assert ok_init.status_code == 200
            session_id = ok_init.headers.get("mcp-session-id")
            assert session_id

            for method in ("POST", "GET", "DELETE"):
                r_unauth_session = client.request(
                    method,
                    server.endpoint_url,
                    headers={**base_headers, "mcp-session-id": session_id},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "observe", "arguments": {}}}
                    if method == "POST"
                    else None,
                )
                assert r_unauth_session.status_code == 401
                assert r_unauth_session.headers.get("www-authenticate") == "Bearer"

            # 未授权请求绝未触发任何 arbiter 工具处理器
            spy_observe.assert_not_called()
            spy_click.assert_not_called()
            spy_type_text.assert_not_called()
            spy_press.assert_not_called()
            assert executor.document_text == ""
    finally:
        server.stop()


def test_mcp_token_provisioning_env_file_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    arbiter = ControlArbiter(driver_label="mcp_pytest", trial_label="mcp_token_prov")

    # 1. Fail-closed: 空字符串或空白令牌直接拒绝
    monkeypatch.setenv(MCP_TOKEN_ENV_VAR, "")
    with pytest.raises(ValueError, match="不能为空"):
        CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port())

    monkeypatch.setenv(MCP_TOKEN_ENV_VAR, "token with spaces")
    with pytest.raises(ValueError, match="不能包含空白"):
        CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port())

    with pytest.raises(ValueError, match="不能为空"):
        CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port(), auth_token="")

    # 2. 从环境变量加载有效令牌
    monkeypatch.setenv(MCP_TOKEN_ENV_VAR, "env-secret-token-123456")
    s_env = CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port())
    assert s_env.auth_token == "env-secret-token-123456"
    assert s_env.token_file is None

    # 3. 令牌文件不存在时自动生成并写入 0600 权限文件
    monkeypatch.delenv(MCP_TOKEN_ENV_VAR, raising=False)
    created_file = tmp_path / "runtime" / "mcp.token"
    s_file = CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port(), token_file=created_file)
    assert created_file.is_file()
    assert stat.S_IMODE(created_file.stat().st_mode) == 0o600
    assert created_file.read_text(encoding="utf-8").strip() == s_file.auth_token

    # 4. 复用已存在的 0600 令牌文件
    s_reload = CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port(), token_file=created_file)
    assert s_reload.auth_token == s_file.auth_token

    # 5. 拒绝权限过于宽松的令牌文件（如 0644）
    loose_file = tmp_path / "loose.token"
    loose_file.write_text("some-secret-token\n", encoding="utf-8")
    os.chmod(loose_file, 0o644)
    with pytest.raises(ValueError, match="权限过于宽松"):
        CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port(), token_file=loose_file)

    # 6. 拒绝符号链接令牌文件
    link_file = tmp_path / "link.token"
    link_file.symlink_to(created_file)
    with pytest.raises(ValueError, match="常规文件"):
        CollabMcpServer(arbiter, host="127.0.0.1", port=_pick_free_port(), token_file=link_file)
