"""帳單來源範圍（Organization／Account／API Key）的回歸測試。

OpenAI Organization API、Anthropic Admin API、OpenRouter 的 /activity 回的都是「整個組織／帳號」的帳，
不是呼叫那把金鑰自己的用量。同一個計費主體綁了幾把金鑰，帳單都只能計一次。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.database import Database, DuplicateCostApiKeyError
from app.main import create_app

TODAY = date(2026, 11, 20)
TODAY_ISO = TODAY.isoformat()
TODAY_EPOCH = int(datetime(TODAY.year, TODAY.month, TODAY.day, tzinfo=timezone.utc).timestamp())

# 金鑰 → 所屬組織／帳號，以及該計費主體當天的帳單金額（美元）。
OPENAI_ORGS = {
    "sk-admin-orgA-key1": ("org-AAA", 100.0),
    "sk-admin-orgA-key2": ("org-AAA", 100.0),
    "sk-admin-orgB-key1": ("org-BBB", 40.0),
}
ANTHROPIC_ORGS = {
    "sk-ant-admin-orgX-key1": ("anthropic-org-X", 30.0),
    "sk-ant-admin-orgX-key2": ("anthropic-org-X", 30.0),
}
OPENROUTER_ACCOUNTS = {
    # 管理金鑰：/activity 回的是帳號層級的活動。
    "sk-or-mgmt-acct1-key1": ("user_acct1", 12.0),
    "sk-or-mgmt-acct1-key2": ("user_acct1", 12.0),
}
OPENROUTER_PLAIN_KEYS = {
    # 一般金鑰：/activity 不能用，只拿得到這把金鑰自己的用量。
    "sk-or-plain-key1": 3.0,
    "sk-or-plain-key2": 5.0,
}


class FakeUpstream:
    def __init__(self) -> None:
        self.openai_org_endpoint_available = True
        self.identity_endpoints_available = True
        self.identity_calls = 0

    async def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url).split("?", 1)[0]
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        x_api_key = request.headers.get("x-api-key", "")

        # ── OpenAI ──
        if url == "https://api.openai.com/v1/organization":
            self.identity_calls += 1
            if not (self.identity_endpoints_available and self.openai_org_endpoint_available):
                return httpx.Response(404)
            return httpx.Response(200, json={"object": "organization", "id": OPENAI_ORGS[bearer][0]})
        if url == "https://api.openai.com/v1/organization/projects":
            self.identity_calls += 1
            if not self.identity_endpoints_available:
                return httpx.Response(403)
            org_id = OPENAI_ORGS[bearer][0]
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": f"proj_{org_id}_newer", "created_at": 1_750_000_000},
                        {"id": f"proj_{org_id}_default", "created_at": 1_700_000_000},
                    ],
                    "has_more": False,
                },
            )
        if url == "https://api.openai.com/v1/organization/usage/completions":
            return httpx.Response(200, json={"data": [], "has_more": False})
        if url == "https://api.openai.com/v1/organization/costs":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "start_time": TODAY_EPOCH,
                            "results": [
                                {
                                    "line_item": "gpt-4.1-2025-04-14",
                                    "amount": {"value": OPENAI_ORGS[bearer][1], "currency": "usd"},
                                }
                            ],
                        }
                    ],
                    "has_more": False,
                },
            )

        # ── Anthropic ──
        if url == "https://api.anthropic.com/v1/organizations/me":
            self.identity_calls += 1
            if not self.identity_endpoints_available:
                return httpx.Response(404)
            return httpx.Response(
                200, json={"type": "organization", "id": ANTHROPIC_ORGS[x_api_key][0], "name": "X"}
            )
        if url == "https://api.anthropic.com/v1/organizations/usage_report/messages":
            return httpx.Response(200, json={"data": [], "has_more": False})
        if url == "https://api.anthropic.com/v1/organizations/cost_report":
            cents = ANTHROPIC_ORGS[x_api_key][1] * 100
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "starting_at": f"{TODAY_ISO}T00:00:00Z",
                            "results": [
                                {
                                    "description": "Claude Sonnet 4 Usage",
                                    "amount": str(cents),
                                    "currency": "USD",
                                }
                            ],
                        }
                    ],
                    "has_more": False,
                },
            )

        # ── OpenRouter ──
        if url == "https://openrouter.ai/api/v1/activity":
            if bearer not in OPENROUTER_ACCOUNTS:
                return httpx.Response(403, json={"error": "Only management keys can perform this operation"})
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date": TODAY_ISO,
                            "model": "deepseek/deepseek-r1",
                            "prompt_tokens": 1000,
                            "completion_tokens": 500,
                            "usage": OPENROUTER_ACCOUNTS[bearer][1],
                        }
                    ]
                },
            )
        if url == "https://openrouter.ai/api/v1/key":
            self.identity_calls += 1
            if not self.identity_endpoints_available:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "organization_id": None,
                        "creator_user_id": OPENROUTER_ACCOUNTS[bearer][0],
                        "workspace_id": "ws-default",
                        "is_management_key": True,
                    }
                },
            )
        if url == "https://openrouter.ai/api/v1/auth/key":
            return httpx.Response(200, json={"data": {"usage_daily": OPENROUTER_PLAIN_KEYS[bearer]}})

        return httpx.Response(404, text=f"Unhandled URL: {url}")


async def _with_app(tmp_path: Path, upstream: FakeUpstream, body: Any) -> None:
    cfg = Settings(
        db_path=tmp_path / "billing_scope.db",
        secret_key="billing-scope-secret",
        enable_background_poller=False,
    )
    app = create_app(cfg, http_transport=httpx.MockTransport(upstream.handle))
    async with app.router.lifespan_context(app):
        db: Database = app.state.db
        user_id = int(db.create_user("alice", "hash")["id"])
        await body(db, app.state.cost_service, user_id)


def _add_key(db: Database, user_id: int, provider: str, raw_key: str, label: str) -> int:
    key_out, _ = db.create_cost_api_key(
        user_id=user_id, provider=provider, label=label, raw_api_key=raw_key  # type: ignore[arg-type]
    )
    return key_out.id


async def _sync(svc: Any, user_id: int, **kwargs: Any) -> Any:
    result = await svc.sync_user_costs(user_id, bypass_cooldown=True, today=TODAY, **kwargs)
    assert result.key_errors == {}
    return result.summary


def test_two_admin_keys_of_the_same_openai_org_are_billed_once(tmp_path: Path) -> None:
    """審查舉的例子：同一個組織綁兩把 Admin Key，各回 100 美元，系統必須顯示 100 而不是 200。"""

    async def body(db: Database, svc: Any, user_id: int) -> None:
        key1 = _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "Org A 主要金鑰")
        key2 = _add_key(db, user_id, "openai_org", "sk-admin-orgA-key2", "Org A 備用金鑰")
        db.upsert_monthly_budget(user_id, 150.0, today=TODAY)

        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 100.0
        assert summary.budget.month_to_date_usd == 100.0
        assert summary.budget.utilization_pct == pytest.approx(66.7, abs=0.1)

        # 再同步幾次也不會變（冪等）。
        summary = await _sync(svc, user_id, group_by="key")
        assert summary.totals.cost_usd == 100.0
        # 整個組織的帳只記在最早綁定的那把金鑰底下。
        assert [(g.key_id, g.cost_usd) for g in summary.groups] == [(key1, 100.0)]

        # 另一個組織的金鑰是不同的計費主體，照常相加。
        _add_key(db, user_id, "openai_org", "sk-admin-orgB-key1", "Org B")
        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 140.0

        # 刪掉記帳的那把金鑰：帳單交給同組織的另一把，不會消失也不會變兩倍。
        assert db.delete_cost_api_key(user_id, key1) is True
        after_delete = svc.get_summary_for_user(user_id, group_by="key", today=TODAY)
        assert after_delete.totals.cost_usd == 140.0
        assert (key2, 100.0) in [(g.key_id, g.cost_usd) for g in after_delete.groups]
        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 140.0

    asyncio.run(_with_app(tmp_path, FakeUpstream(), body))


def test_duplicates_stored_before_the_fix_are_cleaned_up_on_next_sync(tmp_path: Path) -> None:
    async def body(db: Database, svc: Any, user_id: int) -> None:
        key1 = _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "Org A 主要金鑰")
        key2 = _add_key(db, user_id, "openai_org", "sk-admin-orgA-key2", "Org A 備用金鑰")

        # 修正前的資料：兩把金鑰底下各存了一份同樣的組織帳單。
        from app.database import DailyCostRecord

        legacy = [DailyCostRecord(TODAY_ISO, "openai", "gpt-4.1-2025-04-14", 0, 0, 0, 100.0)]
        db.upsert_daily_cost_records(user_id=user_id, key_id=key1, records=legacy)
        db.upsert_daily_cost_records(user_id=user_id, key_id=key2, records=legacy)
        assert svc.get_summary_for_user(user_id, today=TODAY).totals.cost_usd == 200.0

        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 100.0

    asyncio.run(_with_app(tmp_path, FakeUpstream(), body))


def test_openai_org_identity_falls_back_to_the_oldest_project(tmp_path: Path) -> None:
    upstream = FakeUpstream()
    upstream.openai_org_endpoint_available = False

    async def body(db: Database, svc: Any, user_id: int) -> None:
        _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "A1")
        _add_key(db, user_id, "openai_org", "sk-admin-orgA-key2", "A2")
        _add_key(db, user_id, "openai_org", "sk-admin-orgB-key1", "B1")

        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 140.0

        ids = {k.label: k.billing_account_id for k in db.list_decrypted_cost_api_keys(user_id)}
        assert ids["A1"] == ids["A2"] == "oldest-project:proj_org-AAA_default"
        assert ids["B1"] == "oldest-project:proj_org-BBB_default"

    asyncio.run(_with_app(tmp_path, upstream, body))


def test_same_anthropic_org_and_same_openrouter_account_are_billed_once(tmp_path: Path) -> None:
    async def body(db: Database, svc: Any, user_id: int) -> None:
        _add_key(db, user_id, "anthropic_admin", "sk-ant-admin-orgX-key1", "Ant 1")
        _add_key(db, user_id, "anthropic_admin", "sk-ant-admin-orgX-key2", "Ant 2")
        _add_key(db, user_id, "openrouter", "sk-or-mgmt-acct1-key1", "OR 管理 1")
        _add_key(db, user_id, "openrouter", "sk-or-mgmt-acct1-key2", "OR 管理 2")

        summary = await _sync(svc, user_id)
        by_provider = {g.group_key: g.cost_usd for g in summary.groups}
        assert by_provider == {"anthropic": 30.0, "openrouter": 12.0}
        assert summary.totals.cost_usd == 42.0

    asyncio.run(_with_app(tmp_path, FakeUpstream(), body))


def test_api_key_scoped_usage_is_still_summed_per_key(tmp_path: Path) -> None:
    """OpenRouter 一般金鑰回的是「這把金鑰自己」的用量，兩把要相加，不能被當成重複。"""

    async def body(db: Database, svc: Any, user_id: int) -> None:
        _add_key(db, user_id, "openrouter", "sk-or-plain-key1", "專案甲")
        _add_key(db, user_id, "openrouter", "sk-or-plain-key2", "專案乙")

        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 8.0

        scopes = {k.billing_scope for k in db.list_decrypted_cost_api_keys(user_id)}
        assert scopes == {"api_key"}

    asyncio.run(_with_app(tmp_path, FakeUpstream(), body))


def test_billing_identity_is_resolved_once_and_unknown_identity_never_merges(
    tmp_path: Path,
) -> None:
    upstream = FakeUpstream()

    async def body(db: Database, svc: Any, user_id: int) -> None:
        _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "A1")
        await _sync(svc, user_id)
        calls_after_first = upstream.identity_calls
        assert calls_after_first == 1
        await _sync(svc, user_id)
        # 組織 ID 認出來之後存在金鑰上，之後同步不必再問上游。
        assert upstream.identity_calls == calls_after_first

        # 上游不肯回組織 ID 時無法判斷是否同一個組織：不合併（寧可各自計，也不能把不同組織的帳吃掉）。
        upstream.identity_endpoints_available = False
        _add_key(db, user_id, "openai_org", "sk-admin-orgB-key1", "B1")
        summary = await _sync(svc, user_id)
        assert summary.totals.cost_usd == 140.0
        unknown = [k for k in db.list_decrypted_cost_api_keys(user_id) if k.label == "B1"][0]
        assert unknown.billing_scope == "organization"
        assert unknown.billing_account_id is None

    asyncio.run(_with_app(tmp_path, upstream, body))


def test_binding_the_same_key_twice_is_rejected(tmp_path: Path) -> None:
    async def body(db: Database, svc: Any, user_id: int) -> None:
        _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "第一次")
        with pytest.raises(DuplicateCostApiKeyError):
            _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "第二次")
        assert len(db.list_cost_api_keys(user_id)) == 1

        # 別的使用者綁同一把金鑰不受影響（各看各的帳）。
        other_id = int(db.create_user("bob", "hash")["id"])
        _add_key(db, other_id, "openai_org", "sk-admin-orgA-key1", "Bob 的")

    asyncio.run(_with_app(tmp_path, FakeUpstream(), body))


def test_existing_database_gets_billing_scope_columns(tmp_path: Path) -> None:
    """已經用舊版建好的資料庫，啟動時要自動補上帳單範圍欄位。"""
    import sqlite3

    from app.crypto import CredentialCipher

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE cost_api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            label TEXT NOT NULL,
            encrypted_key TEXT NOT NULL,
            masked_key TEXT NOT NULL,
            key_hash TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            last_synced_at INTEGER,
            last_error TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    db = Database(db_path, CredentialCipher("legacy-secret"))
    user_id = int(db.create_user("alice", "hash")["id"])
    _add_key(db, user_id, "openai_org", "sk-admin-orgA-key1", "A1")
    [key] = db.list_decrypted_cost_api_keys(user_id)
    assert key.billing_scope is None and key.billing_account_id is None
