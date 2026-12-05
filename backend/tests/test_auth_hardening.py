"""遠端多人部署的安全預設、登入／註冊限流，以及 OAuth 綁定競態的回歸測試。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest

from app.config import Settings, load_settings
from app.database import Database
from app.main import create_app
from app.rate_limit import SlidingWindowLimiter

REPO_ROOT = Path(__file__).resolve().parents[2]


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = dict(
        db_path=tmp_path / "test.db",
        secret_key="unit-test-secret-key-xyz",
        enable_background_poller=False,
        # 測試走 http://testserver，Secure Cookie 不會被帶回來，所以明確關掉。
        cookie_secure=False,
        allow_registration=True,
    )
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _client(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://testserver",
    )


# ── 安全預設 ────────────────────────────────────────────────────────────────


def test_settings_default_to_secure_cookie_and_closed_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("COOKIE_SECURE", "ALLOW_REGISTRATION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AI_USAGE_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AI_USAGE_DB_PATH", raising=False)
    monkeypatch.setenv("APP_SECRET_KEY", "unit-test-secret-key-xyz")

    cfg = load_settings()
    assert cfg.cookie_secure is True
    assert cfg.allow_registration is False

    # 直接建構 Settings（不經環境變數）也必須是安全的那一邊。
    direct = Settings(db_path=tmp_path / "x.db", secret_key="k")
    assert direct.cookie_secure is True
    assert direct.allow_registration is False

    # 看不懂的值不能被當成「關掉保護」。
    monkeypatch.setenv("COOKIE_SECURE", "maybe")
    monkeypatch.setenv("ALLOW_REGISTRATION", "maybe")
    cfg = load_settings()
    assert cfg.cookie_secure is True
    assert cfg.allow_registration is False

    monkeypatch.setenv("COOKIE_SECURE", "0")
    monkeypatch.setenv("ALLOW_REGISTRATION", "1")
    cfg = load_settings()
    assert cfg.cookie_secure is False
    assert cfg.allow_registration is True


def test_docker_compose_defaults_are_not_publicly_exposed() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    port_lines = re.findall(r'^\s*-\s*"([^"]*:8080)"\s*$', compose, flags=re.MULTILINE)
    assert port_lines, "找不到容器 8080 的 port 對應"
    for mapping in port_lines:
        # 沒指定主機 IP 的 "8080:8080" 會綁到 0.0.0.0，等於直接對外開放。
        assert mapping.startswith("${BIND_ADDRESS:-127.0.0.1}:"), mapping

    assert "COOKIE_SECURE=${COOKIE_SECURE:-1}" in compose
    assert "ALLOW_REGISTRATION=${ALLOW_REGISTRATION:-0}" in compose


def test_session_cookie_carries_secure_flag_by_default(tmp_path: Path) -> None:
    async def _run() -> None:
        app = create_app(_settings(tmp_path, cookie_secure=True))
        async with app.router.lifespan_context(app):
            async with _client(app) as client:
                res = await client.post(
                    "/api/auth/register",
                    json={"username": "alice", "password": "password123"},
                )
                assert res.status_code == 200
                set_cookie = res.headers["set-cookie"].lower()
                assert "secure" in set_cookie
                assert "httponly" in set_cookie

    asyncio.run(_run())


# ── 註冊關閉時只允許第一個帳號 ───────────────────────────────────────────────


def test_closed_registration_only_allows_the_first_account(tmp_path: Path) -> None:
    async def _run() -> None:
        app = create_app(_settings(tmp_path, allow_registration=False))
        async with app.router.lifespan_context(app):
            async with _client(app) as first, _client(app) as stranger:
                # 全新部署：還沒有任何帳號，前端要看得到註冊入口。
                me = (await first.get("/api/auth/me")).json()
                assert me["authenticated"] is False
                assert me["allow_registration"] is True

                created = await first.post(
                    "/api/auth/register",
                    json={"username": "owner", "password": "password123"},
                )
                assert created.status_code == 200
                assert created.json()["allow_registration"] is False

                # 第一個帳號建好之後，其他人就不能再註冊。
                assert (await stranger.get("/api/auth/me")).json()["allow_registration"] is False
                blocked = await stranger.post(
                    "/api/auth/register",
                    json={"username": "stranger", "password": "password123"},
                )
                assert blocked.status_code == 403

                db: Database = app.state.db
                assert db.count_users() == 1
                assert db.get_user_by_username("stranger") is None

    asyncio.run(_run())


def test_first_account_insert_is_atomic(tmp_path: Path) -> None:
    """兩個請求同時搶第一個帳號時，資料庫層只能讓一個成功。"""

    async def _run() -> None:
        app = create_app(_settings(tmp_path, allow_registration=False))
        async with app.router.lifespan_context(app):
            db: Database = app.state.db
            assert db.create_user("first", "hash", only_if_no_users=True) is not None
            assert db.create_user("second", "hash", only_if_no_users=True) is None
            assert db.count_users() == 1

    asyncio.run(_run())


# ── 登入／註冊限流 ──────────────────────────────────────────────────────────


def test_login_is_rate_limited_after_repeated_failures(tmp_path: Path) -> None:
    async def _run() -> None:
        app = create_app(_settings(tmp_path, login_max_failures=3))
        async with app.router.lifespan_context(app):
            async with _client(app) as client:
                for name in ("alice", "bob"):
                    res = await client.post(
                        "/api/auth/register",
                        json={"username": name, "password": "correct-password"},
                    )
                    assert res.status_code == 200
                await client.post("/api/auth/logout")

                for _ in range(3):
                    bad = await client.post(
                        "/api/auth/login",
                        json={"username": "alice", "password": "wrong-password"},
                    )
                    assert bad.status_code == 401

                # 超過門檻後，即使密碼正確也要等（大小寫不同的帳號名稱算同一個）。
                locked = await client.post(
                    "/api/auth/login",
                    json={"username": "ALICE", "password": "correct-password"},
                )
                assert locked.status_code == 429
                assert int(locked.headers["retry-after"]) > 0
                assert "set-cookie" not in locked.headers

                # 別的帳號不受影響（同一個 IP 的門檻是 3 倍，還沒到）。
                other = await client.post(
                    "/api/auth/login",
                    json={"username": "bob", "password": "correct-password"},
                )
                assert other.status_code == 200

    asyncio.run(_run())


def test_successful_login_clears_that_accounts_failure_count(tmp_path: Path) -> None:
    async def _run() -> None:
        app = create_app(_settings(tmp_path, login_max_failures=3))
        async with app.router.lifespan_context(app):
            async with _client(app) as client:
                await client.post(
                    "/api/auth/register",
                    json={"username": "alice", "password": "correct-password"},
                )
                for _ in range(2):
                    for _ in range(2):
                        bad = await client.post(
                            "/api/auth/login",
                            json={"username": "alice", "password": "wrong-password"},
                        )
                        assert bad.status_code == 401
                    good = await client.post(
                        "/api/auth/login",
                        json={"username": "alice", "password": "correct-password"},
                    )
                    assert good.status_code == 200

    asyncio.run(_run())


def test_login_failures_are_also_limited_per_source_ip(tmp_path: Path) -> None:
    """換著帳號名稱猜密碼（password spraying）也會被同一來源 IP 的門檻擋下。"""

    async def _run() -> None:
        app = create_app(_settings(tmp_path, login_max_failures=1))
        async with app.router.lifespan_context(app):
            async with _client(app) as client:
                for i in range(3):  # IP 門檻 = 1 × 3
                    bad = await client.post(
                        "/api/auth/login",
                        json={"username": f"nobody{i}", "password": "wrong-password"},
                    )
                    assert bad.status_code == 401
                blocked = await client.post(
                    "/api/auth/login",
                    json={"username": "someone-else", "password": "wrong-password"},
                )
                assert blocked.status_code == 429

    asyncio.run(_run())


def test_registration_is_rate_limited_per_source_ip(tmp_path: Path) -> None:
    async def _run() -> None:
        app = create_app(_settings(tmp_path, register_max_attempts=2))
        async with app.router.lifespan_context(app):
            async with _client(app) as client:
                for name in ("user1", "user2"):
                    ok = await client.post(
                        "/api/auth/register",
                        json={"username": name, "password": "password123"},
                    )
                    assert ok.status_code == 200
                blocked = await client.post(
                    "/api/auth/register",
                    json={"username": "user3", "password": "password123"},
                )
                assert blocked.status_code == 429
                assert int(blocked.headers["retry-after"]) > 0
                assert app.state.db.get_user_by_username("user3") is None

    asyncio.run(_run())


def test_sliding_window_limiter_expires_and_bounds_memory() -> None:
    now = [1000.0]
    limiter = SlidingWindowLimiter(2, 60, max_keys=3, clock=lambda: now[0])

    assert limiter.retry_after("a") == 0
    limiter.hit("a")
    assert limiter.retry_after("a") == 0
    now[0] += 10
    limiter.hit("a")
    assert limiter.retry_after("a") == 50  # 最早那次再過 50 秒才滑出視窗

    now[0] += 50
    assert limiter.retry_after("a") == 0  # 第一筆過期，又有一次額度

    limiter.reset("a")
    assert limiter.retry_after("a") == 0

    # key 數量有上限：塞進第 4 個 key 時會丟掉最舊的。
    for key in ("k1", "k2", "k3", "k4"):
        limiter.hit(key)
    assert len(limiter._events) <= 3

    # max_events <= 0 代表停用。
    disabled = SlidingWindowLimiter(0, 60)
    for _ in range(10):
        disabled.hit("x")
    assert disabled.retry_after("x") == 0


# ── OAuth 綁定競態 ──────────────────────────────────────────────────────────


class SlowExchangeUpstream:
    """授權碼為 slow_* 的換 Token 請求會卡住直到測試放行，用來製造「較舊的流程較晚完成」。"""

    def __init__(self) -> None:
        self.slow_started = asyncio.Event()
        self.slow_proceed = asyncio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://console.anthropic.com/v1/oauth/token":
            body = json.loads(request.content.decode())
            code = str(body.get("code"))
            if code.startswith("slow_"):
                self.slow_started.set()
                await self.slow_proceed.wait()
            return httpx.Response(
                200,
                json={
                    "access_token": f"at_{code}",
                    "refresh_token": f"rt_{code}",
                    "expires_in": 7200,
                    "account": {"email_address": f"{code}@claude.ai"},
                },
            )
        if url == "https://api.anthropic.com/api/oauth/usage":
            return httpx.Response(
                200,
                json={"five_hour": {"utilization": 10.0, "resets_at": "2026-11-26T12:00:00Z"}},
            )
        return httpx.Response(404, text=f"Unhandled mock URL: {url}")


async def _register(client: httpx.AsyncClient, username: str = "alice") -> int:
    res = await client.post(
        "/api/auth/register", json={"username": username, "password": "password123"}
    )
    assert res.status_code == 200
    return int(res.json()["user"]["id"])


def test_older_oauth_flow_finishing_late_cannot_overwrite_newer_binding(tmp_path: Path) -> None:
    async def _run() -> None:
        upstream = SlowExchangeUpstream()
        app = create_app(_settings(tmp_path), http_transport=httpx.MockTransport(upstream.handle))
        async with app.router.lifespan_context(app):
            db: Database = app.state.db
            async with _client(app) as client:
                user_id = await _register(client)

                # 較舊的流程 A：送出授權碼後卡在向 Anthropic 換 Token。
                flow_a = (await client.post("/api/oauth/claude/start")).json()
                task_a = asyncio.create_task(
                    client.post(
                        "/api/oauth/claude/complete",
                        json={"state_id": flow_a["state_id"], "code_input": "slow_old#s"},
                    )
                )
                await upstream.slow_started.wait()

                # 使用者改綁另一個帳號：較新的流程 B 先完成。
                flow_b = (await client.post("/api/oauth/claude/start")).json()
                done_b = await client.post(
                    "/api/oauth/claude/complete",
                    json={"state_id": flow_b["state_id"], "code_input": "fast_new#s"},
                )
                assert done_b.status_code == 200
                assert done_b.json()["account_label"] == "fast_new@claude.ai"

                # 流程 A 這時才換到 Token：必須被拒絕，而且不能動到 B 綁好的憑證。
                upstream.slow_proceed.set()
                done_a = await task_a
                assert done_a.status_code == 409

                stored = db.get_credential(user_id, "claude")
                assert stored is not None
                assert stored.access_token == "at_fast_new"
                assert stored.refresh_token == "rt_fast_new"
                assert stored.account_label == "fast_new@claude.ai"

                dash = (await client.get("/api/usage")).json()
                claude = next(c for c in dash["connections"] if c["provider"] == "claude")
                assert claude["account_label"] == "fast_new@claude.ai"

    asyncio.run(_run())


def test_restarting_a_flow_invalidates_the_previous_one(tmp_path: Path) -> None:
    async def _run() -> None:
        upstream = SlowExchangeUpstream()
        app = create_app(_settings(tmp_path), http_transport=httpx.MockTransport(upstream.handle))
        async with app.router.lifespan_context(app):
            async with _client(app) as client:
                user_id = await _register(client)
                flow_a = (await client.post("/api/oauth/claude/start")).json()
                flow_b = (await client.post("/api/oauth/claude/start")).json()

                stale = await client.post(
                    "/api/oauth/claude/complete",
                    json={"state_id": flow_a["state_id"], "code_input": "fast_old#s"},
                )
                assert stale.status_code == 400
                assert app.state.db.get_credential(user_id, "claude") is None

                # 另一個平台的流程不受影響；最新的流程照常完成。
                fresh = await client.post(
                    "/api/oauth/claude/complete",
                    json={"state_id": flow_b["state_id"], "code_input": "fast_new#s"},
                )
                assert fresh.status_code == 200

    asyncio.run(_run())


def test_same_flow_submitted_twice_binds_exactly_once(tmp_path: Path) -> None:
    async def _run() -> None:
        upstream = SlowExchangeUpstream()
        app = create_app(_settings(tmp_path), http_transport=httpx.MockTransport(upstream.handle))
        async with app.router.lifespan_context(app):
            db: Database = app.state.db
            async with _client(app) as client:
                user_id = await _register(client)
                flow = (await client.post("/api/oauth/claude/start")).json()

                slow = asyncio.create_task(
                    client.post(
                        "/api/oauth/claude/complete",
                        json={"state_id": flow["state_id"], "code_input": "slow_dup#s"},
                    )
                )
                await upstream.slow_started.wait()
                fast = await client.post(
                    "/api/oauth/claude/complete",
                    json={"state_id": flow["state_id"], "code_input": "fast_dup#s"},
                )
                assert fast.status_code == 200

                upstream.slow_proceed.set()
                assert (await slow).status_code == 409
                stored = db.get_credential(user_id, "claude")
                assert stored is not None and stored.access_token == "at_fast_dup"

    asyncio.run(_run())


def test_disconnect_during_inflight_binding_is_not_undone(tmp_path: Path) -> None:
    async def _run() -> None:
        upstream = SlowExchangeUpstream()
        app = create_app(_settings(tmp_path), http_transport=httpx.MockTransport(upstream.handle))
        async with app.router.lifespan_context(app):
            db: Database = app.state.db
            async with _client(app) as client:
                user_id = await _register(client)
                flow = (await client.post("/api/oauth/claude/start")).json()
                pending = asyncio.create_task(
                    client.post(
                        "/api/oauth/claude/complete",
                        json={"state_id": flow["state_id"], "code_input": "slow_late#s"},
                    )
                )
                await upstream.slow_started.wait()

                # 使用者在換 Token 的等待期間按了中斷連結。
                assert (await client.delete("/api/oauth/claude")).status_code == 200

                upstream.slow_proceed.set()
                assert (await pending).status_code == 409
                assert db.get_credential(user_id, "claude") is None

    asyncio.run(_run())
