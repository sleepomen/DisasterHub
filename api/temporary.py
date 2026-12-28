"""
臨時收容所：災害當下實際開設、但不在消防署避難收容處所名冊裡的場所。

2025 年馬太鞍溪堰塞湖溢流時，9/24 收容的 508 人裡有 479 人住在名冊沒有的地方（大進國小、光復高職體育館），
系統只認名冊，就推薦不出這些地方（docs/evaluation.md 的真實事件對照）。這裡讓應變人員把開設的場所加進來：
存在同一張 shelters 表，標記 temporary，所以半徑查詢、最近避難所、疏散分配、警戒區排除都直接算進去；
同步不會刪掉它們，名冊之後若收進同名場所就自動轉成正式避難所。容量缺口報告看的是名冊，不算它們。

新增與撤除要登入或帶寫入金鑰；清單公開，任何人都要查得到哪裡有開。
"""
import asyncio
import logging

from fastapi import APIRouter, Header, HTTPException, Request

from api import deps
from api.models import TemporaryShelterRequest
from models.shelter import Shelter
from services.simulation.population import NAMED_WITHIN_KM

logger = logging.getLogger(__name__)
router = APIRouter()

# 縣 → 名稱前綴，跟 services/ingest/fetcher.py 用檔名產生的前綴一樣
REGION_TAGS = {"宜蘭縣": "YILAN", "花蓮縣": "HUALIEN", "臺東縣": "TAITUNG", "台東縣": "TAITUNG"}


def _town(name: str) -> str:
    return (name or "").replace("臺", "台")


def place_of(request: TemporaryShelterRequest) -> dict:
    """
    鄉鎮、村里：有給就核對真的存在，沒給就用最近的村里起點（跟地圖選點的標籤同一套，鄉鎮交界附近可能標錯，
    所以建議給）。村里決定它在不在警戒區裡（services/simulation/warning_zones.py）
    """
    villages = deps.population_model.villages
    if request.township:
        rows = [v for v in villages if _town(v["township"]) == _town(request.township)]
        if not rows:
            raise HTTPException(status_code=422, detail=f"宜花東沒有「{request.township}」這個鄉鎮")
        if request.village:
            rows = [v for v in rows if v["village"] == request.village]
            if not rows:
                raise HTTPException(status_code=422, detail=f"{request.township}沒有「{request.village}」")
            return {"county": rows[0]["county"], "township": rows[0]["township"], "village": rows[0]["village"]}
        located = deps.population_model.locate(request.lat, request.lon)
        same = _town(located["township"]) == _town(request.township)
        return {"county": rows[0]["county"], "township": rows[0]["township"],
                "village": located["village"] if same else ""}
    located = deps.population_model.locate(request.lat, request.lon)
    if not located["township"]:
        raise HTTPException(
            status_code=422,
            detail=f"座標離宜花東任何村里都超過 {NAMED_WITHIN_KM} 公里，請確認座標，或直接給鄉鎮與村里",
        )
    return {k: located[k] for k in ("county", "township", "village")}


@router.get("/api/temporary_shelters")
async def list_temporary():
    shelters = await asyncio.to_thread(deps.repo.get_all_shelters)
    return deps.map_service.to_map_points([s for s in shelters if s.temporary])


@router.post("/api/temporary_shelters")
async def add_temporary(request: TemporaryShelterRequest, http_request: Request, x_api_key: str = Header(default="")):
    deps.require_write_access(http_request, x_api_key)
    place = place_of(request)
    shelter = Shelter(
        name=f"[{REGION_TAGS[place['county']]}] {request.name}", capacity=request.capacity,
        lat=request.lat, lon=request.lon, address=request.address,
        township=place["township"], village=place["village"], hazards=tuple(request.hazards),
        temporary=True, source_note=request.source_note,
    )
    try:
        saved = await asyncio.to_thread(deps.repo.add_temporary_shelter, shelter)
    except Exception:
        logger.exception("新增臨時收容所失敗")
        raise HTTPException(status_code=500, detail="新增臨時收容所失敗") from None
    if saved is None:
        raise HTTPException(status_code=409, detail=f"已經有叫「{request.name}」的避難所或臨時收容所")
    # 索引更新失敗不撤回：資料庫裡已經有了，地圖與模擬都看得到，只有聊天的名稱查詢要等下次同步
    try:
        await asyncio.to_thread(deps.vector_store.upsert_shelters, [saved])
    except Exception:
        logger.exception("臨時收容所 %s 已寫入資料庫，但索引更新失敗", saved.name)
    logger.info("新增臨時收容所 %s（%s%s，容量 %d）", saved.name, saved.township, saved.village, saved.capacity)
    return {"status": "success", "shelter": deps.map_service.to_map_points([saved])[0]}


@router.delete("/api/temporary_shelters/{name:path}")
async def remove_temporary(name: str, http_request: Request, x_api_key: str = Header(default="")):
    deps.require_write_access(http_request, x_api_key)
    try:
        removed = await asyncio.to_thread(deps.repo.remove_temporary_shelter, name)
    except Exception:
        logger.exception("撤除臨時收容所失敗")
        raise HTTPException(status_code=500, detail="撤除臨時收容所失敗") from None
    if not removed:
        raise HTTPException(status_code=404, detail=f"沒有叫「{name}」的臨時收容所（名冊裡的避難所不能從這裡刪）")
    try:
        await asyncio.to_thread(deps.vector_store.delete_shelters, [name])
    except Exception:
        logger.exception("臨時收容所 %s 已從資料庫撤除，但索引更新失敗", name)
    logger.info("撤除臨時收容所 %s", name)
    return {"status": "success", "name": name}
