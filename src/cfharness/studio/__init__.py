"""Studio (plan-studio-portal): phía HUB của cổng đăng nhập — nhận token handoff của portal, sổ thành viên, entitlements.

S2: `handoff.py` (kiểm token Ed25519 THUẦN + cache jti), `service.py` (`hub.studio`), `rpc.py` (RPC/CLI `studio.*`).
Chi tiết: `docs/dev-notes/studio-s2.md`.
"""
