const state = {
    overview: null,
    channels: [],
    selected: new Set(),
    limit: 300,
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
        `<li><code>${escapeHtml(p)}</code></li>`).join('') || '<li class="muted">Пусто</li>';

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
        state.limit = 300;
        state.selected.clear();
    }
    const term = $('search').value.trim();
    const group = $('group-filter').value;
    try {
        const result = await api(`/api/channels?q=${encodeURIComponent(term)}&group=${encodeURIComponent(group)}&limit=${state.limit}`);
        state.channels = result.channels;
        renderChannels(result.total);
    } catch (error) {
        toast(`Каналы: ${error.message}`, 'error');
    }
}

function renderChannels(total) {
    $('channel-list').innerHTML = state.channels.map((channel, index) => `
        <article class="channel-card">
            <input type="checkbox" class="channel-select" data-index="${index}" ${state.selected.has(channel.name) ? 'checked' : ''}>
            <div class="channel-main">
                <div class="channel-title">
                    <strong>${escapeHtml(channel.name)}</strong>
                    <span class="pill">${escapeHtml(channel.group || 'без категории')}</span>
                    <span class="pill muted-pill">${channel.count} поток(ов)</span>
                </div>
                <details>
                    <summary>Потоки</summary>
                    <ol class="stream-list">
                        ${channel.streams.map((url, streamIndex) => `
                            <li>
                                <code>${escapeHtml(url)}</code>
                                <button class="small secondary" onclick="probe('${escapeAttr(url)}')">Проверить</button>
                                <button class="small secondary" onclick="copyUrl('${escapeAttr(url)}')">Копировать</button>
                                <button class="small secondary" onclick="preview('${escapeAttr(url)}')">Открыть</button>
                                <button class="small primary" onclick="act('prefer', {name: '${escapeAttr(channel.name)}', index: ${streamIndex + 1}})">Сделать первым</button>
                            </li>`).join('')}
                    </ol>
                </details>
            </div>
            <div class="channel-actions">
                <button class="small danger" onclick="act('exclude', {name: '${escapeAttr(channel.name)}'})">Исключить</button>
                <button class="small secondary" onclick="includeChannel('${escapeAttr(channel.name)}')">Вернуть</button>
                <button class="small secondary" onclick="mergeChannel('${escapeAttr(channel.name)}')">Слить</button>
                <button class="small secondary" onclick="renameChannel('${escapeAttr(channel.name)}')">Переименовать</button>
                <button class="small secondary" onclick="setCategory('${escapeAttr(channel.name)}')">Категория</button>
            </div>
        </article>`).join('');
    $('load-more').classList.toggle('hidden', state.channels.length >= total);
    updateBulk();
}

function updateBulk() {
    $('bulk-bar').classList.toggle('hidden', state.channels.length === 0);
    $('selected-count').textContent = `${state.selected.size} выбрано`;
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

function preview(url) {
    const player = prompt('Плеер: browser, vlc или mpv', 'browser');
    if (!player) return;
    api('/api/preview', { method: 'POST', body: JSON.stringify({ url, player }) })
        .then((result) => toast(result.message, 'ok'))
        .catch((error) => toast(error.message, 'error'));
}

async function copyUrl(url) {
    try {
        await navigator.clipboard.writeText(url);
        toast('URL скопирован', 'ok');
    } catch {
        prompt('Скопируйте URL:', url);
    }
}

function bind() {
    document.querySelectorAll('.tabs button').forEach((button) => {
        button.addEventListener('click', () => {
            document.querySelectorAll('.tabs button').forEach((b) => b.classList.toggle('active', b === button));
            document.querySelectorAll('.tab').forEach((tab) => tab.classList.toggle('active', tab.id === `tab-${button.dataset.tab}`));
        });
    });
    $('search').addEventListener('input', debounce(() => loadChannels(), 300));
    $('group-filter').addEventListener('change', () => loadChannels());
    $('load-more').addEventListener('click', () => { state.limit += 300; loadChannels(false); });
    $('btn-refresh').addEventListener('click', refresh);
    $('btn-undo').addEventListener('click', () => act('undo'));
    $('select-all').addEventListener('change', (event) => {
        state.channels.forEach((channel) => event.target.checked
            ? state.selected.add(channel.name)
            : state.selected.delete(channel.name));
        renderChannels(state.overview?.channels ?? state.channels.length);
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
            $('output-text').textContent = 'Сборка…';
            api('/api/build', { method: 'POST', body: JSON.stringify({ noProbe: true }) })
                .then((result) => {
                    $('output-text').textContent = `ok=${result.ok} за ${result.seconds} с\n\n` + result.tail.join('\n');
                    toast(result.ok ? 'Сборка завершена' : 'Сборка с ошибкой', result.ok ? 'ok' : 'error');
                })
                .catch((error) => { $('output-text').textContent = error.message; });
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
