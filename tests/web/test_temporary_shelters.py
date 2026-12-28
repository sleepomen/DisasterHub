"""臨時收容所：新增、撤除、清單，以及它們在重置、索引文件、回答與容量報告裡的樣子"""
from unittest.mock import patch

from models.shelter import Shelter
from repositories.shelters import ShelterQueries
from services.chat.direct_answer import shelter_detail, shelter_line
from services.retrieval.shelter_profile import details_text
from services.retrieval.vector_store import VectorStore
from services.simulation.text import allocation_lines, shelter_label
from tests.web.test_api_data import FAKE_SHELTERS, WRITE_HEADERS, client  # noqa: F401
from tools.report.capacity_report import empty

REPO = "repositories.shelter_repository.ShelterRepository"
# 大進國小附近（光復鄉大進村）
BODY = {"name": "大進國小", "lat": 23.6556, "lon": 121.4232, "capacity": 300, "source_note": "衛福部 9/24 新聞稿"}


def saved(**overrides):
    fields = {"name": "[HUALIEN] 大進國小", "capacity": 300, "lat": 23.6556, "lon": 121.4232, "township": "光復鄉",
              "village": "大進村", "temporary": True, "opened_at": "2025-09-24 10:00", "source_note": "衛福部 9/24 新聞稿"}
    return Shelter(**{**fields, **overrides})


def test_list_is_public_and_only_has_temporary_shelters(client):  # noqa: F811
    with patch(f"{REPO}.get_all_shelters", return_value=[*FAKE_SHELTERS, saved()]):
        res = client.get("/api/temporary_shelters")
    assert res.status_code == 200
    assert [s["name"] for s in res.json()] == ["[HUALIEN] 大進國小"]
    assert res.json()[0]["temporary"] is True and res.json()[0]["opened_at"] == "2025-09-24 10:00"


def test_adding_and_removing_need_login_or_key(client):  # noqa: F811
    assert client.post("/api/temporary_shelters", json=BODY).status_code == 401
    assert client.delete("/api/temporary_shelters/[HUALIEN] 大進國小").status_code == 401


def test_add_places_it_by_coordinates_and_indexes_it(client):  # noqa: F811
    with patch(f"{REPO}.add_temporary_shelter", return_value=saved()) as add, \
         patch("services.retrieval.vector_store.VectorStore.upsert_shelters", return_value=1) as upsert:
        res = client.post("/api/temporary_shelters", json=BODY, headers=WRITE_HEADERS)
    assert res.status_code == 200
    shelter = add.call_args.args[0]
    # 縣別前綴由系統加；鄉鎮、村里取最近的村里起點
    assert shelter.name == "[HUALIEN] 大進國小" and shelter.temporary
    assert shelter.township == "光復鄉" and shelter.village
    assert shelter.source_note == "衛福部 9/24 新聞稿"
    upsert.assert_called_once()
    assert res.json()["shelter"]["temporary"] is True


def test_given_township_and_village_are_checked_and_used(client):  # noqa: F811
    body = {**BODY, "township": "台東市", "village": "中心里", "lat": 22.755, "lon": 121.15}
    with patch(f"{REPO}.add_temporary_shelter", return_value=saved()) as add:
        assert client.post("/api/temporary_shelters", json=body, headers=WRITE_HEADERS).status_code == 200
    shelter = add.call_args.args[0]
    assert shelter.name == "[TAITUNG] 大進國小" and (shelter.township, shelter.village) == ("臺東市", "中心里")
    for bad in ({"township": "高雄市"}, {"township": "光復鄉", "village": "不存在村"}):
        res = client.post("/api/temporary_shelters", json={**BODY, **bad}, headers=WRITE_HEADERS)
        assert res.status_code == 422


def test_bad_requests_are_rejected(client):  # noqa: F811
    for bad in ({"name": "[HUALIEN] 甲"}, {"name": "  "}, {"capacity": 0}, {"lat": 25.5},
                {"hazards": ["火山"]}):
        assert client.post("/api/temporary_shelters", json={**BODY, **bad}, headers=WRITE_HEADERS).status_code == 422
    # 在宜花東的經緯度範圍內，但離任何村里都很遠（外海）
    far = {**BODY, "lat": 22.2, "lon": 122.1}
    assert client.post("/api/temporary_shelters", json=far, headers=WRITE_HEADERS).status_code == 422


def test_name_already_taken_is_a_conflict(client):  # noqa: F811
    with patch(f"{REPO}.add_temporary_shelter", return_value=None):
        assert client.post("/api/temporary_shelters", json=BODY, headers=WRITE_HEADERS).status_code == 409


def test_remove_only_temporary_shelters(client):  # noqa: F811
    with patch(f"{REPO}.remove_temporary_shelter", return_value=False):
        assert client.delete("/api/temporary_shelters/[HUALIEN] 甲", headers=WRITE_HEADERS).status_code == 404
    with patch(f"{REPO}.remove_temporary_shelter", return_value=True) as remove, \
         patch("services.retrieval.vector_store.VectorStore.delete_shelters", return_value=1) as delete:
        res = client.delete("/api/temporary_shelters/[HUALIEN] 大進國小", headers=WRITE_HEADERS)
    assert res.status_code == 200
    remove.assert_called_once_with("[HUALIEN] 大進國小")
    delete.assert_called_once_with(["[HUALIEN] 大進國小"])


def test_reset_empties_temporary_shelters_too(client):  # noqa: F811
    baseline = {"[HUALIEN] 甲": 0, "[YILAN] 乙": 0}
    with patch("services.ingest.sync.DataSyncService.baseline_occupancy", return_value=dict(baseline)), \
         patch(f"{REPO}.get_all_shelters", return_value=[*FAKE_SHELTERS, saved(current_people=120)]), \
         patch(f"{REPO}.set_occupancy", return_value=3) as set_occ:
        assert client.post("/api/reset_simulation", headers=WRITE_HEADERS).status_code == 200
    set_occ.assert_called_once_with({**baseline, "[HUALIEN] 大進國小": 0})


def test_sync_keeps_temporary_shelters_and_the_list_takes_over_same_names():
    assert "NOT COALESCE(temporary, FALSE)" in ShelterQueries.DELETE_MISSING_SQL
    assert "temporary = FALSE" in ShelterQueries.UPSERT_SQL
    assert "ON CONFLICT (name) DO NOTHING" in ShelterQueries.ADD_TEMPORARY_SQL


def test_answers_and_index_say_it_is_temporary():
    s = saved()
    assert details_text(s).startswith(
        "這是臨時開設的收容所（2025-09-24 10:00 開設），不在消防署的避難收容處所名冊裡；依據：衛福部 9/24 新聞稿。"
    )
    meta = VectorStore.build_metadata(s)
    assert meta["temporary"] is True and meta["opened_at"] == "2025-09-24 10:00"
    assert shelter_line(meta).startswith("大進國小（臨時開設）：")
    assert shelter_line(meta, "en").startswith("大進國小 (temporary): ")
    assert "- 臨時開設的收容所（2025-09-24 10:00 開設），不在消防署的名冊裡" in shelter_detail(meta)
    official = VectorStore.build_metadata(FAKE_SHELTERS[0])
    assert official["temporary"] is False and "臨時" not in shelter_line(official)
    assert "臨時" not in details_text(FAKE_SHELTERS[0])


def test_capacity_report_counts_only_the_official_list():
    assert [s.name for s in empty([*FAKE_SHELTERS, saved()])] == [s.name for s in FAKE_SHELTERS]


def test_simulation_lists_temporary_shelters_and_replies_mark_them(client):  # noqa: F811
    impacted = [FAKE_SHELTERS[0], saved()]
    with patch(f"{REPO}.get_shelters_in_radius", return_value=impacted):
        res = client.post("/api/simulate_disaster", headers=WRITE_HEADERS,
                          json={"lat": 23.6556, "lon": 121.4232, "radius": 5, "type": "earthquake"})
    assert res.status_code == 200
    assert res.json()["evacuation"]["temporary"] == ["[HUALIEN] 大進國小"]


def test_simulation_reply_marks_temporary_shelters():
    plan = {"assigned": {"[HUALIEN] 大進國小": 250, "[HUALIEN] 光復國中": 80}, "temporary": ["[HUALIEN] 大進國小"]}
    lines = allocation_lines(plan)
    assert "- 大進國小（臨時開設）：分配 250 人" in lines
    assert "- 光復國中：分配 80 人" in lines
    assert "- 大進國小 (temporary): 250 people" in allocation_lines(plan, "en")
    # 舊的模擬結果沒有 temporary 這個欄位：照原樣顯示
    assert shelter_label("[HUALIEN] 大進國小", {}) == "大進國小"
