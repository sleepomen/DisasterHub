"""主管機關劃定的警戒區（村里名單）：淹水模擬不把人分到警戒區裡的避難所，回答說得出原因"""
import json
import pathlib
from unittest.mock import MagicMock

from models.shelter import Shelter
from services.simulation.scenario import destinations_for
from services.simulation.text import exclusion_lines, impacted_lines
from services.simulation.warning_zones import ZONE_FILE, load_zones, zone_hits

ROOT = pathlib.Path(__file__).resolve().parents[2]
ZONES = ({"name": "測試溪警戒區", "name_en": "the Test Creek warning zone", "hazards": ["flood"],
          "villages": {"光復鄉": ["大馬村"], "臺東市": ["中心里"]}},)


def shelter(name, township="光復鄉", village="大馬村", hazards=("水災", "震災")):
    return Shelter(f"[HUALIEN] {name}", 100, 23.67, 121.42, township=township, village=village, hazards=hazards)


def test_hits_match_township_and_village_for_the_zone_hazard_only():
    shelters = [shelter("區內"), shelter("同名村別鄉", township="鳳林鎮"), shelter("台東區內", "台東市", "中心里")]
    assert zone_hits(shelters, "flood", ZONES) == {
        "[HUALIEN] 區內": ["測試溪警戒區"], "[HUALIEN] 台東區內": ["測試溪警戒區"],
    }
    assert zone_hits(shelters, "earthquake", ZONES) == {}


def test_flood_destinations_skip_the_zone_and_keep_one_reason_per_shelter(monkeypatch):
    monkeypatch.setattr("services.simulation.scenario.zone_hits", lambda s, t: zone_hits(s, t, ZONES))
    impacted = [shelter("區內"), shelter("區外", village="大進村"), shelter("區內也在潛勢範圍"),
                shelter("區內只收震災", hazards=("震災",))]
    repo = MagicMock()
    repo.shelter_hazard_distances.return_value = {"[HUALIEN] 區內也在潛勢範圍": [("花縣DF100", 0.0)],
                                                  "[HUALIEN] 區內": [("花縣DF101", 150.0)]}
    chosen = destinations_for(repo, impacted, "flood")
    assert [s.name for s in chosen.shelters] == ["[HUALIEN] 區外"]
    assert chosen.warning == {"[HUALIEN] 區內": ["測試溪警戒區"]}
    assert chosen.excluded == {"[HUALIEN] 區內也在潛勢範圍": ["花縣DF100"]}
    assert chosen.undesignated == ["[HUALIEN] 區內只收震災"]
    # 在警戒區裡的不再說「靠近潛勢範圍、仍列為目的地」
    assert chosen.near == {}
    assert chosen.unusable == {"[HUALIEN] 區內", "[HUALIEN] 區內也在潛勢範圍"}


def test_answers_name_the_zone_in_both_languages(monkeypatch):
    monkeypatch.setattr("services.simulation.text.zone_name_en", lambda name: "the Test Creek warning zone")
    sim = {
        "impacted_shelters": [shelter("區內"), shelter("區外", village="大進村")],
        "evacuation": {"assigned": {"[HUALIEN] 區外": 50}, "placed": 50, "unplaced": 0,
                       "warning_zone": {"[HUALIEN] 區內": ["測試溪警戒區"]}},
    }
    assert exclusion_lines(sim) == ["以下避難所位於測試溪警戒區的村里內，本次未列為疏散目的地：區內。"]
    assert exclusion_lines(sim, "en") == [
        "These shelters are in the villages of the Test Creek warning zone and were not used as evacuation destinations: 區內."
    ]
    zh = impacted_lines(sim)
    assert zh[1].endswith("（位於測試溪警戒區的村里內，本次未列為疏散目的地）")
    assert "未列為" not in zh[2]
    assert impacted_lines(sim, "en")[1].endswith(
        " (in the villages of the Test Creek warning zone; not used as a destination)")


def test_missing_zone_file_means_no_zones():
    assert load_zones(ROOT / "no_such_file.json") == ()


def test_zone_file_villages_exist_and_cite_a_source():
    """每個警戒區村里都要對得上人口資料（打錯字的村里會默默比對不到），每一筆都有出處"""
    villages = json.loads((ROOT / "data_reference" / "east_villages.json").read_text(encoding="utf-8"))["villages"]
    known = {(v["township"].replace("臺", "台"), v["village"]) for v in villages}
    zones = load_zones(ZONE_FILE)
    assert zones
    for zone in zones:
        assert zone["source"]["url"].startswith("https://") and zone["hazards"]
        for town, names in zone["villages"].items():
            for name in names:
                assert (town.replace("臺", "台"), name) in known, f"{zone['name']}：{town}{name}"
