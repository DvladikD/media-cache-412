const state = {
    overview: null,
    channels: [],
    channelsView: 'categories',
    playlistSearchMode: 'channel',
    sourcesList: [],
    selected: new Set(),
    streamGroups: [],
    streamItems: [],
    streamSelected: new Set(),
    probeResults: {},
    streamOrigin: '',
    dragRow: null,
    draft: [],
    settingsDraft: null,
    onlyIncludedGroups: new Set(),
    groupRegistry: new Map(),
    audioOwner: null,
    audioOwnerSlot: null,
};

const $ = (id) => document.getElementById(id);
const CHANNELS_LIMIT = 5000;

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
    const stack = $('toast-stack');
    const node = document.createElement('div');
    node.className = `toast ${kind}`;
    node.textContent = message;
    node.title = 'Скрыть уведомление';
    stack.appendChild(node);
    while (stack.children.length > 4) stack.firstElementChild.remove();
    let gone = false;
    const dismiss = () => {
        if (gone) return;
        gone = true;
        node.classList.add('exit');
        setTimeout(() => node.remove(), 180);
    };
    node.addEventListener('click', dismiss, { once: true });
    setTimeout(dismiss, 4000);
}

const ACTION_LABELS = {
    exclude: 'в чёрный список', include: 'возврат', merge: 'слияние', rename: 'переименование',
    category: 'категория', prefer: 'поток первым', 'block-url': 'блокировка',
    'unblock-url': 'снятие блокировки', 'force-include': 'возврат URL',
    'exclude-url': 'URL в чёрный список', 'soft-exclude-url': 'скрыть поток',
    'soft-include-url': 'вернуть поток', 'reorder-streams': 'порядок потоков',
    'channel-order': 'порядок каналов', 'channel-order-reset': 'сброс порядка каналов',
    'logo-override': 'логотип', 'source-toggle': 'источник',
    'category-create': 'новая категория', 'category-rename': 'переименование категории',
    'category-order': 'порядок категорий', 'settings-update': 'расписание',
    'settings-update-epg': 'EPG', 'settings-update-logos': 'логотипы',
    'rename-stream': 'переименование потока',
    'add-stream': 'новый поток',
    'candidate-add': 'новый кандидат', 'source-add': 'новый источник',
};

// Человеческие подписи причин отсева — fallback, если сервер прислал только код
// (актуально для rejected-only потоков и кандидатов source-search).
const REASON_LABELS = {
    probe: 'Не проходит проверку',
    decode: 'Не декодируется',
    black: 'Чёрный экран',
    static: 'Застывший кадр',
    hls: 'Просроченный или архив',
    language: 'Не русский язык',
    region: 'Региональный канал',
    geoblock: 'Заглушка провайдера',
    soft: 'Скрыт вручную',
    excluded: 'Исключено вручную',
    '': 'Недоступен',
};

function streamReasonLabel(reason, label) {
    if (label) return label;
    if (reason && state.streamReasonLabels && state.streamReasonLabels[reason]) {
        return state.streamReasonLabels[reason];
    }
    if (reason && REASON_LABELS[reason]) return REASON_LABELS[reason];
    // Сервер мог прислать уже человеческий текст вместо кода — показываем как есть.
    return reason || '';
}

function queueAction(type, payload = {}) {
    state.draft.push({ type, payload, label: ACTION_LABELS[type] || type });
    updateDraftBar();
    toast(`В черновик: ${ACTION_LABELS[type] || type}`, 'info');
}

function act(type, payload = {}) {
    queueAction(type, payload);
}

const DRAFT_STORAGE = 'iptv.draft';
const STREAM_VIEW_STORAGE = 'iptv.streamView';
const GROUP_VIEW_STORAGE = 'iptv.groupView';

function groupViewMode() {
    try { return localStorage.getItem(GROUP_VIEW_STORAGE) || 'grid'; } catch (error) { return 'grid'; }
}

function saveGroupView(mode) {
    try { localStorage.setItem(GROUP_VIEW_STORAGE, mode); } catch (error) { /* ignore */ }
}

// Вид вкладки «Каналы»: 'categories' — группы по категориям, 'flat' — все
// каналы одним плоским списком в порядке опубликованного плейлиста.
const CHANNELS_VIEW_STORAGE = 'iptv.channelsView';

function channelsViewMode() {
    try { return localStorage.getItem(CHANNELS_VIEW_STORAGE) === 'flat' ? 'flat' : 'categories'; }
    catch (error) { return 'categories'; }
}

function paintChannelsViewSwitch() {
    document.querySelectorAll('[data-channels-view]').forEach((button) => {
        const active = button.dataset.channelsView === state.channelsView;
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
        button.classList.toggle('active', active);
    });
}

function setChannelsView(mode) {
    if (mode !== 'categories' && mode !== 'flat') return;
    const changed = state.channelsView !== mode;
    state.channelsView = mode;
    try { localStorage.setItem(CHANNELS_VIEW_STORAGE, mode); } catch (error) { /* ignore */ }
    paintChannelsViewSwitch();
    if (!changed) return;
    // Перерендер из уже загруженных данных; fetch нужен, только если список пуст.
    if (state.channels?.length) {
        renderChannels(state.channelsTotal ?? state.channels.length);
    } else {
        loadChannels();
    }
}

const LIST_SIZE_STORAGE = 'iptv.listSize';

function applyListSize(size) {
    document.body.dataset.listSize = size;
    const select = $('list-size');
    if (select) select.value = size;
    try { localStorage.setItem(LIST_SIZE_STORAGE, size); } catch (error) { /* ignore */ }
}

function saveStreamView() {
    const view = { grouped: $('stream-grouped').checked };
    [
        'stream-search', 'stream-host', 'stream-score', 'stream-status', 'stream-reason',
        'stream-alive', 'stream-source', 'stream-group', 'stream-epg', 'stream-shift',
        'stream-ext', 'stream-sort',
    ].forEach((id) => { view[id] = $(id).value; });
    try { localStorage.setItem(STREAM_VIEW_STORAGE, JSON.stringify(view)); } catch (error) { /* ignore */ }
}

function loadStreamView() {
    try {
        const view = JSON.parse(localStorage.getItem(STREAM_VIEW_STORAGE) || 'null');
        if (!view) return;
        $('stream-grouped').checked = view.grouped !== false;
        for (const [id, value] of Object.entries(view)) {
            if (id !== 'grouped' && typeof value === 'string' && $(id)) $(id).value = value;
        }
    } catch (error) { /* ignore */ }
}

function saveDraftToStorage() {
    try {
        if (state.draft.length) {
            localStorage.setItem(DRAFT_STORAGE, JSON.stringify(state.draft));
        } else {
            localStorage.removeItem(DRAFT_STORAGE);
        }
    } catch (error) { /* приватный режим и т.п. */ }
}

function loadDraftFromStorage() {
    try {
        const items = JSON.parse(localStorage.getItem(DRAFT_STORAGE) || 'null');
        if (Array.isArray(items)) state.draft = items.filter((item) => item && item.type);
    } catch (error) {
        state.draft = [];
    }
}

function updateDraftBar() {
    const bar = $('draft-bar');
    if (!bar) return;
    bar.classList.toggle('hidden', state.draft.length === 0);
    if (!state.draft.length) $('draft-list')?.classList.add('hidden');
    $('draft-summary').textContent = `${state.draft.length} ${plural(state.draft.length, ['действие', 'действия', 'действий'])} в черновике`;
    $('draft-labels').textContent = state.draft.slice(-4).map((item) => item.label).join(' · ');
    renderDraftList();
    saveDraftToStorage();
    paintDraftMarks();
    paintPlaylistDraftMarks();
}

function draftNameKey(value) {
    return String(value || '').trim().toLowerCase().replace(/ё/g, 'е');
}

function draftTouched() {
    const names = new Set();
    const urls = new Set();
    for (const item of state.draft) {
        const payload = item.payload || {};
        [payload.name, payload.from, payload.into, payload.to].forEach((value) => {
            if (value) names.add(draftNameKey(value));
        });
        (payload.names || []).forEach((value) => names.add(draftNameKey(value)));
        if (payload.url) urls.add(payload.url);
        (payload.urls || []).forEach((value) => urls.add(value));
    }
    return { names, urls };
}

// Отметки «✎ не сохранено» на каналах/потоках, которых касаются действия черновика.
function paintDraftMarks() {
    document.querySelectorAll('.draft-touched').forEach((el) => el.classList.remove('draft-touched'));
    document.querySelectorAll('.draft-chip').forEach((el) => el.remove());
    if (!state.draft.length) return;
    const { names, urls } = draftTouched();
    const markGroup = (el) => {
        if (!el || el.classList.contains('draft-touched')) return;
        el.classList.add('draft-touched');
        const summary = el.querySelector(':scope > summary');
        if (summary && !summary.querySelector('.draft-chip')) {
            const chip = document.createElement('span');
            chip.className = 'draft-chip';
            chip.textContent = '✎ не сохранено';
            chip.title = 'Этого канала или потока касается несохранённое действие в черновике';
            const actions = summary.querySelector('.row-actions, .summary-actions');
            if (actions) {
                actions.prepend(chip);
            } else {
                summary.appendChild(chip);
            }
        }
    };
    if (names.size) {
        document.querySelectorAll('[data-channel-name]').forEach((el) => {
            if (names.has(draftNameKey(el.dataset.channelName))) markGroup(el);
        });
        document.querySelectorAll('[data-group-name]').forEach((el) => {
            if (names.has(draftNameKey(el.dataset.groupName))) markGroup(el);
        });
    }
    if (urls.size) {
        document.querySelectorAll('.stream-row[data-url], .compare-cell[data-url]').forEach((el) => {
            if (urls.has(el.dataset.url)) {
                el.classList.add('draft-touched');
                markGroup(el.closest('details'));
            }
        });
    }
}

function streamManualMarks(stream) {
    const marks = [];
    if (stream.preferredRank !== undefined && stream.preferredRank !== null) marks.push('поток первым');
    if (stream.softExcluded) marks.push('скрыт вручную');
    if (stream.localAlive) marks.push('проверен локально');
    return marks;
}

function manualChip(marks, extraClass = '') {
    if (!marks || !marks.length) return '';
    const pending = Boolean(state.overview?.pending
        && ((state.overview.pending.count ?? state.overview.pending.actions?.length ?? 0) > 0));
    const awaiting = !pending && Boolean(state.overview?.awaitingBuild);
    const stageClass = pending ? 'stage-saved' : (awaiting ? 'stage-awaiting' : 'stage-applied');
    const stageTip = pending
        ? 'Сохранено вручную, ещё не опубликовано'
        : awaiting
            ? 'Опубликовано, ждёт пересборки плейлиста'
            : 'Настроено вручную и сохранено в настройках';
    return `<span class="chip manual-mark ${stageClass} ${extraClass}" data-tip="${stageTip}: ${escapeAttr(marks.join(', '))}">✎ ${escapeHtml(marks.join(' · '))}</span>`;
}

function renderDraftList() {
    const list = $('draft-list');
    if (!list) return;
    list.innerHTML = state.draft.map((item, index) => `
        <div class="draft-item">
            <span class="muted">${index + 1}.</span>
            <span>${escapeHtml(item.label)}</span>
            <button class="small danger-ghost" data-tip="Убрать это действие из черновика" aria-label="Убрать это действие из черновика" onclick="removeDraftItem(${index})">${ICON_X}</button>
        </div>`).join('') || '<div class="muted">Черновик пуст</div>';
}

function removeDraftItem(index) {
    state.draft.splice(index, 1);
    updateDraftBar();
}

function toggleDraftList() {
    $('draft-list').classList.toggle('hidden');
}

async function applyDraft(confirmed = false) {
    if (!state.draft.length || state.saving) return;
    if (!confirmed && !await confirmAction(`Сохранить ${state.draft.length} действий?`)) return;
    state.saving = true;
    $('draft-save').disabled = true;
    try {
        const result = await api('/api/action', {
            method: 'POST',
            body: JSON.stringify({
                type: 'apply-batch',
                actions: state.draft.map(({ type, payload }) => ({ type, ...payload })),
            }),
        });
        toast(`${result.message}. Опубликуйте, чтобы плейлист обновился`, 'ok');
        state.draft = [];
        state.settingsDraft = null;
        persistSettingsDraft();
        updateDraftBar();
        await refresh();
        if (streamsVisible()) await loadStreams(true);
    } catch (error) {
        toast(error.message, 'error');
    } finally {
        state.saving = false;
        $('draft-save').disabled = false;
    }
}

function streamsVisible() {
    return state.streamGroups.length > 0
        || document.getElementById('tab-streams')?.classList.contains('active');
}

async function cancelDraft() {
    if (!state.draft.length) return;
    if (!await confirmAction('Отменить все изменения черновика?', true)) return;
    state.draft = [];
    updateDraftBar();
    refresh();
    if (streamsVisible()) loadStreams(true);
}

let modalResolve = null;
let modalReturnFocus = null;
let modalSuggestions = [];
let modalVisibleSuggestions = [];
let modalActive = -1;

function closeModal(value) {
    const resolve = modalResolve;
    modalResolve = null;
    modalSuggestions = [];
    modalVisibleSuggestions = [];
    modalActive = -1;
    $('modal-suggestions').classList.add('hidden');
    clearSourceSearchModal();
    $('modal-overlay').classList.add('hidden');
    document.body.style.overflow = '';
    document.removeEventListener('keydown', modalKeydown, true);
    resolve?.(value);
    if (modalReturnFocus && modalReturnFocus.isConnected) modalReturnFocus.focus();
    modalReturnFocus = null;
}

function paintModalActive() {
    const items = $('modal-suggestions').querySelectorAll('.modal-suggestion');
    items.forEach((node, index) => node.classList.toggle('active', index === modalActive));
    items[modalActive]?.scrollIntoView({ block: 'nearest' });
}

function renderModalSuggestions() {
    const box = $('modal-suggestions');
    const inputNode = $('modal-input');
    if (inputNode.classList.contains('hidden') || !modalSuggestions.length) {
        box.classList.add('hidden');
        return;
    }
    const query = inputNode.value.trim().toLowerCase();
    // Короткие списки (категории) показываем целиком, длинные (каналы) — по 8 совпадений.
    const limit = modalSuggestions.length > 50 ? 8 : modalSuggestions.length;
    modalVisibleSuggestions = modalSuggestions
        .filter((item) => !query || item.toLowerCase().includes(query))
        .slice(0, limit);
    if (!modalVisibleSuggestions.length
        || (modalVisibleSuggestions.length === 1 && modalVisibleSuggestions[0].toLowerCase() === query)) {
        box.classList.add('hidden');
        modalActive = -1;
        return;
    }
    if (modalActive < 0 || modalActive >= modalVisibleSuggestions.length) modalActive = 0;
    box.innerHTML = modalVisibleSuggestions.map((item, index) => `
        <div class="modal-suggestion${index === modalActive ? ' active' : ''}" data-index="${index}">${escapeHtml(item)}</div>`).join('');
    box.classList.remove('hidden');
}

function modalKeydown(event) {
    const box = $('modal-suggestions');
    const suggestionsOpen = !box.classList.contains('hidden');
    if (event.key === 'Escape') {
        event.preventDefault();
        if (suggestionsOpen) {
            box.classList.add('hidden');
            modalActive = -1;
        } else {
            closeModal(null);
        }
    } else if (event.key === 'ArrowDown' && suggestionsOpen) {
        event.preventDefault();
        modalActive = Math.min(modalActive + 1, modalVisibleSuggestions.length - 1);
        paintModalActive();
    } else if (event.key === 'ArrowUp' && suggestionsOpen) {
        event.preventDefault();
        modalActive = Math.max(modalActive - 1, 0);
        paintModalActive();
    } else if (event.key === 'Enter' && !$('modal-input').classList.contains('hidden')) {
        event.preventDefault();
        if (suggestionsOpen && modalActive >= 0 && modalVisibleSuggestions[modalActive]) {
            closeModal(modalVisibleSuggestions[modalActive]);
        } else {
            closeModal($('modal-input').value);
        }
    }
}

function showModal({ title = '', message = '', input = false, value = '', placeholder = '', okText = 'OK', cancelText = 'Отмена', danger = false, suggestions = [] } = {}) {
    if (modalResolve) closeModal(null);
    clearSourceSearchModal();
    $('modal-ok').classList.remove('hidden');
    $('modal-cancel').classList.remove('hidden');
    modalReturnFocus = document.activeElement;
    $('modal-title').textContent = title;
    const messageNode = $('modal-message');
    messageNode.textContent = message;
    messageNode.classList.toggle('hidden', !message);
    const inputNode = $('modal-input');
    inputNode.value = value;
    inputNode.placeholder = placeholder;
    inputNode.classList.toggle('hidden', !input);
    const ok = $('modal-ok');
    ok.textContent = okText;
    ok.classList.toggle('danger', danger);
    ok.classList.toggle('primary', !danger);
    $('modal-cancel').textContent = cancelText;
    modalSuggestions = suggestions;
    modalVisibleSuggestions = [];
    modalActive = -1;
    $('modal-suggestions').classList.add('hidden');
    $('modal-overlay').classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    document.addEventListener('keydown', modalKeydown, true);
    return new Promise((resolve) => {
        modalResolve = resolve;
        if (input) {
            inputNode.focus();
            inputNode.select();
            renderModalSuggestions();
        } else {
            (danger ? $('modal-cancel') : ok).focus();
        }
    });
}

async function confirmAction(text, danger = false) {
    return Boolean(await showModal({ title: text, okText: 'Подтвердить', danger }));
}

async function promptAction(title, value = '', placeholder = '', suggestions = []) {
    return showModal({ title, input: true, value, placeholder, okText: 'OK', suggestions });
}

function channelNameSuggestions(exclude = '') {
    const names = new Set();
    (state.channels || []).forEach((channel) => names.add(channel.name));
    (state.streamGroups || []).forEach((group) => names.add(group.name));
    return [...names]
        .filter((name) => name && name !== exclude)
        .sort((a, b) => a.localeCompare(b, 'ru'));
}

function categorySuggestions() {
    return [...(state.overview?.categories || [])].filter((category) => category !== '');
}

// ── Поиск новых потоков для канала (source-search) ──────────────────────────
// Модалка переиспользует общую promise-систему showModal/closeModal: Esc,
// клик по оверлею и × закрывают её там же, где обычные confirm/prompt.
let sourceSearchCtx = null;

const SOURCE_KNOWN_BADGES = {
    playlist: { label: 'В плейлисте', cls: 'ok' },
    known: { label: 'Уже известен', cls: '' },
    rejected: { label: 'Отсечён', cls: 'warn' },
    new: { label: 'Новый адрес', cls: 'blue' },
};

function clearSourceSearchModal() {
    const body = $('source-search-body');
    if (body) {
        body.classList.add('hidden');
        body.innerHTML = '';
    }
    document.querySelector('.modal-card')?.classList.remove('modal-card--wide');
    $('modal-ok')?.classList.remove('hidden');
    $('modal-cancel')?.classList.remove('hidden');
    sourceSearchCtx = null;
}

function canonicalChannelKey(value) {
    const quality = new Set(['fd', 'hd', 'fhd', 'uhd', '4k', 'sd', 'h265', 'hevc']);
    const tokens = draftNameKey(value)
        .replace(/[^\p{L}\p{N}]+/gu, ' ')
        .trim()
        .split(/\s+/)
        .filter(Boolean);
    while (tokens.length > 1 && quality.has(tokens[tokens.length - 1])) tokens.pop();
    return tokens.join(' ');
}

function sameChannelName(a, b) {
    return canonicalChannelKey(a) !== '' && canonicalChannelKey(a) === canonicalChannelKey(b);
}

function draftHasStream(url) {
    return state.draft.some((item) => {
        if (!['add-stream', 'force-include', 'rename-stream'].includes(item.type)) return false;
        const payload = item.payload || {};
        return payload.url === url || (payload.urls || []).includes(url);
    });
}

// Несколько действий кандидата кладём в черновик одним updateDraftBar и одним тостом.
function queueDraftAction(type, payload) {
    state.draft.push({ type, payload, label: ACTION_LABELS[type] || type });
}

function openSourceSearch(event, name, tvgId = '', group = '') {
    event?.preventDefault();
    event?.stopPropagation();
    const ctx = {
        name: String(name || ''),
        tvgId: String(tvgId || ''),
        group: String(group || ''),
        results: [],
        addedUrls: new Set(),
        sourcesOk: undefined,
        sourcesTotal: undefined,
        seq: 0,
    };
    const modalPromise = showModal({ title: `Новые потоки: ${ctx.name}`, okText: 'Закрыть', cancelText: 'Закрыть' });
    // После showModal: он сам сбрасывает source-search состояние (clearSourceSearchModal).
    sourceSearchCtx = ctx;
    modalPromise.then(() => {
        if (sourceSearchCtx === ctx) clearSourceSearchModal();
    });
    setupSourceSearchBody(ctx);
    loadSourceSearch(ctx);
    $('modal-close')?.focus();
}

function setupSourceSearchBody(ctx) {
    document.querySelector('.modal-card')?.classList.add('modal-card--wide');
    $('modal-ok').classList.add('hidden');
    const cancel = $('modal-cancel');
    cancel.textContent = 'Закрыть';
    cancel.classList.remove('hidden');
    const body = $('source-search-body');
    body.classList.remove('hidden');
    body.innerHTML = `
        <div class="source-search">
            <div class="source-search-toolbar">
                <span id="source-search-meta" class="muted small">Ищу в источниках…</span>
                <button id="source-search-probe-all" type="button" class="small secondary" data-tip="Проверить доступность всех найденных потоков (до 60)" disabled>Проверить все</button>
            </div>
            <div id="source-search-list" class="source-search-list"></div>
            <div class="source-search-links">
                <button id="source-search-rejected" type="button" class="source-search-link" data-tip="Открыть отсечённые потоки этого канала на вкладке «Все потоки»">Показать все отсечённые потоки канала</button>
                <button id="source-search-playlists" type="button" class="source-search-link" data-tip="Открыть поиск новых плейлистов на вкладке «Источники»">Искать новые плейлисты с этим каналом</button>
            </div>
            <p class="muted small source-search-note">Проверка показывает только доступность; финальную проверку сделает сборка плейлиста.</p>
        </div>`;
    $('source-search-probe-all')?.addEventListener('click', (event) => probeAllSourceCandidates(event.currentTarget));
    $('source-search-rejected')?.addEventListener('click', showRejectedStreamsForChannel);
    $('source-search-playlists')?.addEventListener('click', showPlaylistSearchForChannel);
}

function sourceSearchListNode() {
    return $('source-search-list');
}

function setSourceSearchMeta(text) {
    const meta = $('source-search-meta');
    if (meta) meta.textContent = text;
}

function setProbeAllEnabled(enabled) {
    const button = $('source-search-probe-all');
    if (button) button.disabled = !enabled;
}

async function loadSourceSearch(ctx) {
    const seq = (ctx.seq += 1);
    setSourceSearchMeta('Ищу в источниках…');
    setProbeAllEnabled(false);
    const list = sourceSearchListNode();
    if (list) {
        list.innerHTML = '<div class="empty-state loading"><span class="spinner" aria-hidden="true"></span>Ищу в источниках… (первый поиск может занять до минуты)</div>';
    }
    try {
        const params = new URLSearchParams({ q: ctx.name, tvgId: ctx.tvgId || '' });
        const result = await api(`/api/source-search?${params.toString()}`);
        if (ctx !== sourceSearchCtx || seq !== ctx.seq) return;
        ctx.results = Array.isArray(result.results) ? result.results : [];
        ctx.sourcesOk = result.sourcesOk;
        ctx.sourcesTotal = result.sourcesTotal;
        ctx.results.forEach((item) => {
            if (item.url && draftHasStream(item.url)) ctx.addedUrls.add(item.url);
        });
        const metaParts = [`Найдено: ${ctx.results.length}`];
        if (ctx.sourcesTotal !== undefined && ctx.sourcesTotal !== null) {
            metaParts.push(`источники ${ctx.sourcesOk ?? '?'} из ${ctx.sourcesTotal}`);
        }
        setSourceSearchMeta(metaParts.join(' · '));
        setProbeAllEnabled(ctx.results.length > 0);
        renderSourceSearchResults(ctx);
    } catch (error) {
        if (ctx !== sourceSearchCtx || seq !== ctx.seq) return;
        setSourceSearchMeta('Поиск по источникам');
        setProbeAllEnabled(false);
        const node = sourceSearchListNode();
        if (node) {
            node.innerHTML = `<div class="empty-state">Не удалось выполнить поиск: ${escapeHtml(error.message)}
                <button type="button" class="small secondary" data-tip="Повторить поиск в источниках" onclick="retrySourceSearch()">Повторить</button></div>`;
        }
    }
}

function retrySourceSearch() {
    if (sourceSearchCtx) loadSourceSearch(sourceSearchCtx);
}

function renderSourceSearchResults(ctx) {
    const list = sourceSearchListNode();
    if (!list) return;
    if (!ctx.results.length) {
        list.innerHTML = '<div class="empty-state">Ничего не нашлось — попробуйте посмотреть отсечённые потоки ниже</div>';
        return;
    }
    list.innerHTML = ctx.results.map((item, index) => sourceCandidateRow(item, index, ctx)).join('');
}

function sourceCandidateRow(item, index, ctx) {
    const url = String(item.url || '');
    const known = SOURCE_KNOWN_BADGES[item.alreadyKnown] || { label: item.alreadyKnown || 'Неизвестный', cls: '' };
    const reasonText = item.alreadyKnown === 'rejected'
        ? streamReasonLabel(item.reason, item.reasonLabel)
        : '';
    const probe = state.probeResults[url];
    const probeLine = probe
        ? `<div class="probe-line ${probe.ok ? 'ok' : 'bad'}" data-url="${escapeAttr(url)}">${probe.ok ? 'Работает' : 'Не отвечает'} · ${escapeHtml(String(probe.status))} · ${probe.ms} мс${probe.contentType ? ' · ' + escapeHtml(probe.contentType) : ''}</div>`
        : `<div class="probe-line" data-url="${escapeAttr(url)}"></div>`;
    const metaParts = [];
    if (item.source) metaParts.push(`Источник: ${item.source}`);
    if (item.groupName && item.groupName !== ctx.name) metaParts.push(String(item.groupName));
    const isAdded = ctx.addedUrls.has(url) || draftHasStream(url);
    let addAction;
    if (item.blocked) {
        addAction = `<span class="tip-host" data-tip="Провайдер блокирует этот адрес — добавить в плейлист нельзя"><button type="button" class="small secondary" disabled>+ В плейлист</button></span>`;
    } else if (item.alreadyKnown === 'playlist') {
        addAction = '<span class="chip ok" data-tip="Этот поток уже в плейлисте">✓ Уже в плейлисте</span>';
    } else if (isAdded) {
        addAction = '<button type="button" class="small secondary" disabled data-tip="Этот поток уже добавлен в черновик">✓ В черновике</button>';
    } else {
        addAction = `<button type="button" class="small primary" data-tip="Добавить этот поток в черновик плейлиста" onclick="addSourceCandidate(this, ${index})">+ В плейлист</button>`;
    }
    return `<div class="source-candidate${isAdded ? ' is-added' : ''}" data-url="${escapeAttr(url)}">
        <div class="source-candidate-main">
            <div class="source-candidate-line">
                <span class="source-candidate-name" title="${escapeAttr(item.name || url)}">${escapeHtml(item.name || url)}</span>
                <span class="chip ${known.cls}">${escapeHtml(known.label)}</span>
                ${item.blocked ? '<span class="badge warn" data-tip="Провайдер блокирует этот адрес">Заблокирован провайдером</span>' : ''}
                ${reasonText ? `<span class="pill muted-pill" data-tip="Причина, почему поток был отсечён">${escapeHtml(reasonText)}</span>` : ''}
            </div>
            ${metaParts.length ? `<div class="muted small source-candidate-meta">${escapeHtml(metaParts.join(' · '))}</div>` : ''}
            <code class="stream-url source-candidate-url" title="${escapeAttr(url)}">${escapeHtml(url)}</code>
            ${probeLine}
        </div>
        <div class="source-candidate-actions">
            <button type="button" class="small secondary" data-tip="Проверить, отвечает ли поток" onclick="probeSourceCandidate(this, ${index})">Проверить</button>
            ${addAction}
        </div>
    </div>`;
}

async function probeSourceCandidate(button, index) {
    const ctx = sourceSearchCtx;
    const item = ctx?.results[index];
    if (!item?.url) return;
    if (button) {
        button.disabled = true;
        button.textContent = 'Проверяю…';
    }
    await probeOne(item.url);
    if (button?.isConnected) {
        button.disabled = false;
        button.textContent = 'Проверить';
    }
}

async function probeAllSourceCandidates(button) {
    const ctx = sourceSearchCtx;
    if (!ctx || state.probeBusy) {
        if (state.probeBusy) toast('Проверка уже идёт…', 'info');
        return;
    }
    const urls = ctx.results.filter((item) => !item.blocked).slice(0, 60).map((item) => item.url).filter(Boolean);
    if (!urls.length) return;
    state.probeBusy = true;
    if (button) {
        button.disabled = true;
        button.textContent = 'Проверяю…';
    }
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
    } finally {
        state.probeBusy = false;
        if (button?.isConnected) {
            button.disabled = false;
            button.textContent = 'Проверить все';
        }
    }
}

function addSourceCandidate(button, index) {
    const ctx = sourceSearchCtx;
    const item = ctx?.results[index];
    if (!ctx || !item?.url || item.blocked || item.alreadyKnown === 'playlist') return;
    if (ctx.addedUrls.has(item.url) || draftHasStream(item.url)) return;
    if (item.alreadyKnown === 'new') {
        queueDraftAction('add-stream', {
            url: item.url,
            name: ctx.name,
            group: ctx.group || item.groupName || '',
            tvgId: ctx.tvgId || item.tvgId || '',
        });
        queueDraftAction('force-include', { urls: [item.url], name: ctx.name });
    } else {
        if (!sameChannelName(item.name, ctx.name)) {
            queueDraftAction('rename-stream', { url: item.url, name: ctx.name });
        }
        queueDraftAction('force-include', { urls: [item.url], name: ctx.name });
    }
    ctx.addedUrls.add(item.url);
    updateDraftBar();
    toast('Добавлено в черновик', 'ok');
    if (button?.isConnected) {
        button.disabled = true;
        button.textContent = '✓ В черновике';
        button.classList.remove('primary');
        button.classList.add('secondary');
        button.dataset.tip = 'Этот поток уже добавлен в черновик';
        button.closest('.source-candidate')?.classList.add('is-added');
    }
}

function showRejectedStreamsForChannel() {
    const ctx = sourceSearchCtx;
    const name = ctx?.name || '';
    closeModal(null);
    document.querySelector('.tabs button[data-tab="streams"]')?.click();
    state.streamStatusOverride = '';
    ['stream-host', 'stream-score'].forEach((id) => { $(id).value = ''; });
    ['stream-status', 'stream-reason', 'stream-alive', 'stream-source', 'stream-group',
        'stream-epg', 'stream-shift', 'stream-ext'].forEach((id) => { $(id).value = ''; });
    $('stream-search').value = name;
    $('stream-grouped').checked = true;
    $('stream-sort').value = 'name';
    saveStreamView();
    loadStreams();
}

// ── Поиск новых плейлистов (Источники) ───────────────────────────────────────
// Режим «По каналу» (по умолчанию) ищет плейлисты с каналом по названию;
// режим «По плейлисту» ищет сами плейлисты по имени/адресу (mode=playlist).
const PLAYLIST_SEARCH_MODE_STORAGE = 'iptv.playlistSearchMode';
const PLAYLIST_SEARCH_NOTES = {
    channel: 'Ищем по каталогу iptv-org, а если задан токен GITHUB_TOKEN — также по GitHub. Из найденного плейлиста потоки подтянутся после добавления источником и сборки.',
    playlist: 'Ищем сами плейлисты по имени и адресу в каталоге iptv-org и на GitHub. Найденный плейлист можно проверить и добавить источником — потоки подтянутся после сохранения и сборки.',
};
const PLAYLIST_SEARCH_PLACEHOLDERS = {
    channel: 'Название канала — например, Первый канал (пусто = все новые)',
    playlist: 'Имя или адрес плейлиста — например, ru_kino или githubusercontent… (пусто = все новые)',
};

function savedPlaylistSearchMode() {
    try { return localStorage.getItem(PLAYLIST_SEARCH_MODE_STORAGE) === 'playlist' ? 'playlist' : 'channel'; }
    catch (error) { return 'channel'; }
}

function paintPlaylistSearchMode() {
    const mode = state.playlistSearchMode === 'playlist' ? 'playlist' : 'channel';
    document.querySelectorAll('[data-playlist-search-mode]').forEach((button) => {
        const active = button.dataset.playlistSearchMode === mode;
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
        button.classList.toggle('active', active);
    });
    const input = $('playlist-search-q');
    if (input) {
        input.placeholder = PLAYLIST_SEARCH_PLACEHOLDERS[mode];
        input.setAttribute('aria-label', mode === 'playlist'
            ? 'Имя или адрес плейлиста для поиска новых плейлистов'
            : 'Название канала для поиска новых плейлистов');
        const host = input.closest('.tip-host');
        if (host) {
            host.dataset.tip = mode === 'playlist'
                ? 'Имя или адрес плейлиста для поиска, или пусто — все новые плейлисты'
                : 'Название канала для поиска, или пусто — все новые плейлисты';
        }
    }
    const button = $('playlist-search-btn');
    if (button) {
        button.textContent = mode === 'playlist' ? 'Найти плейлисты' : 'Найти новые плейлисты';
        button.dataset.tip = mode === 'playlist'
            ? 'Найти плейлисты по имени или адресу в каталоге iptv-org и на GitHub'
            : 'Найти новые плейлисты в каталоге iptv-org и, если задан токен, на GitHub';
    }
    const note = $('playlist-search-note');
    if (note) note.textContent = PLAYLIST_SEARCH_NOTES[mode];
}

function setPlaylistSearchMode(mode) {
    if (mode !== 'channel' && mode !== 'playlist') return;
    state.playlistSearchMode = mode;
    try { localStorage.setItem(PLAYLIST_SEARCH_MODE_STORAGE, mode); } catch (error) { /* ignore */ }
    paintPlaylistSearchMode();
    playlistSearchCtx.mode = mode;
    if (playlistSearchCtx.results.length) renderPlaylistResults();
}

let playlistSearchCtx = {
    results: [],
    seq: 0,
    q: '',
    tvgId: '',
    mode: 'channel',
};

function draftPlaylistType(url) {
    if (!url) return '';
    for (const item of state.draft) {
        if ((item.type === 'candidate-add' || item.type === 'source-add')
            && (item.payload || {}).url === url) return item.type;
    }
    return '';
}

function sourceListValue(source) {
    return typeof source === 'string' ? source : String(source?.url || source?.name || source?.path || '');
}

function playlistUrlAlreadyConnected(url) {
    const sources = (Array.isArray(state.sourcesList) && state.sourcesList.length)
        ? state.sourcesList
        : (state.overview?.sources || []);
    return sources.some((source) => sourceListValue(source) === url);
}

function addPlaylistUrlToDraft(type, url) {
    const existingType = draftPlaylistType(url);
    if (existingType) {
        toast(`Этот плейлист уже добавлен в черновик как ${existingType === 'candidate-add' ? 'кандидат' : 'источник'}`, 'info');
        return false;
    }
    if (playlistUrlAlreadyConnected(url)) {
        toast('Этот плейлист уже подключён как источник', 'info');
        return false;
    }
    queueDraftAction(type, { url });
    updateDraftBar();
    toast(type === 'candidate-add' ? 'Добавлено в черновик: новый кандидат' : 'Добавлено в черновик: новый источник', 'ok');
    paintPlaylistDraftMarks();
    return true;
}

function addManualPlaylistToDraft(type) {
    const input = $('playlist-add-url');
    const url = String(input?.value || '').trim();
    let valid = Boolean(url) && !/\s/.test(url);
    if (valid) {
        try {
            const parsed = new URL(url);
            valid = (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname);
        } catch (error) {
            valid = false;
        }
    }
    if (!valid) {
        toast('Нужен прямой адрес плейлиста: https://…/playlist.m3u8 (без пробелов)', 'error');
        input?.focus();
        return;
    }
    if (addPlaylistUrlToDraft(type, url) && input) input.value = '';
}

function addManualPlaylistCandidate() {
    addManualPlaylistToDraft('candidate-add');
}

function addManualPlaylistSource() {
    addManualPlaylistToDraft('source-add');
}

function paintPlaylistDraftMarks() {
    const box = $('playlist-search-results');
    if (!box || !playlistSearchCtx.results.length) return;
    renderPlaylistResults();
}

function resolvePlaylistTvgId(q) {
    if (!q) return '';
    const byName = (name, tvgId) => tvgId && sameChannelName(name, q) ? tvgId : '';
    for (const channel of state.channels || []) {
        const found = byName(channel.name, channel.tvgId || '');
        if (found) return found;
    }
    for (const group of state.streamGroups || []) {
        const found = byName(group.name, group.tvgId || '');
        if (found) return found;
    }
    return '';
}

function playlistStatsText(item, q) {
    if (item.total === null || item.total === undefined) return '';
    const parts = [`Всего потоков: ${item.total}`];
    const isPlaylistMode = playlistSearchCtx.mode === 'playlist';
    if (!isPlaylistMode && String(q || '').trim() && item.matched !== null && item.matched !== undefined) {
        parts.push(`по вашему каналу: ${item.matched}`);
    }
    if (item.fresh !== null && item.fresh !== undefined) parts.push(`новых: ${item.fresh}`);
    if (item.relevant !== null && item.relevant !== undefined) parts.push(`релевантных: ${item.relevant}`);
    return parts.join(' · ');
}

function playlistAliveText(item) {
    const alive = item.aliveSample;
    if (!alive || alive.tested === null || alive.tested === undefined) return '';
    return `живых в выборке: ${alive.alive ?? 0}/${alive.tested}`;
}

function playlistSourceBadge(source) {
    if (source === 'github-search') {
        return '<span class="chip blue" data-tip="Найден поиском по GitHub">GitHub</span>';
    }
    if (source === 'iptv-org') {
        return '<span class="chip" data-tip="Из каталога iptv-org">iptv-org</span>';
    }
    return source ? `<span class="chip">${escapeHtml(source)}</span>` : '';
}

function playlistRow(item, index) {
    const url = String(item.url || '');
    const name = String(item.name || url);
    const draftType = draftPlaylistType(url);
    const isAdded = Boolean(draftType);
    const addDisabled = isAdded || item.alreadyCandidate ? ' disabled' : '';
    let draftMark = '';
    if (draftType === 'candidate-add') {
        draftMark = '<span class="chip ok" data-tip="Этот плейлист уже добавлен в черновик как новый кандидат">✓ В черновике (кандидат)</span>';
    } else if (draftType === 'source-add') {
        draftMark = '<span class="chip ok" data-tip="Этот плейлист уже добавлен в черновик как новый источник">✓ В черновике (источник)</span>';
    }
    const alreadyBadge = item.alreadyCandidate && !isAdded
        ? '<span class="chip warn" data-tip="Этот плейлист уже в кандидатах watchdog">Уже кандидат</span>'
        : '';
    const stats = playlistStatsText(item, playlistSearchCtx.q);
    const aliveText = playlistAliveText(item);
    const samples = Array.isArray(item.sampleNames)
        ? item.sampleNames.filter(Boolean).join(', ')
        : '';
    return `<div class="source-candidate playlist-row${isAdded ? ' is-added' : ''}" data-url="${escapeAttr(url)}">
        <div class="source-candidate-main">
            <div class="source-candidate-line">
                <span class="source-candidate-name playlist-name" title="${escapeAttr(name)}">${escapeHtml(name)}</span>
                ${playlistSourceBadge(item.source)}
                ${alreadyBadge}
                ${draftMark}
            </div>
            <code class="stream-url playlist-url" title="${escapeAttr(url)}">${escapeHtml(url)}</code>
            ${stats ? `<div class="muted small playlist-stats">${escapeHtml(stats)}</div>` : ''}
            ${aliveText ? `<div class="muted small playlist-stats">${escapeHtml(aliveText)}</div>` : ''}
            ${samples ? `<div class="muted small playlist-samples">${escapeHtml(samples)}</div>` : ''}
        </div>
        <div class="source-candidate-actions playlist-actions">
            <button type="button" class="small secondary" data-tip="Скачать плейлист и посчитать потоки и живые адреса в выборке" onclick="checkPlaylist(this, ${index})">Проверить</button>
            <button type="button" class="small secondary" data-tip="В кандидаты: watchdog проверит плейлист и добавит источником через ~3 дня, если пройдёт проверку" onclick="addPlaylistCandidate(this, ${index})"${addDisabled}>+ Кандидат</button>
            <button type="button" class="small primary" data-tip="Сразу в источники: после сохранения и публикации потоки плейлиста появятся в сборке" onclick="addPlaylistSource(this, ${index})"${addDisabled}>+ Источник</button>
        </div>
    </div>`;
}

function renderPlaylistResults() {
    const box = $('playlist-search-results');
    if (!box) return;
    if (!playlistSearchCtx.results.length) {
        const q = ($('playlist-search-q')?.value || '').trim();
        const isPlaylistMode = (playlistSearchCtx.mode || state.playlistSearchMode) === 'playlist';
        box.innerHTML = q && isPlaylistMode
            ? '<div class="empty-state">Ничего не нашлось по этому запросу — попробуйте другой запрос или пустой поиск (все новые плейлисты)</div>'
            : q
                ? '<div class="empty-state">Ни в одном новом плейлисте этот канал не нашёлся — попробуйте пустой запрос (все новые плейлисты)</div>'
                : '<div class="empty-state">Ничего не нашлось — попробуйте другой запрос или пустой поиск</div>';
        return;
    }
    box.innerHTML = playlistSearchCtx.results.map((item, index) => playlistRow(item, index)).join('');
}

async function runPlaylistSearch(options = {}) {
    const input = $('playlist-search-q');
    if (options.q !== undefined && input) input.value = options.q;
    const q = options.q !== undefined
        ? String(options.q || '')
        : (input?.value || '');
    const mode = (options.mode === 'playlist' || options.mode === 'channel')
        ? options.mode
        : (state.playlistSearchMode === 'playlist' ? 'playlist' : 'channel');
    if (mode !== state.playlistSearchMode) setPlaylistSearchMode(mode);
    const tvgId = mode === 'playlist'
        ? ''
        : (options.tvgId !== undefined
            ? String(options.tvgId || '')
            : resolvePlaylistTvgId(q.trim()));
    const ctx = playlistSearchCtx;
    const seq = (ctx.seq += 1);
    ctx.q = q;
    ctx.tvgId = tvgId;
    ctx.mode = mode;
    const button = $('playlist-search-btn');
    if (button) button.disabled = true;
    const box = $('playlist-search-results');
    if (box) {
        box.innerHTML = '<div class="empty-state loading"><span class="spinner" aria-hidden="true"></span>Ищу плейлисты…</div>';
    }
    try {
        const path = mode === 'playlist'
            ? `/api/playlist-search?q=${encodeURIComponent(q)}&mode=playlist`
            : `/api/playlist-search?${new URLSearchParams({ q, tvgId: tvgId || '' }).toString()}`;
        const result = await api(path);
        if (seq !== ctx.seq) return;
        ctx.results = Array.isArray(result.results) ? result.results : [];
        if (result.tvgId) ctx.tvgId = String(result.tvgId);
        if (result.note) {
            const note = $('playlist-search-note');
            if (note) note.textContent = result.note;
        }
        renderPlaylistResults();
    } catch (error) {
        if (seq !== ctx.seq) return;
        ctx.results = [];
        if (box) {
            box.innerHTML = `<div class="empty-state">Не удалось найти плейлисты: ${escapeHtml(error.message)}
                <button type="button" class="small secondary" data-tip="Повторить поиск плейлистов" onclick="runPlaylistSearch()">Повторить</button></div>`;
        }
    } finally {
        if (button && seq === playlistSearchCtx.seq) button.disabled = false;
    }
}

async function checkPlaylist(button, index) {
    const item = playlistSearchCtx.results[index];
    if (!item?.url) return;
    const isPlaylistMode = (playlistSearchCtx.mode || state.playlistSearchMode) === 'playlist';
    const q = isPlaylistMode ? '' : ($('playlist-search-q')?.value || '');
    let tvgId = isPlaylistMode ? '' : resolvePlaylistTvgId(q.trim());
    if (!isPlaylistMode && !tvgId && playlistSearchCtx.tvgId
        && draftNameKey(q) === draftNameKey(playlistSearchCtx.q)) {
        tvgId = playlistSearchCtx.tvgId;
    }
    if (button) {
        button.disabled = true;
        button.textContent = 'Проверяю…';
    }
    try {
        const params = new URLSearchParams({ url: item.url, q, tvgId: tvgId || '' });
        const result = await api(`/api/playlist-check?${params.toString()}`);
        ['total', 'fresh', 'relevant', 'matched', 'aliveSample', 'sampleNames'].forEach((key) => {
            if (key in result) item[key] = result[key];
        });
        if (result.alreadyCandidate !== undefined) item.alreadyCandidate = result.alreadyCandidate;
        if (!isPlaylistMode) {
            playlistSearchCtx.q = q;
            playlistSearchCtx.tvgId = tvgId || playlistSearchCtx.tvgId;
        }
        renderPlaylistResults();
    } catch (error) {
        toast(error.message, 'error');
        if (button?.isConnected) {
            button.disabled = false;
            button.textContent = 'Проверить';
        }
    }
}

function addPlaylistToDraft(type, index) {
    const item = playlistSearchCtx.results[index];
    if (!item?.url || item.alreadyCandidate || draftPlaylistType(item.url)) return;
    addPlaylistUrlToDraft(type, item.url);
}

function addPlaylistCandidate(button, index) {
    addPlaylistToDraft('candidate-add', index);
}

function addPlaylistSource(button, index) {
    addPlaylistToDraft('source-add', index);
}

function showPlaylistSearchForChannel() {
    const ctx = sourceSearchCtx;
    const name = ctx?.name || '';
    const tvgId = ctx?.tvgId || '';
    closeModal(null);
    document.querySelector('.tabs button[data-tab="sources"]')?.click();
    setPlaylistSearchMode('channel');
    const input = $('playlist-search-q');
    if (input) input.value = name;
    document.querySelector('.playlist-card')?.scrollIntoView({ block: 'start' });
    runPlaylistSearch({ q: name, tvgId, mode: 'channel' });
}

async function refresh(force = false, keepDraft = false, announce = false) {
    const button = $('btn-refresh');
    const original = button?.textContent;
    if (announce && button) {
        button.disabled = true;
        button.textContent = 'Обновляю…';
    }
    try {
        if (!keepDraft && state.draft.length) {
            if (!await confirmAction('Есть несохранённый черновик. Отменить его и обновить?', true)) {
                if (announce) toast('Обновление отменено — черновик не тронут', 'info');
                return;
            }
            state.draft = [];
            updateDraftBar();
        }
        let overviewOk = false;
        try {
            state.overview = await api(`/api/overview${force ? '?force=1' : ''}`);
            renderOverview();
            overviewOk = true;
        } catch (error) {
            toast(`Обзор: ${error.message}`, 'error');
        }
        await Promise.all([loadChannels(true, force)]);
        if (announce && streamsVisible()) await loadStreams(true);
        if (announce && overviewOk) {
            const time = new Date().toLocaleTimeString('ru-RU');
            toast(`Обновлено в ${time} · ${state.overview.channels} каналов · ${state.overview.streams} потоков`, 'ok');
        }
    } finally {
        if (announce && button) {
            button.disabled = false;
            button.textContent = original;
        }
    }
}

async function waitForRebuild(before) {
    // Ждём, пока GitHub пересоберёт плейлист, и сами обновляем панель.
    if (state.rebuildTimer) clearTimeout(state.rebuildTimer);
    const gen = (state.rebuildGen = (state.rebuildGen || 0) + 1);
    if (!before) return;
    state.rebuilding = true;
    const started = Date.now();
    const limit = 20 * 60 * 1000;
    const bar = $('pending-bar');
    const text = $('pending-text');
    const button = $('pending-build');
    bar.classList.remove('hidden');
    button.classList.add('hidden');
    const tick = async () => {
        try {
            const overview = await api('/api/overview?force=1');
            if (gen !== state.rebuildGen) return;
            if (overview.published && overview.published !== before) {
                state.rebuilding = false;
                button.classList.remove('hidden');
                await refresh(true, true);
                if (streamsVisible()) loadStreams(true);
                toast('Плейлист обновлён на GitHub', 'ok');
                return;
            }
        } catch (error) { /* повторим */ }
        if (gen !== state.rebuildGen) return;
        if (Date.now() - started > limit) {
            state.rebuilding = false;
            button.classList.remove('hidden');
            text.textContent = 'Пересборка на GitHub ещё не видна — нажмите «Обновить» позже';
            return;
        }
        text.textContent = `Ожидаю пересборку на GitHub… ${Math.round((Date.now() - started) / 60000)} мин`;
        state.rebuildTimer = setTimeout(tick, 20000);
    };
    text.textContent = 'Ожидаю пересборку на GitHub…';
    state.rebuildTimer = setTimeout(tick, 20000);
}

function paintPublished() {
    const o = state.overview;
    const el = $('published');
    if (!o || !el) return;
    const match = String(o.published || '').match(/Generated (\S+) — (\d+) channels \/ (\d+) streams/);
    if (!match) {
        el.innerHTML = `${escapeHtml(o.published)}<br><span class="status-counts">${o.channels} кан. · ${o.streams} потов.</span>`;
        return;
    }
    const when = new Date(match[1]);
    const local = when.toLocaleString('ru-RU', {
        day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
    });
    const mins = Math.max(0, Math.floor((Date.now() - when.getTime()) / 60000));
    const rel = mins < 60
        ? 'только что'
        : mins < 1440
            ? `${Math.floor(mins / 60)} ч назад`
            : `${Math.floor(mins / 1440)} дн назад`;
    const channels = Number(match[2]).toLocaleString('ru-RU');
    const streams = Number(match[3]).toLocaleString('ru-RU');
    el.innerHTML = `${local} · ${rel}<br><span class="status-counts">${channels} кан. · ${streams} потов.</span>`;
}

function sourceStatsLine(source) {
    const stats = state.overview?.sourceStats?.[source];
    if (!stats || (stats.channels == null && stats.streams == null)) return 'статистика неизвестна';
    const parts = [];
    if (stats.streams != null) {
        parts.push(`${stats.streams.toLocaleString('ru-RU')} ${plural(stats.streams, ['поток', 'потока', 'потоков'])}`);
    }
    if (stats.channels != null) {
        parts.push(`${stats.channels.toLocaleString('ru-RU')} ${plural(stats.channels, ['канал', 'канала', 'каналов'])}`);
    }
    if (stats.updated) {
        const when = new Date(stats.updated);
        const mins = Math.max(0, Math.floor((Date.now() - when.getTime()) / 60000));
        const rel = mins < 60
            ? 'только что'
            : mins < 1440
                ? `${Math.floor(mins / 60)} ч назад`
                : `${Math.floor(mins / 1440)} дн назад`;
        const local = Number.isNaN(when.getTime()) ? '' : when.toLocaleString('ru-RU', {
            day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
        });
        parts.push(`обновлено ${rel}${local ? ` (${local})` : ''}`);
    } else {
        parts.push('обновление неизвестно');
    }
    return parts.join(' · ');
}

function renderSources(sourcesArg) {
    if (Array.isArray(sourcesArg)) state.sourcesList = sourcesArg.slice();
    const list = $('source-list');
    if (!list) return;
    const sources = Array.isArray(state.sourcesList) ? state.sourcesList : (state.overview?.sources || []);
    const disabled = new Set(state.overview?.disabledSources || []);
    const needle = draftNameKey($('source-filter-input')?.value || '');
    let filtered = needle
        ? sources.filter((source) => {
            const haystack = typeof source === 'string'
                ? source
                : `${source?.name || ''} ${sourceListValue(source)}`;
            return draftNameKey(haystack).includes(needle);
        })
        : sources.slice();
    const sortValue = $('source-sort-select')?.value || 'file';
    if (sortValue !== 'file') {
        const statsOf = (value) => state.overview?.sourceStats?.[value] || {};
        const num = (value) => {
            const number = Number(value);
            return Number.isFinite(number) ? number : null;
        };
        const keys = {
            'updated-desc': (s) => -Date.parse(statsOf(s).updated || '') || Infinity,
            'updated-asc': (s) => Date.parse(statsOf(s).updated || '') || Infinity,
            'streams-desc': (s) => -(num(statsOf(s).streams) ?? -1),
            'streams-asc': (s) => num(statsOf(s).streams) ?? Infinity,
            'channels-desc': (s) => -(num(statsOf(s).channels) ?? -1),
            'channels-asc': (s) => num(statsOf(s).channels) ?? Infinity,
            'name-asc': (s) => (typeof s === 'string' ? s : sourceListValue(s)),
        };
        const keyFn = keys[sortValue];
        if (keyFn) {
            filtered = filtered
                .map((source, index) => ({source, index}))
                .sort((a, b) => {
                    const ka = keyFn(sourceListValue(a.source));
                    const kb = keyFn(sourceListValue(b.source));
                    const cmp = typeof ka === 'string' ? ka.localeCompare(kb) : ka - kb;
                    return (Number.isFinite(cmp) && cmp !== 0 ? cmp : 0) || a.index - b.index;
                })
                .map((item) => item.source);
        }
    }
    if (!filtered.length) {
        list.innerHTML = needle ? '<li class="muted">Ничего не нашлось по фильтру</li>' : '';
        return;
    }
    list.innerHTML = filtered.map((source) => {
        const value = sourceListValue(source);
        const label = typeof source === 'string' ? source : (source?.name || value);
        const isDisabled = disabled.has(value);
        return `<li>
            <span class="source-main">
                <span class="source-name">${escapeHtml(label)}</span>
                <span class="source-stats">${escapeHtml(sourceStatsLine(value))}</span>
            </span>
            <button class="small ${isDisabled ? 'primary' : 'danger-ghost'}"
                onclick="toggleSource('${jsArg(value)}', ${isDisabled})">
                ${isDisabled ? 'Включить' : 'Отключить'}
            </button>
        </li>`;
    }).join('');
}

function renderOverview() {
    const o = state.overview;
    paintPublished();
    const badge = $('git-badge');
    badge.textContent = o.git.dirty ? 'есть неопубликованные изменения' : 'всё опубликовано';
    badge.className = `badge ${o.git.dirty ? 'warn' : 'ok'}`;

    const pending = o.pendingBuild;
    const pendingBar = $('pending-bar');
    if (pendingBar && !state.rebuilding) {
        pendingBar.classList.toggle('hidden', !pending);
        if (pending) {
            const when = pending.time
                ? new Date(pending.time).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
                : '';
            $('pending-text').textContent =
                `Сохранено, но не опубликовано: ${pending.count ?? pending.actions.length} правок${when ? ` (${when})` : ''} — плейлист их ещё не видит`;
        }
    }

    const filter = $('group-filter');
    const current = filter.value;
    filter.innerHTML = '<option value="">Все категории</option>' +
        o.categories.filter((c) => c !== '').map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
    filter.value = current;

    const exportCategory = $('export-category');
    const exportCurrent = exportCategory.value;
    exportCategory.innerHTML = '<option value="">Все категории</option>' +
        o.categories.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
    exportCategory.value = exportCurrent;

    const bulkCategory = $('bulk-category');
    const bulkCurrent = bulkCategory.value;
    bulkCategory.innerHTML = '<option value="" disabled hidden>Категория…</option>' +
        '<option value="__new__">✎ Новая категория…</option>' +
        o.categories.filter((c) => c !== '').map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
    bulkCategory.value = bulkCurrent;

    $('blocked-list').innerHTML = blockedPatterns().map((p) =>
        `<li><code>${escapeHtml(p)}</code>
            <button class="small danger-ghost" data-tip="Снять блокировку с этого источника" aria-label="Снять блокировку с этого источника" onclick="unblockUrl('${jsArg(p)}')">${ICON_X}</button>
        </li>`).join('') || '<li class="muted">Пусто</li>';

    renderSources(Array.isArray(o.sources) ? o.sources : []);

    $('category-list').innerHTML = o.categories.map((category, index) => {
        const count = o.categoryCounts?.[category];
        return `
        <li class="category-row" data-category="${escapeAttr(category)}">
            <span class="drag-handle" draggable="true" data-tip="Зажмите и перетащите, чтобы изменить порядок категории">${ICON_GRIP}</span>
            <span class="category-index">${index + 1}</span>
            <span class="category-name">${escapeHtml(category)}</span>
            ${count !== undefined ? `<span class="chip" data-tip="Каналов в плейлисте">${count} ${plural(count, ['канал', 'канала', 'каналов'])}</span>` : ''}
            <span class="row-actions">
                <button class="small secondary" data-tip="Новое имя категории" onclick="renameCategory('${jsArg(category)}')">Переименовать</button>
            </span>
        </li>`;
    }).join('');
    selectCategory(state.selectedCategory && o.categoryDetails?.[state.selectedCategory]
        ? state.selectedCategory
        : (o.categories[0] || ''));

    $('journal-list').innerHTML = o.journal.map((entry) => `
        <li><span class="muted">${entry.time.replace('T', ' ').slice(0, 16)}</span>
        <strong>${escapeHtml(entry.action)}</strong>
        <span class="muted">${escapeHtml(JSON.stringify(entry.payload).slice(0, 120))}</span></li>`).join('')
        || '<li class="muted">Пока пусто</li>';

    $('backup-list').innerHTML = o.backups.map((backup) => `
        <li><span>${escapeHtml(backup.name)}</span>
        <span class="muted">${escapeHtml(backup.time)}</span>
        <button class="small secondary" onclick="restoreBackup('${jsArg(backup.name)}')">Восстановить</button></li>`).join('')
        || '<li class="muted">Пока пусто</li>';

    const counts = o.counts;
    $('channel-count').textContent =
        `в чёрном списке ${counts.excluded} · слияний ${counts.merges} · потоков-первыми ${counts.preferred} · блокировок ${counts.blocked}`;
    $('show-blacklist').textContent = 'Чёрный список';
    renderSettings(o);
}

const SETTINGS_DRAFT_KEY = 'iptv.settingsDraft';

function persistSettingsDraft() {
    try {
        if (state.settingsDraft) {
            localStorage.setItem(SETTINGS_DRAFT_KEY, JSON.stringify(state.settingsDraft));
        } else {
            localStorage.removeItem(SETTINGS_DRAFT_KEY);
        }
    } catch { /* localStorage недоступен — черновик настроек просто не сохранится */ }
}

function loadSettingsDraft() {
    try {
        const raw = localStorage.getItem(SETTINGS_DRAFT_KEY);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (!parsed || !Array.isArray(parsed.schedule) || !Array.isArray(parsed.epgExtras)
            || typeof parsed.logoOverrides !== 'object' || parsed.logoOverrides === null) {
            return null;
        }
        return {
            schedule: parsed.schedule,
            epgExtras: parsed.epgExtras,
            logoOverrides: parsed.logoOverrides,
        };
    } catch {
        return null;
    }
}

function renderSettings(o) {
    const panel = o.panelSettings || {};
    // Не затираем несохранённые правки секций настроек при каждом refresh.
    if (!state.settingsDraft) {
        state.settingsDraft = loadSettingsDraft() || {
            schedule: [...(panel.schedule || [])],
            epgExtras: [...(panel.extraEpgUrls || [])],
            logoOverrides: { ...(panel.logoOverrides || {}) },
        };
    }
    $('refresh-hours').value = panel.refreshHours ?? 3;
    $('epg-main').value = panel.epgUrl || '';
    $('epg-in-header').checked = Boolean(panel.includeEpgInHeader);
    $('epg-offset').value = panel.epgOffsetMinutes ?? 0;
    $('epg-use-names').checked = panel.epgUseForNames !== false;
    $('logo-enabled').checked = panel.logoEnabled !== false;
    $('logo-preview').checked = panel.logoPreview !== false;
    document.querySelectorAll('input[name="logo-source"]').forEach((radio) => {
        radio.checked = radio.value === (panel.logoSource || 'auto');
    });
    paintSchedule();
    paintEpgExtras();
    paintLogoOverrides();
}

function paintLogoOverrides() {
    persistSettingsDraft();
    $('logo-override-list').innerHTML = Object.entries(state.settingsDraft.logoOverrides).map(([name, url]) => `
        <div class="edit-row"><span><strong>${escapeHtml(name)}</strong> → <span class="url" title="${escapeAttr(url)}">${escapeHtml(url)}</span></span>
        <button class="small danger-ghost" aria-label="Удалить логотип канала ${escapeAttr(name)}" onclick="removeLogoOverride('${jsArg(name)}')">Удалить</button></div>`).join('')
        || '<div class="muted settings-empty">Переопределений нет</div>';
}

function removeLogoOverride(name) {
    delete state.settingsDraft.logoOverrides[name];
    paintLogoOverrides();
}

function paintSchedule() {
    persistSettingsDraft();
    $('schedule-list').innerHTML = state.settingsDraft.schedule.map((time) => `
        <div class="edit-row time-chip"><span>${escapeHtml(time)} МСК</span>
        <button type="button" class="small danger-ghost time-chip-remove" aria-label="Удалить время ${escapeAttr(time)}" onclick="removeSchedule('${jsArg(time)}')">${ICON_X}</button></div>`).join('')
        || '<div class="muted settings-empty">Пока нет времён</div>';
}

function paintEpgExtras() {
    persistSettingsDraft();
    $('epg-extra-list').innerHTML = state.settingsDraft.epgExtras.map((url) => `
        <div class="edit-row"><span class="url" title="${escapeAttr(url)}">${escapeHtml(url)}</span>
        <button class="small danger-ghost" onclick="removeEpgExtra('${jsArg(url)}')">Удалить</button></div>`).join('')
        || '<div class="muted settings-empty">Дополнительных источников нет</div>';
}

function removeSchedule(time) {
    state.settingsDraft.schedule = state.settingsDraft.schedule.filter((item) => item !== time);
    paintSchedule();
}

function removeEpgExtra(url) {
    state.settingsDraft.epgExtras = state.settingsDraft.epgExtras.filter((item) => item !== url);
    paintEpgExtras();
}

function saveSchedule() {
    act('settings-update', {
        schedule: state.settingsDraft.schedule,
        refreshHours: Number($('refresh-hours').value) || 3,
    });
}

function saveEpg() {
    act('settings-update-epg', {
        epgUrl: $('epg-main').value.trim(),
        extraEpgUrls: state.settingsDraft.epgExtras,
        includeEpgInHeader: $('epg-in-header').checked,
        epgOffsetMinutes: Number($('epg-offset').value) || 0,
        epgUseForNames: $('epg-use-names').checked,
    });
}

function saveLogos() {
    const selected = document.querySelector('input[name="logo-source"]:checked');
    act('settings-update-logos', {
        logoSource: selected ? selected.value : 'auto',
        logoEnabled: $('logo-enabled').checked,
        logoPreview: $('logo-preview').checked,
        logoOverrides: state.settingsDraft.logoOverrides,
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
    return escapeHtml(value);
}

// Значение для вставки в JS-строку внутри HTML-атрибута (onclick="..."):
// сначала экранируем для JS, затем для HTML, иначе кавычка в имени канала
// ломает обработчик и позволяет внедрить код.
function jsArg(value) {
    return escapeHtml(String(value ?? '')
        .replace(/\\/g, '\\\\')
        .replace(/'/g, "\\'")
        .replace(/\r/g, '\\r')
        .replace(/\n/g, '\\n'));
}

async function loadChannels(reset = true, force = false) {
    const term = $('search').value.trim();
    const group = $('group-filter').value;
    const seq = (state.channelsSeq = (state.channelsSeq || 0) + 1);
    try {
        const result = await api(`/api/channels?q=${encodeURIComponent(term)}&group=${encodeURIComponent(group)}&limit=${CHANNELS_LIMIT}${force ? '&force=1' : ''}`);
        if (seq !== state.channelsSeq) return;
        state.channels = result.channels;
        if (reset) state.selected.clear();
        state.channelsTotal = result.total;
        renderChannels(result.total);
    } catch (error) {
        if (seq === state.channelsSeq) {
            destroyPlayersIn($('channel-list'));
            $('channel-list').innerHTML = `<div class="empty-state">Не удалось загрузить каналы: ${escapeHtml(error.message)}
                <button class="small secondary" onclick="loadChannels()">Повторить</button></div>`;
        }
        toast(`Каналы: ${error.message}`, 'error');
    }
}

// Inline-SVG иконки действий в одном стиле (Lucide): контур currentColor,
// без заливки, скруглённые концы. Точки меню/ручки — залитые кружки.
const ICON_ATTRS = 'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"';
const ICON_SEARCH = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>`;
const ICON_PLAY = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><polygon points="6 3 20 12 6 21 6 3"/></svg>`;
const ICON_UP = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><path d="m5 12 7-7 7 7"/><path d="M12 19V5"/></svg>`;
const ICON_CHECK = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><path d="M20 6 9 17l-5-5"/></svg>`;
const ICON_MENU = '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><circle cx="5" cy="12" r="1.6" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.6" fill="currentColor" stroke="none"/><circle cx="19" cy="12" r="1.6" fill="currentColor" stroke="none"/></svg>';
const ICON_GRIP = '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><circle cx="9" cy="5" r="1.6" fill="currentColor" stroke="none"/><circle cx="15" cy="5" r="1.6" fill="currentColor" stroke="none"/><circle cx="9" cy="12" r="1.6" fill="currentColor" stroke="none"/><circle cx="15" cy="12" r="1.6" fill="currentColor" stroke="none"/><circle cx="9" cy="19" r="1.6" fill="currentColor" stroke="none"/><circle cx="15" cy="19" r="1.6" fill="currentColor" stroke="none"/></svg>';
const ICON_COPY = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/></svg>`;
const ICON_GRID = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>`;
const ICON_LIST = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><path d="M8 6h13"/><path d="M8 12h13"/><path d="M8 18h13"/><path d="M3.5 6h.01"/><path d="M3.5 12h.01"/><path d="M3.5 18h.01"/></svg>`;
const ICON_X = `<svg viewBox="0 0 24 24" ${ICON_ATTRS}><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>`;
const CHEVRON = '<span class="chevron" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M6 3.5 10.5 8 6 12.5"/></svg></span>';

function iconButton(tip, icon, onclick, extra = '') {
    return `<button class="icon-btn" type="button" aria-label="${escapeAttr(tip)}" data-tip="${escapeAttr(tip)}" ${extra} onclick="${onclick}">${icon}</button>`;
}

function menuButton(items) {
    return `<div class="menu">
        ${iconButton('Ещё действия', ICON_MENU, 'toggleMenu(event, this)')}
        <div class="menu-list hidden" onclick="event.stopPropagation()">
            ${items.map(([label, onclick]) =>
                `<button type="button" onclick="${onclick}">${escapeHtml(label)}</button>`).join('')}
        </div>
    </div>`;
}

function toggleMenu(event, button) {
    event.preventDefault();
    event.stopPropagation();
    const list = button.nextElementSibling;
    const wasHidden = list.classList.contains('hidden');
    document.querySelectorAll('.menu-list').forEach((node) => node.classList.add('hidden'));
    if (wasHidden) list.classList.remove('hidden');
}

function channelStreamRow(url, channelName, streamIndex, vlcAvailable, softUrls = []) {
    const soft = softUrls.includes(url);
    return `<div class="stream-row${soft ? '' : ' included'}" draggable="true" data-url="${escapeAttr(url)}">
        <span class="drag-handle" data-tip="Перетащите строку, чтобы изменить порядок потока">${ICON_GRIP}</span>
        <label class="switch" data-tip="${soft ? 'Не в плейлисте' : 'В плейлисте'}">
            <input type="checkbox" class="stream-toggle" data-url="${escapeAttr(url)}" ${soft ? '' : 'checked'} onchange="toggleStreamInclude(this)"><span></span>
        </label>
        <div class="stream-body">
            <div class="url-line">
                <code class="stream-url" title="${escapeAttr(url)}">${escapeHtml(url)}</code>
                <div class="stream-actions">
                    ${iconButton('Скопировать URL', ICON_COPY, `copyUrl('${jsArg(url)}')`)}
                    ${vlcAvailable ? `<button class="icon-btn" type="button" data-tip="Открыть поток в VLC" onclick="openVlc('${jsArg(url)}')">${ICON_PLAY}</button>` : `<span class="tip-host" data-tip="VLC не найден"><button class="icon-btn" type="button" disabled onclick="openVlc('${jsArg(url)}')">${ICON_PLAY}</button></span>`}
                    ${iconButton('В начало списка', ICON_UP, 'moveStreamTop(this)')}
                    ${menuButton([
                        ['▶ Встроенный', `inlinePlay(this, '${jsArg(url)}')`],
                        ['Проверить', `probeOne('${jsArg(url)}')`],
                        ['Сделать первым', `act('prefer', {name: '${jsArg(channelName)}', index: ${streamIndex + 1}})`],
                    ])}
                </div>
            </div>
            <div class="probe-line" data-url="${escapeAttr(url)}"></div>
        </div>
    </div>`;
}

function plural(count, forms) {
    const mod100 = Math.abs(count) % 100;
    const mod10 = mod100 % 10;
    if (mod100 > 10 && mod100 < 20) return forms[2];
    if (mod10 === 1) return forms[0];
    if (mod10 >= 2 && mod10 <= 4) return forms[1];
    return forms[2];
}

function channelMenu(channel) {
    return menuButton([
        ['В чёрный список', `act('exclude', {name: '${jsArg(channel.name)}'})`],
        ['Вернуть в плейлист', `includeChannel('${jsArg(channel.name)}')`],
        ['Слить с каналом', `mergeChannel('${jsArg(channel.name)}')`],
        ['Переименовать', `renameChannel('${jsArg(channel.name)}')`],
        ['Сменить категорию', `setCategory('${jsArg(channel.name)}')`],
        ['Логотип…', `logoOverride('${jsArg(channel.name)}')`],
    ]);
}

async function logoOverride(name) {
    const logo = await promptAction(`URL логотипа для «${name}» (пусто — сбросить):`);
    if (logo === null) return;
    act('logo-override', { name, logo: logo.trim() });
}

function channelActions(channel, gid) {
    return `<span class="row-actions">
        ${manualChip(channel.marks || [])}
        ${iconButton('Найти потоки для этого канала', ICON_SEARCH, `openSourceSearch(event, '${jsArg(channel.name)}', '${jsArg(channel.tvgId || '')}', '${jsArg(channel.group || '')}')`)}
        ${iconButton('Переключить список/сетку', ICON_GRID, `toggleGroupView(event, this, '${gid}')`, 'data-view-toggle="1"')}
        ${iconButton('Проверить потоки (до 60)', ICON_CHECK, `probeGroup(event, '${gid}')`)}
        ${channelMenu(channel)}
    </span>`;
}

function channelMeta(channel) {
    const group = String(channel.group || '').trim();
    const groupItem = group
        ? `<span class="meta-item">${escapeHtml(group)}</span>`
        : '<span class="meta-item muted">Без категории</span>';
    return `<span class="group-meta">${groupItem}<span class="meta-item">${channel.count} ${plural(channel.count, ['поток', 'потока', 'потоков'])}</span></span>`;
}

// flatInfo — только для плоского режима («Все списком»): {position}
// с 1-based позицией канала в видимом списке. В группированном режиме null —
// ни номера, остаётся только drag за ручку.
function renderChannelGroup(channel, index, flatInfo = null) {
    const gid = `c${index}`;
    const vlcAvailable = Boolean(state.overview?.players?.vlc);
    state.groupRegistry.set(gid, {
        urls: channel.streams,
        meta: Object.fromEntries(channel.streams.map((url) => [url, {
            inPlaylist: true,
            softExcluded: (channel.softUrls || []).includes(url),
            epgId: channel.tvgId || '',
            epgName: channel.name,
        }])),
        render: () => groupFilterBar(state.onlyIncludedGroups?.has(channel.name))
            + channel.streams
            .map((url, streamIndex) => channelStreamRow(
                url, channel.name, streamIndex, vlcAvailable, channel.softUrls || []
            ))
            .join(''),
    });
    const checkbox = `<span class="tip-host" data-tip="Отметить канал для пакетного исключения"><input type="checkbox" class="channel-select" data-index="${index}" onclick="event.stopPropagation()" ${state.selected.has(channel.name) ? 'checked' : ''}></span>`;
    // Логотип из данных может быть file:// или чем-то небезопасным — пускаем только http(s) и data:image.
    const logoSrc = /^(https?:|data:image\/)/i.test(String(channel.logo || '')) ? channel.logo : '';
    const logo = state.overview?.panelSettings?.logoPreview !== false && logoSrc
        ? `<img class="channel-logo" src="${escapeAttr(logoSrc)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">`
        : '';
    // Номер позиции — слева, рядом с ручкой и до названия. Клик по номеру
    // открывает inline-редактирование (editChannelPosition); перенумеровка
    // после перемещений — renumberChannelPositions().
    const positionControl = flatInfo
        ? `<button type="button" class="channel-pos" data-tip="Нажмите, чтобы изменить позицию" aria-label="Изменить позицию канала" onclick="editChannelPosition(event, this)">${flatInfo.position}</button>`
        : '';
    return `<details class="channel-row channel-item${state.onlyIncludedGroups?.has(channel.name) ? ' only-included' : ''}" draggable="false" data-group-id="${gid}" data-channel-name="${escapeAttr(channel.name)}">
        <summary><span class="drag-handle channel-drag-handle" draggable="false" data-tip="Зажмите и перетащите, чтобы изменить порядок канала" aria-hidden="true" onclick="event.preventDefault();event.stopPropagation()">${ICON_GRIP}</span>${positionControl}${CHEVRON}${checkbox}<span class="channel-logo-slot">${logo}</span>
            <span class="tip-host name-host" data-tip="${escapeAttr(channel.name)}"><span class="channel-name">${escapeHtml(channel.name)}</span><button type="button" class="icon-btn channel-copy-btn" data-tip="Скопировать имя канала" aria-label="Скопировать имя канала" onclick="copyChannelName(event, this)">${ICON_COPY}</button></span>
            ${epgSpan(channel.tvgId, channel.name)}
            ${channelMeta(channel)}
            ${channelActions(channel, gid)}
        </summary>
        <div class="compare-slot"></div>
        <div class="group-body" data-lazy="1"></div>
    </details>`;
}

const CATEGORY_VIEW_STORAGE = 'iptv.collapsedCategories';

function collapsedCategorySet() {
    if (!state.collapsedCategories) {
        try {
            const saved = JSON.parse(localStorage.getItem(CATEGORY_VIEW_STORAGE) || '[]');
            state.collapsedCategories = new Set(Array.isArray(saved) ? saved : []);
        } catch (error) {
            state.collapsedCategories = new Set();
        }
    }
    return state.collapsedCategories;
}

function saveCollapsedCategories() {
    try {
        localStorage.setItem(CATEGORY_VIEW_STORAGE, JSON.stringify([...collapsedCategorySet()]));
    } catch (error) { /* ignore */ }
}

function toggleCategory(button) {
    const block = button.closest('.category-block');
    if (!block) return;
    const name = block.dataset.category || '';
    const collapsed = collapsedCategorySet();
    const isCollapsed = collapsed.has(name);
    if (isCollapsed) {
        collapsed.delete(name);
    } else {
        collapsed.add(name);
        // Свернуть открытое внутри и остановить плееры.
        block.querySelectorAll('details[open]').forEach((details) => {
            details.open = false;
            cleanupGroup(details);
        });
    }
    block.classList.toggle('collapsed', !isCollapsed);
    button.setAttribute('aria-expanded', isCollapsed ? 'true' : 'false');
    saveCollapsedCategories();
}

function destroyPlayersIn(root) {
    if (!root) return;
    root.querySelectorAll('details').forEach((details) => cleanupGroup(details));
    root.querySelectorAll('.inline-player').forEach((box) => {
        stopInlinePlayer(box);
        box.remove();
    });
    if (state.audioOwner && !state.audioOwner.isConnected) state.audioOwner = null;
}

function renderChannels(total) {
    const listEl = $('channel-list');
    destroyPlayersIn(listEl);
    resetRegistry('c');
    const flat = state.channelsView === 'flat';
    listEl.classList.toggle('channels-flat', flat);
    if (flat) {
        // Все каналы одним плоским списком — напрямую в #channel-list, без
        // обёрток категорий и заголовков, в порядке загруженных данных
        // (порядок опубликованного плейлиста). Мету категории по-прежнему
        // показывает channelMeta в каждой строке.
        listEl.innerHTML = state.channels
            .map((channel, index) => renderChannelGroup(channel, index, {
                position: index + 1,
            }))
            .join('') || '<div class="empty-state">Ничего не найдено</div>';
    } else {
        const byCategory = new Map();
        state.channels.forEach((channel, index) => {
            const key = channel.group || 'Без категории';
            if (!byCategory.has(key)) byCategory.set(key, []);
            byCategory.get(key).push([channel, index]);
        });
        const order = state.overview?.categories || [];
        const keys = [...byCategory.keys()].sort((a, b) => {
            const positionA = order.indexOf(a);
            const positionB = order.indexOf(b);
            return ((positionA < 0 ? 999 : positionA) - (positionB < 0 ? 999 : positionB))
                || a.localeCompare(b);
        });
        const searching = Boolean($('search')?.value.trim() || $('group-filter')?.value);
        const collapsed = collapsedCategorySet();
        listEl.innerHTML = keys.map((key) => {
            const isCollapsed = !searching && collapsed.has(key);
            return `
        <section class="category-block${isCollapsed ? ' collapsed' : ''}" data-category="${escapeAttr(key)}">
            <h3 class="category-head"><button type="button" class="category-toggle" aria-expanded="${!isCollapsed}" data-tip="Свернуть или развернуть категорию" onclick="toggleCategory(this)">${CHEVRON}<span class="category-name">${escapeHtml(key)}</span>
                <span class="chip">${byCategory.get(key).length}</span></button></h3>
            <div class="category-body">
            ${byCategory.get(key).map(([channel, index]) => renderChannelGroup(channel, index)).join('')}
            </div>
        </section>`;
        }).join('') || '<div class="empty-state">Ничего не найдено</div>';
    }
    fillLazyBodies('channel-list');
    decorateEpg(listEl);
    updateBulk();
    paintDraftMarks();
}

function updateBulk() {
    $('bulk-bar').classList.toggle('hidden', state.selected.size === 0);
    $('selected-count').textContent = `${state.selected.size} выбрано`;
    const selectAll = $('select-all');
    if (selectAll) {
        const selectedVisible = state.channels.filter((channel) => state.selected.has(channel.name)).length;
        selectAll.indeterminate = selectedVisible > 0 && selectedVisible < state.channels.length;
        selectAll.checked = state.channels.length > 0 && selectedVisible >= state.channels.length;
    }
    // Группы на «Всех потоках» делят тот же state.selected: синхронизируем
    // их чекбоксы и канальные контролы в общем bulk-bar вкладки потоков.
    document.querySelectorAll('#stream-list .group-channel-select').forEach((input) => {
        input.checked = state.selected.has(input.dataset.channelName);
    });
    updateStreamBulkBar();
}

// Общий bulk-bar вкладки «Все потоки»: URL-контролы видны только при выборе
// потоков (state.streamSelected), канальные — только при выборе групп
// каналов (state.selected, как на вкладке «Каналы»).
function updateStreamBulkBar() {
    const bar = $('stream-bulk');
    if (!bar) return;
    const hasChannels = state.selected.size > 0;
    const hasStreams = state.streamSelected.size > 0;
    bar.classList.toggle('hidden', !hasChannels && !hasStreams);
    bar.querySelectorAll('.stream-url-bulk').forEach((el) => {
        el.classList.toggle('hidden', !hasStreams);
    });
    const count = $('stream-channel-selected-count');
    if (count) {
        count.classList.toggle('hidden', !hasChannels);
        count.textContent = `${state.selected.size} каналов выбрано`;
    }
    const excludeBtn = $('stream-group-bulk-exclude');
    if (excludeBtn) {
        excludeBtn.classList.toggle('hidden', !hasChannels);
        excludeBtn.textContent = `Каналы в чёрный список (${state.selected.size})`;
    }
    const clearBtn = $('stream-group-bulk-clear');
    if (clearBtn) clearBtn.classList.toggle('hidden', !hasChannels);
}

function streamQuery(force = false) {
    const params = new URLSearchParams({
        q: $('stream-search').value.trim(),
        status: state.streamStatusOverride || $('stream-status').value,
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
    state.streamsFilterActive = Boolean(
        $('stream-search').value.trim()
        || $('stream-host').value.trim()
        || $('stream-score').value
        || ['stream-status', 'stream-reason', 'stream-alive', 'stream-source',
            'stream-group', 'stream-epg', 'stream-shift', 'stream-ext']
            .some((id) => $(id).value)
    );
    const seq = (state.streamsSeq = (state.streamsSeq || 0) + 1);
    try {
        const result = await api(`/api/streams?${streamQuery(force).toString()}`);
        if (seq !== state.streamsSeq) return;
        state.streamGroups = result.groups || [];
        state.streamItems = result.items || [];
        state.streamOrigin = result.origin;
        state.streamReasonLabels = result.reasonLabels || {};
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
        if (seq === state.streamsSeq) {
            destroyPlayersIn($('stream-list'));
            $('stream-list').innerHTML = `<div class="empty-state">Не удалось загрузить потоки: ${escapeHtml(error.message)}
                <button class="small secondary" onclick="loadStreams(true)">Повторить</button></div>`;
        }
        toast(`Все потоки: ${error.message}`, 'error');
    }
}

function visibleStreamUrls() {
    if ($('stream-grouped').checked) {
        return state.streamGroups.flatMap((group) => group.streams.map((stream) => stream.url));
    }
    return state.streamItems.map((stream) => stream.url);
}

function paintStreamFilterBadge() {
    const badge = $('stream-filter-count');
    if (!badge) return;
    let count = 0;
    ['stream-search', 'stream-host', 'stream-score'].forEach((id) => { if ($(id).value.trim()) count += 1; });
    ['stream-status', 'stream-reason', 'stream-alive', 'stream-source', 'stream-group',
        'stream-epg', 'stream-shift', 'stream-ext'].forEach((id) => { if ($(id).value) count += 1; });
    badge.textContent = String(count);
    badge.classList.toggle('hidden', count === 0);
}

function renderStreams() {
    destroyPlayersIn($('stream-list'));
    resetRegistry('s');
    state.streamNames = new Set(state.streamGroups.map((group) => group.name));
    const grouped = $('stream-grouped').checked;
    const rows = grouped
        ? state.streamGroups.map(renderStreamGroup).join('')
        : state.streamItems.map((stream) => renderStreamRow(stream)).join('');
    $('stream-list').innerHTML = rows || '<div class="empty-state">Ничего не найдено</div>';
    fillLazyBodies('stream-list');
    decorateEpg($('stream-list'));
    updateStreamBulkBar();
    $('stream-selected-count').textContent = `${state.streamSelected.size} выбрано`;
    const visible = visibleStreamUrls();
    const selectAll = $('stream-select-all');
    selectAll.checked = visible.length > 0 && visible.every((url) => state.streamSelected.has(url));
    selectAll.indeterminate = !selectAll.checked && visible.some((url) => state.streamSelected.has(url));
    paintStreamFilterBadge();
    paintDraftMarks();
}

function groupMeta(group) {
    const items = [`<span class="meta-item">${group.total} потоков</span>`];
    if (group.inPlaylist !== undefined) items.push(`<span class="meta-item">${group.inPlaylist} в плейлисте</span>`);
    if (group.alive !== undefined) items.push(`<span class="meta-item ok">${group.alive} живых</span>`);
    if (group.dead !== undefined) items.push(`<span class="meta-item bad">${group.dead} мёртвых</span>`);
    if (group.matched < group.total) items.push(`<span class="meta-item">${group.matched} совпало</span>`);
    return `<span class="group-meta">${items.join('')}</span>`;
}

function groupActions(groupName, marks = [], searchCtx = {}) {
    return `<span class="summary-actions">
        ${manualChip(marks)}
        ${iconButton('Найти потоки для этого канала', ICON_SEARCH, `openSourceSearch(event, '${jsArg(groupName)}', '${jsArg(searchCtx.tvgId || '')}', '${jsArg(searchCtx.category || '')}')`)}
        ${iconButton('Переключить список/сетку', ICON_GRID, 'toggleGroupView(event, this)', 'data-view-toggle="1"')}
        ${iconButton('Проверить потоки (до 60)', ICON_CHECK, 'probeGroup(event, this)')}
        ${menuButton([
            ['В чёрный список', `act('exclude', {name: '${jsArg(groupName)}'})`],
            ['Вернуть канал в плейлист', `includeChannel('${jsArg(groupName)}')`],
            ['Переименовать', `renameChannel('${jsArg(groupName)}')`],
            ['Сменить категорию', `setCategory('${jsArg(groupName)}')`],
            ['Логотип…', `logoOverride('${jsArg(groupName)}')`],
            ['Слить с каналом…', `mergeChannel('${jsArg(groupName)}')`],
            ['Добавить псевдоним…', `aliasChannel('${jsArg(groupName)}')`],
        ])}
    </span>`;
}

function toggleGroupView(event, button, gid) {
    event?.preventDefault();
    event?.stopPropagation();
    const group = gid
        ? document.querySelector(`[data-group-id="${gid}"]`)
        : button.closest('[data-group-id]');
    if (!group) return;
    const slot = group.querySelector('.compare-slot');
    const icon = button.querySelector('svg');
    if (group.classList.contains('grid-mode')) {
        closeCompare(slot);
        group.classList.remove('grid-mode');
        if (icon) icon.outerHTML = ICON_GRID;
        button.dataset.tip = 'Показать сетку плееров';
        saveGroupView('list');
    } else {
        group.classList.add('grid-mode');
        compareAll(null, gid || group.dataset.groupId);
        if (icon) icon.outerHTML = ICON_LIST;
        button.dataset.tip = 'Показать списком';
        saveGroupView('grid');
    }
}

function mostCommon(values) {
    const counts = new Map();
    values.filter(Boolean).forEach((value) => counts.set(value, (counts.get(value) || 0) + 1));
    return [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] || '';
}

function blacklistChip(blacklisted) {
    return blacklisted
        ? `<span class="tip-host blacklist-mark" data-tip="Канал находится в чёрном списке" role="img" aria-label="Канал находится в чёрном списке">${ICON_X}</span>`
        : '';
}

function renderStreamGroup(group, index) {
    const gid = `s${index}`;
    const groupEpg = mostCommon(group.streams.map((stream) => stream.epgId));
    state.groupRegistry.set(gid, {
        urls: group.streams.map((stream) => stream.url),
        meta: Object.fromEntries(group.streams.map((stream) => [stream.url, {
            inPlaylist: stream.inPlaylist,
            status: stream.status,
            statusLabel: stream.statusLabel,
            reason: stream.reason,
            reasonLabel: stream.reasonLabel,
            softExcluded: stream.softExcluded,
            excluded: stream.excluded,
            preferredRank: stream.preferredRank,
            localAlive: stream.localAlive,
            shift: stream.shift,
            ext: stream.ext,
            epgId: stream.epgId || groupEpg,
            epgName: group.name,
            customName: stream.customName,
        }])),
        render: () => groupFilterBar(state.onlyIncludedGroups?.has(group.name))
            + group.streams
            .map((stream) => renderStreamRow({ ...stream, epgId: stream.epgId || groupEpg }, group.name))
            .join(''),
    });
    const base = variantBase(group.name, state.streamNames || new Set());
    const merged = group.mergedFrom || [];
    const hint = merged.length
        ? `<span class="chip ok" data-tip="В этот канал слиты: ${escapeAttr(merged.join(', '))}">слито: ${escapeHtml(merged.join(', '))}</span>`
        : base
            ? `<button class="small warn" data-tip="Объединить с «${escapeAttr(base)}»" onclick="mergeInto('${jsArg(group.name)}', '${jsArg(base)}')">→ ${escapeHtml(base)}</button>`
            : '';
    const groupMarks = [...new Set(group.streams.flatMap((stream) => streamManualMarks(stream)))];
    const groupCategory = group.group || group.category || group.groupTitle
        || mostCommon(group.streams.map((stream) => stream.group || stream.category || stream.groupTitle));
    const categoryLabel = groupCategory
        ? `<span class="muted stream-group-category" data-tip="Категория канала">${escapeHtml(groupCategory)}</span>`
        : '';
    const checkbox = `<span class="tip-host" data-tip="Отметить канал для пакетного исключения"><input type="checkbox" class="channel-select group-channel-select" data-channel-name="${escapeAttr(group.name)}" onclick="event.stopPropagation()" ${state.selected.has(group.name) ? 'checked' : ''}></span>`;
    // Логотип: из группы, иначе из первого потока с логотипом, иначе из
    // загруженных каналов; пускаем только http(s) и data:image — как у канала.
    const groupLogoRaw = group.logo
        || group.streams.find((stream) => stream.logo || stream.tvgLogo)?.logo
        || group.streams.find((stream) => stream.tvgLogo)?.tvgLogo
        || state.channels.find((channel) => channel.name === group.name)?.logo
        || '';
    const logoSrc = /^(https?:|data:image\/)/i.test(String(groupLogoRaw || '')) ? groupLogoRaw : '';
    const logo = state.overview?.panelSettings?.logoPreview !== false && logoSrc
        ? `<img class="channel-logo" src="${escapeAttr(logoSrc)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">`
        : '';
    const head = `<span class="tip-host name-host" data-tip="${escapeAttr(group.name)}"><span class="group-name">${escapeHtml(group.name)}</span><button type="button" class="icon-btn channel-copy-btn" data-tip="Скопировать имя канала" aria-label="Скопировать имя канала" onclick="copyChannelName(event, this)">${ICON_COPY}</button></span>
        ${blacklistChip(group.blacklisted)}
        ${categoryLabel}
        ${epgSpan(groupEpg, group.name)}
        ${hint}
        ${groupMeta(group)}`;
    return `<details class="stream-group${state.onlyIncludedGroups?.has(group.name) ? ' only-included' : ''}" data-group-id="${gid}" data-group-name="${escapeAttr(group.name)}" data-channel-name="${escapeAttr(group.name)}">
        <summary>${CHEVRON}${checkbox}<span class="channel-logo-slot">${logo}</span>${head}${groupActions(group.name, groupMarks, {
            tvgId: groupEpg || mostCommon(group.streams.map((stream) => stream.tvgId)),
            category: groupCategory,
        })}</summary>
        <div class="compare-slot"></div>
        <div class="group-body" data-lazy="1"></div>
    </details>`;
}

function renderStreamRow(stream, fallbackName = '') {
    const probe = state.probeResults[stream.url];
    const vlcAvailable = Boolean(state.overview?.players?.vlc);
    // Rejected-only потоки (dead/excluded/blocked без плейлиста): пилюля причины
    // видна и по коду причины, и по статусу — иначе остаётся только точка статуса.
    const reasonText = streamReasonLabel(stream.reason, stream.reasonLabel)
        || stream.statusLabel
        || stream.status
        || '';
    const showReasonPill = !stream.inPlaylist
        && (Boolean(stream.reason) || ['dead', 'excluded', 'blocked'].includes(stream.status));
    const probeLine = probe
        ? `<div class="probe-line ${probe.ok ? 'ok' : 'bad'}">${probe.ok ? 'Работает' : 'Не отвечает'} · ${escapeHtml(String(probe.status))} · ${probe.ms} мс${probe.contentType ? ' · ' + escapeHtml(probe.contentType) : ''}</div>`
        : '';
    return `<div class="stream-row${stream.inPlaylist && !stream.softExcluded ? ' included' : ''}" draggable="true" data-url="${escapeAttr(stream.url)}">
        <span class="drag-handle" data-tip="Перетащите строку, чтобы изменить порядок потока">${ICON_GRIP}</span>
        <label class="switch" data-tip="${stream.inPlaylist && !stream.softExcluded ? 'В плейлисте' : 'Не в плейлисте'}">
            <input type="checkbox" class="stream-toggle" data-url="${escapeAttr(stream.url)}" ${stream.inPlaylist && !stream.softExcluded ? 'checked' : ''} onchange="toggleStreamInclude(this)"><span></span>
        </label>
        <span class="tip-host" data-tip="Отметить поток"><input type="checkbox" class="stream-select" data-url="${escapeAttr(stream.url)}" ${state.streamSelected.has(stream.url) ? 'checked' : ''}></span>
        <span class="status-dot s-${escapeAttr(stream.status)}" data-tip="${escapeAttr(stream.statusLabel)}"></span>
        <div class="stream-body">
            <div class="stream-line">
                ${stream.customName ? `<span class="pill warn-pill" data-tip="Своё имя этого потока">→ ${escapeHtml(stream.customName)}</span>` : ''}
                ${blacklistChip(stream.blacklisted)}
                ${showReasonPill ? `<span class="pill" data-tip="Причина, почему поток не в плейлисте">${escapeHtml(reasonText)}</span>` : ''}
                ${stream.epg ? '<span class="pill muted-pill">EPG</span>' : ''}
                ${stream.shift ? '<span class="pill warn-pill">сдвиг</span>' : ''}
                <span class="pill muted-pill">${escapeHtml(stream.ext)}</span>
                <span class="muted stream-meta">${escapeHtml(stream.host)}${stream.lastSeen ? ` · ${escapeHtml(stream.lastSeen.replace('T', ' ').slice(0, 16))}` : ''}</span>
                ${epgSpan(stream.epgId, fallbackName)}
            </div>
            <div class="url-line">
                <code class="stream-url" title="${escapeAttr(stream.url)}">${escapeHtml(stream.url)}</code>
                <div class="stream-actions">
                    ${manualChip(streamManualMarks(stream))}
                    ${iconButton('Скопировать URL', ICON_COPY, `copyUrl('${jsArg(stream.url)}')`)}
                    ${vlcAvailable ? `<button class="icon-btn" type="button" data-tip="Открыть поток в VLC" onclick="openVlc('${jsArg(stream.url)}')">${ICON_PLAY}</button>` : `<span class="tip-host" data-tip="VLC не найден"><button class="icon-btn" type="button" disabled onclick="openVlc('${jsArg(stream.url)}')">${ICON_PLAY}</button></span>`}
                    ${iconButton('В начало списка', ICON_UP, 'moveStreamTop(this)')}
                    ${menuButton([
                        ['▶ Встроенный', `inlinePlay(this, '${jsArg(stream.url)}')`],
                        ['Проверить', `probeOne('${jsArg(stream.url)}')`],
                        ['Переименовать поток…', `renameStream('${jsArg(stream.url)}', '${jsArg(stream.customName || stream.name)}')`],
                        ['Перенести в другой канал…', `moveStream('${jsArg(stream.url)}', '${jsArg(stream.customName || '')}', ${stream.inPlaylist ? 'true' : 'false'})`],
                        ...(stream.inPlaylist ? [] : [['Вернуть в плейлист', `streamAct('force-include', {urls: ['${jsArg(stream.url)}'], name: '${jsArg(stream.name)}'})`]]),
                        ['Сделать первым', `streamAct('prefer', {url: '${jsArg(stream.url)}', name: '${jsArg(stream.name)}'})`],
                        ...(stream.excluded ? [] : [['В чёрный список', `streamAct('exclude-url', {urls: ['${jsArg(stream.url)}']})`]]),
                        ['Блок источника', `blockHost('${jsArg(stream.url)}')`],
                    ])}
                </div>
            </div>
            ${probeLine}
        </div>
    </div>`;
}

function fillLazyBodies(listId) {
    $(listId).querySelectorAll('details[open] .group-body[data-lazy="1"]').forEach(fillLazyBody);
}

function resetRegistry(prefix) {
    // У каналов и потоков общий реестр групп: чистим только свою половину,
    // иначе раскрытые каналы теряют данные после отрисовки потоков.
    if (!state.groupRegistry) {
        state.groupRegistry = new Map();
        return;
    }
    for (const key of [...state.groupRegistry.keys()]) {
        if (key.startsWith(prefix)) state.groupRegistry.delete(key);
    }
}

function fillLazyBody(body) {
    if (body.dataset.rendered === '1') return;
    const gid = body.closest('[data-group-id]')?.dataset.groupId;
    const entry = gid && state.groupRegistry.get(gid);
    if (!entry) return;
    body.innerHTML = entry.render();
    body.dataset.rendered = '1';
    decorateEpg(body);
}

function toggleStreamInclude(checkbox) {
    // «Включено» = поток входит в плейлист. Вкл. возвращает его, выкл. скрывает.
    act(checkbox.checked ? 'force-include' : 'soft-exclude-url', {
        urls: [checkbox.dataset.url],
    });
    checkbox.closest('.switch')?.setAttribute(
        'data-tip', checkbox.checked ? 'Будет добавлен в плейлист' : 'Будет скрыт из плейлиста'
    );
}

function groupFilterBar(checked = false) {
    return `<div class="group-filterbar"><label class="inline-field" data-tip="Показывать только потоки этого канала, входящие в плейлист"><input type="checkbox" class="group-included-toggle" onchange="toggleGroupIncluded(this)"${checked ? ' checked' : ''}> только включённые</label></div>`;
}

function toggleGroupIncluded(input) {
    const group = input.closest('details');
    if (!group) return;
    const key = group.querySelector('.group-name, .channel-name')?.textContent.trim() || '';
    if (!state.onlyIncludedGroups) state.onlyIncludedGroups = new Set();
    if (input.checked) state.onlyIncludedGroups.add(key);
    else state.onlyIncludedGroups.delete(key);
    group.classList.toggle('only-included', input.checked);
    group.querySelectorAll('.group-included-toggle').forEach((cb) => { cb.checked = input.checked; });
}

function bindStreamDrag() {
    document.addEventListener('dragstart', (event) => {
        const item = event.target.closest('.stream-row, .compare-cell');
        if (!item) return;
        // Тянем за строку целиком, но не за кнопки, ползунки, ссылки и видео.
        if (event.target.closest('button, input, a, select, label, video, .menu-list')) {
            event.preventDefault();
            return;
        }
        if (item.classList.contains('stream-row') && !item.closest('.stream-group, .channel-row')) {
            event.preventDefault();
            return;
        }
        state.dragRow = item;
        state.orderQueued = false;
        item.classList.add('dragging');
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', item.dataset.url || '');
    });
    document.addEventListener('dragover', (event) => {
        if (!state.dragRow) return;
        const container = state.dragRow.parentElement;
        const target = event.target.closest('.stream-row, .compare-cell');
        if (!target || target === state.dragRow || target.parentElement !== container) return;
        event.preventDefault();
        const rect = target.getBoundingClientRect();
        const after = (event.clientY - rect.top) > rect.height / 2;
        // Считаем итоговый порядок целиком и переставляем только при реальном изменении:
        // так элемент не «прыгает» и его можно утащить в самое начало.
        const current = [...container.children]
            .filter((child) => child.dataset && child.dataset.url);
        const order = current.filter((child) => child !== state.dragRow);
        const targetIndex = order.indexOf(target);
        if (targetIndex < 0) return;
        order.splice(targetIndex + (after ? 1 : 0), 0, state.dragRow);
        if (order.every((child, index) => child === current[index])) return;
        // Двигаем только перетаскиваемый элемент: массовая перестановка
        // узлов во время drag может оборвать само перетаскивание.
        const position = order.indexOf(state.dragRow);
        container.insertBefore(state.dragRow, order[position + 1] || null);
        const hint = state.dragRow.closest('.compare-slot')?.querySelector('.order-hint');
        if (hint) hint.classList.remove('hidden');
    });
    document.addEventListener('drop', (event) => {
        event.preventDefault();
        queueRowOrder();
    });
    document.addEventListener('dragend', () => queueRowOrder());
}

function queueRowOrder() {
    const item = state.dragRow;
    if (!item || state.orderQueued) return;
    state.orderQueued = true;
    state.dragRow = null;
    item.classList.remove('dragging');
    const urls = [...item.parentElement.children]
        .filter((child) => child.dataset && child.dataset.url)
        .map((child) => child.dataset.url);
    renumberCompareCells(item.parentElement);
    if (urls.length > 1) {
        streamAct('reorder-streams', { urls });
    }
}

function visibleChannelNames() {
    const list = $('channel-list');
    if (!list) return [];
    // Flat-режим: все строки #channel-list в DOM-порядке, независимо от rect —
    // content-visibility может давать 0 rect строкам вне экрана, и терять их
    // при сборе порядка нельзя. Группированный режим — прежнее исключение
    // строк из свёрнутых категорий (и строк без rect).
    const flat = state.channelsView === 'flat';
    return [...list.querySelectorAll('.channel-item[data-channel-name]')]
        .filter((el) => flat || (!el.closest('.category-block.collapsed') && el.getClientRects().length))
        .map((el) => el.dataset.channelName)
        .filter(Boolean);
}

// Строки каналов #channel-list в DOM-порядке (в flat — прямые дети списка).
function flatChannelItems() {
    const list = $('channel-list');
    if (!list) return [];
    return [...list.querySelectorAll('.channel-item[data-channel-name]')];
}

// Перенумеровать .channel-pos видимых строк плоского списка (1-based).
// В grouped-режиме элементов нет — no-op. Строку, которая прямо сейчас
// редактируется (внутри .channel-pos живёт инпут), не трогаем.
function renumberChannelPositions() {
    if (state.channelsView !== 'flat') return;
    flatChannelItems().forEach((item, index) => {
        const pos = item.querySelector('.channel-pos');
        if (pos && !pos.querySelector('input')) pos.textContent = String(index + 1);
    });
}

// Общая отправка порядка для drag и inline-редактирования номера:
// имена — актуальный видимый порядок (visibleChannelNames). Коалесценция
// channel-order: действие несёт абсолютное полное состояние порядка, поэтому
// перед добавлением нового выкидываем из черновика все прежние channel-order
// (channel-order-reset не трогаем). Тост — только когда действие добавлено
// впервые; повторные перемещения просто обновляют черновик без спама тостами.
function submitChannelOrder(names) {
    if (!Array.isArray(names) || names.length < 2) return false;
    const hadChannelOrder = state.draft.some((item) => item.type === 'channel-order');
    state.draft = state.draft.filter((item) => item.type !== 'channel-order');
    queueDraftAction('channel-order', { names });
    updateDraftBar();
    if (!hadChannelOrder) toast('Порядок каналов добавлен в черновик', 'info');
    return true;
}

function queueChannelOrder() {
    const item = state.dragChannel;
    if (!item || state.channelOrderQueued) return;
    state.channelOrderQueued = true;
    state.dragChannel = null;
    state.dragChannelArmed = null;
    item.classList.remove('dragging');
    item.draggable = false;
    renumberChannelPositions();
    const names = visibleChannelNames();
    if (names.length < 2) return;
    // Только для drag: порядок не изменился относительно снимка dragstart —
    // ничего в черновик не класть (прежнее поведение).
    if (state.dragChannelOrder?.length
        && names.join('\u0001') === state.dragChannelOrder.join('\u0001')) return;
    submitChannelOrder(names);
}

// Inline-редактирование номера позиции в плоском режиме: клик по
// .channel-pos заменяет номер на <input> прямо в строке. Коммит — Enter
// или blur, отмена — Escape. Валидное и отличное от текущего значение
// переставляет DOM-узел строки на новую позицию и отправляет новый порядок.
function editChannelPosition(event, button) {
    event?.preventDefault();
    event?.stopPropagation();
    if (!button || button.querySelector('input') || state.channelsView !== 'flat') return;
    const item = button.closest('.channel-item');
    if (!item) return;
    const current = flatChannelItems().indexOf(item) + 1;
    if (current < 1) return;
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'channel-pos-input';
    input.setAttribute('inputmode', 'numeric');
    input.setAttribute('aria-label', 'Номер позиции канала');
    input.value = String(current);
    // Защита от двойного коммита (Enter → blur): флаг + проверка, что
    // инпут ещё в DOM.
    let done = false;
    const close = (commit) => {
        if (done) return;
        done = true;
        if (!input.isConnected) return;
        if (!commit) {
            button.textContent = String(current);
            return;
        }
        const total = flatChannelItems().length;
        const raw = input.value.trim();
        const target = /^[+-]?\d+$/.test(raw) ? Number.parseInt(raw, 10) : NaN;
        if (!Number.isInteger(target) || target < 1 || target > total) {
            button.textContent = String(current);
            toast(`Позиция должна быть от 1 до ${total}`, 'error');
            return;
        }
        if (target === current) {
            button.textContent = String(current);
            return;
        }
        const rest = flatChannelItems().filter((el) => el !== item);
        const ref = rest[target - 1] || null;
        button.textContent = String(current);
        item.parentNode?.insertBefore(item, ref);
        renumberChannelPositions();
        submitChannelOrder(visibleChannelNames());
    };
    // Ввод в инпуте не должен тогглить details строки.
    input.addEventListener('click', (clickEvent) => {
        clickEvent.stopPropagation();
    });
    input.addEventListener('mousedown', (mouseEvent) => {
        mouseEvent.stopPropagation();
    });
    input.addEventListener('keydown', (keyEvent) => {
        if (keyEvent.key === 'Enter') {
            keyEvent.preventDefault();
            keyEvent.stopPropagation();
            close(true);
        } else if (keyEvent.key === 'Escape') {
            keyEvent.preventDefault();
            keyEvent.stopPropagation();
            close(false);
        } else {
            keyEvent.stopPropagation();
        }
    });
    input.addEventListener('blur', () => close(true));
    button.replaceChildren(input);
    input.focus();
    input.select();
}

function bindChannelDrag() {
    const list = $('channel-list');
    if (!list) return;
    // Drag только за ручку: pointerdown на ручке включает draggable на строке
    // канала. Кнопки, чекбокс и видео внутри строки drag сами не стартуют
    // (у строки draggable="false", пока ручку не нажали).
    list.addEventListener('pointerdown', (event) => {
        const handle = event.target.closest('.channel-drag-handle');
        if (!handle) return;
        const item = handle.closest('.channel-item');
        if (!item) return;
        item.draggable = true;
        state.dragChannelArmed = item;
    });
    // Клик по ручке без перетаскивания: снять «вооружённый» draggable.
    // Если drag уже начался (движение мыши → dragstart), pointerup его не трогает.
    const disarmChannelDrag = () => {
        const armed = state.dragChannelArmed;
        if (armed && !state.dragChannel) {
            armed.draggable = false;
            state.dragChannelArmed = null;
        }
    };
    document.addEventListener('pointerup', disarmChannelDrag);
    document.addEventListener('pointercancel', disarmChannelDrag);
    // Клик по ручке не должен сворачивать/разворачивать summary канала.
    list.addEventListener('click', (event) => {
        if (!event.target.closest('.channel-drag-handle')) return;
        event.preventDefault();
        event.stopPropagation();
    }, true);
    // Alt+клик по названию канала копирует имя (как кнопка у названия),
    // не раскрывая строку; обычный клик — прежнее поведение summary.
    // Кнопку копирования не перехватываем: у неё собственный обработчик.
    list.addEventListener('click', (event) => {
        if (!event.altKey) return;
        if (event.target.closest('.channel-copy-btn')) return;
        const nameEl = event.target.closest('.channel-name, .name-host');
        if (!nameEl) return;
        const item = nameEl.closest('.channel-item');
        if (!item) return;
        event.preventDefault();
        event.stopPropagation();
        copyChannelNameText(
            item.dataset.channelName || '',
            item.querySelector('.channel-copy-btn'),
        );
    }, true);
    document.addEventListener('dragstart', (event) => {
        const item = event.target;
        if (!item?.classList?.contains('channel-item')) return;
        if (state.dragChannelArmed !== item) {
            event.preventDefault();
            return;
        }
        state.dragChannel = item;
        state.channelOrderQueued = false;
        state.dragChannelOrder = visibleChannelNames();
        item.classList.add('dragging');
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', item.dataset.channelName || '');
    });
    document.addEventListener('dragover', (event) => {
        if (!state.dragChannel) return;
        const target = event.target.closest('.channel-item');
        const holder = $('channel-list');
        if (!target || target === state.dragChannel || !holder?.contains(target)) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
        const rect = target.getBoundingClientRect();
        const after = (event.clientY - rect.top) > rect.height / 2;
        // Flat-режим: все строки — прямые дети #channel-list, перетаскиваемая
        // строка движется среди всех соседей по общему списку.
        // Группированный режим между категориями — просто вставляем рядом с
        // целевым каналом: элемент (в т.ч. раскрытый, с играющим плеером)
        // лишь перемещается в DOM. Внутри тела категории — прежняя логика ниже.
        const flat = state.channelsView === 'flat';
        if (!flat && target.parentElement !== state.dragChannel.parentElement) {
            if (after) target.after(state.dragChannel);
            else target.before(state.dragChannel);
            return;
        }
        // Внутри одного контейнера — тем же приёмом, что у потоков:
        // считаем итоговый порядок целиком и двигаем только перетаскиваемую строку.
        const container = flat ? holder : state.dragChannel.parentElement;
        const current = [...container.children]
            .filter((child) => child.classList?.contains('channel-item'));
        const order = current.filter((child) => child !== state.dragChannel);
        const targetIndex = order.indexOf(target);
        if (targetIndex < 0) return;
        order.splice(targetIndex + (after ? 1 : 0), 0, state.dragChannel);
        if (order.every((child, index) => child === current[index])) return;
        const position = order.indexOf(state.dragChannel);
        container.insertBefore(state.dragChannel, order[position + 1] || null);
    });
    document.addEventListener('drop', (event) => {
        if (!state.dragChannel) return;
        event.preventDefault();
        queueChannelOrder();
    });
    document.addEventListener('dragend', () => queueChannelOrder());
}

function renumberCompareCells(container) {
    if (!container?.classList.contains('compare-grid')) return;
    [...container.querySelectorAll('.compare-cell')].forEach((cell, index) => {
        const pill = cell.querySelector('.compare-meta .pill');
        if (pill) pill.textContent = `#${index + 1}`;
    });
}

function saveCompareOrder(button) {
    const grid = button.closest('.compare-slot')?.querySelector('.compare-grid');
    if (!grid) return;
    const urls = [...grid.querySelectorAll('.compare-cell')].map((cell) => cell.dataset.url);
    if (urls.length > 1) streamAct('reorder-streams', { urls });
}

function moveStreamTop(button) {
    const item = button.closest('.stream-row, .compare-cell');
    const container = item?.parentElement;
    if (!item || !container || container.firstElementChild === item) return;
    const urls = [
        item.dataset.url,
        ...[...container.children]
            .filter((child) => child !== item && child.dataset && child.dataset.url)
            .map((child) => child.dataset.url),
    ];
    container.insertBefore(item, container.firstElementChild);
    renumberCompareCells(container);
    if (urls.length > 1) streamAct('reorder-streams', { urls });
}

function streamAct(type, payload) {
    act(type, payload);
    if (type === 'reorder-streams') {
        toast('Порядок потоков добавлен в черновик', 'info');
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
        const items = [...$(listId).querySelectorAll('details.channel-row, details.stream-group')];
        const expand = items.some((item) => !item.open);
        items.forEach((item) => { item.open = expand; });
        if (expand) {
            const blocks = $(listId).querySelectorAll('.category-block.collapsed');
            if (blocks.length) {
                const set = collapsedCategorySet();
                blocks.forEach((block) => {
                    set.delete(block.dataset.category || '');
                    block.classList.remove('collapsed');
                    block.querySelector('.category-toggle')?.setAttribute('aria-expanded', 'true');
                });
                saveCollapsedCategories();
            }
        }
        $(buttonId).textContent = expand ? 'Свернуть все' : 'Развернуть все';
    });
}

async function probeOne(url) {
    try {
        const result = await api('/api/probe', { method: 'POST', body: JSON.stringify({ url }) });
        state.probeResults[url] = result;
        updateProbeLine(url, result);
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

function hostOf(url) {
    try { return new URL(url).hostname; } catch { return ''; }
}

function proxied(url) {
    return `/api/proxy?url=${encodeURIComponent(url)}`;
}

function nativeVideoLike(url) {
    return /\.(mp4|m4v|webm|ogg|ogv|mov)(\?|$)/i.test(url);
}

function epgSpan(epgId, epgName) {
    if (!epgId && !epgName) return '';
    const attrs = [
        epgId ? `data-epg-id="${escapeAttr(epgId)}"` : '',
        epgName ? `data-epg-name="${escapeAttr(epgName)}"` : '',
    ].filter(Boolean).join(' ');
    return `<span class="epg-now" ${attrs}></span>`;
}

function paintEpgPill(node, info) {
    if (!info || node.querySelector('.pill')) return;    const pill = document.createElement('span');
    pill.className = `pill ${info.covering ? 'muted-pill' : 'warn-pill'}`;
    pill.textContent = `${info.covering ? '' : '⚠ '}${info.title} (${info.startLocal}–${info.stopLocal})`;
    pill.dataset.tip = info.covering
        ? 'Сейчас в эфире'
        : 'Передача не покрывает текущее время: возможен сдвиг или другой часовой пояс';
    node.appendChild(pill);
}

const epgInfoCache = new Map();
const EPG_INFO_TTL_MS = 5 * 60 * 1000;

function cachedEpgInfo(key) {
    const hit = epgInfoCache.get(key);
    if (!hit) return undefined;
    if (Date.now() - hit.at > EPG_INFO_TTL_MS) {
        epgInfoCache.delete(key);
        return undefined;
    }
    return hit.info;
}

// Догружает «сейчас в эфире» для отрисованных строк и помечает сдвиг времени.
async function decorateEpg(container) {
    if (!container) return;
    const nodes = [...container.querySelectorAll('.epg-now')]
        .filter((node) => !node.dataset.done
            && (node.dataset.epgId || node.dataset.epgName)
            && node.offsetParent !== null);
    if (!nodes.length) return;
    const missIds = [];
    const missNames = [];
    const seenIds = new Set();
    const seenNames = new Set();
    for (const node of nodes) {
        const id = node.dataset.epgId || '';
        const name = node.dataset.epgName || '';
        const byId = id ? cachedEpgInfo(`i:${id}`) : undefined;
        const byName = name ? cachedEpgInfo(`n:${name}`) : undefined;
        if (byId) {
            paintEpgPill(node, byId);
        } else if (byName !== undefined) {
            paintEpgPill(node, byName);
        }
        const covered = Boolean(byId) || byName !== undefined;
        if (!covered) {
            if (byId === undefined && id && !seenIds.has(id) && missIds.length < 300) {
                seenIds.add(id);
                missIds.push(id);
            }
            if (byName === undefined && name && !seenNames.has(name) && missNames.length < 300) {
                seenNames.add(name);
                missNames.push(name);
            }
        }
        if (covered || node.querySelector('.pill')) node.dataset.done = '1';
    }
    if (!missIds.length && !missNames.length) return;
    const requestedIds = new Set(missIds);
    const requestedNames = new Set(missNames);
    nodes.forEach((node) => {
        if ((node.dataset.epgId && requestedIds.has(node.dataset.epgId))
            || (node.dataset.epgName && requestedNames.has(node.dataset.epgName))) {
            node.dataset.done = '1';
        }
    });
    try {
        const params = new URLSearchParams();
        if (missIds.length) params.set('ids', missIds.join(','));
        if (missNames.length) params.set('names', JSON.stringify(missNames));
        const result = await api(`/api/epg-now?${params.toString()}`);
        const map = result.items || {};
        const byName = result.nameItems || {};
        const stamp = Date.now();
        missIds.forEach((id) => epgInfoCache.set(`i:${id}`, { at: stamp, info: map[id] || null }));
        missNames.forEach((name) => epgInfoCache.set(`n:${name}`, { at: stamp, info: byName[name] || null }));
        while (epgInfoCache.size > 5000) {
            epgInfoCache.delete(epgInfoCache.keys().next().value);
        }
        nodes.forEach((node) => {
            if (node.dataset.epgId && requestedIds.has(node.dataset.epgId)) {
                paintEpgPill(node, map[node.dataset.epgId]);
            }
            if (node.dataset.epgName && requestedNames.has(node.dataset.epgName)) {
                paintEpgPill(node, byName[node.dataset.epgName]);
            }
        });
    } catch (error) {
        // Не помечаем навсегда: следующий рендер попробует снова.
        nodes.forEach((node) => { delete node.dataset.done; });
    }
}

// Остановка одной серверной транскод-сессии (full-перекодирование HLS-потоков).
function stopTranscodeById(id) {
    if (!id) return;
    state.transcodeIds?.delete(id);
    fetch('/api/transcode-stop', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id}),
        keepalive: true,
    }).catch(() => {});
}

// Детект «звук идёт, видео нет»: MSE не декодирует кодек (например MPEG2),
// фатальных ошибок HLS при этом нет, а <video> уже «играет» с чёрным экраном.
// Следим, пока не появится первый кадр (videoWidth > 0), либо пока за
// окном наблюдения после старта воспроизведения кадров так и не будет:
// videoWidth === 0 при readyState >= 2, поток не на паузе, а currentTime растёт
// (или getVideoPlaybackQuality показывает presentedFrames === 0).
// Возвращает функцию отмены наблюдения; onStuck вызывается один раз.
function watchVideoFrames(video, onStuck, isStopped) {
    let timer = null;
    let fired = false;
    let playingSince = 0;
    let lastTime = null;
    let grew = false;
    const stop = () => {
        if (timer) {
            clearInterval(timer);
            timer = null;
        }
    };
    const tick = () => {
        if (fired || isStopped?.() || !video.isConnected) {
            stop();
            return;
        }
        if (video.videoWidth > 0) {
            stop();
            return;
        }
        if (lastTime !== null && video.currentTime > lastTime) grew = true;
        lastTime = video.currentTime;
        const quality = video.getVideoPlaybackQuality?.();
        const noFramesPresented = Boolean(quality && quality.presentedFrames === 0);
        const playingish = !video.paused && video.readyState >= 2 && (grew || noFramesPresented);
        if (!playingish) {
            // Буферизация/пауза окно не запускают: считаем только время,
            // когда поток фактически играет.
            if (video.paused || video.readyState < 2) playingSince = 0;
            return;
        }
        const now = performance.now();
        if (!playingSince) playingSince = now;
        // Тик каждые 1.5 с, окно ~10 с после первого «играет» — суммарно около 12 с.
        if (now - playingSince >= 10000) {
            fired = true;
            stop();
            onStuck?.();
        }
    };
    timer = setInterval(tick, 1500);
    return stop;
}

function stopFrameWatch(owner) {
    if (!owner?._frameWatchStop) return;
    const stop = owner._frameWatchStop;
    owner._frameWatchStop = null;
    stop();
}

function stopFullTranscode(owner) {
    stopFrameWatch(owner);
    if (!owner?._fullTranscodeId) return;
    const id = owner._fullTranscodeId;
    owner._fullTranscodeId = null;
    stopTranscodeById(id);
}

// Старт серверного перекодирования и HLS на его результате.
// mode "full" — видео libx264 + звук AAC (для кодеков, которые MSE не играет).
// Возвращает {id, hls} (hls может быть null при нативном HLS в Safari),
// либо null, если владелец уже остановлен, пока ждали ответа сервера.
async function startTranscodedHls(video, url, mode, { isStopped, onManifestParsed, onHlsError } = {}) {
    const result = await api('/api/transcode-start', {
        method: 'POST',
        body: JSON.stringify({url, mode}),
    });
    if (isStopped?.()) {
        stopTranscodeById(result.id);
        return null;
    }
    (state.transcodeIds ||= new Set()).add(result.id);
    if (window.Hls && window.Hls.isSupported()) {
        const hls = new window.Hls({enableWorker: false});
        hls.loadSource(result.url);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.MANIFEST_PARSED, () => onManifestParsed?.());
        hls.on(window.Hls.Events.ERROR, (_event, data) => {
            if (data.fatal) onHlsError?.(data);
        });
        return {id: result.id, hls};
    }
    if (video.canPlayType('application/vnd.apple.mpegurl')) {
        video.src = result.url;
        return {id: result.id, hls: null};
    }
    stopTranscodeById(result.id);
    throw new Error('Браузер не умеет HLS после перекодирования');
}

// Сырые TS/неизвестные потоки: mpegts.js через прокси, иначе пробуем нативно.
function startRawPlayer(video, url, { status, fail, attemptPlay }) {
    let player = null;
    let attempts = 0;
    let retry = null;
    let stopped = false;
    const fallback = () => {
        if (nativeVideoLike(url)) {
            status('прямое воспроизведение…');
            video.src = url;
            attemptPlay?.();
        } else {
            fail('браузер не умеет этот формат — откройте в VLC');
        }
    };
    let transcodeId = null;
    let transcodeHls = null;
    const stopTranscodeSession = () => {
        transcodeHls?.destroy();
        transcodeHls = null;
        if (!transcodeId) return;
        const id = transcodeId;
        transcodeId = null;
        state.transcodeIds?.delete(id);
        fetch('/api/transcode-stop', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({id}),
            keepalive: true,
        }).catch(() => {});
    };
    const tryTranscode = async () => {
        if (stopped) return;
        status('перекодирование звука на сервере…');
        try {
            const result = await api('/api/transcode-start', {
                method: 'POST',
                body: JSON.stringify({url}),
            });
            if (stopped) {
                fetch('/api/transcode-stop', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({id: result.id}),
                    keepalive: true,
                }).catch(() => {});
                return;
            }
            transcodeId = result.id;
            (state.transcodeIds ||= new Set()).add(result.id);
            if (window.Hls && window.Hls.isSupported()) {
                const hls = new window.Hls({enableWorker: false});
                transcodeHls = hls;
                hls.loadSource(result.url);
                hls.attachMedia(video);
                hls.on(window.Hls.Events.MANIFEST_PARSED, () => attemptPlay?.());
                hls.on(window.Hls.Events.ERROR, (_event, data) => {
                    if (data.fatal) fail('перекодирование не помогло — откройте в VLC');
                });
            } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
                video.src = result.url;
                attemptPlay?.();
            } else {
                fail('браузер не умеет этот формат — откройте в VLC');
            }
        } catch (error) {
            fallback();
        }
    };
    const create = () => {
        if (stopped) return;
        attempts += 1;
        status(attempts === 1 ? 'через mpegts (прокси)…' : `повтор ${attempts}…`);
        let current;
        try {
            current = window.mpegts.createPlayer(
                { type: 'mpegts', isLive: true, url: proxied(url) },
                { enableWorker: false, lazyLoad: false }
            );
            player = current;
            current.attachMediaElement(video);
        } catch (error) {
            if (current && player === current) player = null;
            clearTimeout(retry);
            if (attempts < 2) {
                retry = setTimeout(create, 2000);
            } else {
                tryTranscode();
            }
            return;
        }
        let handled = false;
        current.on(window.mpegts.Events.ERROR, () => {
            // mpegts шлёт несколько ERROR на один плеер: реагируем только один раз.
            if (handled || stopped) return;
            handled = true;
            current.destroy();
            if (player === current) player = null;
            clearTimeout(retry);
            if (attempts < 2) {
                retry = setTimeout(create, 2000);
            } else {
                tryTranscode();
            }
        });
        try {
            current.load();
        } catch (error) {
            current.destroy();
            if (player === current) player = null;
            clearTimeout(retry);
            if (attempts < 2) {
                retry = setTimeout(create, 2000);
            } else {
                tryTranscode();
            }
            return;
        }
        attemptPlay?.();
    };
    if (!window.mpegts || !window.mpegts.isSupported()) {
        tryTranscode();
    } else {
        create();
    }
    return {
        destroy() {
            stopped = true;
            clearTimeout(retry);
            stopTranscodeSession();
            player?.destroy();
            player = null;
        },
    };
}

function updateProbeLine(url, result) {
    document.querySelectorAll('.probe-line').forEach((node) => {
        if (node.dataset.url !== url) return;
        node.className = `probe-line ${result.ok ? 'ok' : 'bad'}`;
        node.textContent = `${result.ok ? 'Работает' : 'Не отвечает'} · ${result.status} · ${result.ms} мс`;
    });
}

async function probeGroup(event, button) {
    if (state.probeBusy) return toast('Проверка уже идёт…', 'info');
    const { entry } = groupEntry(event, button);
    const urls = (entry?.urls || []).slice(0, 60);
    if (!urls.length) return;
    state.probeBusy = true;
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
    } finally {
        state.probeBusy = false;
    }
}

function stopVideoElement(video) {
    if (!video) return;
    video.pause();
    video.removeAttribute('src');
    try { video.load(); } catch { /* элемент уже отсоединён */ }
}

function closeCompare(slot) {
    slot.dataset.open = '0';
    (slot._hls || []).forEach((hls) => { try { hls.destroy(); } catch { /* уже уничтожен */ } });
    slot._hls = [];
    slot.querySelectorAll('.compare-cell').forEach((cell) => {
        cell._stopped = true;
        clearTimeout(cell._timer);
        cell._timer = null;
        stopFullTranscode(cell);
        cell.querySelectorAll('.inline-player').forEach((box) => { stopInlinePlayer(box); });
        cell._mpegts?.destroy();
        cell._mpegts = null;
        cell._hls = null;
        releaseAudio(cell.querySelector('video'));
        stopVideoElement(cell.querySelector('video'));
    });
    slot._audioOwner = null;
    slot.innerHTML = '';
}

function stopInlinePlayer(box) {
    if (!box) return;
    box._stopped = true;
    stopFullTranscode(box);
    if (box.hls) {
        box.hls.destroy();
        box.hls = null;
    }
    if (box.mpegts) {
        box.mpegts.destroy();
        box.mpegts = null;
    }
    stopVideoElement(box.querySelector('video'));
}

function cleanupGroup(group) {
    const slot = group.querySelector('.compare-slot');
    if (slot && slot.dataset.open === '1') closeCompare(slot);
    group.querySelectorAll('.inline-player').forEach((box) => {
        stopInlinePlayer(box);
        box.remove();
    });
    group.classList.remove('grid-mode');
    const toggle = group.querySelector('[data-view-toggle]');
    if (toggle) {
        toggle.innerHTML = ICON_GRID;
        toggle.dataset.tip = 'Показать сетку плееров';
    }
}

function groupEntry(event, target) {
    event?.preventDefault();
    event?.stopPropagation();
    if (typeof target === 'string') {
        return {
            entry: state.groupRegistry.get(target),
            container: document.querySelector(`[data-group-id="${target}"]`),
        };
    }
    const container = target.closest('[data-group-id]');
    const gid = container?.dataset.groupId;
    return { entry: gid ? state.groupRegistry.get(gid) : null, container };
}

function compareAll(event, target) {
    const { entry, container } = groupEntry(event, target);
    const slot = container?.querySelector('.compare-slot');
    if (!slot || !entry?.urls?.length) return;
    // Сетка живёт внутри группы: раскрываем её, иначе ничего не видно.
    const details = container.closest('details');
    if (details) details.open = true;
    if (slot.dataset.open === '1') {
        closeCompare(slot);
        return;
    }
    renderCompare(slot, entry.urls, entry.meta || {});
}

function renderCompare(slot, urls, meta) {
    // Одновременно держим только одну сетку: десятки плееров из разных групп
    // забивают соединения провайдеров, и тогда не грузится ни один поток.
    document.querySelectorAll('.compare-slot[data-open="1"]').forEach((other) => {
        if (other === slot) return;
        const otherGroup = other.closest('details');
        if (otherGroup) cleanupGroup(otherGroup);
        else closeCompare(other);
    });
    slot.dataset.open = '1';
    slot._rebuild = () => renderCompare(slot, urls, meta);
    slot.innerHTML = `
        <div class="compare-head">
            <strong>Все потоки: ${urls.length}</strong>
            <span class="compare-stats"></span>
            <span class="order-hint muted hidden">Порядок изменён</span>
            <label class="inline-field" data-tip="Показывать только потоки этого канала, входящие в плейлист"><input type="checkbox" class="group-included-toggle" onchange="toggleGroupIncluded(this)"> только включённые</label>
            <button class="small secondary" data-tip="Сохранить текущий порядок плееров" onclick="saveCompareOrder(this)">Сохранить порядок</button>
            <span class="compare-head-actions">
                <button class="small secondary" type="button" data-tip="Выключить звук у всех плееров" onclick="muteAll(this.closest('.compare-slot'))">🔇 Всё без звука</button>
                <select class="compare-columns" data-tip="Сколько плееров в ряд">
                    <option value="1">1 колонка</option>
                    <option value="2">2 колонки</option>
                    <option value="3">3 колонки</option>
                    <option value="4" selected>4 колонки</option>
                </select>
                <button class="small secondary" type="button" data-tip="Перезапустить все плееры" onclick="restartCompare(this.closest('.compare-slot'))">Обновить все</button>
                <button class="small danger" type="button" data-tip="Остановить все плееры" onclick="closeCompare(this.closest('.compare-slot'))">Закрыть все</button>
            </span>
        </div>
        <div class="compare-grid columns-4">
            ${urls.map((url, index) => {
                const info = meta[url] || {};
                return `
                <div class="compare-cell${info.inPlaylist && !info.softExcluded ? ' included' : ''}" draggable="true" data-url="${escapeAttr(url)}" data-state="loading">
                    <div class="compare-meta">
                        <span class="pill">#${index + 1}</span>
                        ${info.inPlaylist ? '<span class="chip ok">в плейлисте</span>' : ''}
                        ${info.status && !info.inPlaylist ? `<span class="status s-${escapeAttr(info.status)}">${escapeHtml(info.statusLabel || info.status)}</span>` : ''}
                        ${!info.inPlaylist && (info.reasonLabel || info.reason) ? `<span class="pill muted-pill">${escapeHtml(streamReasonLabel(info.reason, info.reasonLabel))}</span>` : ''}
                        ${info.shift ? '<span class="pill warn-pill">сдвиг</span>' : ''}
                        ${info.ext ? `<span class="pill muted-pill">${escapeHtml(info.ext)}</span>` : ''}
                        ${info.customName ? `<span class="pill warn-pill" data-tip="Своё имя потока">→ ${escapeHtml(info.customName)}</span>` : ''}
                        ${manualChip(streamManualMarks(info))}
                        ${epgSpan(info.epgId, info.epgName)}
                        <span class="drag-handle">${ICON_GRIP}</span>
                    </div>
                    <video controls playsinline muted autoplay></video>
                    <div class="compare-status-line">
                        <span class="compare-status">загрузка…</span>
                        <span class="compare-res"></span>
                    </div>
                    <code class="stream-url" title="${escapeAttr(url)}">${escapeHtml(url)}</code>
                    <div class="stream-actions">
                        <label class="switch" data-tip="${info.inPlaylist && !info.softExcluded ? 'В плейлисте' : 'Не в плейлисте'}">
                            <input type="checkbox" class="stream-toggle" data-url="${escapeAttr(url)}" ${info.inPlaylist && !info.softExcluded ? 'checked' : ''} onchange="toggleStreamInclude(this)"><span></span>
                        </label>
                        <button class="small secondary sound-btn" type="button" data-tip="Включить или выключить звук у этого плеера" onclick="toggleCellSound(this)">🔇 Звук</button>
                        <button class="small secondary" type="button" data-tip="Перезапустить этот поток" onclick="retryCell(this)">Заново</button>
                        ${state.overview?.players?.vlc ? `<button class="small secondary" type="button" data-tip="Открыть в VLC" onclick="openVlc('${jsArg(url)}')">▶ VLC</button>` : `<span class="tip-host" data-tip="VLC не найден"><button class="small secondary" type="button" disabled onclick="openVlc('${jsArg(url)}')">▶ VLC</button></span>`}
                        ${iconButton('В начало списка', ICON_UP, 'moveStreamTop(this)')}
                        ${menuButton([
                            ['Проверить', `probeOne('${jsArg(url)}')`],
                            ['Переименовать поток…', `renameStream('${jsArg(url)}', '${jsArg(info.customName || '')}')`],
                            ['Перенести в другой канал…', `moveStream('${jsArg(url)}', '${jsArg(info.customName || '')}', ${info.inPlaylist ? 'true' : 'false'})`],
                            ...(info.inPlaylist ? [] : [['Вернуть в плейлист', `streamAct('force-include', {urls: ['${jsArg(url)}'], name: '${jsArg(info.epgName || '')}'})`]]),
                            ['Сделать первым', `streamAct('prefer', {url: '${jsArg(url)}'})`],
                            ...(info.excluded ? [] : [['В чёрный список', `streamAct('exclude-url', {urls: ['${jsArg(url)}']})`]]),
                            ['Блок источника', `blockHost('${jsArg(url)}')`],
                        ])}
                    </div>
                </div>`;
            }).join('')}
        </div>`;
    slot._hls = [];
    // Стартуем плееры по очереди, а не все разом: иначе провайдер не выдерживает
    // всплеск соединений, и сетка целиком уходит в ошибки/таймауты.
    [...slot.querySelectorAll('.compare-cell')].forEach((cell, index) => {
        const delay = Math.min(index * 250, 8000);
        if (!delay) {
            startComparePlayer(cell, slot);
        } else {
            setTimeout(() => {
                if (cell.isConnected && slot.dataset.open === '1' && !cell._stopped) startComparePlayer(cell, slot);
            }, delay);
        }
    });
    slot.querySelector('.compare-columns')?.addEventListener('change', (changeEvent) => {
        slot.querySelector('.compare-grid').className = `compare-grid columns-${changeEvent.target.value}`;
    });
    updateCompareStats(slot);
    if (slot.closest('details')?.classList.contains('only-included')) {
        slot.querySelectorAll('.group-included-toggle').forEach((cb) => { cb.checked = true; });
    }
    decorateEpg(slot);
    paintDraftMarks();
}

function startComparePlayer(cell, slot) {
    const url = cell.dataset.url || '';
    const video = cell.querySelector('video');
    const status = cell.querySelector('.compare-status');
    const resolution = cell.querySelector('.compare-res');
    const started = performance.now();
    let lastProgress = started;
    cell._stopped = false;
    cell.dataset.state = 'loading';
    let timer = null;
    const fail = (reason) => {
        clearTimeout(timer);
        clearTimeout(cell._timer);
        cell._timer = null;
        stopFrameWatch(cell);
        cell.dataset.state = 'error';
        status.textContent = reason;
        status.className = 'compare-status bad';
        updateCompareStats(slot);
    };
    const arm = (ms, action) => {
        clearTimeout(timer);
        timer = setTimeout(action, ms);
        cell._timer = timer;
    };
    video.addEventListener('playing', () => {
        if (cell._stopped) {
            video.pause();
            return;
        }
        clearTimeout(timer);
        lastProgress = performance.now();
        cell.dataset.state = 'playing';
        status.textContent = cell.dataset.proxy === '1' ? 'играет (прокси)' : 'играет';
        status.className = 'compare-status ok';
        const size = video.videoWidth ? `${video.videoWidth}×${video.videoHeight} · ` : '';
        resolution.textContent = `${size}${Math.round(performance.now() - started)} мс`;
        updateCompareStats(slot);
        // Звук — только у одного плеера на всю панель, последним заработавшим;
        // остальные потоки продолжают играть без звука.
        if (!slot._audioOwner || slot._audioOwner === video) {
            video.muted = false;
            video.play()?.then(() => {
                claimAudio(video, slot);
                syncSoundButtons(slot);
            }).catch(() => {
                video.muted = true;
            });
        }
    });
    video.addEventListener('error', () => fail('ошибка плеера'));
    const attemptPlay = () => {
        if (cell._stopped) return;
        video.muted = true;
        video.play()?.catch(() => {});
    };
    if (!/^https?:\/\//i.test(url)) {
        fail('ссылка не http(s) — откройте в VLC');
        return;
    }
    if (url.toLowerCase().includes('.m3u8') && window.Hls && window.Hls.isSupported()) {
        const destroyCurrentHls = () => {
            stopFrameWatch(cell);
            if (!cell._hls) return;
            const current = cell._hls;
            cell._hls = null;
            slot._hls = slot._hls.filter((item) => item !== current);
            try { current.destroy(); } catch { /* уже уничтожен */ }
        };
        // Звук идёт, видео нет (например MPEG2): один раз перезапускаемся
        // через серверное перекодирование видео, дальше детект игнорируем.
        const startFullTranscode = async () => {
            if (cell._stopped || !cell.isConnected || slot.dataset.open !== '1') return;
            if (cell._fullTranscodeTried) return;
            cell._fullTranscodeTried = true;
            stopFrameWatch(cell);
            destroyCurrentHls();
            clearTimeout(timer);
            clearTimeout(cell._timer);
            cell._timer = null;
            cell.dataset.state = 'loading';
            resolution.textContent = '';
            status.textContent = 'перекодирование видео на сервере…';
            status.className = 'compare-status';
            updateCompareStats(slot);
            try {
                const started = await startTranscodedHls(video, url, 'full', {
                    isStopped: () => cell._stopped || !cell.isConnected || slot.dataset.open !== '1',
                    onManifestParsed: () => {
                        lastProgress = performance.now();
                        attemptPlay();
                    },
                    onHlsError: () => fail('перекодирование не помогло — откройте в VLC'),
                });
                if (!started) return;
                cell._fullTranscodeId = started.id;
                if (started.hls) {
                    cell._hls = started.hls;
                    slot._hls.push(started.hls);
                } else {
                    attemptPlay();
                }
            } catch (error) {
                if (cell._stopped || !cell.isConnected || slot.dataset.open !== '1') return;
                fail('перекодирование не помогло — откройте в VLC');
            }
        };
        const startHls = (source, viaProxy) => {
            if (cell._stopped || !cell.isConnected || slot.dataset.open !== '1') return;
            const hls = new window.Hls({
                enableWorker: false,
                ...(viaProxy ? {
                    manifestLoadingTimeOut: 60000,
                    levelLoadingTimeOut: 60000,
                    fragLoadingTimeOut: 90000,
                } : {}),
            });
            hls.loadSource(source);
            hls.attachMedia(video);
            hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
                lastProgress = performance.now();
                attemptPlay();
            });
            hls.on(window.Hls.Events.LEVEL_LOADED, () => { lastProgress = performance.now(); });
            hls.on(window.Hls.Events.FRAG_LOADED, () => { lastProgress = performance.now(); });
            hls.on(window.Hls.Events.ERROR, (_event, data) => {
                if (!data.fatal) return;
                if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR && !viaProxy) {
                    switchToProxy();
                    return;
                }
                fail(`HLS: ${data.type}`);
            });
            cell._hls = hls;
            slot._hls.push(hls);
            stopFrameWatch(cell);
            if (!cell._fullTranscodeTried) {
                cell._frameWatchStop = watchVideoFrames(
                    video,
                    () => { void startFullTranscode(); },
                    () => cell._stopped || !cell.isConnected || slot.dataset.open !== '1',
                );
            }
            if (viaProxy) {
                const proxyWatchdog = () => {
                    if (cell._stopped || !cell.isConnected || cell.dataset.state !== 'loading') return;
                    // Есть свежий прогресс — не сдаёмся раньше времени.
                    if (performance.now() - lastProgress < 45000) {
                        arm(20000, proxyWatchdog);
                        return;
                    }
                    fail('нет ответа (прокси)');
                };
                arm(45000, proxyWatchdog);
            } else {
                // Медленный CDN может не прислать ошибку CORS дольше таймаута:
                // переключаемся на прокси только если нет свежего прогресса.
                const directWatchdog = () => {
                    if (cell._stopped || !cell.isConnected || cell.dataset.state === 'playing') return;
                    if (performance.now() - lastProgress < 15000) {
                        arm(8000, directWatchdog);
                        return;
                    }
                    switchToProxy();
                };
                arm(12000, directWatchdog);
            }
        };
        const switchToProxy = () => {
            if (cell._stopped || !cell.isConnected || slot.dataset.open !== '1') return;
            if (cell.dataset.proxy === '1') return;
            destroyCurrentHls();
            cell.dataset.proxy = '1';
            cell.dataset.state = 'loading';
            lastProgress = performance.now();
            status.textContent = 'через прокси…';
            status.className = 'compare-status';
            startHls(proxied(url), true);
        };
        startHls(cell.dataset.proxy === '1' ? proxied(url) : url, cell.dataset.proxy === '1');
    } else if (nativeVideoLike(url)) {
        video.addEventListener('loadedmetadata', attemptPlay, { once: true });
        video.src = url;
        attemptPlay();
        arm(45000, () => { if (cell.dataset.state === 'loading') fail('нет ответа'); });
    } else {
        cell._mpegts = startRawPlayer(video, url, {
            status: (text) => { status.textContent = text; },
            fail,
            attemptPlay,
        });
        arm(90000, () => { if (cell.dataset.state === 'loading') fail('нет ответа (TS)'); });
    }
}

function updateCompareStats(slot) {
    const cells = [...slot.querySelectorAll('.compare-cell')];
    const stats = slot.querySelector('.compare-stats');
    if (!stats) return;
    const playing = cells.filter((cell) => cell.dataset.state === 'playing').length;
    const errors = cells.filter((cell) => cell.dataset.state === 'error').length;
    stats.innerHTML = `<span class="ok">играет ${playing}</span> · <span class="bad">ошибок ${errors}</span> · всего ${cells.length}`;
}

function syncSoundButtons(slot) {
    slot.querySelectorAll('.compare-cell').forEach((cell) => {
        const video = cell.querySelector('video');
        const button = cell.querySelector('.sound-btn');
        if (button) button.textContent = video.muted ? '🔇 Звук' : '🔊 Звук';
    });
}

function claimAudio(video, slot) {
    const previous = state.audioOwner;
    if (previous && previous !== video) {
        previous.muted = true;
        const previousSlot = previous.closest?.('.compare-slot');
        if (previousSlot && previousSlot !== slot) syncSoundButtons(previousSlot);
    }
    state.audioOwner = video;
    state.audioOwnerSlot = slot;
    if (slot) slot._audioOwner = video;
}

function releaseAudio(video) {
    if (!video) return;
    if (state.audioOwner === video) {
        state.audioOwner = null;
        state.audioOwnerSlot = null;
    }
    const slot = video.closest?.('.compare-slot');
    if (slot && slot._audioOwner === video) slot._audioOwner = null;
}

function toggleCellSound(button) {
    const slot = button.closest('.compare-slot');
    const video = button.closest('.compare-cell').querySelector('video');
    if (!video.muted) {
        video.muted = true;
        releaseAudio(video);
    } else {
        // Звук всегда только у одного плеера на всю панель; владельцем становимся после успешного старта.
        video.muted = false;
        const started = video.play();
        if (started && typeof started.then === 'function') {
            started.then(() => claimAudio(video, slot)).catch(() => {
                video.muted = true;
                syncSoundButtons(slot);
            });
        } else {
            claimAudio(video, slot);
        }
    }
    syncSoundButtons(slot);
}

function muteAll(slot) {
    slot.querySelectorAll('video').forEach((video) => {
        video.muted = true;
        releaseAudio(video);
    });
    slot._audioOwner = null;
    syncSoundButtons(slot);
}

function retryCell(button) {
    const cell = button.closest('.compare-cell');
    const slot = button.closest('.compare-slot');
    stopFullTranscode(cell);
    cell._fullTranscodeTried = false;
    if (cell._hls) {
        cell._hls.destroy();
        slot._hls = slot._hls.filter((item) => item !== cell._hls);
        cell._hls = null;
    }
    if (cell._mpegts) {
        cell._mpegts.destroy();
        cell._mpegts = null;
    }
    clearTimeout(cell._timer);
    cell._timer = null;
    cell._stopped = false;
    stopVideoElement(cell.querySelector('video'));
    cell.dataset.state = 'loading';
    const status = cell.querySelector('.compare-status');
    status.textContent = 'загрузка…';
    status.className = 'compare-status';
    cell.querySelector('.compare-res').textContent = '';
    startComparePlayer(cell, slot);
    updateCompareStats(slot);
}

function restartCompare(slot) {
    closeCompare(slot);
    slot._rebuild?.();
}

function bindStreams() {
    loadStreamView();
    $('tab-streams').addEventListener('input', saveStreamView);
    $('tab-streams').addEventListener('change', saveStreamView);
    ['stream-search', 'stream-host'].forEach((id) =>
        $(id).addEventListener('input', debounce(() => loadStreams(), 350)));
    ['stream-status', 'stream-reason', 'stream-alive', 'stream-source', 'stream-group',
        'stream-epg', 'stream-shift', 'stream-ext', 'stream-score', 'stream-sort']
        .forEach((id) => $(id).addEventListener('change', () => {
            if (id === 'stream-status') state.streamStatusOverride = '';
            loadStreams();
        }));
    $('stream-grouped').addEventListener('change', () => loadStreams());
    $('stream-refresh').addEventListener('click', () => loadStreams(true));
    $('stream-reset').addEventListener('click', () => {
        state.streamStatusOverride = '';
        ['stream-search', 'stream-host', 'stream-score'].forEach((id) => { $(id).value = ''; });
        ['stream-status', 'stream-reason', 'stream-alive', 'stream-source', 'stream-group',
            'stream-epg', 'stream-shift', 'stream-ext'].forEach((id) => { $(id).value = ''; });
        $('stream-sort').value = 'name';
        saveStreamView();
        loadStreams();
    });
    $('stream-select-all').addEventListener('change', (event) => {
        visibleStreamUrls().forEach((url) => event.target.checked
            ? state.streamSelected.add(url)
            : state.streamSelected.delete(url));
        document.querySelectorAll('#stream-list .stream-select').forEach((input) => {
            input.checked = state.streamSelected.has(input.dataset.url);
        });
        $('stream-selected-count').textContent = `${state.streamSelected.size} выбрано`;
        updateStreamBulkBar();
    });
    $('stream-list').addEventListener('change', (event) => {
        if (event.target.classList.contains('group-channel-select')) {
            const name = event.target.dataset.channelName;
            if (!name) return;
            event.target.checked ? state.selected.add(name) : state.selected.delete(name);
            updateBulk();
            return;
        }
        if (!event.target.classList.contains('stream-select')) return;
        const url = event.target.dataset.url;
        event.target.checked ? state.streamSelected.add(url) : state.streamSelected.delete(url);
        $('stream-selected-count').textContent = `${state.streamSelected.size} выбрано`;
        updateStreamBulkBar();
    });
    $('stream-bulk-exclude').addEventListener('click', async () => {
        if (!state.streamSelected.size) return toast('Ничего не выбрано', 'error');
        if (await confirmAction(`Добавить в чёрный список ${state.streamSelected.size} URL?`, true)) {
            streamAct('exclude-url', { urls: [...state.streamSelected] });
            state.streamSelected.clear();
            document.querySelectorAll('#stream-list .stream-select').forEach((input) => { input.checked = false; });
            $('stream-selected-count').textContent = '0 выбрано';
            const streamSelectAll = $('stream-select-all');
            if (streamSelectAll) {
                streamSelectAll.checked = false;
                streamSelectAll.indeterminate = false;
            }
            updateStreamBulkBar();
        }
    });
    $('stream-bulk-force').addEventListener('click', async () => {
        if (!state.streamSelected.size) return toast('Ничего не выбрано', 'error');
        if (await confirmAction(`Вернуть ${state.streamSelected.size} URL в плейлист?`)) {
            streamAct('force-include', { urls: [...state.streamSelected] });
        }
    });
    $('stream-bulk-probe').addEventListener('click', probeSelected);
    $('stream-bulk-clear').addEventListener('click', () => {
        state.streamSelected.clear();
        renderStreams();
    });
    $('stream-group-bulk-exclude').addEventListener('click', async () => {
        if (!state.selected.size) return toast('Ничего не выбрано', 'error');
        if (await confirmAction(`Добавить в чёрный список ${state.selected.size} каналов?`, true)) {
            act('exclude', { names: [...state.selected] });
            state.selected.clear();
            document.querySelectorAll('#stream-list .group-channel-select').forEach((input) => { input.checked = false; });
            document.querySelectorAll('#channel-list .channel-select').forEach((input) => { input.checked = false; });
            updateBulk();
        }
    });
    $('stream-group-bulk-clear').addEventListener('click', () => {
        state.selected.clear();
        renderChannels(state.channelsTotal ?? state.channels.length);
    });
}

async function pickNewCategory(select) {
    const entered = (await promptAction('Новая категория:', '', 'Название новой категории', categorySuggestions()))?.trim();
    if (!entered) {
        select.value = '';
        return '';
    }
    if (![...select.options].some((option) => option.value === entered)) {
        const option = document.createElement('option');
        option.value = entered;
        option.textContent = entered;
        const before = select.querySelector('option[value="Разное"]')
            || select.querySelector('option[value="__new__"]');
        select.insertBefore(option, before || null);
    }
    select.value = entered;
    return entered;
}

function includeChannel(name) {
    act('include', { name });
}

async function showBlacklist() {
    document.querySelector('.tabs button[data-tab="streams"]')?.click();
    ['stream-search', 'stream-host', 'stream-score'].forEach((id) => { $(id).value = ''; });
    ['stream-reason', 'stream-alive', 'stream-source', 'stream-group',
        'stream-epg', 'stream-shift', 'stream-ext'].forEach((id) => { $(id).value = ''; });
    $('stream-grouped').checked = true;
    $('stream-sort').value = 'name';
    $('stream-status').value = '';
    state.streamStatusOverride = 'excluded';
    saveStreamView();
    await loadStreams();
    const select = $('stream-status');
    if ([...select.options].some((option) => option.value === 'excluded')) {
        select.value = 'excluded';
        state.streamStatusOverride = '';
        saveStreamView();
    }
}

async function mergeChannel(name) {
    const into = await promptAction(`Слить «${name}» в канал:`, '', 'Название существующего канала', channelNameSuggestions(name));
    if (into && into.trim() && into !== name) act('merge', { from: name, into: into.trim() });
}

function mergeInto(from, into) {
    act('merge', { from, into });
}

async function aliasChannel(name) {
    const alias = await promptAction(`Какое ещё название слить с «${name}»?`, '', 'Название канала-источника', channelNameSuggestions(name));
    if (alias && alias.trim()) act('merge', { from: alias.trim(), into: name });
}

const VARIANT_SUFFIX = /\s+(?:fd|hd|fhd|uhd|4k|sd|h265|hevc)$/i;

function variantBase(name, names) {
    const stripped = name.replace(VARIANT_SUFFIX, '').trim();
    return stripped !== name && names.has(stripped) ? stripped : '';
}

async function renameChannel(name) {
    const to = await promptAction(`Новое название для «${name}»:`, name);
    if (to && to.trim() && to !== name) act('rename', { from: name, to: to.trim() });
}

async function renameStream(url, current) {
    const name = await promptAction('Новое имя потока (пусто — вернуть исходное):', current || '');
    if (name === null) return;
    act('rename-stream', { url, name: name.trim() });
}

async function moveStream(url, current, inPlaylist) {
    const name = await promptAction('В какой канал перенести этот поток? (например, СТС +2):', current || '', 'Существующий канал или новое имя', channelNameSuggestions(current || ''));
    if (name === null) return;
    const target = name.trim();
    if (!target) return;
    act('rename-stream', { url, name: target });
    if (!inPlaylist) act('force-include', { urls: [url] });
}

async function setCategory(name) {
    const entered = await promptAction(
        `Категория для «${name}»:`,
        '',
        'Существующая категория',
        categorySuggestions(),
    );
    if (entered === null) return;
    const group = entered.trim();
    if (!group) return;
    if (!(state.overview?.categories || []).includes(group)) {
        act('category-create', { name: group });
    }
    act('category', { name, group });
}

function renumberCategories() {
    const rows = [...document.querySelectorAll('#category-list .category-row')];
    rows.forEach((row, index) => {
        const badge = row.querySelector('.category-index');
        if (badge) badge.textContent = String(index + 1);
    });
}

function selectCategory(name) {
    const preview = $('category-preview');
    if (!preview || !name) return;
    state.selectedCategory = name;
    document.querySelectorAll('#category-list .category-row').forEach((row) => {
        row.classList.toggle('selected', row.dataset.category === name);
    });
    const details = state.overview?.categoryDetails || {};
    const info = details[name];
    if (!info) {
        preview.innerHTML = `<h2>${escapeHtml(name)}</h2><p class="muted">Данных пока нет — категория пустая или ещё не опубликована.</p>`;
        return;
    }
    const total = Object.values(details).reduce((sum, item) => sum + (item.channels || 0), 0) || 1;
    const pct = Math.max(2, Math.round((info.channels / total) * 100));
    preview.innerHTML = `
        <div class="category-preview-head">
            <div>
                <h2>${escapeHtml(name)}</h2>
                <p class="muted">${info.channels} ${plural(info.channels, ['канал', 'канала', 'каналов'])} · ${info.streams} ${plural(info.streams, ['поток', 'потока', 'потоков'])}</p>
            </div>
            <div class="category-share" data-tip="Доля плейлиста: ${pct}%"><div style="width:${pct}%"></div></div>
        </div>
        ${info.examples?.length
            ? `<ul class="plain-list category-examples">${info.examples.map((item, index) => `<li><span class="category-channel-index">${index + 1}</span><span>${escapeHtml(item)}</span></li>`).join('')}</ul>`
            : '<p class="muted">Каналов пока нет.</p>'}
        <button class="small primary" data-tip="Открыть каналы этой категории" onclick="openCategoryChannels('${jsArg(name)}')">Открыть в каналах</button>`;
}

function openCategoryChannels(name) {
    document.querySelector('.tabs button[data-tab="channels"]')?.click();
    const filter = $('group-filter');
    if (filter) filter.value = name;
    loadChannels();
}

function queueCategoryOrder() {
    const item = state.dragCategory;
    if (!item || state.categoryOrderQueued) return;
    state.categoryOrderQueued = true;
    state.dragCategory = null;
    item.classList.remove('dragging');
    const order = [...document.querySelectorAll('#category-list .category-row')]
        .map((row) => row.dataset.category);
    if (order.length < 2) return;
    const before = (state.overview?.categories || []).join('\u0001');
    if (order.join('\u0001') !== before) {
        state.overview.categories = order;
        act('category-order', { order });
    }
    renumberCategories();
}

function bindCategoryDrag() {
    const list = document.getElementById('category-list');
    list?.addEventListener('click', (event) => {
        if (event.target.closest('button, .drag-handle')) return;
        const row = event.target.closest('.category-row');
        if (row) selectCategory(row.dataset.category || '');
    });
    document.addEventListener('dragstart', (event) => {
        // Категории двигаются только за ручку в начале строки.
        const handle = event.target.closest('.category-row .drag-handle');
        if (!handle) return;
        const item = handle.closest('.category-row');
        if (!item) return;
        state.dragCategory = item;
        state.categoryOrderQueued = false;
        item.classList.add('dragging');
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', item.dataset.category || '');
    });
    document.addEventListener('dragover', (event) => {
        if (!state.dragCategory) return;
        const container = state.dragCategory.parentElement;
        const target = event.target.closest('.category-row');
        if (!target || target === state.dragCategory || target.parentElement !== container) return;
        event.preventDefault();
        const rect = target.getBoundingClientRect();
        const after = (event.clientY - rect.top) > rect.height / 2;
        const current = [...container.children].filter((child) => child.classList?.contains('category-row'));
        const order = current.filter((child) => child !== state.dragCategory);
        const targetIndex = order.indexOf(target);
        if (targetIndex < 0) return;
        order.splice(targetIndex + (after ? 1 : 0), 0, state.dragCategory);
        if (order.every((child, index) => child === current[index])) return;
        // Двигаем только перетаскиваемую строку, как в сетке потоков.
        const position = order.indexOf(state.dragCategory);
        container.insertBefore(state.dragCategory, order[position + 1] || null);
    });
    document.addEventListener('drop', (event) => {
        if (!state.dragCategory) return;
        event.preventDefault();
        queueCategoryOrder();
    });
    document.addEventListener('dragend', () => queueCategoryOrder());
}

async function renameCategory(oldName) {
    const newName = await promptAction(`Новое имя категории «${oldName}»:`, oldName);
    if (newName && newName.trim() && newName !== oldName) act('category-rename', { from: oldName, to: newName.trim() });
}

function toggleSource(source, enable) {
    act('source-toggle', { source, enabled: enable });
}

async function restoreBackup(name) {
    if (!await confirmAction(`Восстановить бэкап ${name}?`, true)) return;
    try {
        const result = await api('/api/restore', {
            method: 'POST',
            body: JSON.stringify({ name }),
        });
        toast(result.message, 'ok');
        await refresh();
    } catch (error) {
        toast(error.message, 'error');
    }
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
    stopInlinePlayer(box);
    box.innerHTML = '';
    box._stopped = false;
    box._fullTranscodeTried = false;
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
        stopInlinePlayer(box);
        box.remove();
    };
    box.append(video, note, close);

    const fail = (reason) => {
        stopFrameWatch(box);
        note.innerHTML = `${escapeHtml(reason)}. <button class="small primary">▶ VLC</button>`;
        note.querySelector('button').onclick = () => openVlc(url);
    };
    if (!/^https?:\/\//i.test(url)) {
        fail('ссылка не http(s)');
        return;
    }
    if (url.toLowerCase().includes('.m3u8') && window.Hls && window.Hls.isSupported()) {
        // Звук идёт, видео нет (например MPEG2): один раз перезапускаемся
        // через серверное перекодирование видео, дальше детект игнорируем.
        const startTranscodeFull = async () => {
            if (box._stopped || !box.isConnected || !video.isConnected) return;
            if (box._fullTranscodeTried) return;
            box._fullTranscodeTried = true;
            stopFrameWatch(box);
            if (box.hls) {
                box.hls.destroy();
                box.hls = null;
            }
            note.textContent = 'перекодирование видео на сервере…';
            try {
                const started = await startTranscodedHls(video, url, 'full', {
                    isStopped: () => box._stopped || !box.isConnected || !video.isConnected,
                    onManifestParsed: () => {
                        video.muted = true;
                        video.play()?.catch(() => {});
                    },
                    onHlsError: () => fail('перекодирование не помогло — откройте в VLC'),
                });
                if (!started) return;
                box._fullTranscodeId = started.id;
                box.hls = started.hls;
                if (!started.hls) {
                    video.muted = true;
                    video.play()?.catch(() => {});
                }
            } catch (error) {
                if (box._stopped || !box.isConnected || !video.isConnected) return;
                fail('перекодирование не помогло — откройте в VLC');
            }
        };
        const startHls = (source, viaProxy) => {
            stopFrameWatch(box);
            if (box.hls) {
                box.hls.destroy();
                box.hls = null;
            }
            const hls = new window.Hls({
                enableWorker: false,
                ...(viaProxy ? {
                    manifestLoadingTimeOut: 60000,
                    levelLoadingTimeOut: 60000,
                    fragLoadingTimeOut: 90000,
                } : {}),
            });
            hls.loadSource(source);
            hls.attachMedia(video);
            hls.on(window.Hls.Events.ERROR, (_event, data) => {
                if (!data.fatal) return;
                if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR && !viaProxy) {
                    note.textContent = 'Через прокси…';
                    startHls(proxied(url), true);
                    return;
                }
                fail(`Ошибка HLS (${data.type})`);
            });
            box.hls = hls;
            stopFrameWatch(box);
            if (!box._fullTranscodeTried) {
                box._frameWatchStop = watchVideoFrames(
                    video,
                    () => { void startTranscodeFull(); },
                    () => box._stopped || !box.isConnected || !video.isConnected,
                );
            }
        };
        startHls(url, false);
        note.textContent = 'Загрузка HLS…';
    } else if (nativeVideoLike(url)) {
        video.src = url;
        note.textContent = 'Пробую открыть напрямую…';
    } else {
        box.mpegts = startRawPlayer(video, url, {
            status: (text) => { note.textContent = text; },
            fail,
            attemptPlay: () => { video.muted = true; video.play()?.catch(() => {}); },
        });
    }
    video.addEventListener('playing', () => { note.textContent = 'Играет'; });
    video.addEventListener('error', () => fail('Браузер не смог воспроизвести поток (формат или CORS)'));
}

async function copyUrl(url) {
    try {
        await navigator.clipboard.writeText(url);
        toast('URL скопирован', 'ok');
    } catch {
        await promptAction('Скопируйте URL:', url);
    }
}

// Запасной путь копирования без Clipboard API (старый браузер / не тот
// контекст): временный textarea + execCommand('copy'). Возвращает успех.
function copyTextFallback(text) {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.setAttribute('readonly', '');
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '0';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    try {
        textarea.focus();
        textarea.select();
        textarea.setSelectionRange(0, textarea.value.length);
        return document.execCommand('copy');
    } catch {
        return false;
    } finally {
        textarea.remove();
    }
}

// Общее копирование имени канала для кнопки в строке и Alt+клика по
// названию. button (если передан) на ~1.2 с показывает галочку вместо
// иконки копирования; повторный клик перезапускает таймер.
async function copyChannelNameText(name, button = null) {
    if (!name) {
        toast('Не удалось скопировать имя канала', 'error');
        return;
    }
    let ok = false;
    try {
        if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(name);
            ok = true;
        }
    } catch {
        ok = false;
    }
    if (!ok) ok = copyTextFallback(name);
    if (!ok) {
        toast('Не удалось скопировать имя канала', 'error');
        return;
    }
    if (button) {
        clearTimeout(button._channelCopyTimer);
        button.innerHTML = ICON_CHECK;
        button._channelCopyTimer = setTimeout(() => {
            if (button.isConnected) button.innerHTML = ICON_COPY;
        }, 1200);
    }
    const shown = name.length > 40 ? `${name.slice(0, 40)}…` : name;
    toast(`Скопировано: ${shown}`, 'ok');
}

async function copyChannelName(event, button) {
    event?.preventDefault();
    event?.stopPropagation();
    const name = button?.closest?.('[data-channel-name]')?.dataset.channelName
        || button?.closest?.('.channel-item')?.dataset.channelName || '';
    await copyChannelNameText(name, button);
}

function bindSettings() {
    $('add-time').addEventListener('click', () => {
        const value = $('new-time').value;
        if (!value) return toast('Выберите время', 'error');
        if (state.settingsDraft.schedule.includes(value)) return toast('Такое время уже есть', 'error');
        state.settingsDraft.schedule = [...state.settingsDraft.schedule, value].sort();
        $('new-time').value = '';
        paintSchedule();
    });
    $('add-epg-extra').addEventListener('click', () => {
        const value = $('new-epg-extra').value.trim();
        if (!value) return toast('Вставьте URL', 'error');
        if (!/^https?:\/\//.test(value)) return toast('URL должен начинаться с http(s)://', 'error');
        if (state.settingsDraft.epgExtras.includes(value)) return toast('Такой URL уже есть', 'error');
        state.settingsDraft.epgExtras = [...state.settingsDraft.epgExtras, value];
        $('new-epg-extra').value = '';
        paintEpgExtras();
    });
    $('save-schedule').addEventListener('click', saveSchedule);
    $('save-epg').addEventListener('click', saveEpg);
    $('save-logos').addEventListener('click', saveLogos);
    $('add-logo-override').addEventListener('click', () => {
        const name = $('logo-override-name').value.trim();
        const url = $('logo-override-url').value.trim();
        if (!name || !url) return toast('Нужны канал и URL', 'error');
        state.settingsDraft.logoOverrides[name] = url;
        $('logo-override-name').value = '';
        $('logo-override-url').value = '';
        paintLogoOverrides();
    });
}

function bind() {
    setInterval(paintPublished, 60000);
    window.addEventListener('storage', (event) => {
        if (event.key !== SETTINGS_DRAFT_KEY || !state.settingsDraft) return;
        const loaded = loadSettingsDraft();
        if (!loaded) return;
        state.settingsDraft = loaded;
        paintSchedule();
        paintEpgExtras();
        paintLogoOverrides();
    });
    window.addEventListener('pagehide', () => {
        (state.transcodeIds || []).forEach((id) => {
            fetch('/api/transcode-stop', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id }),
                keepalive: true,
            }).catch(() => {});
        });
    });
    $('modal-ok').addEventListener('click', () => {
        closeModal($('modal-input').classList.contains('hidden') ? true : $('modal-input').value);
    });
    $('modal-cancel').addEventListener('click', () => closeModal(null));
    $('modal-close')?.addEventListener('click', () => closeModal(null));
    $('modal-input').addEventListener('input', () => {
        modalActive = -1;
        renderModalSuggestions();
    });
    $('modal-suggestions').addEventListener('click', (event) => {
        const item = event.target.closest('.modal-suggestion');
        if (!item) return;
        const value = modalVisibleSuggestions[Number(item.dataset.index)];
        if (value !== undefined) closeModal(value);
    });
    $('modal-suggestions').addEventListener('mouseover', (event) => {
        const item = event.target.closest('.modal-suggestion');
        if (!item) return;
        modalActive = Number(item.dataset.index);
        document.querySelectorAll('.modal-suggestion').forEach((node, index) => {
            node.classList.toggle('active', index === modalActive);
        });
    });
    $('modal-overlay').addEventListener('click', (event) => {
        if (event.target === $('modal-overlay')) closeModal(null);
    });
    $('draft-save').addEventListener('click', applyDraft);
    $('draft-cancel').addEventListener('click', cancelDraft);
    $('show-blacklist').addEventListener('click', showBlacklist);
    let savedListSize = 'normal';
    try { savedListSize = localStorage.getItem(LIST_SIZE_STORAGE) || 'normal'; } catch (error) { /* ignore */ }
    applyListSize(['compact', 'normal', 'large'].includes(savedListSize) ? savedListSize : 'normal');
    $('list-size').addEventListener('change', (event) => applyListSize(event.target.value));
    state.channelsView = channelsViewMode();
    paintChannelsViewSwitch();
    document.querySelectorAll('[data-channels-view]').forEach((button) => {
        button.addEventListener('click', () => setChannelsView(button.dataset.channelsView));
    });
    $('draft-toggle').addEventListener('click', toggleDraftList);
    $('pending-build').addEventListener('click', () => $('btn-publish').click());
    loadDraftFromStorage();
    updateDraftBar();
    bindSettings();
    document.querySelectorAll('.tabs button').forEach((button) => {
        button.addEventListener('click', () => {
            const outgoing = document.querySelector('.tab.active');
            if (outgoing && outgoing.id !== `tab-${button.dataset.tab}`) {
                // Потоки остаются играть, но звук выключается везде.
                outgoing.querySelectorAll('video').forEach((video) => {
                    video.muted = true;
                    releaseAudio(video);
                });
                outgoing.querySelectorAll('.compare-slot').forEach((slot) => {
                    slot._audioOwner = null;
                    syncSoundButtons(slot);
                });
            }
            document.querySelectorAll('.tabs button').forEach((b) => b.classList.toggle('active', b === button));
            document.querySelectorAll('.tab').forEach((tab) => tab.classList.toggle('active', tab.id === `tab-${button.dataset.tab}`));
            $('page-title').textContent =
                button.querySelector('span')?.textContent || button.textContent.trim();
            if (button.dataset.tab === 'streams' && !state.streamGroups.length) loadStreams();
        });
    });
    bindStreams();
    bindStreamDrag();
    bindCategoryDrag();
    bindChannelDrag();
    bindExpand('channels-expand', 'channel-list');
    bindExpand('stream-expand', 'stream-list');
    ['channel-list', 'stream-list'].forEach((listId) => {
        $(listId).addEventListener('toggle', (event) => {
            const details = event.target;
            if (!details.open) {
                cleanupGroup(details);
                return;
            }
            // При ручном открытии канала предыдущий в списке закрывается (аккордеон).
            if (event.isTrusted) {
                $(listId).querySelectorAll('details[open]').forEach((other) => {
                    if (other !== details) {
                        other.open = false;
                        cleanupGroup(other);
                    }
                });
            }
            const body = details.querySelector('.group-body[data-lazy="1"]');
            if (body) fillLazyBody(body);
            decorateEpg(details);
            const toggle = details.querySelector('[data-view-toggle]');
            // По умолчанию раскрываем сеткой плееров, но не при массовом раскрытии.
            if (
                toggle
                && !details.classList.contains('grid-mode')
                && groupViewMode() === 'grid'
                && $(listId).querySelectorAll('details[open]').length <= 2
            ) {
                toggleGroupView(null, toggle);
            }
        }, true);
    });
    document.addEventListener('click', () => {
        document.querySelectorAll('.menu-list').forEach((node) => node.classList.add('hidden'));
    });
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
    $('channel-order-reset')?.addEventListener('click', async () => {
        if (!await confirmAction('Убрать ручной порядок каналов и вернуть сортировку по категориям и алфавиту?')) return;
        queueDraftAction('channel-order-reset', {});
        updateDraftBar();
        toast('Сброс порядка каналов добавлен в черновик', 'info');
    });
    $('btn-refresh').addEventListener('click', () => refresh(true, false, true));
    $('btn-undo').addEventListener('click', async () => {
        if (state.undoBusy) return;
        state.undoBusy = true;
        $('btn-undo').disabled = true;
        try {
            if (state.draft.length) {
                if (!await confirmAction('В черновике есть изменения. Отменить черновик?', true)) return;
                state.draft = [];
                updateDraftBar();
            }
            const result = await api('/api/action', {
                method: 'POST',
                body: JSON.stringify({ type: 'undo' }),
            });
            toast(result.message, 'ok');
            state.settingsDraft = null;
            persistSettingsDraft();
            await refresh();
        } catch (error) {
            toast(error.message, 'error');
        } finally {
            state.undoBusy = false;
            $('btn-undo').disabled = false;
        }
    });
    $('select-all').addEventListener('change', (event) => {
        state.channels.forEach((channel) => event.target.checked
            ? state.selected.add(channel.name)
            : state.selected.delete(channel.name));
        document.querySelectorAll('#channel-list .channel-select').forEach((input) => {
            const channel = state.channels[Number(input.dataset.index)];
            input.checked = channel ? state.selected.has(channel.name) : false;
        });
        updateBulk();
    });
    $('channel-list').addEventListener('change', (event) => {
        if (!event.target.classList.contains('channel-select')) return;
        const channel = state.channels[Number(event.target.dataset.index)];
        if (!channel) return;
        event.target.checked ? state.selected.add(channel.name) : state.selected.delete(channel.name);
        updateBulk();
    });
    $('bulk-exclude').addEventListener('click', async () => {
        if (!state.selected.size) return toast('Ничего не выбрано', 'error');
        if (await confirmAction(`Добавить в чёрный список ${state.selected.size} каналов?`, true)) {
            act('exclude', { names: [...state.selected] });
            state.selected.clear();
            document.querySelectorAll('#channel-list .channel-select').forEach((input) => { input.checked = false; });
            document.querySelectorAll('#channel-list .channel-row.is-selected').forEach((row) => row.classList.remove('is-selected'));
            updateBulk();
        }
    });
    $('bulk-category').addEventListener('change', async () => {
        if ($('bulk-category').value === '__new__') {
            await pickNewCategory($('bulk-category'));
        }
    });
    $('bulk-category-btn').addEventListener('click', async () => {
        if (!state.selected.size) return toast('Ничего не выбрано', 'error');
        const rawGroup = $('bulk-category').value;
        if (!rawGroup) return toast('Выберите категорию', 'error');
        let group = rawGroup;
        if (group === '__new__') {
            group = await pickNewCategory($('bulk-category'));
            if (!group) return;
        }
        if (!await confirmAction(`Сменить категорию ${state.selected.size} каналов на «${group}»?`)) return;
        const names = [...state.selected];
        if (!(state.overview?.categories || []).includes(group)) {
            act('category-create', { name: group });
        }
        names.forEach((name) => act('category', { name, group }));
        state.selected.clear();
        $('bulk-category').value = '';
        renderChannels(state.channelsTotal ?? state.channels.length);
        toast(`Категория «${group}» добавлена в черновик (${names.length})`, 'info');
    });
    $('bulk-clear').addEventListener('click', () => {
        state.selected.clear();
        renderChannels(state.channelsTotal ?? state.channels.length);
    });
    $('create-category').addEventListener('click', () => {
        const name = $('new-category').value.trim();
        if (name) {
            act('category-create', { name });
            $('new-category').value = '';
        }
    });
    $('block-url').addEventListener('click', () => {
        const pattern = $('block-pattern').value.trim();
        if (pattern) {
            act('block-url', { pattern });
            $('block-pattern').value = '';
        }
    });
    $('playlist-search-btn')?.addEventListener('click', () => runPlaylistSearch());
    $('playlist-search-q')?.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            runPlaylistSearch();
        }
    });
    state.playlistSearchMode = savedPlaylistSearchMode();
    paintPlaylistSearchMode();
    document.querySelectorAll('[data-playlist-search-mode]').forEach((button) => {
        button.addEventListener('click', () => setPlaylistSearchMode(button.dataset.playlistSearchMode));
    });
    $('playlist-add-candidate-btn')?.addEventListener('click', () => addManualPlaylistToDraft('candidate-add'));
    $('playlist-add-source-btn')?.addEventListener('click', () => addManualPlaylistToDraft('source-add'));
    $('source-filter-input')?.addEventListener('input', () => renderSources());
    const sourceSortSelect = $('source-sort-select');
    if (sourceSortSelect) {
        try {
            const savedSort = localStorage.getItem('iptv.sourceSort');
            if (savedSort && [...sourceSortSelect.options].some((option) => option.value === savedSort)) {
                sourceSortSelect.value = savedSort;
            }
        } catch { /* localStorage недоступен */ }
        sourceSortSelect.addEventListener('change', () => {
            try { localStorage.setItem('iptv.sourceSort', sourceSortSelect.value); } catch { /* ignore */ }
            renderSources();
        });
    }
    $('export-mode').addEventListener('change', updateExportLink);
    $('export-category').addEventListener('change', updateExportLink);
    $('btn-build').addEventListener('click', async () => {
        if (!await confirmAction('Собрать плейлист локально (без проверки потоков)?')) return;
        {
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
                    if (result.ok) {
                        refresh(true, true);
                        if (streamsVisible()) loadStreams(true);
                    }
                })
                .catch((error) => { $('output-text').textContent = error.message; })
                .finally(() => { $('btn-build').disabled = false; });
        }
    });
    $('btn-publish').addEventListener('click', async () => {
        if (state.publishBusy) return;
        state.publishBusy = true;
        $('btn-publish').disabled = true;
        try {
            if (state.draft.length) {
                if (!await confirmAction(`В черновике ${state.draft.length} несохранённых действий. Сначала сохранить их?`)) return;
                await applyDraft(true);
                if (state.draft.length) return;
            }
            const message = await promptAction('Сообщение коммита:', 'chore: panel update');
            if (message === null) return;
            if (!await confirmAction('Опубликовать изменения на GitHub?')) return;
            const result = await api('/api/publish', { method: 'POST', body: JSON.stringify({ message }) });
            toast(`${result.message}. Жду пересборку на GitHub…`, 'ok');
            await refresh(true, true);
            waitForRebuild(state.overview?.published || '');
        } catch (error) {
            toast(error.message, 'error');
        } finally {
            state.publishBusy = false;
            $('btn-publish').disabled = false;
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
