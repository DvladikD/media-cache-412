const state = {
    overview: null,
    channels: [],
    selected: new Set(),
    limit: 300,
    streamGroups: [],
    streamItems: [],
    streamSelected: new Set(),
    probeResults: {},
    streamOrigin: '',
};

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
    const response = await fetch(path, {
        headers: { 'Content-Type': 'application/json' },
        ...options,
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || body.error) {
        throw new Error(body.error || `HTTP ${response.status}`);
    }
    return body;
}

function toast(message, kind = 'info') {
    const node = $('toast');
    node.textContent = message;
    node.className = `toast ${kind}`;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => node.classList.add('hidden'), 4000);
}

async function act(type, payload = {}) {
    try {
        const result = await api('/api/action', {
            method: 'POST',
            body: JSON.stringify({ type, ...payload }),
        });
        toast(result.message, 'ok');
        await refresh();
    } catch (error) {
        toast(error.message, 'error');
    }
}

function confirmAction(text) {
    return window.confirm(text);
}

async function refresh() {
    try {
        state.overview = await api('/api/overview');
        renderOverview();
    } catch (error) {
        toast(`Обзор: ${error.message}`, 'error');
    }
    await Promise.all([loadChannels(), ]);
}

function renderOverview() {
    const o = state.overview;
    $('published').textContent = `${o.published} · ${o.channels} каналов / ${o.streams} потоков`;
    const badge = $('git-badge');
    badge.textContent = o.git.dirty ? 'есть неопубликованные изменения' : 'всё опубликовано';
    badge.className = `badge ${o.git.dirty ? 'warn' : 'ok'}`;

    const filter = $('group-filter');
    const current = filter.value;
    filter.innerHTML = '<option value="">Все категории</option>' +
        o.categories.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
    filter.value = current;

    const exportCategory = $('export-category');
    const exportCurrent = exportCategory.value;
    exportCategory.innerHTML = '<option value="">Все категории</option>' +
        o.categories.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
    exportCategory.value = exportCurrent;

    $('blocked-list').innerHTML = blockedPatterns().map((p) =>
        `<li><code>${escapeHtml(p)}</code>
            <button class="small danger-ghost" data-tip="Снять блокировку с этого источника" onclick="unblockUrl('${escapeAttr(p)}')">×</button>
        </li>`).join('') || '<li class="muted">Пусто</li>';

    const disabled = new Set(o.disabledSources || []);
    $('source-list').innerHTML = o.sources.map((source) => `
        <li>
            <span class="source-name">${escapeHtml(source)}</span>
            <button class="small ${disabled.has(source) ? 'primary' : 'danger-ghost'}"
                onclick="toggleSource('${escapeAttr(source)}', ${disabled.has(source)})">
                ${disabled.has(source) ? 'Включить' : 'Отключить'}
            </button>
        </li>`).join('');

    $('category-list').innerHTML = o.categories.map((category, index) => `
        <li class="category-row">
            <span>${escapeHtml(category)}</span>
            <span class="row-actions">
                <button class="small secondary" ${index === 0 ? 'disabled' : ''} onclick="moveCategory(${index}, -1)">↑</button>
                <button class="small secondary" ${index === o.categories.length - 1 ? 'disabled' : ''} onclick="moveCategory(${index}, 1)">↓</button>
                <button class="small secondary" onclick="renameCategory('${escapeAttr(category)}')">Переименовать</button>
            </span>
        </li>`).join('');

    $('journal-list').innerHTML = o.journal.map((entry) => `
        <li><span class="muted">${entry.time.replace('T', ' ').slice(0, 16)}</span>
        <strong>${escapeHtml(entry.action)}</strong>
        <span class="muted">${escapeHtml(JSON.stringify(entry.payload).slice(0, 120))}</span></li>`).join('')
        || '<li class="muted">Пока пусто</li>';

    $('backup-list').innerHTML = o.backups.map((backup) => `
        <li><span>${escapeHtml(backup.name)}</span>
        <span class="muted">${escapeHtml(backup.time)}</span>
        <button class="small secondary" onclick="restoreBackup('${escapeAttr(backup.name)}')">Восстановить</button></li>`).join('')
        || '<li class="muted">Пока пусто</li>';

    const counts = o.counts;
    $('channel-count').textContent =
        `исключено ${counts.excluded} · слияний ${counts.merges} · потоков-первыми ${counts.preferred} · блокировок ${counts.blocked}`;
    renderSettings(o);
}

function renderSettings(o) {
    const panel = o.panelSettings || {};
    state.draft = {
        schedule: [...(panel.schedule || [])],
        epgExtras: [...(panel.extraEpgUrls || [])],
    };
    $('refresh-hours').value = panel.refreshHours ?? 3;
    $('epg-main').value = panel.epgUrl || '';
    document.querySelectorAll('input[name="logo-source"]').forEach((radio) => {
        radio.checked = radio.value === (panel.logoSource || 'auto');
    });
    paintSchedule();
    paintEpgExtras();
}

function paintSchedule() {
    $('schedule-list').innerHTML = state.draft.schedule.map((time) => `
        <div class="edit-row"><span>${escapeHtml(time)} МСК</span>
        <button class="small danger-ghost" onclick="removeSchedule('${escapeAttr(time)}')">Удалить</button></div>`).join('')
        || '<div class="muted">Пока нет времён</div>';
}

function paintEpgExtras() {
    $('epg-extra-list').innerHTML = state.draft.epgExtras.map((url) => `
        <div class="edit-row"><span class="url">${escapeHtml(url)}</span>
        <button class="small danger-ghost" onclick="removeEpgExtra('${escapeAttr(url)}')">Удалить</button></div>`).join('')
        || '<div class="muted">Дополнительных источников нет</div>';
}

function removeSchedule(time) {
    state.draft.schedule = state.draft.schedule.filter((item) => item !== time);
    paintSchedule();
}

function removeEpgExtra(url) {
    state.draft.epgExtras = state.draft.epgExtras.filter((item) => item !== url);
    paintEpgExtras();
}

function saveSettings() {
    const selected = document.querySelector('input[name="logo-source"]:checked');
    act('settings-update', {
        schedule: state.draft.schedule,
        refreshHours: Number($('refresh-hours').value) || 3,
        epgUrl: $('epg-main').value.trim(),
        extraEpgUrls: state.draft.epgExtras,
        logoSource: selected ? selected.value : 'auto',
    });
}

function blockedPatterns() {
    const o = state.overview;
    return (o && o.blockedPatterns) || [];
}

function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
}

function escapeAttr(value) {
    return escapeHtml(value).replace(/\\/g, '\\\\');
}

async function loadChannels(reset = true) {
    if (reset) {
        state.channels = [];
        state.limit = 150;
        state.selected.clear();
    }
    const term = $('search').value.trim();
    const group = $('group-filter').value;
    try {
        const result = await api(`/api/channels?q=${encodeURIComponent(term)}&group=${encodeURIComponent(group)}&limit=${state.limit}`);
        state.channels = result.channels;
        state.channelsTotal = result.total;
        renderChannels(result.total);
    } catch (error) {
        toast(`Каналы: ${error.message}`, 'error');
    }
}

function channelStreamRow(url, channelName, streamIndex) {
    const vlcAvailable = Boolean(state.overview?.players?.vlc);
    return `
        <div class="stream-row">
            <div class="stream-body">
                <code class="stream-url">${escapeHtml(url)}</code>
                <div class="probe-line" data-url="${escapeAttr(url)}"></div>
                <div class="stream-actions">
                    <button class="small primary" data-tip="Открыть поток в VLC" ${vlcAvailable ? '' : 'disabled data-tip="VLC не найден"'} onclick="openVlc('${escapeAttr(url)}')">▶ VLC</button>
                    <button class="small secondary" data-tip="Открыть во встроенном плеере" onclick="inlinePlay(this, '${escapeAttr(url)}')">▶ Встроенный</button>
                    <button class="small secondary" data-tip="Проверить поток из вашей сети" onclick="probe('${escapeAttr(url)}')">Проверить</button>
                    <button class="small secondary" data-tip="Скопировать адрес" onclick="copyUrl('${escapeAttr(url)}')">Копировать</button>
                    <button class="small secondary" data-tip="Поставить этот поток первым у канала" onclick="act('prefer', {name: '${escapeAttr(channelName)}', index: ${streamIndex + 1}})">Сделать первым</button>
                </div>
            </div>
        </div>`;
}

function channelActions(channel) {
    return `<span class="summary-actions">
        <button class="small primary" data-tip="Открыть все потоки канала в сетке плееров" onclick="compareAll(event, this)">▶ Все потоки</button>
        <button class="small secondary" data-tip="Проверить все потоки параллельно" onclick="probeGroup(event, this)">Проверить все</button>
        <button class="small danger" data-tip="Исключить канал навсегда" onclick="event.stopPropagation(); act('exclude', {name: '${escapeAttr(channel.name)}'})">Исключить</button>
        <button class="small secondary" data-tip="Вернуть канал в плейлист" onclick="event.stopPropagation(); includeChannel('${escapeAttr(channel.name)}')">Вернуть</button>
        <button class="small secondary" data-tip="Слить с другим каналом" onclick="event.stopPropagation(); mergeChannel('${escapeAttr(channel.name)}')">Слить</button>
        <button class="small secondary" data-tip="Переименовать канал" onclick="event.stopPropagation(); renameChannel('${escapeAttr(channel.name)}')">Переименовать</button>
        <button class="small secondary" data-tip="Сменить категорию" onclick="event.stopPropagation(); setCategory('${escapeAttr(channel.name)}')">Категория</button>
    </span>`;
}

function renderChannelGroup(channel, index) {
    const urls = escapeAttr(JSON.stringify(channel.streams));
    const checkbox = `<input type="checkbox" class="channel-select" data-index="${index}" data-tip="Отметить канал для пакетного исключения" onclick="event.stopPropagation()" ${state.selected.has(channel.name) ? 'checked' : ''}>`;
    const head = `${checkbox}<strong>${escapeHtml(channel.name)}</strong>
        <span class="pill">${escapeHtml(channel.group || 'без категории')}</span>
        <span class="pill muted-pill">${channel.count} поток(ов)</span>`;
    if (channel.streams.length === 1) {
        return `<div class="stream-single" data-urls="${urls}">
            <div class="single-head">${head}${channelActions(channel)}</div>
            ${channelStreamRow(channel.streams[0], channel.name, 0)}
            <div class="compare-slot"></div>
        </div>`;
    }
    return `<details class="stream-group" data-urls="${urls}">
        <summary>${head}${channelActions(channel)}</summary>
        ${channel.streams.map((url, streamIndex) => channelStreamRow(url, channel.name, streamIndex)).join('')}
        <div class="compare-slot"></div>
    </details>`;
}

function renderChannels(total) {
    $('channel-list').innerHTML = state.channels.map(renderChannelGroup).join('');
    $('load-more').classList.toggle('hidden', state.channels.length >= total);
    updateBulk();
}

function updateBulk() {
    $('bulk-bar').classList.toggle('hidden', state.channels.length === 0);
    $('selected-count').textContent = `${state.selected.size} выбрано`;
}

function streamQuery(force = false) {
    const params = new URLSearchParams({
        q: $('stream-search').value.trim(),
        status: $('stream-status').value,
        reason: $('stream-reason').value,
        alive: $('stream-alive').value,
        source: $('stream-source').value,
        group: $('stream-group').value,
        host: $('stream-host').value.trim(),
        epg: $('stream-epg').value,
        shift: $('stream-shift').value,
        ext: $('stream-ext').value,
        minScore: $('stream-score').value,
        sort: $('stream-sort').value,
        grouped: $('stream-grouped').checked ? '1' : '0',
        limit: '100',
    });
    if (force) params.set('force', '1');
    return params;
}

function fillSelect(id, counts, labels) {
    const select = $(id);
    const empty = select.querySelector('option')?.textContent || 'Все';
    const current = select.value;
    select.innerHTML = `<option value="">${empty}</option>` + Object.entries(counts || {})
        .map(([value, count]) => `<option value="${escapeHtml(value)}">${escapeHtml(labels[value] || value)} (${count})</option>`)
        .join('');
    select.value = current;
}

async function loadStreams(force = false) {
    try {
        const result = await api(`/api/streams?${streamQuery(force).toString()}`);
        state.streamGroups = result.groups || [];
        state.streamItems = result.items || [];
        state.streamOrigin = result.origin;
        const visible = new Set(visibleStreamUrls());
        [...state.streamSelected].forEach((url) => { if (!visible.has(url)) state.streamSelected.delete(url); });
        fillSelect('stream-status', result.facets.status, result.statusLabels || {});
        fillSelect('stream-reason', result.facets.reason, result.reasonLabels || {});
        fillSelect('stream-source', result.facets.source, {});
        fillSelect('stream-group', result.facets.group, {});
        $('stream-count').textContent =
            `${result.total} потоков · ${result.totalGroups || 0} каналов · данные: ${result.origin === 'github' ? 'GitHub' : 'локальные'}`;
        renderStreams();
    } catch (error) {
        toast(`Все потоки: ${error.message}`, 'error');
    }
}

function visibleStreamUrls() {
    if ($('stream-grouped').checked) {
        return state.streamGroups.flatMap((group) => group.streams.map((stream) => stream.url));
    }
    return state.streamItems.map((stream) => stream.url);
}

function renderStreams() {
    const grouped = $('stream-grouped').checked;
    const rows = grouped
        ? state.streamGroups.map(renderStreamGroup).join('')
        : state.streamItems.map(renderStreamRow).join('');
    $('stream-list').innerHTML = rows || '<div class="muted">Ничего не найдено</div>';
    $('stream-bulk').classList.toggle('hidden', !visibleStreamUrls().length);
    $('stream-selected-count').textContent = `${state.streamSelected.size} выбрано`;
}

function groupSummary(group) {
    const parts = [`${group.total} потоков`];
    if (group.inPlaylist !== undefined) parts.push(`${group.inPlaylist} в плейлисте`);
    if (group.alive !== undefined) parts.push(`${group.alive} живых`);
    if (group.dead !== undefined) parts.push(`${group.dead} мёртвых`);
    if (group.matched < group.total) parts.push(`совпало ${group.matched}`);
    return parts.join(' · ');
}

function groupActions() {
    return `<span class="summary-actions">
        <button class="small primary" data-tip="Открыть все потоки канала в сетке плееров" onclick="compareAll(event, this)">▶ Все потоки</button>
        <button class="small secondary" data-tip="Проверить все потоки параллельно" onclick="probeGroup(event, this)">Проверить все</button>
    </span>`;
}

function renderStreamGroup(group) {
    const urls = escapeAttr(JSON.stringify(group.streams.map((stream) => stream.url)));
    if (group.streams.length === 1) {
        return `<div class="stream-single" data-urls="${urls}">
            <div class="single-head"><strong>${escapeHtml(group.name)}</strong>
                <span class="pill muted-pill">${escapeHtml(groupSummary(group))}</span>
                ${groupActions()}
            </div>
            ${renderStreamRow(group.streams[0])}
            <div class="compare-slot"></div>
        </div>`;
    }
    return `<details class="stream-group" data-urls="${urls}">
        <summary><strong>${escapeHtml(group.name)}</strong>
            <span class="pill">${escapeHtml(groupSummary(group))}</span>
            ${groupActions()}
        </summary>
        ${group.streams.map(renderStreamRow).join('')}
        <div class="compare-slot"></div>
    </details>`;
}

function renderStreamRow(stream) {
    const probe = state.probeResults[stream.url];
    const probeLine = probe
        ? `<div class="probe-line ${probe.ok ? 'ok' : 'bad'}">${probe.ok ? 'Работает' : 'Не отвечает'} · ${escapeHtml(String(probe.status))} · ${probe.ms} мс${probe.contentType ? ' · ' + escapeHtml(probe.contentType) : ''}</div>`
        : '';
    return `
        <div class="stream-row">
            <input type="checkbox" class="stream-select" data-url="${escapeAttr(stream.url)}" ${state.streamSelected.has(stream.url) ? 'checked' : ''}>
            <div class="stream-body">
                <div class="stream-line">
                    <span class="status s-${escapeAttr(stream.status)}">${escapeHtml(stream.statusLabel)}</span>
                    ${stream.reason ? `<span class="pill">${escapeHtml(stream.reasonLabel)}</span>` : ''}
                    ${stream.epg ? '<span class="pill muted-pill">EPG</span>' : ''}
                    ${stream.shift ? '<span class="pill warn-pill">сдвиг</span>' : ''}
                    <span class="pill muted-pill">${escapeHtml(stream.ext)}</span>
                    <span class="muted">${escapeHtml(stream.host)}</span>
                    ${stream.lastSeen ? `<span class="muted">· ${escapeHtml(stream.lastSeen.replace('T', ' ').slice(0, 16))}</span>` : ''}
                </div>
                <code class="stream-url">${escapeHtml(stream.url)}</code>
                ${probeLine}
                <div class="stream-actions">
                    <button class="small primary" onclick="openVlc('${escapeAttr(stream.url)}')">▶ VLC</button>
                    <button class="small secondary" onclick="inlinePlay(this, '${escapeAttr(stream.url)}')">▶ Встроенный</button>
                    <button class="small secondary" onclick="probeOne('${escapeAttr(stream.url)}')">Проверить</button>
                    ${stream.inPlaylist ? '' : `<button class="small secondary" onclick="streamAct('force-include', {urls: ['${escapeAttr(stream.url)}'], name: '${escapeAttr(stream.name)}'})">Вернуть в плейлист</button>`}
                    <button class="small secondary" onclick="streamAct('prefer', {url: '${escapeAttr(stream.url)}', name: '${escapeAttr(stream.name)}'})">Сделать первым</button>
                    ${stream.excluded ? '' : `<button class="small danger" onclick="streamAct('exclude-url', {urls: ['${escapeAttr(stream.url)}']})">Исключить URL</button>`}
                    <button class="small secondary" onclick="blockHost('${escapeAttr(stream.url)}')">Блок источника</button>
                </div>
            </div>
        </div>`;
}

async function streamAct(type, payload) {
    try {
        const result = await api('/api/action', {
            method: 'POST',
            body: JSON.stringify({ type, ...payload }),
        });
        toast(result.message, 'ok');
        await Promise.all([refresh(), loadStreams()]);
    } catch (error) {
        toast(error.message, 'error');
    }
}

function blockHost(url) {
    const host = hostOf(url);
    if (host) streamAct('block-url', { pattern: host });
}

function unblockUrl(pattern) {
    act('unblock-url', { pattern });
}

function bindExpand(buttonId, listId) {
    $(buttonId).addEventListener('click', () => {
        const items = [...$(listId).querySelectorAll('details.stream-group')];
        const expand = items.some((item) => !item.open);
        items.forEach((item) => { item.open = expand; });
        $(buttonId).textContent = expand ? 'Свернуть все' : 'Развернуть все';
    });
}

async function probeOne(url) {
    try {
        const result = await api('/api/probe', { method: 'POST', body: JSON.stringify({ url }) });
        state.probeResults[url] = result;
        updateProbeLine(url, result);
        renderStreams();
    } catch (error) {
        toast(error.message, 'error');
    }
}

async function probeSelected() {
    const urls = [...state.streamSelected].slice(0, 20);
    if (!urls.length) return toast('Ничего не выбрано', 'error');
    toast(`Проверяю ${urls.length}…`, 'info');
    try {
        const result = await api('/api/probe-batch', { method: 'POST', body: JSON.stringify({ urls }) });
        result.results.forEach((item) => { state.probeResults[item.url] = item; });
        const alive = result.results.filter((item) => item.ok).length;
        toast(`Отвечают ${alive} из ${result.results.length}`, alive ? 'ok' : 'error');
        renderStreams();
    } catch (error) {
        toast(error.message, 'error');
    }
}

function hostOf(url) {
    try { return new URL(url).hostname; } catch { return ''; }
}

function updateProbeLine(url, result) {
    document.querySelectorAll('.probe-line').forEach((node) => {
        if (node.dataset.url !== url) return;
        node.className = `probe-line ${result.ok ? 'ok' : 'bad'}`;
        node.textContent = `${result.ok ? 'Работает' : 'Не отвечает'} · ${result.status} · ${result.ms} мс`;
    });
}

async function probeGroup(event, button) {
    event?.stopPropagation();
    const group = button.closest('[data-urls]');
    const urls = JSON.parse(group.dataset.urls || '[]').slice(0, 20);
    if (!urls.length) return;
    toast(`Проверяю ${urls.length}…`, 'info');
    try {
        const result = await api('/api/probe-batch', { method: 'POST', body: JSON.stringify({ urls }) });
        result.results.forEach((item) => {
            state.probeResults[item.url] = item;
            updateProbeLine(item.url, item);
        });
        const alive = result.results.filter((item) => item.ok).length;
        toast(`Отвечают ${alive} из ${result.results.length}`, alive ? 'ok' : 'error');
    } catch (error) {
        toast(error.message, 'error');
    }
}

function closeCompare(slot) {
    (slot._hls || []).forEach((hls) => hls.destroy());
    slot._hls = [];
    slot.innerHTML = '';
    slot.dataset.open = '0';
}

function compareAll(event, button) {
    event?.stopPropagation();
    const group = button.closest('[data-urls]');
    const urls = JSON.parse(group.dataset.urls || '[]').slice(0, 6);
    const slot = group.querySelector('.compare-slot');
    if (!slot || !urls.length) return;
    if (slot.dataset.open === '1') {
        closeCompare(slot);
        return;
    }
    slot.dataset.open = '1';
    slot.innerHTML = `
        <div class="compare-head">
            <strong>Все потоки: ${urls.length}</strong>
            <label class="inline-field" data-tip="По умолчанию звук идёт только у первого плеера"><input type="checkbox" class="compare-audio"> звук у всех</label>
            <button class="small danger" data-tip="Остановить все плееры" onclick="closeCompare(this.closest('.compare-slot'))">Закрыть все</button>
        </div>
        <div class="compare-grid">
            ${urls.map((url, index) => `
                <div class="compare-cell">
                    <div class="compare-meta">
                        <span class="pill">#${index + 1}</span>
                        <span class="compare-status">загрузка…</span>
                        <span class="compare-res"></span>
                    </div>
                    <video controls playsinline ${index ? 'muted' : ''}></video>
                    <code class="stream-url">${escapeHtml(url)}</code>
                    <div class="stream-actions">
                        <button class="small secondary" data-tip="Открыть в VLC" onclick="openVlc('${escapeAttr(url)}')">▶ VLC</button>
                        <button class="small secondary" data-tip="Проверить поток" onclick="probeOne('${escapeAttr(url)}')">Проверить</button>
                    </div>
                </div>`).join('')}
        </div>`;
    const videos = [...slot.querySelectorAll('video')];
    slot._hls = [];
    urls.forEach((url, index) => startComparePlayer(videos[index], url, slot));
    slot.querySelector('.compare-audio')?.addEventListener('change', (changeEvent) => {
        videos.forEach((video) => { video.muted = !changeEvent.target.checked; });
        if (!changeEvent.target.checked && videos[0]) videos[0].muted = false;
    });
}

function startComparePlayer(video, url, slot) {
    const cell = video.closest('.compare-cell');
    const status = cell.querySelector('.compare-status');
    const resolution = cell.querySelector('.compare-res');
    const started = performance.now();
    const fail = (reason) => {
        status.textContent = reason;
        status.className = 'compare-status bad';
    };
    video.addEventListener('playing', () => {
        status.textContent = 'играет';
        status.className = 'compare-status ok';
        const size = video.videoWidth ? `${video.videoWidth}×${video.videoHeight} · ` : '';
        resolution.textContent = `${size}${Math.round(performance.now() - started)} мс`;
    });
    video.addEventListener('error', () => fail('ошибка'));
    if (url.toLowerCase().includes('.m3u8') && window.Hls && window.Hls.isSupported()) {
        const hls = new window.Hls({ enableWorker: false });
        hls.loadSource(url);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.ERROR, (_event, data) => {
            if (data.fatal) fail(`HLS: ${data.type}`);
        });
        slot._hls.push(hls);
    } else {
        video.src = url;
    }
}

function bindStreams() {
    ['stream-search', 'stream-host'].forEach((id) =>
        $(id).addEventListener('input', debounce(() => loadStreams(), 350)));
    ['stream-status', 'stream-reason', 'stream-alive', 'stream-source', 'stream-group',
        'stream-epg', 'stream-shift', 'stream-ext', 'stream-score', 'stream-sort']
        .forEach((id) => $(id).addEventListener('change', () => loadStreams()));
    $('stream-grouped').addEventListener('change', () => loadStreams());
    $('stream-refresh').addEventListener('click', () => loadStreams(true));
    $('stream-reset').addEventListener('click', () => {
        ['stream-search', 'stream-host', 'stream-score'].forEach((id) => { $(id).value = ''; });
        ['stream-status', 'stream-reason', 'stream-alive', 'stream-source', 'stream-group',
            'stream-epg', 'stream-shift', 'stream-ext'].forEach((id) => { $(id).value = ''; });
        $('stream-sort').value = 'name';
        loadStreams();
    });
    $('stream-select-all').addEventListener('change', (event) => {
        visibleStreamUrls().forEach((url) => event.target.checked
            ? state.streamSelected.add(url)
            : state.streamSelected.delete(url));
        renderStreams();
    });
    $('stream-list').addEventListener('change', (event) => {
        if (!event.target.classList.contains('stream-select')) return;
        const url = event.target.dataset.url;
        event.target.checked ? state.streamSelected.add(url) : state.streamSelected.delete(url);
        $('stream-selected-count').textContent = `${state.streamSelected.size} выбрано`;
    });
    $('stream-bulk-exclude').addEventListener('click', () => {
        if (!state.streamSelected.size) return toast('Ничего не выбрано', 'error');
        if (confirmAction(`Исключить ${state.streamSelected.size} URL?`)) {
            streamAct('exclude-url', { urls: [...state.streamSelected] });
        }
    });
    $('stream-bulk-force').addEventListener('click', () => {
        if (!state.streamSelected.size) return toast('Ничего не выбрано', 'error');
        if (confirmAction(`Вернуть ${state.streamSelected.size} URL в плейлист?`)) {
            streamAct('force-include', { urls: [...state.streamSelected] });
        }
    });
    $('stream-bulk-probe').addEventListener('click', probeSelected);
}

function includeChannel(name) {
    act('include', { name });
}

function mergeChannel(name) {
    const into = prompt(`Слить «${name}» в канал:`, name);
    if (into && into.trim() && into !== name) act('merge', { from: name, into: into.trim() });
}

function renameChannel(name) {
    const to = prompt(`Новое название для «${name}»:`, name);
    if (to && to.trim() && to !== name) act('rename', { from: name, to: to.trim() });
}

function setCategory(name) {
    const group = prompt(`Категория для «${name}»:`, '');
    if (group && group.trim()) act('category', { name, group: group.trim() });
}

function moveCategory(index, delta) {
    const order = [...state.overview.categories];
    const target = index + delta;
    if (target < 0 || target >= order.length) return;
    [order[index], order[target]] = [order[target], order[index]];
    act('category-order', { order });
}

function renameCategory(oldName) {
    const newName = prompt(`Новое имя категории «${oldName}»:`, oldName);
    if (newName && newName.trim() && newName !== oldName) act('category-rename', { from: oldName, to: newName.trim() });
}

function toggleSource(source, enable) {
    act('source-toggle', { source, enabled: enable });
}

function restoreBackup(name) {
    if (confirmAction(`Восстановить бэкап ${name}?`)) act('restore', { name });
}

function probe(url) {
    api('/api/probe', { method: 'POST', body: JSON.stringify({ url }) })
        .then((result) => toast(
            `${result.ok ? 'Работает' : 'Не отвечает'} · ${result.status} · ${result.ms} мс${result.contentType ? ' · ' + result.contentType : ''}`,
            result.ok ? 'ok' : 'error'))
        .catch((error) => toast(error.message, 'error'));
}

function openVlc(url) {
    api('/api/preview', { method: 'POST', body: JSON.stringify({ url, player: 'vlc' }) })
        .then((result) => toast(result.message, 'ok'))
        .catch((error) => toast(error.message, 'error'));
}

function inlinePlay(button, url) {
    const container = button.closest('.stream-body')
        || button.closest('.compare-cell')
        || button.parentElement;
    let box = container.querySelector(':scope > .inline-player');
    if (!box) {
        box = document.createElement('div');
        box.className = 'inline-player';
        container.appendChild(box);
    }
    if (box.hls) {
        box.hls.destroy();
        box.hls = null;
    }
    box.innerHTML = '';
    const video = document.createElement('video');
    video.controls = true;
    video.autoplay = true;
    video.playsInline = true;
    const note = document.createElement('div');
    note.className = 'muted';
    const close = document.createElement('button');
    close.className = 'small secondary';
    close.textContent = 'Закрыть';
    close.onclick = () => {
        if (box.hls) box.hls.destroy();
        box.remove();
    };
    box.append(video, note, close);

    const fail = (reason) => {
        note.innerHTML = `${escapeHtml(reason)}. <button class="small primary">▶ VLC</button>`;
        note.querySelector('button').onclick = () => openVlc(url);
    };
    if (url.toLowerCase().includes('.m3u8') && window.Hls && window.Hls.isSupported()) {
        const hls = new window.Hls({ enableWorker: false });
        hls.loadSource(url);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.ERROR, (_event, data) => {
            if (data.fatal) fail(`Ошибка HLS (${data.type})`);
        });
        box.hls = hls;
        note.textContent = 'Загрузка HLS…';
    } else {
        video.src = url;
        note.textContent = 'Пробую открыть напрямую…';
    }
    video.addEventListener('playing', () => { note.textContent = 'Играет'; });
    video.addEventListener('error', () => fail('Браузер не смог воспроизвести поток (формат или CORS)'));
}

async function copyUrl(url) {
    try {
        await navigator.clipboard.writeText(url);
        toast('URL скопирован', 'ok');
    } catch {
        prompt('Скопируйте URL:', url);
    }
}

function bindSettings() {
    $('add-time').addEventListener('click', () => {
        const value = $('new-time').value;
        if (!value) return toast('Выберите время', 'error');
        if (state.draft.schedule.includes(value)) return toast('Такое время уже есть', 'error');
        state.draft.schedule = [...state.draft.schedule, value].sort();
        $('new-time').value = '';
        paintSchedule();
    });
    $('add-epg-extra').addEventListener('click', () => {
        const value = $('new-epg-extra').value.trim();
        if (!value) return toast('Вставьте URL', 'error');
        if (!/^https?:\/\//.test(value)) return toast('URL должен начинаться с http(s)://', 'error');
        if (state.draft.epgExtras.includes(value)) return toast('Такой URL уже есть', 'error');
        state.draft.epgExtras = [...state.draft.epgExtras, value];
        $('new-epg-extra').value = '';
        paintEpgExtras();
    });
    $('save-settings').addEventListener('click', saveSettings);
}

function bind() {
    bindSettings();
    document.querySelectorAll('.tabs button').forEach((button) => {
        button.addEventListener('click', () => {
            document.querySelectorAll('.tabs button').forEach((b) => b.classList.toggle('active', b === button));
            document.querySelectorAll('.tab').forEach((tab) => tab.classList.toggle('active', tab.id === `tab-${button.dataset.tab}`));
            $('page-title').textContent =
                button.querySelector('span')?.textContent || button.textContent.trim();
            if (button.dataset.tab === 'streams' && !state.streamGroups.length) loadStreams();
        });
    });
    bindStreams();
    bindExpand('channels-expand', 'channel-list');
    bindExpand('stream-expand', 'stream-list');
    const quickNames = () => $('quick-exclude').value
        .split(/[,;\n]+/)
        .map((item) => item.trim())
        .filter((item, index, list) => item && list.indexOf(item) === index);
    const quickExclude = () => {
        const names = quickNames();
        if (!names.length) return toast('Вставьте название канала', 'error');
        act('exclude', { names });
        $('quick-exclude').value = '';
    };
    $('quick-exclude-btn').addEventListener('click', quickExclude);
    $('quick-exclude').addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.shiftKey) {
            event.preventDefault();
            quickExclude();
        }
    });
    $('search').addEventListener('input', debounce(() => loadChannels(), 300));
    $('group-filter').addEventListener('change', () => loadChannels());
    $('load-more').addEventListener('click', () => { state.limit += 150; loadChannels(false); });
    $('btn-refresh').addEventListener('click', refresh);
    $('btn-undo').addEventListener('click', () => act('undo'));
    $('select-all').addEventListener('change', (event) => {
        state.channels.forEach((channel) => event.target.checked
            ? state.selected.add(channel.name)
            : state.selected.delete(channel.name));
        renderChannels(state.channelsTotal ?? state.channels.length);
    });
    $('channel-list').addEventListener('change', (event) => {
        if (!event.target.classList.contains('channel-select')) return;
        const channel = state.channels[Number(event.target.dataset.index)];
        if (!channel) return;
        event.target.checked ? state.selected.add(channel.name) : state.selected.delete(channel.name);
        updateBulk();
    });
    $('bulk-exclude').addEventListener('click', () => {
        if (!state.selected.size) return toast('Ничего не выбрано', 'error');
        if (confirmAction(`Исключить ${state.selected.size} каналов?`)) {
            act('exclude', { names: [...state.selected] });
        }
    });
    $('create-category').addEventListener('click', () => {
        const name = $('new-category').value.trim();
        if (name) act('category-create', { name }).then(() => { $('new-category').value = ''; });
    });
    $('block-url').addEventListener('click', () => {
        const pattern = $('block-pattern').value.trim();
        if (pattern) act('block-url', { pattern }).then(() => { $('block-pattern').value = ''; });
    });
    $('export-mode').addEventListener('change', updateExportLink);
    $('export-category').addEventListener('change', updateExportLink);
    $('btn-build').addEventListener('click', () => {
        if (confirmAction('Собрать плейлист локально (без проверки потоков)?')) {
            const output = $('output');
            output.classList.remove('hidden');
            $('output-text').textContent = 'Сборка идёт… Окно обновится по завершении.';
            $('btn-build').disabled = true;
            api('/api/build', { method: 'POST', body: JSON.stringify({ noProbe: true }) })
                .then((result) => {
                    const last = result.tail.filter((line) => line.trim()).slice(-1)[0] || '';
                    $('output-text').textContent =
                        `${result.ok ? 'Сборка завершена' : 'Сборка с ошибкой'} за ${result.seconds} с\n` +
                        `Итог: ${last}\n\n` + result.tail.join('\n');
                    toast(result.ok ? 'Сборка завершена' : 'Сборка с ошибкой', result.ok ? 'ok' : 'error');
                })
                .catch((error) => { $('output-text').textContent = error.message; })
                .finally(() => { $('btn-build').disabled = false; });
        }
    });
    $('btn-publish').addEventListener('click', () => {
        const message = prompt('Сообщение коммита:', 'chore: panel update');
        if (message === null) return;
        if (confirmAction('Опубликовать изменения на GitHub?')) {
            api('/api/publish', { method: 'POST', body: JSON.stringify({ message }) })
                .then((result) => { toast(result.message, 'ok'); refresh(); })
                .catch((error) => toast(error.message, 'error'));
        }
    });
    $('close-output').addEventListener('click', () => $('output').classList.add('hidden'));
}

function updateExportLink() {
    const mode = $('export-mode').value;
    const category = $('export-category').value;
    $('export-link').href = `/api/export?mode=${encodeURIComponent(mode)}&category=${encodeURIComponent(category)}`;
}

function debounce(fn, ms) {
    let timer;
    return (...args) => {
        clearTimeout(timer);
        timer = setTimeout(() => fn(...args), ms);
    };
}

bind();
refresh();
