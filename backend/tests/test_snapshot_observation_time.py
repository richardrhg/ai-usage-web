"""讀儀表板時，快取的快照必須以「實際取得的時間」參與趨勢與燃燒率計算，不能被當成現在的新樣本。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.analytics import HistorySample, enrich_provider_with_history
from app.config import Settings
from app.database import Database
from app.main import create_app
from app.schemas import ProviderId, ProviderUsageOut, UsageWindowOut

HOUR = 3600


def _usage(provider: ProviderId, percent: float, reset_epoch: int) -> ProviderUsageOut:
    return ProviderUsageOut(
        id=provider,
        name=provider.title(),
        ok=True,
        windows=[
            UsageWindowOut(
                label="Session (5h)",
                kind="session",
                win="5h",
                percent=percent,
                reset_epoch=reset_epoch,
            )
        ],
    )


def test_enrich_anchors_projection_at_observation_time() -> None:
    observed_at = 1_795_700_000  # 「10 點」取得 80%
    reset_at = observed_at + 5 * HOUR
    history = {
        "session:5h": [
            HistorySample(recorded_at=observed_at - HOUR, percent=70.0, reset_epoch=reset_at),
            HistorySample(recorded_at=observed_at, percent=80.0, reset_epoch=reset_at),
        ]
    }

    enriched = enrich_provider_with_history(
        _usage("claude", 80.0, reset_at), history, observed_at=observed_at
    )
    win = enriched.windows[0]

    assert win.burn_rate_per_hour == 10.0
    assert win.projected_exhaustion_at == observed_at + 2 * HOUR  # 剩 20%，每小時 10%
    assert win.will_exhaust_before_reset is True
    assert [p.t for p in win.trend_points] == [observed_at - HOUR, observed_at]


def test_dashboard_read_does_not_treat_stale_snapshot_as_a_new_sample(tmp_path: Path) -> None:
    """10 點取得 80%，之後一小時都沒有新的抓取；11 點讀儀表板不能憑空多出一筆「11 點 80%」。"""

    async def _run() -> None:
        cfg = Settings(
            db_path=tmp_path / "stale.db",
            secret_key="stale-snapshot-secret-key",
            enable_background_poller=False,
        )
        app = create_app(cfg)
        async with app.router.lifespan_context(app):
            db: Database = app.state.db
            svc = app.state.usage_service
            user_id = int(db.create_user("alice", "hash")["id"])

            read_at = int(time.time())  # 「11 點」
            stale_at = read_at - HOUR  # 「10 點」：Claude 最後一次成功抓取
            fresh_at = read_at - 60  # Codex 一分鐘前才抓過
            reset_at = stale_at + 5 * HOUR

            for provider in ("claude", "codex"):
                db.upsert_credential(
                    user_id=user_id,
                    provider=provider,
                    access_token=f"{provider}_at",
                    refresh_token=f"{provider}_rt",
                    expires_at=read_at + 2 * HOUR,
                )

            # Claude：9 點 70%、10 點 80%，之後沒有任何新資料。
            db.record_usage_history(
                user_id, _usage("claude", 70.0, reset_at), stale_at - HOUR, min_interval_seconds=0
            )
            db.record_usage_history(
                user_id, _usage("claude", 80.0, reset_at), stale_at, min_interval_seconds=0
            )
            db.upsert_usage_snapshot(user_id, _usage("claude", 80.0, reset_at), stale_at)

            # Codex：資料是新的，用來確認每個平台各自用自己的快照時間。
            db.record_usage_history(
                user_id, _usage("codex", 20.0, reset_at), fresh_at - HOUR, min_interval_seconds=0
            )
            db.record_usage_history(
                user_id, _usage("codex", 30.0, reset_at), fresh_at, min_interval_seconds=0
            )
            db.upsert_usage_snapshot(user_id, _usage("codex", 30.0, reset_at), fresh_at)

            dash = await svc.get_dashboard_for_user(user_id)
            by_id = {p.id: p for p in dash.providers}

            claude = by_id["claude"].windows[0]
            # 趨勢線停在最後一次真正的觀測（10 點），沒有被接上一筆「現在」的樣本。
            assert [p.t for p in claude.trend_points] == [stale_at - HOUR, stale_at]
            # 燃燒率照 9 點→10 點的實際變化算（10%/小時），沒有被一筆假的持平樣本壓成 5%。
            assert claude.burn_rate_per_hour == 10.0
            # 耗盡時間從 10 點起算（12 點），不是從讀取當下起算（會變成 15 點）。
            assert claude.projected_exhaustion_at == stale_at + 2 * HOUR
            assert claude.will_exhaust_before_reset is True

            codex = by_id["codex"].windows[0]
            assert [p.t for p in codex.trend_points] == [fresh_at - HOUR, fresh_at]
            assert codex.burn_rate_per_hour == 10.0
            assert codex.projected_exhaustion_at == fresh_at + 7 * HOUR

            # 回應的 fetched_at 仍是所有快照裡最新的那一筆。
            assert dash.fetched_at == fresh_at

    asyncio.run(_run())
