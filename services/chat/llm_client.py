"""
呼叫 Ollama：模型只從送進去的避難所裡挑編號，回答由程式依編號寫出（見 ChatService.model_answer）。

以前是讓模型寫整段回答、再由回答防護（answer_guard）刪掉可疑的行。生成評測裡剩下的錯
全是名稱抄錯或抄短：光復自強外役監獄寫成光復自強外役監、國軍805醫院寫成805醫院，
檢索明明找對了，答案卻對不上；沒有設施字尾的錯名連防護都認不出來。
現在用 Ollama 的 format（JSON schema）把輸出限制成 {"shelter_ids": [...]}，編號只能從
這次送進去的清單裡選（enum），模型連寫出錯名的機會都沒有。

失敗一律拋例外，由 ChatService 轉成使用者看得懂的訊息
"""
import json
import logging

import requests

import config

logger = logging.getLogger(__name__)

# 問句可能是中文或英文，回答都由程式寫，所以只要一份提示。
# 2026-12-13 用 llama3.2:3b 試：只說「挑出問題問的避難所」時它常把五間全選；
# 講明「名稱或別名對不上的不要挑」之後，「外役監」只挑光復自強外役監獄
SYSTEM_PROMPT = """你是台灣東部（宜蘭、花蓮、台東）災害避難所查詢系統的篩選器。
【避難所資料】每一行開頭是編號。依【使用者問題】挑出問題問的避難所，只回它們的編號。
規則：
1. 問題指的是某一間（簡稱、俗稱、名稱的一部分）時，只挑那一間；同樣符合的有好幾間就都挑。
2. 名稱、別名或地點跟問題對不上的不要挑，不要為了湊數多挑。
3. 資料裡沒有問題問的避難所時，回空的清單。
4. 問題可能是中文或英文，資料是中文；依意思比對。"""


def selection_schema(ids: list[str]) -> dict:
    """輸出格式：編號只能是這次送進去的那幾個"""
    return {
        "type": "object",
        "properties": {"shelter_ids": {"type": "array", "items": {"type": "string", "enum": ids}}},
        "required": ["shelter_ids"],
    }


def payload(prompt: str, ids: list[str]) -> dict:
    """生成請求的內容。線上與評測共用同一份，評測量到的才跟線上同一個模型設定"""
    return {
        "model": config.OLLAMA_MODEL,
        "system": SYSTEM_PROMPT,
        "prompt": prompt,
        "stream": False,
        "format": selection_schema(ids),
        "keep_alive": config.OLLAMA_KEEP_ALIVE,
        "options": {
            "temperature": config.OLLAMA_TEMPERATURE,
            "num_predict": config.OLLAMA_NUM_PREDICT,
            "num_ctx": config.OLLAMA_NUM_CTX,
        },
    }


def choose(prompt: str, ids: list[str]) -> dict:
    """
    打 Ollama，一次拿完整的 JSON（response、done_reason、eval_count …）。
    不串流：輸出只是幾個編號，整段拿完才解析得了。失敗直接拋例外由呼叫端處理
    """
    response = requests.post(
        f"{config.OLLAMA_HOST}/api/generate",
        json=payload(prompt, ids),
        timeout=config.OLLAMA_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("error"):
        raise RuntimeError(f"Ollama 回報錯誤：{data['error']}")
    return data


def chosen_ids(response: str, ids: list[str]) -> list[str] | None:
    """
    模型挑的編號，依清單順序、去掉重複。解析不了（被 num_predict 截斷、格式不對）回 None。
    schema 已經限制只能是 ids 裡的值，這裡再檢查一次：舊版 Ollama 會忽略 format
    """
    try:
        data = json.loads(response)
    except (TypeError, ValueError):
        logger.warning("模型的選擇無法解析：%r", (response or "")[:200])
        return None
    picked = data.get("shelter_ids") if isinstance(data, dict) else None
    if not isinstance(picked, list):
        logger.warning("模型的選擇沒有 shelter_ids：%r", (response or "")[:200])
        return None
    allowed = set(picked) & set(ids)
    return [i for i in ids if i in allowed]
