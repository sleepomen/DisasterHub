"""請求內容的格式與範圍檢查（Pydantic）；超出範圍的請求在進到端點之前就回 422"""
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class SimulateRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90, description="緯度")
    lon: float = Field(..., ge=-180, le=180, description="經度")
    radius: float = Field(..., gt=0, le=100, description="半徑（公里），最大100km")
    type: str = Field(default="earthquake")
    # 疏散的「近」用哪一種交通方式的時間算：步行（等於道路距離最短）或開車（依道路等級的速度）
    mode: Literal["walk", "drive"] = "walk"

    @field_validator("type")
    @classmethod
    def validate_type(cls, v):
        allowed = {"earthquake", "flood", "fire"}
        if v not in allowed:
            raise ValueError(f"災害類型必須是 {allowed} 其中之一")
        return v


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500, description="使用者問題")
    # 回答語言。英文模式第一階段只翻回答：問題仍以中文最準（services/web/i18n.py）
    lang: Literal["zh", "en"] = "zh"


class OccupancyItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    current_ppl: int = Field(..., ge=0, le=1_000_000, description="目前收容人數")


class OccupancyRequest(BaseModel):
    occupancy: list[OccupancyItem] = Field(..., min_length=1, max_length=1000)


class NearestRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90, description="緯度")
    lon: float = Field(..., ge=-180, le=180, description="經度")
    limit: int = Field(default=5, ge=1, le=20, description="回傳筆數")
    mode: Literal["walk", "drive"] = "walk"


class TemporaryShelterRequest(BaseModel):
    """臨時收容所（api/temporary.py）。座標限在宜花東的範圍內，細的檢查（離村里多遠）在端點做"""
    name: str = Field(..., min_length=1, max_length=60, description="場所名稱，不含縣別前綴")
    lat: float = Field(..., ge=21.8, le=25.0, description="緯度")
    lon: float = Field(..., ge=120.8, le=122.2, description="經度")
    capacity: int = Field(..., ge=1, le=100_000, description="可收容人數")
    township: str = Field(default="", max_length=20)
    village: str = Field(default="", max_length=20)
    # 開設給哪幾類災害；空的代表沒指定，所有災害都會分配過去（跟名冊裡沒填類別的一樣）
    hazards: list[Literal["水災", "震災", "土石流", "海嘯"]] = Field(default_factory=list, max_length=4)
    address: str = Field(default="", max_length=200)
    source_note: str = Field(default="", max_length=200, description="開設依據，例如縣府公告")

    @field_validator("name", "township", "village", "address", "source_note")
    @classmethod
    def strip_text(cls, v):
        return v.strip()

    @field_validator("name")
    @classmethod
    def plain_name(cls, v):
        # 前綴由系統依縣別加上；名稱裡有方括號會跟前綴混在一起
        if not v or "[" in v or "]" in v:
            raise ValueError("名稱不能是空的，也不能有方括號")
        return v

    @field_validator("hazards")
    @classmethod
    def unique_hazards(cls, v):
        return list(dict.fromkeys(v))


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=200)
