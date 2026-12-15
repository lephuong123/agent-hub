#!/usr/bin/env python3
"""`gemini --acp` giả (Agent Client Protocol qua stdio) cho test `GeminiRuntime`. Không gọi model, không đăng nhập.

DẠNG MESSAGE TỔNG HỢP TỪ MÃ NGUỒN Gemini CLI v0.73.0 (`packages/cli/src/acp/acpSession.ts`, `acpUtils.ts`) — KHÔNG phải bản ghi
từ CLI thật (chưa đăng nhập được khi viết). Khác Grok: toolCall KHÔNG có rawInput/tên tool; chỉ `kind`, `title` (shell = đúng chuỗi
lệnh), `content` (diff cho sửa file), `locations`, `_meta['gemini-cli'].mcp` cho MCP; option `proceed_once`/`cancel`/`proceed_always*`;
usage ở `result.usage` (+ `_meta.quota`); hạn mức = lỗi JSON-RPC 429 của `session/prompt`.

Ghi nhật ký JSON từng dòng vào `$FAKE_GEMINI_LOG`: argv, env (CHỈ tên biến GEMINI_*/GOOGLE_* + có mặt hay không; giá trị chỉ với
biến không bí mật — `GEMINI_API_KEY` ghi sha256 để test kiểm đúng khoá mà không lộ), nội dung settings hệ thống + admin policy,
request nhận được, lựa chọn quyền client trả.
Kịch bản theo nội dung prompt:
- mặc định: thought + chữ → tool_call execute `echo hi` → request_permission → (proceed_once) completed / (cancel) failed (lỗi tool
  trả cho model, lượt TIẾP TỤC) → chữ "Done." → stopReason end_turn kèm usage.
- chứa "edit": tool sửa file (kind edit, diff) cần quyền.
- chứa "mcp": tool MCP (`_meta['gemini-cli'].mcp`) cần quyền.
- chứa "echo the key": lời agent lặp lại prompt (test che secret theo giá trị).
- chứa "ratelimit": `session/prompt` trả lỗi 429 "Rate limit exceeded. Try again later."
"""
import hashlib
import json
import os
import queue
import sys
import threading
import time

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
if sys.argv[1:] == ["--version"]:
    print("0.73.0")
    sys.exit(0)

LOG = os.environ.get("FAKE_GEMINI_LOG")
SECRET_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_ACCESS_TOKEN")


def log(kind, **kw):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, **kw}, ensure_ascii=False) + "\n")


def _env_view():
    out = {}
    for k, v in os.environ.items():
        if k.startswith(("GEMINI_", "GOOGLE_", "NO_BROWSER", "CLOUD_SHELL")):
            out[k] = ("sha256:" + hashlib.sha256(v.encode()).hexdigest()) if k in SECRET_ENV else v
    return out


def _read(p):
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except (OSError, TypeError):
        return None


argv = sys.argv[1:]
policy = argv[argv.index("--admin-policy") + 1] if "--admin-policy" in argv else None
log("argv", argv=argv, env=_env_view(), settings=_read(os.environ.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH")), policy=_read(policy))
inbox: "queue.Queue[dict]" = queue.Queue()


def reader():
    for line in sys.stdin:
        line = line.strip()
        if line:
            inbox.put(json.loads(line))
    inbox.put({"_eof": True})


threading.Thread(target=reader, daemon=True).start()


def send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": upd}})


pending: list = []
next_req = [100]


def wait_response(rid, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        try:
            m = inbox.get(timeout=0.1)
        except queue.Empty:
            continue
        if m.get("id") == rid and "method" not in m:
            return m
        pending.append(m)
    return None


# toPermissionOptions (acpUtils.ts): proceed_always* chỉ có khi KHÔNG disableAlwaysAllow — fake luôn gửi để chứng minh hub không chọn
OPTS = [{"optionId": "proceed_always", "name": "Allow for this session", "kind": "allow_always"},
        {"optionId": "proceed_once", "name": "Allow", "kind": "allow_once"},
        {"optionId": "cancel", "name": "Reject", "kind": "reject_once"}]


def ask(sid, tool_call):
    next_req[0] += 1
    rid = next_req[0]
    send({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission",
          "params": {"sessionId": sid, "toolCall": {**tool_call, "status": "pending"}, "options": OPTS}})
    r = wait_response(rid)
    outcome = ((r or {}).get("result") or {}).get("outcome") or {}
    choice = outcome.get("optionId") if outcome.get("outcome") == "selected" else outcome.get("outcome")
    log("permission", tool=tool_call.get("title"), choice=choice)
    return choice in ("proceed_once", "proceed_always")


def run_tool(sid, tc, output):
    update(sid, {"sessionUpdate": "tool_call", "status": "pending", **tc})
    if ask(sid, tc):
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": tc["toolCallId"], "status": "completed",
                     "content": [{"type": "content", "content": {"type": "text", "text": output}}]})
    else:
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": tc["toolCallId"], "status": "failed",
                     "content": [{"type": "content", "content": {"type": "text", "text": "Tool was canceled by the user."}}]})


USAGE = {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 40, "thoughtTokens": 5, "totalTokens": 165}


def run_prompt(mid, sid, text):
    log("prompt", text=text)
    if "ratelimit" in text:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": 429, "message": "Rate limit exceeded. Try again later."}})
        return
    update(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Working"}})
    if "echo the key" in text:  # test che secret: lời agent mang nguyên văn khoá → raw log/event phải che theo giá trị
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f" ({text})"}})
    run_tool(sid, {"toolCallId": "run_shell_command-1-0", "kind": "execute", "title": "echo hi", "content": [], "locations": []}, "hi")
    if "edit" in text:
        p = os.path.join(os.getcwd(), "notes.txt")
        run_tool(sid, {"toolCallId": "replace-1-1", "kind": "edit", "title": "notes.txt: a => b",
                       "content": [{"type": "diff", "path": p, "oldText": "a", "newText": "b", "_meta": {"kind": "modify"}}],
                       "locations": [{"path": p}]}, "ok")
    if "mcp" in text:
        run_tool(sid, {"toolCallId": "mcp-1-2", "kind": "other", "title": "task_list (hub-self MCP Server)", "content": [], "locations": [],
                       "_meta": {"gemini-cli": {"mcp": {"server_name": "hub-self", "tool_name": "task_list"}}}}, "[]")
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": " Done."}})
    send({"jsonrpc": "2.0", "id": mid, "result": {
        "stopReason": "end_turn", "usage": USAGE,
        "_meta": {"quota": {"token_count": {"input_tokens": 100, "output_tokens": 20},
                            "model_usage": [{"model": "gemini-3-pro", "token_count": {"input_tokens": 100, "output_tokens": 20}}]}}}})


def handle(m):
    meth, mid, p = m.get("method"), m.get("id"), m.get("params") or {}
    if meth is None:
        return
    log("request", method=meth, params=p)
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                                      "authMethods": [{"id": "oauth-personal", "name": "Log in with Google"}]}})
    elif meth == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": f"gsess-{os.getpid()}"}})
    elif meth == "session/load":
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": "session not found"}})
    elif meth == "session/prompt":
        run_prompt(mid, p["sessionId"], "".join(b.get("text", "") for b in p.get("prompt") or []))
    elif meth == "session/cancel":
        pass
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "not supported"}})


while True:
    m = pending.pop(0) if pending else inbox.get()
    if m.get("_eof"):
        break
    handle(m)
