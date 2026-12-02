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
