"""
小地名與路名的拼音對照表：英文問句裡的「Zhiben」「Linsen Road」「Cihui 3rd Street」換回資料裡的中文。

資料裡的地名（OSM 地名點，data_reference/east_places.json）與路名（路網，east_roads.json.gz）只有中文，
英文模式以前只認得鄉鎮，「near Zhiben」只能回答找不到。台灣的路牌與地圖混用三套拼音，同一條路可能寫成
Zhongzheng（漢語）、Jhongjheng（通用）、Chungcheng（威妥瑪），所以每個名稱三套都產生：
- 漢語、威妥瑪：pypinyin（破音字全部讀法都列，「都歷」預設讀 dou，路牌寫的是 Duli）
- 通用：由漢語拼音依規則換（zh→jh、q→c、x→s、zhi→jhih、feng→fong…），pypinyin 沒有這一套

輸出 data_reference/english_place_names.json.gz（約兩萬筆拼法，壓縮後約 200 KB），由 services/chat/english_query.py 查表；
上線時只是查字典，不需要 pypinyin，也不叫模型。拼音對不起來的英文名稱（Green Island、Taroko）不在這裡。

同一個拼法對到不同中文時（中華路、忠華路都是 zhonghua）留路網裡路段最多的那個；地名留第一個。

    docker run --rm -v "<專案根目錄>":/work -w /work python:3.12-slim \\
        sh -c "pip install -q pypinyin && python tools/data/build_english_names.py"
"""
import argparse
import datetime
import gzip
import itertools
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLACES = ROOT / "data_reference" / "east_places.json"
ROADS = ROOT / "data_reference" / "east_roads.json.gz"
DEFAULT_OUT = ROOT / "data_reference" / "english_place_names.json.gz"

# 路段欄位：[source, target, length, highway, polyline, oneway, name, ref, bridge, lanes]
ROAD_NAME_FIELD = 6
NUMERALS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
# 「中正路一段」「慈惠三街」「中山大道」：名稱、第幾條（三街）、類型。段不收，問句寫不寫段都對得到同一條路
ROAD_PATTERN = re.compile(r"^([一-鿿]{1,8}?)([一二三四五六七八九十])?(路|街|大道)(?:[一二三四五六七八九十]+段)?$")
CJK_ONLY = re.compile(r"^[一-鿿]+$")
MIN_PLACE, MAX_PLACE = 2, 8
# 一個字最多取幾種讀法、一個名稱最多產生幾種拼法：「樂合」的「樂」有五種讀法
READINGS_PER_CHAR = 3
MAX_SPELLINGS = 24

# 通用拼音：整個音節不同的
TONGYONG_WHOLE = {"zhi": "jhih", "chi": "chih", "shi": "shih", "ri": "rih", "zi": "zih", "ci": "cih", "si": "sih"}


def key(latin: str) -> str:
    """比對用的寫法：小寫、只留字母，ü/v 當成 u（Lüdao、Lvdao、Ludao 都一樣）"""
    text = latin.lower().replace("ü", "u").replace("v", "u")
    return re.sub(r"[^a-z]", "", text)


def tongyong(syllable: str) -> str:
    """漢語拼音音節（無聲調，ü 寫成 v）→ 通用拼音"""
    if syllable in TONGYONG_WHOLE:
        return TONGYONG_WHOLE[syllable]
    s = syllable.replace("v", "yu")
    if s[:1] in "jqx" and s[1:2] == "u":
        s = s[0] + "yu" + s[2:]
    if s.startswith("zh"):
        s = "jh" + s[2:]
    elif s.startswith("q"):
        s = "c" + s[1:]
    elif s.startswith("x"):
        s = "s" + s[1:]
    if s.endswith("iu"):
        s = s[:-2] + "iou"
    elif s.endswith("ui"):
        s = s[:-2] + "uei"
    if s in ("wen",):
        s = "wun"
    elif s[:1] in "bpmfw" and s[1:] == "eng":
        s = s[0] + "ong"
    return s


def spellings(chinese: str) -> set[str]:
    """一個中文名稱的所有拼法（key 之後）：漢語、通用、威妥瑪，破音字各種讀法"""
    from pypinyin import Style, pinyin

    out = set()
    hanyu = [r[:READINGS_PER_CHAR] for r in pinyin(chinese, style=Style.NORMAL, heteronym=True)]
    wade = [r[:READINGS_PER_CHAR] for r in pinyin(chinese, style=Style.WADEGILES, heteronym=True)]
    for combo in itertools.islice(itertools.product(*hanyu), MAX_SPELLINGS):
        out.add(key("".join(combo)))
        out.add(key("".join(tongyong(s) for s in combo)))
    for combo in itertools.islice(itertools.product(*wade), MAX_SPELLINGS):
        out.add(key("".join(combo)))
    return {s for s in out if s}


def place_names(path: Path) -> list[str]:
    """OSM 地名點的各種寫法（「馬太鞍部落」也收「馬太鞍」），只留全中文、2～8 個字的"""
    data = json.loads(path.read_text(encoding="utf-8"))
    names = []
    for place in data["places"]:
        for form in place["forms"]:
            if CJK_ONLY.match(form) and MIN_PLACE <= len(form) <= MAX_PLACE and form not in names:
                names.append(form)
    return names


def road_names(path: Path) -> Counter:
    """路網裡的路名與路段數（中正路一段、二段算同一條「中正路」）"""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        edges = json.load(f)["edges"]
    counts = Counter()
    for edge in edges:
        name = edge[ROAD_NAME_FIELD] if len(edge) > ROAD_NAME_FIELD else ""
        m = ROAD_PATTERN.match(name or "")
        if m and len(m.group(1)) >= 1:
            counts[f"{m.group(1)}{m.group(2) or ''}{m.group(3)}"] += 1
    return counts


def build(places: list[str], roads: Counter) -> dict:
    place_map = {}
    for name in places:
        for spelling in spellings(name):
            place_map.setdefault(spelling, name)
    road_map, best = {}, {}
    for full, count in roads.most_common():
        m = ROAD_PATTERN.match(full)
        base, numeral, kind = m.group(1), m.group(2), m.group(3)
        number = NUMERALS[numeral] if numeral else ""
        for spelling in spellings(base):
            road_key = f"{spelling}|{number}|{kind}"
            if road_key not in road_map or count > best[road_key]:
                road_map[road_key], best[road_key] = full, count
    return {"places": dict(sorted(place_map.items())), "roads": dict(sorted(road_map.items()))}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    source = json.loads(PLACES.read_text(encoding="utf-8"))["source"]
    tables = build(place_names(PLACES), road_names(ROADS))
    out = {
        "type": "english_place_names",
        "source": source,
        "romanization": "pypinyin（漢語拼音、威妥瑪）＋通用拼音（由漢語拼音換）",
        "built": datetime.date.today().isoformat(),
        **tables,
    }
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"places {len(tables['places'])} spellings, roads {len(tables['roads'])} spellings → {args.out}")


if __name__ == "__main__":
    main()
