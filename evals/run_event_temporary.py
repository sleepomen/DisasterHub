"""
真實事件對照，第二部分：把實際開設、資料集裡沒有的收容所加成臨時收容所，重跑淹水情境，看缺口變多少。

run_event_comparison.py 發現 2025 年馬太鞍溪溢流時，9/24 收容的人有 94% 住在資料集沒有的地方。
這支腳本回答接下來的問題：如果應變人員當時用 POST /api/temporary_shelters 把它們加進來，
容量缺口報告的淹水情境（同一套目的地規則與最小成本流）會差多少。

- 加進去的場所、座標與容量在事件檔的 opened_shelters（evals/datasets/events/），各附出處。
  容量用當天的安置人數，是下限；村里跟 API 沒給村里時一樣取最近的村里起點，所以警戒區的判斷也一樣
- 情境是警戒區所在的鄉鎮，用容量缺口報告的設定（人口重心、半徑 10 公里、淹水、步行）
- 要連資料庫：在 app 容器裡跑，結果從標準輸出寫回主機（容器裡的 /app 不能寫）

    docker exec disaster_app python evals/run_event_temporary.py > evals/results/event_mataian_2025_temporary.json

執行時會在資料庫裡暫時加入這幾處（約半分鐘，網站上也看得到），結束時一定刪掉；
資料庫裡已經有同名的避難所時直接停下，不動別人加的資料。檢索索引不更新，只用在模擬
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from models.shelter import Shelter  # noqa: E402
from services.simulation.capacity_report import DEMAND_FACTORS  # noqa: E402
from services.simulation.evacuation import DESIGNATED_HAZARD  # noqa: E402
from services.simulation.warning_zones import zone_hits  # noqa: E402

EVENT = os.path.join(ROOT, "evals", "datasets", "events", "mataian_2025.json")
# 實際開設的場所都在花蓮；之後加別的縣的事件時，前綴跟 api/temporary.py 一樣由縣名決定
REGION_TAGS = {"宜蘭縣": "YILAN", "花蓮縣": "HUALIEN", "臺東縣": "TAITUNG", "台東縣": "TAITUNG"}


def temporary_rows(event: dict, locate) -> list[Shelter]:
    """事件檔的 opened_shelters → 臨時收容所；locate 是 PopulationModel.locate（最近的村里起點）"""
    hazard = DESIGNATED_HAZARD[event["hazard"]]
    rows = []
    for s in event["opened_shelters"]["shelters"]:
        place = locate(s["lat"], s["lon"])
        if not place.get("township"):
            raise SystemExit(f"{s['name']} 的座標離所有村里都太遠，請檢查事件檔")
        rows.append(Shelter(
            name=f"[{REGION_TAGS[place['county']]}] {s['name']}", capacity=s["capacity"], lat=s["lat"], lon=s["lon"],
            address=s.get("address", ""), township=place["township"], village=place["village"],
            hazards=(hazard,), temporary=True, source_note=f"{event['name']}（{event['id']}）重現",
        ))
    return rows


def zone_townships(event: dict) -> list[str]:
    return sorted(event["warning_zone"]["villages"])


def scenario_row(sc: dict, temporary: set[str]) -> dict:
    return {
        "destinations": sc["destinations"], "capacity": sc["capacity"],
        "evacuees": sc["evacuees"]["1.0"],
        "unplaced": {str(f): sc["unplaced"][str(f)] for f in DEMAND_FACTORS},
        "temporary_used": sorted(n for n in sc["used"] if n in temporary),
    }


def compare(before: dict, after: dict, temporary: set[str]) -> list[dict]:
    """鄉鎮 → 加入前後的目的地、容量、未安置人數；沒有情境（範圍內沒人）的鄉鎮略過"""
    out = []
    for town in sorted(set(before) & set(after)):
        b, a = scenario_row(before[town], temporary), scenario_row(after[town], temporary)
        out.append({"township": town, "before": b, "after": a,
                    "unplaced_change": a["unplaced"]["1.0"] - b["unplaced"]["1.0"]})
    return out


def summarize(event: dict, rows: list[Shelter], zones: dict, scenarios: list[dict], radius_km: float) -> dict:
    return {
        "event": {k: event[k] for k in ("id", "name", "date", "hazard")},
        "radius_km": radius_km,
        "opened": [{"name": s.name, "capacity": s.capacity, "township": s.township, "village": s.village,
                    "warning_zone": zones.get(s.name, [])} for s in rows],
        "scenarios": scenarios,
    }


def render(summary: dict) -> str:
    lines = [f"# {summary['event']['name']}：加入實際開設的收容所", "",
             "| 場所 | 容量（下限） | 位置（最近的村里） | 警戒區 |", "|---|---:|---|---|"]
    for o in summary["opened"]:
        lines.append(f"| {o['name'].split('] ', 1)[-1]} | {o['capacity']} | {o['township']}{o['village']} | "
                     f"{'、'.join(o['warning_zone']) or '—'} |")
    lines += ["", f"淹水、半徑 {summary['radius_km']} 公里、基準疏散比例的未安置人數：", "",
              "| 情境 | 加入前 | 加入後 | 用到的臨時收容所 |", "|---|---:|---:|---|"]
    for sc in summary["scenarios"]:
        used = "、".join(n.split("] ", 1)[-1] for n in sc["after"]["temporary_used"]) or "—"
        lines.append(f"| {sc['township']} | {sc['before']['unplaced']['1.0']:,} | "
                     f"{sc['after']['unplaced']['1.0']:,} | {used} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--event", default=EVENT)
    args = parser.parse_args()
    with open(args.event, encoding="utf-8") as f:
        event = json.load(f)

    # 要連資料庫的放這裡：上面的函式在主機上、沒有資料庫也能測
    from repositories.shelter_repository import ShelterRepository
    from services.simulation.population import PopulationModel
    from tools.report.capacity_report import RADIUS_KM, run_scenario

    repo, model = ShelterRepository(), PopulationModel()
    rows = temporary_rows(event, model.locate)
    names = {s.name for s in rows}
    taken = names & {s.name for s in repo.get_all_shelters()}
    if taken:
        raise SystemExit(f"資料庫裡已經有 {'、'.join(sorted(taken))}，不覆蓋；撤除後再跑")
    towns = [t for t in model.townships if t["name"] in zone_townships(event)]

    def run() -> dict:
        out = {}
        for town in towns:
            sc = run_scenario(repo, model, town, event["hazard"], include_temporary=True)
            if sc is not None:
                out[town["name"]] = sc
        return out

    before = run()
    added = []
    try:
        for s in rows:
            if repo.add_temporary_shelter(s) is None:
                raise SystemExit(f"{s.name} 加不進去（名稱剛被別人用了）")
            added.append(s.name)
        after = run()
    finally:
        for name in added:
            repo.remove_temporary_shelter(name)

    summary = summarize(event, rows, zone_hits(rows, event["hazard"]), compare(before, after, names), RADIUS_KM)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print(render(summary), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
