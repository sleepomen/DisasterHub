"""
瀏覽器冒煙測試：用真的瀏覽器操作正在跑的網站，每個前端功能走一次，收集頁面錯誤。

tests/ 底下的測試都用假的資料庫與模型，前端（static/js/*.js）沒有被測到；
2026-11-09 把 app.js 拆成九個檔案時，就是靠這套步驟確認行為沒變。
放在 tests/ 外面：映像裡沒有瀏覽器，tests/ 的 conftest 也需要 psycopg2，主機上不一定有。
CI 的 e2e job 用輕量模式把整套服務跑起來再跑這裡（見 .github/workflows/ci.yml）。

需要網站已經在跑（docker compose up），以及 Playwright：
    pip install pytest playwright
    playwright install chromium          # 或用本機的 Edge / Chrome：E2E_BROWSER_CHANNEL=msedge
    E2E_BASE_URL=http://localhost:8501 pytest e2e/ -v

test_simulation_round_trip 會登入、執行模擬並寫入收容人數，結束時重置；
需要 ADMIN_USERNAME / ADMIN_PASSWORD（跟模擬追問評測一樣從環境變數讀），沒有就跳過。
"""
import os

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

BASE_URL = os.environ.get("E2E_BASE_URL", "")
CHANNEL = os.environ.get("E2E_BROWSER_CHANNEL") or None
if not BASE_URL:
    pytest.skip("沒有設定 E2E_BASE_URL，跳過瀏覽器測試", allow_module_level=True)

# 地圖物件不是全域變數：在 Leaflet 建立地圖的那一刻記下來，測試才能移動視角、換算座標、找圖層
MAP_HOOK = """
(() => {
  let real;
  Object.defineProperty(window, 'L', {
    configurable: true,
    get() { return real; },
    set(v) {
      const make = v.map;
      v.map = function (...args) { const m = make.apply(this, args); window.__map = m; return m; };
      real = v;
    },
  });
})();
"""
# 頭城鎮福成里附近的空地：沒有避難所標記、潛勢範圍蓋著，點下去一定是選中心
PICK = (24.89, 121.80)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch(channel=CHANNEL)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script(MAP_HOOK)
    page = context.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.on("response", lambda r: r.status >= 400 and page.errors.append(f"{r.status} {r.url}"))
    page.goto(BASE_URL, wait_until="networkidle")
    yield page
    context.close()


def skip_login(page):
    try:
        page.wait_for_selector("#login-overlay", state="visible", timeout=8000)
        page.click("#btn-login-skip")
    except sync_api.TimeoutError:
        pass
    page.wait_for_selector("#login-overlay", state="hidden")
    page.wait_for_timeout(1000)


def click_map(page, lat, lon):
    point = page.evaluate("""([lat, lon]) => {
        const m = window.__map, p = m.latLngToContainerPoint([lat, lon]), r = m.getContainer().getBoundingClientRect();
        return {x: p.x + r.left, y: p.y + r.top};
    }""", [lat, lon])
    page.mouse.click(point["x"], point["y"])
    page.wait_for_timeout(1500)


def count_layers(page, theme_key):
    """地圖上用 THEME[theme_key] 這個顏色畫的線或圈有幾個（THEME 在 static/js/controls.js）"""
    return page.evaluate("""key => { let n = 0; window.__map.eachLayer(l => {
        if (l instanceof L.Path && !(l instanceof L.Polygon) && l.options.color === THEME[key]) n++; }); return n; }""", theme_key)


def last_message(page):
    return page.locator("#chat-container > *").last.inner_text()


def ask(page, question):
    before = page.locator("#chat-container > *").count()
    page.fill("#user-input", question)
    page.press("#user-input", "Enter")
    page.wait_for_function(
        f"!document.querySelector('#chat-container .msg-loading')"
        f" && document.querySelectorAll('#chat-container > *').length >= {before + 2}", timeout=120000)
    return last_message(page)


def test_browse_without_login(page):
    skip_login(page)
    total = page.locator(".leaflet-marker-icon").count()
    assert total > 600

    # 地區篩選
    page.click("#city-display")
    page.click("#city-dropdown [data-i18n='city_yilan']")
    page.wait_for_timeout(800)
    assert 0 < page.locator(".leaflet-marker-icon").count() < total

    # 避難所資訊框
    page.locator(".leaflet-marker-icon").first.click(force=True)
    page.wait_for_timeout(600)
    assert "容量" in page.locator(".leaflet-popup-content").inner_text()
    page.evaluate("() => window.__map.closePopup()")

    # 在地圖上點選模擬中心：名稱由 /api/locate 標上
    page.evaluate("() => window.__map.setView([24.85, 121.80], 11, {animate: false})")
    page.wait_for_timeout(1000)
    click_map(page, *PICK)
    assert page.locator("#loc-display").inner_text().startswith("頭城鎮")
    assert count_layers(page, "picked") == 1

    # 語言切換：介面與選點名稱一起換，再換回來
    page.click("#btn-lang")
    page.wait_for_timeout(600)
    assert "Toucheng Township" in page.locator("#loc-display").inner_text()
    assert page.locator("#btn-simulate").inner_text() == "Run simulation"
    page.click("#btn-lang")
    page.wait_for_timeout(600)

    # 選回預設中心，選點標記要消失
    page.click("#loc-display")
    page.click("#loc-dropdown [data-i18n='loc_hualien']")
    assert count_layers(page, "picked") == 0

    # 聊天：列表題由程式直接回答，不需要模型
    assert "花蓮市" in ask(page, "花蓮市的國小")
    assert page.errors == []


def test_simulation_round_trip(page):
    user, password = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
    if not user or not password:
        pytest.skip("沒有 ADMIN_USERNAME / ADMIN_PASSWORD，跳過需要登入的模擬")
    if not page.locator("#login-overlay").is_visible():
        page.click("#btn-login-open")
    page.fill("#login-user", user)
    page.fill("#login-pass", password)
    page.click("#btn-login")
    page.wait_for_selector("#login-overlay", state="hidden")
    page.wait_for_timeout(1000)
    try:
        page.evaluate("() => window.__map.setView([24.85, 121.80], 11, {animate: false})")
        page.wait_for_timeout(1000)
        click_map(page, *PICK)
        page.evaluate("() => { const s = document.getElementById('sim-radius'); s.value = 8;"
                      " s.dispatchEvent(new Event('input', {bubbles: true})); }")
        assert page.locator("#radius-val").inner_text() == "8 km"
        # 開車：路線之外還有道路瓶頸
        page.click("#mode-trigger")
        page.click("#mode-dropdown [data-value='drive']")

        page.click("#btn-simulate")
        page.wait_for_function("document.getElementById('btn-simulate').disabled", timeout=30000)
        page.wait_for_function("!document.getElementById('btn-simulate').disabled", timeout=240000)
        page.wait_for_timeout(1000)
        messages = page.locator("#chat-container > *").all_inner_texts()
        assert "疏散模擬完成" in messages[-2]
        assert "開車疏散" in messages[-1] and "下限" in messages[-1]
        assert count_layers(page, "bottleneck") > 0
        # 追問塞車：由程式用同一份分配回答
        assert "開車疏散最塞的" in ask(page, "哪幾段路會塞？")
        assert count_layers(page, "route") + count_layers(page, "routeHazard") > 0
        assert count_layers(page, "origin") > 0

        before = page.locator("#chat-container > *").count()
        page.click("#btn-reset")
        page.wait_for_function(f"document.querySelectorAll('#chat-container > *').length > {before}", timeout=120000)
        assert "已還原" in last_message(page)
        assert count_layers(page, "origin") == 0
        assert count_layers(page, "bottleneck") == 0
    finally:
        # 不論成敗都把收容人數還原，不留下測試的模擬
        page.evaluate("fetch('/api/reset_simulation', {method: 'POST'})")
        page.wait_for_timeout(2000)
    assert page.errors == []


def test_dropdowns_and_labels_work_without_a_mouse(page):
    """選單用鍵盤就能操作；只有圖示的按鈕、沒有可見標籤的輸入框都有螢幕閱讀器念得出來的名稱"""
    skip_login(page)
    trigger = page.locator("#city-trigger")
    trigger.focus()
    page.keyboard.press("Enter")
    assert trigger.get_attribute("aria-expanded") == "true"
    focused = lambda: page.evaluate("document.activeElement.dataset.label || document.activeElement.id")  # noqa: E731
    assert focused() == "city_all"  # 打開時跳到目前選中的那一項
    page.keyboard.press("ArrowDown")
    assert focused() == "city_yilan"
    page.keyboard.press("Enter")
    assert page.locator("#city-display").inner_text() == "宜蘭"
    assert trigger.get_attribute("aria-expanded") == "false"
    assert focused() == "city-trigger"  # 選完回到按鈕
    assert page.locator("#city-dropdown [data-label='city_yilan']").get_attribute("aria-selected") == "true"

    page.keyboard.press("ArrowDown")  # ↓ 也能打開
    page.keyboard.press("Escape")
    assert trigger.get_attribute("aria-expanded") == "false"
    assert focused() == "city-trigger"

    for selector in (".send-btn", "#user-input", "#map"):
        assert page.locator(selector).get_attribute("aria-label")
    assert page.locator("#sim-radius").get_attribute("aria-valuetext") == "10 km"
    assert page.title() == "東台灣避難所決策系統"
    assert page.errors == []


def test_phone_layout_opens_one_panel_at_a_time(browser):
    """手機寬度：兩個面板預設收起，地圖佔滿；底部分頁一次打開一個，再按一次收起"""
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    context.add_init_script(MAP_HOOK)
    page = context.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(BASE_URL, wait_until="networkidle")
    skip_login(page)
    sidebar, chat = page.locator("#sim-panel"), page.locator("#chat-panel")
    assert not sidebar.is_visible() and not chat.is_visible()
    assert page.locator(".mobile-tabs").is_visible()

    page.click("#tab-chat")
    assert chat.is_visible() and not sidebar.is_visible()
    assert "花蓮市" in ask(page, "花蓮市的國小")

    page.click("#tab-sim")
    assert sidebar.is_visible() and not chat.is_visible()
    assert page.locator("#btn-simulate").is_visible()
    page.click("#tab-sim")
    assert not sidebar.is_visible()
    assert page.errors == []
    context.close()


def test_capacity_report_page_sorts_and_filters(page):
    # 從地圖頁的導覽列進報告頁；報告檔要先用 tools/report/capacity_report.py 產生
    skip_login(page)
    page.click(".report-link")
    page.wait_for_selector("#report-body:not([hidden])")
    assert page.locator("#highlights li").count() >= 1
    towns = page.locator("#towns-table tbody tr")
    assert towns.count() == 41

    # 依強震可用比例由高到低排序，再只看臺東縣：兩張表一起篩
    page.click("#towns-table th:nth-child(6) button")
    assert page.locator("#towns-table th:nth-child(6)").get_attribute("aria-sort") == "descending"
    shares = [float(t.split("（")[1].rstrip("%）")) for t in
              page.locator("#towns-table tbody td:nth-child(6) .share-text").all_inner_texts()]
    assert shares == sorted(shares, reverse=True)
    # 開車的道路瓶頸：預設清空最久的排前面
    roads = page.locator("#bottleneck-table tbody tr")
    all_roads = roads.count()
    assert all_roads > 0
    assert page.locator("#bottleneck-table th:nth-child(6)").get_attribute("aria-sort") == "descending"
    page.click("#county-filter button:has-text('臺東縣')")
    assert towns.count() == 16 and page.locator("#scenarios-table tbody tr").count() == 16
    assert 0 < roads.count() < all_roads
    assert set(page.locator("#towns-table tbody td:nth-child(1)").all_inner_texts()) == {"臺東縣"}
    assert page.errors == []


def test_temporary_shelter_open_and_close(page):
    """登入後在地圖選點開設臨時收容所：清單、方形標記、資訊框都要出現，撤除後消失"""
    user, password = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
    if not user or not password:
        pytest.skip("沒有 ADMIN_USERNAME / ADMIN_PASSWORD，跳過需要登入的臨時收容所")
    name = "E2E測試收容所"
    full = f"[YILAN] {name}"
    page.on("dialog", lambda d: d.accept())  # 撤除前的確認視窗
    if not page.locator("#login-overlay").is_visible():
        page.click("#btn-login-open")
    page.fill("#login-user", user)
    page.fill("#login-pass", password)
    page.click("#btn-login")
    page.wait_for_selector("#login-overlay", state="hidden")
    try:
        assert "目前沒有" in page.locator("#temp-list").inner_text()
        page.evaluate("() => window.__map.setView([24.85, 121.80], 11, {animate: false})")
        page.wait_for_timeout(1000)
        click_map(page, *PICK)
        assert "頭城鎮" in page.locator("#temp-where").inner_text()
        page.fill("#temp-name", name)
        page.fill("#temp-capacity", "120")
        page.fill("#temp-note", "e2e")
        page.click("#btn-temp-add")
        page.wait_for_function(f"document.getElementById('temp-list').innerText.includes('{name}')", timeout=30000)
        assert page.locator(".shelter-temp").count() == 1
        page.locator(".shelter-temp").first.click(force=True)
        page.wait_for_timeout(600)
        popup = page.locator(".leaflet-popup-content").inner_text()
        assert "臨時開設" in popup and "e2e" in popup
        page.evaluate("() => window.__map.closePopup()")
        # 同名再開一次：名稱重複，表單顯示錯誤、不新增
        page.fill("#temp-name", name)
        page.fill("#temp-capacity", "50")
        page.click("#btn-temp-add")
        page.wait_for_selector("#temp-error", state="visible")
        assert name in page.locator("#temp-error").inner_text()
        # 聊天點名問：回答標出臨時開設
        assert "臨時開設" in ask(page, f"{name}在哪")

        page.click(f"#temp-list [aria-label='撤除 {name}']")
        page.wait_for_function("document.getElementById('temp-list').innerText.includes('目前沒有')", timeout=30000)
        assert page.locator(".shelter-temp").count() == 0
    finally:
        # 測試中途失敗時才會留下來：已經撤除就不再刪，否則 404 會被當成頁面錯誤
        page.evaluate("""async name => {
            const open = await (await fetch('/api/temporary_shelters')).json();
            if (open.some(s => s.name === name)) {
                await fetch('/api/temporary_shelters/' + encodeURIComponent(name), {method: 'DELETE'});
            }
        }""", full)
    # 409 是故意觸發的，不算頁面錯誤
    assert [e for e in page.errors if not e.startswith("409 ")] == []
