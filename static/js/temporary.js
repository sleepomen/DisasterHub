// 臨時收容所：災害當下開設、不在消防署名冊裡的場所（api/temporary.py）。
// 位置用地圖上點選的那一點（跟選模擬中心同一個點），填名稱與容量後開設；清單列出開設中的，可以撤除。
// 所有檔案用一般的 <script> 依序載入、共用同一個全域範圍（見 index.html 的順序）；
// 頂層只呼叫同一個檔案或前面檔案定義的函式，其餘都在事件發生時才呼叫

const tempForm = document.getElementById('temp-form');
const tempList = document.getElementById('temp-list');
const tempWhere = document.getElementById('temp-where');
const tempError = document.getElementById('temp-error');

function shortName(name) {
    return name.replace(/\[.*?\]\s*/, '');
}

function showTempError(message) {
    if (!tempError) return;
    tempError.textContent = message || '';
    tempError.hidden = !message;
}

// 表單上方顯示要開在哪裡；還沒點選時提示先點地圖
function showTempWhere() {
    if (!tempWhere) return;
    tempWhere.textContent = picked ? I18N.t('temp_where', { place: pickedLabel() }) : I18N.t('temp_pick_first');
}

function renderTemporaryList() {
    if (!tempList) return;
    tempList.innerHTML = '';
    const items = allShelterData.filter(d => d.temporary);
    if (!items.length) {
        const li = document.createElement('li');
        li.className = 'temp-empty';
        li.textContent = I18N.t('temp_none');
        tempList.appendChild(li);
        return;
    }
    items.forEach(d => {
        const li = document.createElement('li');
        li.className = 'temp-item';
        const go = document.createElement('button');
        go.type = 'button';
        go.className = 'temp-name';
        go.textContent = `${shortName(d.name)} · ${d.z} ${I18N.t('people_unit')}`.trim();
        go.title = d.opened_at ? `${I18N.t('popup_temporary')} ${d.opened_at}` : '';
        go.addEventListener('click', () => map.flyTo([d.lat, d.lon], 14, { duration: 1 }));
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'btn-ghost temp-remove';
        remove.textContent = I18N.t('temp_remove');
        remove.setAttribute('aria-label', I18N.t('temp_remove_named', { name: shortName(d.name) }));
        remove.addEventListener('click', () => removeTemporary(d.name));
        li.append(go, remove);
        tempList.appendChild(li);
    });
}

// 後端的錯誤：409 名稱重複、422 位置或欄位不對；其他一律當成暫時失敗
function tempErrorText(status, data, name) {
    if (status === 409) return I18N.t('temp_taken', { name });
    // 表單不送鄉鎮，所以字串的 422 只會是「離村里太遠」；欄位驗證錯誤的 detail 是清單
    if (status === 422) return typeof data.detail === 'string'
        ? I18N.t('temp_bad_place') : I18N.t('temp_invalid');
    return I18N.t('temp_failed');
}

if (tempForm) {
    tempForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        showTempError('');
        if (!picked) { showTempError(I18N.t('temp_pick_first')); return; }
        const name = document.getElementById('temp-name').value.trim();
        const capacity = Number(document.getElementById('temp-capacity').value);
        const note = document.getElementById('temp-note').value.trim();
        const btn = document.getElementById('btn-temp-add');
        if (btn) btn.disabled = true;
        try {
            const { ok, status, data } = await requestAuthed('POST', '/api/temporary_shelters', {
                name, capacity, lat: picked.lat, lon: picked.lon, source_note: note,
            });
            if (!ok) { showTempError(tempErrorText(status, data, name)); return; }
            tempForm.reset();
            addChat(I18N.t('temp_added', { name, n: capacity }), 'ai');
            await loadShelters();
        } catch (err) {
            showTempError(describeAuthError(err) || I18N.t('temp_failed'));
        } finally {
            if (btn) btn.disabled = false;
        }
    });
}

async function removeTemporary(name) {
    if (!window.confirm(I18N.t('temp_confirm_remove', { name: shortName(name) }))) return;
    showTempError('');
    try {
        const { ok, status, data } = await requestAuthed('DELETE', `/api/temporary_shelters/${encodeURIComponent(name)}`);
        if (!ok) { showTempError(tempErrorText(status, data, shortName(name))); return; }
        addChat(I18N.t('temp_removed', { name: shortName(name) }), 'ai');
        await loadShelters();
    } catch (err) {
        showTempError(describeAuthError(err) || I18N.t('temp_failed'));
    }
}

showTempWhere();
