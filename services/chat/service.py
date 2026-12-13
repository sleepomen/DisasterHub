"""
聊天服務：依問題類型組出資料（context）或直接回答（early_reply）。需要模型時，模型只從資料裡挑避難所編號，
回答一樣由程式寫（model_answer）。

拆出去的部分：
- services/chat/intent.py      問句要走哪條路、抓座標
- services/chat/replies.py     固定回覆與英文翻譯
- services/simulation/text.py  模擬結果寫成文字
- services/chat/shelter_names.py    避難所名稱、錯字、查無此間
- services/chat/llm_client.py       呼叫 Ollama
- services/retrieval/knowledge.py        防災知識段落的組字
"""
import copy
import logging
import threading
import time
from dataclasses import dataclass, field

import config
from services.chat import english_query, intent, llm_client, query_rules
from services.chat.alert_answer import alert_answer, asks_current_alerts
from services.chat.direct_answer import chosen_answer, nearest_answer, related_answer
from services.chat.replies import (
    AI_UNAVAILABLE,
    GENERIC_ERROR,
    KNOWLEDGE_UNAVAILABLE,
    NEEDS_COORDS_REPLY,
    NO_IMPACTED_REPLY,
    NO_KNOWLEDGE_REPLY,
    NO_NEARBY_REPLY,
    NO_RELEVANT_REPLY,
    NO_SIMULATION_REPLY,
    NOT_SIMULATED_REPLY,
    data_info_reply,
    tr,
    unknown_place_reply,
)
from services.chat.shelter_names import display_name, known_names_of, typo_note, unknown_shelter_reply
from services.geo.places import PlaceIndex, load_osm_places, place_label
from services.geo.routing import nearest_by_road
from services.retrieval.knowledge import (
    KNOWLEDGE_HEADER,
    KNOWLEDGE_MARK,
    SHELTER_HEADER,
    KnowledgeChunk,
    KnowledgeHit,
    KnowledgeStore,
    knowledge_answer,
    knowledge_context,
    knowledge_text,
    sources_text,
)
from services.retrieval.shelter_profile import aliases_of
from services.retrieval.vector_store import NO_DATA, NO_MATCH, VectorStore
from services.simulation.evacuation import HAZARD_WARN_M, split_hazard_hits
from services.simulation.text import simulation_answer
from services.web.metrics import metrics

logger = logging.getLogger(__name__)

# 答案從哪裡來，以及生成的結局
OUTCOME_COUNTERS = (
    "chat.answer.early_reply",
    # early_reply 裡由程式排好的避難所清單／點名回答（不是拒答或固定句）
    "chat.answer.direct",
    "chat.answer.generated",
    "chat.generation.ok",
    # 模型一間都沒挑、或回覆解析不了，改照檢索順序列出
    "chat.generation.fallback",
    "chat.generation.unavailable",
)
metrics.register(*OUTCOME_COUNTERS)


class ShelterContext(str):
    """
    要交給模型挑的資料：文字跟以前一樣（評測拿它算分、混合題前面接知識段落），
    另外帶著檢索到的那幾筆 Hit，模型挑的編號才對得回 metadata
    """
    hits: list

    def __new__(cls, text: str, hits: list):
        obj = super().__new__(cls, text)
        obj.hits = list(hits)
        return obj


@dataclass
class ModelAnswer:
    """model_answer 的結果。raw 是 Ollama 的原始回應（評測要 token 數與 done_reason）"""
    text: str
    ids: list[str]
    chosen: list[str] | None
    raw: dict = field(default_factory=dict)

    @property
    def fallback(self) -> bool:
        return not self.chosen


class ChatService:
    def __init__(self, vector_store: VectorStore, repo=None, knowledge: KnowledgeStore | None = None):
        self.vector_store = vector_store
        self.repo = repo
        # 沒有給（測試、評測腳本）時知識題回固定的「無法使用」，其他路由照常
        self.knowledge = knowledge
        # 模擬快照是全域共用狀態，會被請求執行緒同時讀寫：
        # 寫入一律持鎖，讀取一律拿深拷貝，就不會讀到改到一半的清單
        self._lock = threading.Lock()
        self.latest_simulation: dict = {}
        # 小地名索引，第一次問到小地名才建（要讀全部避難所）
        self._places: PlaceIndex | None = None

    def set_simulation(self, simulation: dict):
        with self._lock:
            self.latest_simulation = simulation

    def clear_simulation(self):
        with self._lock:
            self.latest_simulation = {}

    def _snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self.latest_simulation)

    def has_simulation(self) -> bool:
        with self._lock:
            return bool(self.latest_simulation)

    def refresh_occupancy(self, shelters) -> None:
        """
        模擬回寫佔用數後，把 latest_simulation 裡快照的受影響清單同步成資料庫最新值，
        「哪些受影響」這類直接讀快照的問題才不會回答舊數字。
        """
        lookup = {s.name: s for s in shelters}
        with self._lock:
            if not self.latest_simulation:
                return
            # 快照存的是 Shelter 物件，所以直接換成資料庫最新的那一個，
            # 不必逐欄位覆寫（以前是 dict，改一個欄位就要記得同步 remaining）
            impacted = [lookup.get(s.name, s) for s in self.latest_simulation.get("impacted_shelters", [])]
            self.latest_simulation["impacted_shelters"] = impacted

            # 人口摘要的總剩餘空間也要跟著逐筆數字走；模擬當下的值另外留一份，
            # 可安置 / 缺口這些規劃數字才有基準可以對照
            population = self.latest_simulation.get("population")
            if population and "total_remaining" in population:
                population.setdefault("initial_remaining", population["total_remaining"])
                current = sum(s.remaining for s in impacted)
                population["total_remaining"] = current
                population["placed"] = max(0, int(population["initial_remaining"]) - current)

    def _is_simulation_followup(self, message: str) -> bool:
        return self.has_simulation() and intent.mentions_simulation_followup(message)

    def _is_simulation_query(self, message: str) -> bool:
        return intent.is_explicit_simulation_query(message) or self._is_simulation_followup(message)

    def _get_simulation_context(self, user_message: str = "", lang: str = "zh") -> tuple[str | None, str | None]:
        """
        回傳 (context, early_reply)，跟 build_context 同一個形狀。模擬追問一律由程式回答
        （services/simulation/text.simulation_answer），依問題問的是分配、未安置、受影響、排除或建議組出來。
        以前交給模型重抄：長清單會截斷、問「有沒有被排除」5 題錯 4 題（evals/run_simulation_eval.py）
        """
        sim = self._snapshot()
        if not sim:
            return None, NOT_SIMULATED_REPLY
        if not sim.get("impacted_shelters"):
            return None, NO_IMPACTED_REPLY
        metrics.incr("chat.answer.direct")
        return None, simulation_answer(sim, intent.simulation_topics(user_message), lang)

    def _debris_flow_shelters(self) -> tuple[dict[str, list[str]], dict[str, dict]]:
        """
        (位在土石流潛勢溪流影響範圍內的, 範圍外 HAZARD_WARN_M 公尺內的)。
        查不到就當作沒有，不讓最近避難所查詢跟著失敗
        """
        try:
            return split_hazard_hits(self.repo.shelter_hazard_distances("debris_flow", HAZARD_WARN_M))
        except Exception:
            logger.exception("查詢土石流潛勢區域失敗")
            return {}, {}

    def _get_nearest_context(self, lat: float, lon: float, lang: str = "zh") -> tuple[str | None, str | None]:
        """
        回傳 (context, early_reply)。答案由程式排好、直接回給使用者（見 direct_answer.nearest_answer），
        不再交給模型重抄：重抄會把名稱和距離配錯。查不到或查壞了是固定回覆
        """
        if self.repo is None:
            logger.error("地理查詢無法進行：repo 未初始化")
            return None, GENERIC_ERROR
        try:
            results = nearest_by_road(self.repo, lat, lon, limit=5)
            if not results:
                return None, NO_NEARBY_REPLY
            inside, near = self._debris_flow_shelters()
            metrics.incr("chat.answer.direct")
            return None, nearest_answer(lat, lon, results, inside, near, lang)
        except Exception:
            logger.exception("地理查詢失敗")
            return None, GENERIC_ERROR

    def _place_index(self) -> PlaceIndex:
        """第一次用到才建：OSM 地名加上避難所資料的村里。讀不到避難所就只用 OSM 地名"""
        if self._places is None:
            try:
                shelters = self.repo.get_all_shelters() if self.repo is not None else []
            except Exception:
                logger.exception("讀取避難所失敗，小地名只用 OSM 地名")
                shelters = []
            self._places = PlaceIndex(load_osm_places(), shelters)
        return self._places

    def _find_place(self, user_message: str):
        try:
            return self._place_index().find(user_message)
        except Exception:
            # 地名比對壞掉不能讓整題失敗，交給後面的路由
            logger.exception("小地名比對失敗")
            return None

    def _get_place_context(self, name: str, places: list, lang: str = "zh") -> tuple[str | None, str | None]:
        """
        小地名附近的避難所，由程式依道路距離回答。同名的地方（2～3 處）各列最近的 3 間，
        並說明是哪個鄉鎮的；只有一處就列 5 間
        """
        if self.repo is None:
            return None, GENERIC_ERROR
        try:
            inside, near = self._debris_flow_shelters()
            limit = 5 if len(places) == 1 else 3
            sections = []
            for place in places:
                results = nearest_by_road(self.repo, place.lat, place.lon, limit=limit)
                if results:
                    sections.append(nearest_answer(
                        place.lat, place.lon, results, inside, near, lang, place=place_label(place, len(places)),
                    ))
            if not sections:
                return None, NO_NEARBY_REPLY
            if len(sections) > 1:
                head = (f"There are {len(sections)} places called 「{name}」:" if lang == "en"
                        else f"有 {len(sections)} 個地方叫「{name}」，分別列出：")
                sections.insert(0, head)
            metrics.incr("chat.answer.direct")
            return None, "\n\n".join(sections)
        except Exception:
            logger.exception("小地名查詢失敗")
            return None, GENERIC_ERROR

    def build_context(self, user_message: str, lang: str = "zh"):
        """
        回傳 (context, early_reply)。lang="en" 時 early_reply 是英文（固定句在這裡統一翻譯，
        清單、知識原文、查無這些帶資料的回覆在產生時就用英文）；context 永遠是中文，那是給模型的資料
        """
        # 英文問句先換成規則層認得的中文關鍵字（services/chat/english_query.py）；
        # 中文問句原樣通過。送給模型的仍是 chat_stream 手上的原句
        if english_query.is_english(user_message):
            protected = [n for n in known_names_of(self._shelter_metadata() or []) if english_query.is_english(n)]
            user_message = english_query.rewrite(user_message, protected)
        context, early_reply = self._build_context(user_message, lang)
        return context, tr(early_reply, lang)

    def _build_context(self, user_message: str, lang: str):
        """
        根據問題類型選擇對應查詢方式，回傳 (context, early_reply)。判斷順序：
        1. 範圍外縣市 → 直接拒答，不管有沒有模擬在跑
        2. 明確問模擬結果 → 直接讀模擬快照（最精確）
        3. 有座標的地理距離查詢 → PostGIS ST_Distance；沒座標也沒地名才回頭要座標，
           「知本附近」「中華路一段附近」這種有地點線索的交給檢索
        4. 模擬進行中的追問（建議 / 空間 / 缺口）→ 模擬快照
        5. 沒模擬卻要疏散建議 → 請先跑模擬
        6. 其餘 → 規則層篩選 + ChromaDB 語意檢索（容量排名也走這裡）

        在這些之前先看是不是防災知識題（「颱風前要準備什麼」「黃色警戒是什麼意思」）：
        只問知識的直接回知識文件原文（early_reply，不打模型）；同時要避難所的，
        context 前面放知識段落、後面放避難所資料，由 chat_stream 先送原文再讓模型列避難所。
        模擬相關的問題優先走模擬，「模擬中怎麼疏散」要的是這次的分配，不是一般須知
        """
        # 「現在有土石流警戒嗎」：系統有即時警戒，由程式讀出來回答；不然知識路由會拿警戒等級的定義來答
        if asks_current_alerts(user_message) and not self._is_simulation_query(user_message):
            metrics.route("alerts")
            return None, self._alert_answer(user_message, lang)

        # 問即時消息（颱風到哪了、災情、路況）：系統沒有，放在知識之前，「地震最新消息」才不會拿到地震須知
        if query_rules.live_info_topic(user_message) and not self._is_simulation_query(user_message):
            metrics.route("live_info")
            return None, query_rules.live_info_reply(lang)

        knowledge = query_rules.knowledge_request(user_message)
        if knowledge is None or self._is_simulation_query(user_message):
            return self._shelter_context(user_message, lang)

        if not knowledge.mixed:
            metrics.route("knowledge")
            hits = self._knowledge_hits(knowledge.search_text, knowledge.hazards)
            if hits is None:
                return None, KNOWLEDGE_UNAVAILABLE
            if not hits:
                return None, NO_KNOWLEDGE_REPLY
            chunks = [h.chunk for h in hits]
            return None, knowledge_answer(chunks, lang) + self._related_topics(knowledge, chunks, lang)

        hits = self._knowledge_hits(knowledge.search_text, knowledge.hazards)
        if not hits:
            # 知識那邊沒東西就跟沒有這條路由一樣
            return self._shelter_context(user_message, lang)
        # 避難所那一側只拿問避難所的那半句去查，行為才跟單獨問一樣：
        # 「地震了在家要怎麼辦，附近收容所還有空位嗎」整句去查不會要座標，評測裡避難所資料是空的，
        # 模型就編出「宜蘭縣宜蘭市中正路123號」整串假避難所
        context, early_reply = self._shelter_context(query_rules.shelter_clauses(user_message), lang)
        metrics.route("knowledge_mixed")
        chunks = [h.chunk for h in hits]
        if context is None or not context.strip():
            # 避難所那邊是固定回覆（要座標、範圍外、沒有相關資料）或資料是空的：不打模型，
            # 知識原文照樣給，固定回覆接在後面（「沒有相關資料」那句只會讓人以為知識也沒有，不接）
            note = tr(early_reply, lang) if early_reply and early_reply != NO_RELEVANT_REPLY else ""
            parts = [knowledge_text(chunks, lang), note, sources_text(chunks, lang)]
            return None, "\n\n".join(part for part in parts if part)
        return ShelterContext(f"{knowledge_context(hits)}\n\n{SHELTER_HEADER}\n{context}", context.hits), None

    def _related_topics(self, knowledge, chunks: list[KnowledgeChunk], lang: str) -> str:
        """字面向量（輕量模式）時，在知識回答後面附上其他可能相關的段落標題；bge-m3 夠準，不附"""
        if not config.LEXICAL:
            return ""
        try:
            titles = self.knowledge.related_titles(
                knowledge.search_text, knowledge.hazards, chunks, is_question=self._asks_knowledge_only,
            )
        except Exception:
            logger.exception("查詢相關知識段落失敗")
            return ""
        if not titles:
            return ""
        quoted = "".join(f"「{t}」" for t in titles)
        if lang == "en":
            return f"\n\nIf this is not what you asked, you can ask one of these instead: {quoted}"
        return f"\n\n如果這不是你要問的，也可以直接問：{quoted}"

    def _asks_knowledge_only(self, text: str) -> bool:
        """這句話照問會走到純知識路由（建議的標題要照問得到）"""
        request = query_rules.knowledge_request(text)
        return request is not None and not request.mixed and not self._is_simulation_query(text)

    def _knowledge_hits(self, user_message: str, hazards: list[str]) -> list[KnowledgeHit] | None:
        """距離門檻以內的知識段落；知識庫沒載入或查詢失敗回 None"""
        if self.knowledge is None or not self.knowledge.ensure_ready():
            return None
        try:
            hits = self.knowledge.search(user_message, hazards=hazards)
        except Exception:
            logger.exception("防災知識檢索失敗")
            return None
        hits = [h for h in hits if h.distance <= config.KNOWLEDGE_MAX_DISTANCE]
        metrics.incr("knowledge.hit" if hits else "knowledge.no_match")
        return hits

    def knowledge_chunks(self, text: str | None) -> list[KnowledgeChunk]:
        """混合題 context 或純知識題回答裡的知識段落（依「■ 標題」找回）"""
        if self.knowledge is None or not text:
            return []
        by_title = {c.title: c for c in self.knowledge.chunks.values()}
        titles = [line[len(KNOWLEDGE_MARK):] for line in text.splitlines() if line.startswith(KNOWLEDGE_MARK)]
        return [by_title[t] for t in titles if t in by_title]

    def _shelter_context(self, user_message: str, lang: str = "zh"):
        """避難所這一側的路由（build_context 的 1～6）。固定句回中文，由 build_context 統一翻譯"""
        names = known_names_of(self._shelter_metadata() or [])
        plan = query_rules.analyze(user_message, known_names=names)
        if plan.out_of_scope:
            metrics.route("out_of_scope")
            return None, query_rules.out_of_scope_reply(plan.out_of_scope, lang)

        # 問的不是避難所（天氣、醫院、補助…）。不能只靠距離門檻：有範圍內地名的問句
        # 會產生 metadata 篩選，而門檻在那條路徑上依設計被跳過
        if plan.off_topic:
            metrics.route("off_topic")
            return None, query_rules.off_topic_reply(plan.off_topic, lang)

        # 錯一個字的避難所名稱（涙強國小）先改成真實名稱再檢索，才會走「點名」那條路、只送那一間；
        # 不改的話只剩「國小」篩選，模型要從一整串學校裡自己猜，實測會把容量答錯。
        # chat_stream 已經改過時這裡找不到錯字，不會重複處理
        corrected, _ = self.correct_typo(user_message)
        if corrected != user_message:
            user_message = corrected
            plan = query_rules.analyze(user_message, ignore_off_topic=True)

        if intent.is_explicit_simulation_query(user_message):
            metrics.route("simulation")
            return self._get_simulation_context(user_message, lang)

        # 小地名（「知本附近」「我在七星潭」）：換成座標，跟給座標一樣由程式依道路距離回答。
        # 有座標的照舊走 nearest
        if intent.extract_coords(user_message) is None:
            place = self._find_place(user_message)
            if place is not None:
                metrics.route("place")
                return self._get_place_context(*place, lang)

        if intent.is_geo_query(user_message):
            coords = intent.extract_coords(user_message)
            if coords is not None:
                metrics.route("nearest")
                return self._get_nearest_context(*coords, lang)
            if not self._is_simulation_followup(user_message) and intent.needs_coordinates(user_message):
                metrics.route("needs_coords")
                return None, NEEDS_COORDS_REPLY

        if self._is_simulation_followup(user_message):
            metrics.route("simulation")
            return self._get_simulation_context(user_message, lang)

        # 問資料本身（有沒有新增、多久更新）：資料沒有新增日期，模型只會編一個答案
        if intent.asks_about_data_freshness(user_message):
            metrics.route("data_info")
            return None, data_info_reply(len(self._shelter_metadata() or []), lang)

        # 「龜山島附近」：指了一個地方，但它不是座標、不在地名索引裡，也不是鄉鎮、路名、設施或某間避難所。
        # 交給語意檢索只會找到字面相近的別處避難所，所以直接說找不到
        place = self._unknown_place(user_message, plan, names)
        if place is not None:
            metrics.route("unknown_place")
            return None, unknown_place_reply(place, lang)

        if intent.asks_evacuation_advice(user_message):
            metrics.route("no_simulation_advice")
            return None, NO_SIMULATION_REPLY

        # 點名了資料裡沒有的場所（頭城國中、花蓮縣立游泳池）：由程式直接回答沒有這間，不交給模型。
        # 實測 llama3.2:3b 會替它編出容量與地址，或拿名稱相近的那間來答，連明寫的提示標頭都不照做
        unknown = self._unknown_shelter(user_message, lang)
        if unknown is not None:
            metrics.route("unknown_name")
            return None, unknown

        # 沒有地名、設施、容量條件，也沒有任何跟避難相關的線索（借錢、洗衣服、顧小孩）：
        # 這條路上距離門檻分不開離題與正當問題，交給模型的話它會列出一串避難所
        if not (plan.has_filter or plan.order_by_capacity) and self._lacks_shelter_clue(user_message):
            metrics.route("no_clue")
            return None, NO_RELEVANT_REPLY

        # 查詢向量要打 Ollama embedding，Ollama 掛掉時這裡會先炸；
        # 要回跟生成失敗一樣的降級訊息，而不是讓 /api/chat 變成 500
        metrics.route("rag")
        try:
            result = self.vector_store.search_result(user_message, plan=plan)
        except Exception:
            logger.exception("向量檢索失敗")
            return None, AI_UNAVAILABLE
        if result.text in (NO_DATA, NO_MATCH):
            return None, NO_RELEVANT_REPLY
        # 清單、排名、概況、點名：程式已經排好答案，不交給模型重抄（見 services/chat/direct_answer.py）
        direct = result.answer(lang)
        if direct:
            metrics.incr("chat.answer.direct")
            return None, direct
        if not config.LLM_ENABLED:
            # 輕量模式：沒有模型可以挑，照檢索順序列出最接近的幾間
            metrics.incr("chat.answer.direct")
            return None, related_answer([h.metadata for h in result.hits or []], lang)
        return ShelterContext(result.text, result.hits or []), None

    def _shelter_metadata(self) -> list[dict] | None:
        try:
            return self.vector_store.shelter_metadata()
        except Exception:
            # 讀不到索引就不做名稱判斷，交給後面的檢索；檢索那一步自己有降級處理
            logger.exception("讀取避難所名單失敗")
            return None

    def correct_typo(self, user_message: str, lang: str = "zh") -> tuple[str, str | None]:
        """
        問句點名的避難所錯一個字、而且只像某一間時，回傳 (改成真實名稱的問句, 給使用者看的說明)；
        沒有錯字回 (原問句, None)。說明由程式加在回覆開頭，不交給模型決定要不要提
        """
        shelters = self._shelter_metadata()
        if not shelters:
            return user_message, None
        forms = {form: display_name(m["name"]) for m in shelters for form in (display_name(m["name"]), *aliases_of(m["name"]))}
        found = query_rules.typo_correction(user_message, list(forms))
        if found is None:
            return user_message, None
        written, form = found
        real = forms[form]
        return user_message.replace(written, real), typo_note(written, real, lang)

    def _alert_answer(self, user_message: str, lang: str) -> str:
        from services.geo.hazard_alerts import last_refresh

        alerts = None
        if self.repo is not None:
            try:
                alerts = self.repo.active_alerts()
            except Exception:
                logger.exception("查詢土石流警戒失敗")
        return alert_answer(user_message, alerts, last_refresh(), lang)

    @staticmethod
    def _unknown_place(user_message: str, plan, names: list[str]) -> str | None:
        """問句用「X附近」指了一個系統認不出來的地方時回傳 X"""
        place = intent.place_before_geo_word(user_message)
        if place is None or plan.has_filter or plan.order_by_capacity:
            return None
        # 避難所名稱或別名（慈惠堂附近）、看起來像場所的名稱（頭城國中附近）交給點名那幾條路
        if any(place in name for name in names) or query_rules.match_named_facility(user_message, names):
            return None
        return place

    def _lacks_shelter_clue(self, user_message: str) -> bool:
        names = known_names_of(self._shelter_metadata() or [])
        # 名單是空的（索引還沒建好、讀不到）就不判斷，照原本的方式檢索
        return bool(names) and not query_rules.has_shelter_clue(user_message, names)

    def _unknown_shelter(self, user_message: str, lang: str = "zh") -> str | None:
        """問句點名的場所不在索引裡時回傳固定回覆；在的話（或判斷不了）回 None，照常檢索"""
        shelters = self._shelter_metadata()
        if shelters is None:
            return None
        name = query_rules.unknown_shelter_name(user_message, known_names_of(shelters))
        if name is None:
            return None
        return unknown_shelter_reply(name, shelters, lang)

    def build_prompt(self, user_message: str, context: ShelterContext) -> tuple[str, list[str]]:
        """
        回傳 (prompt, 編號)。每一筆檢索結果一行，開頭是編號（S1、S2…），模型只回編號。

        不附模擬摘要：模擬追問已經由程式回答，走到這裡的是一般檢索。收容人數已經回寫進資料庫與向量文件，
        檢索看到的負載跟模擬一致。別名留在資料裡：以前拿掉是因為模型會照抄成「宜蘭國小（宜蘭國民小學）」，
        現在名稱由程式寫，別名只會幫模型認出「外役監」指的是哪一間。

        混合題只把問避難所的那半句交給模型：知識原文由程式另外送
        """
        if KNOWLEDGE_HEADER in context:
            user_message = query_rules.shelter_clauses(user_message)
        ids = [f"S{i}" for i in range(1, len(context.hits) + 1)]
        rows = "\n".join(f"{i}：{h.document}" for i, h in zip(ids, context.hits, strict=True))
        prompt = f"{SHELTER_HEADER}\n{rows}\n\n【使用者問題】\n{user_message}"
        return prompt, ids

    def model_answer(self, user_message: str, context: ShelterContext, lang: str = "zh") -> ModelAnswer:
        """
        模型挑編號，程式依編號寫回答（direct_answer.chosen_answer）。一間都沒挑、或回覆解析不了時，
        照檢索順序列出最接近的幾間，跟輕量模式一樣（2026-11 評測裡這幾題不叫模型時 recall 是 5/5）。
        Ollama 連不上、逾時照樣拋例外，由呼叫端轉成使用者訊息
        """
        prompt, ids = self.build_prompt(user_message, context)
        raw = self.choose(prompt, ids)
        chosen = llm_client.chosen_ids(raw.get("response") or "", ids)
        metas = [h.metadata for h in context.hits]
        if chosen:
            by_id = dict(zip(ids, metas, strict=True))
            text = chosen_answer([by_id[i] for i in chosen], lang)
        else:
            text = related_answer(metas, lang, lite=False)
        return ModelAnswer(text, ids, chosen, raw)

    def chat_stream(self, user_message: str, lang: str = "zh"):
        """
        回答：逐段 yield 事件 dict，type 有 delta（文字片段）與 error（固定錯誤句）。
        跟 chat() 一樣不對外拋例外，所有錯誤都轉成使用者看得懂的訊息，
        呼叫端只負責把 text 接起來或往下送。lang="en" 時回答用英文；英文問句在 build_context 改寫成中文關鍵字。
        模型只回幾個編號，所以不再逐字串流：整段拿完、由程式寫好再一次送出
        """
        started = time.monotonic()
        # 錯字在這裡就改掉：prompt 裡的問題也要是真實名稱，模型才挑得到那一間
        user_message, typo = self.correct_typo(user_message, lang)
        try:
            shelter_context, early_reply = self.build_context(user_message, lang)
        except Exception:
            # 任何查詢層的例外都不該變成 500；細節只進 log，不回給使用者
            metrics.route("context_error")
            logger.exception("建立查詢內容失敗")
            self._log_summary("early_reply", "context_error", 0, len(GENERIC_ERROR), started)
            yield {"type": "error", "text": tr(GENERIC_ERROR, lang)}
            return
        if early_reply:
            # 檢索層就答得出來（範圍外、要座標、沒有相關資料），不必打 LLM，一次給完
            metrics.incr("chat.answer.early_reply")
            self._log_summary("early_reply", "ok", 0, len(early_reply), started)
            yield {"type": "delta", "text": f"{typo}\n{early_reply}" if typo else early_reply}
            return

        metrics.incr("chat.answer.generated")
        if typo:
            yield {"type": "delta", "text": typo + "\n"}
        # 混合題：知識原文由程式先送出，模型只負責挑避難所；出處附在最後
        cited = self.knowledge_chunks(shelter_context)
        if cited:
            yield {"type": "delta", "text": knowledge_text(cited, lang) + "\n\n"}
        try:
            answer = self.model_answer(user_message, shelter_context, lang)
        except Exception:
            metrics.incr("chat.generation.unavailable")
            logger.exception("Ollama 生成失敗")
            self._log_summary("generated", "unavailable", len(shelter_context), 0, started)
            yield {"type": "error", "text": tr(AI_UNAVAILABLE, lang)}
            return
        outcome = "fallback" if answer.fallback else "ok"
        metrics.incr("chat.generation." + outcome)
        if answer.fallback:
            logger.info("模型沒有挑出避難所（%r），照檢索順序列出", (answer.raw.get("response") or "")[:200])
        yield {"type": "delta", "text": answer.text}
        if cited:
            yield {"type": "delta", "text": "\n\n" + sources_text(cited, lang)}
        self._log_summary("generated", outcome, len(shelter_context), len(answer.text), started)

    @staticmethod
    def _log_summary(source: str, outcome: str, context_chars: int, reply_chars: int, started: float) -> None:
        """
        每次問答結束留一行 key=value 摘要，並把延遲記進取樣。
        離線評測量的是那 130 道題，這一行量的是真實流量；兩邊對不上時從這裡開始查。
        失敗的生成也要進取樣，不然 p95 會被偷偷修掉。
        """
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.observe("chat." + source, elapsed_ms)
        logger.info(
            "chat route=%s source=%s outcome=%s context_chars=%d reply_chars=%d ms=%d",
            metrics.last_route(), source, outcome, context_chars, reply_chars, round(elapsed_ms),
        )

    def chat(self, user_message: str, lang: str = "zh") -> str:
        """非串流版：把 chat_stream() 的片段接起來，給不吃 SSE 的呼叫端（腳本、測試）用"""
        return "".join(event["text"] for event in self.chat_stream(user_message, lang)).strip()

    def choose(self, prompt: str, ids: list[str]) -> dict:
        """打模型挑編號，見 services/chat/llm_client.choose（測試替換這一個）"""
        return llm_client.choose(prompt, ids)
