from __future__ import annotations

from datetime import datetime
from pathlib import Path

from src.artifact_store import ArtifactStore


def test_sms_cost_parses_hero_getatext_and_hero_fallback(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()
    log_dir.mkdir()
    today = datetime.now().strftime("%Y-%m-%d")
    acct_id = "0752fd14a3e83c347cec7a98"
    (log_dir / f"codex-{acct_id}-d56b66fc-a1.log").write_text(
        f"{today} 17:51:48,419 [INFO] [SMS:Getatext] acquired country=US price=0.20 action=getNumber activation_id=gt-1\n"
        f"{today} 17:52:00,000 [WARNING] [Codex] 号码 +15551234567 在 30s 内未收到短信，取消换号\n"
        f"{today} 17:52:21,194 [INFO] [SMS:HeroFallback] acquired country=54 max_price=0.14 activation_id=1301164511\n"
        f"{today} 17:52:37,768 [INFO] [SMS:HeroFallback] 第 7 轮收到验证码 activation_id=1301164511\n"
        f"{today} 17:52:39,931 [INFO] [Codex] 手机号验证通过\n",
        encoding="utf-8",
    )

    store = ArtifactStore(data_dir, log_dir)
    stats = store.sms_statistics()
    summary = stats["summary"]
    assert summary["numbers_acquired"] == 2
    assert summary["codes_received"] == 1
    assert summary["verified"] == 1
    # Getatext timed out (refunded $0), only HeroFallback ($0.14) was charged
    assert summary["actual_cost"] == "0.14"
    assert summary["today_cost"] == "0.14"
    assert summary["today_verified"] == 1
    assert summary["cost_per_verified"] == "0.14"

    prov_map = {p["provider"]: p for p in stats["providers"]}
    assert "hero_fallback" in prov_map
    assert prov_map["hero_fallback"]["verified"] == 1
    assert prov_map["hero_fallback"]["actual_cost"] == "0.14"

    cached_summary, by_acct = store.sms_cost_cache()
    assert cached_summary["today_cost"] == "0.14"
    assert acct_id in by_acct
    assert abs(by_acct[acct_id]["sms_cost_usd"] - 0.14) < 1e-6
    assert by_acct[acct_id]["sms_attempts"] == 2
