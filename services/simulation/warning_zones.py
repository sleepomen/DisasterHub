"""
潛勢圖資沒有、由主管機關另外劃定的警戒區（例如馬太鞍溪堰塞湖下游的 12 個村里）。

土石流潛勢範圍是多邊形，在資料庫裡用 PostGIS 比對；這類警戒區公布的是村里名單，沒有範圍圖，
所以用避難所資料本身的鄉鎮、村里欄位比對。2025 年馬太鞍溪溢流時，系統的淹水模擬會把人分到
警戒區裡的 9～11 間避難所，實際的收容所則開在警戒區外（docs/evaluation.md 的真實事件對照），
所以淹水模擬把這些避難所當成不能去，跟位在土石流潛勢範圍內的一樣。

資料在 data_reference/warning_zones.json，每一筆附出處；讀不到時退回「沒有警戒區」，模擬本身不能因此失敗
"""
import json
import logging
from functools import cache
from pathlib import Path

logger = logging.getLogger(__name__)

ZONE_FILE = Path(__file__).resolve().parents[2] / "data_reference" / "warning_zones.json"


def _town(name: str) -> str:
    return (name or "").replace("臺", "台")


@cache
def load_zones(path: Path | str = ZONE_FILE) -> tuple[dict, ...]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.error("警戒區資料載入失敗（%s）：%s，模擬不排除警戒區內的避難所", path, e)
        return ()
    return tuple(raw.get("zones", []))


def zone_hits(shelters: list, sim_type: str, zones: tuple[dict, ...] | None = None) -> dict[str, list[str]]:
    """這次災害類型適用的警戒區裡有哪些避難所 → 所在警戒區名稱"""
    zones = load_zones() if zones is None else zones
    keys = {}
    for zone in zones:
        if sim_type not in zone.get("hazards", []):
            continue
        for town, villages in zone["villages"].items():
            for village in villages:
                keys.setdefault((_town(town), village), []).append(zone["name"])
    return {s.name: keys[(_town(s.township), s.village)] for s in shelters if (_town(s.township), s.village) in keys}


def zone_name_en(name: str, zones: tuple[dict, ...] | None = None) -> str:
    zones = load_zones() if zones is None else zones
    return next((z.get("name_en") or name for z in zones if z["name"] == name), name)
