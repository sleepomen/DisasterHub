"""tools/data/build_english_names.py 的拼法規則，以及產生出來的對照表跟英文改寫用同一套 key"""
import gzip
import json
import pathlib

import pytest

from services.chat import english_query
from tools.data.build_english_names import DEFAULT_OUT, ROAD_PATTERN, key, tongyong

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("hanyu, expected", [
    ("zhi", "jhih"), ("zhong", "jhong"), ("zheng", "jheng"), ("qi", "ci"), ("xing", "sing"),
    ("xu", "syu"), ("ju", "jyu"), ("lv", "lyu"), ("liu", "liou"), ("hui", "huei"),
    ("feng", "fong"), ("wen", "wun"), ("si", "sih"), ("ben", "ben"), ("lin", "lin"),
])
def test_tongyong_from_hanyu(hanyu, expected):
    assert tongyong(hanyu) == expected


def test_key_ignores_case_spacing_and_umlaut():
    assert key("Lü-dao") == key("Lvdao") == key("ludao") == "ludao"
    assert key("Nan'ao") == "nanao"
    # 英文改寫查表時用的 key 要跟產生表時一樣，不然拼法對不起來
    assert english_query._key("Chi'h Pen") == key("Chi'h Pen")


@pytest.mark.parametrize("name, parts", [
    ("林森路", ("林森", None, "路")),
    ("慈惠三街", ("慈惠", "三", "街")),
    ("中正路一段", ("中正", None, "路")),
    ("五福一路", ("五福", "一", "路")),
    ("中山大道", ("中山", None, "大道")),
])
def test_road_names_split_into_name_number_and_kind(name, parts):
    assert ROAD_PATTERN.match(name).groups() == parts


def test_committed_table_has_the_three_systems():
    with gzip.open(ROOT / "data_reference" / DEFAULT_OUT.name, "rt", encoding="utf-8") as f:
        data = json.load(f)
    for spelling in ("zhiben", "jhihben", "chihpen"):
        assert data["places"][spelling] == "知本"
    assert data["roads"]["duli||路"] == "都歷路"
    assert data["roads"]["cihui|3|街"] == "慈惠三街"
