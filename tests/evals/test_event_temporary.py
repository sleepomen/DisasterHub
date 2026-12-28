"""真實事件對照第二部分（evals/run_event_temporary.py）：不連資料庫的那幾步"""
import json
import pathlib

import pytest

from evals.run_event_temporary import compare, render, summarize, temporary_rows, zone_townships
from services.simulation.warning_zones import zone_hits

ROOT = pathlib.Path(__file__).resolve().parents[2]
EVENT = json.loads((ROOT / "evals" / "datasets" / "events" / "mataian_2025.json").read_text(encoding="utf-8"))


def fake_locate(places):
    return lambda lat, lon: places[(lat, lon)]


def test_event_file_lists_the_places_missing_from_the_dataset_with_sources():
    opened = EVENT["opened_shelters"]
    assert opened["capacity_source"].startswith("https://") and "OpenStreetMap" in opened["coordinate_source"]
    missing = {s["name"]: s["people"] for s in EVENT["sheltered"][0]["shelters"] if s["dataset_name"] is None}
    # 容量就是同一份新聞稿的安置人數，三處正好是資料集裡沒有的那三處
    assert {s["name"]: s["capacity"] for s in opened["shelters"]} == missing
    assert all(s["osm"].startswith("way/") for s in opened["shelters"])


def test_rows_are_flood_temporary_shelters_placed_like_the_api():
    places = {(s["lat"], s["lon"]): {"county": "花蓮縣", "township": "光復鄉", "village": "大同村"}
              for s in EVENT["opened_shelters"]["shelters"]}
    rows = temporary_rows(EVENT, fake_locate(places))
    assert [r.name for r in rows] == ["[HUALIEN] 光復高職體育館", "[HUALIEN] 大進國小", "[HUALIEN] 萬榮國小"]
    assert all(r.temporary and r.hazards == ("水災",) for r in rows)
    # 大同村在警戒區名單裡：淹水模擬不會把人分過去
    assert set(zone_hits(rows, "flood")) == {r.name for r in rows}
    assert zone_townships(EVENT) == ["光復鄉", "萬榮鄉", "鳳林鎮"]


def test_a_point_far_from_every_village_stops_the_run():
    with pytest.raises(SystemExit):
        temporary_rows(EVENT, lambda lat, lon: {"county": "", "township": "", "village": ""})


def scenario(unplaced, used):
    return {"destinations": 2, "capacity": 300, "evacuees": {"0.8": 400, "1.0": 500, "1.2": 600},
            "unplaced": {"0.8": max(unplaced - 100, 0), "1.0": unplaced, "1.2": unplaced + 100}, "used": used}


def test_compare_counts_the_change_and_the_temporary_shelters_used():
    temp = {"[HUALIEN] 大進國小"}
    rows = compare({"光復鄉": scenario(513, ["[HUALIEN] 光復國中"]), "萬榮鄉": scenario(0, [])},
                   {"光復鄉": scenario(203, ["[HUALIEN] 光復國中", "[HUALIEN] 大進國小"])}, temp)
    assert len(rows) == 1  # 只比兩邊都有情境的鄉鎮
    assert rows[0]["unplaced_change"] == -310
    assert rows[0]["after"]["temporary_used"] == ["[HUALIEN] 大進國小"]
    assert rows[0]["before"]["temporary_used"] == []
    summary = summarize({"id": "t", "name": "測試", "date": "2025-09-23", "hazard": "flood"}, [], {}, rows, 10)
    assert "| 光復鄉 | 513 | 203 | 大進國小 |" in render(summary)
