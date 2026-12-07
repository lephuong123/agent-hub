"""Đồ GIẢ cho test cổng đăng nhập (S3/S4): Google OIDC giả (khoá RSA + JWKS + token endpoint qua `http=`), admind giả, Turnstile giả,
dựng hệ `tt` trong thư mục tạm. Không gọi mạng/Google/SMTP/Cloudflare/admind thật."""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from starlette.testclient import TestClient

from cfharness.admind.client import AdmindError
from cfharness.portal.app import PortalWeb
from cfharness.portal.mailer import MemoryMailer
from cfharness.portal.oidc import GoogleOidc
from cfharness.portal.service import PortalService
from cfharness.portal.turnstile import Turnstile
from cfharness.realm import config as RC
from cfharness.realm.keys import ensure_handoff_key
from cfharness.realm.paths import RealmPaths
from cfharness.realm.store import PortalStore

ORIGIN = "https://hub.example.com"
HUB_ID = "0123456789abcdef"
CLIENT_ID = "cid.apps.googleusercontent.com"
TT_YAML = ("id: tt\nzone: example.com\ndisplay_name: Hệ Thử\ntunnel_id: 11111111-1111-4111-8111-111111111111\n"
           "port_range: [8800, 8899]\nportal_port: 8702\nservice_uid: 413\nlimits: {max_studios: 3, max_active_studios: 2, "
           "signups_per_ip_day: 5, sleep_after_days: 7}\n")
STEP_NAMES = ("os_user", "realm_group", "shared_install", "config", "portal_config", "launchd", "manager", "shared_dirs", "doctor",
              "finish")  # = admind studio_jobs.k_studio_create (không có bước tên miền)


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _int_b64(n: int) -> str:
    return b64u(n.to_bytes((n.bit_length() + 7) // 8, "big"))


class FakeGoogle:
    """IdP giả: `http(method, url, data, headers)` trả JWKS và id_token ký RS256 bằng khoá thử."""

    def __init__(self, clock: Any = time.time) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "k1"
        self.clock = clock
        self.next_claims: dict[str, Any] = {}
        self.alg = "RS256"
        self.token_status = 200
        self.requests: list[tuple[str, str, Any]] = []

    def jwks(self) -> dict[str, Any]:
        n = self.key.public_key().public_numbers()
        return {"keys": [{"kty": "RSA", "kid": self.kid, "alg": "RS256", "use": "sig", "n": _int_b64(n.n), "e": _int_b64(n.e)}]}

    def id_token(self, claims: dict[str, Any], *, alg: str | None = None, key: Any = None) -> str:
        h = b64u(json.dumps({"alg": alg or self.alg, "kid": self.kid, "typ": "JWT"}).encode())
        p = b64u(json.dumps(claims).encode())
        sig = (key or self.key).sign(f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{h}.{p}.{b64u(sig)}"

    def claims(self, *, sub: str, email: str, nonce: str, verified: Any = True, name: str = "Người Thử", **extra: Any) -> dict[str, Any]:
        now = int(self.clock())
        c = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "azp": CLIENT_ID, "sub": sub, "email": email,
             "email_verified": verified, "name": name, "nonce": nonce, "iat": now, "exp": now + 3600}
        c.update(extra)
        return c

    def http(self, method: str, url: str, data: Any, headers: Any) -> tuple[int, bytes]:
        self.requests.append((method, url, data))
        if url.endswith("/certs"):
            return 200, json.dumps(self.jwks()).encode()
        if url.endswith("/token"):
            if self.token_status != 200:
                return self.token_status, b"{}"
            c = dict(self.next_claims)
            c.setdefault("nonce", self.nonce)
            return 200, json.dumps({"id_token": self.id_token(c)}).encode()
        return 404, b""

    nonce = ""


class FakeAdmind:
    """admind giả của hệ: ghi lời gọi, trạng thái hub theo `studio_id` (khoá của mọi op realm.*). Tiện cho test: `hubs["h1"]`,
    `finish("h1")`… = Studio tạo thứ 1 (bí danh theo thứ tự tạo/nhập)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: dict[str, Exception] = {}
        self.hubs = _Hubs()
        self.n = 0

    def call(self, op: str, params: dict[str, Any] | None = None, *, ip: str = "", ua: str = "") -> Any:
        p = dict(params or {})
        self.calls.append((op, p))
        if op in self.fail:
            raise self.fail[op]
        fn = getattr(self, "_" + op.split(".", 1)[1], None)
        return fn(p) if fn else {}

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [p for o, p in self.calls if o == op]

    def _studio_create(self, p: dict[str, Any]) -> dict[str, Any]:
        assert set(p) == {"studio_id", "name"}, p  # không còn slug: chỉ ID + tên
        self.n += 1
        sid = p["studio_id"]
        self.hubs[sid] = {"state": "creating", "hub_id": None, "name": p["name"], "web_port": 21000 + 2 * self.n,
                          "job": {"id": f"j{self.n}", "kind": "studio.create", "state": "running", "error": None,
                                  "steps": [{"name": n, "state": "done" if i < 3 else ("running" if i == 3 else "pending")}
                                            for i, n in enumerate(STEP_NAMES)]}}
        return {"job_id": f"j{self.n}", "studio_id": sid, "os_user": "s" + sid[3:], "web_port": 21000 + 2 * self.n, "hub_id": None}

    def _studio_get(self, p: dict[str, Any]) -> dict[str, Any]:
        h = self.hubs[p["studio_id"]]
        return {"studio_id": p["studio_id"], "state": h["state"], "hub_id": h["hub_id"], "web_port": h.get("web_port"), "job": h["job"]}

    def finish(self, ref: str, *, hub_id: str = HUB_ID) -> None:
        h = self.hubs[ref]
        h.update(state="active", hub_id=hub_id)
        h["job"] = {**h["job"], "state": "succeeded", "steps": [{"name": n, "state": "done"} for n in STEP_NAMES]}

    def break_(self, ref: str) -> None:
        h = self.hubs[ref]
        h["state"] = "create_failed"
        steps = [{"name": n, "state": "done" if i < 7 else ("failed" if i == 7 else "pending")} for i, n in enumerate(STEP_NAMES)]
        h["job"] = {**h["job"], "state": "failed", "error": "web", "steps": steps}

    def _studio_retry(self, p: dict[str, Any]) -> dict[str, Any]:
        h = self.hubs[p["studio_id"]]
        if h["state"] != "create_failed":
            raise AdmindError("conflict", "Studio không ở trạng thái tạo lỗi")
        h["state"] = "creating"
        h["job"] = {**h["job"], "state": "running", "error": None}
        return {"job_id": h["job"]["id"], "studio_id": p["studio_id"]}

    def _studio_cancel(self, p: dict[str, Any]) -> dict[str, Any]:
        self.hubs[p["studio_id"]]["state"] = "deleted"
        return {"studio_id": p["studio_id"], "undone": ["os_user"]}

    def _studio_sleep(self, p: dict[str, Any]) -> dict[str, Any]:
        self.hubs[p["studio_id"]]["state"] = "sleeping"
        return {"job_id": "js"}

    def _studio_wake(self, p: dict[str, Any]) -> dict[str, Any]:
        h = self.hubs[p["studio_id"]]
        h["job"] = {"id": "jw", "kind": "studio.wake", "state": "running", "error": None, "steps": []}
        return {"job_id": "jw"}

    def wake_done(self, ref: str) -> None:
        h = self.hubs[ref]
        h["state"] = "active"
        h["job"] = {**h["job"], "state": "succeeded"}

    swap = (0.0, 0.0)
    disk_free = 120.0

    def _machine_stats(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"ram_total_gb": 64.0, "swap": {"total_mb": self.swap[0], "used_mb": self.swap[1]}, "load": [1.5, 1.2, 1.0], "cpus": 10,
                "disk": {"total_gb": 460.0, "free_gb": self.disk_free},
                "studios": {"by_state": {"active": 1}, "realm_max": 3}, "machine": {"studios": 1, "max_studios": 40}}

    # ---------------------------------------------------------------- S6b/S7: trang Admin (cùng chữ ký op realm.* thật)
    estop_flags: dict[str, str] = {}

    def _estop_on(self, p: dict[str, Any]) -> dict[str, Any]:
        self.estop_flags = {**self.estop_flags, p["scope"]: "mine"}
        return {"on": True, "scope": p["scope"], "studios": 1}

    def _estop_off(self, p: dict[str, Any]) -> dict[str, Any]:
        if self.estop_flags.get(p["scope"]) == "other":
            raise AdmindError("forbidden", "ESTOP do nơi khác bật")
        self.estop_flags = {k: v for k, v in self.estop_flags.items() if k != p["scope"]}
        return {"on": False, "scope": p["scope"], "studios": 0}

    def _estop_status(self, p: dict[str, Any]) -> dict[str, Any]:
        m = self.estop_flags.get("machine")
        return {"machine": {"on": m is not None, "mine": m == "mine", "reason_code": "other" if m else None, "since": None},
                "realm": {"own": int("realm" in self.estop_flags), "other": 0, "studios": len(self.hubs)}}

    claude: list[dict[str, Any]] = []

    def _claude_list(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(c) for c in self.claude]

    def _claude_add(self, p: dict[str, Any]) -> dict[str, Any]:
        aid = f"ca_{len(self.claude) + 1:016x}"
        self.claude = [*self.claude, {"id": aid, "name": p["name"], "state": "unknown", "age_days": 0.0, "studio_ids": []}]
        return {"id": aid}

    def _claude_assign(self, p: dict[str, Any]) -> dict[str, Any]:
        if not any(c["id"] == p["account_id"] for c in self.claude):
            raise AdmindError("not_found", "không có")
        return {"studio_id": p["studio_id"], "account_id": p["account_id"]}

    def _infra(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"zone": "example.com", "portal_host": "hub.example.com", "tunnel_id": "t", "tunnel_label": "com.cfharness.tunnel.tt",
                "ingress_path": "/x/ingress.yml", "ingress_ok": True, "portal_on_tunnel": True, "versions": {"0.2.45": 1}, "to_move": 1,
                "hosts": [{"studio_id": "st_aaaaaaaaaa", "fqdn": "cu.example.com", "on_realm_tunnel": False, "in_shared_tunnel": True, "version": "0.2.45",
                           "commands": ["cloudflared tunnel route dns --overwrite-dns t cu.example.com"]}]}

    scan: list[dict[str, Any]] = []

    def _import_scan(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(s) for s in self.scan]

    def _import_existing(self, p: dict[str, Any]) -> dict[str, Any]:
        c = next((s for s in self.scan if s["os_user"] == p["os_user"]), None)
        if c is None:
            raise AdmindError("forbidden", "không thuộc hệ")
        self.scan = [s for s in self.scan if s["os_user"] != p["os_user"]]
        self.n += 1
        self.hubs[p["studio_id"]] = {"state": "active", "hub_id": "fedcba9876543210", "name": c.get("full_name") or "", "job": None}
        return {"studio_id": p["studio_id"], "host": c["host"], "email": c["email"], "full_name": c["full_name"], "state": c["state"],
                "hub_id": "fedcba9876543210"}

    def _portal_enable(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"studio_id": p["studio_id"], "kid": "k", "hub_id": self.hubs.get(p["studio_id"], {}).get("hub_id") or HUB_ID,
                "web_port": 8731}

    def _studio_suspend(self, p: dict[str, Any]) -> dict[str, Any]:
        self.hubs[p["studio_id"]]["state"] = "suspended"
        return {"job_id": "jx"}

    def _studio_resume(self, p: dict[str, Any]) -> dict[str, Any]:
        self.hubs[p["studio_id"]]["state"] = "active"
        return {"job_id": "jr"}

    def _studio_delete(self, p: dict[str, Any]) -> dict[str, Any]:
        assert set(p) == {"studio_id"}, p  # xác nhận bằng tên ở portal, admind chỉ nhận ID
        h = self.hubs[p["studio_id"]]
        h["state"] = "deleting"
        return {"job_id": "jd"}


class _Hubs(dict):
    """dict theo studio_id; khoá `hN` = Studio thứ N (theo thứ tự thêm)."""

    def _k(self, k: str) -> str:
        if isinstance(k, str) and k[:1] == "h" and k[1:].isdigit():
            return list(self.keys())[int(k[1:]) - 1]
        return k

    def __getitem__(self, k: str) -> Any:
        return super().__getitem__(self._k(k))

    def get(self, k: str, default: Any = None) -> Any:  # type: ignore[override]
        try:
            return self[k]
        except (KeyError, IndexError):
            return default


class FakeTurnstile:
    def __init__(self) -> None:
        self.ok = True
        self.seen: list[dict[str, Any]] = []

    def http(self, method: str, url: str, data: Any, headers: Any) -> tuple[int, bytes]:
        self.seen.append(dict(data or {}))
        return 200, json.dumps({"success": self.ok and data.get("response") == "pass", "hostname": "hub.example.com"}).encode()


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Portal:
    """Một hệ `tt` thử: store + service + app + TestClient (https://hub.example.com, không theo redirect)."""

    def __init__(self, root: Path, *, google: bool = True, mail: bool = True, turnstile: bool = False, admind: Any = None,
                 clock: Clock | None = None) -> None:
        (root / "etc" / "realms").mkdir(parents=True, exist_ok=True)
        (root / "etc" / "realms" / "tt.yml").write_text(TT_YAML, encoding="utf-8")
        self.cfg = RC.load("tt")
        self.paths = RealmPaths.of("tt")
        ensure_handoff_key(self.paths)
        self.clock = clock or Clock()
        self.store = PortalStore.open(self.paths, clock=self.clock)
        self.admind = admind if admind is not None else FakeAdmind()
        self.mailer = MemoryMailer(enabled=mail)
        self.svc = PortalService(self.cfg, self.store, admind=self.admind, mailer=self.mailer, clock=self.clock)
        self.google = FakeGoogle(clock=self.clock)
        if google:
            self.store.set_setting("google.client_id", CLIENT_ID)
            self.svc.vault.set("google.client_secret", "gsecret")
        self.ts = FakeTurnstile()
        if turnstile:
            self.store.set_setting("turnstile.site_key", "sitekey")
            self.svc.vault.set("turnstile.secret", "tsecret")
        oidc = GoogleOidc(client_id=lambda: self.svc.setting("google.client_id"), client_secret=lambda: self.svc.secret("google.client_secret"),
                          redirect_uri=ORIGIN + "/auth/google/callback", states=self.store, http=self.google.http, clock=self.clock,
                          auth_endpoint="https://idp.test/auth", token_endpoint="https://idp.test/token", jwks_uri="https://idp.test/certs")
        ts = Turnstile(site_key=lambda: self.svc.setting("turnstile.site_key"), secret=lambda: self.svc.secret("turnstile.secret"),
                       http=self.ts.http)
        self.web = PortalWeb(self.svc, oidc=oidc, turnstile=ts, background=False)
        self.app = self.web.build()
        self.c = self.client()

    def client(self, base: str = ORIGIN) -> TestClient:
        return TestClient(self.app, base_url=base, follow_redirects=False)

    def close(self) -> None:
        self.store.close()

    # ---------------------------------------------------------------- tiện ích HTTP
    @staticmethod
    def csrf_of(html: str) -> str:
        m = re.search(r'name="csrf" value="([^"]+)"', html)
        assert m, "không có csrf trong trang"
        return m.group(1)

    def csrf(self, path: str = "/login", c: TestClient | None = None) -> str:
        r = (c or self.c).get(path)
        assert r.status_code == 200, (path, r.status_code)
        return self.csrf_of(r.text)

    def post(self, path: str, data: dict[str, Any], *, csrf_from: str | None = None, c: TestClient | None = None,
             origin: str | None = ORIGIN, headers: dict[str, str] | None = None) -> Any:
        c = c or self.c
        d = dict(data)
        if "csrf" not in d:
            d["csrf"] = self.csrf(csrf_from or path, c)
        h = {"origin": origin} if origin else {}
        h.update(headers or {})
        return c.post(path, data=d, headers=h)

    # ---------------------------------------------------------------- dữ liệu
    def password_account(self, username: str = "lan.anh", pw: str = "mat-khau-rat-dai-123", *, must_change: bool = False,
                         email: str | None = "lan@example.org", name: str = "Lê Lan Anh") -> dict[str, Any]:
        from cfharness.portal import security as S
        from cfharness.realm import ids

        aid = ids.new_account_id()
        self.store.exec("INSERT INTO accounts(id, username, email, name, kind, pw_hash, must_change_pw, state, created_by, created_at) "
                        "VALUES (?,?,?,?,'password',?,?,'active','admin',?)",
                        (aid, username, email, name, S.hash_password(pw), int(must_change), self.clock()))
        return self.svc.account(aid) or {}

    def login(self, username: str = "lan.anh", pw: str = "mat-khau-rat-dai-123", c: TestClient | None = None) -> Any:
        return self.post("/login", {"username": username, "password": pw}, c=c)

    def google_login(self, *, sub: str, email: str, verified: Any = True, name: str = "Người Google", c: TestClient | None = None,
                     **extra: Any) -> Any:
        c = c or self.c
        r = c.get("/auth/google/start")
        assert r.status_code == 303, r.text
        q = parse_qs(urlsplit(r.headers["location"]).query)
        state, nonce = q["state"][0], q["nonce"][0]
        self.google.next_claims = self.google.claims(sub=sub, email=email, nonce=nonce, verified=verified, name=name, **extra)
        return c.get("/auth/google/callback", params={"state": state, "code": "abc"})
