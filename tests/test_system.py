"""外部APIを使わずに、チェック機能と編集部の一連の流れを検証する。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from aiedit import checks, collect_hyperliquid, line, llm, pipeline, store, xapi
from aiedit.common import settings


@pytest.fixture(autouse=True)
def _traders_key(monkeypatch):
    # 上位トレーダーのアドレスの暗号化に使う鍵（本番は GitHub Secrets の値から作る）
    monkeypatch.setenv("TRADERS_KEY", "test-key")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-26T01:20:00+00:00")  # 10:20 JST（月曜）
    monkeypatch.delenv("BOT_ENABLED", raising=False)
    monkeypatch.setenv("APPROVAL_MODE", "approval")  # 承認制の動きを確かめるテストが多いので、既定は承認制で動かす（本番の設定は auto）
    settings.cache_clear()
    sent = []
    monkeypatch.setattr(line, "push", lambda msgs, **k: sent.append(msgs) or True)
    return sent


FACTS = {
    "f1": {"id": "f1", "key": "hl:BTC:funding_extreme", "kind": "hl", "confidence": "confirmed",
           "fields": {"coin": "BTC", "funding_annual": "+62.3%", "change_pct": "+4.10%", "oi": "約45.2億ドル",
                      "asof": "日本時間10/26(月) 10:05時点"},
           "raw": {"change_pct": 4.1}, "refresh": {"type": "hl_coin", "coin": "BTC", "dex": ""},
           "source": {"name": "Hyperliquid公式API", "url": "x"}},
}


# ---------------------------------------------------------------- チェック機能

def test_weighted_length_counts_japanese_as_two():
    assert checks.weighted_length("abc") == 3
    assert checks.weighted_length("株価") == 4


def test_template_rejects_invented_numbers():
    ok = "{{f1.coin}}の資金調達率は年率{{f1.funding_annual}}。24時間でロングが過熱しています。"
    assert checks.check_template(ok, FACTS) == []
    bad = "{{f1.coin}}の資金調達率は年率62%。"
    assert any("数字" in e for e in checks.check_template(bad, FACTS))
    fullwidth = "{{f1.coin}}が５％上昇。"
    assert checks.check_template(fullwidth, FACTS)
    kanji = "{{f1.coin}}の建玉は三割増えた。"
    assert checks.check_template(kanji, FACTS)
    missing = "{{f2.coin}}が{{f1.nope}}"
    errs = checks.check_template(missing, FACTS)
    assert any("f2" in e for e in errs) and any("nope" in e for e in errs)


def test_text_checks_banned_url_mention_length():
    base = "BTCの資金調達率が年率+62.3%まで上昇。ロングがショートに支払う状態が続いており、建玉も約45.2億ドルと高水準。過熱感が強まっている可能性があります。"
    assert checks.check_text(base, "t") == []
    assert any("禁止表現" in e for e in checks.check_text(base + "今すぐ買うべき", "t"))
    assert any("URL" in e for e in checks.check_text(base + " https://example.com", "t"))
    assert any("メンション" in e for e in checks.check_text(base + " @someone", "t"))
    assert any("上限" in e for e in checks.check_text(base * 3, "t"))
    assert any("短すぎ" in e for e in checks.check_text("BTC上昇", "t"))


def test_similarity_and_topic_cooldown():
    text = "BTCの資金調達率が年率+62.3%まで上昇。ロングがショートに支払う状態が続いており、建玉も約45.2億ドルと高水準。過熱感が強まっている可能性があります。"
    store.record_post({"tweet_id": "1", "posted_at": "2026-10-26T00:00:00+00:00", "text": text, "topic_key": "hl:BTC:funding_extreme"})
    # 数字だけ変えた同じ構文は類似と判定
    errs = checks.check_text(text.replace("62.3", "70.1").replace("45.2", "48.0"), "other")
    assert any("類似" in e for e in errs)
    errs = checks.check_text("ETHの建玉が24時間で急増しています。一方で価格はほぼ横ばいで、新規のショートが積み上がっている可能性があります。今夜の米国市場の動きに注目です。", "hl:BTC:funding_extreme")
    assert any("同じ話題" in e for e in errs)


# ---------------------------------------------------------------- 一連の流れ

MARKETS = [
    {"coin": "BTC", "dex": "", "mark": 111000.0, "change_pct": 4.1, "oi_usd": 4.52e9, "vol_usd": 3.1e9, "funding_annual_pct": 62.3},
    {"coin": "HYPE", "dex": "", "mark": 41.2, "change_pct": -9.5, "oi_usd": 1.2e9, "vol_usd": 8e8, "funding_annual_pct": -12.0},
    {"coin": "xyz:NVDA", "dex": "xyz", "mark": 182.3, "change_pct": 2.2, "oi_usd": 6e7, "vol_usd": 9e7, "funding_annual_pct": 8.0},
    {"coin": "TINY", "dex": "", "mark": 0.01, "change_pct": 80.0, "oi_usd": 1e5, "vol_usd": 1e5, "funding_annual_pct": 500.0},
]


def fake_llm(system: str, user: str) -> dict:
    if "編集長AIです" in system:
        facts = json.loads(user.split("# 材料 (facts)\n")[1].split("\n\n# ")[0])
        fid = next(f["id"] for f in facts if f["key"] == "hl:BTC:funding_extreme")
        return {"candidates": [
            {"fact_ids": [fid], "topic_key": "hl:BTC:funding_extreme", "angle": "ロング過熱",
             "scores": {"novelty": 18, "interest": 18, "evidence": 18, "utility": 16, "insight": 16}, "total": 99},
            {"fact_ids": [fid], "topic_key": "low", "angle": "x",
             "scores": {"novelty": 10, "interest": 10, "evidence": 10, "utility": 10, "insight": 10}, "total": 50},
        ]}
    fid = json.loads(user.split("# 材料（この差し込み記号だけ使える）\n")[1].split("\n\n# ")[0])[0]["id"]
    return {"variants": [
        {"style": "速報型", "template": f"{{{{{fid}.coin}}}}の資金調達率が年率62%に。"},  # 数字を捏造 → 破棄される
        {"style": "数値分析型", "template": (
            f"{{{{{fid}.coin}}}}の資金調達率が年率{{{{{fid}.funding_annual}}}}まで上昇（{{{{{fid}.asof}}}}）。"
            f"ロングがショートに支払う状態で、建玉は{{{{{fid}.oi}}}}。価格は24時間で{{{{{fid}.change_pct}}}}。"
            "買いの偏りが強く、急な巻き戻しが起きやすい水準の可能性があります。")},
    ], "best": 0}


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(collect_hyperliquid, "fetch_markets", lambda: [dict(m) for m in MARKETS])
    monkeypatch.setattr(llm, "generate_json", fake_llm)
    posted = []
    monkeypatch.setattr(xapi, "post", lambda text, reply_to=None, media_ids=None, quote_id=None: posted.append(text) or "999")
    monkeypatch.setattr(collect_hyperliquid, "refresh_change_pct", lambda ref: 4.3)
    monkeypatch.setattr(collect_hyperliquid, "candles", lambda coin, start, end, interval="1h": FAKE_CANDLES)
    monkeypatch.setattr(xapi, "upload_image", lambda png: "m1")
    return posted


FAKE_CANDLES = [{"t": 1793000000000 + i * 3600_000, "c": str(100000 + i * 50), "v": "120"} for i in range(168)]


def test_generate_creates_safe_draft_and_asks_approval(wired, isolated):
    drafts = pipeline.generate()
    assert len(drafts) == 1  # 50点の候補は除外
    d = drafts[0]
    assert d["id"] == "20261026-1000-1"
    assert "+62.3%" in d["text"] and "約45.2億ドル" in d["text"]
    assert d["style"] == "数値分析型"  # 数字を捏造した案は破棄された
    assert len(isolated) == 1 and isolated[0][0]["type"] == "flex"
    assert wired == []  # 承認制なので投稿はまだ
    # 小型銘柄は材料にしない
    facts = store.read_json("facts/20261026-1000.json")
    assert not any("TINY" in f["key"] for f in facts)
    # 同じ枠は二重に生成しない
    assert pipeline.generate() == []


def test_approve_posts_once(wired, isolated):
    d = pipeline.generate()[0]
    assert pipeline.publish(d["id"], "approve") == "posted"
    assert len(wired) == 1
    assert store.posts()[0]["tweet_id"] == "999"
    assert pipeline.publish(d["id"], "approve") == "posted"  # 処理済みなので再投稿しない
    assert len(wired) == 1
    assert len(store.read_jsonl("decisions.jsonl")) == 1


def test_recheck_blocks_stale_draft(wired, isolated, monkeypatch):
    d = pipeline.generate()[0]
    monkeypatch.setattr(collect_hyperliquid, "refresh_change_pct", lambda ref: -1.0)
    monkeypatch.setattr(collect_hyperliquid, "refresh_fact", lambda f: None)  # 実際のAPIを呼ばない（11/30 本物の429でテストが揺れた）
    assert pipeline.publish(d["id"], "approve") == "stale"
    assert wired == []


def test_expired_draft_not_posted(wired, isolated, monkeypatch):
    d = pipeline.generate()[0]
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-26T05:00:00+00:00")
    assert pipeline.publish(d["id"], "approve") == "expired"
    assert wired == []


def test_kill_switch_and_auth_error_halt(wired, isolated, monkeypatch):
    monkeypatch.setenv("BOT_ENABLED", "false")
    with pytest.raises(pipeline.Halted):
        pipeline.generate()
    monkeypatch.delenv("BOT_ENABLED")
    d = pipeline.generate()[0]

    def boom(text, reply_to=None):
        raise xapi.XAuthError("401 Unauthorized")
    monkeypatch.setattr(xapi, "post", lambda text, reply_to=None, media_ids=None, quote_id=None: boom(text))
    with pytest.raises(xapi.XAuthError):
        pipeline.publish(d["id"], "approve")
    assert store.state()["halted"] is True
    with pytest.raises(pipeline.Halted):
        pipeline.generate("2300", force=True)


def test_auto_mode_posts_without_approval(wired, isolated, monkeypatch):
    monkeypatch.setenv("APPROVAL_MODE", "false")
    settings.cache_clear()
    pipeline.generate()
    assert len(wired) == 1


def test_reject_records_reason(wired, isolated):
    d = pipeline.generate()[0]
    assert pipeline.publish(d["id"], "reject_inaccurate") == "rejected"
    assert store.read_jsonl("decisions.jsonl")[0]["action"] == "reject_inaccurate"
    assert wired == []


def test_render_removes_duplicated_words():
    assert checks.render("{{f1.asof}}時点、{{f1.coin}}は", FACTS) == "日本時間10/26(月) 10:05時点、BTCは"


def test_hip3_moves_checked_against_us_stock(monkeypatch):
    from aiedit import collect_stocks
    monkeypatch.setenv("FINNHUB_API_KEY", "x")
    quotes = {"EWZ": {"dp": 0.4}, "NVDA": {"dp": -11.0}}
    monkeypatch.setattr(collect_stocks, "quote", lambda sym: quotes.get(sym))
    markets = [
        {"coin": "xyz:EWZ", "dex": "xyz", "change_pct": -26.0},   # 米国株は+0.4% → データ異常として除外
        {"coin": "xyz:NVDA", "dex": "xyz", "change_pct": -10.0},  # 米国株も-11% → 残す
        {"coin": "xyz:FOO", "dex": "xyz", "change_pct": 12.0},    # 照合できない → 除外
        {"coin": "xyz:AAPL", "dex": "xyz", "change_pct": 1.0},    # 小さな値動きは照合不要
        {"coin": "BTC", "dex": "", "change_pct": -20.0},          # 暗号資産は対象外
    ]
    kept = [m["coin"] for m in collect_hyperliquid._verify_hip3_moves(markets)]
    assert kept == ["xyz:NVDA", "xyz:AAPL", "BTC"]


def test_force_regenerate_keeps_old_drafts(wired, isolated):
    first = pipeline.generate()[0]
    assert pipeline.publish(first["id"], "approve") == "posted"
    pipeline.generate(force=True)  # 同じ話題は投稿済みなので新しい下書きは作られない
    assert store.load_draft(first["id"])["status"] == "posted"  # 投稿済みの記録は上書きされない


def _moved_market(change_pct: float, funding: float = 62.3) -> dict:
    return {"coin": "BTC", "dex": "", "mark": 112000.0, "change_pct": change_pct, "oi_usd": 4.6e9,
            "vol_usd": 3.2e9, "funding_annual_pct": funding}


def test_stale_draft_is_rebuilt_with_latest_numbers(wired, isolated, monkeypatch):
    d = pipeline.generate()[0]
    monkeypatch.setattr(collect_hyperliquid, "refresh_change_pct", lambda ref: 6.0)
    monkeypatch.setattr(collect_hyperliquid, "refresh_market", lambda ref: _moved_market(6.0, 70.0))
    assert pipeline.publish(d["id"], "approve") == "refreshed"
    assert wired == []  # 作り直した案は、改めて承認されるまで投稿しない
    old = store.load_draft(d["id"])
    fresh = store.load_draft(old["refreshed_to"])
    assert old["status"] == "stale" and fresh["status"] == "pending"
    assert "+70.0%" in fresh["text"] and "+6.00%" in fresh["text"]
    assert fresh["template"] == d["template"]  # 文章の型は同じ
    assert isolated[-1][0]["type"] == "text" and isolated[-1][1]["type"] == "flex"
    # 作り直した案を承認すると投稿される
    monkeypatch.setattr(collect_hyperliquid, "refresh_change_pct", lambda ref: 6.1)
    assert pipeline.publish(fresh["id"], "approve") == "posted"
    assert len(wired) == 1 and "+70.0%" in wired[0]


def test_stale_draft_not_rebuilt_when_story_no_longer_holds(wired, isolated, monkeypatch):
    d = pipeline.generate()[0]
    # 資金調達率の過熱（ロング過熱）が解消していたら、同じ切り口では書けない
    monkeypatch.setattr(collect_hyperliquid, "refresh_change_pct", lambda ref: -1.0)
    monkeypatch.setattr(collect_hyperliquid, "refresh_market", lambda ref: _moved_market(-1.0, 10.0))
    assert pipeline.publish(d["id"], "approve") == "stale"
    assert "refreshed_to" not in store.load_draft(d["id"])
    assert wired == []


def test_hashtags_rejected_cashtags_limited():
    base = "HyperliquidのBTC無期限先物、資金調達率が年率+62.3%まで上がってる。ロングがショートに払い続けてる状態で、建玉も約45.2億ドルと高め。過熱っぽい👀"
    assert checks.check_text(base + " $BTC", "t") == []
    assert any("ハッシュタグ" in e for e in checks.check_text(base + " #BTC", "t"))
    assert any("キャッシュタグ" in e for e in checks.check_text(base + " $BTC $ETH $SOL", "t"))


def test_auto_mode_notifies_and_delete_removes_post(wired, isolated, monkeypatch):
    monkeypatch.setenv("APPROVAL_MODE", "false")
    settings.cache_clear()
    d = pipeline.generate()[0]
    assert len(wired) == 1
    assert isolated == []  # 通常の投稿はLINEに個別に知らせない（夜のまとめで1日1通。無料枠の節約）
    deleted = []
    monkeypatch.setattr(xapi, "delete", lambda tid: deleted.append(tid))
    assert pipeline.publish(d["id"], "delete") == "deleted"
    assert deleted == ["999"] and store.load_draft(d["id"])["status"] == "deleted"
    assert store.posts() == [] and len(store.posts(include_deleted=True)) == 1  # 削除した投稿は分析・まとめの対象外
    assert pipeline.publish(d["id"], "delete") == "deleted"  # 二重に押しても再削除しない
    assert deleted == ["999"]



def test_post_includes_chart_image(wired, isolated, monkeypatch):
    sent = {}
    monkeypatch.setattr(xapi, "post", lambda text, reply_to=None, media_ids=None, quote_id=None: sent.update(media=media_ids) or "999")
    uploads = []
    monkeypatch.setattr(xapi, "upload_image", lambda png: uploads.append(png) or "m1")
    d = pipeline.generate()[0]
    assert pipeline.publish(d["id"], "approve") == "posted"
    assert sent["media"] == ["m1"] and uploads[0][:8] == b"\x89PNG\r\n\x1a\n"
    assert store.posts()[-1]["has_image"] is True


def test_chart_failure_still_posts_text(wired, isolated, monkeypatch):
    def broken(png):
        raise xapi.XPostError("media 403")
    monkeypatch.setattr(xapi, "upload_image", broken)
    d = pipeline.generate()[0]
    assert pipeline.publish(d["id"], "approve") == "posted"
    assert store.state().get("halted") is not True  # 画像の失敗では止めない
    assert store.posts()[-1]["has_image"] is False


def test_stock_chart_renders():
    from aiedit import charts
    facts = [{"kind": "stock", "category": "quote", "fields": {"symbol": s, "asof": "米国10/26終値"},
              "raw": {"change_pct": c}, "asof": "2026-10-26T21:00:00+00:00"}
             for s, c in (("NVDA", 3.2), ("AMD", -1.4), ("TSM", 0.6))]
    assert charts.stock_change_chart(facts, highlight={"NVDA"})[:4] == b"\x89PNG"


def test_long_format_limits(monkeypatch):
    text = "【何が起きてるか】" + "SOXLのHIP-3株式先物で資金調達率がかなり大きく偏っている。" * 14 + "個人的には、この偏りがいつ戻るかが気になる。"
    assert checks.check_text(text, "t", "long") == []
    assert any("上限" in e for e in checks.check_text(text, "t", "short"))
    assert any("短すぎ" in e for e in checks.check_text("短い考察", "t", "long"))


def test_cashtags_normalized_to_one():
    # X APIはキャッシュタグが2つ以上の投稿を403で拒否する
    out = checks.normalize_cashtags("$SOXXと$MU、$SKHXの話。$SOXXはまた上昇。価格は$496.27")
    assert out == "$SOXXとMU、SKHXの話。SOXXはまた上昇。価格は$496.27"
    assert any("キャッシュタグ" in e for e in checks.check_text("BTCの資金調達率が上がってる。過熱っぽい $BTC $ETH", "t"))


def test_cashtag_rejection_does_not_halt(monkeypatch):
    class R:
        status_code = 403
        text = '{"detail":"Posts are limited to a maximum of one cashtag ($SYMBOL)."}'
    monkeypatch.setattr(xapi.requests, "post", lambda *a, **k: R())
    monkeypatch.setattr(xapi, "_auth", lambda: None)
    with pytest.raises(xapi.XPostError):
        xapi.post("$BTC $ETH")


def test_render_fixes_double_dollar():
    facts = {"f1": {"fields": {"price": "$496.25", "symbol": "SOXX"}}}
    assert checks.render("${{f1.symbol}} 価格: ${{f1.price}}", facts) == "$SOXX 価格: $496.25"


def test_research_measures_posts_and_learn_updates_playbook(wired, isolated, monkeypatch):
    from aiedit import learn, research
    d = pipeline.generate()[0]
    pipeline.publish(d["id"], "approve")
    # 25時間後に反応を計測する
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-27T02:30:00+00:00")
    monkeypatch.setattr(xapi, "get_tweets", lambda ids: [{"id": i, "public_metrics": {
        "impression_count": 1500, "like_count": 30, "retweet_count": 5, "quote_count": 1,
        "reply_count": 2, "bookmark_count": 12}} for i in ids])
    monkeypatch.setattr(xapi, "me", lambda: {"public_metrics": {"followers_count": 1250, "following_count": 347, "tweet_count": 903}})
    assert research.measure() == 1
    assert research.measure() == 0  # 計測済みは二重に取らない
    assert store.read_jsonl("followers.jsonl")[0]["followers"] == 1250

    seen = {}
    def fake_learn(system, user):
        seen["report"] = json.loads(user)
        return {"playbook": ["冒頭で異変を一言で言い切る"], "hypotheses": ["a", "b", "c"], "next_week": "x"}
    monkeypatch.setattr(llm, "generate_json", fake_learn)
    learn.run(send_weekly_report=True)
    assert seen["report"]["measured_posts"] == 1
    assert "冒頭で異変を一言で言い切る" in learn.playbook_text()
    assert "週間運用レポート" in isolated[-1][0]["text"]
    # 運用ノートは次の編集・執筆のプロンプトに入る
    assert "冒頭で異変を一言で言い切る" in pipeline.with_playbook("base")


def test_watch_summary_feeds_editor(isolated):
    from aiedit import research
    store.append_jsonl("watch/20261026.jsonl", {"at": "2026-10-26T00:37:00+00:00", "at_jst": "10/26 09:37",
                                                "hl_funding": [["SKHX", 213.5]], "hl_movers": [["EWZ", -26.4]]})
    s = research.watch_summary()
    assert "SKHX +213.5%" in s and "EWZ -26.4%" in s


def test_trader_vetting_aggregation_facts_and_chart(isolated, monkeypatch):
    from aiedit import charts, traders
    monkeypatch.setattr(traders.time, "sleep", lambda s: None)
    now_ms = 1793000000000  # 2026-10-26付近
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-26T01:20:00+00:00")
    now_ms = int(datetime.fromisoformat("2026-10-26T01:20:00+00:00").timestamp() * 1000)
    day = 86_400_000
    rows = [{"ethAddress": f"0x{i:040x}", "accountValue": "500000",
             "windowPerformances": [["month", {"pnl": str(100000 - i), "roi": "0.2", "vlm": "1000000"}],
                                    ["allTime", {"pnl": "1", "roi": "1"}]]}
            for i in range(7)]
    # 高頻度の自動売買（月間の売買代金が口座の資産の1,000倍）は、ランキングの段階で外れる
    rows.append({"ethAddress": "0xhft", "accountValue": "500000",
                 "windowPerformances": [["month", {"pnl": "9e9", "roi": "9", "vlm": "5e8"}], ["allTime", {"pnl": "1"}]]})

    class R:
        status_code = 200
        def __init__(self, data): self.data = data
        def json(self): return self.data
        def raise_for_status(self): pass
    monkeypatch.setattr(traders.requests, "get", lambda url, timeout: R({"leaderboardRows": rows}))

    def steady_pnl(dip):  # 90日かけて増える損益。途中で dip だけ下がる
        pts = [[now_ms - (90 - d) * day, str(d * 1000)] for d in range(91)]
        pts[75][1] = str(75 * 1000 - dip)
        return pts
    # 0〜2: 合格 / 3: 高レバレッジ / 4: 超高頻度 / 5: 最近休んでいる / 6: 最大下落が0%に近い
    lev = {3: 5.0}
    fills_n = {4: 1500}
    idle = {5: 9}
    dip = {6: 0}
    held = {0: [("BTC", "1", "200000", "5000")], 1: [("BTC", "2", "300000", "100")], 2: [("BTC", "-1", "50000", "-10")]}

    def post(url, json, timeout):
        i = int(json["user"], 16)
        if json["type"] == "portfolio":
            pnl = steady_pnl(dip.get(i, 60000))
            acct = [[t, "500000"] for t, _ in pnl]
            return R([["allTime", {"pnlHistory": pnl, "accountValueHistory": acct}],
                      ["month", {"pnlHistory": pnl[-31:], "accountValueHistory": acct[-31:]}]])
        if json["type"] == "userFillsByTime":
            n = fills_n.get(i, 20)
            last = now_ms - idle.get(i, 1) * day
            return R([{"time": last - k * 3600_000, "closedPnl": "100"} for k in range(n)])
        return R({"marginSummary": {"accountValue": "500000", "totalNtlPos": str(500000 * lev.get(i, 1.0))},
                  "assetPositions": [{"position": {"coin": c, "szi": sz, "positionValue": v, "unrealizedPnl": u,
                                                   "leverage": {"value": 3}}} for c, sz, v, u in held.get(i, [])]})
    monkeypatch.setattr(traders.requests, "post", post)

    cohort = traders.select_cohort(force=True)
    # 0〜2: すべて満たす（厳選）/ 3: 高レバレッジ・6: 最大下落0% は安定上位どまり / 4・5 は対象外
    assert len(cohort["members"]) == 5 and cohort["strict_n"] == 3
    assert cohort["reasons"] == {"厳選": 3, "安定": 2, "売買が多すぎないを満たさない": 1, "直近1週間に売買ありを満たさない": 1}
    assert [f["n"] for f in cohort["funnel"]] == [7, 7, 6, 6, 5, 4, 3, 3]
    snap = traders.snapshot()
    btc = next(c for c in snap["coins"] if c["coin"] == "BTC")
    assert snap["traders"] == 5 and btc["long_n"] == 2 and btc["short_n"] == 1
    funnel = next(x for x in traders.facts() if x["category"] == "trader_funnel")
    assert funnel["fields"]["strict_n"] == "3人" and funnel["fields"]["candidates"] == "7人"
    f = traders.facts()
    assert f[0]["fields"]["cohort"] == "安定上位トレーダー" and "60日以上プラス" in f[0]["summary"]
    assert "0x" not in json.dumps([x["fields"] for x in f])  # 投稿の材料にアドレスを入れない
    assert charts.smart_money_chart(snap, {"BTC"})[:4] == b"\x89PNG"
    # 1日後に、含み益だった買いを閉じていたら「利確とみられる」材料になる
    store.write_json("traders/20261025-10.json", snap)
    held[0] = []
    held[1] = []
    traders.snapshot()
    exits = [x for x in traders.facts() if x["category"] == "smart_money_exit"]
    assert exits and exits[0]["fields"]["closed_n"] == "2人"


def test_banned_trader_phrases():
    base = "HyperliquidのBTC無期限先物、資金調達率が年率+62.3%まで上がってる。ロングがショートに払い続けてる状態で、建玉も約45.2億ドルと高め。"
    assert any("最強" in e for e in checks.check_text(base + "この人が最強", "t"))


def test_note_article_generated_with_images_and_copy_link(wired, isolated, monkeypatch):
    from aiedit import note_article, traders
    monkeypatch.setenv("LINE_ADMIN_USER_ID", "Uabc")
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    store.write_json("traders/latest.json", {"at": "2026-10-26T01:00:00+00:00", "traders": 50, "with_positions": 40,
                                             "coins": [{"coin": "ETH", "long_n": 3, "short_n": 23, "long_usd": 1e7, "short_usd": 7e8,
                                                        "avg_leverage": 17.0, "pos_n": 26, "net_usd": -6.9e8}], "positions": {}})
    calls = []

    def fake(system, user, **k):
        calls.append(user)
        facts = json.loads(user.split("# 材料（この差し込み記号だけ使える）\n")[1].split("\n\n# ")[0])
        eth = next(f["id"] for f in facts if f["category"] == "smart_money")
        body = (f"今週のHyperliquidで目立ったのは、上位トレーダーの売りへの偏りです。\n\n"
                "3行でまとめると\n- 売りに偏った\n- 図で見る\n- ヘッジも含む\n\n"
                "この記事でわかること\n- 偏りの中身\n- 図の読み方\n- 注意点\n\n## いま何が起きているか\n\n"
                f"月間利益上位{{{{{eth}.top_n}}}}のうち、ETHを売っているのは{{{{{eth}.short_n}}}}です。\n\n"
                "![上位トレーダーの保有](chart:smart_money)\n\n![米国株の前日比](chart:stocks)\n\n"
                "![上位トレーダーの保有](chart:smart_money)\n\n" + "ただし、ヘッジ目的の売りも含まれます。" * 200)
        if len(calls) == 1:  # 1回目はわざと数字を書いて、直させる
            body = "上位五十人のうち、売りは23人でした。" + body
        return {"title": "上位トレーダーはなぜ売っているのか", "markdown": body, "hashtags": ["#Hyperliquid", "ETH"]}
    monkeypatch.setattr(llm, "generate_json", fake)
    meta = note_article.write("テスト")
    assert len(calls) == 1  # データ以外の数字を書いた文だけを外し、記事全体は捨てない（11/4）
    assert meta["title"] == "上位トレーダーはなぜ売っているのか" and meta["hashtags"] == ["Hyperliquid", "ETH"]
    md_text = store.read_text(f"note_articles/{meta['id']}/article.md")
    assert "▼ここに画像1（上位トレーダーの保有）を挿入" in md_text and "chart:" not in md_text
    assert md_text.count("（上位トレーダーの保有）を挿入") == 1  # 同じ図の2回目は目印を出さない（11/11）
    assert "50人のうち、ETHを売っているのは23人" in md_text and "売買を勧めるものではありません" in md_text
    assert "上位五十人" not in md_text
    assert (store.DATA_DIR / f"note_articles/{meta['id']}/image1.png").read_bytes()[:4] == b"\x89PNG"
    msg = isolated[-1][0]["text"]
    assert "noteの記事ができました" in msg and f"/note/{meta['id']}?k=Uabc" in msg


def test_render_cleans_spacing_units_and_restatements():
    facts = {"f1": {"fields": {"long_n": "4人", "short_n": "20人", "top_n": "50人", "f": "+11.0%", "coin": "BTC"}}}
    assert checks.render("上位 {{f1.top_n}} のうち、買いは{{f1.long_n}} 人、資金調達率は{{f1.f}}%", facts) == \
        "上位50人のうち、買いは4人、資金調達率は+11.0%"
    assert checks.render("{{f1.coin}} の買いは", facts) == "BTC の買いは"  # 英字の後の空白は残す
    errors = checks.check_text("売りが20人ではなく23人になっている。" * 3, "t", "long")
    assert any("言い直し" in e for e in errors)
    from aiedit import fmt
    assert fmt.usd_amount_ja(2.0629e11) == "約2,063億ドル" and fmt.usd_amount_ja(3.39e9) == "約33.9億ドル"


def test_hedged_shorts_are_not_counted_as_bearish():
    from aiedit import traders
    pos = [{"coin": "HYPE", "side": "short", "size": 1000, "value": 78000, "upnl": 0, "leverage": 5},
           {"coin": "BTC", "side": "short", "size": 2, "value": 160000, "upnl": 0, "leverage": 5},
           {"coin": "ETH", "side": "short", "size": 10, "value": 23000, "upnl": 0, "leverage": 5}]
    traders.mark_hedges(pos, {"HYPE": 1200, "BTC": 2.0, "ETH": 1})  # BTCは現物UBTCを「BTC」として持つ
    assert [p["hedge"] for p in pos] == [True, True, False]
    agg = traders.aggregate([{"address": "a"}], {"a": pos})
    hype = next(c for c in agg["coins"] if c["coin"] == "HYPE")
    eth = next(c for c in agg["coins"] if c["coin"] == "ETH")
    assert hype["hedge_n"] == 1 and hype["short_n"] == 0 and eth["short_n"] == 1


# ---------------------------------------------------------------- note公開後の確認・改善会議・外部リサーチ

def _gen_article(article_id="20261027-0739"):
    store.write_json(f"note_articles/{article_id}/meta.json", {
        "id": article_id, "created_at": "2026-10-26T22:39:00+00:00", "title": "上位トレーダーはHYPEを売っている？",
        "images": [{"file": "image1.png", "label": "上位トレーダーの保有"}], "status": "ready"})
    store.write_text(f"note_articles/{article_id}/article.md",
                     "# 上位トレーダーはHYPEを売っている？\n\n安定上位トレーダー29人のうち、売りは15人です。\n\n"
                     "## いま何が起きているか\n資金調達率は+62.3%まで上がりました。" + "解説の文章です。" * 40 +
                     "\n\n---\n\n※上位トレーダーの数字は、公開データから算出した過去の成績です。")


def test_note_check_finds_paste_mistakes_and_notifies(monkeypatch, isolated):
    from aiedit import note_check
    _gen_article()
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {"issues": []})
    monkeypatch.setattr(note_check, "published_list", lambda u: [
        {"key": "nabc", "name": "上位トレーダーはHYPEを売っている？", "publishAt": "2026-10-27T08:00:00+09:00", "likeCount": 3},
        {"key": "nold", "name": "昔の記事", "publishAt": "2024-05-01T08:00:00+09:00", "likeCount": 9},
    ])
    body = ("<p>安定上位トレーダー29人のうち、売りは16人です。</p><h2>いま何が起きているか</h2>"
            "<p>資金調達率は+62.3%まで上がりました。" + "解説の文章です。" * 40 + "</p>"
            "<p>**▼ここに画像1（上位トレーダーの保有）を挿入**</p>"
            "<p>※上位トレーダーの数字は、公開データから算出した過去の成績です。"
            "特定の銘柄の売買を勧めるものではありません。</p>")
    monkeypatch.setattr(note_check, "fetch_body", lambda k: {"name": "上位トレーダーはHYPEを売っている？", "body": body})
    res = note_check.run()
    assert [r["key"] for r in res] == ["nabc"]  # 確認開始日より前の記事は対象外
    issues = "\n".join(res[0]["issues"])
    assert "▼ここに画像" in issues and "太字の記号" in issues
    assert "画像が1枚の予定のところ0枚" in issues
    assert "16" in issues and "15" in issues  # 数字の食い違い
    assert isolated and "直したほうがよい点" in json.dumps(isolated, ensure_ascii=False)
    assert store.read_json("note_articles/20261027-0739/meta.json")["status"] == "published"
    # 指摘があった記事は、直したかどうかを見るため2回目も確認する。ただし同じ指摘のLINEは2回送らない（11/13）
    sent = len(isolated)
    assert [r["key"] for r in note_check.run()] == ["nabc"]
    assert len(isolated) == sent


def test_note_check_silent_when_clean(monkeypatch, isolated):
    from aiedit import note_check
    _gen_article()
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {"issues": []})
    monkeypatch.setattr(note_check, "published_list", lambda u: [
        {"key": "nok", "name": "上位トレーダーはHYPEを売っている？", "publishAt": "2026-10-27T08:00:00+09:00"}])
    body = ("<p>安定上位トレーダー29人のうち、売りは15人です。</p><h2>いま何が起きているか</h2>"
            "<p>資金調達率は+62.3%まで上がりました。" + "解説の文章です。" * 40 + "</p><figure><img src='x'></figure>"
            "<p>※上位トレーダーの数字は、公開データから算出した過去の成績です。特定の銘柄の売買を勧めるものではありません。</p>")
    monkeypatch.setattr(note_check, "fetch_body", lambda k: {"body": body})
    res = note_check.run()
    assert res[0]["issues"] == [] and isolated == []


def test_improve_meeting_updates_strategy_and_ledger(monkeypatch):
    from aiedit import improve, learn
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {
        "role_reviews": {"編集長": "…"}, "evaluations": [], "decisions": "…",
        "actions": [{"owner": "投稿制作", "change": "長文の冒頭に一番大きな数字の異変を置く", "hypothesis": "…", "metric": "表示回数"},
                    {"owner": "社長", "change": "担当外は捨てる"}],
        "strategy": ["長文の冒頭1行目に異変を置く"], "note_strategy": ["見出しは問いかけにする"],
        "image_prefs": {"short": False, "evil": True}, "dev_backlog": ["図に前週比の矢印を足す"]})
    rec = improve.run(monthly=False)
    ledger = store.read_json("improvements.json")
    assert [a["id"] for a in ledger] == ["I001"] and ledger[0]["owner"] == "投稿制作"
    assert "異変を置く" in learn.playbook_text()  # 編集・執筆AIが毎回読む
    assert improve.image_prefs() == {"short": False, "long": True}
    assert "前週比の矢印" in store.read_text("improve/backlog.md")
    assert rec["kind"] == "weekly"
    # 2回目の会議で評価され、台帳が更新される
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {
        "evaluations": [{"id": "I001", "verdict": "定着", "reason": "表示回数が増えた"}], "actions": []})
    improve.run(monthly=True)
    assert store.read_json("improvements.json")[0]["status"] == "定着"


def test_x_research_respects_monthly_budget(monkeypatch):
    from aiedit import sources
    calls = []
    monkeypatch.setattr(xapi, "search_recent", lambda q, n: calls.append(n) or (
        [{"id": "1", "text": "t", "author_id": "u", "public_metrics": {"like_count": 5}}] * n, {"u": {"username": "a"}}))
    monkeypatch.setattr(sources, "_cfg", lambda: {"x": {"enabled": True, "monthly_read_limit": 50, "per_query": 30,
                                                        "queries": ["a", "b", "c"], "accounts": [], "rotate": False}})
    sources.x_search()
    assert calls == [30, 20]  # 上限50件を超えて読まない
    assert sources.x_search() == []


def test_x_research_rotates_one_query_per_day(monkeypatch):
    from aiedit import sources
    seen = []
    monkeypatch.setattr(xapi, "search_recent", lambda q, n: seen.append(q) or ([], {}))
    monkeypatch.setattr(sources, "_cfg", lambda: {"x": {"enabled": True, "monthly_read_limit": 400, "per_query": 12,
                                                        "queries": ["a", "b", "c"], "accounts": []}})
    sources.x_search()
    assert len(seen) == 1


def test_orphan_unit_and_duplicate_asof_fixed():
    base = "Hyperliquidの上位300人を条件で絞ると見え方が変わるな👀\n\n"
    assert any("単位だけ" in e for e in checks.check_text(base + "日以上プラスは185人、直近の売買ありは29人ってこと。", "t"))
    assert not any("単位だけ" in e for e in checks.check_text(base + "60日以上プラスは185人、直近の売買ありは29人ってこと。", "t"))
    facts = {"f1": {"fields": {"asof": "11:19時点"}}}
    assert checks.render("建玉も膨らんでて{{f1.asof}}の時点でこの歪みは気になる", facts) == "建玉も膨らんでて11:19時点でこの歪みは気になる"


def test_relink_restores_copied_data_values_only():
    facts = {"f1": {"fields": {"asof": "日本時間10/27(火) 21:45時点", "price": "$496.25", "n": "29人"}}}
    t = checks.relink("【数字で見る】\n日本時間10/27(火) 21:45時点のデータ: 価格$496.25、{{f1.price}}", facts)
    assert t == "【数字で見る】\n{{f1.asof}}のデータ: 価格{{f1.price}}、{{f1.price}}"
    assert checks.check_template(t, facts) == []
    # 材料と一致しない数字は戻さない（捏造はチェックで弾く）
    assert checks.check_template(checks.relink("価格$500.00", facts), facts)


def test_slot_accepts_early_random_start(monkeypatch):
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-27T22:20:00+00:00")  # 07:20 JST（水曜）: 07:42枠の22分前
    settings.cache_clear()
    assert pipeline.pick_slot()["id"] == "0730"
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-27T22:00:00+00:00")  # 07:00 JST は早すぎる
    assert pipeline.pick_slot() is None


def test_health_finds_missed_slot_and_retries(monkeypatch):
    from aiedit import health
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-27T01:30:00+00:00")  # 10:30 JST（火曜）
    settings.cache_clear()
    store.record_post({"tweet_id": "1", "slot_key": "20261027-0730", "posted_at": "2026-10-26T23:30:00+00:00",
                       "posted_at_jst": "2026-10-27 08:30", "text": "t", "topic_key": "x"})
    called = []
    monkeypatch.setattr(health, "retry_slot", lambda: called.append(1) or True)
    monkeypatch.setattr(health, "failed_runs", lambda hours=6: [])
    rec = health.run()
    assert [i["slot"] for i in rec["issues"] if i["type"] == "missed_slot"] == []  # 10:17枠はまだ判定しない
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-27T02:10:00+00:00")  # 11:10 JST
    rec = health.run()
    assert [i["slot"] for i in rec["issues"] if i["type"] == "missed_slot"] == ["1000"]
    assert called and rec["actions"]


def test_late_slot_after_midnight_belongs_to_previous_day(monkeypatch):
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-27T15:15:00+00:00")  # 10/28(水) 00:15 JST
    settings.cache_clear()
    slot = pipeline.pick_slot()
    assert slot["id"] == "2300" and pipeline.slot_key(slot) == "20261027-2300"
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-28T14:00:00+00:00")  # 10/28(水) 23:00 JST は当日の枠
    assert pipeline.slot_key(pipeline.pick_slot()) == "20261028-2300"


def test_same_symbol_not_featured_twice_in_a_row():
    store.record_post({"tweet_id": "9", "slot_key": "x", "posted_at": "2026-10-26T00:00:00+00:00",
                       "posted_at_jst": "2026-10-26 09:00", "text": "$SKHX の資金調達率がすごい", "topic_key": "a"})
    text = "HIP-3で$SKHXの資金調達率が年率+130.1%まで跳ね上がってる。ロングがコストを払い続けてる歪み、かなり気になる👀"
    assert any("主役の銘柄" in e for e in checks.check_text(text, "b"))
    assert not any("主役の銘柄" in e for e in checks.check_text(text.replace("$SKHX", "$SNDK"), "b"))


def test_repair_fields_fixes_or_drops_bad_references():
    facts = {"f1": {"fields": {"total_oi": "約10億ドル", "hip3_share": "12%"}}}
    t, dropped = checks.repair_fields("建玉は{{f1.total_oi_}}です。出来高は{{f1.venues}}です。比率は{{f1.hip3_share}}。\n- {{f1.nope}}", facts)
    assert t == "建玉は{{f1.total_oi}}です。比率は{{f1.hip3_share}}。"
    assert len(dropped) == 2 and checks.check_template(t, facts) == []


def test_note_numbers_ignore_urls():
    from aiedit import note_check
    assert note_check._nums("フォローはこちら https://x.com/satoshikun_666 売りは15人") == {"15"}


def test_funnel_chart_renders():
    from aiedit import charts
    png = charts.funnel_chart([{"step": "審査した候補", "n": 300}, {"step": "60日以上プラス", "n": 219}],
                              datetime.fromisoformat("2026-10-28T00:00:00+00:00"))
    assert png[:4] == b"\x89PNG"


def test_note_reminder_until_published(monkeypatch, isolated):
    from aiedit import note_check
    store.write_json("note_articles/20261028-0917/meta.json", {"id": "20261028-0917", "title": "T", "status": "ready",
                                                               "created_at": "2026-10-28T00:17:00+00:00"})
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-28T02:00:00+00:00")  # 11:00 JST: まだ知らせない
    assert note_check.remind_unpublished() == []
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-28T03:30:00+00:00")  # 12:30 JST: リマインドは19時の1回だけ（11/13 LINEは必要最低限）
    assert note_check.remind_unpublished() == []
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-28T10:10:00+00:00")  # 19:10 JST
    assert note_check.remind_unpublished() == ["20261028-0917"]
    assert note_check.remind_unpublished() == []  # 同じ時間帯に2回送らない
    meta = store.read_json("note_articles/20261028-0917/meta.json")
    meta["status"] = "published"
    store.write_json("note_articles/20261028-0917/meta.json", meta)
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-29T10:30:00+00:00")  # 翌日19:30 JST: 公開済みなら送らない
    assert note_check.remind_unpublished() == []


def test_boilerplate_disclaimer_removed_from_posts():
    facts = {"f1": {"fields": {"funding_annual": "+62.0%"}}}
    t = "資金調達率が{{f1.funding_annual}}まで跳ね上がってる👀\n\n※情報共有であって売買の推奨ではありません"
    assert checks.render(t, facts) == "資金調達率が年率+62.0%まで跳ね上がってる👀"


def test_endings_vary():
    store.record_post({"tweet_id": "9", "slot_key": "x", "posted_at": "2026-10-26T00:00:00+00:00",
                       "posted_at_jst": "2026-10-26 09:00", "text": "資金調達率がすごいことになってる。\n\n気になるところだな👀", "topic_key": "a"})
    base = "Hyperliquidの$SOLの建玉が膨らんで、資金調達率もじわじわ上がってきてる。\n\n"
    assert any("絵文字" in e for e in checks.check_text(base + "これは注目だ😏", "b"))
    assert any("締めの言い回し" in e for e in checks.check_text(base + "ちょっと過熱気味だな", "b"))
    assert not any("締め" in e or "絵文字" in e for e in checks.check_text(base + "明日の決算で答え合わせ。", "b"))


def test_angle_family_and_week_change_from_closes():
    assert pipeline.angle_family("hl:xyz:SKHX:funding_extreme") == pipeline.angle_family("hl:xyz:SMSN:hip3_top") == "hl_flow"
    assert pipeline.angle_family("stock:SOXX:quote") == "stock"
    from aiedit import collect_stocks
    days = ["2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"]
    store.write_json("stock_closes.json", {"NVDA": {d: 100.0 + i * 2 for i, d in enumerate(days)}})
    f = collect_stocks.week_change_facts()[0]
    assert f["fields"]["week_change_pct"] == "+10.00%" and f["category"] == "week_change"


def test_markdown_stripped_and_cliches_not_repeated():
    facts = {"f1": {"fields": {"symbol": "SOXX", "change_pct": "+2.13%"}}}
    assert checks.render("`${{f1.symbol}}`が{{f1.change_pct}}", facts) == "$SOXXが+2.13%"
    store.record_post({"tweet_id": "9", "slot_key": "x", "posted_at": "2026-10-26T00:00:00+00:00",
                       "posted_at_jst": "2026-10-26 09:00", "text": "この歪み、地味だけどかなり重要", "topic_key": "a"})
    text = "Hyperliquidの$SOLの建玉が膨らんで、資金調達率もじわじわ上がってきてる。地味だけど面白い動き。"
    assert any("地味だけど" in e for e in checks.check_text(text, "b"))


def test_news_watch_verifies_and_queues(monkeypatch, isolated):
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-29T17:00:00+00:00")  # 02:00 JST でも熱いうちに出す
    monkeypatch.setattr(news_watch, "_dispatch_news_slot", lambda: True)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(llm, "generate_json", lambda s, u, **k: {"stories": [
        {"story_key": "ice-tradexyz", "headline": "ICEがtrade[XYZ]に出資", "summary_ja": "…", "importance": 5,
         "official": False, "sources": ["CoinDesk", "Bloomberg"], "fields": {"what": "提携と出資"}},
        {"story_key": "minor", "headline": "解説記事", "importance": 2, "sources": ["X"]}]})
    res = news_watch.run({"items": [{"title": "ICE teams up with trade.xyz", "source": "CoinDesk"},
                                    {"title": "ICE invests in trade.xyz", "source": "Bloomberg"}]})
    assert [s["story_key"] for s in res["stories"]] == ["ice-tradexyz"]
    assert "投稿を始めました" in res["actions"][0]
    assert store.read_json("news_facts.json")[0]["key"] == "news:ice-tradexyz"
    assert isolated and "速報をキャッチ" in json.dumps(isolated, ensure_ascii=False)
    # 同じ見出しは二度処理しない
    assert news_watch.run({"items": [{"title": "ICE teams up with trade.xyz", "source": "CoinDesk"}]})["new"] == 0
    assert any(f["category"] == "breaking_news" for f in pipeline.news_facts())
    # 3時間以内の同じ話題は出さない。3時間後も報道が続いていれば続報を出す
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-29T18:00:00+00:00")
    assert news_watch.run({"items": [{"title": "Druckenmiller backs trade.xyz", "source": "Bloomberg"}]})["stories"] == []
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-29T20:30:00+00:00")
    res = news_watch.run({"items": [{"title": "HYPE hits record open interest", "source": "CoinDesk"}]})
    assert res["stories"] == []  # 新しい事実がない続報は出さない


def test_reply_ideas_drop_unsupported_numbers(monkeypatch, isolated):
    from aiedit import reply_ideas, research
    monkeypatch.setattr(reply_ideas, "candidates", lambda: [
        {"id": "1", "author": "big", "followers": 30000, "age_h": 2, "text": "NVDAが+3.2%、半導体強い", "likes": 50,
         "replies": 5, "reposts": 3, "has_media": True}])
    monkeypatch.setattr(research, "watch_summary", lambda h=12: "HL資金調達率上位 SKHX +118.9%")
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {"ideas": [
        {"id": "1", "reply": "HIP-3でもSKHXの資金調達率が+118.9%まで来てて、先物側も過熱気味です"},
        {"id": "1", "reply": "これ+50%いくと思います"}]})
    picks = reply_ideas.run()
    assert [p["reply"][:11] for p in picks] == ["HIP-3でもSKHX"]
    assert "今日の返信候補" in json.dumps(isolated, ensure_ascii=False)


def test_news_watch_saves_universe_baseline(monkeypatch):
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    res = news_watch.run({"universe": ["xyz:NVDA", "BTC"], "universe_init": True, "items": []})
    assert store.read_json("hl_universe.json") == ["BTC", "xyz:NVDA"] and res["new"] == 0


def test_worker_ticks_match_cron():
    """Workerの起動条件が、Cron（wrangler.toml）の刻みで実際に当たるか（当たらない条件は一度も動かない）。"""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "worker/src/index.js").read_text(encoding="utf-8")
    toml = (root / "worker/wrangler.toml").read_text(encoding="utf-8")
    step = int(re.search(r'"\*/(\d+) \* \* \* \*"', toml).group(1))
    for mod, val in re.findall(r"getUTCMinutes\(\) % (\d+) === (\d+)", js):
        assert any(m % int(mod) == int(val) for m in range(0, 60, step)), f"% {mod} === {val} は一度も当たらない"
    for val in re.findall(r"getUTCMinutes\(\) === (\d+)", js):
        assert int(val) % step == 0, f"=== {val} は {step}分刻みでは当たらない"


def test_health_flags_silent_news_watch(monkeypatch):
    from aiedit import health

    class R:
        ok = True
        def __init__(self, body): self._b = body
        def json(self): return self._b
    monkeypatch.setattr(health.requests, "get", lambda *a, **k: R({"news_en": {"ok": True}, "official": {"ok": False, "error": "401"}}))
    monkeypatch.setattr(health, "_gh", lambda *a, **k: R({"workflow_runs": [{"created_at": "2026-10-25T00:00:00Z"}]}))
    types = {i["type"] for i in health.worker_checks()}
    assert types == {"worker_watch_broken", "news_watch_silent"}


def test_news_slot_only_uses_pending_news():
    store.write_json("news_facts.json", [
        {"key": "news:a", "status": "posted", "expires_at": "2026-12-31T00:00:00+00:00", "fields": {"headline": "A"}, "summary": "A"},
        {"key": "news:b", "status": "pending", "expires_at": "2026-12-31T00:00:00+00:00", "fields": {"headline": "B"}, "summary": "B"}])
    assert [f["key"] for f in pipeline.news_facts(pending_only=True)] == ["news:b"]
    assert len(pipeline.news_facts()) == 2


def test_name_fixes_applied():
    facts = {"f1": {"fields": {"x": "+1.0%"}}}
    assert checks.render("ドルッケンミラー氏がTrade[XYZ]に出資、{{f1.x}}", facts) == "ドラッケンミラー氏がtrade[XYZ]に出資、+1.0%"


def test_health_retries_announced_but_unposted_news(monkeypatch):
    from aiedit import health
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-29T19:00:00+00:00")
    store.write_json("news/stories.json", {"druck": {"at": "x", "last_post_at": "2026-10-29T18:26:00+00:00"}})
    store.write_json("news_facts.json", [{"key": "news:druck", "status": "pending", "expires_at": "2026-12-31T00:00:00+00:00",
                                          "fields": {}, "summary": ""},
                                         {"key": "news:same-as-posted", "status": "posted", "expires_at": "2026-12-31T00:00:00+00:00",
                                          "fields": {}, "summary": ""}])
    store.write_json("news/stories.json", {"druck": {"at": "x", "last_post_at": "2026-10-29T18:26:00+00:00"},
                                           "same-as-posted": {"at": "x", "last_post_at": "2026-10-29T17:47:00+00:00"}})
    sent = []
    monkeypatch.setattr(health, "_dispatch_news", lambda: sent.append(1) or True)
    actions = []
    issues = health.announced_not_posted(actions)
    assert [i["story"] for i in issues] == ["druck"] and sent and actions  # 投稿済みと記録された話題は出し直さない
    assert store.read_json("news_facts.json")[0]["status"] == "pending"
    assert health.announced_not_posted([]) and len(sent) == 1  # 出し直しは1回だけ


def test_nightly_digest(monkeypatch, isolated):
    from aiedit import digest
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-28T12:35:00+00:00")
    store.record_post({"tweet_id": "1", "slot_key": "20261028-0730", "posted_at": "2026-10-27T22:39:00+00:00",
                       "posted_at_jst": "2026-10-28 07:39", "text": "今朝の米国株は…\n・SOXX", "topic_key": "a"})
    store.record_post({"tweet_id": "2", "slot_key": "20261027-2030", "posted_at": "2026-10-27T12:05:00+00:00",
                       "posted_at_jst": "2026-10-27 21:05", "text": "夜の長文", "topic_key": "b"})
    store.write_json("metrics.json", {"2": {"24h": {"impressions": 69, "likes": 0, "bookmarks": 0}}})
    text = digest.run()
    assert "今日の投稿 1件" in text and "表示69" in text and len(isolated) == 1


def test_system_audit_flags_stale_parts(monkeypatch):
    from aiedit import health, line
    monkeypatch.setenv("AIEDIT_NOW", "2026-10-31T01:00:00+00:00")  # 10:00 JST（土曜）
    monkeypatch.setattr(line, "quota", lambda: {"used": 150, "limit": 200})
    types = {i["type"] for i in health.system_audit()}
    assert {"stale", "learn_missing", "note_article_missing", "line_quota", "followers_missing"} <= types


def test_quote_official_post_for_news():
    d = {"facts": [{"category": "breaking_news", "source": {"url": "https://x.com/tradexyz/status/2115802211305365564"}}]}
    assert pipeline._quote_target(d) == "2115802211305365564"
    d["facts"][0]["source"]["url"] = "https://x.com/someone/status/1"
    assert pipeline._quote_target(d) is None


def test_worker_watches_exchange_incidents():
    # 10/30 バイナンスのハッキング・出金停止を見逃した反省: 大手取引所の重大事件も見張る
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    block = src.split("const NEWS_QUERIES")[1].split("];")[0]
    assert "Binance" in block and "出金停止" in block


def test_news_slot_not_blocked_by_daily_limit(wired, isolated):
    # 10/30 バイナンスの速報が「1日の投稿上限（通常の8件）」で止まった反省: 速報は別枠で数える
    from aiedit.common import now_utc
    d = pipeline.generate()[0]
    for i in range(8):
        store.record_post({"tweet_id": f"t{i}", "slot_key": f"20261026-x{i}", "topic_key": f"x:{i}",
                           "posted_at": now_utc().isoformat(), "text": "x"})
    assert pipeline.publish(d["id"], "approve") == "skipped"
    news = {**d, "id": "20261026-news1200-1", "slot_key": "20261026-news1200", "status": "pending"}
    store.save_draft(news)
    assert pipeline.publish(news["id"], "approve") == "posted"


def test_worker_watches_market_shocks():
    # ハッキングや大きな発表は報道より先に値動きに出る。BTC等の急変も見張る
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    assert "const SHOCKS" in src and "BTC" in src.split("const SHOCKS")[1].split(";")[0]
    # 12/31 BTCが数時間で約7%上げ5万ドル台を回復（1時間では3%に届かず拾えなかった）→ 4時間の値動きも見る・節目の報道も検索する
    assert "BTC" in src.split("const SHOCKS_4H")[1].split(";")[0] and "hypeMove(coin, 240)" in src
    assert "reclaims" in src.split("const NEWS_QUERIES")[1].split("];")[0]
    assert "急変" in Path(__file__).resolve().parents[1].joinpath("prompts/news_triage.md").read_text(encoding="utf-8")


def test_hot_searches_parsed(isolated, monkeypatch):
    from aiedit import sources
    xml = b"""<?xml version="1.0"?><rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
    <item><title>\xe3\x83\x90\xe3\x82\xa4\xe3\x83\x8a\xe3\x83\xb3\xe3\x82\xb9</title><ht:approx_traffic>50000+</ht:approx_traffic>
    <ht:news_item><ht:news_item_title>Binance pauses withdrawals</ht:news_item_title></ht:news_item></item>
    </channel></rss>"""

    class R:
        content = xml
        def raise_for_status(self): pass
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: R())
    rows = sources.hot_searches()
    assert rows[0]["traffic"] == "50000+" and rows[0]["news"] == ["Binance pauses withdrawals"]
    assert "バイナンス（50000+）: Binance pauses withdrawals" in sources.hot_digest()


def test_note_article_uses_week_news(isolated):
    # noteはその週いちばん話題になった出来事を主役にする（10/30 noteの分析）
    from datetime import timedelta
    from aiedit import note_article
    from aiedit.common import now_utc
    store.write_json("news_facts.json", [
        {"key": "news:a", "asof": now_utc().isoformat(), "status": "posted", "fields": {"headline": "新しい話題"}, "summary": "s"},
        {"key": "news:old", "asof": (now_utc() - timedelta(days=9)).isoformat(), "status": "posted", "fields": {"headline": "古い"}, "summary": "s"},
    ])
    got = note_article._week_news_facts()
    assert [f["key"] for f in got] == ["news:a"] and got[0]["category"] == "news"


def test_news_same_event_and_list_triage(isolated, monkeypatch):
    # 10/30: 同じバイナンスの件を別の話題として扱った／AIが配列で返して見張りが止まった／見送りの材料で投稿した
    from aiedit import news_watch
    assert news_watch.same_event("バイナンスで出金を一時停止 影響額は約63億ドル", "バイナンスで史上最大規模の63億ドルハッキング")
    assert not news_watch.same_event("Hyperliquidで新しい市場が上場", "Hyperliquidの建玉が過去最高 HYPE")
    monkeypatch.setattr(news_watch.llm, "generate_json", lambda *a, **k: [{"story_key": "x", "headline": "h"}, "bad"])
    monkeypatch.setattr(news_watch.store, "read_json", lambda *a, **k: [])
    assert news_watch.triage([], [], None) == [{"story_key": "x", "headline": "h"}]


def test_news_slot_ignores_skipped_facts(isolated):
    from datetime import timedelta
    from aiedit.common import now_utc
    exp = (now_utc() + timedelta(hours=5)).isoformat()
    store.write_json("news_facts.json", [{"key": "news:a", "status": "skipped", "expires_at": exp, "fields": {}},
                                         {"key": "news:b", "status": "pending", "expires_at": exp, "fields": {}}])
    assert [f["key"] for f in pipeline.news_facts(pending_only=True)] == ["news:b"]


def test_near_duplicate_word_rejected():
    from aiedit import checks
    errs = checks.check_text("【速報】バイナンスで史上最大規模となるバイナンスがハッキングを受け、資金が流出した。中央の取引所のリスクが改めて意識される。", "news:x")
    assert any("近くで繰り返されている" in e for e in errs)


def test_stale_story_not_posted_as_breaking(isolated):
    # 10/31 1:11 前日のバイナンスの件を【速報】で出した反省: 最初の報道から3時間を過ぎた話題は速報枠で使わない
    from datetime import timedelta
    from aiedit.common import now_utc
    exp = (now_utc() + timedelta(hours=10)).isoformat()
    store.write_json("news_facts.json", [
        {"key": "news:old", "asof": (now_utc() - timedelta(hours=9)).isoformat(), "status": "posted", "expires_at": exp, "fields": {}},
        {"key": "news:old-3", "asof": now_utc().isoformat(), "status": "pending", "expires_at": exp, "fields": {}},
        {"key": "news:new", "asof": now_utc().isoformat(), "status": "pending", "expires_at": exp, "fields": {}},
    ])
    assert [f["key"] for f in pipeline.news_facts(pending_only=True)] == ["news:new"]
    from aiedit import news_watch
    assert news_watch.MAX_POSTS_PER_STORY == 1


def test_skipped_news_not_retried(isolated, monkeypatch):
    # 見送りにした話題（古いICEの件）を、見回りが「投稿されていない」として出し直さない
    from datetime import timedelta
    from aiedit import health
    from aiedit.common import now_utc
    t = (now_utc() - timedelta(minutes=40)).isoformat()
    store.write_json("news/stories.json", {"ice": {"at": t, "last_post_at": t, "posts": 1}})
    store.write_json("news_facts.json", [{"key": "news:ice-3", "status": "skipped", "fields": {}}])
    called = []
    monkeypatch.setattr(health, "_dispatch_news", lambda: called.append(1) or True)
    assert health.announced_not_posted([]) == [] and called == []


def test_old_event_not_announced(isolated, monkeypatch):
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "ice-again", "headline": "古い話", "importance": 5,
                                                            "buzz_fit": 6, "in_scope": True, "fresh": False,
                                                            "sources": ["A", "B"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    sent = []
    monkeypatch.setattr(news_watch.line, "notify", lambda m: sent.append(m))
    r = news_watch.run({"items": [{"title": "ICEの件の再報道", "source": "X"}]})
    assert r["stories"] == [] and sent == []


def test_breaking_means_first_on_the_net(isolated, monkeypatch):
    # 管理者の定義: 速報＝ネット上でいち早くキャッチした情報。ネットに出てから時間がたったものは速報にしない
    from datetime import timedelta
    from aiedit import checks, news_watch
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(hours=7)).isoformat()
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "late", "headline": "遅い話", "importance": 5, "buzz_fit": 6,
                                                            "in_scope": True, "fresh": True, "first_reported_at": old,
                                                            "sources": ["A", "B"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch.line, "notify", lambda m: None)
    assert news_watch.run({"items": [{"title": "遅れて見つけた記事", "source": "X"}]})["stories"] == []
    assert any("速報" in e for e in checks.check_text("【速報】バイナンスでハッキング、出金を一時停止している。中央の取引所の弱さが出た形。", "hl:BNB:oi"))


def test_story_first_seen_hours_ago_is_not_breaking_when_verified_late(isolated, monkeypatch):
    """12/17 08:27: Initia の流出を 01:16 に The Block の1社で見つけ（裏取り待ち）、7時間後に別の2社の新しい記事で裏取りがそろって
    速報を起動 → 投稿側は「初報から3時間を過ぎた」で見送り、見回りが🔴「告知したのに未投稿」。記事の時刻は2社目の新しい記事のもの。"""
    from datetime import timedelta
    from aiedit import health, news_watch
    from aiedit.common import now_utc
    seen = (now_utc() - timedelta(hours=7)).isoformat()
    store.write_json("news/stories.json", {"initia-exploit": {"at": seen, "notified": True, "headline": "Initiaが350万ドルの被害"}})
    monkeypatch.setattr(news_watch, "triage", lambda *a, **k: [{"story_key": "initia-exploit", "headline": "Initiaでハッキング、350万USDC流出",
                                                                 "importance": 5, "buzz_fit": 4, "buzz_reasons": ["速さ", "ラベル", "大きな名前", "数字1つ"],
                                                                 "in_scope": True, "fresh": True,
                                                                 "first_reported_at": (now_utc() - timedelta(minutes=14)).isoformat(),
                                                                 "sources": ["CryptoTicker.io", "TokenPost"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch.line, "notify", lambda m: None)
    started = []
    monkeypatch.setattr(news_watch, "_dispatch_news_slot", lambda *a, **k: started.append(1) or True)
    items = [{"title": "Initia hacked, 3.5M USDC drained", "source": "CryptoTicker.io"},
             {"title": "Initia halts chain after 3.5M USDC exploit", "source": "TokenPost"}]
    assert news_watch.run({"items": items})["stories"] == [] and started == []
    # すでに起動してしまった話題は、見回りが見送りとして記録し、🔴にしない
    last = (now_utc() - timedelta(minutes=40)).isoformat()
    store.write_json("news/stories.json", {"initia-exploit": {"at": seen, "notified": True, "posted_or_queued": True,
                                                              "posts": 1, "last_post_at": last}})
    store.write_json("news_facts.json", [{"key": "news:initia-exploit", "status": "pending", "first_reported_at": last,
                                          "expires_at": (now_utc() + timedelta(hours=10)).isoformat(), "fields": {}, "summary": ""}])
    monkeypatch.setattr(health, "_dispatch_news", lambda: started.append(2) or True)
    actions = []
    assert health.announced_not_posted(actions) == [] and started == [] and actions
    assert store.read_json("news_facts.json")[0]["status"] == "skipped"


def test_note_check_ignores_title_numbers_and_captions():
    # 10/31 タイトルの数字・画像の説明文で、正しく貼られた記事に誤った指摘を送った
    from datetime import datetime
    from aiedit import note_check
    gen = {"md": "# 【歪み】HYPEは$89.27\n\n本文の数字は12.5%です。\n\n![HYPEの値動き](chart:hl:HYPE)\n\nこれまでの流れ。\n\n---\n免責",
           "images": ["a"], "created_at": "2026-10-31T07:44:00+09:00", "title": "【歪み】HYPEは$89.27"}
    text = note_check._plain("<p>本文の数字は12.5%です。</p><figure><img src='x'><figcaption>HYPEの値動き</figcaption></figure><p>これまでの流れ。</p>")
    assert "値動き\nこれまで" in text
    issues = note_check.review("【歪み】HYPEは$89.27", text + "\n売買を勧めるものではありません", 1, None, gen)
    assert not any("89.27" in i for i in issues)


def test_repeated_asof_stamp_collapsed():
    from aiedit import checks
    by_id = {"f1": {"fields": {"a": "-0.56%", "s": "10:27時点"}}, "f2": {"fields": {"a": "-1.73%", "s": "10:27時点"}}}
    out = checks.render("・SP500 {{f1.a}}（{{f1.s}}）\n・XYZ100 {{f2.a}}（{{f2.s}}）", by_id)
    assert out.count("10:27時点") == 1


def test_junk_latin_and_bad_cashtag_rejected():
    from aiedit import checks
    e1 = checks.check_text("値動きが一気に急変するリスクがあるacylglycerと推測している。上位の偏りは残ったまま。", "hl:x")
    assert any("意味不明な英字" in e for e in e1)
    e2 = checks.check_text("関連する$Intercontinental Exchange (ICE)の動きとともにHYPEへの注目が集まっている。", "news:x")
    assert any("銘柄記号ではない" in e for e in e2)
    assert not any("銘柄記号" in e for e in checks.check_text("$NVDAが下げる中、$xyz:NVDA の先物は強い。建玉も増えている。", "hl:x"))


def test_name_fix_xyz100():
    from aiedit import checks
    out = checks.render("・XYZ100（HIP-3） 価格{{f1.a}}\n・XYZ100 {{f1.a}}\n②主要指数であるXYZ100とSP500の価格", {"f1": {"fields": {"a": "$1"}}})
    assert "XYZ100" not in out and "ナスダック100 $1" in out


def test_meeting_gets_scope_and_deletion_reasons(isolated):
    # 11/1 月次会議が「管理者が削除したバイナンス関連はノイズ」と誤解して範囲を狭めた反省
    from aiedit import improve
    store.write_text("improve/incidents.md", "- 削除の理由: 重複と遅れた速報\n")
    mat = improve.materials(monthly=False)
    assert "重複" in "".join(mat["incidents_and_deletion_reasons"])
    assert "前提" in mat["account_scope_set_by_admin"]


def test_old_event_detected_by_earlier_reports(isolated, monkeypatch):
    # 11/1 9月に発表済みのKraken(Payward)の件を、韓国の新しい記事1本から「速報をキャッチ」と2回知らせた
    from datetime import timedelta
    from aiedit import news_watch
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(days=5)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    monkeypatch.setattr(news_watch.sources, "news_items", lambda q, w, lang="ja": [
        {"title": "Kraken parent Payward plans regulated US perpetual futures on Hyperliquid", "published": old}])
    story = {"headline": "【速報】Kraken親会社Payward、Hyperliquidインフラで米国向け無期限先物へ参入", "summary_ja": ""}
    assert news_watch._reported_earlier(story)
    monkeypatch.setattr(news_watch.sources, "news_items", lambda q, w, lang="ja": [])
    assert not news_watch._reported_earlier(story)


def test_x_search_runs_with_small_per_query(isolated, monkeypatch):
    # 10/30〜11/1 per_query=8（APIの最低10件未満）で毎回止まり、同ジャンルの調査が3日止まった
    from aiedit import sources, xapi
    calls = []
    monkeypatch.setattr(xapi, "search_recent", lambda q, n: calls.append(n) or ([], {}))
    monkeypatch.setattr(sources, "_cfg", lambda: {"x": {"enabled": True, "per_query": 8, "monthly_read_limit": 250, "queries": ["a"]}})
    sources.x_search()
    assert calls == [10]


def test_followup_candidates_surface_to_inspection(isolated, monkeypatch):
    # 11/1 扱い済みのバイナンスの件の新しい動き（出金再開・FBI）を、自動の続報を止めた結果、黙って捨てていた
    from datetime import timedelta
    from aiedit import health, news_watch
    from aiedit.common import now_utc
    t = (now_utc() - timedelta(hours=10)).isoformat()
    store.write_json("news_facts.json", [{"key": "news:binance", "asof": t, "status": "posted", "summary": "",
                                          "fields": {"headline": "バイナンスで出金停止"}}])
    store.write_json("news/stories.json", {"binance": {"at": t, "posts": 1, "posted_or_queued": True, "last_post_at": t}})
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "binance", "headline": "バイナンスが出金を再開",
                        "importance": 5, "buzz_fit": 5, "in_scope": True, "fresh": True, "new_development": True,
                        "sources": ["CoinDesk"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "Binance resumes withdrawals", "source": "CoinDesk"}]})
    assert store.read_jsonl("news/followups.jsonl")[-1]["headline"] == "バイナンスが出金を再開"
    from aiedit import line
    monkeypatch.setattr(line, "quota", lambda: None)
    assert any(i["type"] == "followup_candidates" for i in health.system_audit())


def test_repeated_phrase_rejected():
    from aiedit import checks
    errs = checks.check_text("米上場企業が保有するビットコインの売却や担保設定を決議したを決議したってマジか。連鎖が不気味。", "news:x")
    assert any("2回続いている" in e for e in errs)
    assert not any("2回続いている" in e for e in checks.check_text("建玉が増えた。資金調達率も上がった。偏りが強い。", "hl:x"))


def test_note_promoted_on_x_once(isolated, monkeypatch):
    # 11/2 noteの記事の表示が27〜61どまり。Xのフォロワーをnoteへつなぐ導線がなかった
    from aiedit import common, note_check, xapi
    real = common.settings
    monkeypatch.setattr(common, "settings", lambda: {**real(), "note": {**real().get("note", {}), "promo_link": True}})
    store.write_json("note_articles/20261031-0744/meta.json", {"id": "20261031-0744", "title": "【歪み】ICEの参入", "status": "published",
                     "check_ok": True, "note_key": "abc", "published_at": "2026-10-31T07:56:14+09:00", "created_at": "2026-10-31T07:44:00+09:00"})
    store.write_text("note_articles/20261031-0744/article.md", "# 【歪み】ICEの参入\n\n今週は伝統金融が動いた歴史的な1週間でした。\n\n## 見出し\n本文")
    posted = []
    monkeypatch.setattr(xapi, "post", lambda text, **k: posted.append(text) or "t1")
    monkeypatch.setattr(xapi, "upload_image", lambda png: "m1")
    store.write_bytes("note_articles/20261031-0744/image1.png", b"png")
    meta = store.read_json("note_articles/20261031-0744/meta.json")
    note_check.promote(meta, "https://note.com/charisma_hl/n/abc")
    note_check.promote(store.read_json("note_articles/20261031-0744/meta.json"), "https://note.com/charisma_hl/n/abc")
    assert len(posted) == 1 and "https://note.com/charisma_hl/n/abc" in posted[0] and "【歪み】ICEの参入" in posted[0]
    assert store.posts()[-1]["topic_key"] == "note:20261031-0744" and store.posts()[-1]["has_image"]


def test_stale_close_contrast_rejected(monkeypatch):
    # 11/2 12:28・20:46 10/30の$INTCの終値と、今の24時間のナスダック100を対比する誤りを2回出した
    from datetime import datetime
    from aiedit import checks, common
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 11, 2, 20, 46, tzinfo=common.JST))
    bad = "$INTCが前日終値比-28.58%（米国10/30終値）と急落したのに、ナスダック100は24時間騰落率+0.45%と崩れていない。温度差が大きい。"
    assert any("対比" in e for e in checks.check_text(bad, "stock:INTC:big_move", "long"))
    ok = "$AMDが前日終値比-10.88%（米国11/1終値）と急落する一方、先物の24時間の資金調達率はマイナス。"
    assert not any("対比" in e for e in checks.check_text(ok, "stock:AMD:big_move", "long"))


def test_aggregators_and_individual_traders_not_breaking():
    from aiedit import news_watch
    assert not news_watch._verified({"sources": ["BigGo ファイナンス", "JinaCoin"]})
    assert news_watch._verified({"sources": ["CoinDesk", "The Block"]})
    import re
    s = {"headline": "Hyperliquidのトップトレーダー2名、10億ドル超の空売りを構築", "summary_ja": ""}
    assert re.search(r"(トレーダー|クジラ|大口|whale|アドレス)[^。]{0,6}[0-9０-９一二三]\s*(名|人|人の|つ)", s["headline"])


def test_quote_forbidden_does_not_halt(monkeypatch):
    # 11/2 公式の投稿を引用しようとして403（他人の投稿は引用できない）→認証エラー扱いで自動運用が止まった
    import pytest
    from aiedit import xapi

    class R:
        status_code = 403
        text = '{"detail":"You can only reply to or quote posts where you are mentioned or are the author."}'
    monkeypatch.setattr(xapi, "_auth", lambda: None)
    monkeypatch.setattr(xapi.requests, "post", lambda *a, **k: R())
    with pytest.raises(xapi.XPostError):
        xapi.post("本文", quote_id="123")


def test_official_flag_not_trusted_from_ai():
    # 11/3 AIが報道1社の話題を official=true にして、未確認の発言を投稿した
    from aiedit import news_watch
    assert not news_watch._verified({"official": True, "sources": ["bloomingbit"]})
    assert news_watch._verified({"sources": ["@tradexyz（公式）"]})
    assert news_watch._verified({"sources": ["Hyperliquid（オンチェーン）"]})


def test_label_field_mismatch_rejected():
    # 11/3 20:32「QQQ … 安値$699.43」（安値の欄に高値を差し込んだ）
    from aiedit import checks
    facts = {"f1": {"fields": {"price": "$681.09", "high": "$699.43", "low": "$680.33"}}}
    assert any("安値" in e for e in checks.check_template("価格{{f1.price}}、安値{{f1.high}}", facts))
    assert not any("安値" in e for e in checks.check_template("価格{{f1.price}}、安値{{f1.low}}、高値{{f1.high}}", facts))


def test_fit_length_trims_tail_paragraph():
    from aiedit import checks
    t = ("$SKHXの資金調達率が年率+48.5%まで上がっている。価格は-5.08%と下げているのに、ロングがコストを払って粘っている構図。\n\n"
         "建玉は約2.6億ドルで、ここ数日の中でもかなり大きい水準。先物側だけが強気を保っているのは珍しい。\n\n"
         "現物の下げが続くなら、この偏りがどこかで一気にほどける可能性もありそうで、明日の寄り付きまでの動きが気になるところ。")
    assert checks.weighted_length(t) > 280
    out = checks.fit_length(t)
    assert checks.weighted_length(out) <= 280 and out.startswith("$SKHXの資金調達率")


def test_news_items_retried_when_ai_fails(isolated, monkeypatch):
    # 11/4 Geminiの503で判定に失敗した記事が「既読」のまま残り、二度と判定されなかった
    import pytest
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "triage", lambda *a: (_ for _ in ()).throw(RuntimeError("503")))
    with pytest.raises(RuntimeError):
        news_watch.run({"items": [{"title": "新しい記事", "source": "A"}]})
    assert news_watch._id("新しい記事") not in store.read_json("news/seen.json", {})


def test_note_drops_only_unsafe_sentences():
    from aiedit import checks
    facts = {"f1": {"fields": {"price": "$89.27"}}}
    body = "## いま何が起きているか\nHYPEは{{f1.price}}で推移しています。バイナンスでは63億ドルが流出しました。\n\n![HYPEの値動き](chart:hl:HYPE)\n## 次に見るポイント\n流れを追います。"
    out, dropped = checks.drop_unsafe_sentences(body, facts)
    assert "63億ドル" not in out and "{{f1.price}}" in out and "chart:hl:HYPE" in out and len(dropped) == 1
    assert checks.check_template(out, facts) == []


def test_stray_dollar_before_non_price_removed():
    from aiedit import checks
    facts = {"f1": {"fields": {"change_pct": "+5.53%", "asof": "米国11/3終値", "price": "$145.45", "symbol": "COIN"}}}
    out = checks.render("前日比${{f1.change_pct}}、QQQ（${{f1.asof}}）、価格{{f1.price}}、${{f1.symbol}}", facts)
    assert out == "前日比+5.53%、QQQ（米国11/3終値）、価格$145.45、コインベース（$COIN）"


def test_leveraged_etf_vs_underlying_rejected():
    from aiedit import checks
    bad = "SOXXが前日終値比+2.50%と上昇する一方で、HIP-3のSOXL先物は+6.26%とさらに大きく値を飛ばし、強気の歪みが出ている。"
    assert any("レバレッジ型" in e for e in checks.check_text(bad, "hl:xyz:SOXL:x", "long"))
    ok = "$SOXLの資金調達率が年率-304.1%まで沈み込んでいる。ショート側がロングへ莫大なコストを支払い続ける状態。"
    assert not any("レバレッジ型" in e for e in checks.check_text(ok, "hl:xyz:SOXL:x"))


def test_funding_annual_labeled():
    from aiedit import checks
    f = {"f1": {"fields": {"funding_annual": "-246.5%"}}}
    assert checks.render("資金調達率が{{f1.funding_annual}}まで急低下", f) == "資金調達率が年率-246.5%まで急低下"
    assert checks.render("資金調達率は年率{{f1.funding_annual}}", f) == "資金調達率は年率-246.5%"


def test_short_first_line_needs_number():
    from aiedit import checks
    bad = "ビッグテックが急伸する一方で半導体銘柄が急落した背景を見ていく。\n\n$MSFTが+6.68%と買われる一方で、MUは-7.00%と売られている。"
    assert any("1行目に数字がない" in e for e in checks.check_text(bad, "stock:MSFT:x"))
    ok = "$SOXLの資金調達率が年率-304.1%まで沈み込んでいる。\n\nショート側がロングへ莫大なコストを支払い続けている。"
    assert not any("1行目に数字がない" in e for e in checks.check_text(ok, "hl:SOXL:x"))


def test_line_symbol_mismatch_rejected():
    from aiedit import checks
    facts = {"f1": {"fields": {"symbol": "AMD", "change_pct": "-17.26%"}}, "f2": {"fields": {"symbol": "QQQ", "price": "$647.05", "change_pct": "-6.49%"}}}
    bad = "・QQQ 現物価格{{f2.price}}（前日終値比{{f1.change_pct}}）"
    assert any("別の銘柄" in e for e in checks.check_template(bad, facts))
    ok = "・QQQ 現物価格{{f2.price}}（前日終値比{{f2.change_pct}}）\n・AMD {{f1.change_pct}}"
    assert not any("別の銘柄" in e for e in checks.check_template(ok, facts))


def test_first_line_number_ignores_names():
    from aiedit import checks
    bad = "半導体セクターの急落を受けて、$MUのHIP-3先物で何が起きてるのか。\n\n価格$683.53（-11.37%）で出来高が約4.7億ドルまで急増。"
    assert any("1行目に数字がない" in e for e in checks.check_text(bad, "hl:MU:x"))


def test_first_line_futures_symbol_must_match():
    from aiedit import checks
    facts = {"f1": {"fields": {"symbol": "AMD", "change_pct": "-17.26%"}},
             "f2": {"fields": {"coin": "SKHX", "market": "株式先物（HIP-3）", "funding_annual": "+176.6%"}}}
    bad = "なぜ$AMDの先物だけ強烈な金利がついているのか\\n・AMD {{f1.change_pct}}\\n・SKHX 資金調達率{{f2.funding_annual}}"
    assert any("別の銘柄" in e for e in checks.check_template(bad.replace("\\\\n", "\\n"), facts))
    ok = "なぜ$SKHXの先物だけ資金調達率が高いのか\\n・AMD {{f1.change_pct}}\\n・SKHX 資金調達率{{f2.funding_annual}}"
    assert not any("先物の数字は別の銘柄" in e for e in checks.check_template(ok.replace("\\\\n", "\\n"), facts))


def test_mixed_symbols_in_one_line_and_field_names_rejected():
    from aiedit import checks
    facts = {"f5": {"fields": {"symbol": "SOXX", "price": "$131.90"}}, "f14": {"fields": {"symbol": "SOXL", "high": "$28.67"}}}
    assert any("別々の銘柄" in e for e in checks.check_template("・${{f5.symbol}} 価格{{f5.price}}、高値{{f14.high}}", facts))
    assert any("項目名" in e for e in checks.check_text("$AMDが急落。価格$404.40（-17.26%、asof: 米国11/5終値）。売りが続く。", "stock:AMD:x", "long"))


def test_commodity_market_label():
    from aiedit import collect_hyperliquid as ch
    assert ch._market_label({"coin": "xyz:NATGAS", "dex": "xyz"}) == "商品先物（HIP-3）"
    assert ch._market_label({"coin": "xyz:NVDA", "dex": "xyz"}) == "株式先物（HIP-3）"


def test_week_change_ignores_split_jump(monkeypatch):
    """11/7: SOXXの分割（450→131）を「週間-71%」と投稿した。飛びより前の終値は比べない。"""
    from aiedit import collect_stocks, store
    closes = {"SOXX": {"2026-10-28": 521.94, "2026-10-29": 513.86, "2026-10-30": 471.51,
                       "2026-11-02": 453.65, "2026-11-03": 465.0, "2026-11-04": 450.41,
                       "2026-11-05": 131.9, "2026-11-06": 136.53}}
    monkeypatch.setattr(store, "read_json", lambda name, default=None: closes)
    assert collect_stocks.week_change_facts() == []
    assert list(collect_stocks.after_last_break(closes["SOXX"])) == ["2026-11-05", "2026-11-06"]


def test_line_label_borrowed_from_other_fact_is_aligned():
    """11/7: 「・{{f7.coin}}（{{f6.market}}）」で枠を落とした。ラベルだけの借用は行の主役に揃えて通す。"""
    from aiedit import checks
    facts = {
        "f6": {"id": "f6", "fields": {"coin": "xyz:XYZ100", "market": "株式先物（HIP-3）", "price": "$1", "asof": "a"}},
        "f7": {"id": "f7", "fields": {"coin": "xyz:SP500", "market": "株式先物（HIP-3）", "price": "$2", "asof": "a"}},
    }
    t = "【数字】\n・{{f7.coin}}（{{f6.market}}） 価格{{f7.price}}"
    fixed = checks.relink(t, facts)
    assert "{{f7.market}}" in fixed
    assert not checks.check_template(fixed, facts)
    # 数字の借用は直さない（チェックで弾く）
    bad = checks.relink("・{{f7.coin}} 価格{{f6.price}}、{{f7.asof}}", facts)
    assert checks.check_template(bad, facts)


def test_fit_length_drops_last_sentence_before_paragraph():
    """11/7: 281/280の短文で最後の段落ごと落とすと短すぎて諦め、枠を落とした。まず最後の1文を落とす。"""
    from aiedit import checks
    t = ("$RKLBが+14.32%と急騰しているのに、資金調達率が年率-7.6%まで沈んでるの違和感しかない。\n\n"
         "Hyperliquidの株式先物（HIP-3）で日本時間11/7(土) 14:11時点、価格$53.64に対して建玉は約604万ドルまで積まれている。"
         "価格が上がっているのにショート側のコスト負担が重くなっているこのねじれ、どう動くか注目してる。")
    o = checks.fit_length(t, "short")
    assert checks.weighted_length(o) <= 280 and "約604万ドル" in o and "注目してる" not in o


def test_posted_news_not_reused_in_regular_slot_after_12h(monkeypatch):
    """11/7 21:07: 前日朝に速報で出した話題の説明文を、夜の長文が「いま起きてること」にそのまま書いた。"""
    from datetime import timedelta
    from aiedit import pipeline, store
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(hours=40)).isoformat()
    exp = (now_utc() + timedelta(hours=2)).isoformat()
    facts = [{"key": "news:old", "status": "posted", "asof": old, "first_reported_at": old, "expires_at": exp, "fields": {}},
             {"key": "news:new", "status": "posted", "asof": now_utc().isoformat(), "expires_at": exp, "fields": {}}]
    monkeypatch.setattr(store, "read_json", lambda name, default=None: facts if name == "news_facts.json" else default)
    keys = [f["key"] for f in pipeline.news_facts()]
    assert keys == ["news:new"]
    assert {f["key"] for f in pipeline.news_facts(weekly=True)} == {"news:old", "news:new"}


def test_ai_reused_story_key_for_different_event_is_split(isolated, monkeypatch):
    """11/7: KalshiのCFTC承認・株式Perp開始を、AIがHyperliquid StrategiesのFCM申請の話題にまとめた。"""
    from datetime import timedelta
    from aiedit import news_watch
    from aiedit.common import now_utc
    t = (now_utc() - timedelta(hours=30)).isoformat()
    store.write_json("news_facts.json", [{"key": "news:hls-fcm", "asof": t, "status": "posted", "summary": "",
                                          "fields": {"headline": "Hyperliquid Strategies、CFTCへFCM登録を申請"}}])
    store.write_json("news/stories.json", {"hls-fcm": {"at": t, "posts": 1, "posted_or_queued": True, "last_post_at": t,
                                                       "headline": "Hyperliquid Strategies、CFTCへFCM登録を申請"}})
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "hls-fcm", "headline": "KalshiがCFTC承認を受けて株式無期限先物をローンチ",
                        "importance": 5, "buzz_fit": 5, "in_scope": True, "fresh": True, "new_development": True,
                        "sources": ["FinanceFeeds"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "Kalshi launches stock perps", "source": "FinanceFeeds"}]})
    assert not store.read_jsonl("news/followups.jsonl")  # 続報として捨てず、新しい話題として扱う


def test_note_promo_leads_with_number(isolated, monkeypatch):
    """11/7: 「noteで深掘りしました」で始まる紹介は22表示。1行目は記事の中の数字の一文にする。"""
    from aiedit import common, note_check
    real = common.settings
    monkeypatch.setattr(common, "settings", lambda: {**real(), "note": {**real().get("note", {}), "promo_link": True}})
    store.write_text("note_articles/a/article.md", "# 題\n\n今週は大きく動いた1週間でした。\n\nまた、SKHXの資金調達率は年率+138.1%のロング過熱を示しています。")
    t = note_check.promote_text({"id": "a", "title": "題"}, "https://note.com/x")
    assert t.startswith("SKHXの資金調達率は年率+138.1%") and t.endswith("https://note.com/x")


def test_cross_fact_transition_and_unbacked_record_rejected():
    """11/8 10:08: 「年率{{f8}}から{{f6}}へ」（別の銘柄）・材料のない「記録的な急落」で長文を削除した。"""
    from aiedit import checks
    facts = {"f8": {"id": "f8", "category": "week_change", "summary": "SNDK 1週間", "fields": {"coin": "SNDK", "funding_annual": "-16.4%", "week_change_pct": "-28.80%"}},
             "f6": {"id": "f6", "category": "week_change", "summary": "BRENTOIL 1週間", "fields": {"coin": "BRENTOIL", "funding_annual": "-18.5%"}},
             "f9": {"id": "f9", "category": "breaking_news", "summary": "優先手数料が過去最高", "fields": {"headline": "x"}}}
    assert any("から〜へ" in e for e in checks.check_template("資金調達率が年率{{f8.funding_annual}}から{{f6.funding_annual}}へと沈んだ。", facts))
    assert any("記録的" in e for e in checks.check_template("SNDKが{{f8.week_change_pct}}と記録的な急落。", facts))
    assert not any("記録的" in e for e in checks.check_template("{{f9.headline}}で過去最高、SNDKは{{f8.week_change_pct}}。", facts))


def test_weekly_stock_post_gets_chart():
    """11/8 12:16: 米国株の1週間の値動きが主役の長文が図なしで出た（refresh がない材料は図を作っていなかった）。"""
    from aiedit import charts
    wk = lambda s, v: {"kind": "stock", "category": "week_change", "refresh": None, "raw": {"week_change_pct": v},
                       "asof": "2026-11-08T03:00:00+00:00",
                       "fields": {"symbol": s, "asof": "米国11/6(金)終値", "period": "10/30(金)〜11/6(金)の終値"}}
    facts = [wk("ARM", -15.22), wk("AMD", -11.05), wk("NVDA", -3.1)]
    png = charts.build_for_draft({"facts": facts[:2]}, facts)
    assert png and png[:4] == b"\x89PNG"


def test_relink_short_people_counts_from_used_fact():
    """11/8: 「40人のうち8人…買い2人・売り6人」と材料どおりの人数を書いた短文が「データ以外の数字」で破棄された。"""
    from aiedit import checks
    facts = {"f18": {"id": "f18", "fields": {"coin": "HYPE", "top_n": "40人", "holders": "8人", "long_n": "2人", "short_n": "6人",
                                             "long_ratio": "25%"}}}
    t = "上位トレーダー40人のうち${{f18.coin}}を持つ8人は買い2人・売り6人（ロング比率{{f18.long_ratio}}）。"
    fixed = checks.relink(t, facts)
    assert not checks.check_template(fixed, facts)
    assert checks.render(fixed, facts) == checks.render(t.replace("{{f18.coin}}", "HYPE").replace("{{f18.long_ratio}}", "25%"), facts)
    # 材料を使っていない原稿の短い人数は戻さない（偶然の一致で作り話を通さない）
    assert checks.check_template(checks.relink("上位トレーダー40人が買い。", facts), facts)


def test_stale_friday_close_without_asof_rejected(monkeypatch):
    """11/9 08:10: 月曜の朝に、AMDの金曜の+11.04%を時点なしで「現物が大きく買われる日」と書き、HIP-3の24時間と対比した。"""
    from datetime import datetime
    from aiedit import checks, common
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 11, 9, 8, 10, tzinfo=common.JST))
    facts = {"f1": {"kind": "stock", "category": "big_move", "fields": {"symbol": "AMD", "change_pct": "+11.04%", "asof": "米国11/6終値"}},
             "f2": {"kind": "hl", "category": "funding_extreme", "fields": {"coin": "xyz:SKHX", "funding_annual": "-234.5%", "asof": "x"}}}
    errs = checks.check_template("$AMDが{{f1.change_pct}}と上昇する半面、SKHXの資金調達率は{{f2.funding_annual}}。", facts)
    assert any("時点" in e for e in errs) and any("対比" in e for e in errs)
    ok = checks.check_template("$AMDは{{f1.asof}}に{{f1.change_pct}}。", facts)
    assert not any("2日以上前" in e for e in ok)


def test_news_status_field_and_what_as_noun_rejected():
    """11/9 14:51: 「{{f1.who}}の{{f1.what}}が確認されていて、ステータスは{{f1.status}}」で崩れた日本語・内部の項目が出た。"""
    from aiedit import checks
    facts = {"f1": {"category": "breaking_news", "fields": {"who": "W", "what": "利益が2億ドルに", "status": "確定"}}}
    errs = checks.check_template("{{f1.who}}の{{f1.what}}が確認されていて、ステータスは{{f1.status}}。", facts)
    assert any("status" in e for e in errs) and any("what" in e for e in errs)
    assert not checks.check_template("{{f1.who}}、{{f1.what}}。", facts)


def test_trimmed_short_post_keeps_stale_close_asof(monkeypatch):
    """11/9 12:18: 長文の形の原稿を短文の枠で1行目だけに削り、金曜の終値の時点が消えたまま「反発」を投稿した。"""
    import json as _json
    from datetime import datetime
    from pathlib import Path
    from aiedit import common, llm, pipeline
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 11, 9, 12, 18, tzinfo=common.JST))
    d = _json.loads((Path(__file__).parent / "fixtures/draft_20261109_1215.json").read_text(encoding="utf-8"))
    by = {f["id"]: f for f in d["facts"]}
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {"variants": [{"template": d["template"], "style": "x"}], "best": 0})
    monkeypatch.setattr(pipeline.store, "append_jsonl", lambda *a, **k: None)
    fb = []
    assert pipeline._write_once({"id": "1215"}, "", "", list(by.values()), by, "t", "short", fb) is None
    # 12/4〜 この原稿（SOXXの現物とNVDAの先物の対比）は「別々の銘柄の比較」の検出で先に止まる
    assert any("別々の銘柄" in e for e in fb) or (any("長すぎる" in e for e in fb) and any("時点" in e for e in fb))


def test_news_tracking_one_partys_position_pnl_skipped(isolated, monkeypatch):
    """11/9 14:51: Wintermuteのものとされるアドレスの空売り利益を速報で出した（特定の口座の追跡は扱わない）。"""
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "wm", "headline": "WintermuteのHyperliquid空売り利益が2.2億ドル突破",
                        "summary_ja": "空売りポジションの利益が2億2,200万ドルに到達", "importance": 5, "buzz_fit": 6, "in_scope": True,
                        "fresh": True, "sources": ["A（公式）"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "Wintermute short profit", "source": "A"}]})
    assert not [f for f in (store.read_json("news_facts.json", []) or []) if f["key"] == "news:wm"]


def test_us_close_stale_on_monday_before_open(monkeypatch):
    """11/9 月曜: 米国株の材料が金曜の終値しかなく、米国株の枠が全滅・削除。月曜の取引開始前は古いと判定する。"""
    from datetime import datetime, timezone
    from aiedit import pipeline, store
    monkeypatch.setattr(store, "read_json", lambda name, default=None: {"AMD": {"2026-11-05": 1, "2026-11-06": 2}})
    assert pipeline.us_close_stale(datetime(2026, 11, 9, 11, 35, tzinfo=timezone.utc))       # 月曜 20:35 JST
    assert not pipeline.us_close_stale(datetime(2026, 11, 7, 1, 0, tzinfo=timezone.utc))    # 土曜 10:00 JST（金曜の終値は1日前）
    monkeypatch.setattr(store, "read_json", lambda name, default=None: {"AMD": {"2026-11-09": 1}})
    assert not pipeline.us_close_stale(datetime(2026, 11, 9, 22, 40, tzinfo=timezone.utc))   # 火曜 07:40 JST


def test_xyz_market_code_in_prose_and_broken_phrase():
    """11/10 00:43: 「新しい市場「xyz:TTWO」が取引開始」「どのような資金の流れていくのか」を削除。"""
    from aiedit import checks
    t = checks.render("Hyperliquidで新しい市場「xyz:TTWO」が取引開始。$TTWO を見る。", {})
    assert "xyz:" not in t and "TTWO" in t
    assert any("資金の流れていく" in e for e in checks.check_text("新しい市場が10個できた。どのような資金の流れていくのか見たい。", "news:x"))


def test_refresh_keeps_fresh_fact_on_rate_limit(monkeypatch):
    """11/10 08:05: Finnhubの429で作り直せず朝の長文の枠を見送った。集めて30分以内の数字はそのまま使う。"""
    import requests
    from aiedit import collect_stocks, pipeline
    from aiedit.common import now_utc
    f = {"id": "f1", "kind": "stock", "category": "quote", "asof": now_utc().isoformat(), "refresh": {"type": "stock", "symbol": "AVGO"},
         "fields": {"symbol": "AVGO", "price": "$1"}, "raw": {}}
    def boom(_f):
        raise requests.HTTPError("429 Too Many Requests")
    monkeypatch.setattr(collect_stocks, "refresh_fact", boom)
    monkeypatch.setattr(pipeline.checks, "check_text", lambda *a, **k: [])
    monkeypatch.setattr(pipeline.store, "load_draft", lambda *a: None)
    monkeypatch.setattr(pipeline.store, "save_draft", lambda *a: None)
    out = pipeline.refresh_draft({"id": "d-1", "slot_key": "d", "facts": [dict(f, source={})], "template": "AVGO {{f1.price}}",
                                  "format": "short", "topic_key": "t"})
    assert out is not None


def test_missing_to_before_miteiru_fixed():
    """11/10 09:11: 「予兆になる見ている」（と が抜けた）。投稿の直前に自動で直す。"""
    from aiedit import checks
    assert checks.render("予兆になる見ている。", {}) == "予兆になると見ている。"
    assert checks.render("引き金になると見ている。", {}) == "引き金になると見ている。"
    assert checks.render("じっくり見ている。", {}) == "じっくり見ている。"


def test_sector_etf_vs_index_future_rejected():
    """11/10 09:16: SOXX（半導体ETF）+7.49%とナスダック100先物+3.92%の差を「先物が現物と違う」とした。"""
    from aiedit import checks
    t = "SOXXが+7.49%と急伸しているのに対し、ナスダック100先物は+3.92%にとどまっている。"
    assert any("別の指数" in e for e in checks.check_text(t, "hl:x", "long"))
    assert not any("別の指数" in e for e in checks.check_text("QQQが+3.54%、ナスダック100先物は+3.92%。ほぼ同じ動き。", "hl:x", "long"))


def test_deleted_news_fact_not_used_in_regular_slot(monkeypatch):
    """11/10 23:24: 削除した速報（Wintermute）の材料が、通常の短文の枠で使われ再投稿された。"""
    from datetime import timedelta
    from aiedit import pipeline, store
    from aiedit.common import now_utc
    exp = (now_utc() + timedelta(hours=5)).isoformat()
    facts = [{"key": "news:wm", "status": "deleted", "asof": now_utc().isoformat(), "expires_at": exp, "fields": {}},
             {"key": "news:sk", "status": "skipped", "asof": now_utc().isoformat(), "expires_at": exp, "fields": {}}]
    monkeypatch.setattr(store, "read_json", lambda name, default=None: facts if name == "news_facts.json" else default)
    assert pipeline.news_facts() == [] and pipeline.news_facts(weekly=True) == []


def test_trend_article_not_breaking_news(isolated, monkeypatch):
    """11/11 05:35: 「Hyperliquidの株式トークン取引量が拡大」という傾向記事を【速報】で出した。"""
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "tr", "headline": "Hyperliquidの株式トークン取引量が拡大",
                        "summary_ja": "株式トークンとPerpの取引量が急増している", "importance": 5, "buzz_fit": 5, "in_scope": True,
                        "fresh": True, "sources": ["A", "B"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "x", "source": "A"}]})
    assert not [f for f in (store.read_json("news_facts.json", []) or []) if f["key"] == "news:tr"]


def test_x_credits_depleted_notifies_once_per_day(isolated, monkeypatch):
    """11/11 06:08: X APIのクレジット切れ（402）。管理者の支払いが必要なので、LINEは1日1回だけ。"""
    from aiedit import line, pipeline
    sent = []
    monkeypatch.setattr(line, "notify", lambda m, **k: sent.append(m))
    pipeline.notify_credits_depleted()
    pipeline.notify_credits_depleted()
    assert len(sent) == 1 and "クレジット" in sent[0]


def test_note_promo_hook_prefers_sentence_with_ticker(isolated):
    """11/13: 紹介の1行目が「価格は$168.89となり…」と何の価格かわからなかった。銘柄名のある文を優先する。"""
    from aiedit import note_check
    store.write_text("note_articles/b/article.md", "# 題\n\n価格は$168.89となり、前日比-5.47%の値下がり。\n\nNVDAの資金調達率は年率-234.5%まで沈んだ。")
    assert note_check.promote_text({"id": "b", "title": "題"}, "u").startswith("NVDAの資金調達率は年率-234.5%")


def test_line_sends_only_essential(monkeypatch):
    """11/13 管理者: LINEの通知が多すぎて迷惑・noteの依頼が埋もれる。管理者の操作が必要なものだけ送る。"""
    import importlib
    import requests
    from aiedit import line
    line = importlib.reload(line)  # ほかのテスト用の差し替えを外して本物の push を試す
    calls = []
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "t")
    monkeypatch.setenv("LINE_ADMIN_USER_ID", "u")
    monkeypatch.setattr(requests, "post", lambda *a, **k: calls.append(1) or type("R", (), {"status_code": 200, "text": ""})())
    from aiedit import store as _store
    monkeypatch.setattr(_store, "append_jsonl", lambda *a, **k: None)
    assert line.notify("速報をキャッチ") is False and calls == []
    assert line.notify("noteの記事ができました", essential=True) is True and calls == [1]


def test_oi_growth_claim_needs_change_data():
    """11/14 07:52: 建玉合計123.8億ドルを「規模が一段と拡大」と書いたが、実際は前週の146億ドルから減っていた。"""
    from aiedit import checks
    facts = {"f1": {"fields": {"total_oi": "約123.8億ドル", "hip3_oi_change_pct": "+0.2%"}}}
    assert any("変化を示す材料" in e for e in checks.check_template("建玉が{{f1.total_oi}}に達し、規模が一段と拡大している。", facts))
    assert not any("変化を示す材料" in e for e in checks.check_template("HIP-3の建玉は24時間で{{f1.hip3_oi_change_pct}}と増加。", facts))


def test_write_drafts_tracks_tried_symbols(monkeypatch):
    """11/14 10時: 候補が全部失敗したら主役を変えてやり直すため、試した銘柄を記録する。"""
    from aiedit import pipeline
    monkeypatch.setattr(pipeline, "run_writer", lambda *a, **k: None)
    tried = set()
    facts = {"f1": {"id": "f1", "kind": "stock", "fields": {"symbol": "SOXL"}, "key": "stock:SOXL:x"}}
    cands = [{"topic_key": "stock:SOXL:x", "fact_ids": ["f1"], "total": 90, "scores": {}}]
    out = pipeline._write_drafts({"id": "1000w"}, cands, "k", 1, facts, set(), set(), tried,
                                 {"limits": {"max_candidates_per_slot": 3}})
    assert out == [] and "SOXL" in tried


def test_field_name_leak_and_repeated_bullets_rejected():
    """11/14 12:14: 「（市場: 株式先物（HIP-3）、venue: Hyperliquid）」と項目名が出て、SOXLの行を2本並べた。"""
    from aiedit import checks
    assert any("項目名" in e for e in checks.check_text("SOXL 価格$55.98（市場: 株式先物、venue: Hyperliquid）", "hl:x", "long"))
    facts = {"f1": {"fields": {"coin": "SOXL", "price": "$1", "change_pct": "-15%", "funding_annual": "+29.7%", "oi_change_pct": "-33%"}}}
    t = "・SOXL 価格{{f1.price}}、{{f1.change_pct}}、{{f1.funding_annual}}\n・SOXL 建玉{{f1.oi_change_pct}}（{{f1.change_pct}}、{{f1.price}}、{{f1.funding_annual}}）"
    assert any("同じ数字を繰り返して" in e for e in checks.check_template(t, facts))


def test_news_headline_not_embedded_mid_sentence():
    """11/14 20:51: 「ビットコインが{{who}}の急落で{{headline}}となる中」で日本語が崩れた。"""
    from aiedit import checks
    facts = {"f1": {"category": "breaking_news", "fields": {"who": "X", "headline": "清算額が14.1億ドルを突破", "what": "急落した。"}}}
    assert any("見出し" in e for e in checks.check_template("BTCが急落で{{f1.headline}}となる中、資金が流出。", facts))
    assert not any("見出し" in e for e in checks.check_template("「{{f1.headline}}」と報じられた。", facts))


def test_futures_price_not_called_spot():
    """11/14 21:18: SOXLのHIP-3先物の価格を「現物価格$56.00」と書いた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"coin": "xyz:SOXL", "price": "$56.00", "market": "株式先物（HIP-3）"}}}
    assert any("現物" in e for e in checks.check_template("③現物価格{{f1.price}}と先物の乖離", facts))


def test_note_promo_without_link_points_to_profile(isolated, monkeypatch):
    """11/15〜の試み: 紹介投稿に外部リンクを入れず、プロフィールのnoteへ誘導する。"""
    from aiedit import common, note_check
    real = common.settings
    monkeypatch.setattr(common, "settings", lambda: {**real(), "note": {**real().get("note", {}), "promo_link": False}})
    store.write_text("note_articles/c/article.md", "# 題\n\nNVDAの資金調達率は年率-234.5%まで沈んだ。")
    t = note_check.promote_text({"id": "c", "title": "題"}, "https://note.com/x")
    assert "https://" not in t and "プロフィール" in t


def test_trader_addresses_encrypted_at_rest(isolated, monkeypatch):
    """11/16 リポジトリ公開: 上位トレーダーのアドレスを平文で保存しない（読むときは元に戻る）。"""
    addr = "0x" + "ab" * 20
    monkeypatch.setenv("TRADERS_KEY", "k1")
    store.write_json("traders/latest.json", {"positions": {addr: [1]}, "list": [{"address": addr}]})
    raw = (store.DATA_DIR / "traders/latest.json").read_text()
    assert addr not in raw and "enc:" in raw
    assert store.read_json("traders/latest.json")["list"][0]["address"] == addr
    store.write_json("traders/x.json", {"a": addr})
    assert (store.DATA_DIR / "traders/x.json").read_text() == (store.DATA_DIR / "traders/x.json").read_text()
    monkeypatch.delenv("TRADERS_KEY")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    store.write_json("traders/y.json", {"a": addr})
    assert addr not in (store.DATA_DIR / "traders/y.json").read_text()


def test_llm_loads_repairs_trailing_commas():
    # 11/17 朝: 軽量モデルの応答が末尾カンマ付きのJSONで、朝の枠が落ちた
    from aiedit.llm import _loads
    assert _loads('```json\n{\n "drafts": [{"text": "a",},],\n}\n```') == {"drafts": [{"text": "a"}]}
    assert _loads('{"a": 1}') == {"a": 1}


def test_cli_main_does_not_shadow_modules():
    # 11/17: main() の中で `from . import health` と書き、health コマンドが UnboundLocalError で止まった
    import types
    from aiedit import cli
    mods = {k for k, v in vars(cli).items() if isinstance(v, types.ModuleType)}
    assert not (set(cli.main.__code__.co_varnames) & mods)


def test_cli_health_runs(monkeypatch):
    from aiedit import cli, health
    monkeypatch.setattr(health, "run", lambda: {"ok": True})
    assert cli.main(["health"]) == 0


def test_known_stories_covers_weeks_and_merges_followups(monkeypatch):
    # 11/17: 直近15件だけ渡していたため、10/29のICEの件の再報道を新しい話題と誤認した
    from datetime import timedelta
    from aiedit import news_watch, store
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(days=19)).isoformat()
    facts = [{"key": "news:ice-x", "asof": old, "fields": {"headline": "ICEの件"}, "summary": ""},
             {"key": "news:ice-x-2", "asof": old, "fields": {"headline": "ICEの件 続報"}, "summary": ""}]
    facts += [{"key": f"news:k{i}", "asof": now_utc().isoformat(), "fields": {"headline": f"h{i}"}, "summary": ""} for i in range(20)]
    monkeypatch.setattr(store, "read_json", lambda name, default=None: facts if name == "news_facts.json" else default)
    ks = news_watch.known_stories()
    assert [k["story_key"] for k in ks].count("ice-x") == 1 and len(ks) == 21


def test_hl_listing_not_called_spot():
    """11/18 0:43: io:INTCの無期限先物の追加を「現物の取り扱いが拡充」と書いた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"headline": "Hyperliquid、インテル（io:INTC）の市場を追加"}}}
    assert any("現物" in e for e in checks.check_template("{{f1.headline}}。現物の取り扱いが拡充される動き", facts))
    assert not any("無期限先物。上場" in e for e in checks.check_template("{{f1.headline}}。先物の銘柄が増える動き", facts))


def test_index_not_called_semiconductor_index():
    """11/18 08:09: 「①主要な半導体指数であるQQQおよびSPYの下値支持線の動き」と書いた。"""
    from aiedit import checks
    bad = "$TSMが下げた。\n①主要な半導体指数であるQQQおよびSPYの下値支持線の動き"
    assert any("半導体の指数ではない" in e for e in checks.check_text(bad, "stock:TSM:big_move", "long"))
    ok = "$TSMが下げた。\n①半導体指数のSOXXとQQQの動き"
    assert not any("半導体の指数ではない" in e for e in checks.check_text(ok, "stock:TSM:big_move", "long"))


def test_note_drops_dangling_chart_reference():
    """11/18: 図が作れなかったのに本文に「上のチャートが示す通り」が残った。"""
    from aiedit.note_article import drop_dangling_chart_refs
    assert drop_dangling_chart_refs("前置き\n\n上のチャートが示す通り、NVDAは上昇した。") == "前置き\n\nNVDAは上昇した。"
    kept = "\n**▼ここに画像1（株価）を挿入**\n\n上のチャートが示す通り、上昇した。"
    assert drop_dangling_chart_refs(kept) == kept


def test_missing_number_detected():
    """11/18 note: 「最大レバレッジを従来の倍から倍に引き下げる」（数字が抜けた）。"""
    from aiedit import checks
    assert checks.missing_number("最大レバレッジを従来の倍から倍に引き下げる")
    assert not checks.missing_number("最大レバレッジを20倍から10倍に引き下げる。2倍の値動き、+5.5%に達した")


def test_notify_expands_note_url_and_blocks_placeholders(monkeypatch):
    """11/18: 点検からの通知を仮のURL（WORKER/note/...）のまま送りかけた。"""
    import pytest
    from aiedit import cli, line
    sent = []
    monkeypatch.setattr(line, "notify", lambda m, **k: sent.append(m))
    monkeypatch.setenv("LINE_ADMIN_USER_ID", "U1")
    assert cli.main(["notify", "--message", "記事 {note:20261118-0911}"]) == 0
    assert "/note/20261118-0911?k=U1" in sent[-1]
    with pytest.raises(ValueError):
        cli.main(["notify", "--message", "WORKER/note/x"])


def test_news_one_funds_position_closing_skipped(isolated, monkeypatch):
    """11/18 12:31: 「Abraxas Capitalが関連ポジションを清算」を速報で出した（特定のファンドのポジションの追跡）。"""
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "abx", "headline": "Abraxas CapitalがLighterでの資金流出後にポジションを清算",
                        "summary_ja": "大手ファンドが関連ポジションを清算した", "importance": 5, "buzz_fit": 6, "in_scope": True,
                        "fresh": True, "sources": ["A（公式）"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "Abraxas closes positions", "source": "A"}]})
    assert not [f for f in (store.read_json("news_facts.json", []) or []) if f["key"] == "news:abx"]


def test_rank_candidates_prefers_familiar_names_over_score():
    """11/18: 大きな名前の優先が点数順の並べ替えで消え、$CXMT（点数が高い）が $SOXL より先に書かれていた。"""
    from aiedit import pipeline
    facts = {"a": {"kind": "hl", "fields": {"coin": "xyz:CXMT"}}, "b": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}},
             "c": {"kind": "hl", "fields": {"coin": "xyz:NVDA"}}}
    cands = [{"fact_ids": ["a"], "total": 95, "topic_key": "hl:CXMT:funding"},
             {"fact_ids": ["c"], "total": 90, "topic_key": "hl:NVDA:funding"},
             {"fact_ids": ["b"], "total": 85, "topic_key": "hl:SOXL:funding"}]
    order = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"kind": "hl"})]
    # 11/30 効果測定では big_names（69）とその他（78）に差がなかったが、12/9 の効果測定（11/25〜）で
    # 一番通じる主役 117・大きな名前 75・その他 64 → 一番通じる主役 > 大きな名前 > その他
    assert order == ["SOXL", "NVDA", "CXMT"]
    # 極端な数字の馴染みの薄い銘柄（SKHX 資金調達率 -236%）より、極端でない一番通じる主役（SOXL）が先（12/8 朝 $SKHX が主役になった）
    facts2 = {"a": {"kind": "hl", "fields": {"coin": "xyz:SKHX"}, "raw": {"funding_annual_pct": -236.6}},
              "b": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}, "raw": {"change_pct": 1.2}}}
    cands2 = [{"fact_ids": ["a"], "total": 95, "topic_key": "hl:SKHX:funding"},
              {"fact_ids": ["b"], "total": 70, "topic_key": "hl:SOXL:price"}]
    assert [pipeline._cand_symbol(c, facts2) for c in pipeline.rank_candidates(cands2, facts2, {"kind": "hl"})] == ["SOXL", "SKHX"]


def test_unlabeled_dual_prices():
    """11/18 note: NVDAの$161.75（先物）と$155.46（終値）を書き分けず、公開後の確認で食い違いと指摘された。"""
    from aiedit import checks
    bad_title = "【決算の裏側】NVDAが$161.75"
    body = "注目のNVDAは$161.75で推移。\nエヌビディアの現物株（NVDA）は前日比-0.44%の$155.46で引けた。"
    assert checks.unlabeled_dual_prices(bad_title, body)
    ok_title = "【決算の裏側】NVDA先物が$161.75"
    ok_body = "注目のNVDA（HIP-3の先物）は$161.75で推移。\nNVDAは米国11/17終値で$155.46。"
    assert not checks.unlabeled_dual_prices(ok_title, ok_body)


def test_previous_close_next_to_hl_needs_asof(monkeypatch):
    """11/18 21:10: 「$QQQ 前日終値比-0.73%」（11/17の終値）が「日本時間11/18 21:07時点」の見出しの下に時点なしで並んだ。"""
    from datetime import datetime, timezone, timedelta
    from aiedit import checks, common
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 11, 18, 21, 7, tzinfo=timezone(timedelta(hours=9))))
    facts = {"f1": {"kind": "stock", "fields": {"symbol": "QQQ", "change_pct": "-0.73%", "asof": "米国11/17終値"}},
             "f2": {"kind": "hl", "fields": {"coin": "xyz:XYZ100", "change_pct": "-0.34%", "asof": "日本時間11/18 21:07時点"}}}
    bad = "QQQが下落。\n・$QQQ 前日終値比{{f1.change_pct}}\n・ナスダック100 {{f2.change_pct}}（{{f2.asof}}）"
    assert any("終値の時点" in e for e in checks.check_template(bad, facts))
    ok = "QQQが下落。\n・$QQQ 前日終値比{{f1.change_pct}}（{{f1.asof}}）\n・ナスダック100 {{f2.change_pct}}（{{f2.asof}}）"
    assert not any("終値の時点" in e for e in checks.check_template(ok, facts))


def test_kanji_word_repeated_nearby():
    """11/19 07:45: 「全体相場全体に対する警戒感」。"""
    from aiedit import checks
    assert any("全体" in e for e in checks.check_text("$AMDが+5.31%。\n全体相場全体に対する警戒感がデリバティブ側に残っている。" * 2, "stock:AMD:big_move", "short"))
    assert not any("すぐ繰り返" in e for e in checks.check_text("$AMDが+5.31%。\n相場全体に対する警戒感がデリバティブ側に残っている。" * 2, "stock:AMD:big_move", "short"))


def test_incident_aftermath_is_followup_not_breaking(isolated, monkeypatch):
    """11/19: 10/30のバイナンスのハッキングの後日談（アブダビ裁判所の凍結命令）を新しい速報として出そうとした。"""
    from aiedit import news_watch
    from aiedit.common import now_utc
    store.write_json("news_facts.json", [{"key": "news:binance-historic-hack", "status": "posted", "asof": now_utc().isoformat(),
                                          "fields": {"headline": "バイナンスで63億ドルのハッキング発生"}, "summary": ""}])
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "abu", "headline": "アブダビ裁判所、バイナンスハック事件で凍結命令",
                        "summary_ja": "裁判所が凍結命令を出した", "importance": 5, "buzz_fit": 5, "in_scope": True,
                        "fresh": True, "sources": ["A", "B"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "Abu Dhabi court freeze order Binance hack", "source": "A"}]})
    keys = [f["key"] for f in store.read_json("news_facts.json", [])]
    assert keys == ["news:binance-historic-hack"]


def test_relink_adds_close_asof_next_to_hl():
    """11/19 20時台: QQQの終値の時点の書き忘れで案が全部破棄された。破棄せず自動で時点を付ける。"""
    from datetime import datetime, timezone, timedelta
    from aiedit import checks, common
    facts = {"f1": {"kind": "stock", "fields": {"symbol": "QQQ", "change_pct": "-0.73%", "asof": "米国11/18終値"}},
             "f2": {"kind": "hl", "fields": {"coin": "xyz:XYZ100", "change_pct": "-0.34%", "asof": "日本時間11/19 20:38時点"}}}
    t = checks.relink("・$QQQ 前日終値比{{f1.change_pct}}\n・ナスダック100 {{f2.change_pct}}", facts)
    assert "{{f1.change_pct}}（{{f1.asof}}）" in t
    assert not any("終値の時点" in e for e in checks.check_template(t, facts))
    # HLの材料がないときは足さない
    assert "asof" not in checks.relink("・$QQQ 前日終値比{{f1.change_pct}}", {"f1": facts["f1"]})


def test_top_names_cooldown_is_shorter(monkeypatch):
    """11/19 20時台: 前夜21:10の$QQQから23.5時間で「直近に投稿済み」と弾かれた。top_names は20時間で使えるようにする。"""
    from datetime import timedelta
    from aiedit import checks, store
    from aiedit.common import now_utc
    posts = [{"text": "$QQQが下落", "posted_at": (now_utc() - timedelta(hours=23.5)).isoformat(), "topic_key": "stock:QQQ:quote"},
             {"text": "$SKHXの資金調達率", "posted_at": (now_utc() - timedelta(hours=23.5)).isoformat(), "topic_key": "hl:SKHX"}]
    monkeypatch.setattr(store, "recent_posts", lambda h: [p for p in posts if now_utc() - __import__("datetime").datetime.fromisoformat(p["posted_at"]) < timedelta(hours=h)])
    assert not any("直近に投稿済み" in e for e in checks.check_text("$QQQが-0.73%。\n\nナスダック100の先物は資金調達率がプラスのまま、ロングのコストが残っている構図。" , "stock:QQQ:x"))
    assert any("直近に投稿済み" in e for e in checks.check_text("$SKHXが+3.64%。\n\n先物の資金調達率はマイナスのまま、ショートのコストが残っている構図。", "hl:SKHX:x"))


def test_focus_note_expires_and_context_fact_not_breaking(monkeypatch):
    """11/19 管理者の指示: 米中ロ首脳会談の影響を11/20まで盛り込む。期間後は消え、速報枠の材料にはならない。"""
    from datetime import datetime, timezone
    from aiedit import pipeline
    monkeypatch.setattr(pipeline, "settings", lambda: {"focus": {"until": "2026-11-20T23:59:00+09:00", "note": "会談の影響"}})
    assert pipeline.focus_note(datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)) == "会談の影響"
    assert pipeline.focus_note(datetime(2026, 11, 21, 0, 0, tzinfo=timezone.utc)) == ""
    from aiedit import store
    monkeypatch.setattr(store, "read_json", lambda name, default=None: [
        {"key": "news:summit", "status": "context", "expires_at": "2099-01-01T00:00:00+00:00", "asof": "2026-11-19T00:00:00+00:00",
         "fields": {"headline": "h"}, "summary": "s"}] if name == "news_facts.json" else default)
    assert [f["key"] for f in pipeline.news_facts()] == ["news:summit"]
    assert pipeline.news_facts(pending_only=True) == []


def test_reference_posts_ranked_and_copy_guard(isolated, monkeypatch):
    """11/19 管理者の指示: @yozawape の投稿を毎日見て型を参考にする。文章を真似した原稿は弾く。"""
    from aiedit import checks, sources
    from aiedit.common import now_utc
    monkeypatch.setattr(sources, "_cfg", lambda: {"x": {"reference_accounts": ["yozawape"]}})
    t = now_utc().isoformat()
    store.append_jsonl("sources/ref/yozawape.jsonl", {"created_at": t, "text": "弱い投稿", "likes": 1, "reposts": 0, "bookmarks": 0})
    store.append_jsonl("sources/ref/yozawape.jsonl", {"created_at": t, "text": "半導体株が全面安。それでもエヌビディアの先物だけは買われ続けている理由を整理する",
                                                     "likes": 50, "reposts": 10, "bookmarks": 30, "has_media": True})
    top = sources.reference_posts()
    assert top[0]["likes"] == 50 and "@yozawape" in sources.reference_digest()
    copied = "半導体株が全面安。それでもエヌビディアの先物だけは買われ続けている理由を整理する。$NVDAは-5.93%。"
    assert any("似すぎ" in e for e in checks.check_text(copied, "hl:NVDA:x"))


def test_open_before_during_us_session(monkeypatch):
    """11/19 23:33: 「米国市場オープン前のSP500先物」と書いたが、開場（23:30）の3分後だった。"""
    from datetime import datetime, timezone
    from aiedit import checks, common
    t = "米国市場オープン前のS&P500先物、資金調達率が上がっている。\n\nロングの傾きが出ていて、ちょっと引っかかる構図。"
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 11, 19, 14, 33, tzinfo=timezone.utc))  # NY 9:33
    assert any("オープン前" in e for e in checks.check_text(t, "hl:SP500:x"))
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 11, 19, 14, 0, tzinfo=timezone.utc))   # NY 9:00
    assert not any("オープン前" in e for e in checks.check_text(t, "hl:SP500:x"))


def test_breaking_news_summary_numbers_masked_for_writer():
    """11/19 21:15: 速報の要約にあった「65ドル」を全案が書き写して破棄され、香港SFCの速報が出なかった。"""
    import json
    from aiedit import pipeline
    rows = json.loads(pipeline._facts_for_llm([{"id": "f1", "key": "news:x", "category": "breaking_news", "confidence": "confirmed",
                                                "summary": "HYPEの価格は65ドル付近で推移", "fields": {"headline": "h"}}], True))
    assert "65" not in rows[0]["summary"] and "◯ドル" in rows[0]["summary"]


def test_render_dedupes_close_asof():
    """11/21 note: 「NVDAの米国11/20終値が-14.01%（米国11/20終値）」と時点が重なった。"""
    from aiedit import checks
    facts = {"f1": {"kind": "stock", "fields": {"symbol": "NVDA", "change_pct": "-14.01%", "asof": "米国11/20終値"}}}
    out = checks.render("NVDAの{{f1.asof}}が{{f1.change_pct}}（{{f1.asof}}）を記録", facts)
    assert out.count("米国11/20終値") == 1


def test_sell_ratio_label_not_long_ratio():
    """11/21 08:12: 「上位トレーダーの売り比率が4%」と書いたが、値は買い比率（long_ratio）だった。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"symbol": "BTC", "long_ratio": "4%", "short_n": "24人"}}}
    assert any("売り比率" in e for e in checks.check_template("上位トレーダーの売り比率が{{f1.long_ratio}}まで傾く", facts))
    assert not any("売り比率" in e for e in checks.check_template("上位トレーダーの買い比率が{{f1.long_ratio}}まで低下", facts))


def test_week_change_once_per_week(monkeypatch):
    """11/22 10:24: 前日（土）とほぼ同じ「1週間の振り返り」長文が日曜にも出た。週の振り返りは銘柄が違っても週1回。"""
    from datetime import timedelta
    from aiedit import checks, store
    from aiedit.common import now_utc
    posts = [{"text": "先週の振り返り", "topic_key": "hl:xyz:XYZ100:week_change",
              "posted_at": (now_utc() - timedelta(hours=24.5)).isoformat()}]
    monkeypatch.setattr(store, "recent_posts", lambda h: [p for p in posts if now_utc() - __import__("datetime").datetime.fromisoformat(p["posted_at"]) < timedelta(hours=h)])
    assert checks.topic_cooldown_hours("hl:xyz:SP500:week_change") == 120
    assert any("週1回" in e or "同じ話題" in e for e in checks.check_text("今週はS&P500が大きく下げた1週間だった。\n\n先物の資金調達率はプラスのまま残っている構図。", "hl:xyz:SP500:week_change"))


def test_funding_first_line_max_two_per_day(monkeypatch):
    """11/23: 朝から3本続けて1行目が「資金調達率が年率◯%」だった。1日2件まで。"""
    from aiedit import checks, store, common
    from datetime import datetime, timezone, timedelta
    jst = timezone(timedelta(hours=9))
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 11, 23, 12, 10, tzinfo=jst))
    posts = [{"text": "$SOXLの資金調達率が年率+172.6%", "posted_at_jst": "2026-11-23 10:01", "topic_key": "a", "posted_at": "2026-11-23T01:01:00+00:00"},
             {"text": "ナスダック100の資金調達率が高い", "posted_at_jst": "2026-11-23 08:11", "topic_key": "b", "posted_at": "2026-11-22T23:11:00+00:00"}]
    monkeypatch.setattr(store, "recent_posts", lambda h: posts)
    t = "S&P500先物の資金調達率が年率+22.6%まで上がっている。\n\n建玉は約4.6億ドルで、ロングのコストが続いている構図。"
    assert any("資金調達率の投稿" in e for e in checks.check_text(t, "hl:SP500:x"))
    t2 = "S&P500先物の建玉が約4.6億ドルまで積み上がっている。\n\n資金調達率もプラスのままで、ロングのコストが続いている構図。"
    assert not any("資金調達率の投稿" in e for e in checks.check_text(t2, "hl:SP500:x"))


def test_same_symbol_two_markets_rejected():
    """11/23 20:40: 「NVDA $136.04 建玉5.3億ドル」と「NVDA $136.13 建玉949万ドル」（別の運営者の市場）を説明なしで並べた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"coin": "NVDA", "price": "$136.04"}},
             "f2": {"kind": "hl", "fields": {"coin": "NVDA", "price": "$136.13"}},
             "f3": {"kind": "hl", "fields": {"coin": "xyz:SKHX", "price": "$813"}}}
    bad = "・$NVDA 価格{{f1.price}}\n・SKHX 価格{{f3.price}}\n・NVDA 価格{{f2.price}}"
    assert any("別々の市場" in e for e in checks.check_template(bad, facts))
    assert not any("別々の市場" in e for e in checks.check_template("・$NVDA 価格{{f1.price}}\n・SKHX 価格{{f3.price}}", facts))


def test_news_post_no_unfounded_causation():
    """11/23 22:01: 「規制の警戒感からショート側が一気に過熱」（韓国の仮想通貨規制とSKハイニックス株の先物は無関係）。"""
    from aiedit import checks
    bad = "韓国の仮想通貨規制の動きが報じられる中、$SKHXの先物は年率-260.4%。\n\n規制の警戒感からショート側が一気に過熱しているのが気になるな。"
    assert any("因果" in e for e in checks.check_text(bad, "news:south-korea-draft"))
    ok = "韓国で仮想通貨の草案法制が今週公表の見通し。\n\n同じ時間、$BTCの先物の資金調達率は年率+5.2%と落ち着いている。"
    assert not any("因果" in e for e in checks.check_text(ok, "news:south-korea-draft"))


def test_store_redacts_api_keys(isolated):
    """11/24: Finnhubのエラー文（URLにtoken=…）がそのまま下書きの記録に書かれ、公開リポジトリに出ていた。"""
    store.write_json("x.json", {"problems": ["429 for url: https://finnhub.io/api/v1/quote?symbol=ARM&token=abcdEFGH12345678"]})
    store.append_jsonl("x.jsonl", {"e": "https://api.example.com/?apikey=ZZZZ1111yyyy"})
    assert "abcdEFGH" not in (store.DATA_DIR / "x.json").read_text()
    assert "token=***" in (store.DATA_DIR / "x.json").read_text()
    assert "ZZZZ1111" not in (store.DATA_DIR / "x.jsonl").read_text()


def test_note_dangling_this_chart_removed():
    """11/25 note: 図のない段落で「このチャートから読み取れるように」が残った。"""
    from aiedit.note_article import drop_dangling_chart_refs
    assert drop_dangling_chart_refs("前置き\n\nこのチャートから読み取れるように、ショートが過熱している。") == "前置き\n\nショートが過熱している。"


def test_only_claim_requires_largest_move():
    """11/25 20:47: 「なぜ$NVDAだけがこれほど強烈な下落に」と書いたが、MU（-11.01%）のほうが大きく下げていた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "stock", "raw": {"change_pct": -11.01}, "fields": {"symbol": "MU", "change_pct": "-11.01%"}},
             "f2": {"kind": "hl", "raw": {"change_pct": -6.38}, "fields": {"coin": "xyz:NVDA", "change_pct": "-6.38%"}}}
    bad = "なぜ$NVDAだけがこれほど強烈な下落に見舞われているのか\n・MU {{f1.change_pct}}\n・NVDA {{f2.change_pct}}"
    assert any("だけ" in e for e in checks.check_template(bad, facts))
    # 比べた範囲を書く（12/12〜。材料は市場の一部なので「市場で$MUだけ」とは言えない）
    ok = "並べた2銘柄の中で、なぜ$MUだけがこれほど強烈な下落に見舞われているのか\n・MU {{f1.change_pct}}\n・NVDA {{f2.change_pct}}"
    assert not any("だけ" in e for e in checks.check_template(ok, facts))


def test_fast_calls_use_lite_model_first(monkeypatch):
    """11/23〜25: 速報の見張り（10分おき）が主モデルの1日の無料枠を使い、夜の原稿が429で書けなかった。軽い呼び出しは軽量モデルから。"""
    from aiedit import llm
    tried = []

    class R:
        status_code = 200
        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]}
    def post(url, **k):
        tried.append(url.split("/models/")[1].split(":")[0]); return R()
    monkeypatch.setattr(llm.requests, "post", post)
    monkeypatch.setattr(llm, "settings", lambda: {"llm": {"model": "gemini-flash-latest", "fallback_models": ["gemini-flash-lite-latest"]}})
    monkeypatch.setattr(llm, "env", lambda *a, **k: "k")
    assert llm.generate_json("s", "u", fast=True) == {"ok": 1} and tried[-1] == "gemini-flash-lite-latest"
    assert llm.generate_json("s", "u") == {"ok": 1} and tried[-1] == "gemini-flash-latest"


def test_new_listing_not_merged_into_previous_listing(monkeypatch, isolated):
    """12/2・12/3: io:SOXL・xyz:RBLX の新規上場を、前の別銘柄（INTC・WULF）の上場の続報として見送った。"""
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-03T15:00:00+00:00")
    monkeypatch.setattr(news_watch, "_dispatch_news_slot", lambda: True)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    monkeypatch.setattr(news_watch, "same_event", lambda a, b: True)  # 本番では上場の見出しどうしが「同じ出来事」と判定された
    store.write_json("news_facts.json", [{"key": "news:hyperliquid-lists-wulf-perpetual", "kind": "hl", "status": "posted",
                                          "asof": "2026-12-03T13:46:00+00:00", "summary": "Hyperliquid上で新市場 xyz:WULF の取引が始まった",
                                          "fields": {"headline": "Hyperliquid、新市場「xyz:WULF」の無期限先物を上場"}}])
    store.write_json("news/stories.json", {"hyperliquid-lists-wulf-perpetual": {
        "at": "2026-12-03T13:46:00+00:00", "posted_or_queued": True, "notified": True, "posts": 1,
        "headline": "Hyperliquid、新市場「xyz:WULF」の無期限先物を上場", "last_post_at": "2026-12-03T13:46:00+00:00"}})
    monkeypatch.setattr(llm, "generate_json", lambda s, u, **k: {"stories": [
        {"story_key": "hyperliquid-lists-wulf-perpetual", "headline": "Hyperliquid、新市場「xyz:RBLX」の無期限先物を上場",
         # 12/23〜 1銘柄の上場は重要度4では速報にしない（single_hl_listing）。続報と取り違えないかの確認なので重要度5にする
         "summary_ja": "Hyperliquid上で新しい市場 xyz:RBLX の取引が始まった", "importance": 5, "buzz_fit": 4, "in_scope": True,
         "fresh": True, "first_reported_at": "2026-12-03T14:56:00Z", "sources": ["Hyperliquid（オンチェーン）"]}]})
    res = news_watch.run({"items": [{"title": "New market xyz:RBLX", "source": "Hyperliquid"}]})
    assert res["stories"] and res["stories"][0]["story_key"] != "hyperliquid-lists-wulf-perpetual"
    assert "投稿を始めました" in res["actions"][0]


def test_btc_big_move_day_shortens_symbol_cooldown(isolated, monkeypatch):
    """12/4: BTCが2日続けて約-10%なのに、昼の速報で$BTCを使ったため夜の枠で30時間待ちになるところだった。"""
    from aiedit import checks
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-04T12:00:00+00:00")
    store.record_post({"tweet_id": "1", "draft_id": "d", "slot_key": "20261204-news1700", "posted_at": "2026-12-04T00:00:00+00:00",
                       "posted_at_jst": "2026-12-04 09:00", "text": "$BTC が急落"})
    checks.BIG_MOVE_SYMS.clear()
    assert any("直近に投稿済み" in e for e in checks.check_text("$BTCが-9.88%。", "hl:BTC:big_move", "short"))
    checks.BIG_MOVE_SYMS.add("BTC")
    assert not any("直近に投稿済み" in e for e in checks.check_text("$BTCが-9.88%。", "hl:BTC:big_move", "short"))
    checks.BIG_MOVE_SYMS.clear()


def test_add_ja_names_first_mention_only():
    """12/5: ティッカーだけでは何の会社か伝わらない（$SKHX が1行目の投稿は中央値66.5）。最初の1回に社名を添える。"""
    from aiedit import checks
    t = checks.add_ja_names("$SKHXの先物で年率+320.3%。\n\nSKHXの建玉は約1億ドル。")
    assert t.startswith("SKハイニックス（$SKHX）の先物")
    assert t.count("SKハイニックス") == 1
    # 社名がすでにある・括弧の中・速報の見出しの中は書き換えない
    assert checks.add_ja_names("$SKHX（SKハイニックス株の先物）") == "$SKHX（SKハイニックス株の先物）"
    assert checks.add_ja_names("SK Hynix（SKHX）") == "SK Hynix（SKHX）"
    assert checks.add_ja_names("「NVDAの先物を追加」。$NVDA先物は-0.5%。") == "「NVDAの先物を追加」。エヌビディア（$NVDA）先物は-0.5%。"
    # 別の語の一部（EMU・COINBASE）には付けない
    assert checks.add_ja_names("EMU圏とCOINBASE") == "EMU圏とCOINBASE"


def test_render_adds_ja_name():
    from aiedit import checks
    facts = {"f1": {"fields": {"coin": "xyz:SKHX", "symbol": "SKHX", "funding_annual": "+320.3%"}}}
    out = checks.render("${{f1.symbol}}の資金調達率が{{f1.funding_annual}}。", facts)
    assert "SKハイニックス（$SKHX）" in out


def test_funding_direction_must_match_previous_record():
    """12/6 7:59「$SOXLの資金調達率が年率+108.0%まで跳ね上がっている」→ 前夜は年率+620.2%（実際は下がっていた）。"""
    from aiedit import checks
    facts = {"f1": {"fields": {"coin": "xyz:SOXL", "symbol": "SOXL", "funding_annual": "+108.0%", "change_pct": "+14.84%"},
                    "raw": {"funding_annual_pct": 107.99}}}
    up = "${{f1.symbol}}の先物、資金調達率が年率{{f1.funding_annual}}まで跳ね上がっている。"
    assert checks.funding_direction_errors(up, facts, {"SOXL": 620.21})
    # 前の記録より本当に上がっていれば通す・水準だけなら通す
    assert not checks.funding_direction_errors(up, facts, {"SOXL": 5.5})
    # 前の記録がなければ、上がったかどうか分からない（1/1 22:59 $MSTR「年率+92.5%まで跳ね上がってるじゃん」）
    assert any("直前の記録がなく" in e for e in checks.funding_direction_errors(up, facts, {}))
    assert not checks.funding_direction_errors("${{f1.symbol}}の資金調達率は年率{{f1.funding_annual}}。", facts, {})
    assert not checks.funding_direction_errors("${{f1.symbol}}の資金調達率は年率{{f1.funding_annual}}と高い水準。", facts, {"SOXL": 620.21})
    # 値動き（価格）の「急騰」は資金調達率の向きとは別
    assert not checks.funding_direction_errors("${{f1.symbol}}が{{f1.change_pct}}と急騰する中で、資金調達率は年率{{f1.funding_annual}}。", facts, {"SOXL": 620.21})
    # マイナス側: 前の記録 -400% → 今 -100% なのに「沈み込んでいる」は逆
    neg = {"f1": {"fields": {"coin": "xyz:SOXL", "symbol": "SOXL", "funding_annual": "-100.0%"}, "raw": {"funding_annual_pct": -100.0}}}
    assert checks.funding_direction_errors("資金調達率が年率{{f1.funding_annual}}まで沈み込んでいる。", neg, {"SOXL": -400.0})
    assert not checks.funding_direction_errors("資金調達率が年率{{f1.funding_annual}}まで沈み込んでいる。", neg, {"SOXL": 10.0})


def test_recent_funding_reads_previous_facts(tmp_path, monkeypatch):
    import json as _json
    from aiedit import pipeline, store
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-05T23:00:00+00:00")
    (tmp_path / "facts").mkdir()
    def fact(at, v):
        return {"kind": "hl", "fields": {"coin": "xyz:SOXL"}, "raw": {"funding_annual_pct": v}, "asof": at}
    (tmp_path / "facts" / "20261205-2300w.json").write_text(_json.dumps([fact("2026-12-05T14:34:00+00:00", 620.2)]))
    (tmp_path / "facts" / "20261205-2030w.json").write_text(_json.dumps([fact("2026-12-05T11:44:00+00:00", 82.0)]))
    # 今の回（45分以内）と古すぎる記録は使わない
    (tmp_path / "facts" / "20261206-0730w.json").write_text(_json.dumps([fact("2026-12-05T22:57:00+00:00", 108.0)]))
    (tmp_path / "facts" / "20261205-0730w.json").write_text(_json.dumps([fact("2026-12-04T22:32:00+00:00", 6.4)]))
    assert pipeline.recent_funding() == {"SOXL": 620.2}


def test_news_fact_used_at_most_twice(tmp_path, monkeypatch):
    """12/6 10:41: フィデリティのETF申請を、速報・長文に続いて週末の振り返りで3回目に使った。速報＋解説の2回まで。"""
    import json as _json
    from aiedit import pipeline, store
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-06T01:00:00+00:00")
    news = {"key": "news:fid", "status": "posted", "summary": "x", "fields": {"headline": "h"},
            "expires_at": "2026-12-10T00:00:00+00:00", "first_reported_at": "2026-12-05T23:00:00+00:00"}
    (tmp_path / "news_facts.json").write_text(_json.dumps([news]))
    (tmp_path / "drafts").mkdir()
    def draft(name, status="posted"):
        (tmp_path / "drafts" / f"{name}.json").write_text(_json.dumps(
            {"status": status, "facts": [{"key": "news:fid", "category": "breaking_news"}]}))
    draft("20261206-news0828-1")
    assert [f["key"] for f in pipeline.news_facts(weekly=True)] == ["news:fid"]
    draft("20261206-0730w-1", status="deleted")  # 削除した原稿は数えない
    assert [f["key"] for f in pipeline.news_facts(weekly=True)] == ["news:fid"]
    draft("20261206-1000w-1")
    assert pipeline.news_use_counts() == {"news:fid": 2}
    assert pipeline.news_facts(weekly=True) == []
    assert pipeline.news_facts() == []


def test_regular_post_waits_after_recent_post(tmp_path, monkeypatch):
    """12/6: 直前の投稿から45分以内の投稿は中央値59.5（他は82）。通常の投稿は35分あける（速報は待たない）。"""
    import json as _json
    from aiedit import pipeline, store
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-05T03:25:00+00:00")
    (tmp_path / "posts.jsonl").write_text(_json.dumps({"posted_at": "2026-12-05T03:11:00+00:00", "slot_key": "20261205-news1210"}) + "\n")
    w = pipeline.regular_post_wait_seconds("1215w")
    assert 20 * 60 <= w <= 21 * 60 + 1  # 14分前の投稿 → 残り21分待つ
    assert pipeline.regular_post_wait_seconds("news") == 0
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-05T04:00:00+00:00")
    assert pipeline.regular_post_wait_seconds("1215w") == 0  # 49分たっていれば待たない
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-05T03:11:30+00:00")
    assert pipeline.regular_post_wait_seconds("1215w") == pipeline.POST_GAP_MAX_WAIT_SECONDS  # 待つのは最大25分


def test_speculation_not_stated_as_confirmed():
    """12/6 21:08「週明けの現物オープンを見越した先回り買いの波及が確認できる」「ポジション構築が活発化」。"""
    from aiedit import checks
    facts = {"f1": {"fields": {"coin": "NVDA", "symbol": "NVDA", "funding_annual": "+29.0%", "oi": "約2.8億ドル"}}}
    bad = "HIP-3市場では半導体銘柄へのポジション構築が活発化している。週明けの現物オープンを見越した先回り買いの波及が確認できる。${{f1.symbol}}の資金調達率は年率{{f1.funding_annual}}。"
    errs = checks.check_template(bad, facts)
    assert any("推測" in e for e in errs)
    assert any("建玉・出来高" in e for e in errs)
    ok = "${{f1.symbol}}の資金調達率は年率{{f1.funding_annual}}で、建玉は{{f1.oi}}。週明けを見越した先回りの買いっぽいと見ている。"
    assert not any("推測" in e or "建玉・出来高" in e for e in checks.check_template(ok, facts))


def test_funding_baseline_not_read_as_bullish():
    """12/7 7:58「BTCの資金調達率が年率+11.0%と高い水準」→ +11.0%はHyperliquidの基準値（中立）。"""
    from aiedit import checks
    base = {"f1": {"fields": {"coin": "BTC", "symbol": "BTC", "funding_annual": "+11.0%"}, "raw": {"funding_annual_pct": 10.95}}}
    assert checks.funding_baseline_misread("BTCの資金調達率が年率{{f1.funding_annual}}と高い水準にある。", base)
    assert checks.funding_baseline_misread("FRが年率{{f1.funding_annual}}なのは、ここを底と見る買いっぽい。", base)
    assert not checks.funding_baseline_misread("BTCの資金調達率は年率{{f1.funding_annual}}で、ほぼ基準値。", base)
    hot = {"f1": {"fields": {"coin": "SOXL", "funding_annual": "+108.0%"}, "raw": {"funding_annual_pct": 107.99}}}
    assert not checks.funding_baseline_misread("資金調達率が年率{{f1.funding_annual}}と高い水準。", hot)


def test_crypto_linked_stock_ranked_first_on_big_crypto_day():
    """12/5: BTC急落の日に $MSTR の先物を主役にした長文が482表示（BTCそのものは60）。"""
    from aiedit import pipeline
    facts = {"f1": {"kind": "hl", "fields": {"coin": "BTC", "symbol": "BTC"}, "raw": {"change_pct": -14.45}},
             "f2": {"kind": "hl", "fields": {"coin": "xyz:MSTR", "symbol": "MSTR"}, "raw": {"change_pct": -1.0}},
             "f3": {"kind": "hl", "fields": {"coin": "xyz:GOOGL", "symbol": "GOOGL"}, "raw": {"change_pct": -1.0}}}
    cands = [{"fact_ids": ["f3"], "total": 90, "topic_key": "a"}, {"fact_ids": ["f2"], "total": 70, "topic_key": "b"}]
    slot = {"kind": "hl"}
    assert pipeline.rank_candidates(cands, facts, slot)[0]["fact_ids"] == ["f2"]
    # 大きく動いていない日は点数どおり
    calm = dict(facts, f1={"kind": "hl", "fields": {"coin": "BTC"}, "raw": {"change_pct": -1.0}})
    assert pipeline.rank_candidates(cands, calm, slot)[0]["fact_ids"] == ["f3"]


def test_note_intro_sections_required():
    """12/6 会議: note記事の冒頭に「3行でまとめると」「この記事でわかること」が箇条書き3つずつあるか（12/2 の記事は両方無かった）"""
    from aiedit import note_article
    ok = ("リード文。\n\n3行でまとめると\n- a\n- b\n- c\n\nこの記事でわかること\n- x\n- y\n- z\n\n"
          "## 本題の見出し\n本文。\n")
    assert note_article.intro_section_errors(ok) == []
    # 見出し（##）で書いても冒頭のまとめとして数える
    assert note_article.intro_section_errors(ok.replace("3行でまとめると", "## 3行でまとめると")) == []
    # 無い・本題の見出しより後ろにある → 誤り
    assert len(note_article.intro_section_errors("リード文。\n\n## 本題\n本文。\n")) == 2
    late = "リード文。\n\n## 本題\n3行でまとめると\n- a\n- b\n- c\nこの記事でわかること\n- x\n- y\n- z\n"
    assert len(note_article.intro_section_errors(late)) == 2
    # 文を外して空になった項目は数えない
    errs = note_article.intro_section_errors(ok.replace("- b\n", "- \n"))
    assert errs and "2つ" in errs[0]


def test_tests_never_write_real_data_dir():
    """テストの書き込みは一時フォルダに向く（12/7 本番の rejected_variants.jsonl に19件漏れていた）"""
    from aiedit import common
    assert common.ROOT / "data" != store.DATA_DIR
    store.append_jsonl("rejected_variants.jsonl", {"x": 1})
    assert not str(store.DATA_DIR).startswith(str(common.ROOT / "data"))


def test_bare_change_rate_needs_subject():
    """12/7 12:31「変化率は+0.81%と静か」: 価格の変化なのに主語が無い"""
    facts = {"f1": {"id": "f1", "kind": "hl", "fields": {"change_pct": "+0.81%", "oi": "約809万ドル"}}}
    assert any("変化率" in e for e in checks.check_template("変化率は{{f1.change_pct}}と静か。", facts))
    assert not any("変化率" in e for e in checks.check_template("価格は24時間で{{f1.change_pct}}と静か。", facts))
    assert not any("変化率" in e for e in checks.check_template("価格の変化率は{{f1.change_pct}}と静か。", facts))


def test_event_started_hours_ago_is_not_breaking(monkeypatch):
    """12/7 17:43 11時に始まった「米国株の23時間取引」を6時間後に速報枠で出した"""
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-07T08:37:00+00:00")  # 日本時間17:37
    old = {"headline": "米国株の23時間取引が始動、日本時間午前11時から売買可能に", "summary_ja": ""}
    assert news_watch._event_started_long_ago(old)
    # 開始から3時間以内・これからの開始・時刻の書かれていない話題は対象外
    assert not news_watch._event_started_long_ago({"headline": "米国株の取引、日本時間午後3時から開始", "summary_ja": ""})
    assert not news_watch._event_started_long_ago({"headline": "新サービス、日本時間午後11時から開始", "summary_ja": ""})
    assert not news_watch._event_started_long_ago({"headline": "trade[XYZ]、RBLXの無期限先物を上場", "summary_ja": ""})
    # 「23時間取引」の「23時間」を時刻と読まない
    assert not news_watch._event_started_long_ago({"headline": "米国株の23時間取引が始動", "summary_ja": ""})


def test_hip3_funding_baseline_and_long_pref():
    """12/7 20:50 S&P500先物 年率+2.0%（HIP-3の基準値+5.5%より低い）を「ロング選好が続く」と書いた"""
    sp = {"id": "f1", "kind": "hl", "fields": {"coin": "SP500", "market": "株式先物（HIP-3）", "funding_annual": "+2.0%"},
          "raw": {"funding_annual_pct": 2.0}}
    gas = {"id": "f2", "kind": "hl", "fields": {"coin": "NATGAS", "market": "商品先物（HIP-3）", "funding_annual": "-878.4%"},
           "raw": {"funding_annual_pct": -878.4}}
    facts = {"f1": sp, "f2": gas}
    t = "株式指数はロング選好が続く一方、資源は売りが集中。SP500は年率{{f1.funding_annual}}、NATGASは年率{{f2.funding_annual}}。"
    assert any("ロング選好" in e for e in checks.funding_baseline_misread(t, facts))
    # 「通常なら〜ロングが優勢」の対比は対象外
    t2 = "通常、上昇すればロングが優勢になるが、現状は年率{{f2.funding_annual}}と大きなマイナスだ。"
    assert not checks.funding_baseline_misread(t2, facts)
    # HIP-3 の +5.5% を「高い」と書く → 誤り
    sp5 = {"f1": {**sp, "raw": {"funding_annual_pct": 5.5}}}
    assert checks.funding_baseline_misread("SP500の資金調達率は年率{{f1.funding_annual}}と高い。", sp5)
    # 基準値より大きく高いなら「ロング優勢」と書いてよい
    hot = {"f1": {**sp, "raw": {"funding_annual_pct": 97.3}}}
    assert not checks.funding_baseline_misread("ロング優勢で、年率{{f1.funding_annual}}。", hot)


def test_guessed_reason_not_stated_as_fact():
    """12/7 20:50「…しようとする売り手と…買い手の攻防が激化しているからだ」"""
    facts = {"f1": {"id": "f1", "kind": "hl", "fields": {"funding_annual": "-878.4%"}, "raw": {"funding_annual_pct": -878.4}}}
    t = "年率{{f1.funding_annual}}。これはヘッジしようとする売り手と買い手の攻防が激化しているからだ。"
    assert any("からだ" in e for e in checks.check_template(t, facts))
    assert not any("からだ" in e for e in checks.check_template("年率{{f1.funding_annual}}。攻防が激しくなっているっぽい。", facts))


def test_skipped_slot_retried_once_within_grace(monkeypatch):
    """12/7 23時: Geminiの混雑で案が全部破棄され枠を落とした → 10分後に1回だけ同じ枠をやり直す"""
    from aiedit import pipeline
    from aiedit.common import JST
    slot = next(s for s in settings()["slots"] if s["id"] == "2300")
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-07T13:57:00+00:00")  # 22:57
    now = datetime(2026, 12, 7, 22, 57, tzinfo=JST)
    assert pipeline.schedule_slot_retry(slot, "20261207-2300", now)
    assert not pipeline.schedule_slot_retry(slot, "20261207-2300", now)  # やり直しは1回だけ
    # 受付時間（枠の時刻＋120分）に収まらないならやり直さない
    late = datetime(2026, 12, 8, 0, 55, tzinfo=JST)
    assert not pipeline.schedule_slot_retry(slot, "20261207-2300b", late)


def test_top_name_hip3_market_always_collected(monkeypatch):
    """12/8 7:36 半導体が全面安の朝に、出来高上位5に入らなかった $SOXL が材料になく、SKHX が主役になった"""
    big = [{"coin": f"xyz:S{i}", "dex": "xyz", "mark": 100.0, "change_pct": -1.0, "oi_usd": 5e8, "vol_usd": 5e8 - i,
            "funding_annual_pct": 5.5} for i in range(6)]
    soxl = {"coin": "xyz:SOXL", "dex": "xyz", "mark": 40.0, "change_pct": -12.0, "oi_usd": 3e7, "vol_usd": 2e7,
            "funding_annual_pct": 5.5}
    monkeypatch.setattr(collect_hyperliquid, "fetch_markets", lambda: [dict(m) for m in big + [soxl]])
    monkeypatch.setattr(collect_hyperliquid, "_verify_hip3_moves", lambda ms: ms)
    facts = collect_hyperliquid.collect()
    assert any(f["fields"].get("coin") == "SOXL" and f["category"] == "hip3_top" for f in facts)


def test_first_line_needs_subject():
    """12/8 11:19 1行目が「建玉約3.3億ドル、出来高約4.6億ドル。」だけで、何の数字か分からない"""
    errs = checks.check_text("建玉約3.3億ドル、出来高約4.6億ドル。\n\nナスダック100の先物に商いが集まってる。", "news:x", "short")
    assert any("何の数字か" in e for e in errs)
    ok = checks.check_text("$SOXLの先物が-9.48%と急落。\n\n資金調達率は年率-252.8%。", "hl:SOXL:x", "short")
    assert not any("何の数字か" in e for e in ok)


def test_news_post_uses_only_party_numbers():
    """12/9 01:32「io:AMD が上場」の速報に「その裏で、同じ半導体市場の$SKHX」の資金調達率を結び付けた（12/8 SNXX×XYZ100 の再発）。"""
    from aiedit import checks
    news = {"id": "f1", "category": "breaking_news", "fields": {
        "headline": "Hyperliquid上で新しい市場「io:AMD」が取引できるようになった", "what": "AMDの無期限先物市場を追加した。"}}
    skhx = {"id": "f10", "category": "funding_extreme", "fields": {"coin": "SKHX", "funding_annual": "-236.6%"}}
    amd = {"id": "f2", "category": "move", "fields": {"coin": "io:AMD", "change_pct": "+3.1%"}}
    hype = {"id": "f3", "category": "move", "fields": {"coin": "HYPE", "change_pct": "+1.2%"}}
    facts = {"f1": news, "f10": skhx, "f2": amd, "f3": hype}
    assert checks.news_unrelated_market("{{f1.headline}}。\n\nその裏で、$SKHXは{{f10.funding_annual}}。", facts)
    assert not checks.news_unrelated_market("{{f1.headline}}。\n\nAMDは{{f2.change_pct}}。", facts)
    assert not checks.news_unrelated_market("{{f1.headline}}。\n\n$HYPEは{{f3.change_pct}}。", facts)
    # レバレッジ型ETFの速報なら、元の銘柄の数字は当事者
    nvdl = {"f1": {"id": "f1", "fields": {"headline": "Hyperliquid、NVDLの無期限先物を追加"}},
            "f2": {"id": "f2", "fields": {"coin": "xyz:NVDA", "change_pct": "+1%"}}}
    assert not checks.news_unrelated_market("{{f1.headline}}\n\nNVDA {{f2.change_pct}}", nvdl)
    # 当事者の銘柄が見出しにないニュース（Hyperliquid 全体の話）は確かめない
    gen = {"f1": {"id": "f1", "fields": {"headline": "Hyperliquid、耐量子暗号への移行を発表"}},
           "f2": {"id": "f2", "fields": {"coin": "BTC", "change_pct": "+1%"}}}
    assert not checks.news_unrelated_market("{{f1.headline}}\n\nBTC {{f2.change_pct}}", gen)


def test_name_typos_fixed_before_number_check():
    """12/8 23時「ナスタック100」「ナスガック100」の打ち間違いで「100」がデータ以外の数字と判定され、案が破棄された。"""
    from aiedit import checks
    facts = {"f3": {"id": "f3", "fields": {"volume": "約4.6億ドル"}}}
    tmpl = checks.fix_names("ナスタック100先物の出来高は{{f3.volume}}。")
    assert "ナスダック100" in tmpl
    assert not any("データ以外の数字" in e for e in checks.check_template(tmpl, facts))


def test_note_tidy_parens_and_dependent_sentences():
    """12/9 水曜のnote記事: 「BTC（BTC）」「マイクロソフト（MSFT）（MSFT）」「-0.77%（米国12/8終値））」の括弧の重なり、
    外した文を受ける「その結果、」の文が残って意味が逆になった、②③から始まる並び。"""
    from aiedit import checks
    from aiedit.note_article import renumber_circled
    assert checks.tidy_parens("BTC（BTC）の価格") == "BTCの価格"
    assert checks.tidy_parens("マイクロソフト（MSFT）（MSFT）は") == "マイクロソフト（MSFT）は"
    assert checks.tidy_parens("$129.86（-0.77%（米国12/8終値））") == "$129.86（-0.77%、米国12/8終値）"
    assert checks.tidy_parens("SKハイニックス（$SKHX）") == "SKハイニックス（$SKHX）"
    parts = ["買い手が払います。", "売り手が多いと{{f9.bad}}。", "その結果、マイナスへ沈みます。", "次の話。"]
    kept, dropped = checks.drop_with_dependents(parts, [False, True, False, False])
    assert kept == ["買い手が払います。", "次の話。"] and len(dropped) == 2
    # ①だけが残る並びは番号を外す（12/12）
    assert renumber_circled("## 見るポイント\n② A\n③ B\n## 次\n② C") == "## 見るポイント\n① A\n② B\n## 次\nC"


def test_recent_supporting_facts_not_reused_as_lead(monkeypatch):
    """12/9 07:28 の長文で添えた MSFT +3.99%（stock:MSFT:big_move）が、12:19 に主役として同じ数字のまま出た。"""
    from aiedit import pipeline, store
    from aiedit.common import now_utc
    store.save_draft({"id": "20261209-0730-1", "status": "posted", "template": "QQQ {{f3.change_pct}}、MSFT {{f14.change_pct}}",
                      "facts": [{"id": "f3", "key": "stock:QQQ:quote"}, {"id": "f14", "key": "stock:MSFT:big_move"},
                                {"id": "f9", "key": "stock:NVDA:quote"}]})
    store.record_post({"draft_id": "20261209-0730-1", "posted_at": now_utc().isoformat(), "topic_key": "stock:QQQ:quote", "text": "x"})
    keys = pipeline.recent_used_fact_keys(12)
    assert "stock:MSFT:big_move" in keys and "stock:QQQ:quote" in keys
    assert "stock:NVDA:quote" not in keys  # 材料にあっても本文で使っていないものは含めない
    # 一番通じる名前（SOXL）を添えただけなら、6時間たてば主役にしてよい（12/12 12:17 の週の振り返りに添えたSOXLが夜まで使えなかった）
    from datetime import timedelta
    store.save_draft({"id": "20261212-1000w-2", "status": "posted", "template": "AVGO {{f1.week_change_pct}}、SOXL {{f2.change_pct}}",
                      "facts": [{"id": "f1", "key": "stock:AVGO:week_change"}, {"id": "f2", "key": "hl:xyz:SOXL:big_move"}]})
    store.record_post({"draft_id": "20261212-1000w-2", "posted_at": (now_utc() - timedelta(hours=7)).isoformat(),
                       "topic_key": "stock:AVGO:week_change", "text": "y"})
    keys = pipeline.recent_used_fact_keys(12)
    assert "hl:xyz:SOXL:big_move" not in keys and "stock:AVGO:week_change" in keys


def test_stock_slot_ranks_hip3_top_name_first():
    """12/9 12:19 米国株の枠で、Hyperliquid の $SOXL -9.79%（一番通じる主役×極端）が MSFT の終値より後回しにされた。"""
    from aiedit import pipeline
    facts = {"a": {"kind": "stock", "fields": {"symbol": "MSFT"}, "raw": {"change_pct": 3.99}},
             "b": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}, "raw": {"change_pct": -9.79}},
             "c": {"kind": "hl", "fields": {"coin": "BTC"}, "raw": {"change_pct": 1.0}}}
    cands = [{"fact_ids": ["a"], "total": 95, "topic_key": "stock:MSFT:big_move"},
             {"fact_ids": ["c"], "total": 99, "topic_key": "hl:BTC:price"},
             {"fact_ids": ["b"], "total": 85, "topic_key": "hl:xyz:SOXL:price"}]
    order = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"kind": "stock"})]
    assert order[0] == "SOXL" and order[-1] == "BTC"


def test_departments_each_has_watcher_and_report(monkeypatch):
    """12/9 管理者の指示: 部署を作り、各部署に必ず見張りを1人、見張りを統括する部署も作り、報告をLINEで。"""
    from aiedit import departments, line
    cfg = departments.config()
    ids = [d["id"] for d in cfg["departments"]]
    assert "hq" in ids and len(ids) >= 10
    assert all(d.get("watcher") for d in cfg["departments"])
    assert set(ids) - {"hq"} <= set(departments.WATCHERS)
    rec = departments.watch_all()
    assert {d["id"] for d in rec["departments"]} == set(ids)
    assert all(d["status"] in ("green", "yellow", "red") for d in rec["departments"])
    sent = []
    monkeypatch.setattr(departments, "_refresh_today_metrics", lambda now: None)
    monkeypatch.setattr(line, "push", lambda msgs, essential=False: sent.append((msgs, essential)) or True)
    msgs = departments.daily_report(send=True)
    assert len(sent) == 1 and sent[0][1] is True and len(sent[0][0]) == 3  # 1日1通（吹き出し3つ）
    assert all(d["name"] in msgs[1] for d in cfg["departments"])


def test_department_watcher_failure_is_caught_by_hq(monkeypatch):
    """1人の見張りが倒れても、ほかの見張りと統括は動き、統括が🔴で知らせる。"""
    from aiedit import departments
    def boom(now):
        raise ValueError("x")
    monkeypatch.setitem(departments.WATCHERS, "image", boom)
    rec = departments.watch_all()
    by = {d["id"]: d for d in rec["departments"]}
    assert by["image"]["status"] == "red" and by["hq"]["status"] == "red"
    assert any("画像制作部" in f["text"] for f in by["hq"]["findings"])


def test_department_watcher_uses_verified_facts_only():
    """12/9 定点観測の未検証の数字（SOXL -14%。米国の終値と食い違い材料から外された）で誤って警告した。
    見張りは、いちばん新しい枠の材料（安全チェック済み）だけを見る。「news0128」が時刻の順で最後にならないこと。"""
    from datetime import datetime
    from aiedit import departments, store
    from aiedit.common import JST
    store.write_json("facts/20261209-1215.json", [{"kind": "hl", "fields": {"coin": "xyz:SOXL"}, "raw": {"change_pct": -9.5}}])
    store.write_json("facts/20261209-news0128.json", [{"kind": "hl", "fields": {"coin": "xyz:SOXL"}, "raw": {"change_pct": -1.0}}])
    moves = departments._verified_top_moves(datetime(2026, 12, 9, 15, 0, tzinfo=JST))
    assert moves and moves[0][0] == "SOXL" and moves[0][1] == -9.5


def test_every_red_or_yellow_gets_an_automatic_fix(monkeypatch):
    """12/9 管理者の指示「🔴要対応が出たら自動で解決して、私の負担はないようにして」。
    データが空（すべて止まっている）の状態で全部署を点検し、🔴🟡の指摘すべてに自動の対処が付き、日報に🔧で載ること。"""
    from datetime import datetime
    from aiedit import departments, remedies
    from aiedit.common import JST
    fired = []
    monkeypatch.setattr(remedies, "_dispatch", lambda event, payload: fired.append((event, payload["fix"])) or True)
    now = datetime(2026, 12, 12, 23, 30, tzinfo=JST)  # 土曜（note記事の日）の夜
    rec = departments.watch_all(now)
    flagged = [x for d in rec["departments"] for x in d["findings"]]
    assert flagged, "空のデータなら指摘が出るはず"
    assert all(x.get("fix") and x.get("auto") for x in flagged), [x for x in flagged if not x.get("auto")]
    assert ("research", "research") in fired and any(f == "note_article" for _, f in fired)
    msgs = departments.compose_report(now, rec)
    assert "🔧" in msgs[2] and "対処はすべて自動" in msgs[2] and "要対応" not in "".join(msgs)
    # 2時間後の見回りでは、同じ処理を連打しない（間隔と1日の上限）
    n = len(fired)
    departments.watch_all(datetime(2026, 12, 12, 23, 50, tzinfo=JST))
    assert len(fired) == n


def test_outcome_red_starts_a_measure_and_is_not_escalated_as_stuck(monkeypatch):
    """フォロワーなど数字の目標の🔴は、数字の対策（実験）を自動で入れ、編集長への指示に入る。
    対策を実行中なら「6時間以上🔴のまま」として統括に上げ続けない（本当の故障が埋もれる）。"""
    from datetime import datetime, timedelta
    from aiedit import departments, remedies
    from aiedit.common import JST
    now = datetime(2026, 12, 10, 9, 0, tzinfo=JST)
    depts = [{"id": "growth", "findings": [{"level": "red", "text": "フォロワー", "fix": "follow_push"}]}]
    remedies.apply(depts, now)
    assert "開始" in depts[0]["auto"][0]
    assert "follow_push" in remedies.measures(now)
    assert "フォロワーが目標に届いていない" in remedies.measure_notes(now)
    assert remedies.measure_notes(now + timedelta(days=4)) == ""  # 期間が過ぎたら外れる（判定は数字・改善部）
    st = {"departments": [{"id": "growth", "red_since": (now - timedelta(hours=8)).isoformat()}]}
    from aiedit import store
    store.write_json("departments/status.json", st)
    monkeypatch.setitem(departments.WATCHERS, "growth", lambda n: {"report": "x", "findings": [("red", "フォロワー", "follow_push")]})
    rec = departments.watch_all(now)
    hq = next(d for d in rec["departments"] if d["id"] == "hq")
    assert not any("6時間以上" in x["text"] for x in hq["findings"])


def test_events_become_context_material_before_release():
    """イベント先回り部: 公式の予定表で確かめた予定を、発表の18時間前から材料（status: context）と指示に入れる。
    手で入れた材料（news_facts.json）と同じ予定は二重に入れない。発表の時刻を過ぎたら外す。"""
    from datetime import datetime
    from aiedit import events, store
    from aiedit.common import JST
    store.write_json("events.json", [
        {"key": "us-cpi-2026-11", "name": "米国の11月のCPIの発表", "at": "2026-12-10T22:30:00+09:00", "detail": "毎月の物価の統計"},
        {"key": "fomc-2026-12", "name": "米FOMCの結果発表", "at": "2026-12-10T04:00:00+09:00"}])
    store.write_json("news_facts.json", [{"key": "news:fomc-2026-12", "expires_at": "2026-12-09T19:00:00+00:00"}])
    early = datetime(2026, 12, 10, 4, 0, tzinfo=JST)
    assert [e["key"] for e in events.active(early)] == []  # CPIは18時間前（4:30）から。FOMCは手で入れた材料がある
    mid = datetime(2026, 12, 10, 12, 0, tzinfo=JST)
    facts = events.context_facts(mid)
    assert len(facts) == 1 and facts[0]["status"] == "context" and facts[0]["key"] == "event:us-cpi-2026-11"
    assert facts[0]["fields"]["headline"] == "米国の11月のCPIの発表は日本時間12/10(木)午後10時30分"
    assert "結果の予想" in events.focus_text(mid)
    assert events.context_facts(datetime(2026, 12, 10, 23, 0, tzinfo=JST)) == []


def test_night_slots_see_events_36_hours_ahead():
    """12/16〜: 夜の「予定を前にした」投稿は24時間後の表示の中央値216（夜のそれ以外は91）。
    夜（20時〜翌2時）は36時間先の予定（翌々日の早朝の決算など）も材料にする。昼は今までどおり18時間前から。"""
    from datetime import datetime
    from aiedit import events, store
    from aiedit.common import JST
    store.write_json("events.json", [
        {"key": "earnings-mu", "name": "マイクロン（MU）の決算発表", "at": "2026-12-18T06:05:00+09:00",
         "when": "米国12/17(木)の取引終了後（日本時間12/18(金)の早朝）"}])
    store.write_json("news_facts.json", [])
    assert events.active(datetime(2026, 12, 16, 20, 30, tzinfo=JST))  # 33.5時間前の夜
    assert not events.active(datetime(2026, 12, 16, 15, 0, tzinfo=JST))  # 昼は18時間前から
    assert not events.active(datetime(2026, 12, 16, 9, 0, tzinfo=JST))
    assert events.active(datetime(2026, 12, 17, 12, 30, tzinfo=JST))  # 18時間を切った昼


def test_hot_names_from_news_and_x_research():
    """話題便乗部: ニュースの見出しとXの伸びた投稿に多い大きな名前を、多い順に出す（社名・日本語名でも数える）。"""
    from datetime import datetime
    from aiedit import departments, store
    from aiedit.common import JST
    now = datetime(2026, 12, 9, 15, 0, tzinfo=JST)
    store.write_json("sources/news/20261209.json", [{"title": "エヌビディア株が急伸"}, {"title": "Nvidia unveils"},
                                                    {"title": "NVDA record"}, {"title": "テスラの販売"}])
    store.write_json("sources/x/20261208.json", [{"text": "$NVDA すごい", "likes": 50}])
    hot = departments.hot_names(now)
    assert hot and hot[0][0] == "NVDA"
    assert all(s != "TSLA" for s, _ in hot)  # 1回だけの名前は話題に入れない


def test_calendar_updates_itself_from_finnhub_and_fed_page():
    """12/9 管理者の指示「私が何もしなくても、常に最新を」: 予定表（決算・FOMC）を毎日自動で更新する。
    決算は時刻が「取引終了後」までしか決まっていないので、日本時間の時刻を書かない。"""
    from aiedit import events
    cal = [{"symbol": "MU", "date": "2026-12-17", "hour": "amc"}, {"symbol": "ZZZZ", "date": "2026-12-17", "hour": "amc"},
           {"symbol": "NVDA", "date": "2027-02-24", "hour": "bmo"}]
    evs = events.earnings_events(cal, {"MU", "NVDA"}, {"MU": "マイクロン", "NVDA": "エヌビディア"}, "2026-12-09")
    assert [e["key"] for e in evs] == ["earnings-mu-2026-12-17", "earnings-nvda-2027-02-24"]
    assert evs[0]["when"] == "米国12/17(木)の取引終了後（日本時間12/18(金)の早朝）"
    assert evs[0]["name"] == "マイクロン（MU）の決算発表"
    assert events._label(evs[1]) == "米国2/24(水)の取引開始前（日本時間2/24(水)の夜）"
    html = ('<h4>2027 FOMC Meetings</h4><div class="fomc-meeting__month x"><strong>January</strong></div>'
            '<div class="fomc-meeting__date x">26-27</div><div class="fomc-meeting__month x"><strong>Apr/May</strong></div>'
            '<div class="fomc-meeting__date x">30-1*</div>')
    fo = events.fomc_events(html, "2026-12-09")
    assert fo[0]["key"] == "fomc-2027-01" and fo[0]["at"] == "2027-01-28T04:00:00+09:00"
    assert fo[1]["key"] == "fomc-2027-05" and fo[1]["at"].startswith("2027-05-02T03:00")  # 夏時間は日本時間3時


def test_measures_are_judged_automatically_and_failed_ones_rest(monkeypatch):
    """実験部: 数字の対策は期間が終わったら自動で判定し、効かなかったものは7日間使わない（別の対策は定期点検で）。"""
    from datetime import datetime, timedelta
    from aiedit import remedies, store
    from aiedit.common import JST
    start = datetime(2026, 12, 9, 16, 0, tzinfo=JST)
    remedies._activate("top_lead", start, "posting")  # 12/9 16時〜12/11 16時
    posts, metrics = [], {}
    for day, imp in (("2026-12-02", 600), ("2026-12-03", 600), ("2026-12-04", 600), ("2026-12-05", 600), ("2026-12-06", 600),
                     ("2026-12-07", 600), ("2026-12-08", 600), ("2026-12-10", 300), ("2026-12-11", 300)):
        tid = f"t{day}"
        posts.append({"tweet_id": tid, "posted_at_jst": f"{day} 10:00", "posted_at": f"{day}T01:00:00+00:00", "slot_key": "x", "text": "a"})
        metrics[tid] = {"24h": {"impressions": imp, "profile_clicks": 1}}
    for p in posts:
        store.append_jsonl("posts.jsonl", p)
    store.write_json("metrics.json", metrics)
    assert remedies.judge_measures(start + timedelta(days=2)) == []  # 24時間後の数字が出そろうまで待つ
    out = remedies.judge_measures(start + timedelta(days=3, hours=4))
    assert len(out) == 1 and "効かなかった" in out[0] and "自動判定・判定済み" in store.read_text("experiments.md", "")
    txt = remedies._activate("top_lead", start + timedelta(days=4), "posting")
    assert "前回効かなかった" in txt and "top_lead" not in remedies.measures(start + timedelta(days=4))


def test_effective_measure_is_fixed_into_instructions(monkeypatch):
    """12/16 topic_mention が「効いた（+24%）」と判定されたのに、期間が終わると指示から消えた（固定する仕組みがなかった）。
    効いた対策は fixed_measures.json に入り、期間が終わっても編集長・執筆AIへの指示に残る。"""
    from datetime import datetime, timedelta
    from aiedit import remedies, store
    from aiedit.common import JST
    start = datetime(2026, 12, 9, 16, 0, tzinfo=JST)
    remedies._activate("topic_mention", start, "topic")  # 1日
    posts, metrics = [], {}
    for day, imp in (("2026-12-02", 300), ("2026-12-03", 300), ("2026-12-04", 300), ("2026-12-05", 300), ("2026-12-06", 300),
                     ("2026-12-07", 300), ("2026-12-08", 300), ("2026-12-09", 600), ("2026-12-10", 600)):
        tid = f"t{day}"
        posts.append({"tweet_id": tid, "posted_at_jst": f"{day} 10:00", "posted_at": f"{day}T01:00:00+00:00", "slot_key": "x", "text": "a"})
        metrics[tid] = {"24h": {"impressions": imp, "profile_clicks": 1}}
    for p in posts:
        store.append_jsonl("posts.jsonl", p)
    store.write_json("metrics.json", metrics)
    later = start + timedelta(days=2, hours=4)
    out = remedies.judge_measures(later)
    assert len(out) == 1 and "効いた" in out[0] and "指示に固定した" in out[0]
    assert "topic_mention" in remedies.fixed_measures()
    assert "topic_mention" not in remedies.measures(later)  # 期間は終わっている
    assert remedies.MEASURES["topic_mention"][2] in remedies.measure_notes(later + timedelta(days=10))


def test_headline_must_close_the_sentence():
    """12/9 20:36「① {{headline}}直後の先物価格…の反応」: 予定の見出しのあとに「直後の」とつなぎ、日本語が崩れた。
    見出しは「。」か改行で閉じる（または「」で囲む）。"""
    from aiedit import checks
    facts = {"f2": {"category": "breaking_news", "fields": {"headline": "決算発表は米国12/9の取引終了後"}}}
    bad = "① {{f2.headline}}直後の先物価格の反応"
    ok1 = "{{f2.headline}}。\n先物の反応を見る"
    ok2 = "「{{f2.headline}}」の直後の反応"
    def errs(t):
        return any("文の途中" in e for e in checks.check_template(t, facts))
    assert errs(bad) and not errs(ok1) and not errs(ok2)


def test_note_promo_uses_title_coin_written_in_japanese(tmp_path):
    """12/16 19:36 タイトルは「BTCが-6.23%」なのに、本文は「ビットコイン」と書いていたため、S&P500 の資金調達率の文が紹介の1行目になった。
    タイトルの銘柄は日本語名で書かれた文も同じ主役として優先する。"""
    from aiedit import note_check, store
    art = store.DATA_DIR / "note_articles/20261216-0926"
    art.mkdir(parents=True, exist_ok=True)
    (art / "article.md").write_text("# t\n\nHyperliquidのHIP-3の株式先物でも、SP500の資金調達率は年率-13.0%とマイナス圏にあります。\n\n"
                                    "ビットコインの資金調達率は年率-11.6%とマイナスで、売りを持つ側が手数料を払う状態です。\n", encoding="utf-8")
    text = note_check.promote_text({"id": "20261216-0926", "title": "【急落の裏側】BTCが-6.23%、オンチェーンに出た歪み"}, "https://note.com/x")
    assert text.startswith("ビットコインの資金調達率は年率-11.6%")


def test_note_promo_does_not_start_with_for_example(tmp_path):
    """12/9 19:45 noteの紹介が「例えば、商品先物市場のNATGASでは…」で始まった（タイトルの主役は BTC）。
    1行目は「例えば」などで始めず、タイトルの銘柄の文を優先する。"""
    from aiedit import note_check, store
    art = store.DATA_DIR / "note_articles/20261209-0743"
    art.mkdir(parents=True, exist_ok=True)
    (art / "article.md").write_text("# t\n\n例えば、商品先物市場のNATGASでは資金調達率が年率-999.3%という極端なショート過熱です。\n\n"
                                    "BTCの価格は$47,509となり、建玉は約22.0億ドルに達しています。\n", encoding="utf-8")
    text = note_check.promote_text({"id": "20261209-0743", "title": "【急落の裏側】BTC$47,509で出た歪み"}, "https://note.com/x")
    assert text.startswith("BTCの価格は$47,509")
    assert not text.startswith("例えば")


def test_news_writer_does_not_get_duplicate_what_or_status():
    """12/10 1:24 アクセンチュアの上場の速報: 見出しと説明がほぼ同じで、6案すべてが両方を書いて破棄（速報を出せなかった）。
    ほぼ同じなら説明（what）を執筆AIに渡さない。内部の項目（status）も渡さない。"""
    import json
    from aiedit import pipeline
    f = {"id": "f1", "key": "news:x", "category": "breaking_news", "confidence": "confirmed", "summary": "s",
         "fields": {"headline": "Hyperliquid、アクセンチュア（xyz:ACN）の無期限先物を上場",
                    "what": "Hyperliquid上でアクセンチュア（xyz:ACN）の取引市場が新たに追加された。", "status": "確定", "who": "Hyperliquid"}}
    row = json.loads(pipeline._facts_for_llm([f], with_fields=True))[0]
    assert "what" not in row["fields"] and "status" not in row["fields"] and row["fields"]["headline"]
    assert f["fields"]["what"]  # 元の材料は変えない


def test_worker_watches_scheduled_event_results():
    # 12/10 FOMCの利上げ（04:00）を見張りが拾えず、2時間17分遅れて手動で出した反省:
    # 予定表の発表時刻から90分は、結果（公式の発表・報道）を探しにいく
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    q = src.split("function eventQueries")[1].split("\nfunction ")[0]
    for kind in ("fomc-", "us-cpi-", "us-jobs-", "us-pce-", "boj-", "earnings-"):
        assert kind in q
    # 予定表の種類（キーの頭）は、Workerの検索語と速報の見張りの重要度の両方にある（12/17 PCE を足した）
    import json as _json
    from aiedit import news_watch
    kinds = {e["key"].rsplit("-", 2)[0] + "-" for e in _json.loads(Path(__file__).resolve().parents[1].joinpath("data/events.json").read_text(encoding="utf-8"))
             if not e["key"].startswith("earnings-")}
    for kind in kinds:
        assert kind in q and any(kind == pre for pre, _ in news_watch.EVENT_IMPORTANCE), kind
    assert "federalreserve.gov/feeds/press_monetary.xml" in src
    watch = src.split("async function newsWatch")[1].split("\nasync function ")[0]
    assert "eventResults(env, t, fallback)" in watch and "[...results," in watch
    assert 'step("fed_rss"' in src and 'step("events_due"' in src


def test_google_refusal_falls_back_to_github_search(isolated, monkeypatch):
    # 12/10 朝 Google ニュースがWorker（Cloudflare）に503を返し、見張りが何も拾えなかった反省:
    # 断られた検索語は GitHub が代わりに検索し、新しい記事があるときだけ本体（data-writer）を動かす
    from pathlib import Path
    import requests
    from aiedit import news_watch
    from aiedit.common import now_utc
    root = Path(__file__).resolve().parents[1]
    src = (root / "worker/src/index.js").read_text(encoding="utf-8")
    assert "payload.google_fallback = fallback" in src and "newsFailed" in src
    # Google に頼らない2本目の目（主要な報道機関の自前のRSS）も見る
    assert "const FEEDS" in src and "fetchFeeds(t)" in src and "...feeds," in src
    wf = (root / ".github/workflows/news-watch.yml").read_text(encoding="utf-8")
    assert "news-search" in wf and "NEWS_FALLBACK_ITEMS" in wf
    assert wf.index("search:") < wf.index("group: data-writer")  # 検索の部分は順番待ちに入らない

    pub = now_utc().strftime("%a, %d %b %Y %H:%M:%S GMT")
    xml = f"""<rss><channel><item><title>Broadcom tops estimates - CNBC</title><pubDate>{pub}</pubDate><source url="x">CNBC</source></item>
    <item><title>old story</title><pubDate>Mon, 07 Dec 2026 00:00:00 GMT</pubDate><source>X</source></item></channel></rss>"""

    class R:
        text = xml
        status_code = 200
        def raise_for_status(self): pass
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(requests, "get", lambda *a, **k: R())
    after = (now_utc() - timedelta(minutes=25)).isoformat()
    found = news_watch.google_search([{"q": "AVGO earnings", "lang": "en", "after": after, "event": "earnings-avgo-2026-12-09"},
                                      {"q": "Broadcom", "lang": "en", "after": after}])
    assert [i["title"] for i in found] == ["Broadcom tops estimates - CNBC"] and found[0]["event"] == "earnings-avgo-2026-12-09"
    assert news_watch.fallback_needs_watch({}, found)
    store.write_json("news/seen.json", {news_watch._id(found[0]["title"]): now_utc().isoformat()})
    assert not news_watch.fallback_needs_watch({}, found)          # 既に見た記事だけなら動かさない
    assert news_watch.fallback_needs_watch({"items": [{"title": "x"}]}, found)


def test_high_low_must_be_labeled():
    # 12/10 07:53「③ MU現物の$739.76に向けた動き」: 当日の高値を「高値」と書かず、上の行の価格$739.08と区別できなかった
    from aiedit import checks
    facts = {"f14": {"fields": {"high": "$739.76", "low": "$664.01", "price": "$739.08"}}}
    assert any("高値" in e for e in checks.check_template("③ MU現物の{{f14.high}}に向けた動き", facts))
    assert not any("高値" in e for e in checks.check_template("MUは高値{{f14.high}}をつけた", facts))
    assert any("安値" in e for e in checks.check_template("下は{{f14.low}}まで", facts))
    assert not any("安値" in e for e in checks.check_template("安値は{{f14.low}}", facts))


def test_lead_that_moved_again_is_not_blocked_by_cooldown(isolated):
    # 12/10 朝: 23:43 に $SOXL +1.60% を出した8時間後、SOXL が +17.46% まで動いたのに
    # 「直近に投稿済み（切り口12時間・一番通じる主役10時間）」で主役にできず、MU が主役になった
    from aiedit import pipeline
    from aiedit.common import now_utc
    store.save_draft({"id": "20261209-2300-1", "status": "posted", "template": "{{f2.price}}・{{f2.change_pct}}",
                      "facts": [{"id": "f2", "key": "hl:xyz:SOXL:hip3_top", "fields": {"coin": "xyz:SOXL", "change_pct": "+1.60%"}}]})
    store.record_post({"draft_id": "20261209-2300-1", "posted_at": now_utc().isoformat(), "topic_key": "hl:xyz:SOXL:hip3_top",
                       "text": "今夜の$SOXLは+1.60%"})
    big = {"id": "f5", "key": "hl:xyz:SOXL:hip3_top", "fields": {"coin": "xyz:SOXL", "change_pct": "+17.46%"}}
    small = {"id": "f5", "key": "hl:xyz:SOXL:hip3_top", "fields": {"coin": "xyz:SOXL", "change_pct": "+3.10%"}}
    assert pipeline.moved_again_syms([big]) == {"SOXL": "+1.60% → +17.46%"}
    assert pipeline.moved_again_syms([small]) == {}
    checks.MOVED_AGAIN_SYMS.clear()
    assert any("直近に投稿済み" in e for e in checks.check_text("$SOXLが+17.46%", topic_key="hl:xyz:SOXL:hip3_top"))
    checks.MOVED_AGAIN_SYMS.add("SOXL")
    try:
        assert not any("主役の銘柄" in e for e in checks.check_text("$SOXLが+17.46%", topic_key="hl:xyz:SOXL:hip3_top"))
    finally:
        checks.MOVED_AGAIN_SYMS.clear()


def test_moved_again_lead_is_not_skipped_before_writing(isolated, monkeypatch):
    """12/17 07:30: SOXL を前夜23:36に+8.93%で出し、朝に+20.76%まで動き直した。チェックは通すのに、
    書く前の飛ばし（_write_drafts の recent_syms）に例外がなく、自動で足した SOXL の候補が飛ばされて QQQ が主役になった。"""
    from aiedit import pipeline
    checks.MOVED_AGAIN_SYMS.clear()
    try:
        assert "SOXL" in pipeline.skip_syms({"SOXL", "MU"}, set(), False)
        checks.MOVED_AGAIN_SYMS.add("SOXL")
        assert pipeline.skip_syms({"SOXL", "MU"}, set(), False) == {"MU"}
        # 1巡目で失敗した銘柄は、動き直していても2巡目では避ける
        assert pipeline.skip_syms({"SOXL", "MU"}, {"SOXL"}, True) == {"MU", "SOXL"}
        facts = {"f1": {"id": "f1", "key": "hl:xyz:SOXL:hip3_top", "kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "+20.76%"}}}
        calls = []
        monkeypatch.setattr(pipeline, "run_writer", lambda slot, cand, fb: calls.append(cand["topic_key"]) or None)
        cfg = {"limits": {"max_candidates_per_slot": 2}}
        cands = [{"topic_key": "hl:xyz:SOXL:hip3_top", "fact_ids": ["f1"], "total": 80}]
        pipeline._write_drafts({"id": "1000"}, cands, "k", 1, facts, set(), pipeline.skip_syms({"SOXL"}, set(), False), set(), cfg)
        assert calls == ["hl:xyz:SOXL:hip3_top"]
        # 12/17 10:30: 前夜と同じ切り口（hl:xyz:SOXL:big_move）でも、動き直していれば話題の間隔で飛ばさない
        calls.clear()
        cands = [{"topic_key": "hl:xyz:SOXL:big_move", "fact_ids": ["f1"], "total": 95}]
        pipeline._write_drafts({"id": "1000"}, cands, "k", 1, facts, {"hl:xyz:SOXL:big_move"}, set(), set(), cfg)
        assert calls == ["hl:xyz:SOXL:big_move"]
        from aiedit.common import now_utc
        store.record_post({"draft_id": "d1", "posted_at": now_utc().isoformat(), "topic_key": "hl:xyz:SOXL:big_move",
                           "text": "$SOXLが24時間で+8.93%"})
        assert not any("同じ話題" in e for e in checks.check_text("SOXLが24時間で+23.17%。", "hl:xyz:SOXL:big_move"))
        checks.MOVED_AGAIN_SYMS.clear()
        assert any("同じ話題" in e for e in checks.check_text("SOXLが24時間で+23.17%。", "hl:xyz:SOXL:big_move"))
        calls.clear()
        pipeline._write_drafts({"id": "1000"}, cands, "k", 1, facts, {"hl:xyz:SOXL:big_move"}, set(), set(), cfg)
        assert calls == []
    finally:
        checks.MOVED_AGAIN_SYMS.clear()


def test_three_times_leveraged_etf_description_is_not_a_stray_number():
    """12/17 07:30: 「3倍レバレッジ型の$SOXL」が「データ以外の数字 ['3']」で破棄された。3倍の商品を言う文の中だけ通す。"""
    facts = {"f48": {"fields": {"coin": "xyz:SOXL", "symbol": "SOXL", "price": "$35.1"}},
             "f5": {"fields": {"symbol": "SOXX", "change_pct": "+7.1%"}}}
    ok = "HIP-3の先物市場でも3倍レバレッジ型の$SOXLに商いが集中している。・半導体ブル3倍先物（{{f48.symbol}}）：{{f48.price}}"
    assert not any("データ以外の数字" in e for e in checks.check_template(ok, facts))
    # 3倍の商品でない銘柄・レバレッジの倍率の話には使わせない
    assert any("データ以外の数字" in e for e in checks.check_template("3倍レバレッジ型の$SOXXは{{f5.change_pct}}。", facts))
    assert any("データ以外の数字" in e for e in checks.check_template("SOXLは3倍の値動き。{{f48.price}}", facts))  # 商品の説明の形だけ通す
    assert any("データ以外の数字" in e for e in checks.check_template("最大10倍のレバレッジで{{f48.price}}", facts))


def test_before_open_wording_rejected_during_us_session(isolated, monkeypatch):
    """12/17 23:44「今夜の米国株の開場を前に、なぜ$SOXLの先物は…」: 冬の米国市場は日本時間23:30に開く（14分後に「開場を前に」）。"""
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-17T14:44:00+00:00")
    for t in ("今夜の米国株の開場を前に、SOXLの先物が+20.88%。", "米国市場のオープンを控え、SOXLが+20.88%。", "寄り付き直前のSOXLは+20.88%。"):
        assert any("オープン前" in e for e in checks.check_text(t, "hl:xyz:SOXL:x")), t
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-17T13:44:00+00:00")  # 22:44（開場前）なら通す
    assert not any("オープン前" in e for e in checks.check_text("今夜の米国株の開場を前に、SOXLの先物が+20.88%。", "hl:xyz:SOXL:x"))


def test_old_story_with_different_actor_is_a_new_event(isolated, monkeypatch):
    """12/10: 「CoinbaseやRippleなど83社、ポスト量子の共通ロードマップ公表」を、6日前の
    「Hyperliquid、耐量子暗号への移行を優先事項として発表」の続報にまとめ、速報にしなかった（共通の語は「量子」だけ）。"""
    from datetime import timedelta
    from aiedit import news_watch
    from aiedit.common import now_utc
    old = "【初】Hyperliquid、耐量子暗号への移行を優先事項として発表"
    t = (now_utc() - timedelta(days=6)).isoformat()
    store.write_json("news_facts.json", [{"key": "news:hyperliquid-post-quantum-transition", "asof": t, "status": "posted", "summary": "",
                                          "fields": {"headline": old}}])
    store.write_json("news/stories.json", {"hyperliquid-post-quantum-transition": {"at": t, "posts": 1, "posted_or_queued": True,
                                                                                    "last_post_at": t, "headline": old}})
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "hyperliquid-post-quantum-transition",
                        "headline": "CoinbaseやRippleなど83社、ポスト量子の共通ロードマップ公表",
                        "summary_ja": "CoinbaseやRippleなど暗号資産関連の主要企業83社が、ポスト量子セキュリティに向けた共通ロードマップを公表",
                        "importance": 4, "buzz_fit": 4, "in_scope": True, "fresh": True, "new_development": True,
                        "sources": ["NEXTMONEY", "CoinDesk"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    news_watch.run({"items": [{"title": "83 crypto firms publish post-quantum roadmap", "source": "CoinDesk"}]})
    assert not store.read_jsonl("news/followups.jsonl")  # 続報として捨てず、新しい話題として扱う
    # 1日以内の言い換えの続報は、今までどおり同じ話題（二重投稿を防ぐ）
    assert not news_watch.different_actor("ハイパーリキッドが量子対策の第2段階を公表", old)
    assert not news_watch.different_actor("米連邦準備制度、追加利上げも示唆", "FRBが0.25%の利上げを決定")


def test_resolved_findings_are_not_reported_as_open(isolated):
    # 12/10 FOMCの遅れ（137分）の🟡が、仕組みを直した後も24時間「これから直す」と日報に出続けた
    from datetime import datetime
    from aiedit import departments
    from aiedit.common import JST
    now = datetime(2026, 12, 10, 18, 30, tzinfo=JST)
    store.write_json("departments/resolved.json", [{"dept": "breaking", "match": "1件（最大137分）", "until": "2026-12-11T08:00:00+09:00",
                                                     "note": "予定の結果の見張りを入れた"}])
    assert departments._resolved(now) and not departments._resolved(datetime(2026, 12, 11, 9, tzinfo=JST))
    orig = departments.WATCHERS.get("breaking")
    departments.WATCHERS["breaking"] = lambda n: {"report": "今日の速報 2件", "findings": [("yellow", "ネットに出てから投稿まで1時間を超えた速報 1件（最大137分）", "claude")]}
    try:
        out = departments.watch_all(now)
        b = next(d for d in out["departments"] if d["id"] == "breaking")
        assert b["status"] == "green" and "直した指摘" in b["report"]
        # 新しく同じ種類の問題が起きれば（件数・分が変わる）、また出る
        departments.WATCHERS["breaking"] = lambda n: {"report": "", "findings": [("yellow", "ネットに出てから投稿まで1時間を超えた速報 2件（最大150分）", "claude")]}
        b = next(d for d in departments.watch_all(now)["departments"] if d["id"] == "breaking")
        assert b["status"] == "yellow"
    finally:
        departments.WATCHERS["breaking"] = orig


def test_numbers_are_collected_on_schedule_without_screenshots(monkeypatch):
    """12/10 管理者の指示「スクショを送ってから集計するのではなく、自発的に毎日何回か決まった時間に集計を」。
    7・13・19時の枠で1回ずつ、noteのフォロワー・スキ・コメントとXのフォロワーを記録し、部署の報告に載る。同じ枠で二度読まない。"""
    from datetime import datetime
    from aiedit import departments, numbers
    from aiedit.common import JST
    calls = []
    monkeypatch.setattr(numbers, "note_numbers", lambda u: calls.append("note") or {
        "followers": 40, "likes_total": 6, "comments_total": 1,
        "articles": [{"key": "n1", "title": "【急落の裏側】BTC$47,509で出た歪み", "published": "2026-12-09T15:20:35+09:00", "likes": 2, "comments": 1}]})
    monkeypatch.setattr(numbers, "x_numbers", lambda slot: calls.append(("x", slot)) or {"followers": 1240})
    assert numbers.snapshot(now=datetime(2026, 12, 11, 6, 50, tzinfo=JST)) is None  # 枠の前は取らない
    rec = numbers.snapshot(now=datetime(2026, 12, 11, 7, 36, tzinfo=JST))
    assert rec["slot"] == 7 and rec["note"]["followers"] == 40 and rec["x"]["followers"] == 1240
    assert numbers.snapshot(now=datetime(2026, 12, 11, 9, 36, tzinfo=JST)) is None  # 同じ枠では二度読まない
    assert numbers.snapshot(now=datetime(2026, 12, 11, 13, 36, tzinfo=JST))["slot"] == 13
    assert calls.count("note") == 2
    now = datetime(2026, 12, 11, 14, 0, tzinfo=JST)
    # 管理者のスクショ（ダッシュボードの記録）がなくても、noteの数字が部署の報告と日報に出る
    rep = departments.watch_note_growth(now)
    assert "noteのフォロワー 40人" in rep["report"] and "公開記事のスキ 合計6" in rep["report"]
    assert not [x for x in rep["findings"] if "ダッシュボード" in x[1] or "記録されていない" in x[1]]
    assert "定時集計 12/11 13時 フォロワー 1240人" in departments.watch_numbers(now)["report"]
    msgs = departments.compose_report(now, departments.watch_all(now))
    assert "note: フォロワー 40人" in msgs[0]


def test_midday_numbers_trigger_an_evening_measure(monkeypatch):
    """13時の集計で朝〜昼の投稿の1件あたりの表示が、過去の昼の中央値の7割未満なら、夜の投稿で取り返す対策が自動で入る。"""
    from datetime import datetime
    from aiedit import numbers, remedies, store
    from aiedit.common import JST
    for d, avg in (("2026-12-07", 100), ("2026-12-08", 120), ("2026-12-09", 110)):
        store.append_jsonl("numbers/snapshots.jsonl", {"day": d, "slot": 13, "at": f"{d}T04:36:00+00:00", "x": {"today": {"n": 3, "avg": avg}}})
    now = datetime(2026, 12, 10, 13, 36, tzinfo=JST)
    low = numbers.midday_check({"day": "2026-12-10", "x": {"today": {"n": 3, "avg": 50, "impressions": 150}}}, now)
    assert "低い" in low and "top_lead" in remedies.measures(now)
    ok = numbers.midday_check({"day": "2026-12-10", "x": {"today": {"n": 3, "avg": 105, "impressions": 315}}}, now)
    assert "低い" not in ok


def test_note_insights_find_what_gets_numbers(monkeypatch):
    """12/10 管理者の指示「どういう記事が数字を取っているかを常日頃に集計して、分析してスキームに落とし込んで」。
    自分の記事のテーマ別の反応と、同ジャンルの人気記事の傾向を集計し、note記事を書くAIの指示に入る。"""
    from aiedit import note_article, numbers, store
    store.append_jsonl("numbers/snapshots.jsonl", {"day": "2026-12-10", "slot": 21, "at": "2026-12-10T12:36:00+00:00", "note": {
        "followers": 40, "articles": [
            {"key": "a", "title": "【急落の裏側】BTCが-4.32%、オンチェーンの歪み", "published": "2026-11-14", "likes": 3, "comments": 0},
            {"key": "b", "title": "【急落の裏側】BTC$47,509で出た歪み", "published": "2026-12-09", "likes": 2, "comments": 1},
            {"key": "c", "title": "【半導体の歪み】SOXLが+10.13%跳ねた裏側の偏り", "published": "2026-12-02", "likes": 1, "comments": 0},
            {"key": "d", "title": "【週末考察】NVDAが-14.01%、市場の歪みと資金の流れ", "published": "2026-11-21", "likes": 0, "comments": 0}]}})
    text = numbers.note_insights()
    assert "いちばん反応が取れているテーマは「BTC・ビットコイン」" in text
    assert "まねしない" in text
    assert "noteで数字を取っている記事の傾向" in note_article.pipeline_playbook("指示")


def test_cloudflare_challenge_is_not_an_auth_error(monkeypatch):
    """12/10 20:52 X APIの手前（Cloudflare）が「Just a moment...」のページ（403）を返したのを認証エラーとして扱い、
    自動運用を全部止めて夜の長文を落とした。遮断は待って出し直し、それでもだめなら枠のやり直しに回す（全体は止めない）。
    止まっていた場合も、見回りが自動で再開する。"""
    from aiedit import health, store, xapi

    class R:
        def __init__(self, code, text):
            self.status_code, self.text = code, text

        def json(self):
            return {"data": {"id": "999"}}

    page = '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title>'
    seq = [R(403, page), R(200, "{}")]
    monkeypatch.setattr(xapi.requests, "post", lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(xapi.time, "sleep", lambda s: None)
    monkeypatch.setattr(xapi, "_auth", lambda: None)
    assert xapi.post("本文") == "999"  # 一度遮断されても、待って出し直せば投稿できる
    monkeypatch.setattr(xapi.requests, "post", lambda *a, **k: R(403, page))
    import pytest
    with pytest.raises(xapi.XBlockedError):
        xapi.post("本文")
    assert not issubclass(xapi.XBlockedError, xapi.XAuthError) and issubclass(xapi.XBlockedError, xapi.XPostError)
    # 本当の認証エラー（JSON）は従来どおり止める
    monkeypatch.setattr(xapi.requests, "post", lambda *a, **k: R(403, '{"title":"Forbidden","detail":"not permitted"}'))
    with pytest.raises(xapi.XAuthError):
        xapi.post("本文")
    # 遮断で止まっていたら、見回りが自動で再開する
    store.halt("X API認証・権限エラー: 403: " + page)
    monkeypatch.setattr(health, "missed_slots", lambda now: [])
    monkeypatch.setattr(health, "worker_checks", lambda: [])
    monkeypatch.setattr(health, "system_audit", lambda: [])
    monkeypatch.setattr(health, "failed_runs", lambda: [])
    try:
        out = health.run()
    except Exception:  # noqa: BLE001  ほかの点検の失敗はこのテストの対象外
        out = None
    assert not store.state().get("halted")


def test_scheduled_event_result_always_becomes_breaking(isolated, monkeypatch):
    """12/10 22:30 の米CPI: 34件の報道（Bloomberg・WSJ・CNBC…）を拾ったのに、AIが話題にせず速報が出なかった
    （重要度の基準に「予定された発表の結果」がなく、毎月の発表は「前にも報道があった」で古い話とされる）。
    予定された発表の結果は、AIが話題にしなくても発表だけでまとめ直し、発表の時刻で新しさを決めて必ず速報の候補にする。"""
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-10T13:56:00+00:00")
    store.write_json("events.json", [{"key": "us-cpi-2026-11", "name": "米国の11月の消費者物価指数（CPI）の発表",
                                      "at": "2026-12-10T22:30:00+09:00", "who": "米労働統計局（BLS）"}])
    monkeypatch.setattr(news_watch, "_dispatch_news_slot", lambda: True)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: True)  # 前月のCPIの報道がある
    calls = []

    def fake_triage(new, ctx, hype, focus=None):
        calls.append(focus)
        if not focus:
            return []  # 1回目: AIが話題にしない
        return [{"story_key": "cpi", "headline": "米11月CPI、前年比+3.7%", "summary_ja": "…", "importance": 3,
                 "fresh": False, "sources": ["CNBC"], "fields": {"headline": "米11月CPI、前年比+3.7%", "what": "…"}}]
    monkeypatch.setattr(news_watch, "triage", fake_triage)
    items = [{"title": t, "source": src, "published": "Thu, 10 Dec 2026 13:31:11 GMT", "event": "us-cpi-2026-11"}
             for t, src in (("U.S. consumer prices dip in November, but annual rate still 3.7%", "CNBC"),
                            ("Inflation Was 3.7% in November", "WSJ"), ("US Consumer Prices Fall 0.1%", "Bloomberg.com"))]
    res = news_watch.run({"items": items})
    assert calls[-1] and calls[-1]["key"] == "us-cpi-2026-11"
    assert [s["story_key"] for s in res["stories"]] == ["us-cpi-2026-11"] and "投稿を始めました" in res["actions"][0]
    assert any(f["key"] == "news:us-cpi-2026-11" for f in store.read_json("news_facts.json"))
    # 同じ発表の続きの報道では二度出さない
    more = [{"title": "CPI: Inflation Declined Slightly in November", "source": "Forbes",
             "published": "Thu, 10 Dec 2026 13:51:00 GMT", "event": "us-cpi-2026-11"},
            {"title": "U.S. inflation eased in November", "source": "CBS News",
             "published": "Thu, 10 Dec 2026 13:44:00 GMT", "event": "us-cpi-2026-11"}]
    assert news_watch.run({"items": more})["stories"] == []
    # 発表から3時間を過ぎたら速報にしない
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-10T17:00:00+00:00")
    store.write_json("news_facts.json", [])
    store.write_json("news/stories.json", {})
    late = [{"title": "Late CPI analysis", "source": "A", "published": "Thu, 10 Dec 2026 16:50:00 GMT", "event": "us-cpi-2026-11"},
            {"title": "Late CPI analysis 2", "source": "B", "published": "Thu, 10 Dec 2026 16:55:00 GMT", "event": "us-cpi-2026-11"}]
    assert news_watch.run({"items": late})["stories"] == []


def test_event_covered_by_result_post_is_not_reported_as_missed(isolated):
    """12/11 0時: FOMC（結果は news:fomc-2026-12-rate-hike で投稿）とブロードコムの決算（news:broadcom-… で投稿）を、
    材料のキーが予定のキーと違うだけで「前もって投稿で扱えなかった予定」と🟡にした。
    予定のキーで始まる材料か、発表の18時間前〜6時間後に予定の名前を書いた投稿があれば扱えたとみなす。"""
    from datetime import datetime
    from aiedit import departments
    from aiedit.common import JST
    store.write_json("events.json", [{"key": "earnings-avgo-2026-12-09", "name": "ブロードコム（AVGO）の決算発表",
                                      "at": "2026-12-10T06:05:00+09:00", "who": "ブロードコム（AVGO）"},
                                     {"key": "us-cpi-2026-11", "name": "米国の11月のCPIの発表", "at": "2026-12-10T22:30:00+09:00"}])
    store.append_jsonl("posts.jsonl", {"tweet_id": "1", "posted_at": "2026-12-09T22:02:00+00:00", "posted_at_jst": "2026-12-10 07:02",
                                       "slot_key": "20261210-news", "text": "【速報】ブロードコムの決算、AI半導体の売上高が…"})
    now = datetime(2026, 12, 10, 23, 30, tzinfo=JST)
    rep = departments.watch_events(now)
    missed = [x for x in rep["findings"] if "扱えなかった" in x[1]]
    assert missed and "ブロードコム" not in missed[0][1] and "CPI" in missed[0][1]


def test_close_change_vs_24h_change_contrast_rejected():
    """12/11 07:42: NVDAの現物の前日終値比-5.46%と、先物の24時間騰落率-7.69%を「さらに深く沈み」と比べた。
    先物の今の価格は現物の終値とほぼ同じで、24時間前の起点が違うだけだった（期間の違う数字の対比）→ 削除。"""
    from aiedit import checks
    facts = {"f6": {"kind": "stock", "category": "big_move", "fields": {"symbol": "NVDA", "change_pct": "-5.46%", "asof": "米国12/10終値"}},
             "f42": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "NVDA", "change_pct": "-7.69%", "funding_annual": "+32.2%"}}}
    bad = "NVDAの現物が{{f6.change_pct}}と下落する中で、なぜ先物は{{f42.change_pct}}とさらに深く沈んでいるのか。"
    assert any("期間が違う" in e for e in checks.check_template(bad, facts))
    bad2 = "現物の{{f6.change_pct}}という下落に対して、先物は{{f42.change_pct}}とやや強めに売られている。"
    assert checks.close_vs_24h_contrast(bad2, facts)
    # 別の行に並べるだけ・資金調達率との対比はよい
    ok = "・現物：{{f6.change_pct}}（{{f6.asof}}）\n・先物の24時間：{{f42.change_pct}}\n現物が{{f6.change_pct}}と下げる中で、資金調達率は年率{{f42.funding_annual}}。"
    assert not checks.close_vs_24h_contrast(ok, facts)


def test_republishing_sites_do_not_count_as_second_source():
    """12/11 06:51: Fortune 1社の予測記事を、転載サイト（Cryptonews.net）と合わせて2社の報道として速報にした。"""
    from aiedit import news_watch
    assert not news_watch._verified({"sources": ["Fortune", "Cryptonews.net"]})


def test_forecast_news_is_not_contrasted_with_price_moves():
    """12/11 09:22: 「グレースケールが無期限先物の主流化を予測」とCOINの-6.33%を「温度差」「対立」と対比した → 削除。"""
    from aiedit import checks
    facts = {"f2": {"category": "breaking_news", "fields": {"headline": "グレースケールのザック・パンドル氏、米国の無期限先物が主流になると予測",
                                                            "status": "予測・見解"}},
             "f1": {"category": "breaking_news", "fields": {"headline": "米11月のCPI、前年比+3.7%（前月比は-0.1%で予想どおり）", "status": "確定"}},
             "f22": {"kind": "stock", "category": "big_move", "fields": {"symbol": "COIN", "change_pct": "-6.33%"}}}
    bad = "その一方で「{{f2.headline}}」と報じられており、期待と足元の現物投げ売りとの間に温度差が生じている。"
    assert any("予測" in e for e in checks.check_template(bad, facts))
    ok = "「{{f2.headline}}」と報じられてる。"
    assert not checks.forecast_news_contrast(ok, facts)
    # 予想どおりの結果（確定した事実）は予測ではない
    assert not checks.forecast_news_contrast("「{{f1.headline}}」の一方で、COINは{{f22.change_pct}}。", facts)


def test_top_name_attached_to_news_post_does_not_block_regular_slot(monkeypatch):
    """12/11 10時: 06:51 の速報（グレースケールの予測）に $SOXL -16.64% を添えただけで、SOXL が-16%動いた日の
    通常の枠で SOXL を主役にできなかった（一番通じる主役の10時間の間隔に、速報に添えた銘柄も数えていた）。"""
    from datetime import datetime, timedelta
    from aiedit import checks, store
    from aiedit.common import now_utc
    posts = [{"text": "グレースケールが予測。足元の$SOXLは-16.64%", "slot_key": "20261211-news0650",
              "posted_at": (now_utc() - timedelta(hours=3)).isoformat(), "topic_key": "news:grayscale"}]
    monkeypatch.setattr(store, "recent_posts", lambda h: [p for p in posts if now_utc() - datetime.fromisoformat(p["posted_at"]) < timedelta(hours=h)])
    text = "$SOXLの先物が-16.31%。\n\n半導体3倍の先物は資金調達率がプラスのまま、ロングのコストが残っている構図。"
    assert not any("直近に投稿済み" in e for e in checks.check_text(text, "hl:xyz:SOXL:big_move"))
    # 通常の枠で主役にしたばかりなら、これまでどおり間隔をあける
    posts[0]["slot_key"] = "20261211-1000"
    assert any("直近に投稿済み" in e for e in checks.check_text(text, "hl:xyz:SOXL:big_move"))


def test_old_paper_found_by_english_reports_and_source_labels_removed(monkeypatch):
    """12/11 12:54: 12/8 に公表された Google の量子の論文を、日本語の記事（当日）だけを見て【速報】で出した。
    日本語の見出しにローマ字がなく、英語の報道（12/9〜）を探せていなかった。CoinPost の見出しの【速報】・「――」もそのまま使った。"""
    from datetime import timedelta
    from aiedit import news_watch
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(days=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    monkeypatch.setattr(news_watch.sources, "news_items", lambda q, w, lang="ja": [
        {"title": "Google Paper Estimates Networked Quantum Computers Could Recover Bitcoin Keys in 21 Seconds", "published": old}
    ] if lang == "en" else [])
    story = {"story_key": "google-quantum-bitcoin-decrypted-21s",
             "headline": "【速報】グーグル、ビットコイン量子解読の論文を発表 ―― 所要時間は21秒", "summary_ja": ""}
    assert news_watch._reported_earlier(story)
    # 値動き・記録の話題は英語の照合をしない（新しい急落・新しい記録は新しい出来事）
    assert not news_watch._reported_earlier({"story_key": "bitcoin-quantum-google-crash", "headline": "急落", "summary_ja": ""})
    # 当事者の固有の語が見出しに重ならなければ別の出来事
    monkeypatch.setattr(news_watch.sources, "news_items", lambda q, w, lang="ja": [
        {"title": "Hyperliquid lists new BTC perp", "published": old}] if lang == "en" else [])
    assert not news_watch._reported_earlier({"story_key": "hyperliquid-lists-acn-perp", "headline": "上場", "summary_ja": ""})
    assert news_watch.own_headline("【速報】グーグル、ビットコイン量子解読の論文を発表 ―― 所要時間は21秒") == \
        "グーグル、ビットコイン量子解読の論文を発表、所要時間は21秒"


def test_auto_mode_rewrites_draft_that_uses_unverified_headline(isolated, monkeypatch):
    """12/11 20:30: Reutersの見出し（未検証）を本文に使った案だけが残り、人の承認待ちになって夜の長文の枠を落とした。
    全自動では、未検証の見出しを使った案はその場で破棄し、数字の材料だけの案を選ぶ。"""
    from aiedit import llm
    monkeypatch.setenv("APPROVAL_MODE", "false")  # 本番と同じ全自動
    settings.cache_clear()
    facts = {"f1": {"id": "f1", "key": "headline:reuters", "kind": "news", "category": "headline", "confidence": "headline",
                    "fields": {"headline": "投資家がAIトレードに嫌気"}},
             "f2": {"id": "f2", "key": "stock:AMD:big_move", "kind": "stock", "category": "big_move", "confidence": "confirmed",
                    "fields": {"symbol": "AMD", "change_pct": "-6.94%", "asof": "米国12/10終値"}}}
    monkeypatch.setattr(llm, "generate_json", lambda s, u: {"best": 0, "variants": [
        {"style": "考察型", "template": "「{{f1.headline}}」と報じられる中、$AMDが{{f2.change_pct}}（{{f2.asof}}）。"},
        {"style": "速報型", "template": "$AMDが{{f2.change_pct}}（{{f2.asof}}）。半導体の主力の一角が売られた。"}]})
    monkeypatch.setattr(pipeline.checks, "check_text", lambda *a, **k: [])
    slot = {"id": "2030", "time": "20:47", "theme": "夜", "kind": "stock"}
    w = pipeline._write_once(slot, "", "", [facts["f2"]], facts, "stock:AMD:big_move", "short", [])
    assert w and "{{f1." not in w["template"] and not pipeline.needs_human({"template": w["template"], "facts": list(facts.values())})


def test_note_delta_ignores_articles_missed_by_older_snapshot(isolated):
    """12/11 21時の日報「1日でスキ+16」: 12/10 19時の集計は1ページ目の6本だけで、18本の集計と比べて古い記事のスキを増加と数えた。"""
    from aiedit import numbers
    base = {"at": "2026-12-10T10:00:00+00:00", "day": "2026-12-10", "slot": 19,
            "note": {"followers": 38, "articles": [{"key": "a", "published": "2026-12-09T15:00:00+09:00", "likes": 2, "comments": 1}]}}
    last = {"at": "2026-12-11T12:00:00+00:00", "day": "2026-12-11", "slot": 21,
            "note": {"followers": 38, "articles": [
                {"key": "a", "published": "2026-12-09T15:00:00+09:00", "likes": 3, "comments": 1},   # +1
                {"key": "old", "published": "2026-11-14T09:00:00+09:00", "likes": 5, "comments": 0},  # 前の集計で取りこぼした古い記事
                {"key": "new", "published": "2026-12-11T09:00:00+09:00", "likes": 2, "comments": 0}]}}  # 前の集計のあとに公開
    store.append_jsonl("numbers/snapshots.jsonl", base)
    store.append_jsonl("numbers/snapshots.jsonl", last)
    d = numbers.note_delta(days=1)
    assert d["likes_delta"] == 3 and d["comments_delta"] == 0


def test_volume_growth_needs_volume_change_data():
    """12/11 23:17: 建玉の24時間変化（+57.5%）はあったが、出来高の変化の材料はないのに「出来高は約2.6億ドルまで拡大」と書いた。"""
    from aiedit import checks
    facts = {"f18": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "SOXL", "oi_change_pct": "+57.5%", "volume": "約2.6億ドル",
                                                                       "change_pct": "-7.97%", "oi": "約4,435万ドル"}}}
    bad = "建玉が24時間で{{f18.oi_change_pct}}と急増。出来高は{{f18.volume}}まで拡大。"
    assert any("出来高の変化の材料" in e for e in checks.check_template(bad, facts))
    ok = "建玉が24時間で{{f18.oi_change_pct}}と急増。24時間の出来高は{{f18.volume}}。"
    assert not any("出来高" in e for e in checks.check_template(ok, facts))


def test_story_subject_is_not_counted_as_second_source_and_testnet_not_written_as_live():
    """12/11 0:51 Nillionの件: 記事は深潮TechFlow 1社だけなのに、AIが記事の主語の「Nillion」を出典に数えて裏取り済みにし、
    テストネットだけの機能を「Hyperliquidに導入」「見えない状態で取引できる」と速報した → 削除。"""
    from aiedit import checks, news_watch
    items = [{"title": "Nillion 为 Hyperliquid 引入隐私订单", "source": "深潮TechFlow"},
             {"title": "Hyperliquid revenue hits record", "source": "Crypto.news"}]
    assert news_watch.real_sources(["深潮TechFlow", "Nillion"], items) == ["深潮TechFlow"]
    assert not news_watch._verified({"sources": news_watch.real_sources(["深潮TechFlow", "Nillion"], items)})
    # 訳した媒体名・公式の表記は残る
    items2 = [{"title": "x", "source": "Reuters"}, {"title": "y", "source": "@HyperliquidX（公式）"}, {"title": "z", "source": "CoinPost"}]
    assert news_watch.real_sources(["ロイター", "@HyperliquidX（公式）", "CoinPost"], items2) == ["ロイター", "@HyperliquidX（公式）", "CoinPost"]
    facts = {"f1": {"category": "breaking_news", "fields": {"headline": "Nillion、Hyperliquid向けの隠れた決済注文をテストネットで公開",
                                                            "status": "テストネット"}}}
    bad = "「{{f1.headline}}」が面白い。\n\n自分の手札が見えない状態で取引できるのは大きな変化っぽい。"
    assert any("本番で使える" in e for e in checks.check_template(bad, facts))
    ok = "「{{f1.headline}}」。\n\n本番で使えるかはまだだけど、手札を隠せる仕組みは気になる。"
    assert not checks.not_live_news_as_live(ok, facts)
    facts2 = {"f1": {"category": "breaking_news", "fields": {"headline": "Nillion、Hyperliquidにプライバシー注文機能を導入", "status": "テストネット"}}}
    assert any("テストネット" in e for e in checks.not_live_news_as_live("「{{f1.headline}}」が面白いな。", facts2))


def test_oi_unchanged_claim_needs_oi_change_data():
    """12/12 07:24「$BTC先物の建玉約20.5億ドルはびくともしてないな」: 建玉の変化の材料を使わずに「変わらない」と書いた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "volume_top", "fields": {"coin": "BTC", "price": "$46,679", "oi": "約20.5億ドル",
                                                                     "change_pct": "-1.55%"}}}
    bad = "価格が{{f1.price}}まで沈んでも、${{f1.coin}}先物の建玉{{f1.oi}}はびくともしてないな。"
    assert any("建玉の変化の材料" in e for e in checks.check_template(bad, facts))
    facts["f1"]["fields"]["oi_change_pct"] = "+0.1%"
    ok = "価格が{{f1.price}}まで沈んでも、${{f1.coin}}先物の建玉{{f1.oi}}は24時間で{{f1.oi_change_pct}}とびくともしてないな。"
    assert not any("建玉の変化の材料" in e for e in checks.check_template(ok, facts))


def test_oi_change_words_match_sign_and_size():
    """建玉の24時間変化を全部の材料に付けたので、小さい・逆向きの変化で「急増」と書かないようにする。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "volume_top", "fields": {"coin": "BTC", "oi": "約20.5億ドル", "oi_change_pct": "-3.2%"}}}
    assert any("マイナス" in e for e in checks.check_template("建玉が24時間で{{f1.oi_change_pct}}と拡大。", facts))
    facts["f1"]["fields"]["oi_change_pct"] = "+3.2%"
    assert any("10%未満" in e for e in checks.check_template("建玉が24時間で{{f1.oi_change_pct}}と急増。", facts))
    assert not checks.check_template("建玉は24時間で{{f1.oi_change_pct}}と増えた。", facts)


def test_note_article_gets_week_moves_and_dated_news(isolated, monkeypatch):
    """12/12 土曜の記事: 12/9の「ビットコインが4.9万ドルを突破」を今の急騰のように書き（実際は$46,679に下がっていた）、
    1週間の流れを書く数字もなく、3回とも作れなかった → 速報に日付・1週間の値動きの材料を付ける。"""
    from datetime import timedelta
    from aiedit import note_article, collect_hyperliquid
    from aiedit.common import now_utc
    store.write_json("news_facts.json", [
        {"key": "news:btc", "asof": (now_utc() - timedelta(days=3)).isoformat(), "first_reported_at": "2026-12-09T14:00:00+00:00",
         "status": "posted", "fields": {"headline": "ビットコインが4.9万ドルを突破"}, "summary": "s"}])
    got = note_article._week_news_facts()
    assert got[0]["fields"]["date"] == "12/9（水）" and "今の値動きではない" in got[0]["summary"]
    t0 = int((now_utc() - timedelta(days=7)).timestamp() * 1000)
    cs = [{"t": t0 + i * 4 * 3600_000, "o": str(44000 + i * 50), "h": str(44100 + i * 50 + (3000 if i == 20 else 0)),
           "l": str(43900 + i * 50), "c": str(44050 + i * 50)} for i in range(42)]
    monkeypatch.setattr(collect_hyperliquid, "candles", lambda coin, start, end, interval="1h": cs)
    week = note_article._week_price_facts()
    btc = next(f for f in week if f["fields"]["coin"] == "BTC")
    assert btc["fields"]["week_open"] == "$44,000" and btc["fields"]["week_change_pct"].startswith("+")
    assert btc["fields"]["week_high"] == "$48,100" and btc["category"] == "week_move"


def test_failed_measure_is_replaced_by_alternate(isolated):
    """12/12: follow_push（夜の長文）の期間中もフォロワーは+0。効かなかった対策は、同じ指摘に対して自動で次の手に替える。"""
    from datetime import datetime, timedelta
    from aiedit import remedies
    from aiedit.common import JST
    now = datetime(2026, 12, 13, 19, 0, tzinfo=JST)
    store.write_json("departments/measure_judgments.json", {
        "follow_push@x": {"at": (now - timedelta(hours=1)).isoformat(), "verdict": "効かなかった", "key": "follow_push"}})
    depts = [{"id": "growth", "findings": [{"level": "red", "text": "フォロワー", "fix": "follow_push"}]}]
    remedies.apply(depts, now)
    assert "別の対策に替えた" in depts[0]["auto"][0]
    assert "follow_question" in remedies.measures(now) and "follow_push" not in remedies.measures(now)
    assert "1行目を読み手が知りたい疑問" in remedies.measure_notes(now)


def test_lone_circled_number_becomes_plain_paragraph():
    """12/12 土曜の記事: 文を外したあとに「① 資金の逆流: …」だけが残り、②③がなかった。"""
    from aiedit import note_article
    t = "## A\n本文。\n\n① 資金の逆流: 金利の上昇は資金流出を招く。\n\n## B\n① 一つ目\n② 二つ目"
    out = note_article.renumber_circled(t)
    assert "\n金利の上昇は資金流出を招く。" in out and "① 一つ目" in out and "② 二つ目" in out


def test_only_x_fell_needs_comparison_range_and_index_not_explained_by_few_stocks():
    """12/12 10:44: 「なぜテスラ（$TSLA）だけが-14.97%もの急落」（半導体株も下げていた）・
    「指数の-1.50%は、テスラの穴をブロードコムやメタが埋めることで成立している」（寄与の材料はない）→ 削除。"""
    from aiedit import checks
    facts = {"f5": {"kind": "hl", "category": "week_change", "fields": {"symbol": "XYZ100", "week_change_pct": "-1.50%"}},
             "f9": {"kind": "stock", "category": "week_change", "fields": {"symbol": "TSLA", "week_change_pct": "-14.97%"}},
             "f11": {"kind": "stock", "category": "week_change", "fields": {"symbol": "AVGO", "week_change_pct": "+10.60%"}}}
    bad = "ナスダック100先物が週間で{{f5.week_change_pct}}の下落に留まる中で、なぜテスラ（$TSLA）だけが{{f9.week_change_pct}}もの急落を見せたのか。"
    assert any("比べた範囲" in e for e in checks.check_template(bad, facts))
    ok = "並べた3銘柄の中で、テスラ（$TSLA）だけが{{f9.week_change_pct}}と大きく下げた。"
    assert not any("比べた範囲" in e for e in checks.check_template(ok, facts))
    bad2 = "指数の{{f5.week_change_pct}}という数字は、テスラの{{f9.week_change_pct}}という穴を、ブロードコムの{{f11.week_change_pct}}が埋めることで成立している。"
    assert any("指数の動きを数銘柄" in e for e in checks.check_template(bad2, facts))


def test_contrast_question_first_line_rejected():
    """対比の問い（〜の裏で、なぜ〜）は削除が多い（12/12 の集計 27%）。対比なしの問いは表示が同じで削除が少ない。"""
    from aiedit import checks
    facts = {"f1": {"kind": "stock", "category": "week_change", "fields": {"symbol": "AVGO", "week_change_pct": "+10.60%"}},
             "f2": {"kind": "stock", "category": "week_change", "fields": {"symbol": "NVDA", "week_change_pct": "-8.13%"}}}
    bad = "ブロードコム（$AVGO）が{{f1.week_change_pct}}と急伸する裏で、なぜエヌビディアは{{f2.week_change_pct}}と沈んだのか。"
    assert any("対比の問い" in e for e in checks.check_template(bad, facts))
    ok = "エヌビディア（$NVDA）は今週{{f2.week_change_pct}}。半導体で何が起きた？"
    assert not any("対比の問い" in e for e in checks.check_template(ok, facts))


def test_regular_slot_defers_once_when_a_post_appeared_while_queued(isolated, monkeypatch):
    """12/12 12:17 代わりの投稿の3分後に12:20 昼の枠が出た（間隔の待ちは順番待ちの前に測っていた）。
    順番待ちのあとに間隔が足りなければ、1回だけ出し直しに回す。"""
    from aiedit import pipeline
    from aiedit.common import now_utc
    store.append_jsonl("posts.jsonl", {"tweet_id": "1", "slot_key": "20261212-1000w", "posted_at": now_utc().isoformat(), "text": "x"})
    slot = {"id": "1215w"}
    assert pipeline.defer_for_gap(slot, "20261212-1215w") is True
    assert pipeline.defer_for_gap(slot, "20261212-1215w") is False  # 2回目は出す


def test_cumulative_burn_is_not_breaking_news():
    """12/12 18:11: HYPEのバーンの累計（5205万・最大供給量の5.21%）を、1回のバーンとして速報した → 削除。"""
    from aiedit import news_watch
    s = {"headline": "Hyperliquid、5205万HYPE（最大供給量の5.21%）をバーン", "summary_ja": "5205万HYPEがバーンされた", "sources": ["Binance", "TokenPost"]}
    assert news_watch.continuing_total(s)
    assert not news_watch.continuing_total({"headline": "Hyperliquid、HIP-3で新しい市場を上場", "sources": ["The Block", "CoinDesk"]})
    assert not news_watch.continuing_total({"headline": "1回きりのバーンを発表", "sources": ["@HyperliquidX（公式）"]})
    assert not news_watch._verified({"sources": ["Binance", "www.tokenpost.com"]})  # Binanceのニュース欄は転載


def test_baseline_funding_largest_market_and_money_flow_need_data():
    """12/12 20:42: 「HIP-3の基準値（年率{{SOXLの資金調達率}}前後）」「建玉は市場最大規模」（S&P500のほうが大きい）・
    「周辺のレバレッジ商品へ資金が向かう」（SOXLの建玉は-5.6%）→ 削除。"""
    from aiedit import checks
    facts = {"f20": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "NVDA", "oi": "約4.0億ドル", "funding_annual": "+19.2%", "oi_change_pct": "-2.4%"}},
             "f9": {"kind": "hl", "category": "big_move", "fields": {"coin": "SOXL", "funding_annual": "+5.5%", "change_pct": "+8.76%", "oi_change_pct": "-5.6%"}}}
    assert any("基準値" in e for e in checks.check_template("NVDAは年率{{f20.funding_annual}}と、HIP-3の基準値（年率{{f9.funding_annual}}前後）を上回る。", facts))
    assert any("市場最大" in e for e in checks.check_template("建玉は{{f20.oi}}と市場最大規模を保っている。", facts))
    assert any("資金が向かう" in e for e in checks.check_template("${{f9.coin}}が{{f9.change_pct}}。周辺のレバレッジ商品へ資金が向かう構造だ。", facts))
    facts["f9"]["fields"]["oi_change_pct"] = "+12.0%"
    assert not any("資金が向かう" in e for e in checks.check_template("${{f9.coin}}が{{f9.change_pct}}。周辺のレバレッジ商品へ資金が向かう構造だ。", facts))


def test_only_spot_rose_and_rarely_seen_claims_rejected():
    """12/12 21:19「上げたのは現物だけ」（先物も+7.95%）・「主力のSOXLだけが…ショート過熱」・「過去の急落局面でも滅多に見られない歪み」→ 削除。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "big_move", "fields": {"coin": "SOXL", "change_pct": "+7.95%", "funding_annual": "-58.9%"}}}
    assert any("比べた範囲" in e for e in checks.check_template("上げたのは現物だけ。${{f1.coin}}先物の資金調達率は年率{{f1.funding_annual}}。", facts))
    assert any("比べた範囲" in e for e in checks.check_template("主力の${{f1.coin}}だけが年率{{f1.funding_annual}}という極端なショート過熱を見せている。", facts))
    assert any("記録" in e for e in checks.check_template("${{f1.coin}}は{{f1.change_pct}}。過去の急落局面でも滅多に見られない歪みだ。", facts))


def test_baseline_funding_allowed_only_when_value_is_near_baseline():
    """HIP-3の基準値は本当に年率+5.5%前後。値が基準値の近くなら「基準値」と書いてよい（12/12 21:23 の出し直しで4案が過剰に破棄された）。"""
    from aiedit import checks
    near = {"f1": {"kind": "hl", "category": "big_move", "fields": {"coin": "SOXL", "market": "SOXL（HIP-3）", "funding_annual": "+5.5%", "change_pct": "+1.0%"}}}
    far = {"f1": {"kind": "hl", "category": "big_move", "fields": {"coin": "SOXL", "market": "SOXL（HIP-3）", "funding_annual": "-58.9%", "change_pct": "+1.0%"}}}
    t = "${{f1.coin}}の資金調達率は年率{{f1.funding_annual}}で、HIP-3の基準値並み。"
    assert not any("基準値" in e for e in checks.check_template(t, near))
    assert any("基準値" in e for e in checks.check_template("HIP-3の基準値（年率{{f1.funding_annual}}前後）から大きく外れた。", far))


def test_weekly_revenue_record_is_not_breaking_news():
    """12/12 21:37「Hyperliquid、週次収益が過去最高の3280万ドルを記録」（12/6までの週・最初の報道は12/8）を速報として出した → 削除。
    週・月の集計は出来事ではないので速報にしない。Substack と要約サイトは裏取りに数えない。"""
    from aiedit import news_watch
    s = {"headline": "Hyperliquid、週次収益が過去最高の3280万ドルを記録", "summary_ja": "", "sources": ["Substack", "Briefs Finance"]}
    assert news_watch.continuing_total(s)
    assert news_watch.continuing_total({"headline": "Hyperliquid weekly revenue hits record", "sources": ["The Block"]})
    assert not news_watch.continuing_total({"headline": "Hyperliquid、HIP-3で新しい市場を上場", "sources": ["The Block", "CoinDesk"]})
    assert any("substack" == a for a in news_watch.AGGREGATORS)


def test_top_name_topic_key_with_other_lead_cools_down_in_6_hours():
    """12/12 12:17 の週の振り返り（主役は $AVGO）の topic_key が hl:xyz:SOXL:big_move だったため、
    SOXLが+9.71%の日の夜と翌朝7時の枠で、SOXLを主役にできなかった。主役が別の銘柄なら6時間で使えるようにする。"""
    from datetime import timedelta
    from aiedit import pipeline, store
    from aiedit.common import now_utc, settings
    store.record_post({"draft_id": "20261212-1000w-2", "posted_at": (now_utc() - timedelta(hours=8)).isoformat(),
                       "topic_key": "hl:xyz:SOXL:big_move", "text": "今週の半導体でブロードコム（$AVGO）が+10.60%"})
    store.record_post({"draft_id": "20261212-1215w-1", "posted_at": (now_utc() - timedelta(hours=8)).isoformat(),
                       "topic_key": "hl:xyz:SP500:volume_top", "text": "$SP500の先物建玉、約4.8億ドル"})
    keys = pipeline.recent_topic_keys(settings())
    assert "hl:xyz:SOXL:big_move" not in keys      # 添えただけ → 6時間で使える
    assert "hl:xyz:SP500:volume_top" in keys       # 主役だった → 24時間あける


def test_noni_naze_first_line_rejected():
    """12/13 07:39「価格が-0.05%と膠着してるのに、なぜ建玉は動かないのか」: 横ばいどうしで謎のない対比の問い。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "hip3_top", "fields": {"symbol": "NVDA", "change_pct": "-0.05%", "oi": "約4.0億ドル", "oi_change_pct": "-0.3%"}}}
    errs = checks.check_template("エヌビディア（${{f1.symbol}}）の価格が{{f1.change_pct}}と膠着してるのに、なぜ建玉{{f1.oi}}は動かないのか。", facts)
    assert any("対比の問い" in e for e in errs)
    # 12/14 21:44「ビットコインが下落する局面で、なぜ$HYPEの建玉は+3.7%増えているのか？」
    errs = checks.check_template("ビットコインが下落する局面で、なぜ${{f1.symbol}}の建玉は{{f1.oi_change_pct}}増えているのか？", facts)
    assert any("対比の問い" in e for e in errs)
    assert not any("対比の問い" in e for e in checks.check_template("${{f1.symbol}}の建玉はなぜ24時間で{{f1.oi_change_pct}}？", facts))


def test_week_ahead_fact_on_weekend_evening():
    """12/13〜 週末の夜（土日17時〜）は「来週の大きな予定」をまとめた材料を渡す（同ジャンルで予定の箇条書きが伸びている）。"""
    from datetime import datetime
    from aiedit import events, store, checks
    from aiedit.common import JST
    store.write_json("events.json", [
        {"key": "earnings-orcl", "name": "オラクル（ORCL）の決算発表", "at": "2026-12-15T06:05:00+09:00", "when": "12/15(火)の早朝"},
        {"key": "earnings-mu", "name": "マイクロン（MU）の決算発表", "at": "2026-12-18T06:05:00+09:00", "when": "12/18(金)の早朝"},
        {"key": "boj-2026-12", "name": "日銀の金融政策決定会合の結果発表", "at": "2026-12-18T12:00:00+09:00", "when": "12/18(金)"}])
    f = events.week_ahead_fact(datetime(2026, 12, 13, 20, 30, tzinfo=JST))
    assert f and f["category"] == "week_ahead" and "オラクル" in f["fields"]["headline"] and f["fields"]["count"] == "3つ"
    assert events.week_ahead_fact(datetime(2026, 12, 13, 9, 0, tzinfo=JST)) is None      # 朝は渡さない
    assert events.week_ahead_fact(datetime(2026, 12, 14, 20, 30, tzinfo=JST)) is None     # 平日は渡さない
    facts = {"f1": {**f, "id": "f1"}}
    assert not checks.check_template("{{f1.headline}}。\n\nどれも結果はまだ出ていない。", facts)


def test_same_close_numbers_not_repeated_next_day():
    """12/13 10:31 の週の振り返りが、前日12:17 と同じ「AVGO +10.60%・NVDA -8.13%」（金曜の終値の1週間の変化）で出た → 削除。"""
    from datetime import timedelta
    from aiedit import pipeline, store
    from aiedit.common import now_utc
    avgo = {"id": "f1", "key": "stock:AVGO:week_change", "kind": "stock", "category": "week_change",
            "fields": {"symbol": "AVGO", "week_change_pct": "+10.60%", "asof": "米国12/11(金)終値"}}
    soxl = {"id": "f2", "key": "hl:xyz:SOXL:big_move", "kind": "hl", "category": "big_move",
            "fields": {"coin": "SOXL", "change_pct": "+9.71%", "asof": "日本時間12/12(土) 12:15時点"}}
    store.save_draft({"id": "20261212-1000w-2", "status": "posted", "template": "{{f1.symbol}} {{f1.week_change_pct}}・SOXL {{f2.change_pct}}",
                      "facts": [avgo, soxl]})
    store.record_post({"draft_id": "20261212-1000w-2", "posted_at": (now_utc() - timedelta(hours=22)).isoformat(),
                       "posted_at_jst": "2026-12-12 12:17", "topic_key": "hl:xyz:SOXL:big_move", "text": "x"})
    errs = pipeline.repeated_fact_numbers("{{f1.symbol}}の{{f1.week_change_pct}}が今週の半導体を象徴", {"f1": avgo})
    assert errs and "12-12 12:17" in errs[0]
    # HIP-3 の数字は時点が変われば別の数字なので使ってよい
    soxl_now = {**soxl, "fields": {**soxl["fields"], "change_pct": "+0.41%", "asof": "日本時間12/13(日) 10:18時点"}}
    assert not pipeline.repeated_fact_numbers("$SOXL {{f2.change_pct}}", {"f2": soxl_now})


def test_funding_value_needs_its_name():
    """12/13 10:31「$SOXL先物は年率+21.3%と高い」: 資金調達率と書かず、値動きの利回りに読めた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "SOXL", "market": "SOXL（HIP-3）", "funding_annual": "+21.3%", "change_pct": "+0.41%"}}}
    assert any("資金調達率" in e and "書かず" in e for e in checks.check_template("$SOXL先物は年率{{f1.funding_annual}}と高い。", facts))
    assert not any("書かず" in e for e in checks.check_template("$SOXL先物の資金調達率は年率{{f1.funding_annual}}。", facts))
    assert not any("書かず" in e for e in checks.check_template("年率{{f1.funding_annual}}のコストを払ってまで売る理由。", facts))


def test_weekly_review_only_on_saturday_and_sunday_has_its_own_slot():
    """12/13 日曜 10:31 の週の振り返りが前日（土曜）と同じ AVGO +10.60% の焼き直しになった → 週の振り返りは土曜だけ。日曜10時は別の枠。"""
    from datetime import datetime
    from aiedit import pipeline
    from aiedit.common import JST, slot_runs_on
    sat = datetime(2026, 12, 12, 10, 20, tzinfo=JST)
    sun = datetime(2026, 12, 13, 10, 20, tzinfo=JST)
    assert slot_runs_on({"days": "sat"}, sat) and not slot_runs_on({"days": "sat"}, sun)
    assert slot_runs_on({"days": "weekend"}, sun) and not slot_runs_on({"days": "manual"}, sun)
    import aiedit.pipeline as pl
    for when, want in ((sat, "1000w"), (sun, "1000s")):
        monkey = pl.now_jst
        pl.now_jst = lambda w=when: w
        try:
            assert pl.pick_slot("auto")["id"] == want
        finally:
            pl.now_jst = monkey


def test_lone_gainer_claim_needs_range():
    """12/13 14:16「BTC先物が週足で+4.31%と独歩高」: 同じ投稿でコインベース（COIN）は+6.80% → 削除。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "week_change", "fields": {"coin": "BTC", "week_change_pct": "+4.31%"}}}
    assert any("比べた範囲" in e for e in checks.check_template("米国株が軟調な中で、BTC先物が週足で{{f1.week_change_pct}}と独歩高。", facts))
    assert any("比べた範囲" in e for e in checks.check_template("今週はBTCの一人勝ちだった（{{f1.week_change_pct}}）。", facts))


def test_stock_week_and_hl_week_not_contrasted():
    """12/13 14:16「SOLが-4.73%と沈む一方でCOINが+6.80%と反応」: SOLは日曜までの7日、COINは金曜の終値までの5取引日。"""
    from aiedit import checks
    facts = {"f4": {"kind": "hl", "category": "week_change", "fields": {"coin": "SOL", "week_change_pct": "-4.73%"}},
             "f16": {"kind": "stock", "category": "week_change", "fields": {"symbol": "COIN", "week_change_pct": "+6.80%", "asof": "米国12/11(金)終値"}}}
    assert any("期間が違う" in e for e in checks.check_template("SOLが{{f4.week_change_pct}}と沈む一方でCOINが{{f16.week_change_pct}}と反応している。", facts))
    assert not any("期間が違う" in e for e in checks.check_template("COINは{{f16.week_change_pct}}。", facts))


def test_nested_parens_flattened():
    """12/13 21:03「オラクル（ORCL）の決算発表（米国12/14(月)の取引終了後（日本時間12/15(火)の早朝））」の二重の括弧。"""
    from aiedit import checks
    t = "①オラクル（ORCL）の決算発表（米国12/14(月)の取引終了後（日本時間12/15(火)の早朝））"
    assert checks.tidy_parens(t) == "①オラクル（ORCL）の決算発表（米国12/14(月)の取引終了後、日本時間12/15(火)の早朝）"


def test_target_period_end_and_deletions_are_flagged(monkeypatch):
    """12/14 9時: 12/1〜12/14 の目標の期間が終わった。期間が過ぎたまま古い目標で点検し続けない（🟡でClaudeが次の期間を決める）。
    削除は目標の件数を超えたら🟡（12/1〜12/14 は15件）。期間の前日は表示の平均を「—」と出す（None と出さない）。"""
    from datetime import datetime
    from aiedit import departments, store
    from aiedit.common import JST
    monkeypatch.setattr(departments, "config", lambda: {"targets": {"from": "2026-12-15", "to": "2026-12-28", "daily_impressions": 750,
                                                                    "followers": 1245, "posts_per_day": 5, "max_deleted": 1}})
    store.append_jsonl("followers.jsonl", {"date": "2026-12-14", "followers": 1237})
    before = departments.watch_growth(datetime(2026, 12, 14, 21, 0, tzinfo=JST))
    assert "表示の平均 —/750" in before["report"] and "None" not in before["report"]
    assert not any("期間" in t for _, t, _ in before["findings"])
    for i in (1, 2):
        store.write_json(f"drafts/20261216-1215-{i}.json", {"id": f"20261216-1215-{i}", "status": "deleted"})
    monkeypatch.setattr(departments, "now_utc", lambda: datetime(2026, 12, 17, 9, 0, tzinfo=JST))
    mid = departments.watch_growth(datetime(2026, 12, 17, 9, 0, tzinfo=JST))
    assert any("削除 2件（目標1件まで）" in t and fix == "claude" for _, t, fix in mid["findings"])
    monkeypatch.setattr(departments, "now_utc", lambda: datetime(2026, 12, 29, 9, 0, tzinfo=JST))
    after = departments.watch_growth(datetime(2026, 12, 29, 9, 0, tzinfo=JST))
    assert any("期間（12/15〜12/28）が終わった" in t and fix == "claude" for _, t, fix in after["findings"])


def test_follower_measures_fall_back_to_top_lead_when_both_failed():
    """12/14: フォロワーの2つの対策（follow_push・follow_question）がどちらも効かなかったら、表示の山を作る top_lead に替える
    （プロフィールのクリック率は枠に関係なくほぼ一定で、クリックは表示の大きい投稿に集まる）。"""
    from datetime import datetime, timedelta
    from aiedit import remedies, store
    from aiedit.common import JST
    now = datetime(2026, 12, 16, 18, 0, tzinfo=JST)
    store.write_json("departments/measure_judgments.json", {
        f"{k}@x": {"at": (now - timedelta(days=1)).isoformat(), "verdict": "効かなかった", "key": k} for k in ("follow_push", "follow_question")})
    msg = remedies._activate("follow_push", now, "growth")
    assert "別の対策に替えた" in msg and "top_lead" in remedies.measures(now)


def test_failed_measure_stops_its_running_rerun_and_falls_back_to_event_night(monkeypatch):
    """12/16: follow_question（12/12〜15）の判定の前に、同じ対策の次の回（12/15〜18）が始まっていた。
    「効かなかった」と判定したら実行中の回も止め、フォロワーの手が尽きたら夜の予定の切り口（event_night）に替える。"""
    from datetime import datetime, timedelta
    from aiedit import remedies, store
    from aiedit.common import JST
    first = datetime(2026, 12, 12, 16, 0, tzinfo=JST)
    remedies._activate("follow_question", first, "growth")
    rerun = datetime(2026, 12, 15, 16, 10, tzinfo=JST)
    remedies._activate("follow_question", rerun, "growth")
    assert "follow_question" in remedies.measures(rerun + timedelta(hours=1))
    posts, metrics = [], {}
    days = [(f"2026-12-{d:02d}", 600) for d in range(5, 12)] + [("2026-12-13", 300), ("2026-12-14", 300), ("2026-12-15", 300)]
    for day, imp in days:
        posts.append({"tweet_id": f"t{day}", "posted_at_jst": f"{day} 10:00", "posted_at": f"{day}T01:00:00+00:00", "slot_key": "x", "text": "a"})
        metrics[f"t{day}"] = {"24h": {"impressions": imp, "profile_clicks": 1}}
    for p in posts:
        store.append_jsonl("posts.jsonl", p)
    store.write_json("metrics.json", metrics)
    judge = datetime(2026, 12, 16, 18, 30, tzinfo=JST)
    out = remedies.judge_measures(judge)
    assert len(out) == 1 and "効かなかった" in out[0] and "実行中の回も止めた" in out[0]
    assert "follow_question" not in remedies.measures(judge + timedelta(minutes=1))
    store.write_json("departments/measure_judgments.json", {
        **(store.read_json("departments/measure_judgments.json", {}) or {}),
        **{f"{k}@x": {"at": (judge - timedelta(days=1)).isoformat(), "verdict": "効かなかった", "key": k} for k in ("follow_push", "top_lead")}})
    msg = remedies._activate("follow_question", judge + timedelta(minutes=2), "growth")
    assert "別の対策に替えた" in msg and "event_night" in remedies.measures(judge + timedelta(minutes=3))


def test_measure_not_followed_in_posts_is_not_judged_and_variants_follow_it():
    """12/16: follow_question（12/12〜15）の期間、昼と夜の枠の9件のうち1行目が疑問の投稿は1件だけだった。
    対策の形で出た投稿が少ないときは「効かなかった」と判定しない（7日間使えなくしない）。原稿では対策の形の案を先に試す。"""
    from datetime import datetime, timedelta
    from aiedit import remedies, store
    from aiedit.common import JST
    since = datetime(2026, 12, 12, 16, 0, tzinfo=JST)
    remedies._activate("follow_question", since, "growth")
    metrics = {}
    for d in range(5, 16):
        day = f"2026-12-{d:02d}"
        for slot, h in (("1215", 3), ("2030", 11)):
            tid = f"t{day}{slot}"
            store.append_jsonl("posts.jsonl", {"tweet_id": tid, "posted_at_jst": f"{day} {h + 9:02d}:30",
                                               "posted_at": f"{day}T{h:02d}:30:00+00:00", "slot_key": f"{day.replace('-', '')}-{slot}",
                                               "text": "$SOXLは24時間で+5.0%。\n次"})
            metrics[tid] = {"24h": {"impressions": 600 if d < 12 else 300, "profile_clicks": 1}}
    store.write_json("metrics.json", metrics)
    n, k = remedies.followed_share("follow_question", since, since + timedelta(days=3))
    assert n >= 3 and k == 0
    out = remedies.judge_measures(since + timedelta(days=4, hours=4))
    assert len(out) == 1 and "判定しない" in out[0] and "効かなかった" not in out[0]
    assert not remedies._cooling("follow_question", since + timedelta(days=4, hours=5))
    now = since + timedelta(hours=1)
    temps = ["$SOXLは24時間で+5.0%。", "$SOXLはなぜ24時間で+5.0%？\n答え"]
    assert remedies.prefer_measure_variants("1215", temps, now) == [1]
    assert remedies.prefer_measure_variants("0730", temps, now) == []  # 対象の枠でない
    assert remedies.prefer_measure_variants("1215", temps, since + timedelta(days=5)) == []  # 期間が終わった


def test_six_week_old_event_resurfacing_is_not_breaking_news(monkeypatch):
    """12/14 08:46: 「テザー社、バイナンス関連のセキュリティインシデントで15.6億ドル超のUSDTを凍結」（Pluang・TokenPost）が
    速報の候補になった。実際は10/29 のバイナンスのハックの直後の凍結（6週間前）。30日の検索では古い報道が見つからない → 90日まで探す。"""
    from datetime import timedelta
    from aiedit import news_watch
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(days=46)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    seen = []

    def items(q, w, lang="ja"):
        seen.append(w)
        return [{"title": "Tether freezes $971M USDT amid suspected Binance hack", "published": old}] if w == "when:90d" and lang == "en" else []
    monkeypatch.setattr(news_watch.sources, "news_items", items)
    story = {"story_key": "tether-freezes-1-56b-binance-security", "headline": "テザー社、バイナンス関連のセキュリティインシデントで15.6億ドル超のUSDTを凍結",
             "summary_ja": ""}
    assert news_watch._reported_earlier(story) and "when:90d" in seen


def test_same_forecast_report_days_later_is_not_new_news(isolated, monkeypatch):
    """12/14 17:27「グレースケール、ハイパーリキッドの米国展開を2027年と予測」（あたらしい経済）が速報の候補になった。
    12/10 に発表され 12/11 06:51 に投稿済みの「2027年の見通し」レポートの焼き直し（共通の語が「グレースケール」1つで、同じ出来事と判定できなかった）。"""
    from datetime import timedelta
    from aiedit import news_watch
    from aiedit.common import now_utc
    t = (now_utc() - timedelta(days=4)).isoformat()
    old = "グレースケールのザック・パンドル氏、米国の無期限先物が主流になると予測"
    store.write_json("news_facts.json", [{"key": "news:grayscale-zach-pandl-us-perps-mainstream", "asof": t, "status": "posted",
                                          "summary": "Grayscaleの調査責任者であるザック・パンドル氏は、米国内における無期限先物市場が2027年に向けて主流になると予測した。",
                                          "fields": {"headline": old, "who": "Grayscale"}}])
    store.write_json("news/stories.json", {"grayscale-zach-pandl-us-perps-mainstream": {"at": t, "posts": 1, "posted_or_queued": True,
                                                                                        "last_post_at": t, "headline": old}})
    monkeypatch.setattr(news_watch, "triage", lambda *a: [{"story_key": "grayscale-hyperliquid-us-launch-2027",
                        "headline": "グレースケール、ハイパーリキッドの米国展開を2027年と予測",
                        "summary_ja": "グレースケールは2027年の見通しで、ハイパーリキッドが米国で利用できるようになると予測した",
                        "importance": 5, "buzz_fit": 4, "in_scope": True, "fresh": True, "new_development": True,
                        "sources": ["あたらしい経済", "CoinPost"]}])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    out = news_watch.run({"items": [{"title": "グレースケール、ハイパーリキッドの米国展開を2027年と予測", "source": "あたらしい経済"}]})
    assert not out["actions"] and "grayscale-hyperliquid-us-launch-2027" not in store.read_json("news/stories.json", {})
    assert [f["story_key"] for f in store.read_jsonl("news/followups.jsonl")] == ["grayscale-zach-pandl-us-perps-mainstream"]
    # 別の会社の予測は別の出来事。同じ会社でも予測でない発表は same_forecast では結ばない
    assert not news_watch.same_forecast("ビットワイズ、2027年にビットコイン20万ドルを予測", old)
    assert not news_watch.same_forecast("グレースケール、HYPEのETFを申請", old)
    # 20分後の見張りが同じ見出しを別の名前で数えない
    assert news_watch.same_forecast("グレースケール、ハイパーリキッドの米国展開を2027年と予測", "グレースケール、ハイパーリキッドの米国展開を2027年と予測")


def test_ride_topic_has_a_fallback_measure():
    """12/14 18時: 話題便乗部の🟡（ride_topic は12/12に効かなかった）が「Claudeの点検で別の対策に替える」のまま残った → 自動で top_lead に替える。"""
    from datetime import datetime, timedelta
    from aiedit import remedies, store
    from aiedit.common import JST
    now = datetime(2026, 12, 14, 18, 0, tzinfo=JST)
    store.write_json("departments/measure_judgments.json", {
        "ride_topic@x": {"at": (now - timedelta(days=2)).isoformat(), "verdict": "効かなかった", "key": "ride_topic"}})
    assert "別の対策に替えた" in remedies._activate("ride_topic", now, "topic") and "top_lead" in remedies.measures(now)
    # 12/14 21時: top_lead も12/12に効かなかった（7日間使わない）→ 主役は変えずに話題の名前を添える対策（topic_mention）
    store.write_json("departments/measures.json", {})
    store.write_json("departments/measure_judgments.json", {
        f"{k}@x": {"at": (now - timedelta(days=2)).isoformat(), "verdict": "効かなかった", "key": k} for k in ("ride_topic", "top_lead")})
    assert "別の対策に替えた" in remedies._activate("ride_topic", now, "topic") and "topic_mention" in remedies.measures(now)
    assert "話題の名前" in remedies.measure_notes(now)


def test_event_first_candidate_is_not_skipped_as_recent(monkeypatch):
    """12/14 20:47: 1つ目の材料が予定（オラクルの決算・銘柄なし）の候補は主役が「」になり、1巡目で1件失敗すると「」が避ける銘柄に入って、
    2巡目と短文の書き直しで同じ形の候補がすべて「直近に投稿済み」で飛ばされ、夜の長文の枠を落とした。予定の材料には短い event・when を付ける。"""
    from datetime import datetime
    from aiedit import checks, events, pipeline
    from aiedit.common import JST
    facts = {"f1": {"fields": {"headline": "オラクル（ORCL）の決算発表は日本時間12/15(火)午前6時5分"}},
             "f9": {"fields": {"symbol": "xyz:KIOXIA", "coin": "KIOXIA"}}}
    assert pipeline._cand_symbol({"fact_ids": ["f1", "f9"]}, facts) == "KIOXIA"
    assert pipeline._cand_symbol({"fact_ids": ["f1"]}, facts) == ""
    tried: set = set()
    calls = []
    monkeypatch.setattr(pipeline, "run_writer", lambda slot, cand, fb: calls.append(cand["topic_key"]) or None)
    cfg = {"limits": {"max_candidates_per_slot": 3}}
    cands = [{"topic_key": "a", "fact_ids": ["f1"]}, {"topic_key": "b", "fact_ids": ["f1"]}]
    pipeline._write_drafts({"id": "2030"}, cands, "k", 1, facts, set(), set(), tried, cfg)
    assert "" not in tried and calls == ["a", "b"]
    calls.clear()
    pipeline._write_drafts({"id": "2030"}, cands, "k", 1, facts, set(), set(tried), tried, cfg)  # 2巡目（1巡目の失敗を避ける）
    assert calls == ["a", "b"]
    monkeypatch.setattr(events, "active", lambda now=None: [{"key": "earnings-orcl-2026-12-14", "name": "オラクル（ORCL）の決算発表",
                                                             "at": "2026-12-15T06:05:00+09:00", "who": "オラクル（ORCL）"}])
    f = events.context_facts(datetime(2026, 12, 14, 20, 0, tzinfo=JST))[0]
    assert f["fields"]["event"] == "オラクル（ORCL）の決算発表" and f["fields"]["when"]
    ok = {"f1": {"kind": "hl", "category": "breaking_news", "fields": f["fields"]}}
    assert not any("埋め込んで" in e for e in checks.check_template("{{f1.event}}を前に、先物の建玉が動いている。", ok))
    assert any("埋め込んで" in e for e in checks.check_template("{{f1.headline}}を前に、先物の建玉が動いている。", ok))


def test_non_us_listing_not_called_us_stock():
    """12/14 23:19「今夜の米国株、キオクシア（$KIOXIA）の先物価格が-3.81%の下落」: キオクシアは東証の銘柄 → 削除。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "hip3_top", "fields": {"symbol": "xyz:KIOXIA", "coin": "KIOXIA", "change_pct": "-3.81%"}},
             "f2": {"kind": "hl", "category": "hip3_top", "fields": {"symbol": "xyz:SOXL", "coin": "SOXL", "change_pct": "-2.12%"}}}
    assert any("米国の上場ではない" in e for e in checks.check_template("今夜の米国株、キオクシア（${{f1.coin}}）の先物価格が{{f1.change_pct}}の下落。", facts))
    assert any("米国の上場ではない" in e for e in checks.check_template("今夜の米国株、$KIOXIAの先物が{{f1.change_pct}}。", facts))
    assert not any("米国の上場ではない" in e for e in checks.check_template("今夜の米国株、${{f2.coin}}の先物が{{f2.change_pct}}。", facts))
    assert not any("米国の上場ではない" in e for e in checks.check_template("キオクシア（${{f1.coin}}）の先物が{{f1.change_pct}}。\n米国株の開場前に。", facts))


def test_whole_line_in_brackets_is_unwrapped():
    """12/15 00:18 の深夜の枠の最後の行が「【オラクル（ORCL）の決算発表は米国12/14(月)の取引終了後（日本時間12/15(火)の早朝）。】」だった。"""
    from aiedit import checks
    t = "建玉が約5.0億ドル。\n\n【オラクル（ORCL）の決算発表は米国12/14(月)の取引終了後、日本時間12/15(火)の早朝。】"
    assert checks.tidy_parens(t).endswith("\nオラクル（ORCL）の決算発表は米国12/14(月)の取引終了後、日本時間12/15(火)の早朝。")
    assert checks.tidy_parens("【いま起きてること】\n本文。") == "【いま起きてること】\n本文。"


def test_listing_story_for_already_listed_market_is_old(monkeypatch):
    """12/15 02:45「【初】HyperliquidでOpenAI先物が上場、評価額は1.42兆ドル」: io:OAI は前から上場していた（上場後の値上がりの記事）。
    本当の新規上場（今回の見張りで一覧に加わった銘柄）は通す。"""
    from aiedit import news_watch, store
    store.write_json("hl_universe.json", ["io:OAI", "xyz:NVDA"])
    news_watch._PREV_UNIVERSE.clear()
    news_watch._PREV_UNIVERSE.update(store.read_json("hl_universe.json", []))
    assert news_watch._already_listed({"headline": "【初】HyperliquidでOpenAI先物が上場、評価額は1.42兆ドル"})
    assert not news_watch._already_listed({"headline": "【速報】Hyperliquid、新市場「xyz:KRE」の取引を開始"})
    assert not news_watch._already_listed({"headline": "OpenAI、新しいモデルを発表", "summary_ja": "Hyperliquidの先物も上昇"})
    # run() は一覧を更新する前の銘柄と比べる（オンチェーンの新規上場を古い話にしない）
    monkeypatch.setattr(news_watch, "triage", lambda *a: [])
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch.sources, "news_items", lambda *a, **k: [])
    news_watch.run({"universe": ["io:OAI", "xyz:NVDA", "xyz:KRE"], "items": [{"title": "Hyperliquid lists xyz:KRE", "source": "onchain"}]})
    assert "XYZ:KRE" not in {n.upper() for n in news_watch._PREV_UNIVERSE}
    assert not news_watch._already_listed({"headline": "【速報】Hyperliquid、新市場「KRE」の取引を開始"})


def test_pre_release_articles_are_not_the_event_result(isolated, monkeypatch):
    """12/15 06:07: オラクルの決算（06:05）の結果として、05:59 に出た「オラクル決算控えビットコイン4.7万ドル割れ、米国株も上げ幅縮小」を
    速報にした。発表の時刻より前の記事・「〜控え」「ahead of」の記事は結果ではない。発表のあとの結果の記事は今までどおり速報の候補。"""
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-14T21:07:00+00:00")
    store.write_json("events.json", [{"key": "earnings-orcl-2026-12-14", "name": "オラクル（ORCL）の決算発表",
                                      "at": "2026-12-15T06:05:00+09:00", "who": "オラクル（ORCL）"}])
    monkeypatch.setattr(news_watch, "_dispatch_news_slot", lambda: True)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(news_watch, "_reported_earlier", lambda s: False)
    pre = {"story_key": "orcl-btc", "headline": "オラクル決算控えビットコイン4.7万ドル割れ、米国株も上げ幅縮小", "summary_ja": "オラクルの決算発表を控え…",
           "importance": 4, "buzz_fit": 4, "in_scope": True, "fresh": True, "sources": ["CRYPTO TIMES", "TheStreet"]}
    monkeypatch.setattr(news_watch, "triage", lambda new, ctx, hype, focus=None: [] if focus else [dict(pre)])
    items = [{"title": "Bitcoin slips below $47K ahead of Oracle earnings", "source": "TheStreet",
              "published": "Mon, 14 Dec 2026 20:59:26 GMT", "event": "earnings-orcl-2026-12-14"},
             {"title": "オラクル決算控えビットコイン4.7万ドル割れ", "source": "CRYPTO TIMES",
              "published": "Mon, 14 Dec 2026 21:01:00 GMT", "event": "earnings-orcl-2026-12-14"}]
    res = news_watch.run({"items": items})
    assert not res["actions"] and not store.read_json("news_facts.json", [])
    # 発表のあとの結果の記事は速報の候補（予想を上回る・expected などの語があっても結果として扱う）
    post = {"story_key": "orcl", "headline": "オラクル、予想を上回る決算", "summary_ja": "…", "importance": 4, "fresh": True,
            "sources": ["CNBC", "Reuters"], "fields": {"headline": "オラクル、予想を上回る決算", "what": "…"}}
    monkeypatch.setattr(news_watch, "triage", lambda new, ctx, hype, focus=None: [dict(post)])
    items = [{"title": "Oracle revenue beats expectations, shares jump after hours", "source": "CNBC",
              "published": "Mon, 14 Dec 2026 21:12:00 GMT", "event": "earnings-orcl-2026-12-14"},
             {"title": "Oracle results top estimates on cloud demand", "source": "Reuters",
              "published": "Mon, 14 Dec 2026 21:14:00 GMT", "event": "earnings-orcl-2026-12-14"}]
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-14T21:20:00+00:00")
    res = news_watch.run({"items": items})
    assert [s["story_key"] for s in res["stories"]] == ["earnings-orcl-2026-12-14"]


def test_news_party_market_is_added_and_unrelated_symbols_dropped(monkeypatch):
    """12/15 06:27 オラクル決算の速報: 材料に ORCL の数字がなく、NVDA・SOXL を組み合わせて全案が破棄された。
    当事者の市場（xyz:ORCL）を材料に足し、速報の候補からは当事者ではない銘柄の数字を外す。"""
    markets = [
        {"coin": "xyz:ORCL", "dex": "xyz", "mark": 210.5, "change_pct": 8.2, "oi_usd": 3e7, "vol_usd": 9e7, "funding_annual_pct": 10.9},
        {"coin": "io:ORCL", "dex": "io", "mark": 210.1, "change_pct": 8.0, "oi_usd": 1e6, "vol_usd": 2e6, "funding_annual_pct": 10.9},
        {"coin": "xyz:NVDA", "dex": "xyz", "mark": 124.4, "change_pct": -3.0, "oi_usd": 3.8e8, "vol_usd": 1.8e8, "funding_annual_pct": 20.2},
    ]
    monkeypatch.setattr(collect_hyperliquid, "fetch_markets", lambda: markets)
    news = {"id": "f1", "key": "news:earnings-orcl", "category": "breaking_news", "kind": "news",
            "fields": {"headline": "オラクル決算、クラウド売上高146%増", "what": "売上高が予想を上回った"}}
    got = collect_hyperliquid.party_facts([news], have={"NVDA"})
    assert [f["fields"]["symbol"] for f in got] == ["ORCL"]
    assert got[0]["category"] == "news_party" and got[0]["refresh"]["coin"] == "xyz:ORCL"  # 建玉の大きい市場
    assert collect_hyperliquid.party_facts([news], have={"ORCL"}) == []  # 既に材料にあれば足さない
    party = {**got[0], "id": "f3"}
    nvda = {"id": "f2", "key": "hl:xyz:NVDA:hip3_top", "category": "hip3_top", "kind": "hl", "fields": {"coin": "NVDA", "symbol": "NVDA"}}
    overview = {"id": "f4", "key": "hl:market:overview", "category": "overview", "kind": "hl", "fields": {"total_oi": "約98億ドル"}}
    by_id = {"f1": news, "f2": nvda, "f3": party, "f4": overview}
    assert pipeline.news_party_ids(["f1", "f2", "f4"], [news], by_id) == ["f1", "f4", "f3"]
    # 当事者の名前がない速報（市場全体の話）はそのまま
    market_news = {**news, "fields": {"headline": "米CPIが予想を上回る", "what": "物価の伸びが加速"}}
    assert pipeline.news_party_ids(["f1", "f2"], [market_news], {**by_id, "f1": market_news}) == ["f1", "f2"]


def test_embedded_news_headline_is_quoted_not_rejected():
    """12/15 オラクル決算の速報で、18案のうち9案が「見出しを助詞でつないで埋め込んでいる」で破棄された。「」で囲んで直す。"""
    facts = {"f1": {"id": "f1", "category": "breaking_news", "kind": "news",
                    "fields": {"headline": "オラクル決算、クラウド売上高146%増", "what": "売上高が予想を上回った"}}}
    for t in ("{{f1.headline}}を受けて、時間外で動いている", "{{f1.what}}が確認された", "{{f1.headline}}直後の値動き"):
        assert checks.check_template(t, facts)  # 直さなければ破棄される
        fixed = checks.quote_embedded_news(t)
        assert fixed.startswith("「{{f1.") and not checks.check_template(fixed, facts), fixed
    for t in ("{{f1.headline}}。\n次", "「{{f1.headline}}」を受けて", "【速報】{{f1.headline}}"):
        assert checks.quote_embedded_news(t) == t
    # 見出しを述語にした文は囲んでも読めない（12/16 note「ビットコインが「ビットコインが4万5000ドル台を割り込む」し」）→ 直さずに外す
    for t in ("ビットコインが{{f1.headline}}し、緊張が走った", "なぜビットコインは{{f1.headline}}のか", "売上高が前年比{{f1.headline}}という伸び"):
        assert checks.quote_embedded_news(t) == t and checks.check_template(t, facts)


def test_top_name_big_move_candidate_is_added_when_editor_missed_it():
    """12/15 07:40 SOXL -9.85%（材料にあった）を編集長が候補にせず、INTC が主役になった。一番通じる名前の±5%以上の動きは自動で候補に足す。"""
    facts = {
        "f1": {"id": "f1", "key": "stock:INTC:big_move", "kind": "stock", "category": "big_move",
               "fields": {"symbol": "INTC"}, "raw": {"change_pct": -5.11}},
        "f2": {"id": "f2", "key": "hl:xyz:SOXL:hip3_top", "kind": "hl", "category": "hip3_top",
               "fields": {"coin": "SOXL", "symbol": "SOXL"}, "raw": {"change_pct": -9.848}},
        "f3": {"id": "f3", "key": "hl:xyz:SP500:hip3_top", "kind": "hl", "category": "hip3_top",
               "fields": {"coin": "SP500", "symbol": "SP500"}, "raw": {"change_pct": -1.26}},
    }
    slot = {"id": "0730", "kind": "stock"}
    cands = [{"fact_ids": ["f1"], "topic_key": "stock:INTC:big_move", "total": 84}]
    out = pipeline.add_top_move_candidate(cands, facts, slot, 80)
    assert [c["topic_key"] for c in out] == ["stock:INTC:big_move", "hl:xyz:SOXL:hip3_top"] and out[1]["total"] == 84
    assert pipeline.rank_candidates(out, facts, slot)[0]["topic_key"] == "hl:xyz:SOXL:hip3_top"  # 一番通じる主役が先
    assert pipeline.add_top_move_candidate(out, facts, slot, 80) == out  # 既に候補にあれば足さない
    small = {**facts, "f2": {**facts["f2"], "raw": {"change_pct": -1.2}}}
    assert pipeline.add_top_move_candidate(cands, small, slot, 80) == cands  # 小さい動きは足さない
    assert pipeline.add_top_move_candidate(cands, facts, {"id": "news", "kind": "hl"}, 80) == cands  # 速報枠は対象外


def test_open_interest_level_alone_in_first_line_is_rejected():
    """12/15 14時の分析: 1行目が建玉の水準だけ（「$SP500の先物建玉、週末なのに約4.8億ドルも入ってるな」）は一番通じる名前でも39〜81表示。"""
    bad = "$SP500の先物建玉、週末なのに約4.8億ドルも入ってるな。\n\n12:18時点で資金調達率は年率+10.9%。"
    assert any("建玉の水準" in e for e in checks.check_text(bad, "hl:xyz:SP500:hip3_top"))
    ok = "今夜の米国株開場前、$SOXL先物の建玉が24時間で+57.5%と急増している。\n\n建玉は約3,400万ドル。"
    assert not any("建玉の水準" in e for e in checks.check_text(ok, "hl:xyz:SOXL:oi_change"))
    news = "【速報】Hyperliquid、新市場の建玉が約1億ドルに\n\n取引開始から1日で到達した。"
    assert not any("建玉の水準" in e for e in checks.check_text(news, "news:x"))


def test_news_triage_story_without_headline_does_not_crash(monkeypatch):
    """12/15 16:45 予備のモデルが headline のない話題を返し、add_fact で KeyError になって速報の見張りが止まった。"""
    from aiedit import news_watch
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: {"stories": [
        {"story_key": "a", "fields": {"headline": "見出しは fields だけ"}, "importance": 4},
        {"story_key": "b", "importance": 5},  # 見出しがどこにもない → 捨てる
        {"headline": "story_key がない"},
        "壊れた行",
    ]})
    got = news_watch.triage([], [], None)
    assert [s["story_key"] for s in got] == ["a"] and got[0]["headline"] == "見出しは fields だけ"
    news_watch.add_fact({"story_key": "c", "fields": {"headline": "【速報】fields の見出し"}, "sources": []})
    facts = store.read_json("news_facts.json", [])
    assert facts[-1]["fields"]["headline"] == "fields の見出し" and facts[-1]["summary"] == "fields の見出し"


def test_price_level_story_is_confirmed_by_hyperliquid_price():
    """12/15 13:43 のBTCの4万5000ドル割れを、報道が2社そろうまで待って106分遅れで投稿した。価格の節目は Hyperliquid の価格で確かめる。"""
    from aiedit import news_watch
    mids = {"BTC": "44096.0", "ETH": "1425.0", "HYPE": "59.3"}
    assert news_watch._price_level("ビットコインが4万5000ドル台を割り込む") == 45000
    assert news_watch._price_level("Bitcoin falls below $45K") == 45000
    assert news_watch._price_level("イーサリアムが1,500ドルを割る") == 1500
    assert news_watch._price_level_confirmed({"headline": "ビットコインが4万5000ドル台を割り込む"}, mids)
    assert news_watch._price_level_confirmed({"headline": "Bitcoin slips under $45,000 as dollar strengthens"}, mids)
    assert not news_watch._price_level_confirmed({"headline": "ビットコインが4万5000ドルを突破"}, mids)  # 今の価格と合わない
    assert not news_watch._price_level_confirmed({"headline": "ビットコインが10万ドル割れ"}, mids)  # 節目から遠い
    assert not news_watch._price_level_confirmed({"headline": "ビットコイン、ETFに5億ドルの流入"}, mids)  # 価格の節目の話ではない
    assert news_watch._price_level_confirmed({"headline": "HYPEが60ドルを割り込む"}, mids)
    s = {"headline": "ビットコインが4万5000ドル台を割り込む", "sources": ["Pluang"]}
    assert not news_watch._verified(s)
    s["sources"].append("Hyperliquidの価格（オンチェーン）")
    assert news_watch._verified(s)


def test_missing_close_date_is_added_not_rejected():
    """12/15 20:30 の夜の長文: 米国株の終値の時点（{{fN.asof}}）の書き漏れだけで長文の案が破棄され、短文で出した。書き漏れは直す。"""
    facts = {
        "f1": {"id": "f1", "kind": "hl", "category": "hip3_top", "fields": {"coin": "XYZ100", "change_pct": "-0.91%"}},
        "f2": {"id": "f2", "kind": "stock", "category": "big_move",
               "fields": {"symbol": "MSFT", "change_pct": "-2.66%", "price": "$410.20", "asof": "米国10/23(金)終値"}},
        "f3": {"id": "f3", "kind": "stock", "category": "quote",
               "fields": {"symbol": "AAPL", "change_pct": "-1.77%", "asof": "米国10/25(日)終値"}},
    }
    t = "ナスダック100先物は{{f1.change_pct}}。\n・MSFT：{{f2.price}}（{{f2.change_pct}}）\nアップルは{{f3.change_pct}}にとどまった。"
    assert any("終値の時点" in e for e in checks.check_template(t, facts))
    fixed = checks.add_close_asof(t, facts)
    assert "（{{f2.change_pct}}・{{f2.asof}}）" in fixed and "{{f3.change_pct}}（{{f3.asof}}）" in fixed
    assert not any("終値の時点" in e for e in checks.check_template(fixed, facts))
    assert checks.add_close_asof(fixed, facts) == fixed  # 2回目は何もしない
    only_stock = "MSFTは{{f2.change_pct}}。"
    assert checks.add_close_asof(only_stock, facts) == only_stock  # Hyperliquid の数字と並べないときは足さない


def test_target_average_counts_only_days_with_all_24h_numbers(monkeypatch):
    """12/16 3時: 12/15 の7件のうち24時間後の数字は1件（238）だけなのに「1日の表示の平均 238（目標750）」と🟡を出した。"""
    from datetime import datetime
    from aiedit import departments, store
    from aiedit.common import JST
    monkeypatch.setattr(departments, "config", lambda: {"targets": {"from": "2026-12-15", "to": "2026-12-28", "daily_impressions": 750,
                                                                    "followers": 1245, "posts_per_day": 5, "max_deleted": 4}})
    for i, t in enumerate(("00:18", "07:40", "10:19")):
        store.append_jsonl("posts.jsonl", {"tweet_id": str(i), "posted_at_jst": f"2026-12-15 {t}", "text": "x"})
    store.write_json("metrics.json", {"0": {"24h": {"impressions": 238}}})
    p = departments.targets_progress(datetime(2026, 12, 16, 3, 7, tzinfo=JST))
    assert p["avg_impressions"] is None  # まだそろっていない
    store.write_json("metrics.json", {"0": {"24h": {"impressions": 238}}, "1": {"24h": {"impressions": 82}}, "2": {"24h": {"impressions": 65}}})
    assert departments.targets_progress(datetime(2026, 12, 16, 12, 0, tzinfo=JST))["avg_impressions"] == 385
    store.write_json("metrics.json", {"0": {"24h": {"impressions": 238}}})
    assert departments.targets_progress(datetime(2026, 12, 17, 9, 0, tzinfo=JST))["avg_impressions"] == 238  # 2日たったらそろった分で数える


def test_worker_detects_btc_eth_round_level_breaks():
    """12/18: BTC・ETHの価格の速報は通常の投稿の約3倍の表示（中央値258・プロフィールのクリック率0.30%）。
    報道より先に、直近30日の安値・高値を更新して切りのいい値段を割った・超えた瞬間を Worker がオンチェーン価格で拾う。"""
    import json as _json
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("node がない環境")
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    start = src.index("const LEVEL_STEPS")
    end = src.index("async function priceLevels")
    js = src[start:end] + """
const lows = Array(30).fill(45200), highs = Array(30).fill(51800);
const day = 86400000, now = Date.parse("2026-12-18T00:00:00Z");
const r = {
  down: levelBreak("BTC", 44900, lows, highs, 1000),       // 30日の安値45,200の下の節目45,000を割った
  near: levelBreak("BTC", 45100, lows, highs, 1000),       // 安値は更新したが節目（45,000）はまだ
  inside: levelBreak("BTC", 48000, lows, highs, 1000),
  up: levelBreak("ETH", 3310, Array(30).fill(2800), Array(30).fill(3240), 100),
  title: levelTitle({ coin: "BTC", dir: "down", level: 45000 }),
  sent_same: levelAlreadySent({ coin: "BTC", dir: "down", level: 45000 }, { BTC: { down: { level: 45000, at: "2026-12-17T00:00:00Z" } } }, now),
  sent_lower: levelAlreadySent({ coin: "BTC", dir: "down", level: 44000 }, { BTC: { down: { level: 45000, at: "2026-12-17T00:00:00Z" } } }, now),
  sent_old: levelAlreadySent({ coin: "BTC", dir: "down", level: 45000 }, { BTC: { down: { level: 45000, at: "2026-11-01T00:00:00Z" } } }, now),
};
console.log(JSON.stringify(r));
"""
    out = _json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out["down"]["dir"] == "down" and out["down"]["level"] == 45000
    assert out["near"] is None and out["inside"] is None
    assert out["up"]["dir"] == "up" and out["up"]["level"] == 3300
    assert out["title"] == "【節目】BTCが$45,000を下回り、直近30日間の安値を更新（Hyperliquidのオンチェーン価格で確認）"
    assert out["sent_same"] is True and out["sent_lower"] is False and out["sent_old"] is False
    # 見張りの本体に組み込まれ、知らせた節目を news_watch に渡している
    assert 'timed("levels", () => priceLevels(env), [])' in src and "levels: levels.map(" in src
    assert 'step("levels"' in src


def test_news_watch_remembers_announced_levels(isolated, monkeypatch):
    from aiedit import news_watch
    monkeypatch.setattr(news_watch, "triage", lambda *a, **k: [])
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    news_watch.run({"items": [{"title": "【節目】BTCが$45,000を下回り、直近30日間の安値を更新（Hyperliquidのオンチェーン価格で確認）",
                               "source": "Hyperliquid（オンチェーン）", "official": True}],
                    "levels": [{"coin": "BTC", "dir": "down", "level": 45000}]})
    lv = store.read_json("levels.json", {})
    assert lv["BTC"]["down"]["level"] == 45000 and lv["BTC"]["down"]["at"]


def test_short_post_distortion_word_once_a_day(monkeypatch):
    """12/18: 直近30投稿の1/3が「歪み」。短文の「歪み」は中央値54（16件・クリック1）、なしは75（51件・クリック7）。
    短文では24時間に1回まで。長文・速報はこれまでどおり。"""
    from datetime import datetime, timedelta
    from aiedit import checks, store
    from aiedit.common import now_utc
    posts = [{"text": "S&P500は買い戻されたのに、建玉は減る「歪み」。", "topic_key": "stock:SPY:big_move",
              "posted_at": (now_utc() - timedelta(hours=5)).isoformat()}]
    monkeypatch.setattr(store, "recent_posts", lambda h: [p for p in posts if now_utc() - datetime.fromisoformat(p["posted_at"]) < timedelta(hours=h)])
    text = "エヌビディアが+11.75%も上げたのに、先物の建玉は-12.9%。\n\n急騰の裏でポジション解消が進む「歪み」がある。"
    assert any("「歪み」" in e for e in checks.check_text(text, "stock:NVDA:big_move"))
    assert not any("「歪み」" in e for e in checks.check_text(text, "stock:NVDA:big_move", fmt="long"))
    assert not any("「歪み」" in e for e in checks.check_text(text, "news:x"))
    posts[0]["posted_at"] = (now_utc() - timedelta(hours=25)).isoformat()
    assert not any("「歪み」" in e for e in checks.check_text(text, "stock:NVDA:big_move"))


def test_volume_only_angle_ranked_after_big_names():
    """12/18 10:34: $XYZ100（一番通じる主役）の「出来高が約5.4億ドル」が、+11.75% の $NVDA より先に書かれた。
    出来高の量だけの切り口は 11/24〜 9件・中央値70・プロフィールクリック0 → 大きな名前より後ろ。"""
    from aiedit import pipeline
    facts = {"x": {"kind": "hl", "fields": {"coin": "xyz:XYZ100"}}, "n": {"kind": "hl", "fields": {"coin": "xyz:NVDA"}},
             "s": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}}, "i": {"kind": "hl", "fields": {"coin": "xyz:INIT"}}}
    cands = [{"fact_ids": ["x"], "total": 86, "topic_key": "hl:xyz:XYZ100:volume_top"},
             {"fact_ids": ["n"], "total": 89, "topic_key": "hl:xyz:NVDA:big_move"},
             {"fact_ids": ["i"], "total": 87, "topic_key": "hl:xyz:INIT:big_move"},
             {"fact_ids": ["s"], "total": 80, "topic_key": "hl:xyz:SOXL:hip3_top"}]
    order = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"kind": "hl"})]
    assert order[:2] == ["SOXL", "NVDA"]
    assert order.index("XYZ100") > order.index("NVDA")


def test_price_check_does_not_confirm_other_claims_or_old_levels(monkeypatch):
    """12/18 17:31: 「イーサリアムがテザーを抜き時価総額2位に返り咲き ビットコインは4万5000ドル割れ」を、BTC の価格だけで
    確認済みにして【速報】で出した（テザーの話は BigGo・CryptoTicker だけ。4万5000ドル割れは12/15に、4万4000ドル割れは12/17に出していた）。"""
    from datetime import timedelta
    from aiedit import news_watch, store
    from aiedit.common import now_utc
    mids = {"BTC": "44096.0", "ETH": "1430.0"}
    posts = []
    monkeypatch.setattr(store, "recent_posts", lambda h: posts)
    head = "【速報】イーサリアムがテザーを抜き時価総額2位に返り咲き、ビットコインは4万5000ドル割れ"
    assert not news_watch._price_level_confirmed({"headline": head}, mids)
    assert news_watch._price_level_confirmed({"headline": "ビットコインが4万5000ドル台を割り込む"}, mids)
    # 直近の速報で4万4000ドル割れ（より先の節目）を出していたら、4万5000ドル割れは新しい出来事ではない
    posts.append({"topic_key": "news:bitcoin-crash-below-44k", "posted_at": (now_utc() - timedelta(days=1)).isoformat(),
                  "text": "【速報】ビットコイン、4万4000ドルを割り込む\n\n..."})
    assert not news_watch._price_level_confirmed({"headline": "ビットコインが4万5000ドル台を割り込む"}, mids)
    # 上げの節目・別の通貨は別
    assert news_watch._price_level_confirmed({"headline": "イーサリアムが1,400ドルを突破"}, mids)
    # 通常の投稿（速報でない）は数えない
    posts[0]["topic_key"] = "hl:BTC:big_move"
    assert news_watch._price_level_confirmed({"headline": "ビットコインが4万5000ドル台を割り込む"}, mids)


def test_same_close_date_not_doubled_and_stock_change_not_called_24h():
    """12/18 21:03 夜の長文: 「コインベース（$COIN）が前日比+7.28%（米国12/17終値・米国12/17終値）」と時点が2回並び、
    「ロビンフッド（$HOOD）はなぜ24時間で+12.12%」は米国12/17の終値の前日比だった（投稿は終値の15時間後）。"""
    from aiedit import checks
    facts = {"f21": {"kind": "stock", "fields": {"symbol": "COIN", "change_pct": "+7.28%", "asof": "米国12/17終値"}},
             "f22": {"kind": "stock", "fields": {"symbol": "HOOD", "change_pct": "+12.12%", "asof": "米国12/17終値"}},
             "f39": {"kind": "hl", "fields": {"coin": "ANT", "change_pct": "+3.84%", "asof": "日本時間12/18(金) 20:53時点"}}}
    t = "$COINが前日比{{f21.change_pct}}（{{f22.asof}}）と堅調。ANTは{{f39.change_pct}}。"
    out = checks.add_close_asof(t, facts)
    assert out.count(".asof}}") == 1
    assert "（米国12/17終値）" in checks.render("+7.28%（{{f22.asof}}・{{f21.asof}}）", facts)
    t2 = "$HOODはなぜ24時間で{{f22.change_pct}}も上げたのか？\nANTの先物は24時間で{{f39.change_pct}}。"
    got = checks.fix_stock_24h(t2, facts)
    assert got.startswith("$HOODはなぜ前日比で{{f22.change_pct}}")
    assert "ANTの先物は24時間で{{f39.change_pct}}" in got  # 先物の24時間の数字はそのまま


def test_earnings_after_close_is_not_the_cause_of_that_close(monkeypatch):
    """12/18 21:23 夜の長文「マイクロン（MU）の好決算を受け、半導体株全体に買いが広がりSOXXは前日比+8.73%の急反発」:
    SOXX は米国12/17の終値。マイクロンの決算は米国12/17の取引終了後（日本時間12/18 06:05）で順序が逆。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import checks, store, common
    jst = timezone(timedelta(hours=9))
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 12, 18, 21, 16, tzinfo=jst))
    ev = [{"key": "earnings-mu-2026-12-17", "name": "マイクロン（MU）の決算発表", "at": "2026-12-18T06:05:00+09:00",
           "when": "米国12/17(木)の取引終了後（日本時間12/18(金)の早朝）", "who": "マイクロン（MU）"}]
    real = store.read_json
    monkeypatch.setattr(store, "read_json", lambda name, default=None: ev if name == "events.json" else real(name, default))
    facts = {"f4": {"kind": "stock", "fields": {"symbol": "SOXX", "change_pct": "+8.73%", "asof": "米国12/17終値"}},
             "f9": {"kind": "stock", "fields": {"symbol": "MU", "change_pct": "+3.10%", "asof": "米国12/18終値"}}}
    bad = "マイクロン（$MU）の好決算を受け、半導体株全体に買いが広がりSOXXは前日比{{f4.change_pct}}の急反発を見せた。"
    assert checks.earnings_after_close_cause(bad, facts)
    # 決算の後の終値（米国12/18）の動きなら理由にしてよい
    ok = "マイクロンの決算を受け、MUは{{f9.change_pct}}。"
    assert not checks.earnings_after_close_cause(ok, facts)
    # 決算に触れない文は対象外
    assert not checks.earnings_after_close_cause("SOXXは前日比{{f4.change_pct}}の急反発。", facts)


def test_news_after_close_is_not_used_as_the_reason_of_that_close(monkeypatch):
    """12/18 21:43 夜の長文「『日銀、政策金利を1.5%に引き上げ…』を受けたマクロの警戒感を、ハイテク株の強い買いが完全に打ち消した形」:
    QQQ +4.45% は米国12/17の終値（日本時間12/18 06:00）、日銀の決定は日本時間12/18 12時で順序が逆。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import checks, common
    jst = timezone(timedelta(hours=9))
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 12, 18, 21, 38, tzinfo=jst))
    facts = {"f3": {"kind": "stock", "fields": {"symbol": "QQQ", "change_pct": "+4.45%", "asof": "米国12/17終値"}},
             "f1": {"kind": "hl", "category": "breaking_news", "key": "news:boj-2026-12",
                    "first_reported_at": "2026-12-18T03:00:00+00:00", "fields": {"headline": "日銀、政策金利を1.5%に引き上げ"}}}
    bad = "$QQQは{{f3.change_pct}}。\n「{{f1.headline}}」を受けたマクロの警戒感を、ハイテク株の強い買いが打ち消した形。"
    assert checks.earnings_after_close_cause(bad, facts)
    # 終値より前の出来事なら対象外
    facts["f1"]["first_reported_at"] = "2026-12-17T10:00:00+00:00"
    assert not checks.earnings_after_close_cause(bad, facts)
    # 「を受け」で結ばずに並べるだけなら対象外
    facts["f1"]["first_reported_at"] = "2026-12-18T03:00:00+00:00"
    assert not checks.earnings_after_close_cause("「{{f1.headline}}」。$QQQは{{f3.change_pct}}（米国12/17終値）。", facts)
    # 12/20 週次会議: 「〜の裏で」「〜と同時に」でも同じ（終値の後の出来事と同じ時間に起きたように読める）
    for joint in ("の裏で", "と同時に", "で買われ"):
        assert checks.earnings_after_close_cause("$QQQは{{f3.change_pct}}。「{{f1.headline}}」" + joint + "ハイテク株が上げた。", facts), joint


def test_already_positive_value_is_not_said_to_turn_positive():
    """12/18 21:43「ナスダック100の建玉+0.1%がプラスに転じるか」（すでにプラス）。"""
    from aiedit import checks
    facts = {"f38": {"kind": "hl", "fields": {"coin": "XYZ100", "symbol": "XYZ100", "oi_change_pct": "+0.1%", "asof": "日本時間12/18(金) 21:38時点"}},
             "f40": {"kind": "hl", "fields": {"coin": "SP500", "symbol": "SP500", "oi_change_pct": "-5.8%", "asof": "日本時間12/18(金) 21:38時点"}}}
    bad = "【次に見るポイント】\n① $XYZ100の建玉{{f38.oi_change_pct}}がプラスに転じるか"
    assert any("転じるか" in e for e in checks.check_template(bad, facts))
    ok = "【次に見るポイント】\n① SP500の建玉{{f40.oi_change_pct}}がプラスに転じるか"
    assert not any("転じるか" in e for e in checks.check_template(ok, facts))


def test_writer_gets_timeline_of_close_news_and_earnings(monkeypatch):
    """12/18 夜の長文で、終値の後に出た決算・日銀を、その終値の理由にした（3本削除）。書く前に時系列を渡す。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import pipeline, store
    jst = timezone(timedelta(hours=9))
    ev = [{"key": "earnings-mu-2026-12-17", "name": "マイクロン（MU）の決算発表", "at": "2026-12-18T06:05:00+09:00", "who": "マイクロン（MU）"}]
    real = store.read_json
    monkeypatch.setattr(store, "read_json", lambda name, default=None: ev if name == "events.json" else real(name, default))
    used = [{"id": "f3", "kind": "stock", "fields": {"symbol": "QQQ", "asof": "米国12/17終値"}},
            {"id": "f1", "kind": "hl", "category": "breaking_news", "first_reported_at": "2026-12-18T03:00:00+00:00",
             "fields": {"headline": "日銀、政策金利を1.5%に引き上げ"}},
            {"id": "f38", "kind": "hl", "fields": {"coin": "XYZ100", "asof": "日本時間12/18(金) 21:38時点"}}]
    tl = pipeline.timeline_text(used, datetime(2026, 12, 18, 21, 38, tzinfo=jst)).split("\n")
    labels = [r.split(" ", 2)[2] for r in tl]
    assert [l[:4] for l in labels] == ["米国12", "マイクロ", "速報「日", "いま（H"], labels
    assert tl[0].startswith("・12/18 06:00")
    # 終値の材料がなければ出さない
    assert pipeline.timeline_text(used[1:], datetime(2026, 12, 18, 21, 38, tzinfo=jst)) == ""


def test_midday_slot_prefers_live_hip3_over_yesterdays_close():
    """12/19 9時: 昼の枠で前日の米国株の終値が主役の投稿は 中央値40（5件）、Hyperliquid の今の数字は68（17件）。
    12/18 12:51 $NVDA +11.75%（米国12/17終値）は9時間で44。朝の枠（終値が新しい）は今までどおり。"""
    from aiedit import pipeline
    facts = {"n": {"kind": "stock", "fields": {"symbol": "NVDA"}}, "h": {"kind": "hl", "fields": {"coin": "xyz:AMD"}}}
    cands = [{"fact_ids": ["n"], "total": 93, "topic_key": "stock:NVDA:big_move"},
             {"fact_ids": ["h"], "total": 85, "topic_key": "hl:xyz:AMD:funding_extreme"}]
    noon = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"id": "1215", "kind": "stock"})]
    morning = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"id": "0730", "kind": "stock"})]
    assert noon[0] == "AMD" and morning[0] == "NVDA"


def test_defiant_feed_watched_and_close_close_fixed():
    """12/19 11:21: trade[XYZ] の Anthropic 先物の上限引き上げの速報が初報から158分後（The Defiant を見ていなかった）。
    12/19 10:20: 1週間の振り返りに「（12/11(金)〜12/18(金)の終値の終値）」。"""
    from pathlib import Path
    from aiedit import checks
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text()
    assert "https://thedefiant.io/api/feed" in src
    assert checks.fix_names("週間+24.40%（12/11(金)〜12/18(金)の終値の終値）") == "週間+24.40%（12/11(金)〜12/18(金)の終値）"


def test_hip3_stock_perp_numbers_are_labelled_as_futures():
    """12/19 12:15「コインベース（$COIN）の価格が+7.18%で$96.05まで上昇」: Hyperliquidの株式先物の24時間の動きを、
    先物と書かずに出し、株価（金曜の終値+0.78%・$93.60）と読まれる形になった。"""
    from aiedit import checks
    facts = {"f17": {"key": "hl:xyz:COIN:funding_extreme", "kind": "hl", "category": "funding_extreme",
                     "fields": {"coin": "COIN", "venue": "Hyperliquid", "market": "株式先物（HIP-3）", "price": "$96.05",
                                "change_pct": "+7.18%", "funding_annual": "-77.0%", "oi": "約855万ドル"}}}
    bad = "コインベース（$COIN）の価格が{{f17.change_pct}}で{{f17.price}}まで上昇する中、資金調達率は{{f17.funding_annual}}を記録。"
    assert any("先物・Hyperliquidと書いていない" in e for e in checks.check_template(bad, facts))
    good = "Hyperliquidのコインベース（$COIN）の先物が24時間で{{f17.change_pct}}、{{f17.price}}まで上昇。資金調達率は{{f17.funding_annual}}。"
    assert not any("先物・Hyperliquidと書いていない" in e for e in checks.check_template(good, facts))
    via_field = "{{f17.market}}のコインベース（$COIN）が{{f17.change_pct}}。"
    assert not any("先物・Hyperliquidと書いていない" in e for e in checks.check_template(via_field, facts))
    # 資金調達率・建玉だけなら価格と紛れないので問わない
    only_funding = "コインベース（$COIN）の資金調達率は{{f17.funding_annual}}、建玉は{{f17.oi}}。"
    assert not any("先物・Hyperliquidと書いていない" in e for e in checks.check_template(only_funding, facts))


def test_hl_24h_numbers_are_not_the_reaction_to_earnings_before_the_window(monkeypatch):
    """12/19 12:15「マイクロン（$MU）のHIP-3先物はなぜ24時間で+0.24%しか動いていないのか…決算直後なのにまったく動いていない」:
    決算は日本時間12/18 06:05。24時間の期間（12/18 12:21〜）の前で、反応（米国12/18終値 -6.2%）は期間の外。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import checks, store, common
    jst = timezone(timedelta(hours=9))
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 12, 19, 12, 21, tzinfo=jst))
    ev = [{"key": "earnings-mu-2026-12-17", "name": "マイクロン（MU）の決算発表", "at": "2026-12-18T06:05:00+09:00",
           "when": "米国12/17(木)の取引終了後（日本時間12/18(金)の早朝）", "who": "マイクロン（MU）"}]
    real = store.read_json
    monkeypatch.setattr(store, "read_json", lambda name, default=None: ev if name == "events.json" else real(name, default))
    facts = {"f27": {"kind": "hl", "fields": {"coin": "MU", "venue": "Hyperliquid", "market": "株式先物（HIP-3）",
                                             "change_pct": "+0.24%", "oi_change_pct": "+0.0%", "price": "$805.45"}}}
    bad = "マイクロン（$MU）のHIP-3先物はなぜ24時間で{{f27.change_pct}}しか動いていないのか。建玉の24時間変化は{{f27.oi_change_pct}}と、決算直後なのにまったく動いていない。"
    assert checks.earnings_before_24h_window(bad, facts)
    assert any("24時間の数字の期間より前" in e for e in checks.check_template(bad, facts))
    # 決算に触れなければ対象外
    assert not checks.earnings_before_24h_window("マイクロン（$MU）のHIP-3先物は24時間で{{f27.change_pct}}。", facts)
    # 決算が24時間の期間の中なら、24時間の数字で反応を語ってよい
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 12, 18, 12, 0, tzinfo=jst))
    assert not checks.earnings_before_24h_window(bad, facts)


def test_top_lead_has_an_automatic_alternate_when_cooling(monkeypatch, tmp_path):
    """12/19: 主役寄せ（top_lead）が効かなかった後、替えの対策がなく、見張りの🟡が「Claudeの定期点検で別の対策に替える」のまま残った。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import remedies, store
    monkeypatch.setattr(store, "DATA", tmp_path, raising=False)
    saved = {}
    monkeypatch.setattr(store, "read_json", lambda name, default=None: saved.get(name, default))
    monkeypatch.setattr(store, "write_json", lambda name, obj: saved.__setitem__(name, obj))
    monkeypatch.setattr(store, "append_jsonl", lambda name, obj: None)
    monkeypatch.setattr(remedies, "_cooling", lambda key, now: key == "top_lead")
    now = datetime(2026, 12, 19, 12, 30, tzinfo=timezone(timedelta(hours=9)))
    msg = remedies._activate("top_lead", now, "posting")
    assert "別の対策に替えた" in msg and "Claudeの定期点検" not in msg
    assert "topic_mention" in saved["departments/measures.json"]


def test_posting_watch_counts_last_nights_lead_for_big_move(monkeypatch):
    """12/19 12時: SOXL +8.30% を「今日まだ主役にしていない」と🟡にしたが、SOXL は 12/18 23:16 に主役にしていた
    （一番通じる主役は20時間あける決まりで、朝・昼は使えない）。昨夜の主役は数える。"""
    from datetime import datetime
    from aiedit import departments, store
    from aiedit.common import JST
    now = datetime(2026, 12, 19, 12, 5, tzinfo=JST)
    rows = [{"tweet_id": "1", "slot_key": "20261218-2300", "posted_at": "2026-12-18T14:16:00+00:00",
             "posted_at_jst": "2026-12-18 23:16", "text": "今夜の米国株の開場を前に、$SOXLの先物は+7.17%と上昇が一服している。"},
            {"tweet_id": "2", "slot_key": "20261219-0730w", "posted_at": "2026-12-18T22:41:00+00:00",
             "posted_at_jst": "2026-12-19 07:41", "text": "ナスダック100先物（$XYZ100）の建玉、+49.1%増は流石に目立つ。"}]
    monkeypatch.setattr(store, "posts", lambda include_deleted=False: rows)
    monkeypatch.setattr(departments, "_verified_top_moves", lambda now: [("SOXL", 8.30)])
    out = departments.watch_posting(now)
    assert not any("SOXLが" in f[1] for f in out["findings"])
    # 20時間より前の主役なら、今日まだ主役にしていないと知らせる
    rows[0]["posted_at"] = "2026-12-18T02:00:00+00:00"
    out = departments.watch_posting(now)
    assert any("SOXLが+8.30%" in f[1] for f in out["findings"])


def test_weekend_slot_puts_soxl_first_among_top_names():
    """12/19 14時 効果測定 11/14〜 週末: SOXL が主役 9件・中央値216、ナスダック100 5件・89、S&P500 5件・41。
    週末の枠では一番通じる名前の中でも SOXL を先に書く。平日は今までどおり点数の順。"""
    from aiedit import pipeline
    facts = {"s": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}}, "x": {"kind": "hl", "fields": {"coin": "xyz:XYZ100"}}}
    cands = [{"fact_ids": ["x"], "total": 90, "topic_key": "hl:xyz:XYZ100:oi_change"},
             {"fact_ids": ["s"], "total": 80, "topic_key": "hl:xyz:SOXL:funding_extreme"}]
    weekend = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"id": "0730w", "kind": "hl", "days": "weekend"})]
    weekday = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"id": "1000", "kind": "hl"})]
    assert weekend[0] == "SOXL" and weekday[0] == "XYZ100"


def test_semiconductor_3x_futures_wording_is_not_a_stray_number():
    """12/19 20:47 週末の長文: SOXL が書く順番の先頭だったのに、「半導体3倍先物（$SOXL）」「HIP-3市場では半導体3倍先物の取引が続いている」
    の「3」が「データ以外の数字」になり、SOXL の案が2つとも破棄されて TAO が主役になった。"""
    from aiedit import checks
    facts = {"f22": {"fields": {"coin": "xyz:SOXL", "symbol": "SOXL", "change_pct": "+5.35%"}},
             "f5": {"fields": {"coin": "TAO", "symbol": "TAO", "change_pct": "+14.80%"}}}
    a = "半導体3倍先物（${{f22.symbol}}）が{{f22.change_pct}}と堅調な値動きを見せる。"
    b = "週末の$SOXLはなぜ24時間で{{f22.change_pct}}と動いているのか。\n\n週末でもHIP-3市場では半導体3倍先物の取引が続いている。"
    for t in (a, b):
        assert not any("データ以外の数字" in e for e in checks.check_template(t, facts)), t
    # SOXL を扱っていない投稿では通さない
    assert any("データ以外の数字" in e for e in checks.check_template("半導体3倍先物の取引が続く中、$TAOは{{f5.change_pct}}。", facts))


def test_record_word_needs_a_record_not_just_any_breaking_news():
    """12/19 20:46 週末の長文: 関係のない速報（trade[XYZ] の Anthropic 先物の上限引き上げ）を添えたことで、
    「TAOの建玉が+69.6%と記録的に増えている」が記録の材料ありとして通った。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "breaking_news", "key": "news:tradexyz-raises-anthropic-perp-cap",
                    "summary": "trade[XYZ]、Anthropic無期限先物の契約上限を12.5億ドルに引き上げ",
                    "fields": {"headline": "trade[XYZ]、Anthropic無期限先物の契約上限を12.5億ドルに引き上げ"}},
             "f2": {"kind": "hl", "category": "oi_change", "summary": "TAO 建玉24時間変化+69.6%",
                    "fields": {"coin": "TAO", "oi_change_pct": "+69.6%"}},
             "f3": {"kind": "hl", "category": "breaking_news", "summary": "ビットコインが過去最高値を更新",
                    "fields": {"headline": "ビットコインが過去最高値を更新"}}}
    bad = "{{f1.headline}}。TAOの建玉が{{f2.oi_change_pct}}と記録的に増えている。"
    assert any("記録を示す材料がない" in e for e in checks.check_template(bad, facts))
    ok = "{{f3.headline}}。記録的な上げの中で、TAOの建玉は{{f2.oi_change_pct}}。"
    assert not any("記録を示す材料がない" in e for e in checks.check_template(ok, facts))


def test_headline_is_not_put_in_the_numbers_list():
    """12/19 20:46 TAO の長文: 【数字で見る】の1行目に関係のない速報の見出し（Anthropic 先物の上限引き上げ）だけを置いた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "category": "breaking_news", "fields": {"headline": "trade[XYZ]、Anthropic無期限先物の契約上限を12.5億ドルに引き上げ"}},
             "f14": {"kind": "hl", "fields": {"coin": "TAO", "price": "$180.62", "venue": "Hyperliquid"}}}
    bad = "【数字で見る】\n・{{f1.headline}}\n・TAOの価格：{{f14.price}}"
    assert any("数字の欄" in e for e in checks.check_template(bad, facts))
    ok = "「{{f1.headline}}」と報じられた。\n\n【数字で見る】\n・TAOの価格：{{f14.price}}"
    assert not any("数字の欄" in e for e in checks.check_template(ok, facts))


def test_note_promo_text_goes_through_name_fixes():
    """12/19 19:36 noteの紹介「「ビットコインが…7億7800万ドルが流出。」。」: 句点が重なった（紹介文は表記の統一を通っていなかった）。"""
    from pathlib import Path
    from aiedit import checks
    assert checks.fix_names("「米ETFから7億7800万ドルが流出。」。") == "「米ETFから7億7800万ドルが流出」。"
    src = Path(__file__).resolve().parents[1].joinpath("src/aiedit/note_check.py").read_text(encoding="utf-8")
    assert "checks.fix_names(promote_text(meta, url))" in src


def test_other_company_earnings_before_window_not_linked_to_24h_numbers(monkeypatch):
    """12/19 23:29「$SOXLの建玉がなぜ24時間で+156.9%も急増？…マイクロン決算後の需給のねじれが可視化されてるっぽい」:
    マイクロンの決算は 12/18 06:05 で、SOXL の24時間の数字の期間（12/18 23:27〜）より前。主役でない会社の決算も同じ扱い。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import checks, store, common
    jst = timezone(timedelta(hours=9))
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2026, 12, 19, 23, 27, tzinfo=jst))
    ev = [{"key": "earnings-mu-2026-12-17", "name": "マイクロン（MU）の決算発表", "at": "2026-12-18T06:05:00+09:00",
           "when": "米国12/17(木)の取引終了後（日本時間12/18(金)の早朝）", "who": "マイクロン（MU）"}]
    real = store.read_json
    monkeypatch.setattr(store, "read_json", lambda name, default=None: ev if name == "events.json" else real(name, default))
    facts = {"f13": {"kind": "hl", "fields": {"coin": "SOXL", "venue": "Hyperliquid", "oi_change_pct": "+156.9%", "change_pct": "+5.55%"}}}
    bad = "${{f13.symbol}}の建玉がなぜ24時間で{{f13.oi_change_pct}}も急増？\nマイクロン決算後の需給のねじれが可視化されてるっぽい。"
    assert checks.earnings_before_24h_window(bad, facts)
    # 決算に触れなければ対象外・名前の一部（MUX など）では当たらない
    assert not checks.earnings_before_24h_window("${{f13.symbol}}の建玉が24時間で{{f13.oi_change_pct}}。", facts)
    assert not checks.earnings_before_24h_window("MUXの決算の話。${{f13.symbol}}は{{f13.change_pct}}。", facts)


def test_weekday_2300_slot_starts_with_tonights_us_open():
    """12/20 9時 効果測定 11/24〜 平日23時台: 1行目が「今夜の米国株の開場を前に」の投稿 5件・中央値176、そうでない投稿 64。
    平日23時の枠だけ、1行目を今夜の取引開始につなげて始める（週末・米国の休場日・速報は対象外）。"""
    from datetime import datetime, timedelta, timezone
    from aiedit import pipeline
    jst = timezone(timedelta(hours=9))
    mon = datetime(2026, 12, 21, 23, 13, tzinfo=jst)
    bad = "$SOXLが24時間で+8.93%と大きく動いてるな。\n\n建玉は約4,035万ドル。"
    ok = "今夜の米国株の開場を前に、$SOXLの先物は24時間で+8.93%。\n\n建玉は約4,035万ドル。"
    assert pipeline.us_open_lead_errors({"id": "2300"}, "hl:xyz:SOXL:big_move", bad, mon)
    assert not pipeline.us_open_lead_errors({"id": "2300"}, "hl:xyz:SOXL:big_move", ok, mon)
    assert not pipeline.us_open_lead_errors({"id": "2300w"}, "hl:xyz:SOXL:big_move", bad, mon)  # 週末の枠
    assert not pipeline.us_open_lead_errors({"id": "2300"}, "news:abc", bad, mon)  # 速報
    xmas = datetime(2026, 12, 25, 23, 13, tzinfo=jst)
    assert not pipeline.us_open_lead_errors({"id": "2300"}, "hl:xyz:SOXL:big_move", bad, xmas)  # 米国の休場日


def test_weekly_meeting_gets_verified_effective_patterns(monkeypatch, tmp_path):
    """12/20 週次会議が、12/19に「効いた」と自動判定済みの「1行目を読み手の疑問に」を、数字なしで「言い切り型」に替えた
    （11/24以降 言い切りだけの1行目は中央値57、疑問の1行目は101）。会議に効いた型を渡し、反対のことを決めない指示を入れる。"""
    from pathlib import Path
    from aiedit import improve, remedies, store
    monkeypatch.setattr(remedies, "fixed_measures", lambda: {"follow_question": {
        "label": "フォロワーの対策: 1行目を読み手の疑問（なぜ〜？／〜とは？）にして、答えを数字1つで返す",
        "why": "【12/19 自動判定・判定済み】… → 効いた"}})
    real = store.read_text
    monkeypatch.setattr(store, "read_text", lambda name, default="": (
        "- 【12/17 9時〜・仕組み・判定済み 12/20 → 効いた・続ける】動き直した主役は通す\n- 【12/18〜・試み】まだ判定していない\n"
        "- 【12/19 自動判定・判定済み】フォロワーの対策 → 効いた") if name == "experiments.md" else real(name, default))
    got = improve._verified_effective()
    assert any("1行目を読み手の疑問" in g for g in got)
    assert any("動き直した主役" in g for g in got)
    assert not any("まだ判定していない" in g for g in got)
    assert sum("自動判定" in g and "フォロワーの対策" in g and g.startswith("【") for g in got) == 0  # 固定した対策と重複させない
    root = Path(__file__).resolve().parents[1]
    for name in ("improve_weekly.md", "improve_monthly.md"):
        assert "verified_effective" in (root / "prompts" / name).read_text(encoding="utf-8")
    assert "verified_effective" in Path(improve.__file__).read_text(encoding="utf-8").split("def materials")[1].split("def _verified")[0]


def test_current_value_is_not_the_level_to_recover():
    """12/20 21:03 夜の長文「① ETHの建玉減少が止まり約11.7億ドルの水準を再び回復するか」: 約11.7億ドルは今の建玉（もう届いている）。"""
    from aiedit import checks
    facts = {"f2": {"kind": "hl", "fields": {"coin": "ETH", "symbol": "ETH", "oi": "約11.7億ドル", "oi_change_pct": "-4.5%",
                                              "asof": "日本時間12/20(日) 20:59時点"}},
             "f6": {"kind": "stock", "fields": {"symbol": "QQQ", "price": "$510", "change_pct": "+1.2%", "asof": "米国11/7終値"}}}
    msg = "回復するか"
    bad = "【次に見るポイント】\n① ETHの建玉減少が止まり{{f2.oi}}の水準を再び回復するか\n② 次も見る"
    assert any(msg in e for e in checks.check_template(bad, facts))
    assert any(msg in e for e in checks.check_template("次は{{f2.oi}}の回復を見ればいい。", facts))
    # 過去の値動きの説明（戻りを見せた・まで値を戻した）は対象外
    assert not any(msg in e for e in checks.check_template("$QQQは{{f6.change_pct}}（{{f6.price}}）と力強い戻りを見せた。", facts))
    assert not any(msg in e for e in checks.check_template("$QQQは{{f6.price}}まで値を戻した（{{f6.change_pct}}）。", facts))
    # 減少が止まるかを見る書き方はよい
    assert not any(msg in e for e in checks.check_template("① ETHの建玉（{{f2.oi_change_pct}}）の減少が止まるか", facts))


def test_same_department_measures_do_not_overlap(isolated):
    """12/20 18:27: follow_push（cooldown 明け）が、同じ指摘の follow_question（12/18 16:27〜12/21 16:27）の実行中に重ねて始まった。
    重ねるとどちらが効いたか判定できないので、同じ部署の替えの対策が実行中なら始めない。別の部署の対策（top_lead）は妨げない。"""
    from datetime import datetime, timedelta
    from aiedit import remedies
    from aiedit.common import JST
    since = datetime(2026, 12, 18, 16, 27, tzinfo=JST)
    remedies._activate("follow_question", since, "growth")
    now = datetime(2026, 12, 20, 18, 27, tzinfo=JST)
    msg = remedies._activate("follow_push", now, "growth")
    assert "follow_push" not in remedies.measures(now) and "重ねず" in msg and "12/21" in msg
    # 別の部署の対策は始まる
    remedies._activate("top_lead", now, "posting")
    assert "top_lead" in remedies.measures(now)
    # 実行中の対策が終われば始められる
    later = datetime(2026, 12, 21, 16, 30, tzinfo=JST)
    remedies._activate("follow_push", later, "growth")
    assert "follow_push" in remedies.measures(later)


def test_calm_only_first_line_is_rejected():
    """12/21 9時: 1行目が「落ち着いている・膠着」だけの投稿は中央値58（12/10 $SP500 51・12/13 $NVDA 57・$SOXL 70・12/20 $XYZ100 59）。
    動いた数字・極端な数字との対比や、5%以上の動きを並べた1行目は対象外。速報も対象外。"""
    from aiedit import pipeline
    bad = ["ナスダック100先物（$XYZ100）の資金調達率、年率+5.5%の平常値のまま微動だにしてないな。\n次",
           "マイクロン（$MU）の先物、23:08時点で建玉変化が-1.0%と膠着してるのはなぜ？\n価格は-1.47%",
           "$SOXLの先物騰落率が+1.07%と、週末の動きはかなり落ち着いてきたな。"]
    for t in bad:
        assert pipeline.calm_lead_errors("hl:xyz:SOXL:funding_extreme", t), t
    ok = ["$MUの先物、資金調達率が年率-122.4%までショートに偏ってるのはなぜ？\n建玉変化は-1.0%と膠着",
          "S&P500現物が横ばいで持ちこたえる裏で、なぜHIP-3の先物市場には先回りしたヘッジ売りが先行しているのか。",
          "$SOXLは+8.93%なのに建玉は横ばい。",
          "$SOXLはなぜ24時間で+7.95%？"]
    for t in ok:
        assert not pipeline.calm_lead_errors("hl:xyz:SOXL:big_move", t), t
    assert not pipeline.calm_lead_errors("news:x", bad[0])
    import inspect
    assert "calm_lead_errors(topic_key, text)" in inspect.getsource(pipeline)


def test_weekend_morning_slot_is_long():
    """12/21 14時: 長文の枠は中央値84〜182、短文の枠は51〜86（週末朝0730w 57）。週末の朝も長文にする（長文が全部破棄されたら短文で書き直す）。"""
    from aiedit import pipeline
    slots = {s["id"]: s for s in pipeline.settings()["slots"]}
    # 12/25〜 土曜（0730w）と日曜（0730s・『週末も動く米国株』）に分けた。どちらも長文
    assert slots["0730w"].get("format") == "long" and slots["0730w"]["days"] == "sat"
    assert slots["0730s"].get("format") == "long" and slots["0730s"]["days"] == "sun"
    assert slots["0730"].get("format") == "long"


def test_failed_measure_is_not_restarted_when_its_alternate_is_fixed(isolated):
    """12/21 18:06: ride_topic（12/12 効かなかった）が休み明けに再開し、効いたと固定した topic_mention
    （主役は一番通じる名前のまま）と指示が食い違った。16:47 には2回効かなかった follow_push も再開。
    効いた型が固定されている指摘では、前に効かなかった対策は使わず、まだ試していない替え（event_night）があればそれにする。"""
    from datetime import datetime, timedelta
    from aiedit import remedies
    from aiedit.common import JST
    now = datetime(2026, 12, 21, 18, 6, tzinfo=JST)
    old = (now - timedelta(days=9)).isoformat()
    store.write_json("departments/measure_judgments.json", {
        "ride_topic@a": {"at": old, "verdict": "効かなかった", "key": "ride_topic"},
        "top_lead@a": {"at": old, "verdict": "効かなかった", "key": "top_lead"},
        "follow_push@a": {"at": old, "verdict": "効かなかった", "key": "follow_push"},
        "topic_mention@a": {"at": old, "verdict": "効いた", "key": "topic_mention"},
        "follow_question@a": {"at": old, "verdict": "効いた", "key": "follow_question"}})
    store.write_json("departments/fixed_measures.json", {
        "topic_mention": {"label": remedies.MEASURES["topic_mention"][1]},
        "follow_question": {"label": remedies.MEASURES["follow_question"][1]}})
    msg = remedies._activate("ride_topic", now, "topic")
    act = remedies.measures(now)
    assert "ride_topic" not in act and "top_lead" not in act and "固定" in msg
    msg = remedies._activate("follow_push", now, "growth")
    act = remedies.measures(now)
    assert "follow_push" not in act and "event_night" in act and "まだ試していない" in msg
    # 一度も効かなかったことがない対策は今までどおり始まる
    remedies._activate("event_night", now, "events")
    assert "event_night" in remedies.measures(now)


def test_market_mood_claim_needs_news_material():
    """12/21 21:18 夜の長文「メモリセクターへの強気な見方が広がる中で」: 見方の材料はなく、数字は SKHX の先物だけ。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"coin": "SKHX", "symbol": "SKHX", "change_pct": "+1.52%", "funding_annual": "-124.3%",
                                              "asof": "日本時間12/21(月) 21:13時点"}},
             "f9": {"kind": "hl", "category": "breaking_news", "key": "news:x", "fields": {"headline": "日銀、政策金利を引き上げ"}}}
    msg = "見方を示す材料"
    bad = "SKハイニックスの先物は{{f1.change_pct}}。メモリセクターへの強気な見方が広がる中で、資金調達率は年率{{f1.funding_annual}}。"
    assert any(msg in e for e in checks.check_template(bad, facts))
    assert any(msg in e for e in checks.check_template("SKHXは{{f1.change_pct}}。市場全体の警戒感が高まっている。", facts))
    # 報道の見出しに見方（警戒・懸念など）が書かれているときはよい。見出しに見方がなければ書けない（1/1〜）
    ok = "「{{f9.headline}}」。市場全体の警戒感が高まっている。SKHXは{{f1.change_pct}}。"
    assert any(msg in e for e in checks.check_template(ok, facts))
    facts["f9"]["fields"]["headline"] = "日銀が利上げ、市場に警戒感"
    assert not any(msg in e for e in checks.check_template(ok, facts))


def test_new_listing_party_market_has_no_24h_numbers(monkeypatch):
    """12/21 22:35 速報「新市場NUはなぜ24時間で-5.55%？…出来高は約93ドル、建玉は約21ドル」: 上場は約40分前で「24時間で」は誤り。
    取引がほとんどない（24時間出来高1万ドル未満）当事者の市場は、騰落率・出来高・建玉を材料に入れない（価格だけ）。"""
    from aiedit import checks, collect_hyperliquid as ch
    monkeypatch.setattr(checks, "news_parties", lambda facts: ({"NU", "ORCL"}, set()))
    mk = lambda coin, vol: {"coin": f"xyz:{coin}", "dex": "xyz", "mark": 12.89, "change_pct": -5.55, "oi_usd": 21.0, "vol_usd": vol,
                            "funding_annual_pct": 5.5, "name": coin}
    monkeypatch.setattr(ch, "fetch_markets", lambda: [mk("NU", 93.0), mk("ORCL", 5_000_000.0)])
    monkeypatch.setattr(ch, "display_name", lambda m: m["name"])
    monkeypatch.setattr(ch, "_market_label", lambda m: "株式先物（HIP-3）")
    monkeypatch.setattr(ch, "_trade_url", lambda m: "https://app.hyperliquid.xyz/trade")
    out = {f["fields"]["symbol"]: f for f in ch.party_facts([{"headline": "Hyperliquid、新市場「xyz:NU」の無期限先物を上場"}], set())}
    assert "change_pct" not in out["NU"]["fields"] and "volume" not in out["NU"]["fields"] and "oi" not in out["NU"]["fields"]
    assert out["NU"]["fields"]["price"] and "24時間の変化ではない" in out["NU"]["summary"] and out["NU"]["refresh"] is None
    assert out["ORCL"]["fields"]["change_pct"] == "-5.55%"


def test_stock_move_is_not_money_flow_and_motive_is_not_proof():
    """12/22 08:00 朝の長文「コインベース（COIN）の+3.37%という上昇は、暗号資産市場への資金還流を示唆している」
    「現物の買い戻しを「一時的」と見た新規のショートが積み上がっている証拠だ」: 株価は資金の行き先を示さず、数字は考えを示さない。"""
    from aiedit import checks
    facts = {"f20": {"kind": "stock", "fields": {"symbol": "COIN", "change_pct": "+3.37%", "asof": "米国12/21終値"}},
             "f38": {"kind": "hl", "fields": {"coin": "XYZ100", "symbol": "XYZ100", "funding_annual": "年率-14.9%",
                                               "oi_change_pct": "+24.9%", "asof": "日本時間12/22(火) 07:58時点"}}}
    flow, motive = "資金の流れ（還流・流入）の根拠", "数字の「証拠」として断定"
    bad = "コインベース（{{f20.symbol}}）の{{f20.change_pct}}という上昇は、暗号資産市場への資金還流を示唆している。"
    assert any(flow in e for e in checks.check_template(bad, facts))
    # 建玉の変化で書く資金の流れは、この確認の対象外
    ok = "{{f38.symbol}}の建玉は24時間で{{f38.oi_change_pct}}と、資金が流れ込んでいる。{{f20.symbol}}は{{f20.change_pct}}。"
    assert not any(flow in e for e in checks.check_template(ok, facts))
    bad2 = "資金調達率は{{f38.funding_annual}}。これは現物の買い戻しを「一時的」と見た新規のショートが積み上がっている証拠だ。"
    assert any(motive in e for e in checks.check_template(bad2, facts))
    ok2 = "資金調達率は{{f38.funding_annual}}、建玉は24時間で{{f38.oi_change_pct}}。新しい売りが増えているのかもしれない。"
    assert not any(motive in e for e in checks.check_template(ok2, facts))


def test_funding_only_angle_is_no_longer_ranked_down():
    """12/22 9時〜試みた「資金調達率の極端さだけの切り口を後ろにする」は、12/29 判定で効かなかったので外した
    （12/22〜28 のプロフィールのクリック率 0.06%・前の週 0.12%）。点数の高い順に戻る。"""
    from aiedit import pipeline
    facts = {"s": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}}, "x": {"kind": "hl", "fields": {"coin": "xyz:XYZ100"}},
             "k": {"kind": "hl", "fields": {"coin": "xyz:SKHX"}}}
    cands = [{"fact_ids": ["s"], "total": 90, "topic_key": "hl:xyz:SOXL:funding_extreme"},
             {"fact_ids": ["x"], "total": 80, "topic_key": "hl:xyz:XYZ100:oi_change"},
             {"fact_ids": ["k"], "total": 95, "topic_key": "hl:xyz:SKHX:oi_change"}]
    order = [c["topic_key"] for c in pipeline.rank_candidates(cands, facts, {"kind": "hl"})]
    assert order.index("hl:xyz:SOXL:funding_extreme") < order.index("hl:xyz:XYZ100:oi_change")
    # 一番通じる主役の資金調達率は、馴染みの薄い銘柄の建玉の変化より前のまま
    assert order.index("hl:xyz:SOXL:funding_extreme") < order.index("hl:xyz:SKHX:oi_change")


def test_listing_news_does_not_repeat_headline_or_claim_trend():
    """12/22 11:50 速報「株式先物（HIP-3）にテンセント（$TENCENT）が追加されたな。／Hyperliquid、テンセント（TENCENT）の無期限先物を上場。
    ／…オンチェーンで扱える株式Perpがどんどん増えていく」: 見出しと同じことを2回書き、数の材料のない傾向で締めた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "news", "category": "breaking_news", "key": "news:hyperliquid-lists-tencent-perp",
                    "fields": {"headline": "Hyperliquid、テンセント（xyz:TENCENT）の無期限先物を上場", "status": "確定"}},
             "f25": {"kind": "hl", "category": "news_party", "fields": {"coin": "TENCENT", "market": "株式先物（HIP-3）",
                                                                       "price": "$44.90", "asof_short": "11:49時点"}}}
    rep, trend = "見出しと同じこと", "銘柄の数の材料はない"
    bad = ("{{f25.market}}にテンセント（${{f25.coin}}）が追加されたな。\n{{f1.headline}}。\n"
           "{{f25.asof_short}}の基準価格は{{f25.price}}。\nオンチェーンで扱える株式Perpがどんどん増えていく。")
    errs = checks.check_template(bad, facts)
    # 見出しの繰り返しは破棄しない（熱い速報が出なくなる。12/22 イビデンは18案すべて破棄）。書き手への指示で防ぐ
    assert not any(rep in e for e in errs) and any(trend in e for e in errs)
    assert "見出し（{{fN.headline}}）を1回だけ書く" in open("prompts/writer.md", encoding="utf-8").read()
    ok = "{{f1.headline}}。\n中国のネット大手の株価に、24時間いつでも賭けられる先物。\n{{f25.asof_short}}の価格は{{f25.price}}。"
    errs = checks.check_template(ok, facts)
    assert not any(rep in e for e in errs) and not any(trend in e for e in errs)
    # 12/22 13:58 イビデン: 価格を伝える文の飾りに「追加された」を使うのはよい（述語が上場・追加の文だけを止める）
    facts["f1"]["fields"]["headline"] = "Hyperliquid、新市場「xyz:IBIDEN」の無期限先物を上場"
    facts["f25"]["fields"]["coin"] = "IBIDEN"
    ok2 = "{{f1.headline}}\n\n日本株関連の{{f25.market}}として追加されたイビデン（${{f25.coin}}）の価格は{{f25.asof_short}}で{{f25.price}}となっている。"
    assert not any(rep in e for e in checks.check_template(ok2, facts))
    assert any(trend in e for e in checks.check_template("{{f1.headline}}\n個別株の無期限先物の追加ペースが早いな。", facts))
    # 12/22 14:13 見出しを差し込みでなく文字のまま書いた案は「使っている」。文字のままでも繰り返しは止める
    head = "【速報】Hyperliquid、新市場「xyz:IBIDEN」の無期限先物を上場。"
    lit_ok = head + "\n\n{{f25.market}}として追加されたイビデン（${{f25.coin}}）の価格は{{f25.price}}（{{f25.asof_short}}）。"
    assert not checks.news_fact_missing(lit_ok, facts) and not any(rep in e for e in checks.check_template(lit_ok, facts))
    assert checks.news_fact_missing("イビデンの先物の価格は{{f25.price}}。", facts)
    # 上場でない見出し（ハッキングなど）は対象外
    facts["f1"]["fields"]["headline"] = "取引所Xで約50億円の流出"
    assert not any(rep in e or trend in e for e in checks.check_template("{{f1.headline}}。\n流出が続々と増えている。", facts))


def test_own_trading_intent_is_banned():
    """12/22 14:25 イビデンの上場の速報「出来高がついてきた時の歪みを狙っていきたい」: 自分の売買の意思を書いた（管理者の取引を作り上げない・売買を勧めない）。"""
    from aiedit import checks
    for t in ("出来高がついてきた時の歪みを狙っていきたい。", "ここはロングしたいところ。", "押し目で仕込みたい。"):
        assert any("禁止表現" in e for e in checks.check_text(t, "news:x"))
    assert not any("禁止表現" in e for e in checks.check_text("出来高がついてきたら、資金調達率の偏りがどう動くかを見たい。", "news:x"))


def test_listing_news_first_line_is_not_another_symbols_move():
    """12/22 16:50 アドバンテストの上場の速報「エヌビディア（$NVDA）が16:49時点で-6.20%。…その裏で「Hyperliquid、アドバンテスト…を上場」」:
    1行目が別の銘柄の値動きで、ニュースが3行目に埋もれた（上場の速報で別の銘柄の数字を並べた投稿は中央値38、上場した銘柄だけは94.5）。"""
    from aiedit import checks
    facts = {"f1": {"kind": "news", "category": "breaking_news", "key": "news:hyperliquid-lists-advantest-perp",
                    "fields": {"headline": "Hyperliquid、アドバンテスト（xyz:ADVANTEST）の無期限先物を上場"}},
             "f2": {"kind": "hl", "category": "news_party", "fields": {"coin": "ADVANTEST", "price": "$71.20", "asof_short": "16:49時点"}},
             "f18": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "NVDA", "symbol": "NVDA", "change_pct": "-6.20%",
                                                                      "asof_short": "16:49時点"}}}
    msg = "上場した銘柄ではない銘柄の数字"
    bad = "${{f18.symbol}}が{{f18.asof_short}}で{{f18.change_pct}}。\nその裏で「{{f1.headline}}」が確認された。"
    assert any(msg in e for e in checks.check_template(bad, facts))
    ok = "{{f1.headline}}。\n{{f2.asof_short}}の価格は{{f2.price}}。同じ時間、エヌビディアの先物は{{f18.change_pct}}。"
    assert not any(msg in e for e in checks.check_template(ok, facts))
    # 見出しにある銘柄（レバレッジ型ETFの元の銘柄など）の数字はよい
    facts["f1"]["fields"]["headline"] = "Hyperliquid、NVDA の2倍ETF（NVDL）の無期限先物を追加"
    assert not any(msg in e for e in checks.check_template("${{f18.symbol}}は{{f18.change_pct}}。\n{{f1.headline}}。", facts))


def test_mrbeast_principles_are_built_in(monkeypatch):
    """12/22 管理者が共有した MrBeast「すべてをバズらせる方法」から取り入れた仕組み（文章は真似しない）:
    ①図の右上に1行目の主役の数字を一番大きく（最初の映像）②同ジャンルは「ふだんより伸びた外れ値」の順
    ③自分の投稿の外れ値（30日の中央値の2倍以上）を分析に渡す ④直近の切り口を編集長に渡す（紫の牛）⑤指示書の構成。"""
    from aiedit import charts, sources, learn, pipeline, store
    fact = {"id": "f2", "fields": {"coin": "SOXL", "funding_annual": "-380.0%", "oi_change_pct": "+12.4%"}}
    assert charts.chart_focus({"template": "${{f2.symbol}}の資金調達率が{{f2.funding_annual}}なのはなぜ？\n…"}, fact) == "funding_annual"
    assert charts.chart_focus({"template": "${{f2.symbol}}の建玉が24時間で{{f2.oi_change_pct}}\n…"}, fact) == "oi_change_pct"
    assert charts.chart_focus({"template": "${{f2.symbol}}が{{f2.change_pct}}\n資金調達率は{{f2.funding_annual}}"}, fact) is None
    # 大きなアカウントの普通の投稿より、小さなアカウントのふだんより伸びた投稿を先に
    big = {"author_followers": 500_000, "likes": 300, "reposts": 10, "bookmarks": 10}
    small = {"author_followers": 3_000, "likes": 120, "reposts": 20, "bookmarks": 30}
    assert sources.outlier_ratio(small) > sources.outlier_ratio(big)
    assert sources.outlier_ratio({"author_followers": 10, "likes": 3}) == 0.0
    # 自分の投稿の外れ値
    from aiedit.common import JST, now_utc
    today = now_utc().astimezone(JST).strftime("%Y-%m-%d")
    rows = [{"text": f"投稿{i}\n本文", "impressions": v, "format": "short", "hour": 10, "posted_at_jst": f"{today} 10:00",
             "topic_key": "hl:xyz:SOXL:oi_change", "profile_clicks": 0} for i, v in enumerate([80, 90, 100, 85, 95, 400])]
    o = learn.outliers(rows)
    assert [r["impressions"] for r in o["outliers"]] == [400] and o["outliers"][0]["first_line"] == "投稿5"
    # 直近の切り口
    posts = [{"posted_at_jst": "2026-12-22 08:00", "topic_key": "hl:xyz:XYZ100:funding_extreme", "text": "1行目A\n2"},
             {"posted_at_jst": "2026-12-22 10:40", "topic_key": "news:x", "text": "1行目B"},
             {"posted_at_jst": "2026-12-22 11:00", "topic_key": "hl:BTC:big_move", "text": "消した", "deleted": "2026-12-22"}]
    monkeypatch.setattr(store, "posts", lambda *a, **k: posts)
    lines = pipeline.recent_angle_lines()
    assert lines.splitlines()[0].endswith("速報｜1行目B") and "funding_extreme｜1行目A" in lines and "消した" not in lines
    # 指示書
    read = lambda p: open(p, encoding="utf-8").read()
    # 長文の「途中で予想を外す数字」「小→大の並べ方」は 12/29 判定で外した（長文の中央値 142→133）。答えを先に見せるのは残す
    assert "2〜3行目までに必ず見せる" in read("prompts/writer_long.md") and "予想を外す数字" not in read("prompts/writer_long.md")
    assert "予想を外す数字" in read("prompts/note_article.md") and "一番大きな差を見せて終える" in read("prompts/note_article.md")
    assert "見たことのない切り口" in read("prompts/editor.md") and "outlier" in read("prompts/trends.md")
    assert "outliers_30d" in read("prompts/learn.md") and "紫の牛" in read("config/buzz_patterns.md")


def test_watch_points_and_long_post_listing_material_are_not_rejected():
    """12/22 20:30 の長文が2回の起動で全案破棄され、枠が出なかった。誤検知だった2つ:
    ①【次に見るポイント】の「② 建玉が急減するタイミング」「減少に転じるか」を、起きた変化（建玉が減った・急減）と判定した。
    「建玉は減っていない」（プラスと合っている）も「減った」と判定した。
    ②長文の材料に最近の上場の速報が入っているだけで、1行目（長文の主役）を「上場の速報の1行目に別の銘柄」と判定した。"""
    from aiedit import checks
    facts = {"f47": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "SP500", "oi": "約3億ドル", "oi_change_pct": "+4.1%",
                                                                       "change_pct": "-0.40%"}},
             "f40": {"kind": "news", "category": "breaking_news",
                     "fields": {"headline": "Hyperliquid、新市場AMECの無期限先物を上場", "source": "x", "time": "16:08"}}}
    long_ = ("S&P500の先物はなぜ建玉が{{f47.oi}}まで積み上がっているのか？\n建玉は24時間で{{f47.oi_change_pct}}。\n"
             "価格は{{f47.change_pct}}なのに、建玉は減っていない。\n【次に見るポイント】\n① 「{{f40.headline}}」の後の出来高\n"
             "② 建玉{{f47.oi}}が急減するタイミング\n③ 建玉が減少に転じるかどうか")
    errs = checks.check_template(long_, facts)
    assert not any("減った" in e or "急増・急減" in e or "上場の速報の1行目" in e for e in errs), errs
    # 起きた変化として書けば、今までどおり止める
    assert any("減った" in e for e in checks.check_template("建玉は24時間で{{f47.oi_change_pct}}と減った。", facts))
    assert any("急増・急減" in e for e in checks.check_template("建玉が{{f47.oi_change_pct}}と急減した。", facts))


def test_same_non_price_angle_waits_even_if_price_moved_again_and_obvious_proof_is_rejected():
    """12/22 10:40 と 23:01 に TSM の「建玉が24時間で+33.7%→+30.8%」を2回出した。価格が+0.49%→-5.02%と動き直したので
    「動き直した主役」の例外で同じ話題の間隔（24時間）を飛ばしたが、切り口は価格ではなく建玉の変化で、中身はほとんど同じだった。
    例外は値動きの切り口（big_move・hip3_top）だけ。あわせて「明らかに売りが先行してる証拠」の断定を止める。"""
    from aiedit import checks
    checks.MOVED_AGAIN_SYMS.clear()
    checks.MOVED_AGAIN_SYMS.add("TSM")
    try:
        assert checks.moved_again_topic("hl:xyz:TSM:big_move") and checks.moved_again_topic("hl:xyz:TSM:hip3_top")
        assert not checks.moved_again_topic("hl:xyz:TSM:oi_change")
        assert not checks.moved_again_topic("hl:xyz:TSM:funding_extreme")
    finally:
        checks.MOVED_AGAIN_SYMS.clear()
    facts = {"f19": {"kind": "hl", "fields": {"coin": "TSM", "change_pct": "-5.02%", "oi": "約1,611万ドル", "oi_change_pct": "+30.8%"}}}
    bad = "価格が{{f19.change_pct}}と沈む中で建玉が{{f19.oi}}まで膨らむのは、明らかに売りが先行してる証拠だな。建玉は24時間で{{f19.oi_change_pct}}。"
    assert any("明らかに" in e for e in checks.check_template(bad, facts))
    ok = "価格が{{f19.change_pct}}と沈む中で、建玉は24時間で{{f19.oi_change_pct}}増えて{{f19.oi}}。新しい売りが入ったとも読める。"
    assert not any("明らかに" in e for e in checks.check_template(ok, facts))


def test_overview_compares_hip3_oi_with_btc_and_eth(monkeypatch):
    """12/22 23:26「株式・金・原油の建玉合計がBTCとETHの合算を超える」の報道（1社だけで裏取りできず）。報道の数字は使えないので、
    自分のデータで株式・商品（HIP-3）の建玉とBTC・ETHの建玉の合計を比べられるようにする。"""
    from aiedit import collect_hyperliquid as ch
    mk = lambda coin, dex, oi: {"coin": coin, "dex": dex, "mark": 1.0, "change_pct": 0.1, "oi_usd": oi, "vol_usd": 1e8,  # noqa: E731
                                "funding_annual_pct": 5.0}
    monkeypatch.setattr(ch, "fetch_markets", lambda: [mk("BTC", "", 3e9), mk("ETH", "", 1.5e9), mk("xyz:NVDA", "xyz", 3e9),
                                                     mk("xyz:GOLD", "xyz", 2e9), mk("HYPE", "", 1e9)])
    ov = next(f for f in ch.collect() if f["key"] == "hl:market:overview")
    assert ov["fields"]["hip3_vs_btc_eth"] == "上回っている" and ov["fields"]["btc_eth_oi"] == "約45.0億ドル"
    assert ov["fields"]["hip3_oi_share"] == "47.6%" and "上回っている" in ov["summary"]


def test_late_2300_rerun_does_not_say_before_us_open(monkeypatch):
    """12/23 00:20 23時の枠の出し直しで「今夜の米国株の取引を前に、$SOXSの先物は…」と書いた（開場は23:30）。
    「取引を前に」は「開場を前に」の形ではないのでチェックを通り、23時の枠は1行目を開場前の言い方で始めるよう求めていた。"""
    from datetime import datetime, timezone
    from aiedit import checks, pipeline, common
    after_open = datetime(2026, 12, 22, 15, 20, tzinfo=timezone.utc)   # 日本時間 12/23 00:20（ニューヨーク 10:20）
    before_open = datetime(2026, 12, 22, 14, 5, tzinfo=timezone.utc)   # 日本時間 23:05（ニューヨーク 9:05）
    monkeypatch.setattr(common, "now_utc", lambda: after_open)
    text = "今夜の米国株の取引を前に、$SOXSの先物はなぜ24時間で+13.10%まで急騰しているのか？"
    assert any("オープン前" in e for e in checks.check_text(text, "hl:xyz:SOXS:big_move", "short"))
    slot = {"id": "2300"}
    plain = "$SOXSの先物はなぜ24時間で+13.10%まで急騰しているのか？"
    assert pipeline.us_open_lead_errors(slot, "hl:xyz:SOXS:big_move", plain, now=after_open) == []
    assert pipeline.us_open_lead_errors(slot, "hl:xyz:SOXS:big_move", plain, now=before_open)
    monkeypatch.setattr(common, "now_utc", lambda: before_open)
    assert not any("オープン前" in e for e in checks.check_text(text, "hl:xyz:SOXS:big_move", "short"))


def test_cause_not_in_materials_is_rejected():
    """12/23 07:57「AI関連のセンチメント悪化や中東情勢の緊迫化を背景に、米国市場では半導体株への売りが広がっている」:
    中東の話は材料にもニュースの見出しにもなかった（実際の原因は半導体の輸出規制法案とエヌビディアの格下げ）。削除した。"""
    from aiedit import checks
    facts = {"f1": {"kind": "stock", "fields": {"symbol": "AMD", "change_pct": "-5.80%"}}}
    bad = "AI関連のセンチメント悪化や中東情勢の緊迫化を背景に、半導体株への売りが広がっている。AMDは{{f1.change_pct}}。"
    assert any("材料にない出来事" in e for e in checks.check_template(bad, facts))
    # 材料のニュースにある出来事なら原因に書いてよい
    facts["f2"] = {"kind": "news", "category": "breaking_news",
                   "fields": {"headline": "米議会、半導体の輸出規制法案を可決", "what": "下院が輸出規制法案を可決した。"}}
    ok = "{{f2.headline}}。輸出規制を受けて、AMDは{{f1.change_pct}}。"
    assert not any("材料にない出来事" in e for e in checks.check_template(ok, facts))
    # 原因の言い方でなければ対象外（予定の説明など）
    assert not any("材料にない出来事" in e for e in checks.check_template("AMDは{{f1.change_pct}}。FRBの発表はまだ先。", {"f1": facts["f1"]}))


def test_single_hl_listing_is_not_breaking_news():
    """12/23 9時 効果測定: 上場の速報12件の中央値52（ほかの速報86・ふだんの投稿89）。1銘柄の上場は速報で出さない。
    複数の市場・別の大手の参入・重要度5は出す。"""
    from aiedit import news_watch as nw
    one = {"headline": "Hyperliquid、新市場AMECの無期限先物を上場", "summary_ja": "HIP-3にAMECの市場が追加された。", "importance": 4}
    assert nw.single_hl_listing(one)
    assert nw.single_hl_listing({**one, "headline": "trade[XYZ]、テンセント（TENCENT）の無期限先物を追加"})
    assert not nw.single_hl_listing({**one, "importance": 5})
    assert not nw.single_hl_listing({**one, "headline": "trade[XYZ]、STXとCOHRの無期限先物を上場"})
    assert not nw.single_hl_listing({**one, "headline": "Hyperliquid、株式の無期限先物を7銘柄追加"})
    assert not nw.single_hl_listing({"headline": "Coinbase、株式の無期限先物を7銘柄上場", "summary_ja": "", "importance": 4})
    assert not nw.single_hl_listing({"headline": "Hyperliquidがハッキング被害", "summary_ja": "", "importance": 4})


def test_same_symbol_same_field_with_two_values_is_rejected():
    """12/23 07:44 のnote記事: BTCの24時間の上昇率を前半+6.69%・後半+7.53%と、取った時刻の違う2つの材料から書いた。"""
    from aiedit import checks
    facts = {"f3": {"kind": "hl", "fields": {"coin": "BTC", "change_pct": "+6.69%"}},
             "f9": {"kind": "hl", "fields": {"coin": "BTC", "change_pct": "+7.53%", "price": "$48,493"}},
             "f4": {"kind": "stock", "fields": {"symbol": "NVDA", "change_pct": "-4.60%"}},
             "f5": {"kind": "hl", "fields": {"coin": "xyz:NVDA", "change_pct": "-6.20%"}}}
    bad = "BTCは{{f3.change_pct}}の上昇。\n後半: BTCは{{f9.price}}まで戻し、24時間で{{f9.change_pct}}。"
    assert any("別々の材料の違う値" in e for e in checks.check_template(bad, facts))
    # 同じ材料を2回、または現物（終値）と先物の別の銘柄はよい
    assert not any("別々の材料の違う値" in e for e in checks.check_template("BTCは{{f9.change_pct}}。\nもう一度{{f9.change_pct}}。", facts))
    assert not any("別々の材料の違う値" in e for e in checks.check_template("NVDAの終値は{{f4.change_pct}}、先物は{{f5.change_pct}}。", facts))


def test_us_session_wrap_is_not_breaking_news():
    """12/23 09:51「フィラデルフィア半導体指数が4.57%急落」・11:13「米株下落、エヌビディア4.6%安」: 米国市場が06:00に閉まった後の
    まとめの記事を2回速報にした。取引時間外の値動きのまとめは速報にしない。出来事（格下げ・可決・決算）が主語なら出す。"""
    from datetime import datetime, timezone
    from aiedit import news_watch as nw
    closed = datetime(2026, 12, 23, 0, 47, tzinfo=timezone.utc)    # 日本時間 09:47・ニューヨーク 19:47
    session = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)   # ニューヨーク 11:00（取引中）
    sox = {"headline": "フィラデルフィア半導体指数が4.57%急落、米国の輸出規制強化を受け"}
    assert nw.us_session_wrap(sox, closed)
    assert nw.us_session_wrap({"headline": "米株下落、エヌビディア4.6%安 半導体規制と原油高が市場を直撃"}, closed)
    assert not nw.us_session_wrap(sox, session)
    assert not nw.us_session_wrap({"headline": "S&P、エヌビディアを格下げ AA-に"}, closed)
    assert not nw.us_session_wrap({"headline": "ビットコインが4万4000ドルを下回る"}, closed)
    assert not nw.us_session_wrap({"headline": "米下院、半導体輸出規制法案を可決 エヌビディア3%安"}, closed)
    # 11/7 の一番伸びた速報（866）は Hyperliquid が主語の記録の話
    assert not nw.us_session_wrap({"headline": "Hyperliquid、米株急落時に優先手数料の記録を更新"}, closed)


def test_moved_again_compares_with_latest_post_of_same_symbol(isolated, monkeypatch):
    """12/23 12:51: 10:30 に SOXL -11.73% を出したのに、前日 12:54 の同じ key（-5.89%）と比べて「動き直した」とし、
    -13.43% で同じ話題をもう一度出した。比べるのは同じ銘柄の一番新しい投稿の値。"""
    from aiedit import pipeline
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-23T04:00:00+00:00")
    old = {"id": "f1", "key": "hl:xyz:SOXL:hip3_top", "kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "-5.89%"}}
    new = {"id": "f1", "key": "hl:xyz:SOXL:big_move", "kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "-11.73%"}}
    for i, (at, f) in enumerate([("2026-12-22T03:54:00+00:00", old), ("2026-12-23T01:30:00+00:00", new)]):
        store.save_draft({"id": f"d{i}", "template": "${{f1.coin}}は{{f1.change_pct}}", "facts": [f]})
        store.record_post({"tweet_id": str(i), "draft_id": f"d{i}", "posted_at": at, "text": "x", "topic_key": f["key"]})
    used = pipeline.recent_used_moves(30)
    now_fact = {"key": "hl:xyz:SOXL:hip3_top", "kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "-13.43%"}}
    assert not pipeline.moved_again(now_fact, used)          # 10:30 の -11.73% から 1.7 ポイント
    assert pipeline.moved_again({**now_fact, "fields": {"coin": "xyz:SOXL", "change_pct": "-17.50%"}}, used)


def test_note_check_keeps_body_after_an_early_horizontal_rule():
    """12/23 17:30 公開の記事: 冒頭の「この記事でわかること」の後の区切り線より後ろを原稿から外し、
    本文の数字（-4.68% など）を「原稿にない数字」と誤って管理者に知らせた。外すのは最後の区切り線の後（末尾の案内）だけ。"""
    from aiedit import note_check
    gen = {"md": "# 【急落の裏側】SOXL\n\nこの記事でわかること\n- 建玉の急減\n\n---\n\n## いま何が\nSOXXは-4.68%、NVDAは$134.93。\n\n---\n\n免責",
           "images": [], "created_at": "2026-12-23T07:44:00+09:00", "title": "【急落の裏側】SOXL"}
    text = "この記事でわかること\n建玉の急減\nいま何が\nSOXXは-4.68%、NVDAは$134.93。\n免責\n売買を勧めるものではありません"
    issues = note_check.review("【急落の裏側】SOXL", text, 0, None, gen)
    assert not any("原稿にない数字" in i for i in issues), issues
    # 本当に原稿にない数字は引き続き知らせる
    issues = note_check.review("【急落の裏側】SOXL", text.replace("-4.68%", "-9.99%"), 0, None, gen)
    assert any("-9.99" in i for i in issues)


def test_same_name_same_move_is_same_event():
    """12/23 21:07「米議会が技術輸出規制法案を可決、エヌビディア4.6%安」を、11:13 に出した「米株下落、エヌビディア4.6%安」と別の話題として速報にした。"""
    from aiedit import news_watch as nw
    assert nw.same_event("米議会が技術輸出規制法案を可決、エヌビディア4.6%安 半導体株が下落",
                         "米株下落、エヌビディア4.6%安 半導体規制と原油高が市場を直撃")
    assert nw.same_event("フィラデルフィア半導体指数が4.57%急落", "米国の輸出規制で半導体指数が4.57%下落")
    assert not nw.same_event("エヌビディア4.6%安", "エヌビディア3.1%高")
    assert not nw.same_event("エヌビディア4.6%安", "AMDが4.6%安")


def test_funding_payer_direction_is_checked():
    """12/23 21:05 NVDA 年率+14.9% に「ショート側が手数料を受け取るどころか、依然としてロング側がコストを支払っている」（プラスならショートは受け取る側）。"""
    from aiedit import checks
    facts = {"f1": {"fields": {"coin": "xyz:NVDA", "funding_annual": "+14.9%"}, "raw": {"funding_annual_pct": 14.9}}}
    bad = "資金調達率は年率{{f1.funding_annual}}。ショート側が手数料を受け取るどころか、依然としてロング側がコストを支払っている。"
    assert checks.funding_payer_errors(bad, facts)
    assert checks.funding_payer_errors("年率{{f1.funding_annual}}で、ショートが手数料を払っている。", facts)
    ok = "年率{{f1.funding_annual}}。ショートが払う側に回るどころか、ロングがコストを払い続けている。"
    assert not checks.funding_payer_errors(ok, facts)
    assert not checks.funding_payer_errors("年率{{f1.funding_annual}}。マイナスに転じればショートが払う側に回る。", facts)
    neg = {"f1": {"fields": {"coin": "xyz:SOXL"}, "raw": {"funding_annual_pct": -286.1}}}
    assert checks.funding_payer_errors("年率{{f1.funding_annual}}。ロングが高いコストを払っている。", neg)
    assert not checks.funding_payer_errors("年率{{f1.funding_annual}}。ショートがロングに払っている。", neg)


def test_spot_value_in_futures_clause_is_rejected():
    """12/23 21:21「先物市場では安値{{f6.low}}からの切り返しが確認できる」: f6 は米国12/22の現物の安値（先物の安値の材料はない）。"""
    from aiedit import checks
    facts = {"f6": {"kind": "stock", "fields": {"symbol": "NVDA", "low": "$133.89", "price": "$134.93", "asof": "米国12/22終値"}},
             "f43": {"kind": "hl", "fields": {"coin": "xyz:NVDA", "price": "$135.30", "change_pct": "+0.80%"}}}
    bad = "今夜の重要イベントを前に先物市場では安値{{f6.low}}からの切り返しが確認できる。"
    assert any("「先物」と書いた句に米国株" in e for e in checks.check_template(bad, facts))
    ok = ("{{f6.asof}}の安値{{f6.low}}から、先物価格は{{f43.price}}まで値を戻している。\n"
          "③ {{f43.coin}}先物の価格{{f43.price}}が終値{{f6.price}}を上回り続けられるか")
    assert not any("「先物」と書いた句に米国株" in e for e in checks.check_template(ok, facts))


def test_unverified_story_sources_accumulate_across_runs():
    """12/23 22:37 米11月のPCE: 見張りが毎回その回の新しい記事（1社ずつ）だけで数え、裏取りがそろわなかった。前の回の報道と合わせて数える。"""
    from aiedit import news_watch as nw
    prev = {"at": "2026-12-23T13:37:00+00:00", "notified": True, "sources": ["Bloomberg.com", "Investing.com Canada"]}
    s = {"story_key": "us-pce-2026-11", "headline": "米11月のコアPCE", "sources": ["CNBC"]}
    assert not nw._verified(s)
    nw.accumulate_sources(s, prev)
    assert nw._verified(s) and set(s["sources"]) == {"Bloomberg.com", "Investing.com Canada", "CNBC"}
    # 投稿済み・投稿待ちの話題には足さない（続報の判定は今回の報道で）
    s2 = {"sources": ["CNBC"]}
    nw.accumulate_sources(s2, {**prev, "posted_or_queued": True})
    assert s2["sources"] == ["CNBC"]


def test_year_end_gap_in_events_is_not_flagged(isolated):
    """12/24 0時: 12/23 のPCEの次は 1/8 の雇用統計まで16日あき、予定表は正しいのに「今後10日に1件もない」と🟡になった。"""
    from datetime import datetime, timezone
    from aiedit import departments
    store.write_json("events.json", [{"key": "us-jobs-2026-12", "name": "米国の12月の雇用統計の発表", "at": "2027-01-08T22:30:00+09:00"}])
    r = departments.watch_events(datetime(2026, 12, 23, 15, 10, tzinfo=timezone.utc))
    assert not any("大きな予定" in str(x) and "登録されていない" in str(x) for x in r.get("findings", r))
    store.write_json("events.json", [{"key": "us-jobs-2027-01", "name": "米国の1月の雇用統計の発表", "at": "2027-02-05T22:30:00+09:00"}])
    r = departments.watch_events(datetime(2026, 12, 23, 15, 10, tzinfo=timezone.utc))
    assert any("登録されていない" in str(x) for x in r.get("findings", r))


def test_news_headline_does_not_cause_24h_move():
    """12/24 00:16「「米11月のコアPCE物価指数…」を受けて価格は+5.58%」: SOXL の24時間の騰落率を、1時間45分前の発表の結果のように書いた。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "key": "news:us-pce-2026-11", "fields": {"headline": "米11月のコアPCE"}},
             "f23": {"kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "+5.58%", "oi_change_pct": "-34.9%"}}}
    bad = "$SOXLの建玉が{{f23.oi_change_pct}}。\n「{{f1.headline}}」を受けて価格は{{f23.change_pct}}だけど、整理された。"
    assert any("速報の出来事を受けて値動き" in e for e in checks.check_template(bad, facts))
    ok = "「{{f1.headline}}」。\nSOXLの先物は24時間で{{f23.change_pct}}、建玉は{{f23.oi_change_pct}}。"
    assert not any("速報の出来事を受けて値動き" in e for e in checks.check_template(ok, facts))


def test_flat_followers_raise_red_for_claude(isolated):
    """12/24 管理者の指摘: 2か月でフォロワー+7人に自分で気づかなかった。14日で+5人未満なら🔴（Claudeが型を変える）。"""
    from datetime import datetime, timezone
    from aiedit import departments
    rows = [{"date": f"2026-12-{d:02d}", "followers": 1230 + (d % 3)} for d in range(1, 25)]
    for r in rows:
        store.append_jsonl("followers.jsonl", r)
    now = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
    t = departments.follower_trend(now)
    assert t["followers"] == 1230 and t["d14"] is not None
    r = departments.watch_growth(now)
    assert any(lv == "red" and fix == "claude" and "14日で" in txt for lv, txt, fix in r["findings"])
    # 14日で+5人以上なら出ない
    store.write_text("followers.jsonl", "") if hasattr(store, "write_text") else (store.DATA_DIR / "followers.jsonl").write_text("")
    for d in range(1, 25):
        store.append_jsonl("followers.jsonl", {"date": f"2026-12-{d:02d}", "followers": 1200 + d})
    r = departments.watch_growth(now)
    assert not any("14日で" in txt for lv, txt, fix in r["findings"])


def test_series_labels_pass_number_check():
    """12/24〜 朝『けさの数字』・昼『1分でわかる』の決まった見出し。見出しの「1」をデータ以外の数字として破棄しない。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "-13.43%", "funding_annual": "-286.1%"},
                    "raw": {"funding_annual_pct": -286.1}}}
    for t in ("【1分でわかる】$SOXLの先物の資金調達率は年率{{f1.funding_annual}}。\nつまり、売りが混み合っている。",
              "【けさの数字】$SOXLは{{f1.change_pct}}。"):
        assert not any("データ以外の数字" in e for e in checks.check_template(t, facts))


def test_weak_lead_is_rejected():
    """12/24〜試み: 1行目の主役は誰でも知っている名前に（名前なし56.5・Hyperliquid 48 に対し SOXL 147.5・BTC 127.5）。"""
    from aiedit import checks
    assert checks.weak_lead_errors("$ONDOはなぜ24時間で-15.88%も急落しているのか？\n…", "hl:ONDO:oi_change")
    assert not checks.weak_lead_errors("$SOXLの先物は24時間で-13.43%。\n…", "hl:xyz:SOXL:big_move")
    # 見出しだけの1行目は次の行で見る（朝の「けさの数字」）・速報とnoteの案内は対象外
    assert not checks.weak_lead_errors("【けさの数字】ナスダック100（$QQQ）の終値は+1.21%。", "stock:QQQ:big_move")
    # 1/1 14時〜: 見出しだけの1行目は通さない（名前と数字まで1行目に）
    assert checks.weak_lead_errors("【けさの数字】\nナスダック100（$QQQ）の終値は+1.21%。", "stock:QQQ:big_move")
    assert not checks.weak_lead_errors("【1分でわかる】ビットコインの資金調達率は年率+10.9%。", "hl:BTC:funding")
    assert not checks.weak_lead_errors("「Hyperliquidに新しい市場」と報じられてるな。", "news:x")


def test_reader_choice_must_not_be_trade():
    """12/24〜 夜の長文の最後の2択。売買・値動きの予想を選ばせない。"""
    from aiedit import checks
    ok = "【あなたはどっち？】\nA 資金調達率の偏りを重く見る\nB 建玉の減り方を重く見る"
    bad = "【あなたはどっち？】\nA 押し目買い\nB 様子見"
    bad2 = "【あなたはどっち？】\nA まだ上がる\nB もう下がる"
    assert not checks.reader_choice_errors(ok)
    assert checks.reader_choice_errors(bad) and checks.reader_choice_errors(bad2)
    # 12/24 20:55 に通ってしまった実例（行動を選ばせている）
    real = "【あなたはどっち？】\nA 先物需給がフラットな今のうちに先回りで仕込む\nB 建玉が増えてトレンドが確定するまで静観する"
    assert checks.reader_choice_errors(real)
    # 見方の形でない選択肢（行動の言葉がなくても）は通さない
    assert checks.reader_choice_errors("A 今夜は動く\nB 今夜は動かない")


def test_weekend_ranking_label_passes_number_check():
    """12/24〜 週末昼の定番『週末の先物ランキング』。見出しと🥇🥈🥉の並びがチェックで破棄されない。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "-6.10%"}, "raw": {}},
             "f2": {"kind": "hl", "fields": {"coin": "xyz:XYZ100", "change_pct": "-1.20%"}, "raw": {}}}
    t = ("【週末の先物ランキング】$SOXLの先物は24時間で{{f1.change_pct}}。\n\n"
         "🥇 SOXL（株式先物）：{{f1.change_pct}}\n🥈 ナスダック100（株式先物）：{{f2.change_pct}}")
    assert checks.check_template(t, facts) == []


def test_24h_change_is_not_called_since_open():
    """12/24 23:43「開場して価格は+0.98%と上がってる」: 先物の24時間の騰落率を開場後の動きとして書いた。"""
    from aiedit import checks
    facts = {"f22": {"kind": "hl", "fields": {"coin": "xyz:SP500", "change_pct": "+0.98%", "funding_annual": "-11.4%"}, "raw": {}}}
    bad = "今夜の米国株、$SP500の資金調達率が年率{{f22.funding_annual}}。\\n開場して価格は{{f22.change_pct}}と上がってるのに、売り手が払ってる。"
    ok = "今夜の米国株、$SP500の資金調達率が年率{{f22.funding_annual}}。\\n先物の価格は24時間で{{f22.change_pct}}と上がってるのに、売り手が払ってる。"
    assert any("開場" in e for e in checks.check_template(bad, facts))
    assert not any("開場" in e for e in checks.check_template(ok, facts))


def test_us_holiday_does_not_say_market_opens_tonight(monkeypatch):
    """12/25 は米国の休場日。23時台の枠が「今夜の米国株」と開場を前提に書かない。"""
    from datetime import datetime, timezone
    from aiedit import checks, common
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 25, 13, 30, tzinfo=timezone.utc))
    errs = checks.check_text("今夜の米国株、S&P500の先物は24時間で+0.5%。開場前に買いが入ってる。", "hl:xyz:SP500:hip3_top")
    assert any("休場日" in e for e in errs)
    # 12/25 10:25 に抜けた実例
    errs = checks.check_text("ナスダック100先物が+0.62%。\n先物を見れば今夜の開場に向けた市場の雰囲気が一目で掴める。", "hl:xyz:XYZ100:hip3_top")
    assert any("休場日" in e for e in errs)
    ok = checks.check_text("今日の米国市場はクリスマスで休場。S&P500の先物は24時間で+0.5%と動いてる。", "hl:xyz:SP500:hip3_top")
    assert not any("休場日" in e for e in ok)
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 23, 13, 30, tzinfo=timezone.utc))
    assert not any("休場日" in e for e in checks.check_text("今夜の米国株、S&P500の先物は24時間で+0.5%。", "hl:xyz:SP500:hip3_top"))
    # 日本の昼（ニューヨークは前の日の夜）でも、今夜の米国市場が休場なら同じ（12/25 10:25 はニューヨークの日付で見て通っていた）
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 25, 1, 25, tzinfo=timezone.utc))
    errs = checks.check_text("ナスダック100先物が+0.62%。\n先物を見れば今夜の開場に向けた市場の雰囲気が一目で掴める。", "hl:xyz:XYZ100:hip3_top")
    assert any("休場日" in e for e in errs)
    # 同じ時刻に「今日の米国市場は休場」は正しいので通す（12/25 朝に3件破棄されていた）
    assert not any("休場ではない" in e for e in checks.check_text("今日の米国市場はクリスマスで休場。S&P500の先物は+0.5%。", "hl:xyz:SP500:hip3_top"))
    # ふつうの平日の昼に「米国は休場」は誤り
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc))
    assert any("休場ではない" in e for e in checks.check_text("米国は休場中。S&P500の先物は+0.5%。", "hl:xyz:SP500:hip3_top"))


def test_contrast_question_allowed_only_within_same_window():
    """12/25〜 同じ24時間の材料どうしの対比の問いは使ってよい（反応が一番多い型）。前提に数字がない・終値と先物を混ぜた対比は止める。"""
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"coin": "xyz:SOXL", "change_pct": "+5.12%", "oi_change_pct": "-10.4%"}, "raw": {}},
             "f2": {"kind": "stock", "fields": {"symbol": "NVDA", "change_pct": "+4.36%", "asof": "米国12/23終値"}, "raw": {}},
             "f3": {"kind": "hl", "fields": {"coin": "BTC", "change_pct": "-2.10%"}, "raw": {}}}
    def contrast(t):
        return [e for e in checks.check_template(t, facts) if "対比の問い" in e]
    assert not contrast("$SOXLの価格は24時間で{{f1.change_pct}}なのに、なぜ建玉は{{f1.oi_change_pct}}と減ってるのか？\n続き")
    assert not contrast("ビットコインが24時間で{{f3.change_pct}}の中で、なぜ$SOXLの建玉は{{f1.oi_change_pct}}？\n続き")
    assert contrast("半導体株が急落する中で、なぜ$SOXLの建玉は{{f1.oi_change_pct}}なのか？\n続き")
    assert contrast("$NVDAは現物で{{f2.change_pct}}上げたのに、なぜ先物の建玉は{{f1.oi_change_pct}}？\n続き")


def test_measure_verdict_uses_click_rate(monkeypatch):
    """12/25: 判定を表示だけで決めない。表示が伸びてもクリック率が大きく落ちたら「効いた」にしない・クリック率が大きく上がれば効いた。"""
    from aiedit import remedies
    from datetime import datetime, timedelta, timezone
    calls = []
    def fake_stats(days):
        calls.append(days)
        return fake_stats.vals[len(calls) - 1]
    def run(during, before):
        calls.clear(); fake_stats.vals = [during, before]
        monkeypatch.setattr(remedies, "_period_stats", fake_stats)
        start = datetime(2026, 12, 10, 3, tzinfo=timezone.utc)
        monkeypatch.setattr(remedies.store, "read_jsonl", lambda name: [{"key": "top_lead", "at": start.isoformat(), "until": (start + timedelta(days=2)).isoformat()}] if "measures_log" in name else [])
        monkeypatch.setattr(remedies.store, "read_json", lambda name, d=None: {} if d is None else d)
        written = {}
        monkeypatch.setattr(remedies.store, "write_json", lambda name, v: written.setdefault(name, v))
        monkeypatch.setattr(remedies.store, "read_text", lambda name, d="": "")
        monkeypatch.setattr(remedies.store, "write_text", lambda name, v: None)
        monkeypatch.setattr(remedies, "followed_share", lambda *a: (0, 0))
        return remedies.judge_measures(start + timedelta(days=5))[0]
    # 表示 +20% でもクリック率が半分 → 効いたにしない
    out = run({"avg": 600, "n_days": 2, "rate": 0.10, "clk": 1, "fol": 0}, {"avg": 500, "n_days": 7, "rate": 0.20, "clk": 7, "fol": 0})
    assert "→ 効いた" not in out
    # 表示は同じでもクリック率が1.5倍（3回以上） → 効いた
    out = run({"avg": 500, "n_days": 2, "rate": 0.30, "clk": 4, "fol": 0}, {"avg": 500, "n_days": 7, "rate": 0.20, "clk": 7, "fol": 0})
    assert "→ 効いた" in out


def test_long_post_needs_first_person_view():
    """12/25〜 長文には中の人の見方の1文（個人的には〜）。売買を入れた見方は破棄。速報・note は対象外。"""
    from aiedit import checks
    body = "SOXLの先物は24時間で+5%。建玉は-10%。"
    assert checks.first_person_errors(body, "hl:xyz:SOXL:big_move", "long")
    assert not checks.first_person_errors(body + "個人的には、建玉の減り方が気になる。", "hl:xyz:SOXL:big_move", "long")
    assert checks.first_person_errors(body + "個人的には、ここで買いを仕込みたい。", "hl:xyz:SOXL:big_move", "long")
    assert not checks.first_person_errors(body + "個人的には、買い手が払う手数料の重さが気になる。", "hl:xyz:SOXL:big_move", "long")
    assert not checks.first_person_errors(body, "hl:xyz:SOXL:big_move", "short")
    assert not checks.first_person_errors(body, "news:x", "long")
    assert not checks.first_person_errors("【けさの数字】\n" + body, "hl:xyz:SOXL:big_move", "long")


def test_lead_question_must_be_answered_with_same_name():
    """12/25 12:20「S&P500先物はどう動いてる？SOXL先物は-2.21%」: 問いの主役に、別の銘柄で答えた。"""
    from aiedit import checks
    bad = "S&P500先物はどう動いてる？SOXL先物は-2.21%と反落してるな。\n\n投資信託の基準価額は米国市場の終値で決まる。"
    assert checks.unanswered_lead_question_errors(bad)
    assert not checks.unanswered_lead_question_errors("S&P500先物はどう動いてる？ HIP-3のSP500は+0.4%。\n続き")
    assert not checks.unanswered_lead_question_errors("$NVDAはなぜ今週-8%？\n建玉が減っている。")


def test_series_tagline_only_in_series_post():
    """12/25 12:20 10時の出し直しが、けさの数字の締め「毎朝このスタイルで〜」をまねた。"""
    from aiedit import checks
    assert checks.series_tagline_errors("SOXL先物は-2.21%。\n毎朝このスタイルで前夜の米国市場を整理している。")
    assert not checks.series_tagline_errors("【けさの数字】\nS&P500 +0.3%\n毎朝この形で前夜の米国株をまとめてる")


def test_lead_symbols_slot_puts_index_first():
    """12/25〜 平日10時（lead_symbols: SP500・XYZ100）は、編集長の候補になくても指数の先物を主役にする。"""
    from aiedit import pipeline
    facts = {"f1": {"kind": "hl", "key": "hl:xyz:SOXL:hip3_top", "fields": {"coin": "xyz:SOXL"}, "raw": {"change_pct": -2.21}},
             "f2": {"kind": "hl", "key": "hl:xyz:SP500:hip3_top", "fields": {"coin": "xyz:SP500"}, "raw": {"change_pct": 0.31}}}
    slot = {"id": "1000", "kind": "hl", "lead_symbols": ["SP500", "XYZ100"]}
    cands = [{"fact_ids": ["f1"], "topic_key": "hl:xyz:SOXL:hip3_top", "total": 80}]
    cands = pipeline.add_lead_symbol_candidates(cands, facts, slot, 60)
    ranked = pipeline.rank_candidates(cands, facts, slot)
    assert pipeline._cand_symbol(ranked[0], facts).upper() == "SP500"


def test_other_symbol_number_must_be_named():
    """12/25 12:31 1分でわかる: 主役のコインベースの上昇と、名前を伏せた ANT（上場前の先物）の資金調達率をつなげた。"""
    from aiedit import checks
    facts = {"f20": {"kind": "stock", "fields": {"symbol": "COIN", "change_pct": "+3.55%"}},
             "f37": {"kind": "hl", "fields": {"coin": "xyz:ANT", "funding_annual": "-66.4%", "price": "$156.49"}}}
    bad = ("【1分でわかる】コインベース（${{f20.symbol}}）は前日比{{f20.change_pct}}。\n"
           "一部の株式先物で資金調達率が年率{{f37.funding_annual}}と沈み込んでいる。現物株の上昇に伴い、売り手が耐え切れるか。\n"
           "・ANT（株式先物）：{{f37.price}}")
    assert checks.unnamed_other_symbol_errors(bad, facts)
    ok = ("【1分でわかる】コインベース（${{f20.symbol}}）は前日比{{f20.change_pct}}。\n"
          "別の話題では、アンソロピック（ANT）の上場前の先物で資金調達率が年率{{f37.funding_annual}}。")
    assert not checks.unnamed_other_symbol_errors(ok, facts)


def test_writer_is_told_tonight_us_market_is_closed():
    """12/25 10:25 執筆AIが休場を知らずに「今夜の開場」と書いた。日本の昼（ニューヨークは前日の夜）でも休場を伝える。"""
    from datetime import datetime, timezone
    from aiedit import pipeline
    assert "クリスマスで米国市場は休場" in pipeline.us_market_note(datetime(2026, 12, 25, 1, 25, tzinfo=timezone.utc))
    assert "元日" in pipeline.us_market_note(datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc))
    assert pipeline.us_market_note(datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)) == ""


def test_short_hl_post_names_which_side_is_crowded():
    """12/25 14時〜 Hyperliquidの短文は、ロングとショートのどちらに傾いているかを一言（言い換えつき）。10時・速報は対象外。"""
    from aiedit import pipeline
    slot = {"id": "2300", "kind": "hl"}
    assert pipeline.crowd_side_errors(slot, "hl:xyz:SOXL:oi_change", "🇺🇸SOXLの先物は24時間で+5%。建玉も増えてる。", "short")
    ok = "🇺🇸SOXLの先物は24時間で+5%。資金調達率はマイナスで、ショート（下がると見る人）が手数料を払ってる。"
    assert not pipeline.crowd_side_errors(slot, "hl:xyz:SOXL:oi_change", ok, "short")
    assert not pipeline.crowd_side_errors({"id": "1000", "kind": "hl"}, "hl:xyz:SP500:hip3_top", "S&P500先物が+0.3%。", "short")
    assert not pipeline.crowd_side_errors(slot, "hl:xyz:SOXL:oi_change", "長文", "long")


def test_streak_facts_from_recorded_closes(monkeypatch):
    """12/25 18時〜 記録の切り口: 記録した終値から「◯日続伸」「◯/◯以来の高い終値」を作る。抜けた取引日がある銘柄は出さない。"""
    from datetime import date, timedelta
    from aiedit import collect_stocks, checks
    days, d = [], date(2026, 11, 2)
    while len(days) < 15:
        if d.weekday() < 5 and f"{d:%m-%d}" not in checks.US_HOLIDAYS:
            days.append(d.isoformat())
        d += timedelta(days=1)
    vals = [100, 120, 110, 105, 104, 103, 102, 101, 100, 99, 98, 100, 105, 110, 121]  # 最後が 11/3 の120を超えた・4日続伸
    gap = dict(zip(days, vals)); gap.pop(days[5])
    monkeypatch.setattr(collect_stocks.store, "read_json", lambda name, d=None: {"AAA": dict(zip(days, vals)), "BBB": gap})
    out = {f["fields"]["symbol"]: f["fields"] for f in collect_stocks.streak_facts()}
    assert out["AAA"]["streak"] == "4日続伸"
    assert out["AAA"]["range_note"] == "11/2以降で最も高い終値"
    assert "BBB" not in out


def test_streak_word_needs_streak_material():
    from aiedit import checks
    facts = {"f1": {"kind": "stock", "fields": {"symbol": "AMZN", "change_pct": "+0.5%", "streak": "6日続伸"}}}
    assert any("続伸" in e for e in checks.check_template("アマゾン（${{f1.symbol}}）は{{f1.change_pct}}で続伸。", facts))
    assert not any("日数の材料" in e for e in checks.check_template("アマゾン（${{f1.symbol}}）は{{f1.streak}}。", facts))
    # 「◯/◯以来の高い終値」は過去最高ではない
    facts["f1"].update({"category": "streak", "summary": "【記録】AMZN 6日続伸・10/28以降で最も高い終値"})
    assert any("過去最高" in e for e in checks.check_template("アマゾン（${{f1.symbol}}）は過去最高の{{f1.streak}}。", facts))


def test_chart_title_uses_plain_name():
    """12/25 21時〜 図の見出しは「xyz:SP500」ではなく誰でも分かる名前。"""
    from aiedit import charts
    assert charts.display_name("xyz:SP500") == "S&P500"
    assert charts.display_name("xyz:NVDA") == "エヌビディア（NVDA）"
    assert charts.display_name("BTC") == "ビットコイン"
    assert charts.display_name("xyz:ZZZZ") == "ZZZZ"


def test_weekly_slot_gets_streak_facts(monkeypatch):
    """12/26〜 週の振り返り（1000w）にも記録の材料（streak）を入れる。"""
    from aiedit import pipeline, collect_stocks, collect_hyperliquid
    monkeypatch.setattr(collect_hyperliquid, "collect", lambda: [])
    monkeypatch.setattr(collect_hyperliquid, "week_changes", lambda: [])
    monkeypatch.setattr(collect_stocks, "week_change_facts", lambda: [])
    monkeypatch.setattr(collect_stocks, "streak_facts", lambda: [{"key": "stock:AMZN:streak", "kind": "stock", "category": "streak", "fields": {"symbol": "AMZN"}}])
    monkeypatch.setattr(pipeline, "news_facts", lambda **k: [])
    facts = pipeline.collect("hl", weekly=True)
    assert any(f.get("category") == "streak" for f in facts)
    assert not any(f.get("category") == "streak" for f in pipeline.collect("hl", weekly=False))


def test_weekend_night_three_numbers_format_passes_checks():
    """12/26〜 週末23時の『週明けに見る3つの数字』: 見出しの数字は許可・1行目（見出しの次）に強い名前・長文のチェックを通る形。"""
    from aiedit import checks, pipeline
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "2300s")
    assert slot.get("format") == "long" and slot.get("days") == "sun"
    text = ("【週明けに見る3つの数字】\n"
            "① SOXLの先物は24時間で+5.12%。半導体の週明けの入り方の目安になる\n"
            "② S&P500の先物は資金調達率が年率+21.5%。ロング（上がると見る人）が払う側\n"
            "③ エヌビディアの先物の建玉は24時間で-8.3%。ポジションが抜けている\n\n"
            "【ひとこと】\n" + "週末も先物は動き続けていて、休み明けの米国市場の前に数字の向きがそろうかが分かりやすい。" * 5
            + "個人的には、SOXLの建玉が戻るかどうかが気になる。")
    errs = checks.check_text(text, "hl:xyz:SOXL:hip3_top", "long")
    assert not any("データ以外の数字" in e or "1行目の主役" in e or "中の人" in e for e in errs), errs


def test_note_promo_strips_bullets_and_lists_headings(isolated, monkeypatch):
    """12/23 19:46 紹介の1行目が「- 米国市場で…」（Markdownの記号）。12/26〜 記事の見出しを①②③で並べる。"""
    from aiedit import note_check, store
    d = store.DATA_DIR / "note_articles/20261223-0744"
    d.mkdir(parents=True)
    (d / "article.md").write_text(
        "# 【急落の裏側】SOXLが-10.04%\n\n- 米国市場で半導体株全般が下落し、先物でもSOXLが-10.04%下落した\n\n"
        "## いま市場で何が起きているのか\n本文。\n## SOXLの建玉が急減するとはどういう意味？\n本文。\n"
        "## 数字で見る半導体の歪み（図解）\n本文。\n## 次に見ておきたいポイント\n本文。\n", encoding="utf-8")
    text = note_check.promote_text({"id": "20261223-0744", "title": "【急落の裏側】SOXLが-10.04%"}, "記事はプロフィールのリンク（note）から読めます。")
    assert not text.startswith("-") and "\n- " not in text
    assert "①いま市場で何が起きているのか" in text and "②SOXLの建玉が急減するとはどういう意味？" in text and "③数字で見る半導体の歪み" in text


def test_oi_change_number_needs_label():
    """12/26 note のタイトル「COIN先物が+151.0%の歪み」: 建玉の24時間変化が値動きに読めた。"""
    from aiedit import checks
    assert checks.unlabeled_oi_change_errors("盗難ニュースでCOIN先物が{{f3.oi_change_pct}}の歪み")
    assert not checks.unlabeled_oi_change_errors("COIN先物の建玉が24時間で{{f3.oi_change_pct}}")
    assert not checks.unlabeled_oi_change_errors("建玉{{f22.hip3_oi}}（24時間で{{f22.hip3_oi_change_pct}}）")
    assert not checks.unlabeled_oi_change_errors("24時間で{{f20.oi_change_pct}}も積み上がってる")


def test_close_before_news_is_not_a_reaction():
    """12/26 note: 12/25夜のコインベースの盗難を、12/24の終値+3.55%が「悪材料を跳ね返す」と書いた（時間の順番が逆）。"""
    from aiedit import checks
    news = {"f9": {"key": "news:coinbase", "category": "news", "first_reported_at": "2026-12-25T12:43:33Z",
                   "fields": {"who": "Coinbase", "headline": "コインベース、プラットフォームの不具合で法人資金が盗難被害に"}}}
    bad = "コインベース（COIN）は前日比+3.55%（米国12/24終値）と、悪材料を跳ね返すような動きを見せています。"
    assert checks.close_before_news_errors(bad, news)
    ok = "コインベース（COIN）は、ニュースが出る前の取引日（米国12/24終値）に前日比+3.55%でした。"
    assert not checks.close_before_news_errors(ok, news)
    older = {"f9": {**news["f9"], "first_reported_at": "2026-12-24T15:00:00Z"}}
    assert not checks.close_before_news_errors(bad, older)  # ニュースが終値より前なら反応として書いてよい
    other = "エヌビディアは前日比+0.72%（米国12/24終値）と、発表を受けて上げた。"
    assert not checks.close_before_news_errors(other, news)  # 別の話題（ニュースの主役の名前がない）


def test_note_article_goes_through_name_fixes():
    """12/26 note「エーエムディー（AMD）」「建玉（未決済の注文）」: noteの記事は表記の統一を通っていなかった。"""
    import inspect
    from aiedit import checks, note_article
    assert checks.fix_names("エーエムディー（AMD）は前日比") == "AMDは前日比"
    assert checks.fix_names("AMD（エーエムディー）") == "AMD"
    assert checks.fix_names("建玉（未決済の注文）は") == "建玉（まだ決済されていないポジション）は"
    src = inspect.getsource(note_article.write)
    assert "checks.fix_names(checks.render(title_t" in src and "checks.close_before_news_errors(body" in src


def test_weekend_night_long_leads_with_recent_news_symbol(isolated):
    """12/26 9時〜試み: 週末の夜の長文は、直近36時間に速報で出した出来事の銘柄（コインベースの盗難 → COIN）の先物を主役にする。"""
    from datetime import datetime, timezone
    from aiedit import pipeline, store
    store.write_json("news_facts.json", [
        {"key": "news:coinbase", "status": "posted", "first_reported_at": "2026-12-25T12:43:33Z",
         "fields": {"headline": "コインベース、プラットフォームの不具合で法人資金が盗難被害に", "who": "Coinbase"}},
        {"key": "news:old", "status": "posted", "first_reported_at": "2026-12-23T01:27:33Z",
         "fields": {"headline": "米国株、エヌビディア4.6%安", "who": "NVIDIA"}},
        {"key": "news:del", "status": "deleted", "first_reported_at": "2026-12-25T13:00:00Z",
         "fields": {"headline": "テスラが急落", "who": "Tesla"}},
    ])
    now = datetime(2026, 12, 26, 11, 47, tzinfo=timezone.utc)
    assert pipeline.news_lead_symbols(now) == ["COIN"]
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "2030w")
    assert slot.get("news_lead") is True
    import inspect
    assert 'slot = {**slot, "lead_symbols": nl}' in inspect.getsource(pipeline)


def test_news_follow_symbol_not_blocked_by_its_own_news_post():
    """12/26 夜の長文で COIN を主役にしたいが、12/25 22:14 の速報（$COIN）から30時間の間隔に入っていた。
    速報だけで出した銘柄は、速報の銘柄の先物を主役にする枠（news_lead）では続けて使ってよい。"""
    from aiedit.common import now_utc
    at = now_utc() - timedelta(hours=22)
    store.record_post({"tweet_id": "9", "slot_key": "20261225-news2211", "posted_at": at.isoformat(),
                       "posted_at_jst": "2026-12-25 22:14", "text": "【速報】$COIN コインベースで盗難", "topic_key": "news:coinbase"})
    text = "コインベース（$COIN）の先物は、資金調達率が年率+113.5%まで上がってる。"
    try:
        checks.NEWS_FOLLOW_SYMS.clear()
        assert any("主役の銘柄" in e for e in checks.check_text(text, "hl:xyz:COIN:funding_extreme"))
        checks.NEWS_FOLLOW_SYMS.update({"COIN"})
        assert not any("主役の銘柄" in e for e in checks.check_text(text, "hl:xyz:COIN:funding_extreme"))
        # 速報でない投稿で出していれば、続けて使わない
        store.record_post({"tweet_id": "10", "slot_key": "20261226-1215w", "posted_at": (at + timedelta(hours=14)).isoformat(),
                           "posted_at_jst": "2026-12-26 12:14", "text": "$COIN の先物の建玉", "topic_key": "hl:xyz:COIN:oi_change"})
        assert any("主役の銘柄" in e for e in checks.check_text(text, "hl:xyz:COIN:funding_extreme"))
    finally:
        checks.NEWS_FOLLOW_SYMS.clear()


def test_missed_slot_fix_names_the_slot(isolated, monkeypatch):
    """12/26 1000w: 見張りの出し直しが枠を書かずに起動し、今の時刻の枠（1215w）を起動。1000w は「生成済み」で飛ばされた。"""
    from datetime import datetime, timezone
    from aiedit import health, remedies
    now = datetime(2026, 12, 26, 2, 40, tzinfo=timezone.utc)
    monkeypatch.setattr(health, "missed_slots", lambda n=None: [{"slot": "1000w", "key": "20261226-1000w", "generated": True, "within_grace": True}])
    assert remedies.missed_slot_payload(now) == {"slot": "1000w", "force": True}
    sent = []
    monkeypatch.setattr(remedies, "_dispatch", lambda ev, pl: sent.append((ev, pl)) or True)
    depts = [{"id": "posting", "findings": [{"level": "red", "text": "枠1000wの投稿漏れ", "fix": "generate"}]}]
    remedies.apply(depts, now)
    assert sent and sent[0][1]["slot"] == "1000w" and sent[0][1]["force"] is True
    assert "枠1000w" in depts[0]["auto"][0]
    monkeypatch.setattr(health, "missed_slots", lambda n=None: [{"slot": "1000w", "key": "20261226-1000w", "generated": True, "within_grace": False}])
    sent.clear()
    depts = [{"id": "posting", "findings": [{"level": "red", "text": "枠1000wの投稿漏れ", "fix": "generate"}]}]
    remedies.apply(depts, now + timedelta(hours=2))
    assert not sent and "受付時間を過ぎた" in depts[0]["auto"][0]
    import inspect
    from aiedit import pipeline
    assert 'os.environ.get("DISPATCH_BY") == "dept"' in inspect.getsource(pipeline.generate)


def test_only_range_hint_has_no_number():
    """12/26 1000w: 「だけ」の指摘が「並べた4銘柄の中で」と勧め、書いた「4」がデータ以外の数字で破棄された（矛盾で10案）。"""
    src = open(checks.__file__, encoding="utf-8").read()
    assert "並べた4銘柄" not in src


def test_note_promo_skips_quoted_headline_numbers(isolated):
    """12/26 紹介の1行目が、報道の見出しの引用（未確定の被害額）の文になり、①②③の形も長さで入らなかった。"""
    from aiedit import note_check, store
    d = store.DATA_DIR / "note_articles/20261226-0744"
    d.mkdir(parents=True)
    (d / "article.md").write_text(
        "# 【コインベース（COIN）の裏側】盗難ニュースの裏でCOIN先物の建玉が+151.0%\n\n"
        "- コインベースで「プラットフォームの不具合で約8000万ドルの法人資金が盗難被害に」と報じられた事態が発覚。\n"
        "- 悪材料の裏で、HIP-3市場のCOIN先物の建玉は+151.0%と爆発的に増加。\n\n"
        "## 資金調達率がプラス（過熱）とはどういう意味？\n本文。\n## 数字で見る、オンチェーンの「ねじれ」\n本文。\n"
        "## なぜ悪材料の裏で「買い」が加速したのか\n本文。\n", encoding="utf-8")
    text = note_check.promote_text({"id": "20261226-0744", "title": "【コインベース（COIN）の裏側】盗難ニュースの裏でCOIN先物の建玉が+151.0%"},
                                   "記事はプロフィールのリンク（note）から読めます。")
    assert text.startswith("悪材料の裏で、HIP-3市場のCOIN先物の建玉は+151.0%") and "8000万ドル" not in text
    assert "①資金調達率がプラス（過熱）とはどういう意味？" in text


def test_prev_top_fact_from_most_read_post(isolated):
    """12/26 12時〜試み: 日曜の朝『あの数字のその後』。先週いちばん読まれた投稿（30時間〜7日前）の1行目の数字を、その下書きの材料から取る。"""
    from datetime import datetime, timezone
    from aiedit import pipeline
    now = datetime(2026, 12, 27, 1, 17, tzinfo=timezone.utc)
    def post(tid, did, at, text="x"):
        store.record_post({"tweet_id": tid, "draft_id": did, "slot_key": did.rsplit("-", 1)[0], "posted_at": at,
                           "posted_at_jst": "-", "text": text, "topic_key": "hl:ETH:volume_top"})
    post("1", "20261220-2030w-1", "2026-12-20T12:03:05+00:00")
    post("2", "20261223-2300-1", "2026-12-23T14:30:00+00:00")
    post("3", "20261226-0730w-1", "2026-12-25T22:53:00+00:00")  # 30時間以内（数えない）
    store.write_json("metrics.json", {"1": {"24h": {"impressions": 231}}, "2": {"24h": {"impressions": 162}}, "3": {"24h": {"impressions": 999}}})
    store.write_json("drafts/20261220-2030w-1.json", {
        "template": "$ETHの建玉が24時間で{{f2.oi_change_pct}}も減少したのはなぜか。\n本文",
        "facts": [{"id": "f2", "kind": "hl", "fields": {"coin": "ETH", "oi_change_pct": "-4.5%", "asof": "日本時間12/20(日) 20:59時点"}}]})
    pt = pipeline.prev_top_facts(now)
    assert pt and pt[0]["fields"] == {"symbol": "ETH", "date": "12/20（日）", "label": "建玉の24時間変化", "value": "-4.5%",
                                      "then_asof": "日本時間12/20(日) 20:59時点"}
    assert "今の値ではない" in pt[0]["summary"]
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "1000s")
    assert slot.get("prev_top") is True


def test_prev_top_material_attached_to_lead_candidate():
    """執筆AIは候補の材料しか見ないので、『あの数字のその後』の主役の候補に先週の数字（prev_top）を添える。"""
    import inspect
    from aiedit import pipeline
    src = inspect.getsource(pipeline.generate)
    assert '"fact_ids": list(c.get("fact_ids") or []) + [pt[0]["id"]]' in src
    assert 'prev_top=bool(slot.get("prev_top"))' in src


def test_sector_label_matches_listed_symbols():
    """12/26 12:27【週末の先物ランキング】「暗号資産関連株の先物」で、半導体ブル3倍の SOXL を2位に並べた。"""
    facts = {"f6": {"fields": {"coin": "xyz:MSTR"}}, "f18": {"fields": {"coin": "xyz:SOXL"}}, "f7": {"fields": {"coin": "xyz:COIN"}}}
    bad = ("【週末の先物ランキング】暗号資産関連株の先物市場で、$MSTRが{{f6.change_pct}}\n\n"
           "🥇MSTR：{{f6.change_pct}}\n🥈SOXL：{{f18.change_pct}}\n🥉COIN：{{f7.change_pct}}")
    assert checks.sector_label_errors(bad, facts)
    assert not checks.sector_label_errors(bad.replace("🥈SOXL：{{f18.change_pct}}\n", ""), facts)
    assert not checks.sector_label_errors(bad.replace("暗号資産関連株の先物市場", "HIP-3の株式先物"), facts)
    # 本文の途中で業種に触れるだけなら、並べた行のくくりではない
    assert not checks.sector_label_errors("$MSTRの先物が{{f6.change_pct}}\n\n暗号資産関連株は強い。\n・SOXL：{{f18.change_pct}}", facts)


def test_pre_ipo_ticker_named_in_ranking_lines():
    """12/26 12:37 週末の先物ランキングの「🥈 ANT：」: 上場前の会社の記号だけでは通じない。"""
    assert checks.fix_names("🥈 ANT：24時間騰落率+0.84%") == "🥈 アンソロピック（上場前・ANT）：24時間騰落率+0.84%"
    assert checks.fix_names("・SPCX：-2%") == "・スペースX（上場前・SPCX）：-2%"
    assert checks.fix_names("🥈 XANT：x") == "🥈 XANT：x"


def test_next_inspection_counts_the_round_starting_this_hour():
    """12/26 14:06 の見回りが、4分後に始まる14時台の点検を飛ばして「18時台」と書いた。"""
    from datetime import datetime, timezone
    from aiedit import remedies
    assert remedies.next_inspection(datetime(2026, 12, 26, 5, 6, tzinfo=timezone.utc)) == "14時台"
    assert remedies.next_inspection(datetime(2026, 12, 26, 5, 30, tzinfo=timezone.utc)) == "18時台"


def test_every_slot_time_has_a_worker_window():
    """投稿枠の時刻が、Workerの起動の時間帯（POST_WINDOWS）に入っているか（12/26 週末の先物ランキングを17:26に移した）。
    入っていない枠は一度も起動されない。週末だけの時間帯（weekend: true）は、週末だけの枠にしか使えない。"""
    import re
    from pathlib import Path
    from aiedit import pipeline
    js = (Path(__file__).resolve().parents[1] / "worker/src/index.js").read_text(encoding="utf-8")
    block = js[js.index("const POST_WINDOWS"):js.index("];", js.index("const POST_WINDOWS"))]
    wins = [((int(h) * 60 + int(mi) + 9 * 60) % 1440, int(ln), bool(wk))
            for h, mi, ln, wk in re.findall(r"start: (\d+) \* 60 \+ (\d+), len: (\d+)(, weekend: true)?", block)]
    for s in pipeline.settings()["slots"]:
        if s["days"] == "manual":
            continue
        h, m = map(int, s["time"].split(":"))
        t = h * 60 + m
        weekend_only = s["days"] in ("weekend", "sat", "sun")
        ok = [w for w in wins if (t - w[0]) % 1440 <= 25 and (w[0] + w[1] - t) % 1440 <= 35 and (weekend_only or not w[2])]
        assert ok, f"枠 {s['id']}（{s['time']}）を起動するWorkerの時間帯がない"



def test_saturday_night_explainer_rotates_terms_and_passes_checks():
    """12/26〜 土曜の夜23時は『数字の読み方』（日曜は『週明けに見る3つの数字』。土日とも同じ形だと日曜が焼き直しになる）。"""
    from datetime import datetime
    from aiedit import checks, pipeline
    slots = {s["id"]: s for s in pipeline.settings()["slots"]}
    sat, sun = slots["2300w"], slots["2300s"]
    assert sat["days"] == "sat" and sun["days"] == "sun" and sat["time"] == sun["time"]
    terms = {pipeline.explain_term(sat, datetime(2026, 12, 26) + __import__("datetime").timedelta(weeks=w)) for w in range(4)}
    assert terms == set(sat["explain_terms"])
    assert pipeline.explain_term(sat, datetime(2026, 12, 26)) != pipeline.explain_term(sat, datetime(2027, 1, 2))
    text = ("【数字の読み方】SOXLの資金調達率がマイナスって、何が起きてるの？\n\n"
            "【ひとことで】\n先物の買い手と売り手のあいだで払う手数料のこと。マイナスなら売り手が払う側。\n\n"
            "【今週の実例】\nSOXLの先物は資金調達率が年率-71.8%。\n\n"
            "【ここから言えること】\n" + "下がると見る人が手数料を払ってでもポジションを持ち続けている。それだけ売りが混んでいるということ。" * 4 +
            "\n\n【持ち帰り】\n値動きと一緒に、払っているのがどちら側かを見ると、混み具合が分かる。")
    errs = checks.check_text(text, "hl:xyz:SOXL:funding", "long")
    assert not any("データ以外の数字" in e or "1行目の主役" in e for e in errs), errs


def test_lead_symbol_skips_label_only_first_line():
    """12/26 12:37【週末の先物ランキング】の次の行が $SOXL の投稿を、見張りが「一番通じる主役の投稿がない」と数えた。"""
    from aiedit import departments
    assert departments._lead_symbol("【週末の先物ランキング】\n半導体ブル3倍ETF（$SOXL）の先物は…\n\n🥇 SOXL") == "SOXL"
    assert departments._lead_symbol("【けさの数字】S&P500の先物は…") == "SP500"
    assert departments._lead_symbol("エヌビディア（$NVDA）の先物は…\n$SOXL") == "NVDA"


def test_ranking_post_gets_ranking_chart():
    """12/26〜 🥇🥈🥉 で並べた投稿の図は、1位の銘柄の価格の図ではなく、並べた銘柄の24時間の騰落率を並べた順に。"""
    from aiedit import charts

    def fact(fid, coin, ch):
        return {"id": fid, "kind": "hl", "fields": {"coin": coin}, "raw": {"change_pct": ch},
                "asof": "2026-12-26T03:34:23+00:00", "refresh": {"coin": f"xyz:{coin}", "dex": "xyz"}}
    draft = {"template": "【週末の先物ランキング】\n$SOXLは…\n\n🥇 SOXL：{{f18.change_pct}}\n🥈 ANT：{{f14.change_pct}}\n🥉 MSTR：{{f6.change_pct}}",
             "facts": [fact("f6", "MSTR", 0.34), fact("f18", "SOXL", -1.62), fact("f14", "ANT", 0.84)]}
    assert [f["fields"]["coin"] for f in charts.ranking_facts(draft)] == ["SOXL", "ANT", "MSTR"]
    png = charts.build_for_draft(draft)
    assert png and png[:4] == b"\x89PNG"
    # 2つしか並べていなければ、これまでの図
    assert charts.ranking_facts({**draft, "template": draft["template"].replace("🥉", "・")}) == []


def test_funding_flat_claim_needs_record():
    """12/26 23:02『数字の読み方』の1行目「SOXLの資金調達率が年率+5.5%のまま動かない」: 同じ日の12:37は年率-71.8%だった。"""
    from aiedit import checks
    facts = {"f13": {"fields": {"coin": "xyz:SOXL", "funding_annual": "+5.5%"}, "raw": {"funding_annual_pct": 5.5}}}
    t = "【数字の読み方】$SOXLの先物で「資金調達率」が年率{{f13.funding_annual}}のまま動かないのは、どういう状態？"
    assert checks.funding_direction_errors(t, facts, {"SOXL": -71.8})
    assert checks.funding_direction_errors(t, facts, {})
    assert not checks.funding_direction_errors(t, facts, {"SOXL": 5.4})
    assert not checks.funding_direction_errors("$SOXLの資金調達率は年率{{f13.funding_annual}}。", facts, {"SOXL": -71.8})


def test_explainer_term_follows_slot_date_and_baseline_eagerness():
    """12/27 0:18 土曜23時の枠の出し直し: 日曜0時に書いて次の週の言葉（建玉）になった・基準値の資金調達率を「払ってでも持ち越そうとする意欲」・建玉を「注文」。"""
    from datetime import datetime
    from aiedit import checks, pipeline
    sat = next(s for s in pipeline.settings()["slots"] if s["id"] == "2300w")
    base = pipeline.slot_base(sat, datetime(2026, 12, 27, 0, 18, tzinfo=pipeline.JST))
    assert base.day == 26 and pipeline.explain_term(sat, base) == "資金調達率"
    facts = {"f1": {"fields": {"coin": "xyz:SOXL", "market": "株式先物（HIP-3）"}, "raw": {"funding_annual_pct": 5.5}}}
    t = "資金調達率も年率{{f1.funding_annual}}と、ロング（上がると見る人）がコストを払ってでも持ち越そうとする意欲が見て取れる。"
    assert checks.funding_baseline_misread(t, facts)
    assert "ポジション" in checks.fix_names("まだ決済されずに市場に残っている注文の総額のこと")


def test_ja_name_not_doubled_when_base_name_present():
    """12/27 7:29 本文に「アンソロピック（$ANT）」があるのに、あとの「$ANTの建玉」に「アンソロピック（上場前）」を足して「アンソロピック（上場前）（ANT）」になった。"""
    from aiedit import checks
    t = "AI大手のアンソロピック（$ANT）先物は$156.96。\n\nその裏で$ANTの建玉が約7.1億ドル。"
    assert checks.add_ja_names(t) == t
    assert checks.add_ja_names("$ANTの建玉が約7.1億ドル。").startswith("アンソロピック（上場前・$ANT）")
    assert checks.add_ja_names("$SKHXの先物").startswith("SKハイニックス（$SKHX）")


def test_prev_top_symbol_current_number_collected_even_with_low_volume(monkeypatch):
    """12/27 10:48『あの数字のその後』: 週末で SOXL の出来高が基準（500万ドル）に届かず、材料に今の数字がなかった。"""
    big = [{"coin": f"xyz:S{i}", "dex": "xyz", "mark": 100.0, "change_pct": -1.0, "oi_usd": 5e8, "vol_usd": 5e8 - i,
            "funding_annual_pct": 5.5} for i in range(6)]
    soxl = {"coin": "xyz:SOXL", "dex": "xyz", "mark": 40.0, "change_pct": -1.2, "oi_usd": 3e7, "vol_usd": 2e6,
            "funding_annual_pct": 5.5}
    monkeypatch.setattr(collect_hyperliquid, "fetch_markets", lambda: [dict(m) for m in big + [soxl]])
    monkeypatch.setattr(collect_hyperliquid, "_verify_hip3_moves", lambda ms: ms)
    monkeypatch.setattr(collect_hyperliquid, "_snapshot_oi", lambda ms: {})
    assert not any(f["fields"].get("coin") == "SOXL" for f in collect_hyperliquid.collect())
    got = [f for f in collect_hyperliquid.collect(must={"SOXL"}) if f["fields"].get("coin") == "SOXL"]
    assert got and got[0]["category"] == "prev_top_now"
    # 取引がほとんどない市場は入れない
    soxl["vol_usd"] = 500
    assert not any(f["fields"].get("coin") == "SOXL" for f in collect_hyperliquid.collect(must={"SOXL"}))


def test_prev_top_dropped_when_no_current_number(monkeypatch):
    """今の数字が取れないときは『あの数字のその後』を使わない（問いだけの投稿にしない）。"""
    from aiedit import pipeline, collect_stocks
    pt = [{"key": "prev_top:SOXL", "kind": "hl", "category": "prev_top", "fields": {"symbol": "SOXL", "label": "建玉の24時間変化"}}]
    monkeypatch.setattr(pipeline, "prev_top_facts", lambda: pt)
    monkeypatch.setattr(pipeline, "news_facts", lambda **k: [])
    monkeypatch.setattr(collect_stocks, "streak_facts", lambda: [])
    monkeypatch.setattr(collect_hyperliquid, "collect", lambda must=None: [])
    assert not any(f.get("category") == "prev_top" for f in pipeline.collect("hl", prev_top=True))
    now = {"key": "hl:xyz:SOXL:prev_top_now", "kind": "hl", "category": "prev_top_now", "fields": {"coin": "SOXL", "oi_change_pct": "+3.0%"}}
    monkeypatch.setattr(collect_hyperliquid, "collect", lambda must=None: [dict(now)] if must == {"SOXL"} else [])
    assert any(f.get("category") == "prev_top" for f in pipeline.collect("hl", prev_top=True))


def test_prev_top_post_must_answer_with_current_number():
    """12/27 10:48「…建玉の24時間変化-21.3%、その後どうなった？」に、SOXL の今の数字が1つもなかった。"""
    facts = {"f1": {"kind": "hl", "category": "prev_top", "fields": {"symbol": "SOXL", "label": "建玉の24時間変化", "value": "-21.3%"}},
             "f2": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "SOXL", "price": "$40", "oi_change_pct": "+3.0%"}},
             "f3": {"kind": "hl", "category": "hip3_top", "fields": {"coin": "SP500", "oi_change_pct": "+1.0%"}}}
    head = "{{f1.date}}にいちばん読まれた${{f1.symbol}}の{{f1.label}}{{f1.value}}、その後どうなった？\n\n"
    assert checks.prev_top_errors(head + "当時は大きく動いた。", facts)
    assert checks.prev_top_errors(head + "S&P500は{{f3.oi_change_pct}}。", facts)
    assert checks.prev_top_errors(head + "いまの価格は{{f2.price}}。", facts)  # 同じ項目（建玉の変化）の今の値を並べる
    assert not checks.prev_top_errors(head + "いまは24時間で{{f2.oi_change_pct}}。", facts)


def test_side_unwind_claim_from_oi_drop_rejected():
    """12/27 10:48「ショート（下がると見る人）のポジション解消が一気に進んだな」: 建玉の減少からはどちらが閉じたか分からない。"""
    facts = {"f1": {"kind": "hl", "category": "prev_top", "fields": {"symbol": "SOXL", "date": "12/25（金）", "label": "建玉の24時間変化",
                                                                     "value": "-21.3%", "then_asof": "日本時間12/25(金) 23:02時点"}}}
    t = ("{{f1.date}}にいちばん読まれた${{f1.symbol}}の{{f1.label}}{{f1.value}}、その後どうなった？\n\n"
         "{{f1.then_asof}}はショート（下がると見る人）のポジション解消が一気に進んだな。")
    assert any("どちらが手じまい" in e for e in checks.check_template(t, facts))
    ok = t.replace("ショート（下がると見る人）のポジション解消が一気に進んだな", "ポジションが一気に減った")
    assert not any("どちらが手じまい" in e for e in checks.check_template(ok, facts))


def test_oi_growth_word_gets_matching_change_from_same_fact():
    """12/24〜27 の破棄で一番多い「建玉が{{oi}}まで膨らんだ（変化の材料なし）」: 同じ材料に同じ向きの変化があれば添えて通す。"""
    facts = {"f2": {"kind": "hl", "fields": {"coin": "SOXL", "oi": "約3,860万ドル", "oi_change_pct": "+12.0%", "price": "$37"},
                    "raw": {"oi_usd": 38600000, "oi_change_pct": 12.0}},
             "f3": {"kind": "hl", "fields": {"coin": "NVDA", "oi": "約2億ドル", "oi_change_pct": "-8.0%"}, "raw": {"oi_change_pct": -8.0}},
             "f24": {"kind": "hl", "fields": {"hip3_oi": "約46.8億ドル", "hip3_oi_change_pct": "+0.3%"}, "raw": {"hip3_oi_change_pct": 0.3}}}
    t = "$SOXLの先物の建玉が{{f2.oi}}まで膨らんでる。"
    fixed = checks.add_oi_change(t, facts)
    assert fixed == "$SOXLの先物の建玉が{{f2.oi}}（24時間で{{f2.oi_change_pct}}）まで膨らんでる。"
    assert not any("拡大・増加・膨らんだ" in e for e in checks.check_template(fixed, facts))
    # 向きが逆・小さい変化・すでに変化を書いているときは足さない
    assert checks.add_oi_change("建玉が{{f3.oi}}まで膨らんでる。", facts) == "建玉が{{f3.oi}}まで膨らんでる。"
    assert checks.add_oi_change("HIP-3の建玉が{{f24.hip3_oi}}まで伸びてる。", facts) == "HIP-3の建玉が{{f24.hip3_oi}}まで伸びてる。"
    assert checks.add_oi_change("建玉は{{f3.oi}}まで減った。", facts) == "建玉は{{f3.oi}}（24時間で{{f3.oi_change_pct}}）まで減った。"
    t2 = "建玉が24時間で{{f2.oi_change_pct}}、{{f2.oi}}まで膨らんだ。"
    assert checks.add_oi_change(t2, facts) == t2


def test_ranking_states_scope_when_bigger_mover_left_out():
    """12/27 17:27【週末の先物ランキング】🥇エヌビディア +0.72%: 材料の KORU のほうが上昇していたのに範囲を書かずに1位とした。"""
    def hl(coin, ch):
        return {"kind": "hl", "key": f"hl:xyz:{coin}:hip3_top", "fields": {"coin": coin}, "raw": {"change_pct": ch}}
    facts = {"f11": hl("NVDA", 0.72), "f13": hl("SOXL", 0.50), "f9": hl("XYZ100", 0.13)}
    all_facts = {**facts, "f7": hl("KORU", 1.9), "f20": {"kind": "hl", "key": "hl:BTC:volume_top", "fields": {"coin": "BTC"}, "raw": {"change_pct": 3.0}}}
    t = ("【週末の先物ランキング】Hyperliquidの株式先物（HIP-3）で、エヌビディア（$NVDA）の価格が{{f11.change_pct}}と上昇している。\n\n"
         "🥇 エヌビディア（$NVDA）：{{f11.change_pct}}\n🥈 SOXL：{{f13.change_pct}}\n🥉 ナスダック100：{{f9.change_pct}}")
    errs = checks.ranking_scope_errors(t, facts, all_facts)
    assert errs and "KORU" in errs[0] and "BTC" not in errs[0]
    assert not checks.ranking_scope_errors(t.replace("株式先物（HIP-3）で、", "株式先物（HIP-3）のよく知られた銘柄の中で、"), facts, all_facts)
    assert not checks.ranking_scope_errors(t, facts, facts)
    swapped = t.replace("🥇 エヌビディア（$NVDA）：{{f11.change_pct}}\n🥈 SOXL：{{f13.change_pct}}", "🥇 SOXL：{{f13.change_pct}}\n🥈 エヌビディア（$NVDA）：{{f11.change_pct}}")
    assert "順になっていない" in checks.ranking_scope_errors(swapped, facts, facts)[0]


def test_funding_flat_claim_in_next_sentence():
    """12/27 18:27「資金調達率は年率-29.6%とマイナス。売り手のコスト負担が続いている」: 55分前は年率+13.4%（買い手が払う側）だった。"""
    facts = {"f14": {"kind": "hl", "fields": {"coin": "SOXL", "funding_annual": "-29.6%"}, "raw": {"funding_annual_pct": -29.65}}}
    t = "③ SOXL：資金調達率は年率{{f14.funding_annual}}とマイナス。売り手のコスト負担が続いている。"
    assert checks.funding_direction_errors(t, facts, {"SOXL": 13.45})
    assert not checks.funding_direction_errors(t, facts, {"SOXL": -28.0})
    assert not checks.funding_direction_errors("資金調達率は年率{{f14.funding_annual}}とマイナス。週明けが気になる。", facts, {"SOXL": 13.45})


def test_btc_eth_sum_not_called_major_crypto_sum():
    """12/27 20:35「HIP-3全体の建玉…が主要暗号資産の合計を上回っている」: 材料はビットコインとイーサリアムの2つの合計（btc_eth_oi）だけ。"""
    assert checks.fix_names("HIP-3全体の建玉が主要暗号資産の合計を上回っている") == "HIP-3全体の建玉がビットコインとイーサリアムの合計を上回っている"
    assert checks.fix_names("B 建玉が主要暗号資産を上回っている規模") == "B 建玉がビットコインとイーサリアムの合計を上回っている規模"
    assert checks.fix_names("主要な暗号資産から抜けた") == "主要な暗号資産から抜けた"


def test_night_report_uses_latest_follower_snapshot(isolated):
    """12/27 21時の日報が朝の記録 1237人（前日比+0）を載せ、21時の集計の 1239人を載せなかった。"""
    from datetime import datetime, timezone
    from aiedit import departments
    store.append_jsonl("followers.jsonl", {"date": "2026-12-26", "followers": 1237})
    store.append_jsonl("followers.jsonl", {"date": "2026-12-27", "followers": 1237})
    store.append_jsonl("numbers/snapshots.jsonl", {"day": "2026-12-27", "slot": 21, "at": "2026-12-27T12:36:00+00:00",
                                                   "x": {"followers": 1239}})
    msg = departments.compose_report(datetime(2026, 12, 27, 12, 40, tzinfo=timezone.utc), rec={"departments": []})[0]
    assert "フォロワー 1239人（21時の集計・前日比+2・けさの記録 1237人から+2）" in msg


def test_three_numbers_slot_allows_shorter_long_post():
    """12/27 23時『週明けに見る3つの数字』: 309〜369字の案が「短すぎる」（長文は450字から）で8つ破棄された。この枠は300字から。"""
    from aiedit import pipeline
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "2300s")
    assert slot.get("min_chars") == 300
    assert pipeline.slot_length_ok(slot, ["短すぎる（336文字）"]) == []
    assert pipeline.slot_length_ok(slot, ["短すぎる（250文字）", "x"]) == ["短すぎる（250文字）", "x"]
    other = next(s for s in pipeline.settings()["slots"] if s["id"] == "1000")
    assert pipeline.slot_length_ok(other, ["短すぎる（336文字）"]) == ["短すぎる（336文字）"]


def test_numbers_do_not_precisely_reflect_psychology():
    """12/27 23:38『週明けに見る3つの数字』「現物市場が閉まっている時間帯のオンチェーン参加者の心理を正確に反映している」。"""
    t = "週末の手数料の偏りは、オンチェーン参加者の心理を正確に反映している。"
    assert any("心理" in e for e in checks.check_template(t, {}))
    assert not any("心理" in e for e in checks.check_template("週末の手数料の偏りは、参加者の心理とも読める。", {}))


def test_morning_numbers_slot_accepts_350_char_long_post():
    """12/28 朝『けさの数字』: 357〜416字の案が「短すぎる」だけで破棄され、枠が落ちた。"""
    from aiedit.common import settings
    from aiedit.pipeline import slot_length_ok
    slot = next(s for s in settings()["slots"] if s["id"] == "0730")
    assert slot_length_ok(slot, ["短すぎる（357文字）"]) == []
    assert slot_length_ok(slot, ["短すぎる（300文字）"]) == ["短すぎる（300文字）"]


def test_political_report_not_in_materials_rejected():
    """12/28 09:24『けさの数字』「大統領による規制案の署名拒否という報道が駆け巡り」: 材料はSOXLの数字2つだけ（報道は裏取りした材料に入っていなかった）。"""
    facts = {"f1": {"key": "hl:xyz:SOXL:hip3_top", "kind": "hl", "summary": "SOXL 24時間騰落率+0.10%", "fields": {"symbol": "SOXL"}}}
    t = "前夜は半導体を中心に解釈が分かれた。大統領による規制案の署名拒否という報道が駆け巡り、思惑が交錯している。"
    assert any("政治・情勢" in e for e in checks.check_template(t, facts))
    assert any("報道" in e for e in checks.check_template("規制の報道が駆け巡り、思惑が交錯している。", facts))
    news = dict(facts, f2={"key": "news:chip-bill", "kind": "hl", "summary": "大統領が半導体の輸出規制法案に署名する考えを示した", "fields": {}})
    assert not any("政治・情勢" in e or "報道に触れず" in e for e in checks.check_template("大統領が法案に署名するとの報道が出た。", news))


def test_last_night_us_market_on_closed_night(monkeypatch):
    """12/28 月曜 09:24「前夜の米国株市場は…横ばいでの着地となった」: 前夜（ニューヨークの日曜）は休み。"""
    from datetime import datetime, timezone
    from aiedit import common, pipeline
    t = "前夜の米国株市場は、半導体を中心に横ばいでの着地となった。"
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 28, 0, 24, tzinfo=timezone.utc))  # 月曜 9:24 JST・NY 日曜19:24
    assert any("前夜" in e for e in checks.check_text(t, "hl:xyz:SOXL:hip3_top"))
    assert not any("前夜（" in e for e in checks.check_text("前夜は日曜で米国市場は休みだった。", "hl:xyz:SOXL:hip3_top"))
    assert "前夜の米国市場" in pipeline.us_market_note()
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 29, 0, 24, tzinfo=timezone.utc))  # 火曜 9:24 JST・NY 月曜
    assert not any("前夜（" in e for e in checks.check_text(t, "hl:xyz:SOXL:hip3_top"))
    assert "前夜の米国市場" not in pipeline.us_market_note()


def test_open_interest_not_written_as_one_side():
    """12/28 09:33: 建玉 約5.7億ドルのあとに「休場中にこれだけの売りポジションがコストを払って維持されている」。建玉は両側の合計。"""
    t = "建玉は{{f1.oi}}まで積み上がっている。休場中にこれだけの売りポジションがコストを払って維持されている。"
    assert any("両方の合計" in e for e in checks.check_template(t, {}))
    assert any("両方の合計" in e for e in checks.check_template("{{f1.oi}}もの売りポジションが残っている。", {}))
    assert not any("両方の合計" in e for e in checks.check_template("資金調達率がマイナスで、売りの側が手数料を払っている。", {}))


def test_stale_or_regular_slot_cannot_say_breaking(monkeypatch):
    """12/28 10:31 平日10時の通常の枠が、9時間前に出た話題を【速報】で出した。"""
    from datetime import datetime, timezone
    from aiedit import pipeline, store
    facts = [{"key": "news:x-bill", "asof": "2026-12-28T00:39:00+00:00", "first_reported_at": "2026-12-27T16:29:00Z"}]
    monkeypatch.setattr(store, "read_json", lambda name, default=None: facts if name == "news_facts.json" else default)
    now = datetime(2026, 12, 28, 1, 31, tzinfo=timezone.utc)
    t = "【速報】{{f1.headline}}\\n\\n法案は成立する見通し。"
    assert pipeline.stale_breaking_errors({"id": "1000"}, t, "news:x-bill", now)
    assert pipeline.stale_breaking_errors({"id": "news"}, t, "news:x-bill", now)  # 9時間前 → 速報枠でも不可
    fresh = [{"key": "news:y", "asof": "2026-12-28T01:00:00+00:00", "first_reported_at": "2026-12-28T00:50:00Z"}]
    monkeypatch.setattr(store, "read_json", lambda name, default=None: fresh if name == "news_facts.json" else default)
    assert pipeline.stale_breaking_errors({"id": "news"}, t, "news:y", now) == []
    assert pipeline.stale_breaking_errors({"id": "1000"}, t, "news:y", now)  # 通常の枠では書かない
    assert pipeline.stale_breaking_errors({"id": "1000"}, "速報で伝えた件のその後。", "hl:x", now) == []


def test_other_symbol_name_right_before_value_rejected():
    """12/28 12:15「ナスダック100の先物は、なぜ資金調達率が年率{{f6.funding_annual}}」: f6 はサムスン電子（SMSN）の -959.6%。"""
    facts = {"f6": {"kind": "hl", "fields": {"symbol": "SMSN"}}, "f3": {"kind": "hl", "fields": {"symbol": "XYZ100"}},
             "f4": {"kind": "stock", "fields": {"symbol": "QQQ"}}, "f18": {"kind": "hl", "fields": {"symbol": "STRC"}},
             "f20": {"kind": "hl", "fields": {"symbol": "HOOD"}}}
    bad = "ナスダック100の先物は、なぜ資金調達率が年率{{f6.funding_annual}}という異常なショート過熱なのか？"
    assert any("SMSN" in e for e in checks.wrong_name_for_value_errors(bad, facts))
    ok = ["サムスン電子先物（${{f6.symbol}}）の資金調達率は年率{{f6.funding_annual}}。",
          "ナスダック100が{{f4.change_pct}}と買われる中で、",  # QQQ もナスダック100
          "ナスダック100の先物は{{f3.change_pct}}、それに比べサムスン電子は{{f6.change_pct}}。",
          "STRCとHOODの建玉の急増（{{f18.oi_change_pct}}と{{f20.oi_change_pct}}）"]
    for t in ok:
        assert checks.wrong_name_for_value_errors(t, facts) == [], t


def test_chart_footer_shows_daily_routine():
    """12/28 14時〜試み: 図の左下に、毎日何を出しているか（フォローする理由）を添える。出典の長い図には入れない。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from datetime import datetime, timezone
    from aiedit import charts
    fig = plt.figure(figsize=(16, 9))
    charts._footer(fig, "Hyperliquid", datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc))
    assert any(t.get_text() == charts.FOOTER_TAGLINE for t in fig.texts)
    fig2 = plt.figure(figsize=(16, 9))
    charts._footer(fig2, "Hyperliquid公開ランキング・ポジション（個人は特定していません）", datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc))
    assert not any(t.get_text() == charts.FOOTER_TAGLINE for t in fig2.texts)
    plt.close("all")


def test_worker_watches_market_wide_shocks():
    # 12/28 米軍のキューバ攻撃（16:15）とマウントゴックスのBTC移動（14:27）を、検索語がなく拾えなかった反省
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    block = src.split("const NEWS_QUERIES")[1].split("];")[0]
    assert "stock futures" in block and "攻撃" in block and "Mt. Gox" in block and "マウントゴックス" in block


def test_same_day_event_posted_manually_is_not_posted_again(monkeypatch, isolated):
    """12/28 18:15 に定期点検で出した「米軍がキューバを攻撃」を、19:12 に見張りが別の story_key で2件目の速報にした
    （固有の語が「キューバ」1つしか重ならなかった）。同じ日の同じ固有の語＋同じ種類の出来事は同じ出来事。"""
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-28T10:07:00+00:00")
    assert news_watch.same_event_today("【速報】米軍がキューバを軍事攻撃 ビットコインは4万8000ドル割れ", "米軍がキューバを攻撃、トランプ大統領が表明")
    assert not news_watch.same_event_today("米軍がキューバを攻撃", "キューバの大統領が会見")
    store.write_json("news_facts.json", [{"key": "news:us-strike-cuba-20261228", "kind": "news", "status": "posted",
                                          "asof": "2026-12-28T09:12:10+00:00", "first_reported_at": "2026-12-28T07:15:00Z",
                                          "summary": "トランプ大統領は、米軍がキューバに対して精密攻撃を行ったと表明した。",
                                          "fields": {"headline": "米軍がキューバを攻撃、トランプ大統領が表明"}}])
    sent = []
    monkeypatch.setattr(news_watch, "_dispatch_news_slot", lambda: sent.append(1) or True)
    monkeypatch.setattr(news_watch, "official_posts", lambda: [])
    monkeypatch.setattr(news_watch, "_corroborate", lambda items: items)
    monkeypatch.setattr(llm, "generate_json", lambda s, u, **k: {"stories": [
        {"story_key": "us-strike-cuba", "headline": "【速報】米軍がキューバを軍事攻撃 ビットコインは4万8000ドル割れ",
         "summary_ja": "米軍がキューバを攻撃し、ビットコインが下落した。", "importance": 5, "buzz_fit": 6, "official": False,
         "first_reported_at": "2026-12-28T07:54:30Z", "sources": ["WSJ", "Reuters"], "fields": {"what": "攻撃"}}]})
    news_watch.run({"items": [{"title": "US strikes Cuba", "source": "WSJ", "published": "Mon, 28 Dec 2026 07:54:30 GMT"},
                              {"title": "Trump says US struck Cuba", "source": "Reuters", "published": "Mon, 28 Dec 2026 08:50:00 GMT"}]})
    assert sent == []
    assert [f["key"] for f in store.read_json("news_facts.json")] == ["news:us-strike-cuba-20261228"]


def test_note_footer_says_what_x_followers_get():
    """12/28 21時〜試み: noteの末尾のXへの案内は、フォローすると何が届くか（記事の数字を毎日 朝・昼・夜に更新）を書く。"""
    from aiedit import note_article
    assert "毎日 朝・昼・夜に更新" in note_article.FOOTER and "https://x.com/satoshikun_666" in note_article.FOOTER
    assert "売買を勧めるものではありません" in note_article.FOOTER


def test_funding_value_after_it_was_named_is_allowed():
    """12/28 20:47 の長文が「資金調達率」と書かずに置いた、の判定で22案破棄されて出なかった。同じ銘柄の資金調達率を前に書いた値、
    同じ段落の直前の文が資金調達率の文の値は通す。最初に名前なしで置く「先物は年率◯%」はこれまでどおり止める。"""
    from aiedit import checks
    facts = {"f7": {"kind": "hl", "fields": {"coin": "xyz:SP500", "funding_annual": "-29.1%"}},
             "f9": {"kind": "hl", "fields": {"coin": "xyz:KORU", "funding_annual": "-412.0%"}}}
    msg = "資金調達率の値を「資金調達率」と書かずに"
    ok = "・KORU先物の資金調達率：年率{{f9.funding_annual}}\n\nA 年率{{f9.funding_annual}}というショートの過熱を重く見る"
    assert not any(msg in e for e in checks.check_template(ok, facts))
    ok2 = "S&P500先物の資金調達率は年率{{f7.funding_annual}}と、まだ落ち着いている。対照的にKORUは年率{{f9.funding_annual}}。"
    assert not any(msg in e for e in checks.check_template(ok2, facts))
    bad = "S&P500先物は落ち着いている。\n\nKORU先物は年率{{f9.funding_annual}}と高い。"
    assert any(msg in e for e in checks.check_template(bad, facts))


def test_old_fund_closure_story_is_not_breaking(monkeypatch):
    """12/28 21:20: 12/23 に発表済みの「21SharesがDOGE・SUI・HYPEのレバレッジETFを清算」を速報で出した。
    story_key の liquidate を値動きの語として英語の照合を飛ばし、日本語の照合は毎回ちがう3語で検索していた。"""
    from aiedit import news_watch
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-28T12:15:00+00:00")
    calls = []

    def items(q, window, lang="ja"):
        calls.append((q, lang))
        if lang == "en" and "21shares" in q.lower() or "shares" in q.lower():
            return [{"title": "21Shares to Shut Down Dogecoin, Sui and Hyperliquid ETFs in January 2027",
                     "published": "Thu, 24 Dec 2026 06:45:00 GMT"}]
        return []
    monkeypatch.setattr(news_watch.sources, "news_items", items)
    story = {"story_key": "21shares-liquidate-leveraged-etfs-doge-sui-hype",
             "headline": "21Shares、Dogecoin・Sui・Hyperliquidの2倍レバレッジETFを清算へ",
             "summary_ja": "運用会社の21Sharesが、2倍レバレッジETFの清算手続きに入ることを発表した。"}
    assert news_watch._reported_earlier(story)
    assert calls[0][0].split()[:3] == ["shares", "dogecoin", "sui"]
    calls.clear()
    assert news_watch._reported_earlier_en(story)
    # 値動きの清算（liquidations）は、これまでどおり英語の照合をしない
    assert not news_watch._reported_earlier_en({"story_key": "hyperliquid-btc-liquidations-record-high"})


def test_short_fallback_drops_long_headings_from_theme():
    """12/28 20:47: 長文が全案破棄されたあとの短文の書き直しで、枠のテーマに残った【次に見るポイント】【あなたはどっち？】の指示どおりに
    見出しを並べ、「短文に長文の見出し」で破棄されて枠が出なかった。"""
    from aiedit.common import settings
    slot = next(s for s in settings()["slots"] if s["id"] == "2030")
    short = pipeline.short_fallback_slot(slot)
    assert short["format"] == "short" and "【" not in short["theme"] and "長文" not in short["theme"].split("（短文")[0]
    assert short["id"] == "2030" and short["time"] == slot["time"]


def test_watch_points_about_future_oi_are_not_growth_claims():
    """12/29: 「① 24時間出来高◯の水準から新規の売りが増えるか」のような、これから見る点まで「変化の材料なしに増えた」で破棄していた。
    起きた変化として「建玉が膨らんでいる」と書くのは、これまでどおり変化の材料がなければ止める。"""
    from aiedit import checks
    facts = {"f16": {"kind": "hl", "fields": {"coin": "xyz:NVDA", "funding_annual": "-30.0%", "volume": "$5.0M", "oi": "$20M"}}}
    msg = "変化を示す材料（〜の24時間変化など）を使っていない"
    ok = ("エヌビディアの先物の資金調達率が年率{{f16.funding_annual}}まで沈んでる。\n\n【次に見るポイント】\n"
          "① 24時間出来高{{f16.volume}}の水準から新規の売りが増えるか\n② 週明けの現物市場がどう反応するか")
    assert not any(msg in e for e in checks.check_template(ok, facts))
    bad = "エヌビディアの先物の建玉が{{f16.oi}}まで膨らんでいる。資金調達率は年率{{f16.funding_annual}}。"
    assert any(msg in e for e in checks.check_template(bad, facts))


def _card_fact(fid, coin, change, funding, market="HIP-3（株式・指数）"):
    return {"id": fid, "kind": "hl", "category": "hip3_top", "source": {"name": "Hyperliquid", "url": ""},
            "asof": "2026-12-28T14:00:00+00:00",
            "fields": {"coin": coin, "symbol": coin.split(":")[-1], "change_pct": change, "funding_annual": funding,
                       "asof_short": "23:00時点", "market": market, "venue": "Hyperliquid"},
            "raw": {"change_pct": float(change.rstrip("%"))}}


def test_numbers_card_is_built_only_from_material_numbers():
    """12/29〜試み: AIの原稿が全案破棄された枠（12/28 20:47・23:13）は、材料の数字だけの「数字の並び」を出す。"""
    from aiedit import checks
    from aiedit.common import settings
    facts = {"f1": _card_fact("f1", "xyz:SP500", "-0.12%", "-29.1%"), "f2": _card_fact("f2", "xyz:XYZ100", "-0.25%", "+5.5%"),
             "f3": _card_fact("f3", "xyz:SOXL", "-2.78%", "+40.1%"), "f4": _card_fact("f4", "BTC", "+1.34%", "+11.0%", market="暗号資産")}
    slot = next(s for s in settings()["slots"] if s["id"] == "2300")
    tmpl, used = pipeline.numbers_card(slot, facts)
    assert tmpl.startswith("【今夜の数字】") and set(used) == {"f1", "f2", "f3", "f4"}
    assert checks.check_template(tmpl, used) == []
    text = checks.render(tmpl, used)
    assert text.count("$") == 1 and "（ショートが払う側）" in text and "（ロングが払う側）" in text and "（ほぼ釣り合い）" in text

    assert pipeline.slot_length_ok({**slot, "min_chars": 200}, checks.check_text(text, "card:2300", "long")) == []
    assert pipeline.numbers_card(slot, {"f1": facts["f1"], "f4": facts["f4"]}) is None  # 3つそろわなければ作らない


def test_generate_falls_back_to_numbers_card_when_all_drafts_fail(wired, isolated, monkeypatch):
    monkeypatch.setattr(pipeline, "_write_drafts", lambda *a, **k: [])
    seen = []

    def card(slot, key, seq, facts_by_id):
        seen.append(slot["id"])
        d = {"id": f"{key}-{seq}", "slot_key": key, "slot_theme": slot["theme"], "status": "pending", "text": "【いまの数字】x", "template": "x",
             "style": "数字の並び", "format": "long", "topic_key": f"card:{slot['id']}", "facts": [], "fact_ids": [],
             "sources": [], "needs_human": False, "total": 0,
             "scores": dict.fromkeys(("novelty", "interest", "evidence", "utility", "insight"), 0)}
        store.save_draft(d)
        return d
    monkeypatch.setattr(pipeline, "numbers_card_draft", card)
    drafts = pipeline.generate()
    assert seen and drafts and drafts[0]["style"] == "数字の並び"


def test_after_us_open_not_written_as_before_open(monkeypatch):
    """12/29 00:30 23時の枠の出し直し「現物が開く直前の00:26時点で」「寄り付きの波乱を予感させる」（開場の56分後）。"""
    from datetime import datetime, timezone
    from aiedit import checks, common
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 28, 15, 30, tzinfo=timezone.utc))
    msg = "すでに開いている"
    for t in ("現物が開く直前の00:26時点でこれだけポジションが抜けた。", "この投げは、寄り付きの波乱を予感させるな。"):
        assert any(msg in e for e in checks.check_text(t, "hl:x", "short")), t
    assert "取引時間中" in pipeline.us_market_note(datetime(2026, 12, 28, 15, 30, tzinfo=timezone.utc))
    assert "取引時間中" not in pipeline.us_market_note(datetime(2026, 12, 28, 13, 50, tzinfo=timezone.utc))
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 28, 13, 50, tzinfo=timezone.utc))
    assert not any(msg in e for e in checks.check_text("現物が開く直前の22:50時点で建玉が減った。", "hl:x", "short"))


def test_weekday_evening_card_slot_does_not_call_ai(wired, isolated, monkeypatch):
    """12/29 3時〜試み: 平日18時台の『夕方の数字』は材料の数字だけで作る。編集長・執筆AIを呼ばない。"""
    def boom(*a, **k):
        raise AssertionError("AIを呼んだ")
    monkeypatch.setattr(pipeline, "run_editor", boom)
    monkeypatch.setattr(pipeline, "run_writer", boom)
    made = []

    def card(slot, key, seq, facts_by_id):
        made.append(slot["id"])
        d = {"id": f"{key}-{seq}", "slot_key": key, "slot_theme": slot["theme"], "status": "pending", "text": "【夕方の数字】x",
             "template": "x", "style": "数字の並び", "format": "long", "topic_key": f"card:{slot['id']}", "facts": [], "fact_ids": [],
             "sources": [], "needs_human": False, "total": 0,
             "scores": dict.fromkeys(("novelty", "interest", "evidence", "utility", "insight"), 0)}
        store.save_draft(d)
        return d
    monkeypatch.setattr(pipeline, "numbers_card_draft", card)
    monkeypatch.setattr(pipeline, "month_card_draft", lambda *a, **k: None)
    drafts = pipeline.generate("1830", force=True)
    assert made == ["1830"] and drafts[0]["style"] == "数字の並び"
    assert pipeline._card_title(pipeline.pick_slot("1830")) == "【夕方の数字】"


def test_worker_has_weekday_evening_window():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    block = src.split("const POST_WINDOWS")[1].split("];")[0]
    assert "start: 9 * 60 + 5, len: 50, weekday: true" in block
    assert "if (w.weekday && (dow === 0 || dow === 6)) return false;" in src


def test_month_scorecard_uses_recorded_month_end_closes(isolated):
    """12/29 6時〜試み: 月の最初の平日の夕方は、終わった月の成績表。前の前の月と前の月の最後の終値（記録）だけで作る。"""
    from datetime import date
    from aiedit import collect_stocks, checks
    syms = ["NVDA", "AVGO", "AMD", "TSLA", "META", "MSFT", "AAPL", "AMZN", "GOOGL", "PLTR", "SPY", "QQQ"]
    closes = {s_: {"2026-11-27": 90.0, "2026-11-30": 100.0, "2026-12-15": 105.0, "2026-12-31": 100.0 + i * 3}
              for i, s_ in enumerate(syms)}
    store.write_json("stock_closes.json", closes)
    assert pipeline.first_weekday_of_month(date(2027, 1, 1)) and not pipeline.first_weekday_of_month(date(2026, 12, 29))
    facts = collect_stocks.month_change_facts(date(2027, 1, 1))
    assert facts[0]["fields"]["symbol"] == "QQQ" and facts[0]["fields"]["period"] == "11/30→12/31の終値"
    tmpl, usable = pipeline.month_card(facts)
    assert checks.check_template(tmpl, usable) == []
    text = checks.render(tmpl, usable)
    # 1/1 18:20: 1行目が上位の銘柄（パランティア）で「1行目の主役」の点検に落ちた → 一番通じる指数から書く
    assert text.startswith("【12月の成績表】S&P500（$SPY）は12月に+30.00%。大型株でいちばん上げたのはパランティア（PLTR）の+27.00%。")
    assert checks.weak_lead_errors(text, "card:month") == []
    assert text.count("$") == 1 and "・エヌビディア（NVDA）：+0.00%" in text and "ナスダック100（QQQ）" in text and "+33.00%" in text
    assert "・AMD：+6.00%" in text.split("▼下位")[1]  # 社名の対応がない銘柄もティッカーのまま入る
    # 月末の終値が記録されていなければ作らない（12/31 の記録がない）
    store.write_json("stock_closes.json", {s_: {k: v for k, v in d.items() if k != "2026-12-31"} for s_, d in closes.items()})
    assert collect_stocks.month_change_facts(date(2027, 1, 1)) == []
    assert pipeline.month_card_draft(pipeline.pick_slot("1830"), "20270101-1830", 1, today=date(2027, 1, 1)) is None


def test_no_news_claims_and_weekday_week_start_are_rejected(monkeypatch):
    """12/29（火）07:26『けさの数字』: キューバ攻撃の夜に「特筆すべきニュースや経済指標の発表がない中で」・火曜に「週明けの相場を占う」。削除"""
    from aiedit import checks
    f = {"f1": {"id": "f1", "kind": "stock", "category": "quote", "fields": {"symbol": "SOXX", "change_pct": "+0.60%", "asof": "米国12/28終値"}}}
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-28T22:26:00+00:00")  # 火曜 07:26 JST
    errs = checks.check_template("半導体株は{{f1.change_pct}}。特筆すべきニュースや経済指標の発表がない中で、小動きだった。", f)
    assert any("ニュース・発表・材料がない" in e for e in errs)
    errs = checks.check_template("半導体株は{{f1.change_pct}}。大きな材料が欠如する中で慎重だった。", f)
    assert any("ニュース・発表・材料がない" in e for e in errs)
    errs = checks.check_template("半導体株は{{f1.change_pct}}。休暇を前にした市場参加者の減少で取引高が抑制された。", f)
    assert any("出来高・参加者の材料がない" in e for e in errs)
    assert any("週明け" in e for e in checks.check_template("半導体株は{{f1.change_pct}}。週明けの相場を占う材料になる。", f))
    # 正しい使い方は止めない
    assert not any("ニュース・発表" in e or "週明け" in e for e in checks.check_template("特筆すべきは半導体株の{{f1.change_pct}}。週明けから上げが続く。", f))
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-26T22:26:00+00:00")  # 日曜 07:26 JST
    assert not any("週明け" in e for e in checks.check_template("半導体株は{{f1.change_pct}}。週明けの開場を前に見ておきたい。", f))


def test_long_posts_in_report_tone_are_rewritten():
    """12/29 9時〜試み: 長文もくだけた語り口。レポート調の言い回しが2つ以上なら書き直す（noteの です・ます の記事には当てない）。"""
    from aiedit import checks
    f = {"f1": {"id": "f1", "kind": "hl", "category": "hip3_top", "fields": {"coin": "xyz:SP500", "funding_annual": "-34.3%"}}}
    report = "資金調達率は年率{{f1.funding_annual}}。これはショートが手数料を負担していることを意味する。需給の偏りを示唆している。"
    assert any("レポート調" in e for e in checks.check_template(report, f))
    talk = "資金調達率は年率{{f1.funding_annual}}。ショートがお金を払ってでも持ち続けてるってこと。偏りがどこまで続くか気になるな。"
    assert not any("レポート調" in e for e in checks.check_template(talk, f))
    note = "資金調達率は年率{{f1.funding_annual}}です。これは売り手が手数料を負担していることを意味しています。偏りを示唆しています。"
    assert not any("レポート調" in e for e in checks.check_template(note, f))


def test_empty_value_row_and_unlisted_event_are_rejected():
    """12/29 09:16『けさの数字』: 「BTC：非表示」（材料にBTCがない）・予定の材料がないのに「経済指標の発表を前に」。削除"""
    from aiedit import checks
    f = {"f2": {"id": "f2", "kind": "stock", "category": "quote", "fields": {"symbol": "QQQ", "change_pct": "-0.32%", "asof": "米国12/28終値"}}}
    errs = checks.check_template("【前夜の数字】\nナスダック100：{{f2.change_pct}}\nBTC：非表示\n", f)
    assert any("数字の行に値がない" in e for e in errs)
    errs = checks.check_template("ナスダック100は{{f2.change_pct}}。大きな経済指標の発表を前に慎重な姿勢。", f)
    assert any("予定の材料がない" in e for e in errs)
    ev = {**f, "f9": {"id": "f9", "key": "event:week_ahead:20261231", "kind": "hl", "category": "week_ahead", "fields": {"what": "FOMC議事要旨"}}}
    assert not any("予定の材料がない" in e for e in checks.check_template("ナスダック100は{{f2.change_pct}}。{{f9.what}}の発表を前に慎重。", ev))
    assert not any("数字の行に値がない" in e for e in checks.check_template("ナスダック100：{{f2.change_pct}}\n", f))


def test_slot_instruction_about_audience_is_not_written_in_post():
    """12/29 10:47『新NISAの人向け』: 「…を持つ人に向けて、日本の昼の間も動いている指数の先物の数字を伝える。」が本文に出た。"""
    from aiedit import checks
    f = {"f1": {"id": "f1", "kind": "hl", "category": "hip3_top", "fields": {"coin": "xyz:SP500", "change_pct": "+0.04%"}}}
    bad = "S&P500の先物は24時間で{{f1.change_pct}}。新NISAの投資信託でS&P500を持つ人に向けて、日本の昼の間も動いている先物の数字を伝える。"
    assert any("枠の指示" in e for e in checks.check_template(bad, f))
    assert any("枠の指示" in e for e in checks.check_template("S&P500の先物は{{f1.change_pct}}。\n\n新NISAの投資信託でS&P500やオルカンを持つ人向け。", f))
    ok = "S&P500の先物は24時間で{{f1.change_pct}}。新NISAでS&P500を持ってるなら、昼の間の動きはここで見られる。"
    assert not any("枠の指示" in e for e in checks.check_template(ok, f))


def test_usd_jpy_future_is_labelled_as_fx_with_yen_side():
    """12/29 12時〜試み: trade[XYZ] の xyz:JPY は「1ドル＝◯円」の為替の先物（12/8 の材料は $160.28・株式先物と表示）。
    平日10時『新NISAの人向け』は、どの候補にもドル円を添える。円高・円安は数字の向きから機械で決める。"""
    from aiedit import collect_hyperliquid as c, checks
    m = {"coin": "xyz:JPY", "dex": "xyz", "mark": 160.28, "change_pct": -0.34, "oi_usd": 3.1e7, "vol_usd": 1.0e7, "funding_annual_pct": -4.6}
    f = c._fact(m, "fx", "ドル円")
    assert f["fields"]["market"] == "為替の先物（HIP-3）" and f["fields"]["rate"] == "1ドル＝160.28円" and f["fields"]["yen_side"] == "円高"
    assert c.yen_side(0.4) == "円安" and c.yen_side(0.01) == "ほぼ横ばい"
    f["id"] = "f9"
    sp = {"id": "f1", "kind": "hl", "category": "hip3_top", "fields": {"coin": "SP500", "symbol": "SP500", "change_pct": "+0.04%"}}
    t = "S&P500の先物は24時間で{{f1.change_pct}}。ドル円は{{f9.rate}}で、24時間で{{f9.change_pct}}の{{f9.yen_side}}。"
    assert checks.check_template(t, {"f1": sp, "f9": f}) == []
    assert pipeline.pick_slot("1000").get("fx") is True


def test_numbers_card_adds_usd_jpy_row():
    """12/29 12時〜: 『夕方の数字』などの数字の並びに、ドル円（1ドル＝◯円・24時間・円高/円安）の行を足す。"""
    from aiedit import checks, collect_hyperliquid as c
    def hl(fid, coin, ch, fr):
        return {"id": fid, "kind": "hl", "category": "hip3_top", "key": f"hl:xyz:{coin}:hip3_top",
                "fields": {"coin": coin, "symbol": coin, "change_pct": ch, "funding_annual": fr, "asof_short": "18:15時点", "market": "株式先物（HIP-3）"}}
    facts = {"f1": hl("f1", "SP500", "-0.08%", "-3.2%"), "f2": hl("f2", "XYZ100", "-0.36%", "-2.3%"), "f3": hl("f3", "SOXL", "-2.15%", "-88.0%")}
    fx = c._fact({"coin": "xyz:JPY", "dex": "xyz", "mark": 162.68, "change_pct": 0.42, "oi_usd": 3e7, "vol_usd": 1e7, "funding_annual_pct": 1.0}, "fx", "ドル円")
    facts["f9"] = {**fx, "id": "f9"}
    tmpl, used = pipeline.numbers_card(pipeline.pick_slot("1830"), facts)
    assert "f9" in used and checks.check_template(tmpl, used) == []
    assert "・ドル円：1ドル＝162.68円（24時間で+0.42%・円安）" in checks.render(tmpl, used)


def test_stock_close_called_futures_and_unsupported_funding_claims(monkeypatch):
    """12/29（火）12:52『1分でわかる』: 材料は COIN・HOOD の米国の終値だけなのに「コインベース（$COIN）の先物が、価格-3.58%」、
    資金調達率・建玉の数字なしに「歪みが生まれてる」、火曜に「週明けの市場を意識して」。削除"""
    from aiedit import checks
    monkeypatch.setenv("AIEDIT_NOW", "2026-12-29T03:52:00+00:00")
    f = {"f20": {"id": "f20", "kind": "stock", "category": "big_move", "fields": {"symbol": "COIN", "change_pct": "-3.58%", "asof": "米国12/28終値"}}}
    errs = checks.check_template("米国株の暗号資産関連銘柄である$COINの先物が、価格{{f20.change_pct}}と大きく下落してる。", f)
    assert any("先物」の数字" in e for e in errs)
    assert not any("先物」の数字" in e for e in checks.check_template("$COINの現物は{{f20.change_pct}}だけど、先物はまだ動いてない。", f))
    errs = checks.check_template("$COINは前日比{{f20.change_pct}}。資金調達率や建玉に歪みが生まれてる。", f)
    assert any("歪み・偏り」を書いている" in e for e in errs)
    assert any("週明け" in e for e in checks.check_template("$COINは前日比{{f20.change_pct}}。週明けの市場を意識してる。", f))
    assert not any("週明け" in e for e in checks.check_template("$COINは前日比{{f20.change_pct}}。週明けから下げが続く。", f))


def test_numbers_card_is_not_stopped_as_too_short_at_publish():
    """12/29 18:19『夕方の数字』の1本目（397字）が、作るときは通ったのに投稿直前の確認で「短すぎる」（長文は450字から）で止まった。"""
    rows = "\n".join(f"・{n}の先物：+0.27%／資金調達率 年率-3.6%（ショートが払う側）" for n in ("S&P500", "ナスダック100", "半導体ブル3倍（SOXL）"))
    text = ("【夕方の数字】S&P500の先物（$SP500）は24時間で+0.27%。\n\nHyperliquidで24時間動く先物を並べると（日本時間18:19時点）\n\n"
            + rows + "\n・ビットコイン：+1.18%／資金調達率 年率+11.0%（ほぼ釣り合い）\n・ドル円：1ドル＝162.62円（24時間で-0.09%・円高）\n\n"
            "資金調達率は、先物の買い手と売り手のあいだでやり取りする手数料。マイナスならショート（下がると見る人）が、プラスならロング（上がると見る人）が払う。\n"
            "個人的には、S&P500の先物の資金調達率がこの先どちらに傾くかが気になる。")
    assert 300 < len(text) < 450
    d = {"id": "20261229-1830-3", "slot_key": "20261229-1830", "topic_key": "card:1830", "format": "long", "text": text}
    assert not any("短すぎる" in e for e in pipeline.publish_text_problems(d))
    # 枠の min_chars（0730 は350字）も投稿直前に効く。長文の普通の原稿は450字未満で止まる
    assert not any("短すぎる" in e for e in pipeline.publish_text_problems({**d, "slot_key": "20261229-0730", "topic_key": "stock:NVDA:big_move", "text": "あ" * 360}))
    assert any("短すぎる" in e for e in pipeline.publish_text_problems({**d, "slot_key": "20261229-1215", "topic_key": "stock:NVDA:big_move", "text": "あ" * 360}))


def test_schedule_fact_does_not_license_record_words_and_high_needs_period():
    """12/29 21:31: FOMC議事録の予定（説明に「何が話し合われたかの記録」）を添えた長文が「かつてないほどのマイナス」で通り、
    「10/28以降で最も高い終値」を「最高値圏を更新」と書いた。削除"""
    from aiedit import checks
    ev = {"id": "f1", "kind": "hl", "category": "breaking_news", "key": "event:fomc-minutes",
          "summary": "米FOMCの議事録の公開が日本時間12/31(木)午前4時に予定されている（会合で何が話し合われたかの記録）。結果はまだ出ていない。",
          "fields": {"headline": "米FOMCの議事録の公開は日本時間12/31(木)午前4時"}}
    hl = {"id": "f44", "kind": "hl", "category": "hip3_top", "fields": {"coin": "SKHX", "funding_annual": "-198.3%"}}
    st = {"id": "f38", "kind": "stock", "category": "streak", "summary": "【記録】AVGO 10/28以降で最も高い終値",
          "fields": {"symbol": "AVGO", "range_note": "10/28以降で最も高い終値", "asof": "米国12/28(月)終値"}}
    facts = {"f1": ev, "f44": hl, "f38": st}
    errs = checks.check_template("{{f1.headline}}。SKHXの資金調達率は年率{{f44.funding_annual}}というかつてないほどのマイナス。", facts)
    assert any("記録的・歴史的" in e for e in errs)
    errs = checks.check_template("$AVGOが最高値圏を更新（{{f38.asof}}）。", facts)
    assert any("最高値・高値を更新" in e for e in errs)
    assert not any("最高値・高値を更新" in e for e in checks.check_template("$AVGOは{{f38.range_note}}（{{f38.asof}}）で、10/28以降の高値を更新。", facts))


def test_traders_card_is_second_fallback_for_evening_slots(monkeypatch):
    """12/29 20時半: AIの原稿が全案破棄され、数字の並びも18:24の『夕方の数字』と類似で出せず枠を落とした。
    夜の枠の2つ目の予備は、上位トレーダーの集計の並び（人数だけ・個人やアドレスは出さない）。"""
    from aiedit import checks
    def sm(fid, coin, ln, sn):
        tot = ln + sn
        return {"id": fid, "kind": "hl", "category": "smart_money", "key": f"traders:{coin}:bias",
                "source": {"name": "Hyperliquid公開ランキング・ポジション", "url": "https://app.hyperliquid.xyz/leaderboard"},
                "fields": {"coin": coin, "top_n": "37人", "cohort": "安定上位トレーダー", "cohort_rule": "60日以上プラス・直近1週間に売買あり",
                           "holders": f"{tot}人", "long_n": f"{ln}人", "short_n": f"{sn}人", "long_ratio": f"{ln / tot * 100:.0f}%",
                           "asof": "日本時間12/29(火) 19:36時点", "venue": "Hyperliquid"}}
    facts = {"f1": sm("f1", "BTC", 2, 13), "f2": sm("f2", "ETH", 1, 10), "f3": sm("f3", "HYPE", 1, 3)}
    slot = pipeline.pick_slot("2030")
    tmpl, used = pipeline.traders_card(slot, facts)
    assert checks.check_template(tmpl, used) == []
    text = checks.render(tmpl, used)
    assert text.startswith("【上位トレーダーの構え】ビットコインを持っている安定上位トレーダー15人は、買い2人・売り13人。")
    assert "0x" not in text
    assert pipeline.publish_text_problems({"text": text, "topic_key": "card:traders", "format": "long", "slot_key": "20261229-2030"}) == []
    # 生成の流れ: 数字の並びが出せないとき（夕方の数字と類似）に、上位トレーダーの並びに替わる
    monkeypatch.setattr(pipeline, "numbers_card_draft", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "month_card_draft", lambda *a, **k: None)
    d = pipeline.traders_card_draft(slot, "20261229-2030", 1, facts)
    assert d and d["topic_key"] == "card:traders"


def test_weekday_evening_long_slot_is_three_numbers_series():
    """12/30 3時〜試み（判定 1/13）: 平日20時台の長文を『今夜の米国株で見る3つの数字』に。12/25〜の見出しつきの並び
    （けさの数字266・週明けに見る3つの数字208・夕方の数字191）が、問いの長文（115・67・97）より伸びた。2択は外した。"""
    slot = pipeline.pick_slot("2030")
    assert slot["kind"] == "hl" and slot.get("min_chars") == 300
    assert "【今夜の米国株で見る3つの数字】" in slot["theme"] and "あなたはどっち" not in slot["theme"]
    short = pipeline.short_fallback_slot(slot)
    assert "【" not in short["theme"]
    # 1/1 14時〜（判定 1/13）: 見出しだけの1行目は通さない（12/30 20:35 40表示）。見出しの後ろ、同じ1行目に名前と数字
    t = "【今夜の米国株で見る3つの数字】\n\n① S&P500の先物は24時間で+0.2%。\n② SOXLの先物は+8.8%。"
    assert checks.weak_lead_errors(t, "hl:xyz:SP500:hip3_top")
    ok = "【今夜の米国株で見る3つの数字】いちばん動いたのはSOXLの先物の+8.8%。\n\n① S&P500の先物は24時間で+0.2%。"
    assert checks.weak_lead_errors(ok, "hl:xyz:SOXL:hip3_top") == []
    t2 = "【今夜の米国株は休場。それでも見る3つの数字】S&P500の先物は24時間で+0.2%。\n\n① …"
    assert checks.weak_lead_errors(t2, "hl:xyz:SP500:hip3_top") == []
    assert "の見出しだけ。" not in slot["theme"] and "同じ1行目" in slot["theme"]
    # 日曜の『週明けに見る3つの数字』は判定 1/10 まで見出しだけでよい
    assert checks.weak_lead_errors("【週明けに見る3つの数字】\n\n① S&P500の先物は24時間で+0.2%。", "hl:xyz:SP500:hip3_top") == []


def test_several_new_markets_at_once_are_not_single_listing():
    """12/29 05:08・05:16: trade[XYZ] が非上場企業の無期限先物をまとめて上場（COGNITION・REVOLUT・PERP・SSI・CRUSOE・THINK）。
    オンチェーンで報道の11時間前に見つけたのに、名前が「」で並んだ見出しを「1銘柄の上場」として出さなかった。"""
    from aiedit import news_watch as nw
    for h in ("Hyperliquid、新市場「xyz:CRUSOE」「xyz:SSI」「xyz:THINK」「xyz:PERP」の無期限先物を上場",
              "Hyperliquid、新市場「xyz:REVOLUT」「xyz:COGNITION」の無期限先物を上場"):
        assert nw.single_hl_listing({"headline": h, "summary_ja": "", "importance": 4}) is False
    assert nw.single_hl_listing({"headline": "Hyperliquid、新市場「xyz:AMD」の無期限先物を上場", "summary_ja": "", "importance": 4}) is True
    # Worker も、同じ回に増えた2つ以上の市場を1件にまとめて送る
    src = open("worker/src/index.js", encoding="utf-8").read()
    assert "銘柄まとめて取引できるようになった" in src


def test_pending_unverified_stories_are_given_to_triage(isolated, monkeypatch):
    """12/29 18:45 UTC 株式Perpの差し止め（重要度5）: 1社目の報道で裏取り待ちにしたのに、次の見張りでAIが別の story_key を付け、
    2社目以降（The Block・CoinDesk）と合わせて数えられず、投稿が約1時間半遅れた。裏取り待ちの話題をAIに渡して同じ key にまとめさせる。"""
    from aiedit import news_watch as nw, store
    store.write_json("news/stories.json", {
        "us-court-halts-stock-perpetuals": {"at": "2026-10-26T01:00:00+00:00", "notified": True,
                                            "headline": "米裁判所、コインベース等の株無期限先物の停止を命令", "sources": ["bloomingbit"]},
        "old-story": {"at": "2026-10-25T01:00:00+00:00", "notified": True, "headline": "古い話", "sources": ["x"]},
        "posted": {"at": "2026-10-26T01:00:00+00:00", "notified": True, "posted_or_queued": True, "headline": "投稿済み", "sources": ["x"]}})
    pend = nw.pending_stories()
    assert [p["story_key"] for p in pend] == ["us-court-halts-stock-perpetuals"]
    seen = {}
    def fake(system, user, **k):
        seen["payload"] = json.loads(user)
        seen["system"] = system
        return {"stories": []}
    monkeypatch.setattr(nw.llm, "generate_json", fake)
    nw.triage([{"title": "Judge halts CFTC approval of single-stock perpetual futures", "source": "The Block"}], [], None)
    assert seen["payload"]["pending_stories"][0]["story_key"] == "us-court-halts-stock-perpetuals"
    assert "pending_stories" in seen["system"]
    # 前の見張りの報道と合わせて数える（同じ key なら2社になる）
    s = {"story_key": "us-court-halts-stock-perpetuals", "sources": ["The Block"], "headline": "米裁判所、株式Perpを差し止め"}
    nw.accumulate_sources(s, store.read_json("news/stories.json")["us-court-halts-stock-perpetuals"])
    assert set(s["sources"]) == {"bloomingbit", "The Block"}


def test_note_theme_override_for_big_event_day(monkeypatch):
    """12/30（水）の記事は、前夜の「米裁判所が株式Perpを差し止め」を入口にした検索される疑問の記事にする（その日だけ）。"""
    from aiedit import note_article
    assert "株式Perp" in note_article.THEME_OVERRIDES["2026-12-30"]
    import inspect
    assert "THEME_OVERRIDES.get" in inspect.getsource(note_article.write)


def test_soxl_is_not_nvidia_and_same_coin_two_changes_is_error():
    """12/30 note記事: SOXL を「エヌビディアのブル型3倍ETF」と書き、BTC の騰落率をタイトルで+0.23%・本文で-1.78% と2つ書いた。"""
    from aiedit import checks, collect_hyperliquid as ch
    assert "半導体株指数" in ch.ETF_WHAT["SOXL"]
    f = lambda fid, coin, v, cat="hip3_top", kind="hl": {"id": fid, "kind": kind, "category": cat, "summary": coin,
                                                         "fields": {"coin": coin, "change_pct": v, "price": "$1"}}
    facts = {"f1": f("f1", "BTC", "+0.23%", "market"), "f2": f("f2", "BTC", "-1.78%", "volume_top"),
             "f3": f("f3", "BTC", "+3.10%", "week_change"), "f4": f("f4", "SOXL", "-7.09%")}
    errs = checks.check_template("BTCは{{f1.change_pct}}。BTCは24時間で{{f2.change_pct}}。", facts)
    assert any("同じ銘柄（BTC）" in e for e in errs)
    # 1週間の変化と24時間の変化は別のもの
    assert not any("同じ銘柄" in e for e in checks.check_template("BTCは24時間で{{f2.change_pct}}、1週間で{{f3.change_pct}}。", facts))
    assert any("SOXL" in e for e in checks.check_template("エヌビディアのブル型3倍ETFに対応するSOXLは{{f4.change_pct}}。", facts))
    assert not any("SOXL" in e for e in checks.check_template("半導体株指数の3倍に連動するSOXLの先物は{{f4.change_pct}}。", facts))


def test_slot_override_for_one_day_changes_theme_and_kind(isolated, monkeypatch):
    """data/slot_overrides.json の日付と枠のidが合う日だけ、枠の形（テーマ・材料の種類）を変える（12/30 昼の『3つの疑問』）。"""
    from aiedit import pipeline, store
    store.write_json("slot_overrides.json", {"2026-10-26": {"1215": {"kind": "hl", "theme": "3つの疑問に答える"}}})
    seen = {}
    def fake_collect(kind, **k):
        seen["kind"] = kind
        return []
    monkeypatch.setattr(pipeline, "collect", fake_collect)
    monkeypatch.setattr(pipeline, "us_close_stale", lambda *a, **k: False)
    try:
        pipeline.generate("1215", force=True)
    except Exception:
        pass
    assert seen.get("kind") == "hl"
    store.write_json("slot_overrides.json", {"2026-10-27": {"1215": {"kind": "hl", "theme": "x"}}})
    seen.clear()
    try:
        pipeline.generate("1215", force=True)
    except Exception:
        pass
    assert seen.get("kind") == "stock"


def test_template_card_fills_aliases_from_facts_and_news(isolated):
    """その日だけの定型（slot_overrides.json の template）: 別名の差し込みを材料に置き換え、数字は材料だけから出す。
    速報は通常の枠で使い終えていても news_facts.json から読む。材料がそろわなければ使わない（AIの原稿に戻る）。"""
    from aiedit import pipeline, store, checks
    store.write_json("news_facts.json", [{"key": "news:x-ruling", "status": "posted", "summary": "判決", "fields": {"headline": "判決"},
                                          "source": {"name": "報道", "url": ""}, "asof": "2026-10-26T00:00:00+00:00",
                                          "expires_at": "2026-10-27T00:00:00+00:00"}])
    facts = {"f1": {"id": "f1", "key": "hl:HYPE:volume_top", "kind": "hl", "category": "volume_top", "summary": "HYPE",
                    "fields": {"coin": "HYPE", "change_pct": "-6.03%", "asof_short": "09:31時点"}, "source": {"name": "Hyperliquid", "url": ""}}}
    slot = {"id": "1215", "time": "12:26", "theme": "t", "format": "long", "kind": "hl",
            "template": "【1分でわかる】コインベースなどが止まった。{{n.headline}}。HYPEは24時間で{{h.change_pct}}。",
            "template_facts": {"n": "news:x-ruling", "h": "hl:HYPE:"}}
    tmpl, usable = pipeline.template_card(slot, facts)
    assert "{{f1.change_pct}}" in tmpl and "{{f900.headline}}" in tmpl
    assert "-6.03%" in checks.render(tmpl, usable)
    assert pipeline.template_card({**slot, "template_facts": {"h": "hl:SOL:"}}, facts) is None


def test_news_lead_names_the_big_player_without_filler():
    """12/30 5:25「これ、株式Perp市場の根幹を揺るがすニュースじゃん。」（見出しにコインベース）は8時間で32表示。
    速報が主役の投稿の1行目は、雑談の入りを使わず、見出しにある大きな名前から書く。"""
    from aiedit import checks
    facts = {"f1": {"id": "f1", "kind": "news", "category": "breaking_news", "summary": "判決",
                    "fields": {"headline": "米裁判所、株式無期限先物の承認に差し止め命令 Kalshiやコインベースの提供に影響"}},
             "f2": {"id": "f2", "kind": "hl", "category": "volume_top", "summary": "HYPE", "fields": {"coin": "HYPE", "change_pct": "-6.0%"}}}
    bad = "これ、株式Perp市場の根幹を揺るがすニュースじゃん。\n\n{{f1.headline}}。"
    assert any("雑談の入り" in e for e in checks.news_lead_errors(bad, facts))
    noname = "株式Perpに大きな動き。\n\n{{f1.headline}}。"
    assert any("コインベース" in e for e in checks.news_lead_errors(noname, facts))
    good = "【速報】コインベースなどの株式Perpが、米裁判所の命令でストップ。\n\n{{f1.headline}}。"
    assert checks.news_lead_errors(good, facts) == []
    # 速報が後ろの段落で触れられるだけの通常の投稿には当てはめない
    normal = "HYPEは24時間で{{f2.change_pct}}。\n\n数字を見る。\n\n背景。\n\n{{f1.headline}}。"
    assert checks.news_lead_errors(normal, facts) == []


def test_worker_watches_exchange_deals_and_regulator_decisions():
    # 12/30 12:00 韓国がネイバーのアップビット運営会社の買収を認めず: 検索語がなく見張りが拾えなかった
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    block = src.split("const NEWS_QUERIES")[1].split("];")[0]
    assert "Upbit" in block and "takeover" in block and "アップビット" in block and "認めず" in block


def test_incident_record_story_is_checked_against_earlier_english_reports(monkeypatch, isolated):
    """12/30 15:51「北朝鮮の2026年暗号資産盗難額、過去最高の70億ドル」: story_key の record で英語の照合を飛ばし、
    4:27 から報じられていた話を11時間後に【速報】で出した。事件の累計の記録は値動きの記録ではないので照合する。"""
    from aiedit import news_watch as nw
    from datetime import timedelta
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(hours=4)).isoformat()
    monkeypatch.setattr(nw.sources, "news_items", lambda q, w, lang="en": [
        {"title": "Seoul accuses North Korea of US$7b crypto heist spree, including Binance hack", "published": old, "source": "Malay Mail"}])
    story = {"story_key": "north-korea-record-7b-crypto-theft-2026", "headline": "北朝鮮の2026年暗号資産盗難額、過去最高の70億ドルに到達"}
    assert nw._reported_earlier_en(story)
    # 値動きの記録（新しい最高値）は、前にも似た見出しがあって当然なので照合しない
    assert not nw._reported_earlier_en({"story_key": "hype-record-high-price-surge", "headline": "HYPEが最高値"})


def test_worker_watches_big_semiconductor_deals():
    # 12/30 17:11 SKハイニックスがASMLから約69億ドルの装置を購入へ: 見張りの検索語になく、点検が手動で出した
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    block = src.split("const NEWS_QUERIES")[1].split("];")[0]
    assert "SK Hynix" in block and "ASML" in block and "billion" in block


def test_daily_numbers_card_passes_next_day_and_leads_with_fresh_mover(isolated):
    """12/30 18時『夕方の数字』: 形が同じなので前日の回と類似度0.96で破棄、$SP500 は午前に出していたので主役も破棄された。
    定番の過去の回とは比べず、1行目は直近18時間に主役にしていない、いちばん動いた名前にする。"""
    from aiedit import checks, store
    from aiedit.common import settings
    facts = {"f1": _card_fact("f1", "xyz:SP500", "-0.12%", "-29.1%"), "f2": _card_fact("f2", "xyz:XYZ100", "-0.25%", "+5.5%"),
             "f3": _card_fact("f3", "xyz:SOXL", "-2.78%", "+40.1%"), "f4": _card_fact("f4", "BTC", "+1.34%", "+11.0%", market="暗号資産")}
    slot = next(s for s in settings()["slots"] if s["id"] == "1830")
    tmpl, used = pipeline.numbers_card(slot, facts)
    yesterday = checks.render(tmpl, used)
    assert yesterday.split("\n")[0].count("$SOXL") == 1  # いちばん動いた名前
    from datetime import timedelta
    from aiedit.common import now_utc
    store.record_post({"draft_id": "x-1830", "topic_key": "card:1830", "text": yesterday,
                       "posted_at": (now_utc() - timedelta(hours=24)).isoformat(), "posted_at_jst": "2026-12-29 18:24"})
    store.record_post({"draft_id": "x-1000", "topic_key": "hl:xyz:SOXL", "text": "SOXL（$SOXL）の先物は…",
                       "posted_at": (now_utc() - timedelta(hours=8)).isoformat(), "posted_at_jst": "2026-12-30 10:43"})
    facts["f1"]["fields"]["change_pct"] = "+0.40%"
    tmpl, used = pipeline.numbers_card(slot, facts)
    today = checks.render(tmpl, used)
    assert "$SOXL" not in today.split("\n")[0] and "$BTC" in today.split("\n")[0]  # 午前に出したSOXLは避け、次に動いたBTC
    assert not any("類似" in e for e in checks.check_text(today, "card:1830", "long"))
    assert any("類似" in e for e in checks.check_text(today, "hl:BTC", "long"))  # 定番以外は今までどおり比べる


def test_post_does_not_label_news_as_good_or_bad(isolated):
    # 12/30 20:35「装置の大量調達という好材料の裏で、ショートがコストを払って」: 出来事の良し悪しは材料にない
    from aiedit import checks
    bad = "SKハイニックスの資金調達率は年率-57.2%。装置の大量調達という好材料の裏で、ショートがコストを払ってる。"
    assert any("好材料" in e for e in checks.check_text(bad, "hl:xyz:SKHX", "short"))
    ok = "SKハイニックスの資金調達率は年率-57.2%。装置の購入の発表のあとも、ショートがコストを払ってる。"
    assert not any("好材料" in e for e in checks.check_text(ok, "hl:xyz:SKHX", "short"))


def test_second_day_template_uses_its_own_topic(isolated, monkeypatch):
    """12/30 23時の年末年始の休みの定型: 昼の『1分でわかる』（card:qa）と同じ話題の名前だと「24時間以内に投稿済み」で使えなかった。
    card_kind で話題の名前を分ける。"""
    from aiedit import pipeline, checks
    seen = []
    monkeypatch.setattr(checks, "check_text", lambda text, topic, fmt: seen.append(topic) or [])
    monkeypatch.setattr(checks, "check_template", lambda tmpl, usable: [])
    built = ("年末年始の休み", {})
    pipeline.template_problems({"id": "2300", "card_kind": "holidays"}, built)
    pipeline.template_problems({"id": "1215"}, built)
    assert seen == ["card:holidays", "card:qa"]


def test_two_word_incident_key_is_checked_against_recent_reports(monkeypatch, isolated):
    """12/30 23:55 ビットテンサー（tao-hack-36m）: 18:10 から報じられていたが、key が2語（36m は数字で外す）なので英語の照合を飛ばしていた。"""
    from aiedit import news_watch as nw
    from datetime import timedelta
    from aiedit.common import now_utc
    calls = []

    def items(q, w, lang="en"):
        calls.append(w)
        return [{"title": "Bittensor (TAO) Hack: 195,014 TAO Drained via Its Own Quantum-Safe Keys",
                 "published": (now_utc() - timedelta(hours=6)).isoformat()}]
    monkeypatch.setattr(nw.sources, "news_items", items)
    assert nw._reported_earlier_en({"story_key": "tao-hack-36m", "headline": "ビットテンサー（TAO）で3600万ドルのハッキング被害"})
    assert calls == ["when:2d"]  # 同じ名前の古い別の事件（数日前）とは取り違えない
    # 出たばかり（1時間前）なら新しい出来事
    monkeypatch.setattr(nw.sources, "news_items", lambda q, w, lang="en": [
        {"title": "Bittensor TAO hack drains $36 million", "published": (now_utc() - timedelta(hours=1)).isoformat()}])
    assert not nw._reported_earlier_en({"story_key": "tao-hack-36m", "headline": "ビットテンサーでハッキング"})


def test_breaking_news_without_market_chart_gets_headline_card():
    """12/31〜試み: 市場の図がない速報（12/30 14:16 ネイバー×アップビット・図なしで10表示）にも、見出しの図を付ける。"""
    from aiedit import charts
    fact = {"id": "f1", "kind": "news", "category": "breaking_news", "refresh": None,
            "fields": {"headline": "韓国の公正取引委員会、ネイバーによるアップビット運営会社ドゥナムの買収を認めず（約113億ドル規模）"},
            "source": {"name": "The Korea Times・KED Global・朝鮮日報", "url": ""}}
    png = charts.build_for_draft({"topic_key": "news:korea-blocks-naver", "facts": [fact]}, [])
    assert png and png[1:4] == b"PNG"
    # 速報でない投稿は、これまでどおり図なし（材料に速報があっても見出しの図は付けない）
    assert charts.build_for_draft({"topic_key": "card:qa", "facts": [fact]}, []) is None
    assert charts._wrap_ja(fact["fields"]["headline"], 22)[:2] == ["韓国の公正取引委員会、ネイバーによる", "アップビット運営会社ドゥナムの買収を"]


def test_year_changes_are_computed_from_daily_candles(monkeypatch):
    """12/31〜試み『1年の成績表』: 1年の値動きは外部の記事の数字ではなく、Hyperliquid の日足（1/1の始値）から計算する。
    年初の日足がない銘柄（年の途中に上場）は出さない。図も作る。"""
    from aiedit import collect_hyperliquid as ch, charts, checks
    from datetime import datetime, timezone
    start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    mk = lambda c, mark: {"coin": c, "dex": "", "mark": mark, "change_pct": -1.0, "oi_usd": 1e9, "vol_usd": 1e9, "funding_annual_pct": 11.0}
    monkeypatch.setattr(ch, "fetch_markets", lambda: [mk("BTC", 48600.0), mk("NEW", 2.0)])
    monkeypatch.setattr(ch, "candles", lambda coin, s, e, interval="1h": (
        [{"t": start, "o": "94000"}] if coin == "BTC" else [{"t": start + 200 * 86400 * 1000, "o": "1"}]))
    out = ch.year_changes(("BTC", "NEW"), year=2026)
    assert [f["fields"]["coin"] for f in out] == ["BTC"]
    f = out[0]
    assert f["fields"]["year_change_pct"] == "-48.30%" and f["fields"]["price_start"] == "$94,000" and f["refresh"] is None
    f["id"] = "f1"
    assert checks.conflicting_changes("{{f1.year_change_pct}}", {"f1": f}) == []
    png = charts.build_for_draft({"topic_key": "card:year", "facts": [f]}, [])
    assert png and png[1:4] == b"PNG"


def test_fed_minutes_are_confirmed_by_official_feed_and_held_events_are_rechecked():
    """12/31 4:00 FOMC議事録: Worker は FRB の公式の RSS で「FOMC statement」しか見ておらず、議事録の公開を公式として数えなかった。
    最初の回で「1社だけ」と保留した発表は、後の回で「扱った」と飛ばされ、Reuters・CNBC が出ても裏取りされなかった（点検が6時台に手動で出した）。"""
    from pathlib import Path
    from aiedit import news_watch
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    titles = src.split("const FED_TITLES")[1].split("\n")[0]
    assert '"fed-minutes-"' in titles and "Minutes of the Federal Open Market Committee" in titles
    ev = src.split("async function eventResults")[1].split("\nasync function ")[0]
    assert 'startsWith("fed-minutes-")' in ev and "fedStatements(at, e.key)" in ev
    held = {"fed-minutes-2026-12": {"at": "2026-12-30T19:08:00+00:00", "notified": True, "sources": ["FourWeekMBA"]}}
    assert not news_watch.event_done("fed-minutes-2026-12", {}, held)  # 保留しただけ → 次の回でもう一度裏取りする
    posted = {"fed-minutes-2026-12": {"posted_or_queued": True, "posts": 1}}
    assert news_watch.event_done("fed-minutes-2026-12", {}, posted)
    assert news_watch.event_done("fed-minutes-2026-12", {"fed-minutes-2026-12": {}}, {})  # 点検が手で入れた


def test_macro_release_is_not_written_as_cause_of_24h_move(isolated):
    # 12/31 6:16 FOMC議事要旨の速報: 「…を受けて、$SOXLの先物がえぐい。価格は-4.85%」（24時間の数字の大半は発表より前）→ 削除
    from aiedit import checks
    bad = ("「米FOMC議事要旨：ほぼすべての参加者が「さらなる利上げが適切」と判断（12月の会合）」を受けて、Hyperliquidの$SOXLの先物がえぐい。\n\n"
           "価格は-4.85%だけど、建玉が+27.7%と急増してる。")
    assert any("受けて" in e for e in checks.check_text(bad, "news:fed-minutes-2026-12", "short"))
    ok = ("【速報】米FOMC議事要旨：ほぼすべての参加者が、さらなる利上げが適切と判断（12月の会合）。\n\n"
          "Hyperliquidの$SOXLの先物は24時間で-4.85%、建玉は+27.7%。")
    assert not any("受けて" in e for e in checks.check_text(ok, "news:fed-minutes-2026-12", "short"))
    # 会社の決算と、その会社の先物は別（この形は対象外）
    earn = "【速報】マイクロン、売上高が過去最高。好決算を受けてHyperliquidの$MU先物市場も動いてる。"
    assert not any("受けて" in e for e in checks.check_text(earn, "news:mu-earnings", "short"))


def test_calendar_fact_lists_official_dates_and_draws_a_table(isolated):
    """12/31〜試み『1月、市場が動く日』: 公式の予定表（events.json）の日付だけで一覧を作り、図も表にする。
    2か月の投稿は保存がほぼ0。読み終えて手元に残る一覧を出す（数字・日付は材料から。AIに書かせない）。"""
    from datetime import datetime, timezone
    from aiedit import charts, events, store
    store.write_json("events.json", [
        {"key": "us-jobs-2026-12", "name": "米国の12月の雇用統計の発表", "at": "2027-01-08T22:30:00+09:00"},
        {"key": "us-cpi-2026-12", "name": "米国の12月の消費者物価指数（CPI）の発表", "at": "2027-01-13T22:30:00+09:00"},
        {"key": "boj-2027-01", "name": "日銀の金融政策決定会合の結果発表", "at": "2027-01-22T12:00:00+09:00",
         "when": "日本時間1/22(金)の会合2日目の終了後（時刻は決まっていない）"},
        {"key": "fomc-2027-01", "name": "米FOMCの結果発表", "at": "2027-01-28T04:00:00+09:00"},
        {"key": "fomc-2027-03", "name": "米FOMCの結果発表", "at": "2027-03-18T03:00:00+09:00"}])
    f = events.calendar_fact(datetime(2026, 12, 31, 1, 0, tzinfo=timezone.utc))
    assert f["category"] == "calendar" and f["fields"]["month"] == "1月" and f["fields"]["count"] == "4つ"
    lines = f["fields"]["list"].split("\n")
    assert lines[0] == "・1/8(金) 午後10:30　米国の12月の雇用統計"
    assert lines[2] == "・1/22(金) 時刻は未定　日銀の金融政策決定会合"
    assert lines[3] == "・1/28(木) 午前4:00　米FOMC（政策金利の決定）"
    png = charts.build_for_draft({"facts": [f], "topic_key": "card:calendar"})
    assert png and png[1:4] == b"PNG"
    assert events.calendar_fact(datetime(2027, 1, 20, tzinfo=timezone.utc)) is None  # 3つに満たなければ作らない


def test_period_changes_since_holiday_start(monkeypatch):
    """1/4〜試み『休み明けの数字』: 大納会のあと（12/30 15:30）から今までの値動きを、Hyperliquid の15分足から計算する。
    始まりの時刻から30分以内の足がない銘柄は出さない。期間の数字は24時間の騰落率と別のもの（対比のチェックで止めない）。図も作る。"""
    from aiedit import collect_hyperliquid as ch, charts, checks
    from datetime import datetime, timezone
    start = datetime(2026, 12, 30, 6, 30, tzinfo=timezone.utc)
    t0 = int(start.timestamp() * 1000)
    mk = lambda c, mark, dex="": {"coin": c, "dex": dex, "mark": mark, "change_pct": -1.0, "oi_usd": 1e9, "vol_usd": 1e9,
                                  "funding_annual_pct": 5.5}
    monkeypatch.setattr(ch, "fetch_markets", lambda: [mk("xyz:SP500", 6800.0, "xyz"), mk("BTC", 51000.0), mk("xyz:LATE", 2.0, "xyz")])
    monkeypatch.setattr(ch, "candles", lambda coin, s, e, interval="1h": (
        [{"t": t0 - 900000, "o": "1"}, {"t": t0, "o": "6900"}] if coin == "xyz:SP500"
        else [{"t": t0, "o": "48000"}] if coin == "BTC" else [{"t": t0 + 3 * 3600000, "o": "1"}]))
    out = ch.period_changes(["xyz:SP500", "BTC", "xyz:LATE"], start, "12/30(水)15:30")
    assert [f["key"] for f in out] == ["hl:xyz:SP500:period_change", "hl:BTC:period_change"]
    sp = out[0]
    assert sp["fields"]["period_change_pct"] == "-1.45%" and sp["fields"]["price_start"] == "$6,900"
    assert sp["fields"]["period_start"] == "12/30(水)15:30" and sp["refresh"] is None
    sp["id"], out[1]["id"] = "f1", "f2"
    assert checks.conflicting_changes("{{f1.period_change_pct}} {{f1.change_pct}}", {"f1": sp}) == []
    png = charts.build_for_draft({"topic_key": "card:holiday_return", "facts": out}, [])
    assert png and png[1:4] == b"PNG"


def test_night_2300_lead_ends_with_a_human_reaction():
    """12/31 14時〜試み: 平日23時の枠は、1行目を数字のあと中の人の短い反応で締める（くだけた1行目はプロフィールのクリックが約4倍）。"""
    from aiedit import pipeline
    slot = {"id": "2300"}
    assert pipeline.reaction_lead_errors(slot, "hl:xyz:SP500:hip3_top", "🇺🇸今夜の米国株、S&P500の先物が24時間で-0.85%と冷えてるのが気になる。\n\n本文")  == []
    assert pipeline.reaction_lead_errors(slot, "hl:xyz:SOXL:big_move", "🇺🇸今夜の米国株、SOXLの先物が24時間で+9.35%ってえぐいな。") == []
    assert pipeline.reaction_lead_errors(slot, "hl:xyz:COIN:oi_change", "🇺🇸今夜の米国株、コインベース（$COIN）の先物で建玉が24時間で-29.2%。\n\n本文")
    assert pipeline.reaction_lead_errors({"id": "1000"}, "hl:x", "ナスダック100先物は24時間で-0.88%。") == []
    assert pipeline.reaction_lead_errors(slot, "news:x", "【速報】…") == []
    assert pipeline.reaction_lead_errors(slot, "card:holidays", "🇺🇸今夜の米国株はふつうに開く。") == []


def test_nikkei_future_is_always_material_and_priced_in_yen(monkeypatch):
    """12/31 18時〜試み: 日経225の先物（xyz:JP225）を順位に関係なく材料に入れる（日本の読み手に一番通じる名前・東証が休みでも動く）。
    価格は指数の値（円）なので「$」を付けない（11/24 の材料で $57,573 と書かれていた）。"""
    from aiedit import collect_hyperliquid as ch
    m = {"coin": "xyz:JP225", "dex": "xyz", "mark": 60755.4, "change_pct": 0.42, "oi_usd": 1.6e6, "vol_usd": 5e6, "funding_annual_pct": 3.1}
    assert ch.price_text(m, m["mark"]) == "60,755円"
    f = ch._fact(m, "hip3_top", "x")
    assert f["fields"]["price"] == "60,755円" and f["fields"]["name"] == "日経225の先物" and "日本の株価指数" in f["fields"]["market"]
    from aiedit import charts
    assert charts._price(60755.4, True) == "60,755円" and charts._price(60755.4) == "$60,755"


def test_daily_series_card_waits_12_hours_not_24():
    # 12/31 18:11『夕方の数字』: 前日の出し直しが19:17だったため「同じ話題を24時間以内に投稿済み」で見送りになった
    from aiedit import checks
    assert checks.topic_cooldown_hours("card:1830") == 12
    assert checks.topic_cooldown_hours("card:qa") == checks.settings()["limits"]["same_topic_cooldown_hours"]


def test_poll_post_and_result_fact(monkeypatch):
    """12/31 21時〜試み（判定 1/8）: 投票の投稿。2か月で返信・いいね・保存がほぼ0で、読み手が参加できる投稿が1本もなかった。
    選択肢はXの決まり（2〜4個・25文字まで）と本文と同じ数字・禁止語の確認を通す。画像は付けない（投票と一緒に付けられない）。
    結果は24時間後の記録（metrics.json・読み取りは増やさない）から材料にし、票数・割合は差し込みだけで書く。"""
    from datetime import datetime, timezone
    from aiedit import xapi, store
    assert pipeline.poll_problems({"options": ["S&P500", "オルカン（全世界株）", "ナスダック100", "個別株・そのほか"]}) == []
    assert pipeline.poll_problems({"options": ["S&P500"]})  # 1個だけ
    assert pipeline.poll_problems({"options": ["上がる", "3万円まで"]})  # データ以外の数字
    assert pipeline.poll_problems({"options": ["あ" * 26, "い"]})
    sent = {}

    class R:
        status_code = 201
        text = ""
        def json(self):
            return {"data": {"id": "1"}}
    monkeypatch.setattr(xapi.requests, "post", lambda url, json=None, **k: sent.update(json) or R())
    monkeypatch.setattr(xapi, "_auth", lambda: None)
    assert xapi.post("本文", media_ids=["m"], poll={"options": ["a", "b"], "minutes": 1440}) == "1"
    assert sent["poll"] == {"options": ["a", "b"], "duration_minutes": 1440} and "media" not in sent
    posts = [{"tweet_id": "9", "draft_id": "20270101-1000-1", "posted_at": "2027-01-01T01:17:00+00:00", "text": "x", "poll": ["a", "b"]}]
    monkeypatch.setattr(store, "posts", lambda include_deleted=False: posts)
    monkeypatch.setattr(store, "read_json", lambda name, default=None: {"9": {"24h": {"poll": [
        {"label": "S&P500", "votes": 3}, {"label": "オルカン（全世界株）", "votes": 9}]}}} if name == "metrics.json" else default)
    f = pipeline.poll_result_fact(datetime(2027, 1, 2, 9, tzinfo=timezone.utc))
    assert f["fields"]["top"] == "オルカン（全世界株）" and f["fields"]["top_pct"] == "75%" and f["fields"]["total"] == "12票"
    assert f["fields"]["list"].split("\n")[0] == "・オルカン（全世界株）　75%（9票）" and f["fields"]["date"] == "1/1"
    # まだ記録されていなければ材料にしない（いつもどおりAIが書く）
    monkeypatch.setattr(store, "read_json", lambda name, default=None: {} if name == "metrics.json" else default)
    assert pipeline.poll_result_fact(datetime(2027, 1, 2, 9, tzinfo=timezone.utc)) is None


def test_commodity_names_get_no_cashtag():
    # 12/31 23:43「原油先物（$CL）」: $CL はXではコルゲート・パーモリーブの株のキャッシュタグ
    from aiedit import checks
    assert checks.normalize_cashtags("原油先物（$CL）が急伸。$NVDAも") == "原油先物（CL）が急伸。$NVDAも"
    assert checks.normalize_cashtags("金の先物（$GOLD）と$SOXL") == "金の先物（GOLD）と$SOXL"


def test_saturday_morning_is_a_numbers_card_not_compared_with_weekday_cards(monkeypatch):
    # 1/1 0時〜試み: 土曜の朝（中央値45）を『夕方の数字』（中央値232）と同じ数字の並びに。形が同じなので、平日の夕方の回とは類似を比べない
    from aiedit import checks, store
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "0730w")
    assert slot.get("card") and pipeline._card_title(slot) == "【週末の朝の数字】"
    assert ("JP225", "日経225の先物") in pipeline.CARD_NAMES
    monkeypatch.setattr(store, "posts", lambda include_deleted=False: [{"topic_key": "card:1830", "text": "同じ形の文" * 30}])
    assert checks.max_similarity("同じ形の文" * 30, "card:0730w")[0] == 0.0
    assert checks.max_similarity("同じ形の文" * 30, "")[0] > 0.9


def test_weekend_night_is_a_short_post_with_a_human_reaction_lead():
    # 1/1 3時〜試み（判定 1/11）: 週末の夜20時台の長文の考察は 100・231・67・97、クリックは9件で1回。平日23時のくだけた短文の形にする
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "2030w")
    assert pipeline.slot_format(slot) == "short" and slot.get("news_lead") is True
    assert pipeline.reaction_lead_errors(slot, "hl:xyz:SP500:hip3_top", "S&P500の先物が24時間で-1.20%まで売られてるの、気になる。") == []
    assert pipeline.reaction_lead_errors(slot, "hl:xyz:SP500:hip3_top", "S&P500の先物は24時間で-1.20%。\n\n本文")


def test_pending_story_is_searched_again_by_its_own_words(monkeypatch):
    # 1/1 4:15 コインベースの申請を1社だけで保留 → 2社目・3社目の記事は検索に遅れて載り、見張りが拾えなかった
    from aiedit import news_watch, sources
    monkeypatch.setattr(news_watch, "pending_stories", lambda: [
        {"story_key": "coinbase-rule-change-dated-security-futures", "headline": "x", "first_seen_at": "", "sources_so_far": ["Crypto Briefing"]}])
    assert news_watch.pending_queries() == ["coinbase rule"]
    asked = []
    monkeypatch.setattr(sources, "news_items", lambda q, window="when:1d", lang="ja": asked.append((q, window)) or (
        [{"title": "Coinbase Files New Rule After Court Blocks Equity Perpetual Trading", "source": "The Crypto Times"}] if q == "coinbase rule" else []))
    monkeypatch.setattr(news_watch, "_cfg", lambda: {"verify_queries": []})
    got = news_watch._corroborate([{"title": "Coinbase files rule change for dated security futures", "source": "Crypto Briefing"}])
    assert ("coinbase rule", "when:6h") in asked and any(i["source"] == "The Crypto Times" for i in got)


def test_manual_news_fact_marks_the_watchers_held_story_as_posted(monkeypatch):
    # 1/1 6:16 点検が手で出した速報と、見張りが保留していた同じ出来事（別の story_key）の二重投稿を防ぐ
    from aiedit import store
    data = {"news_facts.json": [{"key": "news:a", "status": "pending", "held_key": "watch-key"}],
            "news/stories.json": {"watch-key": {"at": "2026-12-31T19:15:52+00:00", "notified": True, "sources": ["X"]}}}
    monkeypatch.setattr(store, "read_json", lambda name, default=None: data.get(name, default))
    monkeypatch.setattr(store, "write_json", lambda name, obj: data.__setitem__(name, obj))
    pipeline._mark_news_posted({"facts": [{"key": "news:a", "category": "breaking_news"}], "format": "short"})
    assert data["news_facts.json"][0]["status"] == "posted" and data["news/stories.json"]["watch-key"]["posted_or_queued"] is True


def test_holiday_contrast_with_24h_numbers_and_this_years_label(monkeypatch):
    # 1/1 8:02「元日の今日、米国市場は休場だけど、$SOXLの先物は24時間で-4.80%としっかり下げてる」: 24時間には米国12/31の取引時間が入っていた
    from datetime import datetime, timezone
    from aiedit import checks, common
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2026, 12, 31, 23, 2, tzinfo=timezone.utc))
    assert 0 < checks.hours_since_us_close() < 24
    bad = "元日の今日、米国市場は休場だけど、半導体ブル3倍の先物（$SOXL）は24時間で-4.80%としっかり下げてる。\n\n建玉は+22.0%。"
    assert any("前の晩の米国の取引時間" in e for e in checks.check_text(bad, "hl:xyz:SOXL:hip3_top", "short"))
    ok = "元日の今日、米国市場は休場。昨夜の、去年最後の取引をはさんだ24時間で、S&P500の先物は-1.26%。\n\n建玉は+2.0%。"
    assert not any("前の晩の米国の取引時間" in e for e in checks.check_text(ok, "hl:xyz:SP500:hip3_top", "short"))
    fine = "元日の今日、米国市場は休みでも、Hyperliquidの先物は24時間取引できる。S&P500の先物の資金調達率は年率+5.5%。\n\n建玉は+2.0%。"
    assert not any("前の晩の米国の取引時間" in e for e in checks.check_text(fine, "hl:xyz:SP500:hip3_top", "short"))
    # 日曜の夜（金曜の取引の終わりから24時間以上）は対比してよい
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 3, 11, 47, tzinfo=timezone.utc))
    assert checks.hours_since_us_close() > 24
    # 今年・去年の「◯◯◯◯年」は書いてよい（それ以外の年は数字として止める）
    monkeypatch.setattr(common, "now_jst", lambda: datetime(2027, 1, 1, 8, 0, tzinfo=common.JST))
    assert checks.check_template("2026年の最後の終値と2027年の最初の朝。", {}) == []
    assert checks.check_template("2030年までに。", {})


def test_evening_numbers_card_promises_next_morning_only_when_true(monkeypatch):
    # 1/1 9時〜試み: 夕方の数字の最後に「今夜の米国株の終値は、あすの朝の【けさの数字】で出す。」（本当に出る日だけ）
    from datetime import datetime
    from aiedit.common import JST
    assert pipeline.next_morning_numbers(datetime(2027, 1, 5, 18, 20, tzinfo=JST))       # 火曜の夕方 → 水曜の朝
    assert not pipeline.next_morning_numbers(datetime(2027, 1, 8, 18, 20, tzinfo=JST))   # 金曜の夕方 → 土曜の朝（週末の形）
    assert not pipeline.next_morning_numbers(datetime(2026, 12, 31, 18, 20, tzinfo=JST))  # 今夜は元日で休場
    assert not pipeline.next_morning_numbers(datetime(2027, 1, 1, 18, 20, tzinfo=JST))   # 今夜（米国1/1）は休場
    assert pipeline.NEXT_MORNING_LINE and not checks.DIGIT.search(pipeline.NEXT_MORNING_LINE)


def test_poll_post_is_not_counted_as_long_post_without_chart(monkeypatch):
    # 1/1 10:36 新NISAの投票（X は投票に画像を付けられない）が、画像の見張りに「図のない長文」と数えられた
    from datetime import datetime, timezone
    from aiedit import departments
    monkeypatch.setattr(departments, "_posts_on", lambda day: [
        {"format": "long", "has_image": False, "poll": ["A", "B"], "posted_at_jst": "2027-01-01 10:36"},
        {"format": "long", "has_image": True, "posted_at_jst": "2027-01-01 09:21"}])
    r = departments.watch_image(datetime(2027, 1, 1, 3, 8, tzinfo=timezone.utc))
    assert not any("図のない長文" in x[1] for x in r["findings"])


def test_weekday_ten_oclock_gets_big_number_card_not_line_chart(monkeypatch):
    # 1/1 12時〜試み: 平日10時『新NISAの人向け』の図は、名前と24時間の騰落率を特大で（7日の線の図を取りに行かない）
    from aiedit import charts, collect_hyperliquid
    monkeypatch.setattr(collect_hyperliquid, "candles", lambda *a, **k: (_ for _ in ()).throw(AssertionError("線の図は作らない")))
    got = {}
    monkeypatch.setattr(charts, "big_number_card", lambda main, fx, asof: got.update(main=main, fx=fx, asof=asof) or b"png")
    main = {"id": "f1", "kind": "hl", "asof": "2027-01-05T01:17:00+00:00", "fields": {"coin": "xyz:SP500", "change_pct": "-0.88%"}, "refresh": {"coin": "xyz:SP500"}}
    fx = {"id": "f2", "kind": "hl", "category": "fx", "fields": {"rate": "1ドル＝162.26円", "change_pct": "-0.23%", "yen_side": "円高"}}
    assert charts.build_for_draft({"slot_key": "20270105-1000", "facts": [main, fx], "template": "x"}) == b"png"
    assert got["fx"] is fx and got["asof"].hour == 1
    # ほかの枠はいつもの線の図
    monkeypatch.setattr(collect_hyperliquid, "candles", lambda *a, **k: [])
    assert charts.build_for_draft({"slot_key": "20270105-2300", "facts": [main, fx], "template": "x"}) is None


def test_two_stocks_do_not_make_a_whole_sector_and_futures_mood_needs_a_number():
    # 1/1 12:56『1分でわかる』: マイクロンとTSMCだけで「半導体セクター全体が調整の波に」・先物の数字なしで「先物市場では重い空気が数字に出続けてる」
    facts = {"f1": {"kind": "stock", "fields": {"symbol": "MU", "streak": "9日続落"}},
             "f2": {"kind": "stock", "fields": {"symbol": "TSM", "streak": "5日続落"}},
             "f3": {"kind": "stock", "fields": {"symbol": "SOXX", "change_pct": "-1.20%"}}}
    bad = "マイクロンは{{f1.streak}}、TSMCは{{f2.streak}}。半導体セクター全体が調整の波に飲み込まれてる。"
    assert any("セクター全体" in e for e in checks.check_template(bad, facts))
    ok = "マイクロンは{{f1.streak}}、TSMCは{{f2.streak}}。半導体のETF（SOXX）も{{f3.change_pct}}で、半導体株全体が売られた。"
    assert not any("セクター全体" in e for e in checks.check_template(ok, facts))
    mood = "今夜は休場だけど、24時間動く先物市場ではこの重い空気がずっと数字に出続けてるんだ。マイクロンは{{f1.streak}}。"
    assert any("先物の様子" in e for e in checks.check_template(mood, facts))


def test_year_review_numbers_are_not_breaking_and_news_sentiment_needs_the_headline():
    # 1/1 15:02「【速報】Hyperliquid、2026年のピーク建玉が180億ドルに到達」（年末の振り返りの数字）
    from aiedit import news_watch
    for h in ("Hyperliquid、2026年のピーク建玉が180億ドルに到達", "Hyperliquid、2026年の利用者数が370万人を突破しピーク建玉は180億ドルに到達",
              "Hyperliquid hits $18B peak open interest in 2026"):
        assert news_watch.continuing_total({"headline": h, "summary_ja": "", "sources": ["Crypto Briefing（公式）"]})
    assert not news_watch.continuing_total({"headline": "Relay Protocolでハッキング発生、約1090万ドルが不正流出か", "summary_ja": "", "sources": ["X"]})
    # 1/1 17:42「オンチェーン上で警戒感が一気に広がってるな」: 見出しに見方がない速報は、見方の広がりを書けない
    facts = {"f1": {"key": "news:relay", "category": "breaking_news",
                    "fields": {"headline": "Relay Protocolでハッキング発生、約1090万ドルが不正流出か", "what": "約1090万ドルが流出した疑い"}}}
    t = "{{f1.headline}}\n\n元日で米国市場が休場の中、オンチェーン上で警戒感が一気に広がってるな。"
    assert any("見方を示す材料" in e for e in checks.check_template(t, facts))
    facts["f1"]["fields"]["headline"] = "米規制当局の発言で、暗号資産市場に警戒感"
    assert not any("見方を示す材料" in e for e in checks.check_template(t, facts))


def test_buzz_only_route_needs_six_conditions():
    # 1/1 18時〜試み: 重要度4・条件5つの道で出た速報4件のうち3件が誤りで削除（1年の振り返りの数字など）
    from aiedit import news_watch
    assert news_watch._cfg()["min_buzz"] == 6 and news_watch._cfg()["min_importance"] == 5


def test_holiday_series_header_is_not_a_contrast_and_same_day_cards_are_compared(monkeypatch):
    # 1/1 20:30: 見出し【今夜の米国株は休場。それでも見る3つの数字】＋「24時間で」が休場の対比の点検に落ちて全案破棄
    # → 数字の並びが18:24『夕方の数字』と比べられずに、ほぼ同じ並びで出た
    from datetime import datetime, timezone
    from aiedit import checks, common, store
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 1, 11, 38, tzinfo=timezone.utc))
    t = "【今夜の米国株は休場。それでも見る3つの数字】S&P500の先物は24時間で-0.65%。\n\n① …"
    assert not any("前の晩の米国の取引時間" in e for e in checks.check_text(t, "hl:xyz:SP500:hip3_top", "long"))
    card = "【夕方の数字】ビットコイン（$BTC）は24時間で-2.51%。\n\nHyperliquidで24時間動く先物を並べると\n\n・S&P500の先物：-0.60%\n・ナスダック100の先物：-0.68%"
    posts = [{"topic_key": "card:1830", "text": card, "posted_at": "2027-01-01T09:24:26+00:00"}]
    monkeypatch.setattr(store, "posts", lambda: posts)
    assert checks.max_similarity(card.replace("夕方", "今夜"), "card:2030")[0] > 0.8  # 同じ日の回とは比べる
    posts[0]["posted_at"] = "2026-12-31T09:18:00+00:00"
    assert checks.max_similarity(card, "card:1830")[0] == 0.0  # 前の日の回とは比べない
    # 翌朝の『週末の朝の数字』は、前の夜（出し直しで遅れた19:20）の夕方の数字と比べない
    posts[0]["posted_at"] = "2027-01-01T10:20:00+00:00"
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 1, 22, 0, tzinfo=timezone.utc))
    assert checks.max_similarity(card, "card:0730w")[0] == 0.0


def test_weekday_2030_fallback_keeps_the_three_numbers_series(monkeypatch):
    # 1/1 20:30: 『今夜の米国株で見る3つの数字』が全案破棄 → 夕方の数字とほぼ同じ並びが出て削除。予備も連載の形で
    from datetime import datetime, timezone
    from aiedit import checks, common, store
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 1, 11, 38, tzinfo=timezone.utc))
    fb = {
        "f1": {"id": "f1", "kind": "hl", "category": "hip3_top", "fields": {"coin": "xyz:SP500", "symbol": "SP500", "change_pct": "-0.65%", "funding_annual": "+5.5%"}},
        "f2": {"id": "f2", "kind": "hl", "category": "hip3_top", "fields": {"coin": "xyz:SOXL", "symbol": "SOXL", "change_pct": "-2.55%", "funding_annual": "-18.3%"}},
        "f3": {"id": "f3", "kind": "fx", "category": "fx", "fields": {"rate": "1ドル＝163.16円", "change_pct": "+0.45%", "yen_side": "円安"}},
    }
    built = pipeline.tonight_card(pipeline.pick_slot("2030"), fb)
    assert built, "指数・動いた銘柄・ドル円がそろえば作る"
    tmpl, used = built
    assert checks.check_template(tmpl, used) == []
    text = checks.render(tmpl, used)
    assert text.startswith("【今夜の米国株は休場。それでも見る3つの数字】") and "（$SOXL）は24時間で-2.55%" in text.split("\n")[0]
    assert "① S&P500" in text and "② " in text and "③ ドル円" in text and text.count("$") == 1
    assert checks.weak_lead_errors(text, "card:2030") == []
    assert pipeline.tonight_card_draft(pipeline.pick_slot("1830"), "k", 1, fb) is None  # 平日20時台だけ
    # いちばん動いた銘柄が直近の主役なら、次に動いた銘柄を主役に（18:24『夕方の数字』の主役 $SOXL）
    fb["f4"] = {"id": "f4", "kind": "hl", "category": "hip3_top", "fields": {"coin": "xyz:JP225", "symbol": "JP225", "change_pct": "-0.41%", "funding_annual": "+32.7%"}}
    monkeypatch.setattr(store, "recent_posts", lambda h: [{"text": "【夕方の数字】半導体ブル3倍の先物（$SOXL）は24時間で-2.55%。"}])
    tmpl, used = pipeline.tonight_card(pipeline.pick_slot("2030"), fb)
    assert "日経225の先物（JP225）は24時間で-0.41%" in checks.render(tmpl, used).split("\n")[0]


def test_month_scorecard_can_run_on_a_weekend_slot_by_override(isolated, monkeypatch):
    # 1/1 18:20 に出せなかった『12月の成績表』を 1/2(土) 10時の枠で（slot_overrides.json の month_card）
    from datetime import date, datetime, timezone
    from aiedit import collect_stocks, common
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 2, 1, 17, tzinfo=timezone.utc))
    syms = ["NVDA", "AVGO", "AMD", "TSLA", "META", "MSFT", "AAPL", "AMZN", "GOOGL", "PLTR", "SPY", "QQQ"]
    store.write_json("stock_closes.json", {s_: {"2026-11-27": 90.0, "2026-11-30": 100.0, "2026-12-31": 95.0 + i * 3} for i, s_ in enumerate(syms)})
    built = pipeline.month_card(collect_stocks.month_change_facts(date(2027, 1, 2)))
    d = pipeline._card_draft(pipeline.pick_slot("1000w"), "20270102-1000w", 1, built, "month", "その日だけの定型")
    assert d and d["topic_key"] == "card:month" and d["text"].startswith("【12月の成績表】S&P500（$SPY）は12月に")
    assert "毎月のはじめに" in d["text"] and "平日の夕方" not in d["text"]
    assert '"month_card")' in open("src/aiedit/pipeline.py", encoding="utf-8").read()  # slot_overrides で使える


def test_weekend_ranking_is_a_numbers_only_card(monkeypatch):
    # 1/2 3時〜試み: 週末の先物ランキングは材料の数字だけで。範囲（よく知られた◯銘柄）を先に決めて、騰落率の順に並べる
    from datetime import datetime, timezone
    from aiedit import checks, common, store
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 9, 8, 26, tzinfo=timezone.utc))  # 土曜 17:26
    monkeypatch.setattr(store, "recent_posts", lambda h: [])

    def hl(i, coin, ch):
        return {"id": f"f{i}", "kind": "hl", "key": f"hl:xyz:{coin}:hip3_top", "category": "hip3_top",
                "fields": {"coin": f"xyz:{coin}", "symbol": coin, "market": "株式先物（HIP-3）", "change_pct": f"{ch:+.2f}%", "asof_short": "17:20時点"},
                "raw": {"change_pct": ch}}
    fb = {f["id"]: f for f in [hl(1, "SP500", 0.4), hl(2, "NVDA", 1.2), hl(3, "SOXL", -2.1), hl(4, "TSLA", 0.9), hl(5, "KORU", 5.0)]}
    slot = pipeline.pick_slot("1215w")
    assert slot.get("card") and slot.get("card_title") == "【週末の先物ランキング】"
    tmpl, used = pipeline.weekend_ranking_card(slot, fb)
    assert checks.check_template(tmpl, used) == []
    text = checks.render(tmpl, used)
    assert text.startswith("【週末の先物ランキング】よく知られた株式先物4銘柄で、24時間でいちばん上げたのはエヌビディアの先物（$NVDA）の+1.20%。")
    body = text.split("\n")
    assert body.index("🥇 エヌビディアの先物：+1.20%") < body.index("🥈 テスラの先物：+0.90%") < body.index("・半導体ブル3倍（SOXL）の先物：-2.10%")
    assert "KORU" not in text  # よく知られた名前だけを並べる（範囲を1行目に書く）
    assert "前の晩の米国の取引時間" in text  # 土曜の24時間には金曜の夜の取引時間が入る
    # 直近の主役と同じ銘柄が1位なら「$」は付けないが、名前（NVDA）は書く
    monkeypatch.setattr(store, "recent_posts", lambda h: [{"text": "エヌビディア（$NVDA）の先物"}])
    t2, u2 = pipeline.weekend_ranking_card(slot, fb)
    line1 = checks.render(t2, u2).split("\n")[0]
    assert "エヌビディアの先物（NVDA）の+1.20%" in line1 and "$" not in line1
    assert checks.weak_lead_errors(text, "card:1215w") == [] and checks.ranking_scope_errors(tmpl, used, fb) == []
    # 材料が3つ以下なら作らない（ランキングの見出しで数字の並びを出さない）
    assert pipeline.weekend_ranking_card(slot, {k: fb[k] for k in ("f1", "f2", "f3")}) is None


def test_saturday_noon_nisa_week_card(isolated, monkeypatch):
    # 1/2 6時〜試み: 土曜の昼『新NISAの週末チェック』。SPY・QQQ の5取引日の値動き（動きが小さくても材料に入る）といまのドル円だけ
    from datetime import datetime, timezone
    from aiedit import checks, common, collect_stocks
    monkeypatch.setattr(common, "now_utc", lambda: datetime(2027, 1, 9, 3, 26, tzinfo=timezone.utc))
    days = ["2026-12-23", "2026-12-24", "2026-12-26", "2026-12-29", "2026-12-30", "2026-12-31"]
    closes = {s_: {d: 100.0 + (i * 5 if s_ not in ("SPY", "QQQ") else 0.5 * i) for i, d in enumerate(days)}
              for s_ in ["NVDA", "AVGO", "AMD", "MU", "ARM", "HOOD", "SMCI", "SOXX", "INTC", "SPY", "QQQ"]}
    store.write_json("stock_closes.json", closes)
    wk = collect_stocks.week_change_facts()
    assert {"SPY", "QQQ"} <= {f["fields"]["symbol"] for f in wk}  # 動きが小さい指数も入る
    fx = {"id": "f1", "kind": "hl", "category": "fx", "fields": {"rate": "1ドル＝163.17円", "change_pct": "+0.31%", "yen_side": "円安"}}
    fb = {"f1": fx, **{f"f{i}": {**f, "id": f"f{i}"} for i, f in enumerate(wk, 2)}}
    slot = pipeline.pick_slot("1226w")
    assert slot["days"] == "sat" and slot.get("card") and slot.get("weekly")
    tmpl, used = pipeline.nisa_week_card(slot, fb)
    assert checks.check_template(tmpl, used) == []
    text = checks.render(tmpl, used)
    assert text.startswith("【新NISAの週末チェック】S&P500（$SPY）は12/23(水)〜12/31(木)の終値で+2.50%、ナスダック100（QQQ）は+2.50%。")
    assert "・ドル円：いまは1ドル＝163.17円" in text and text.count("$") == 1
    assert checks.weak_lead_errors(text, "card:1226w") == []
    # 材料がそろわなければ出さない（ほかの数字の並びで見出しと中身が合わない投稿にしない）
    assert pipeline.nisa_week_card(slot, {"f1": fx}) is None
    # 10時の『12月の成績表』が $SPY を主役にした日は、SPY に「$」を付けず QQQ に付ける（1/2 12:07 枠を落とした）
    monkeypatch.setattr(store, "recent_posts", lambda h: [{"text": "【12月の成績表】S&P500（$SPY）は12月に-1.30%。"}])
    t2, u2 = pipeline.nisa_week_card(slot, fb)
    line1 = checks.render(t2, u2).split("\n")[0]
    assert "S&P500（SPY）" in line1 and "ナスダック100（$QQQ）" in line1
    assert not any("直近に投稿済み" in e for e in checks.check_text(checks.render(t2, u2), "card:1226w", "long"))


def test_note_article_drops_news_to_price_causation():
    # 1/2 土曜の記事: 「…合意に近づいたとの報道が、価格を押し上げる要因となりました」（図ではBTCは1週間で-5.27%）・「警戒する動きが加速」
    from aiedit import checks
    body = ("ビットコインでは、12/31に報道がありました。量子コンピューター対策の合意に近づいたとの報道が、価格を押し上げる要因となりました。ただ1週間では下げています。\n"
            "上位トレーダーの間では、冷静に下方向を警戒する動きが加速しているようです。\n"
            "コインベースの申請は1/1でした。")
    out, dropped = checks.drop_news_cause_sentences(body)
    assert len(dropped) == 2 and "押し上げる要因" not in out and "加速" not in out
    assert "12/31に報道がありました。ただ1週間では下げています。" in out and "コインベースの申請は1/1でした。" in out


def test_nisa_card_image_is_the_weekly_index_chart(monkeypatch):
    from aiedit import charts
    seen = {}
    monkeypatch.setattr(charts, "stock_change_chart", lambda facts, highlight=None, weekly=False, **k: seen.update(h=highlight, w=weekly) or b"png")
    wk = lambda s_: {"kind": "stock", "category": "week_change", "fields": {"symbol": s_, "week_change_pct": "-1.50%"}, "refresh": None}
    fx = {"kind": "hl", "category": "fx", "fields": {"coin": "JPY", "rate": "1ドル＝163.17円"}, "refresh": {"coin": "xyz:JPY"}}
    draft = {"topic_key": "card:1226w", "slot_key": "20270102-1226w", "facts": [wk("SPY"), wk("QQQ"), fx]}
    assert charts.build_for_draft(draft, [wk("SPY"), wk("QQQ"), wk("NVDA")]) == b"png"
    assert seen == {"h": {"SPY", "QQQ"}, "w": True}


def test_worker_watches_military_action_headlines():
    # 1/2 米国とイスラエルのイラン攻撃: 最初の報道に bitcoin・Wall Street の語がなく、見張りが拾ったのは約3時間後
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("worker/src/index.js").read_text(encoding="utf-8")
    block = src.split("const NEWS_QUERIES")[1].split("];")[0]
    assert "airstrikes" in block and "Iran" in block and "空爆" in block and "イラン" in block


def test_news_watch_logs_why_a_story_was_skipped_and_does_not_merge_into_stale_rumor(monkeypatch, isolated):
    """1/2 米国とイスラエルのイラン攻撃: 12/31 の「イラン攻撃計画の報道」（1社だけ・未投稿）にまとめられ、
    「前に見た話題から3時間超」で落ちた疑い。どこで外れたかも残っていなかった。"""
    from aiedit import news_watch as nw, store
    from datetime import timedelta
    from aiedit.common import now_utc
    old = (now_utc() - timedelta(hours=40)).isoformat()
    store.write_json("news/stories.json", {"trump-iran-attack-oil-surge": {
        "at": old, "notified": True, "headline": "【速報】トランプ氏のイラン攻撃計画報道で原油が6%急騰", "sources": ["BigGo"]}})
    story = {"story_key": "us-israel-strike-iran", "headline": "【速報】米国とイスラエルがイランを攻撃、原油が急騰",
             "importance": 3, "buzz_fit": 2, "buzz_reasons": ["速さ", "大きな名前"], "in_scope": True, "fresh": True,
             "first_reported_at": now_utc().isoformat(), "sources": ["Reuters"]}
    monkeypatch.setattr(nw, "triage", lambda *a, **k: [dict(story)])
    monkeypatch.setattr(nw, "_corroborate", lambda new: [])
    monkeypatch.setattr(nw, "official_posts", lambda: [])
    monkeypatch.setattr(nw, "_reported_earlier", lambda s: False)
    out = nw.run({"items": [{"title": "US, Israel launch fresh strikes on Iran - Reuters", "source": "Reuters",
                             "published": now_utc().isoformat()}]})
    sk = out.get("skipped") or []
    assert sk and sk[0]["story_key"] == "us-israel-strike-iran"  # 40時間前の未投稿の噂にはまとめない
    assert "重要度" in sk[0]["why"]


def test_slot_override_can_fix_the_lead_symbol():
    # 1/2 23時『数字の読み方』を原油の先物（CL）で教える試み: 上書きで主役を決められず、試し書きが SOXL（建玉+1.4%）になった
    import inspect
    from aiedit import pipeline
    src = inspect.getsource(pipeline.generate)
    line = next(l for l in src.splitlines() if '"month_card"' in l and "ov.items()" in l)
    assert '"lead_symbols"' in line


def test_health_does_not_skip_context_news_added_by_inspection(isolated):
    """1/2 点検が通常の枠の材料として入れた news:...-2027-01（status: context）を、見張りの話題の続報の番号と読んで
    announced_not_posted が「見送り」にし、今夜の枠の材料から消した。"""
    from aiedit import health, store
    from datetime import timedelta
    from aiedit.common import now_utc
    t = now_utc() - timedelta(hours=1)
    store.write_json("news/stories.json", {"us-strike-2027": {"at": t.isoformat(), "posts": 1, "last_post_at": t.isoformat()}})
    store.write_json("news_facts.json", [{"key": "news:us-strike-2027-01", "status": "context", "asof": t.isoformat(),
                                          "first_reported_at": (t - timedelta(hours=5)).isoformat(), "expires_at": (t + timedelta(hours=9)).isoformat(),
                                          "fields": {"headline": "x"}}])
    health.announced_not_posted([])
    assert store.read_json("news_facts.json")[0]["status"] == "context"


def test_measure_rereads_poll_once_when_24h_record_has_no_poll(monkeypatch, isolated):
    """1/2 17時『投票の結果』: 1/1 10:36 の投票の24時間後の記録に投票の数がなく、材料なしで出せなかった。"""
    from aiedit import research, store, xapi
    from datetime import timedelta
    from aiedit.common import now_utc
    t = now_utc() - timedelta(hours=30)
    store.append_jsonl("posts.jsonl", {"tweet_id": "1", "posted_at": t.isoformat(), "posted_at_jst": "x", "slot_key": "20270101-1000",
                                       "draft_id": "20270101-1000-1", "text": "【投票】", "poll": ["A", "B"]})
    store.write_json("metrics.json", {"1": {"24h": {"impressions": 234, "at": now_utc().isoformat()}}})
    calls = []
    monkeypatch.setattr(xapi, "get_poll", lambda tid: calls.append(tid) or {"options": [{"label": "A", "votes": 3}, {"label": "B", "votes": 1}], "status": "closed"})
    monkeypatch.setattr(xapi, "get_tweets", lambda ids, **k: [])
    monkeypatch.setattr(xapi, "me", lambda: {"public_metrics": {}})
    research.measure()
    research.measure()
    rec = store.read_json("metrics.json")["1"]
    assert calls == ["1"] and rec["24h"]["poll"][0]["votes"] == 3


def test_new_development_of_old_story_goes_to_followups(isolated):
    """1/2 16:44 ホルムズ海峡の護衛停止: 前夜からのイラン攻撃の話題にまとめられ、時間で外れて点検の続報の候補にも残らなかった。"""
    from aiedit import news_watch as nw, store
    res = {}
    st = {"story_key": "iran", "headline": "米軍、ホルムズ海峡の船舶の護衛を停止", "new_development": True, "sources": ["Bloomberg", "Reuters"]}
    nw._skip(res, st, "初報から3時間超（x）")
    nw._skip(res, st, "初報から3時間超（x）")
    rows = store.read_jsonl("news/followups.jsonl")
    assert len(rows) == 1 and "ホルムズ" in rows[0]["headline"]
    nw._skip(res, {"story_key": "b", "headline": "別", "new_development": False}, "初報から3時間超")
    assert len(store.read_jsonl("news/followups.jsonl")) == 1


def test_note_promo_first_line_must_say_what_the_number_is(isolated):
    """1/2 19:36 noteの紹介の1行目が「騰落率は-5.27%となっており、…」（何の騰落率か分からない）→ 削除。"""
    from aiedit import note_check, store
    store.write_json("note_articles/x/meta.json", {"id": "x", "title": "【株式先物の裏側】コインベースの申請"})
    body = ("# t\n\n騰落率は-5.27%となっており、安値の$47,000を1/2に記録するなど、上値の重い展開が続いています。\n\n"
            "## いま市場で何が起きているのか\n\n本文。\n\n## 株式の無期限先物とは？なぜ話題なのか\n\n本文。\n\n## 上位トレーダーの動きと偏りの正体\n\n本文。\n")
    (store.DATA_DIR / "note_articles/x/article.md").write_text(body, encoding="utf-8")
    text = note_check.promote_text(store.read_json("note_articles/x/meta.json"), "URL")
    assert not text.startswith("騰落率")


def test_delete_by_tweet_id_for_post_without_draft(monkeypatch, isolated):
    from aiedit import pipeline, store, xapi
    store.append_jsonl("posts.jsonl", {"tweet_id": "99", "slot_key": "20270102-note1936", "topic_key": "note:x",
                                       "posted_at": "2027-01-02T10:36:15+00:00", "posted_at_jst": "2027-01-02 19:36", "text": "t"})
    store.write_json("note_articles/x/meta.json", {"id": "x", "promoted": "2027-01-02T10:36:15+00:00"})
    gone = []
    monkeypatch.setattr(xapi, "delete", lambda tid: gone.append(tid))
    assert pipeline.publish("99", "delete") == "deleted"
    assert gone == ["99"] and store.posts(include_deleted=True)[-1].get("deleted")
    assert not store.read_json("note_articles/x/meta.json").get("promoted")  # 次の夜に直した紹介を出し直す


def test_poll_posts_are_paused_until_polls_are_confirmed(monkeypatch):
    from aiedit import pipeline
    monkeypatch.setattr(pipeline, "settings", lambda: {"x_polls_enabled": False})
    slot = {"id": "1000", "poll": {"options": ["A", "B"], "minutes": 1440}}
    errs = pipeline.template_problems(slot, ("【投票】A と B、どっち？", {}))
    assert errs and "投票" in errs[0]


def test_override_lead_symbol_is_always_collected(monkeypatch):
    """1/2 23時: 上書きで主役を CL に決めたのに、材料の上位に CL がなく SOXL で書かれた。主役は必ず材料に入れる。"""
    from aiedit import pipeline, collect_hyperliquid
    seen = {}
    monkeypatch.setattr(collect_hyperliquid, "collect", lambda must=None: seen.update(must=must) or [])
    monkeypatch.setattr(pipeline, "news_facts", lambda **k: [])
    pipeline.collect("hl", must={"CL"})
    assert seen["must"] == {"CL"}


def test_event_cards_of_the_same_form_are_a_series():
    # 1/3 テスラの『週末に先物が先に反応』が、前の日のイラン攻撃の回と形が同じで類似度0.45になった
    from aiedit import checks
    assert checks.CARD_SERIES.fullmatch("card:weekend_event") and checks.CARD_SERIES.fullmatch("card:weekend_event_tsla")
    assert checks.CARD_SERIES.fullmatch("card:1830") and not checks.CARD_SERIES.fullmatch("card:qa")
