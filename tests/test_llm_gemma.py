from aiedit import llm


def test_gemma_body_has_no_system_or_json_mode():
    body = {"systemInstruction": {"parts": [{"text": "SYS"}]},
            "contents": [{"role": "user", "parts": [{"text": "USER"}]}],
            "generationConfig": {"temperature": 0.5, "responseMimeType": "application/json"}}
    g = llm._body_for("gemma-3-27b-it", body)
    assert "systemInstruction" not in g and "responseMimeType" not in g["generationConfig"]
    assert "SYS" in g["contents"][0]["parts"][0]["text"] and "USER" in g["contents"][0]["parts"][0]["text"]
    assert llm._body_for("gemini-flash-latest", body) is body


def test_settings_file_is_auto_mode():
    # X は全自動。ファイルが approval だと generate 以外のワークフローで承認依頼のLINEが出る（11/26）
    import yaml
    from aiedit.common import CONFIG_DIR
    assert yaml.safe_load((CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8"))["mode"] == "auto"


def test_total_and_ijou_on_placeholder_rejected():
    from aiedit import checks
    facts = {f: {"id": f, "fields": {"coin": "BTC", "short_usd": "約7,000万ドル", "holders": "5人"}} for f in ("f28", "f30")}
    errs = checks.check_template("{{f30.coin}}の{{f30.holders}}も。合計{{f28.short_usd}}以上の売り", facts)
    assert any("以上" in e for e in errs) and any("合計" in e for e in errs)


def test_soxl_vs_soxx_with_dake_rejected():
    from aiedit import checks
    t = "半導体の現物SOXXが-0.50%と重い中で、$SOXL先物だけ+7.74%と火を噴いてる。"
    assert checks._leveraged_vs_underlying(t)


def test_news_post_must_use_headline():
    from aiedit import checks
    facts = {"f1": {"fields": {"headline": "GCEXがPerpを提供開始", "what": "x"}}, "f25": {"fields": {"volume": "約4.5億ドル"}}}
    assert checks.news_fact_missing("GCEXの動きを見るに…{{f25.volume}}", facts)
    assert not checks.news_fact_missing("{{f1.headline}}。{{f25.volume}}", facts)


def test_ratio_drop_and_move_need_data():
    from aiedit import checks
    facts = {"f28": {"id": "f28", "fields": {"coin": "BTC", "long_ratio": "7%"}}}
    errs = checks.check_template("${{f28.coin}}の反発の裏で、買い比率が{{f28.long_ratio}}まで落ち込んでる。", facts)
    assert any("比率が" in e for e in errs) and any("値動き" in e for e in errs)


def test_oi_growth_needs_change_of_same_fact():
    from aiedit import checks
    facts = {"f2": {"id": "f2", "fields": {"symbol": "MU", "change_pct": "-4.53%"}},
             "f9": {"id": "f9", "fields": {"symbol": "SKHX", "oi": "約3.8億ドル"}}}
    errs = checks.check_template("MUが{{f2.change_pct}}。建玉が{{f9.oi}}まで積み上がっている。", facts)
    assert any("建玉・出来高" in e for e in errs)


def test_hl_change_not_called_spot():
    from aiedit import checks
    facts = {"f16": {"id": "f16", "kind": "hl", "fields": {"venue": "Hyperliquid", "change_pct": "+0.40%", "oi_change_pct": "+58.2%"}}}
    errs = checks.check_template("建玉が{{f16.oi_change_pct}}。現物価格は{{f16.change_pct}}の小動き", facts)
    assert any("現物" in e for e in errs)


def test_us_close_stale_after_holiday(monkeypatch):
    from datetime import datetime, timezone
    from aiedit import pipeline, store
    monkeypatch.setattr(store, "read_json", lambda *a, **k: {"MU": {"2026-11-25": 1}})
    assert pipeline.us_close_stale(datetime(2026, 11, 27, 3, 15, tzinfo=timezone.utc))      # 感謝祭明け 11/27 12:15 JST
    assert not pipeline.us_close_stale(datetime(2026, 11, 26, 13, 0, tzinfo=timezone.utc))  # 11/25終値の15時間後
    monkeypatch.setattr(store, "read_json", lambda *a, **k: {"MU": {"2026-11-23": 1}})
    assert not pipeline.us_close_stale(datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc))  # 火曜の取引中（NY 12:00）


def test_tiny_trader_cohort_tracking_rejected():
    from aiedit import checks
    facts = {"f33": {"id": "f33", "fields": {"strict_n": "2人", "candidates": "300人"}}}
    errs = checks.check_template("上位{{f33.candidates}}のうち{{f33.strict_n}}。③絞り込まれた{{f33.strict_n}}のポジション移動", facts)
    assert any("個人の特定" in e for e in errs)


def test_single_coin_value_after_list_rejected():
    from aiedit import checks
    mk = lambda c, lev: {"fields": {"coin": c, "cohort": "安定上位トレーダー", "short_n": "5人", "avg_leverage": lev, "asof": "x"}}
    facts = {"f27": mk("BTC", "26.6倍"), "f28": mk("ETH", "20.9倍")}
    t = "・$BTC：{{f27.short_n}}\n・{{f28.coin}}：{{f28.short_n}}\n平均レバレッジ{{f27.avg_leverage}}で売ってる。"
    errs = checks.check_template(t, facts)
    assert any("銘柄名なし" in e for e in errs) and checks.trader_asof_missing(t, facts)


def test_oi_growth_not_supported_by_us_change():
    from aiedit import checks
    facts = {"f9": {"id": "f9", "fields": {"symbol": "SNDK", "oi": "約4,600万ドル", "us_change_pct": "+15.96%"}}}
    assert any("建玉・出来高" in e for e in checks.check_template("現物{{f9.us_change_pct}}。建玉も{{f9.oi}}まで膨らんでる", facts))


def test_weekend_long_loopholes():
    from aiedit import checks
    facts = {"f6": {"id": "f6", "kind": "hl", "fields": {"venue": "Hyperliquid", "week_change_pct": "+3.90%", "funding_annual": "-9.9%"}}}
    errs = checks.check_template("指数が週間で{{f6.week_change_pct}}を超える上昇。ショートポジションが積み上がる。②週間{{f6.week_change_pct}}を記録したSP500の現物買い", facts)
    assert any("以上・超" in e for e in errs) and any("建玉・出来高" in e for e in errs) and any("現物" in e for e in errs)


def test_same_market_different_angle_allowed():
    from aiedit import checks
    mk = lambda k: {"kind": "hl", "key": k, "fields": {"coin": "SOXL", "symbol": "SOXL", "oi": "約1.1億ドル", "funding_annual": "+100%"}}
    facts = {"f12": mk("hl:xyz:SOXL:funding_extreme"), "f22": mk("hl:xyz:SOXL:hip3_top"), "f30": mk("hl:abc:SOXL:hip3_top")}
    t = "・{{f12.funding_annual}}\n・{{f22.oi}}"
    assert not any("別々の市場" in e for e in checks.check_template(t, facts))
    assert any("別々の市場" in e for e in checks.check_template("・{{f12.funding_annual}}\n・{{f30.oi}}", facts))


def test_note_enumeration_count_fixed():
    from aiedit import note_article
    t = "注目すべきポイントを3点にまとめます。\n①建玉\n②資金調達率\n\n## 次"
    assert "2点" in note_article.fix_enumeration_counts(t)
    ok = "3つの理由。\n①a\n②b\n③c"
    assert note_article.fix_enumeration_counts(ok) == ok


def test_weakest_called_strong_and_short_pileup():
    from aiedit import checks
    mk = lambda sym, c: {"kind": "hl", "fields": {"symbol": sym, "change_pct": c, "funding_annual": "-148.8%"}}
    facts = {"f1": mk("INTC", "-0.01%"), "f2": mk("NVDA", "-3.28%")}
    errs = checks.check_template("{{f1.symbol}}でショートが限界まで積み上がっている。{{f1.change_pct}}。NVDAは{{f2.change_pct}}。NVDAの相対的な強さ", facts)
    assert any("強さ" in e for e in errs) and any("建玉・出来高" in e for e in errs)


def test_big_move_called_calm():
    from aiedit import checks
    facts = {"f1": {"kind": "hl", "fields": {"change_pct": "+2.87%"}}, "f2": {"kind": "hl", "fields": {"change_pct": "+0.40%"}}}
    assert any("無風" in e for e in checks.check_template("値動きは{{f1.change_pct}}と無風", facts))
    assert not any("小動き" in e for e in checks.check_template("値動きは{{f2.change_pct}}の小動き", facts))


def test_replace_deleted_slot_once_within_window(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from aiedit import pipeline, store, health
    from aiedit.common import JST
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    calls = []

    class R:
        status_code = 204
    monkeypatch.setattr(health, "_gh", lambda *a, **k: calls.append(k) or R())
    slot = next(s for s in pipeline.settings()["slots"] if s["id"] == "1000")
    now = datetime(2026, 11, 27, 10, 40, tzinfo=JST)  # 金曜
    base = pipeline.slot_base(slot, now)
    d = {"slot_key": f"{base:%Y%m%d}-1000"}
    assert pipeline.replace_deleted_slot(d, now) and calls[0]["json"]["client_payload"]["force"]
    assert not pipeline.replace_deleted_slot(d, now)  # 2回目は起動しない
    assert not pipeline.replace_deleted_slot({"slot_key": f"{base:%Y%m%d}-1000x"}, now)
    late = base + timedelta(hours=3)
    st = store.state(); st["replaced_slots"] = []; store.save_state(st)
    assert not pipeline.replace_deleted_slot(d, late)


def test_us_change_not_exposed_to_writer():
    from aiedit import collect_hyperliquid
    m = {"coin": "xyz:SKHX", "dex": "xyz", "mark": 928.77, "change_pct": 9.81, "oi_usd": 2.6e8, "vol_usd": 4.4e8,
         "funding_annual_pct": -384.7, "us_change_pct": 14.52}
    f = collect_hyperliquid._fact(m, "funding_extreme", "SKHX")
    assert "us_change_pct" not in f["fields"] and "14.52" not in f["summary"] and f["raw"]["us_change_pct"] == 14.52


def test_no_kyujo_on_trading_weekday(monkeypatch):
    from aiedit import checks
    monkeypatch.setenv("AIEDIT_NOW", "2026-11-30T12:15:00+00:00")  # 月曜 21:15 JST（NY 7:15）
    errs = checks.check_text("米国株の休場中に$SKHXが急騰。", "hl:SKHX:x", "short")
    assert any("休場" in e for e in errs)
    monkeypatch.setenv("AIEDIT_NOW", "2026-11-26T15:00:00+00:00")  # 感謝祭
    assert not any("休場" in e for e in checks.check_text("米国株の休場中に$SKHXが急騰。", "hl:SKHX:x", "short"))


def test_inflow_continuing_needs_change_data():
    from aiedit import checks
    facts = {"f1": {"id": "f1", "kind": "hl", "fields": {"oi": "約4.6億ドル", "change_pct": "+0.24%"}}}
    assert any("建玉・出来高" in e for e in checks.check_template("指数先物への資金流入が続いている。建玉{{f1.oi}}", facts))


def test_rank_prefers_top_with_extreme_number():
    from aiedit import pipeline
    facts = {"a": {"kind": "hl", "fields": {"coin": "xyz:SP500"}, "raw": {"change_pct": 0.1, "funding_annual_pct": 5}},
             "b": {"kind": "hl", "fields": {"coin": "xyz:SOXL"}, "raw": {"funding_annual_pct": 135}},
             "c": {"kind": "hl", "fields": {"coin": "xyz:CXMT"}, "raw": {"funding_annual_pct": -318}},
             "d": {"kind": "hl", "fields": {"coin": "xyz:ABC"}, "raw": {"change_pct": 0.5}}}
    cands = [{"fact_ids": [k], "total": t, "topic_key": f"hl:{k}:x"} for k, t in (("d", 99), ("a", 95), ("c", 90), ("b", 80))]
    order = [pipeline._cand_symbol(c, facts) for c in pipeline.rank_candidates(cands, facts, {"kind": "hl"})]
    assert order[0] == "SOXL" and order[-1] == "ABC"


def test_news_what_spliced_with_ippou_rejected():
    from aiedit import checks
    facts = {"f1": {"fields": {"who": "trade[XYZ]", "what": "月間取引量が過去最高を記録", "headline": "x"}}}
    assert any("埋め込んで" in e for e in checks.check_template("{{f1.who}}が{{f1.what}}一方で、建玉は減った。", facts))


def test_small_move_called_surge():
    from aiedit import checks
    facts = {"f1": {"kind": "stock", "fields": {"change_pct": "+1.80%"}}, "f2": {"kind": "hl", "fields": {"change_pct": "+11.65%"}}}
    assert any("急騰" in e for e in checks.check_template("現物は{{f1.change_pct}}の急騰", facts))
    assert not any("急伸" in e for e in checks.check_template("先物が{{f2.change_pct}}と急伸", facts))


def test_different_listings_not_merged():
    from aiedit import news_watch
    assert news_watch.different_listing("【速報】Hyperliquid、半導体ブル型「io:SOXL」の市場を追加", "Hyperliquid、xyz:INTCの無期限先物を追加")
    assert not news_watch.different_listing("Hyperliquid、io:SOXLを追加", "Hyperliquidがio:SOXLの取引を開始")
    assert not news_watch.different_listing("フィデリティ、Hyperliquidファンドを登録", "Hyperliquid、xyz:INTCを追加")


def test_money_concentrating_needs_change():
    from aiedit import checks
    facts = {"f1": {"id": "f1", "kind": "hl", "fields": {"oi": "約3.3億ドル", "volume": "約1.9億ドル"}}}
    assert any("建玉・出来高" in e for e in checks.check_template("先物市場に資金が集中してる。出来高{{f1.volume}}", facts))


def test_big_institution_needs_major_outlet():
    from aiedit import news_watch
    s = {"headline": "ブラックロック比較、Hyperliquid収益がイーサリアムの3.6倍に", "sources": ["CryptoPotato", "Iolite（アイオライト）"]}
    assert not news_watch._verified(s)
    s["sources"].append("CoinDesk")
    assert news_watch._verified(s)
    assert news_watch._verified({"headline": "Hyperliquid、新機能を発表", "sources": ["CryptoPotato", "Iolite"]})


def test_fukuramu_form_caught():
    from aiedit import checks
    facts = {"f2": {"id": "f2", "kind": "hl", "fields": {"oi": "約20.7億ドル", "volume": "約75.4億ドル"}}}
    assert any("建玉・出来高" in e for e in checks.check_template("建玉{{f2.oi}}と出来高{{f2.volume}}が膨らむ中で", facts))


def test_btc_crash_day_is_top_tier():
    from aiedit import pipeline
    facts = {"a": {"kind": "hl", "fields": {"coin": "BTC"}, "raw": {"change_pct": -9.98}},
             "b": {"kind": "hl", "fields": {"coin": "xyz:SP500"}, "raw": {"funding_annual_pct": -11.7, "change_pct": -0.76}}}
    cands = [{"fact_ids": ["b"], "total": 95, "topic_key": "hl:SP500:x"}, {"fact_ids": ["a"], "total": 80, "topic_key": "hl:BTC:x"}]
    assert pipeline._cand_symbol(pipeline.rank_candidates(cands, facts, {"kind": "hl"})[0], facts) == "BTC"


def test_writer_handles_list_output(monkeypatch):
    from aiedit import pipeline, llm
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: [{"template": "x", "style": "s"}])
    # _write_once は配列を案の一覧として受け取り、AttributeError で落ちない
    try:
        pipeline._write_once({"kind": "hl", "id": "1000"}, "sys", "user", [], {}, "hl:X:y", "short", [])
    except AttributeError as e:
        raise AssertionError(e)
    except Exception:
        pass


def test_spot_vs_futures_different_symbols_rejected():
    from aiedit import checks
    facts = {"f1": {"id": "f1", "kind": "stock", "fields": {"symbol": "AMD", "change_pct": "+7.14%"}},
             "f2": {"id": "f2", "kind": "hl", "fields": {"symbol": "SKHX", "funding_annual": "+146.9%"}}}
    errs = checks.check_template("現物の{{f1.symbol}}が{{f1.change_pct}}と上昇した一方で、先物の{{f2.symbol}}は年率{{f2.funding_annual}}。強気なポジション構築が加速している。", facts)
    assert any("別々の銘柄" in e for e in errs) and any("建玉・出来高" in e for e in errs)


def test_headline_happyo_dup_rejected():
    from aiedit import checks
    facts = {"f1": {"fields": {"headline": "Hyperliquid、耐量子暗号への移行を優先事項として発表"}}}
    assert any("と発表" in e for e in checks.check_template("「{{f1.headline}}」と発表。", facts))


def test_hl_change_not_called_kabuka():
    from aiedit import checks
    facts = {"f15": {"id": "f15", "kind": "hl", "fields": {"venue": "Hyperliquid", "symbol": "ARM", "change_pct": "-5.62%"}}}
    assert any("現物・株価" in e for e in checks.check_template("${{f15.symbol}}の株価が{{f15.change_pct}}と下落", facts))


def test_news_headline_and_what_repeated():
    from aiedit import checks
    facts = {"f1": {"fields": {"headline": "Hyperliquid Policy CenterがCFTC支持の2度目の意見書を提出",
                               "what": "CMEの無期限先物訴訟でHPCがCFTCを支持する意見書を提出した"}}}
    assert any("ほぼ同じ内容" in e for e in checks.check_template("「{{f1.headline}}」と報じられている。CMEとの訴訟で「{{f1.what}}」という動き。", facts))
    assert not any("ほぼ同じ内容" in e for e in checks.check_template("「{{f1.headline}}」", facts))


def test_note_template_headings_with_three_allowed():
    from aiedit import checks
    assert checks.check_template("### 3行でまとめると\n- この記事でわかること3つ", {}) == []


def test_model_order_quality_puts_full_models_before_lite():
    """12/16 水曜のnote記事: 主モデルが朝から429で、軽量モデルの原稿がチェックを通らず2回とも記事なし。
    note記事（quality）は pro など軽量でないモデルを軽量モデルより先に試す。速報の見張り（fast）は軽量から。"""
    from aiedit import llm
    models = ["gemini-flash-latest", "gemini-3.5-flash", "gemini-flash-lite-latest",
              "gemini-3.1-flash-lite", "gemini-pro-latest", "gemma-4-26b-a4b-it"]
    q = llm.model_order(models, quality=True)
    assert q.index("gemini-pro-latest") < q.index("gemini-flash-lite-latest")
    assert q[0] == "gemini-flash-latest" and q[-1].startswith("gemma")
    f = llm.model_order(models, fast=True)
    assert f[0] == "gemini-flash-lite-latest" and f[-1].startswith("gemma")
    assert llm.model_order(models) == models
    assert sorted(q) == sorted(models) == sorted(f)


def test_model_failing_twice_in_a_run_is_tried_later(monkeypatch):
    """12/17 21時の枠: 主モデルが45秒のタイムアウト・503を10回ほど繰り返し、原稿に17分かかった。
    同じ実行の中で2回続けて失敗したモデルは後回しにする。成功したら元に戻す。note記事（quality）は順番を変えない。"""
    import requests
    from aiedit import llm
    monkeypatch.setattr(llm, "settings", lambda: {"llm": {"model": "a", "fallback_models": ["b"]}})
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setattr(llm, "FAILS", {})
    tried = []
    down = {"a"}

    class R:
        status_code = 200

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}

    def post(url, **k):
        m = url.split("/models/")[1].split(":")[0]
        tried.append(m)
        if m in down:
            raise requests.Timeout("read timed out")
        return R()

    monkeypatch.setattr(llm.requests, "post", post)
    for _ in range(2):
        assert llm.generate_json("s", "u") == {"ok": True}
    assert tried == ["a", "b", "a", "b"]
    tried.clear()
    llm.generate_json("s", "u")
    assert tried == ["b"]  # 2回続けて失敗した a は後回し
    tried.clear()
    llm.generate_json("s", "u", quality=True)
    assert tried == ["a", "b"]  # note記事は順番を変えない
    down.clear()
    tried.clear()
    llm.generate_json("s", "u", quality=True)  # a が成功したら元の順番に戻る
    llm.generate_json("s", "u")
    assert tried == ["a", "a"]
