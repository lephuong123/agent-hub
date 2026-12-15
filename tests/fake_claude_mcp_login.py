#!/usr/bin/env python3
"""`claude mcp login <tên> --no-browser` giả (KHÔNG mạng) cho tests/test_mcp_oauth_login.py — chạy trong PTY thật của accounts/login.py.

Hình dạng theo claude thật 2.1.329 (docs/dev-notes/plan-mcp-claude-native.md PR3): in link authorize (OSC 8 + chữ), nhắc
"Or paste the redirect URL here:", đọc dòng; URL có `state=FAKESTATE` và `code=` → ghi `<CLAUDE_CONFIG_DIR>/.fake_mcp_auth.json`
({tên: true}), in "Authentication successful", thoát 0; URL khác → "That doesn't look like a redirect URL…" rồi hỏi lại.
Server không có trong `<CLAUDE_CONFIG_DIR>/.claude.json` → in lỗi, thoát 1.

FAKE_MCP_LOGIN_MODE: `ok` (mặc định) | `self` (tự nhận callback localhost: in link, chờ 0,5 s, báo thành công, thoát — như khi người
đăng nhập trên trình duyệt của chính máy hub) | `hang` (in link rồi treo, không bao giờ đọc stdin — test huỷ/hết hạn giết tiến trình).
FAKE_MCP_LOG=<file>: mỗi lần gọi thêm một dòng JSON {argv, config_dir, oauth_token, claudecode, pid}.
"""
import json
import os
import sys
import time
from pathlib import Path

ESC = "\x1b"
args = sys.argv[1:]
cdir = os.environ.get("CLAUDE_CONFIG_DIR")
if os.environ.get("FAKE_MCP_LOG"):
    with open(os.environ["FAKE_MCP_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "config_dir": cdir, "oauth_token": bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")),
                            "claudecode": bool(os.environ.get("CLAUDECODE")), "pid": os.getpid()}) + "\n")


def w(s: str) -> None:
    sys.stdout.write(s)
    sys.stdout.flush()


if args[:2] != ["mcp", "login"] or not cdir:
    print(f"fake: unsupported {args} (CLAUDE_CONFIG_DIR bắt buộc)", file=sys.stderr)
    sys.exit(2)
name = args[2]
try:
    servers = json.loads((Path(cdir) / ".claude.json").read_text(encoding="utf-8")).get("mcpServers") or {}
except (OSError, ValueError):
    servers = {}
mode = os.environ.get("FAKE_MCP_LOGIN_MODE", "ok")
w(f'Starting authentication for "{name}"…\r\n')
if name not in servers:
    w(f"Error: no MCP server named {name}\r\n")
    sys.exit(1)
url = ("https://auth.example/v1/authorize?response_type=code&client_id=abc&redirect_uri=http%3A%2F%2Flocalhost%3A51814%2Fcallback"
       "&state=FAKESTATE")
w("Visit this URL to authorize:\r\n  " + f"{ESC}]8;;{url}\x07{ESC}[94m{url}{ESC}[39m{ESC}]8;;\x07\r\n\r\n")
w("Waiting for authorization… (^C to cancel)\r\n")


def ok() -> None:
    p = Path(cdir) / ".fake_mcp_auth.json"
    try:
        auth = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        auth = {}
    auth[name] = True
    p.write_text(json.dumps(auth), encoding="utf-8")
    w(f'\r\nAuthentication successful. Connected to "{name}".\r\n')
    sys.exit(0)


if mode == "self":
    time.sleep(1.5)
    ok()
if mode == "hang":
    while True:
        time.sleep(1)
while True:
    w(f"{ESC}[1G{ESC}[0JOr paste the redirect URL here: {ESC}[33G")
    line = sys.stdin.readline()
    if not line:
        sys.exit(1)
    got = line.strip().replace(f"{ESC}[200~", "").replace(f"{ESC}[201~", "")
    if "state=FAKESTATE" in got and "code=" in got:
        ok()
    w("\r\nThat doesn't look like a redirect URL for this sign-in — paste the full address from the browser page this sign-in opened.\r\n")
