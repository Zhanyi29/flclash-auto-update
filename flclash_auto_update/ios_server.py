"""Temporary LAN HTTP server and link builder for one-tap iOS Shadowrocket import.

Serves a self-contained, zero-CDN mobile HTML page on a random URL path token
(`/s/<token>`) with three large buttons:
  0. Disconnect current proxy (`shadowrocket://disconnect`)
  3.1 One-tap install module (`shadowrocket://install?module=...`)
  3.2 One-tap import subscription (`sub://...`)

The server never writes subscription URLs or tokens to disk, never logs raw
tokens, and shuts down automatically after `timeout_seconds` or Ctrl+C.
"""

from __future__ import annotations

import base64
import html
import logging
import secrets
import socket
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

logger = logging.getLogger("flclash_auto_update")


def _replace_via_param(url: str, via_value: str) -> str:
    """Return `url` with query parameter `via` set to `via_value`."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("Subscription URL must be a valid http(s) URL.")
    params = parse_qsl(parts.query, keep_blank_values=True)
    new_params: list[tuple[str, str]] = []
    replaced = False
    for key, val in params:
        if key.lower() == "via":
            if not replaced:
                new_params.append((key, via_value))
                replaced = True
        else:
            new_params.append((key, val))
    if not replaced:
        new_params.append(("via", via_value))
    new_query = urlencode(new_params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def build_shadowrocket_links(sub_url: str) -> tuple[str, str]:
    """Build `(step31_module_url, step32_sub_url)` from a subscription URL."""
    mod_url = _replace_via_param(sub_url, "shadowrocket_module")
    sr_url = _replace_via_param(sub_url, "shadowrocket")
    step31 = "shadowrocket://install?module=" + quote(mod_url, safe="")
    step32 = "sub://" + base64.b64encode(sr_url.encode("utf-8")).decode("ascii")
    return step31, step32


def detect_lan_ipv4() -> str:
    """Best-effort detection of the active LAN IPv4 address (no packets sent)."""
    for target in (("223.5.5.5", 80), ("8.8.8.8", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    return "127.0.0.1"


def render_mobile_import_page(
    step31: str,
    step32: str,
    generated_at: str = "",
) -> str:
    """Render a zero-CDN, dark mobile-friendly HTML page with 3 direct buttons."""
    esc_31 = html.escape(step31, quote=True)
    esc_32 = html.escape(step32, quote=True)
    esc_time = html.escape(generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <meta name="referrer" content="no-referrer">
  <title>Shadowrocket 一键导入</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #0f172a;
      --card: #1e293b;
      --text: #f8fafc;
      --muted: #94a3b8;
      --btn0: #475569;
      --btn1: #0ea5e9;
      --btn2: #22c55e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
      background: var(--bg);
      color: var(--text);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }}
    .card {{
      width: 100%;
      max-width: 440px;
      background: var(--card);
      border-radius: 20px;
      padding: 24px 20px;
      box-shadow: 0 20px 45px rgba(0, 0, 0, 0.45);
    }}
    h1 {{
      margin: 0 0 8px;
      font-size: 22px;
      line-height: 1.3;
    }}
    .desc {{
      margin: 0 0 20px;
      font-size: 14px;
      color: var(--muted);
      line-height: 1.5;
    }}
    .btn {{
      display: block;
      width: 100%;
      text-align: center;
      text-decoration: none;
      color: #fff;
      font-size: 17px;
      font-weight: 600;
      padding: 16px 14px;
      border-radius: 14px;
      margin-bottom: 12px;
      -webkit-tap-highlight-color: transparent;
    }}
    .btn-0 {{ background: var(--btn0); }}
    .btn-1 {{ background: var(--btn1); }}
    .btn-2 {{ background: var(--btn2); }}
    .btn:active {{ opacity: 0.85; transform: scale(0.99); }}
    .note {{
      margin: 14px 0 0;
      font-size: 12px;
      color: var(--muted);
      line-height: 1.5;
    }}
  </style>
</head>
<body>
  <main class="card">
    <h1>Shadowrocket 一键导入</h1>
    <p class="desc">请按顺序点击下方按钮。无需登录官网、无需过人机验证，此页面为局域网临时服务，关闭或超时后自动失效。</p>
    <a class="btn btn-0" href="shadowrocket://disconnect">0. 先断开旧代理</a>
    <a class="btn btn-1" href="{esc_31}">3.1 一键导入模块 (规则模块)</a>
    <a class="btn btn-2" href="{esc_32}">3.2 一键导入订阅配置</a>
    <p class="note">生成时间：{esc_time} · 请在导入 3.1 保存后切回本页再点击 3.2。</p>
  </main>
</body>
</html>
"""


def _render_pc_qr_page(lan_url: str, timeout_seconds: int) -> str:
    """Render a minimal local QR preview page when segno is available."""
    esc_url = html.escape(lan_url, quote=True)
    svg_block = "<p>未安装 segno，请直接用手机打开下方地址，或运行 <code>pip install segno</code>。</p>"
    try:
        import segno  # type: ignore[import-not-found]

        qr = segno.make(lan_url)
        svg_block = qr.svg_inline(scale=7, border=2, dark="#0f172a", light="#ffffff")
    except Exception:
        pass

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>iPhone 扫码导入 Shadowrocket</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
      background: #0f172a;
      color: #f8fafc;
      display: flex;
      align-items: center;
      justify-content: center;
    }}
    .box {{
      background: #1e293b;
      padding: 28px 32px;
      border-radius: 18px;
      text-align: center;
      max-width: 460px;
    }}
    .qr {{
      background: #fff;
      display: inline-block;
      padding: 12px;
      border-radius: 12px;
      margin: 14px 0;
    }}
    .url {{
      word-break: break-all;
      font-size: 13px;
      color: #93c5fd;
      background: #0f172a;
      padding: 10px 12px;
      border-radius: 8px;
    }}
    .hint {{ font-size: 13px; color: #94a3b8; margin-top: 12px; }}
  </style>
</head>
<body>
  <div class="box">
    <h2>用 iPhone 相机扫码导入</h2>
    <div class="qr">{svg_block}</div>
    <div class="url">{esc_url}</div>
    <p class="hint">确保手机与电脑在同一局域网 · 约 {int(timeout_seconds)} 秒后自动关闭（Ctrl+C 可立即结束）</p>
  </div>
</body>
</html>
"""


def _make_handler(mobile_html: bytes, qr_html: bytes, token: str):
    mobile_path = f"/s/{token}"
    qr_path = f"/qr/{token}"

    class ImportHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req_path = urlsplit(self.path).path
            if req_path == mobile_path:
                body = mobile_html
            elif req_path == qr_path:
                body = qr_html
            else:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", "9")
                self.end_headers()
                self.wfile.write(b"Not Found")
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            # Suppress raw request path logging so the random token isn't echoed to logs.
            return

    return ImportHandler


def create_ios_import_server(
    sub_url: str,
    *,
    host: str = "0.0.0.0",
    port: int = 0,
    timeout_seconds: int = 300,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Create a configured ThreadingHTTPServer and return `(server, token, lan_url)`."""
    step31, step32 = build_shadowrocket_links(sub_url)
    token = secrets.token_urlsafe(12)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mobile_html = render_mobile_import_page(step31, step32, generated_at).encode("utf-8")

    # Bind socket first so we know the real ephemeral port for lan_url/QR page.
    placeholder_qr = b""
    handler_cls = _make_handler(mobile_html, placeholder_qr, token)
    server = ThreadingHTTPServer((host, port), handler_cls)
    bound_port = server.server_address[1]
    lan_ip = detect_lan_ipv4() if host in ("0.0.0.0", "") else host
    lan_url = f"http://{lan_ip}:{bound_port}/s/{token}"
    qr_html = _render_pc_qr_page(lan_url, timeout_seconds).encode("utf-8")
    server.RequestHandlerClass = _make_handler(mobile_html, qr_html, token)
    return server, token, lan_url


def _print_terminal_qr(url: str) -> bool:
    try:
        import segno  # type: ignore[import-not-found]

        qr = segno.make(url)
        qr.terminal(compact=True)
        return True
    except ImportError:
        print("[提示] 未安装 segno，可运行 `pip install segno` 显示终端二维码。")
        return False
    except Exception as exc:
        logger.debug("Terminal QR rendering skipped: %s", exc)
        return False


def serve_ios_import_page(
    sub_url: str,
    *,
    host: str = "0.0.0.0",
    port: int = 0,
    timeout_seconds: int = 300,
    open_qr_browser: bool = False,
) -> None:
    """Serve the temporary LAN mobile import page until timeout or Ctrl+C."""
    effective_timeout = max(5, int(timeout_seconds))
    server, token, lan_url = create_ios_import_server(
        sub_url, host=host, port=port, timeout_seconds=effective_timeout
    )
    bound_port = server.server_address[1]
    qr_url = f"http://127.0.0.1:{bound_port}/qr/{token}"

    print("=" * 60)
    print("  iPhone Shadowrocket 局域网一键导入服务已启动")
    print("=" * 60)
    print(f"手机 Safari 打开: {lan_url}")
    print(f"电脑二维码预览:   {qr_url}")
    print(f"自动关闭时间:     {effective_timeout} 秒（按 Ctrl+C 可立即结束）")
    print("注意：请确保 iPhone 与电脑连接同一个 Wi-Fi / 局域网。")
    print("      如手机无法访问，请检查 Windows 防火墙是否放行 Python 局域网入站。")
    print()
    _print_terminal_qr(lan_url)
    print()

    if open_qr_browser:
        try:
            webbrowser.open(qr_url)
        except Exception as exc:
            logger.debug("Could not open QR preview browser: %s", exc)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + effective_timeout
    try:
        while time.monotonic() < deadline and thread.is_alive():
            time.sleep(0.25)
        print("服务已到达自动关闭时间，正在退出。")
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，正在关闭临时服务。")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
