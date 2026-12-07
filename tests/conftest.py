"""全テスト共通: 本番の data/ に書き込ませない（12/7 test_writer_handles_list_output が
data/rejected_variants.jsonl に「短すぎる（1文字）」を19件書き込み、分析・見回りの材料を汚していた）"""
import pytest

from aiedit import common, store


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path, monkeypatch):
    d = tmp_path / "_data"
    d.mkdir()
    monkeypatch.setattr(store, "DATA_DIR", d)
    monkeypatch.setattr(common, "DATA_DIR", d)
    yield
