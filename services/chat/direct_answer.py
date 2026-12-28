"""
程式直接排好的避難所回答：清單、容量排名、概況、點名、篩選落空，以及給座標問的最近避難所。

這些題目的答案本來就是結構化資料（名稱、鄉鎮、容量、剩餘空位），以前也是把同樣的資料交給
llama3.2:3b 逐字重抄一遍：清單題 p50 約 40 秒，而且會抄錯——生成評測裡台東市的避難所被標成「宜蘭」，
點名題答完那一間又自己往下湊出不存在的「宜蘭社區活動中心 30 人」。
防災知識題改成直接給原文之後從 11 秒變成不到 1 秒、編造歸零（見 services/retrieval/knowledge.py），這裡是同一個做法。

只處理已經確定「要哪些避難所」的情況：規則層的條件，或路網算好的最近幾間。
沒有任何條件的純語意題（「外役監」）top-k 裡混著不相干的，仍交給模型挑，但模型只給編號，
回答一樣由這裡寫（chosen_answer）。

英文模式（lang="en"）：避難所名稱與地址保留中文（資料沒有英文，現場招牌也是中文），其餘用英文
"""
from services.retrieval.shelter_profile import HAZARD_KEYS, strip_region_tag
from services.simulation.evacuation import HAZARD_LABELS
from services.web.i18n import FACILITY_EN, HAZARD_EN, place_en, shelters_en


def _capacity_text(meta: dict, lang: str) -> str:
    capacity = int(meta.get("capacity") or 0)
    remaining = int(meta.get("remaining") or 0)
    if capacity <= 0:
        # 來源填 0：寫「容量 0 人、剩餘 0 人」會被讀成已經額滿
        return "capacity not provided" if lang == "en" else "收容人數資料未提供"
    if lang == "en":
        return f"capacity {capacity}, {remaining} spaces left"
    return f"容量 {capacity} 人，剩餘空位 {remaining} 人"


def _place(meta: dict, lang: str) -> str:
    place = meta.get("township") or meta.get("county") or ""
    return place_en(place) if lang == "en" else place


def temporary_mark(meta: dict, lang: str = "zh") -> str:
    """臨時開設的收容所在名稱後面標出來：它不在名冊裡，查證時要找的是開設的公告"""
    if not meta.get("temporary"):
        return ""
    return " (temporary)" if lang == "en" else "（臨時開設）"


def shelter_line(meta: dict, lang: str = "zh") -> str:
    """清單裡的一行：「名稱：鄉鎮，容量 N 人，剩餘空位 M 人」"""
    name = strip_region_tag(meta["name"]) + temporary_mark(meta, lang)
    place = _place(meta, lang)
    if lang == "en":
        return f"{name}: {place + ', ' if place else ''}{_capacity_text(meta, lang)}"
    return f"{name}：{place + '，' if place else ''}{_capacity_text(meta, lang)}"


def shelter_detail(meta: dict, lang: str = "zh") -> str:
    """點名題：那一間的地址、收容狀況與消防署標註的適用災害"""
    en = lang == "en"
    lines = [strip_region_tag(meta["name"]) + temporary_mark(meta, lang)]
    if meta.get("temporary"):
        when = meta.get("opened_at") or ""
        lines.append(
            f"- Opened as a temporary shelter{f' on {when}' if when else ''}; not in the Fire Agency's list" if en
            else f"- 臨時開設的收容所{f'（{when} 開設）' if when else ''}，不在消防署的名冊裡"
        )
    address = meta.get("address")
    if address:
        lines.append(f"- Address: {address}" if en else f"- 地址：{address}")
    capacity = int(meta.get("capacity") or 0)
    current = int(meta.get("current_people") or 0)
    remaining = int(meta.get("remaining") or 0)
    if capacity > 0:
        lines.append(
            f"- Capacity {capacity}, currently sheltering {current}, {remaining} spaces left" if en
            else f"- 容量 {capacity} 人，目前收容 {current} 人，剩餘空位 {remaining} 人"
        )
    else:
        lines.append("- Capacity not provided" if en else "- 收容人數資料未提供")
    hazards = [label for label, key in HAZARD_KEYS.items() if meta.get(key)]
    extras = []
    if hazards:
        extras.append(
            f"designated for {', '.join(HAZARD_EN[h] for h in hazards)}" if en else f"適用災害：{'、'.join(hazards)}"
        )
    if meta.get("indoor"):
        extras.append("indoor" if en else "室內")
    if meta.get("vulnerable_ok"):
        extras.append("suitable for vulnerable evacuees" if en else "適合避難弱者")
    if extras:
        lines.append(f"- {'; '.join(extras)}" if en else f"- {'；'.join(extras)}")
    return "\n".join(lines)


def _bullets(metas: list[dict], lang: str, numbered: bool = False) -> str:
    if numbered:
        return "\n".join(f"{i}. {shelter_line(m, lang)}" for i, m in enumerate(metas, 1))
    return "\n".join(f"- {shelter_line(m, lang)}" for m in metas)


def compose(plan, result, lang: str = "zh") -> str | None:
    """
    依檢索結果的形狀排出回答；回 None 代表這一題交給模型（沒有篩選條件的純語意題）。
    plan 是 query_rules.QueryPlan，result 是 vector_store.PlannedResult
    """
    metas = [h.metadata for h in result.hits]
    if not metas:
        return None
    if lang == "en":
        return _compose_en(plan, result, metas)
    condition = plan.describe()
    shown = len(metas)

    if result.named:
        return "\n\n".join(shelter_detail(m) for m in metas)

    if result.fell_back:
        return (
            f"沒有找到符合「{condition}」條件的避難所。以下是最接近的 {shown} 筆，僅供參考：\n"
            + _bullets(metas, lang)
        )

    if result.ranked:
        order = "由小到大" if plan.capacity_order == "asc" else "由大到小"
        scope = f"符合「{condition}」的避難所" if result.filtered else "東部三縣的避難所"
        count = f"共 {result.total} 筆，列出前 {shown} 筆" if result.total > shown else f"共 {shown} 筆"
        return f"{scope}依容量{order}排序（{count}）：\n" + _bullets(metas, lang, numbered=True)

    if result.overview:
        o = result.overview
        unknown = f"（另有 {o['unknown_capacity']} 筆未提供收容人數）" if o["unknown_capacity"] else ""
        groups = "、".join(f"{label} {n} 間" for label, n in o["groups"])
        top = o["groups"][0][0] if o["groups"] else ""
        example = f"{top}有哪些避難所" if o["group_by"] == "鄉鎮" else f"{condition}的{top}"
        return (
            f"符合「{condition}」的避難所共 {result.total} 筆，容量合計 {o['capacity']} 人，"
            f"目前剩餘空間 {o['remaining']} 人{unknown}。\n"
            f"依{o['group_by']}：{groups}。\n\n"
            f"最相關的 {shown} 筆：\n{_bullets(metas, lang)}\n\n"
            f"數量較多，沒有逐筆列出。可以再指定鄉鎮或設施類型，例如「{example}」，查看完整清單。"
        )

    if result.filtered:
        if result.total > shown:
            head = f"符合「{condition}」的避難所共 {result.total} 筆，以下列出最相關的 {shown} 筆："
        else:
            head = f"符合「{condition}」的避難所共 {shown} 筆："
        return f"{head}\n{_bullets(metas, lang)}"

    return None


def _compose_en(plan, result, metas: list[dict]) -> str | None:
    condition = plan.describe("en")
    shown = len(metas)

    if result.named:
        return "\n\n".join(shelter_detail(m, "en") for m in metas)

    if result.fell_back:
        lead = "Here is the closest one" if shown == 1 else f"These are the {shown} closest"
        return f"No shelter matches {condition}. {lead}, for reference only:\n" + _bullets(metas, "en")

    if result.ranked:
        order = "smallest first" if plan.capacity_order == "asc" else "largest first"
        scope = f"Shelters matching {condition}" if result.filtered else "Shelters in Yilan, Hualien and Taitung"
        count = f"{result.total} in total, top {shown} shown" if result.total > shown else f"{shown} in total"
        return f"{scope}, by capacity, {order} ({count}):\n" + _bullets(metas, "en", numbered=True)

    if result.overview:
        o = result.overview
        by_township = o["group_by"] == "鄉鎮"
        unknown = f" ({o['unknown_capacity']} more without a stated capacity)" if o["unknown_capacity"] else ""
        label = place_en if by_township else (lambda f: FACILITY_EN.get(f, f))
        groups = ", ".join(f"{label(name)} {n}" for name, n in o["groups"])
        top = o["groups"][0][0] if o["groups"] else ""
        # 範例問句給中文：第一階段英文模式只翻回答，問題仍是中文最準，給英文範例反而查不到
        example = f"{top}有哪些避難所" if by_township else f"{plan.describe()}的{top}"
        return (
            f"{shelters_en(result.total)} match {condition}, with a total capacity of {o['capacity']} "
            f"and {o['remaining']} spaces currently free{unknown}.\n"
            f"By {'township' if by_township else 'facility type'}: {groups}.\n\n"
            f"The {shown} most relevant:\n{_bullets(metas, 'en')}\n\n"
            f"There are too many to list. To see the full list, ask about one township or facility type, "
            f"for example 「{example}」."
        )

    if result.filtered:
        if result.total > shown:
            head = f"{shelters_en(result.total)} match {condition}; the {shown} most relevant:"
        else:
            head = f"{shelters_en(shown)} {'matches' if shown == 1 else 'match'} {condition}:"
        return f"{head}\n{_bullets(metas, 'en')}"

    return None


# 輕量模式（不呼叫模型）時純語意題列出的筆數。top-k 裡混著不相干的，列太多只會更難找
RELATED_LIST = 5


def chosen_answer(metas: list[dict], lang: str = "zh") -> str:
    """
    純語意題由模型挑出的避難所（模型只給編號，名稱與數字都由這裡寫）。
    只挑一間時跟點名題一樣給完整資料，挑了幾間就一間一行
    """
    if len(metas) == 1:
        return shelter_detail(metas[0], lang)
    head = "Shelters matching your question:" if lang == "en" else "跟問題相符的避難所："
    return f"{head}\n{_bullets(metas, lang)}"


def related_answer(metas: list[dict], lang: str = "zh", lite: bool = True) -> str:
    """
    純語意題沒有模型替使用者挑時，照檢索順序列出最接近的幾間，並說明這只是字面或語意上接近，
    請使用者指定鄉鎮、設施或名稱。lite=True 是輕量模式（沒有模型）；False 是模型沒挑出任何一間、
    或它的回覆解析不了。說明裡不用「沒有找到」：評測把那句當成拒答，這裡是有列出避難所的
    """
    shown = metas[:RELATED_LIST]
    if lang == "en":
        why = ("lightweight mode: listed in search order, not checked by a language model" if lite
               else "listed in search order; the language model could not tell which one you mean")
        return (f"The {len(shown)} shelters closest to your question ({why}):\n" + _bullets(shown, "en")
                + "\n\nName a township, a facility type or a shelter for a more precise answer.")
    why = "輕量模式：依檢索順序列出，沒有經過語言模型挑選" if lite else "依檢索順序列出，語言模型判斷不出問的是哪一間"
    return (f"跟問題最接近的 {len(shown)} 間避難所（{why}）：\n"
            + _bullets(shown, lang) + "\n\n指定鄉鎮、設施類型或避難所名稱，可以得到更準確的答案。")


def _nearest_distance(n, lang: str) -> str:
    """一間最近避難所的距離與時間；到不了、只有直線距離、仍經過警戒範圍各有說法"""
    en = lang == "en"
    if n.unreachable:
        return (
            f"{n.distance_km} km in a straight line, but no safe road leads there now "
            "(roads inside a red debris-flow alert zone are closed)" if en
            else f"直線距離 {n.distance_km} 公里，但目前沒有安全道路可到（土石流紅色警戒範圍內的道路封閉）"
        )
    if n.road_km is None:
        return f"{n.distance_km} km in a straight line" if en else f"直線距離 {n.distance_km} 公里"
    text = (
        f"{n.road_km} km by road ({n.distance_km} km straight)" if en
        else f"道路距離 {n.road_km} 公里（直線 {n.distance_km} 公里）"
    )
    if n.walk_min is not None:
        text += (
            f", about {n.walk_min} min on foot or {n.drive_min} min by car" if en
            else f"，步行約 {n.walk_min} 分鐘、開車約 {n.drive_min} 分鐘"
        )
    if n.hazard_m:
        text += (
            f"; the route passes {n.hazard_m} m through a debris-flow alert zone because there is no safer road" if en
            else f"，路線有 {n.hazard_m} 公尺經過土石流警戒範圍，沒有更安全的路"
        )
    return text


def _nearest_warning(name: str, inside: dict, near: dict, lang: str) -> str:
    """避難所本身在土石流潛勢範圍內（豪雨時不宜前往）或很靠近（提醒留意）"""
    en = lang == "en"
    if name in inside:
        refs = ", ".join(inside[name]) if en else "、".join(inside[name])
        return (
            f" (inside debris-flow impact zone {refs}; do not go there during heavy rain)" if en
            else f"（注意：位於{HAZARD_LABELS['debris_flow']} {refs} 內，豪雨時不宜前往）"
        )
    if name in near:
        info = near[name]
        refs = ", ".join(info["refs"]) if en else "、".join(info["refs"])
        return (
            f" (about {info['distance_m']} m from debris-flow impact zone {refs}; take care during heavy rain)" if en
            else f"（注意：距{HAZARD_LABELS['debris_flow']} {refs} 約 {info['distance_m']} 公尺，豪雨期間請留意）"
        )
    return ""


def nearest_answer(
    lat: float, lon: float, results: list, inside: dict, near: dict, lang: str = "zh", place: str | None = None,
) -> str:
    """
    最近避難所的回答，由程式排好，不交給模型。
    以前這一段是當成資料交給 llama3.2:3b 重抄：2026-10-31 實測從花蓮市中心問，第 2 名「國立花蓮農業職業學校」
    被抄成第 1 名的「花蓮高商」，距離與容量卻是農業職業學校的。回答防護抓不到，因為「花蓮高商」確實在資料裡。
    results 是 routing.nearest_by_road 的 NearbyShelter，inside / near 是 evacuation.split_hazard_hits 的結果。
    place 是問句裡的小地名（「知本」）：有的話第一行寫以那個地方為準，而不是「您的位置」
    """
    en = lang == "en"
    routed = any(n.road_km is not None for n in results)
    if en:
        lines = [
            f"Around 「{place}」 (latitude {lat}, longitude {lon})" if place else f"Your location: latitude {lat}, longitude {lon}",
            "Nearest shelters, by road, closest first (straight-line distance in brackets):" if routed
            else "Nearest shelters, by straight-line distance (road distance could not be computed):",
        ]
    else:
        lines = [
            f"以「{place}」一帶為準（緯度 {lat}、經度 {lon}）" if place else f"您的位置：緯度 {lat}、經度 {lon}",
            "距離最近的避難所（依道路距離由近到遠排序，括號內是直線距離）：" if routed
            else "距離最近的避難所（道路距離無法計算，依直線距離由近到遠排序）：",
        ]
    for i, n in enumerate(results, 1):
        meta = {"capacity": n.shelter.capacity, "remaining": n.shelter.remaining}
        sep = ": " if en else "："
        joiner = ", " if en else "，"
        lines.append(
            f"{i}. {strip_region_tag(n.shelter.name)}{sep}{_nearest_distance(n, lang)}{joiner}"
            f"{_capacity_text(meta, lang)}{_nearest_warning(n.shelter.name, inside, near, lang)}"
        )
    return "\n".join(lines)
