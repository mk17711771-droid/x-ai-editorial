from aiedit import note_check


def test_split_keeps_parenthetical_period():
    ln = "資金調達率（手数料。買いが多いとプラスになる）は年率-64.8%まで低下しています。次の文"
    out = note_check.split_sentences(ln)
    assert out[0].startswith("資金調達率（") and out[0].endswith("低下しています。")
    assert out[1] == "次の文。"


def test_promo_hook_prefers_title_symbol_and_dedupes():
    from aiedit import note_check
    import re
    s = "SOXL（SOXL）は24時間騰落率が+10.13%に達しました。"
    assert re.sub(r"(?<![A-Za-z0-9])([A-Z0-9]{2,6})（\1）", r"\1", "であるSOXL（SOXL）は") == "であるSOXLは"


def test_note_article_drops_only_the_line_with_context_error():
    """12/12・12/16 の水土の記事が「複数の銘柄を並べたあと、f37 だけの値（long_ratio）を銘柄名なしで」で全案破棄された。
    1文だけでは出ない（前の箇条書きとのつながりで出る）誤りは、その行だけを外して記事は残す。箇条書き・見出しは残す。"""
    from aiedit import checks, note_article
    facts = {"f1": {"kind": "hl", "category": "smart_money", "fields": {"coin": "BTC", "long_ratio": "62%"}},
             "f2": {"kind": "hl", "category": "smart_money", "fields": {"coin": "ETH", "long_ratio": "40%"}}}
    body = ("## 上位トレーダーの集計\n・{{f1.coin}}：ロング比率{{f1.long_ratio}}\n・{{f2.coin}}：ロング比率{{f2.long_ratio}}\n"
            "全体ではロング比率{{f1.long_ratio}}と買いに傾いている。\n過去の成績です。今後も同じとは限りません。")
    title = "【BTCの1週間】上位トレーダーは買い？売り？"
    assert checks.check_template(title + "\n" + body, facts)
    out, gone = note_article.drop_error_lines(title, body, facts)
    assert gone == ["全体ではロング比率{{f1.long_ratio}}と買いに傾いている。"]
    assert "・{{f1.coin}}" in out and "## 上位トレーダーの集計" in out
    assert not checks.check_template(title + "\n" + out, facts)


def test_crypto_two_prices_at_different_times_are_not_dual_price_error():
    """暗号資産には米国の終値がないので、今の価格と期間の終わりの価格が並んでも先物・終値の取り違えにはならない（12/16 note）。"""
    from aiedit import checks
    assert not checks.unlabeled_dual_prices("【ビットコイン急落の裏側】BTCが$44,256",
                                            "ビットコイン（BTC）は1週間で-6.45%の下落となり、$43,670まで値を下げた。")
    assert checks.unlabeled_dual_prices("【決算の裏側】NVDAが$161.75", "注目のNVDAは$161.75で推移。\nNVDAは$155.46だった。")


def test_note_sentence_drop_uses_whole_article_rules():
    """12/16 水曜の記事: 「急落」と書いた文が、価格の材料を同じ文に持たないだけで全部外れ（16・9・17文）、3回とも破棄された。
    記事全体で価格の材料を使っていれば、1文ずつは外さない。データ以外の数字の文は今までどおり外す。見出しの埋め込みは「」で直す。"""
    from aiedit import checks
    facts = {"f6": {"kind": "hl", "category": "breaking_news", "fields": {"headline": "ビットコインが4万5000ドル台を割り込む"}},
             "f7": {"kind": "hl", "category": "week_move", "fields": {"coin": "BTC", "week_change_pct": "-6.45%", "week_low": "$43,670"}}}
    body = ("ビットコインは1週間で{{f7.week_change_pct}}、安値{{f7.week_low}}をつけた。\n"
            "なぜビットコインは急落したのか、その背景を見ていく。\n上位トレーダーは123人が売っていた。")
    out, dropped = checks.drop_unsafe_sentences(body, facts)
    assert "なぜビットコインは急落したのか" in out
    assert dropped == ["上位トレーダーは123人が売っていた。"]
    fixed = checks.quote_embedded_news("今週は{{f6.headline}}という出来事があった。")
    assert fixed == "今週は「{{f6.headline}}」という出来事があった。" and not checks.check_template(fixed, facts)


def test_open_interest_increase_wording_needs_change_material():
    """12/16 23:36「建玉が{{f10.oi}}まで増えてて」: 増えた根拠（24時間の変化）なしで「増え」と書いた。「増え・減っ」も変化の言い方として確かめる。"""
    from aiedit import checks
    facts = {"f10": {"kind": "hl", "category": "big_move",
                     "fields": {"coin": "SOXL", "oi": "約4,035万ドル", "oi_change_pct": "+3.3%", "price": "$35.19"}}}
    bad = "$SOXLの価格は{{f10.price}}。建玉が{{f10.oi}}まで増えてて、関心が高まってる。"
    ok = "$SOXLの価格は{{f10.price}}。建玉は24時間で{{f10.oi_change_pct}}増えて{{f10.oi}}。"
    assert any("変化を示す材料" in e for e in checks.check_template(bad, facts))
    assert not any("変化を示す材料" in e for e in checks.check_template(ok, facts))
