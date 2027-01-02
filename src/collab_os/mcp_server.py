"""本机回环 Streamable HTTP MCP 服务（基于官方 mcp 2.x SDK）：只暴露 4 个通用桌面工具。"""

from __future__ import annotations

import asyncio
import base64
import hmac
import os
import secrets
import stat
import tempfile
import threading
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .arbiter import ControlArbiter
from .models import MCP_TOKEN_ENV_VAR

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def generate_mcp_token() -> str:
    """生成 256-bit 随机 URL-safe Bearer 令牌。"""
    return secrets.token_urlsafe(32)


def _validate_token(token: str) -> str:
    """Fail-closed 校验令牌：禁止空串、空白或控制字符。"""
    if not isinstance(token, str) or not token:
        raise ValueError("MCP Bearer 令牌不能为空")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError("MCP Bearer 令牌不能包含空白或控制字符")
    return token


def load_token_file(path: str | os.PathLike[str]) -> str:
    """从仅属主可读（0600）的常规文件读取并校验 MCP Bearer 令牌。"""
    token_path = Path(path)
    st = os.lstat(token_path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"MCP 令牌路径必须是常规文件（禁止符号链接或目录）: {token_path}")
    if os.name == "posix":
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077:
            raise ValueError(
                f"MCP 令牌文件权限过于宽松（{oct(mode)}），必须为仅属主可访问（如 0600）: {token_path}"
            )
    raw = token_path.read_text(encoding="utf-8").strip()
    return _validate_token(raw)


def write_token_file(path: str | os.PathLike[str], token: str) -> Path:
    """以 0600 权限原子写入 MCP Bearer 令牌文件。"""
    validated = _validate_token(token)
    token_path = Path(path)
    if token_path.is_symlink():
        raise ValueError(f"禁止向符号链接写入 MCP 令牌: {token_path}")
    parent = token_path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp_token_", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(validated + "\n")
        os.replace(tmp_path, token_path)
        if os.name == "posix":
            os.chmod(token_path, 0o600)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return token_path


def resolve_mcp_token(
    *,
    auth_token: str | None = None,
    token_file: str | os.PathLike[str] | None = None,
) -> tuple[str, Path | None]:
    """按显式令牌 > 令牌文件 > 环境变量 > 随机生成的顺序解析令牌（Fail-Closed）。"""
    if auth_token is not None and token_file is not None:
        raise ValueError("不能同时指定 auth_token 与 token_file")
    if auth_token is not None:
        return _validate_token(auth_token), None

    if token_file is not None:
        path = Path(token_file)
        if path.exists() or path.is_symlink():
            return load_token_file(path), path
        if MCP_TOKEN_ENV_VAR in os.environ:
            token = _validate_token(os.environ[MCP_TOKEN_ENV_VAR])
        else:
            token = generate_mcp_token()
        return token, write_token_file(path, token)

    if MCP_TOKEN_ENV_VAR in os.environ:
        return _validate_token(os.environ[MCP_TOKEN_ENV_VAR]), None

    return generate_mcp_token(), None


class _BearerAuthMiddleware:
    """Fail-Closed ASGI 鉴权中间件：使用常量时间比对校验所有 HTTP 请求的 Bearer 令牌。"""

    def __init__(self, app: ASGIApp, expected_token: str) -> None:
        validated = _validate_token(expected_token)
        self._app = app
        self._expected_token_bytes = validated.encode("utf-8")

    def _is_authorized(self, scope: Scope) -> bool:
        auth_headers = [
            value for name, value in scope.get("headers", ()) if name.lower() == b"authorization"
        ]
        if len(auth_headers) != 1:
            return False
        try:
            header_text = auth_headers[0].decode("utf-8")
        except UnicodeDecodeError:
            return False
        parts = header_text.split(" ")
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            return False
        return hmac.compare_digest(parts[1].encode("utf-8"), self._expected_token_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        if not self._is_authorized(scope):
            response = JSONResponse(
                {"error": "unauthorized", "message": "Missing or invalid Bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)


def build_mcp_server(arbiter: ControlArbiter) -> MCPServer:
    """创建仅注册 observe / click / type_text / press 四个受控桌面工具的 MCPServer 实例。"""
    mcp = MCPServer(
        name="collab_os",
        instructions=(
            "你正在通过受控 Linux 虚拟桌面工作区协同操作图形应用。"
            "必须严格遵守以下规则："
            "1. 每次操作前先调用 observe 获取最新截图、一次性 view_id 与 generation；"
            "2. click、type_text、press 每次调用都必须带回最新的 view_id 和 generation，且用过一次立即失效；"
            "3. type_text 仅接受短文本且不含换行符，换行请改用 press('Enter')；"
            "4. 若返回 HUMAN_IN_CONTROL、STALE_VIEW、STALE_GENERATION 或 MUST_OBSERVE，停止继续盲目重试，待控制权交还后重新 observe 并尊重人工已修改的内容。"
        ),
        log_level="WARNING",
    )

    @mcp.tool(
        name="observe",
        description=(
            "截取虚拟工作区任务窗口的最新画面，返回 PNG 图像以及一次性 view_id、generation、宽高和当前状态。"
            "若启用了坐标标尺（--ruler），截图副本边缘及 100px 刻度数值直接对应原图像素坐标 (x, y)。"
        ),
    )
    async def observe(reason: str = "") -> list[TextContent | ImageContent]:
        resp, obs = await asyncio.to_thread(arbiter.observe, reason)
        blocks: list[TextContent | ImageContent] = [
            TextContent(type="text", text=resp.to_json()),
        ]
        if resp.ok and obs is not None:
            b64_png = base64.b64encode(obs.png_bytes).decode("ascii")
            blocks.append(
                ImageContent(type="image", data=b64_png, mime_type="image/png"),
            )
        return blocks

    @mcp.tool(
        name="click",
        description="在虚拟工作区原图像素坐标 (x, y) 执行一次左键单击。必须携带最近一次 observe 返回的一次性 view_id 与 generation。",
    )
    async def click(
        view_id: str,
        x: int,
        y: int,
        generation: int | None = None,
    ) -> list[TextContent]:
        resp = await asyncio.to_thread(arbiter.click, view_id, x, y, generation=generation)
        return [TextContent(type="text", text=resp.to_json())]

    @mcp.tool(
        name="type_text",
        description="向虚拟工作区当前焦点控件输入一段短文本（不允许换行、控制字符或超长文本）。必须携带一次性 view_id 与 generation。",
    )
    async def type_text(
        view_id: str,
        text: str,
        generation: int | None = None,
    ) -> list[TextContent]:
        resp = await asyncio.to_thread(arbiter.type_text, view_id, text, generation=generation)
        return [TextContent(type="text", text=resp.to_json())]

    @mcp.tool(
        name="press",
        description="向虚拟工作区发送一个白名单内的安全单键（如 Enter、Tab、Esc、BackSpace、方向键、Home、End、space）。禁止组合键。必须携带一次性 view_id 与 generation。",
    )
    async def press(
        view_id: str,
        key: str,
        generation: int | None = None,
    ) -> list[TextContent]:
        resp = await asyncio.to_thread(arbiter.press, view_id, key, generation=generation)
        return [TextContent(type="text", text=resp.to_json())]

    return mcp


class CollabMcpServer:
    """在独立后台线程运行本机回环 Streamable HTTP MCP 服务，生命周期与 Tkinter 控制窗解耦。"""

    def __init__(
        self,
        arbiter: ControlArbiter,
        *,
        host: str = "127.0.0.1",
        port: int = 18765,
        auth_token: str | None = None,
        token_file: str | os.PathLike[str] | None = None,
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"出于安全隔离要求，MCP 服务仅允许绑定本机回环地址，禁止绑定 {host!r}")
        resolved_token, resolved_token_file = resolve_mcp_token(
            auth_token=auth_token,
            token_file=token_file,
        )
        self.host = host
        self.port = port
        self._auth_token = resolved_token
        self._token_file = resolved_token_file
        self._arbiter = arbiter
        self._mcp = build_mcp_server(arbiter)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._start_error: BaseException | None = None

    @property
    def endpoint_url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    @property
    def auth_token(self) -> str:
        return self._auth_token

    @property
    def token_file(self) -> Path | None:
        return self._token_file

    def start(self, timeout_sec: float = 5.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._started.clear()
        self._start_error = None

        raw_app = self._mcp.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=False,
            host=self.host,
        )
        asgi_app = _BearerAuthMiddleware(raw_app, self._auth_token)
        uv_config = uvicorn.Config(
            app=asgi_app,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(uv_config)
        server.install_signal_handlers = lambda: None
        self._server = server

        def _serve() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _runner() -> None:
                    serve_task = asyncio.create_task(server.serve())
                    while not server.started and not serve_task.done():
                        await asyncio.sleep(0.05)
                    self._started.set()
                    await serve_task

                loop.run_until_complete(_runner())
            except BaseException as exc:
                self._start_error = exc
                self._started.set()
            finally:
                loop.close()

        self._thread = threading.Thread(target=_serve, name="collab-mcp-http", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout=timeout_sec):
            raise RuntimeError(f"启动本机 MCP 服务 {self.endpoint_url} 超时")
        if self._start_error is not None:
            raise RuntimeError(f"启动本机 MCP 服务失败: {self._start_error}") from self._start_error

    def stop(self, timeout_sec: float = 3.0) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_sec)
        self._server = None
        self._thread = None
