"""HTTP cho OAuth MCP. Không theo chuyển hướng. Ghim IP đã kiểm cho từng kết nối, vẫn kiểm TLS theo tên gốc."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import socket
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote, urlsplit

from ..errors import HubError

MAX_JSON = 1024 * 1024


def endpoint(url: str, server: str) -> str:
    """Chỉ HTTPS công khai, trừ đúng origin 127.0.0.1 do người cấu hình cho dịch vụ cục bộ."""
    try:
        p, origin = urlsplit(url), urlsplit(server)
        if (p.hostname and p.port != 0 and p.username is None and not p.fragment and "\\" not in url
                and not any(ord(c) <= 32 or ord(c) == 127 for c in url)):
            if p.scheme == "https":
                return url
            if p.scheme == origin.scheme == "http" and p.hostname == "127.0.0.1" and p.netloc == origin.netloc:
                return url
    except (ValueError, TypeError):
        pass
    raise HubError("OAuth cần URL HTTPS hợp lệ (hoặc cùng dịch vụ 127.0.0.1 trên máy).")


@asynccontextmanager
async def request(server: str, method: str, url: str, *, headers: dict | None = None, timeout: float = 10, **kwargs: Any):
    import httpx2

    target = httpx2.URL(endpoint(url, server))
    host = target.raw_host.decode("ascii")
    if not (target.scheme == "http" and host == "127.0.0.1"):
        answers = await asyncio.get_running_loop().getaddrinfo(host, target.port or 443, type=socket.SOCK_STREAM)
        ips = [ipaddress.ip_address(item[4][0]) for item in answers]
        if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
            raise HubError("Địa chỉ đích OAuth không công khai.")
        ip = next((a for a in ips if a.version == 4), ips[0])
        target = target.copy_with(host=str(ip))
    # Mỗi yêu cầu một client, không dùng lại cookie hay kết nối TLS của tên miền khác cùng IP.
    async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
        hdr = {**(headers or {}), "host": httpx2.URL(url).netloc.decode("ascii"), "accept-encoding": "identity"}
        async with client.stream(method, target, headers=hdr, extensions={"sni_hostname": host}, **kwargs) as resp:
            yield resp


async def document(server: str, url: str, **kwargs: Any) -> tuple[int, dict]:
    async with request(server, "POST" if kwargs else "GET", url, **kwargs) as r:
        body = bytearray()
        async for chunk in r.aiter_bytes(chunk_size=65536):
            body.extend(chunk)
            if len(body) > MAX_JSON:
                raise HubError("Phản hồi OAuth quá lớn.")
        try:
            obj = json.loads(body)
        except (ValueError, UnicodeError):
            obj = {}
        return r.status_code, obj if isinstance(obj, dict) else {}


async def discover(server: str, redirect: str) -> dict:
    """Tìm tài nguyên, máy chủ uỷ quyền và đăng ký ứng dụng động (DCR)."""
    from mcp.client.auth import utils
    from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

    probe = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "cfharness", "version": "1"}}}
    try:
        async with request(server, "POST", server, headers={"accept": "application/json, text/event-stream"}, json=probe) as r:
            hint = utils.extract_resource_metadata_from_www_auth(r)
            scope = utils.extract_scope_from_www_auth(r)
            status = r.status_code
    except HubError:
        raise
    except Exception:  # fail-closed: lỗi mạng/TLS — chỉ báo không kết nối được, không lộ chi tiết
        raise HubError("Không kết nối được tới máy chủ MCP. Kiểm tra URL và dịch vụ MCP rồi thử lại.") from None
    if status >= 500:
        # Server sập thì mọi bước sau cũng hỏng — báo đúng chỗ thay vì để rơi xuống "không tìm được máy chủ cấp quyền".
        raise HubError(f"Máy chủ MCP đang lỗi (HTTP {status}). Kiểm tra dịch vụ MCP rồi thử kết nối lại.")
    resource = server
    origin = urlsplit(server)
    issuer = f"{origin.scheme}://{origin.netloc}"
    for url in utils.build_protected_resource_metadata_discovery_urls(hint, server):
        status, data = await document(server, url)
        if status != 200:
            continue
        prm = ProtectedResourceMetadata.model_validate(data)
        resource = str(prm.resource)
        if not (server.rstrip("/") + "/").startswith(resource.rstrip("/") + "/"):
            raise HubError("Tài nguyên OAuth không khớp URL MCP.")
        issuer = endpoint(str(prm.authorization_servers[0]), server)
        scope = scope or " ".join(prm.scopes_supported or [])
        break
    for url in utils.build_oauth_authorization_server_metadata_discovery_urls(issuer, server):
        status, data = await document(server, url)
        if status != 200:
            continue
        meta = OAuthMetadata.model_validate(data)
        if not utils.issuers_match(str(meta.issuer).rstrip("/"), issuer.rstrip("/")):
            raise HubError("Máy chủ cấp quyền OAuth không khớp issuer.")
        if "S256" not in (meta.code_challenge_methods_supported or []):
            raise HubError("Máy chủ chưa công bố hỗ trợ PKCE S256.")
        if not meta.registration_endpoint:
            raise HubError("Máy chủ không hỗ trợ đăng ký ứng dụng động (DCR).")
        break
    else:
        raise HubError("Không tìm được thông tin máy chủ cấp quyền OAuth.")
    rec = {"server": server, "issuer": data["issuer"], "resource": resource, "scope": scope,
           "iss_required": bool(meta.authorization_response_iss_parameter_supported),
           "authorize": endpoint(str(meta.authorization_endpoint), server),
           "token": endpoint(str(meta.token_endpoint), server),
           "revoke": endpoint(str(meta.revocation_endpoint), server) if meta.revocation_endpoint else None}
    body = {"redirect_uris": [redirect], "client_name": "cfharness", "application_type": "native",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none"}
    if scope:
        body["scope"] = scope
    status, client = await document(server, str(meta.registration_endpoint), json=body)
    method = client.get("token_endpoint_auth_method", "none")
    if (status not in (200, 201) or not client.get("client_id") or method not in ("none", "client_secret_basic", "client_secret_post")
            or (method != "none" and not client.get("client_secret"))):
        raise HubError("Đăng ký ứng dụng OAuth bị từ chối hoặc phương thức xác thực chưa hỗ trợ.")
    return {**rec, "client_id": client["client_id"], "method": method, "client_secret": client.get("client_secret")}


async def client_post(rec: dict, url: str, form: dict) -> tuple[int, dict]:
    headers = {"accept": "application/json"}
    if rec["method"] == "client_secret_basic":
        credentials = ":".join(quote(rec[k], safe="") for k in ("client_id", "client_secret"))
        headers["authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
    else:
        form["client_id"] = rec["client_id"]
        if rec["method"] == "client_secret_post":
            form["client_secret"] = rec["client_secret"]
    return await document(rec["server"], url, headers=headers, data=form)
