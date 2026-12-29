#!/usr/bin/env python3
"""Локальная веб-панель управления плейлистом.

Запуск: python tools/panel.py [--port 8760] [--no-browser]

Панель доступна только с этого компьютера (127.0.0.1), правит
config/settings.json и config/favorites.m3u с бэкапами и журналом,
умеет собирать плейлист локально и публиковать изменения на GitHub.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))

from build import (  # noqa: E402
    HOMOGLYPH_TABLE,
    REASON_LABELS,
    REQ_OFFSET_RE,
    SHIFT_BARE_RE,
    SHIFT_RE,
    canonical_key,
    normalize,
    parse_m3u,
    strip_ekanon_prefix,
)

SETTINGS_PATH = ROOT / 'config' / 'settings.json'
FAVORITES_PATH = ROOT / 'config' / 'favorites.m3u'
SOURCES_PATH = ROOT / 'config' / 'sources.txt'
CANDIDATES_PATH = ROOT / 'config' / 'source_candidates.txt'
UPDATE_WORKFLOW = ROOT / '.github' / 'workflows' / 'update.yml'
SCHEDULE_START = '# PANEL-SCHEDULE-START'
SCHEDULE_END = '# PANEL-SCHEDULE-END'
STATE_DIR = ROOT / 'state'
BACKUP_DIR = STATE_DIR / 'backups'
JOURNAL_PATH = STATE_DIR / 'panel_journal.jsonl'
PENDING_PATH = STATE_DIR / 'panel_pending.json'
LOCAL_ALIVE_PATH = STATE_DIR / 'local_alive.json'
UI_DIR = Path(__file__).resolve().parent / 'panel'
MAX_BACKUPS = 80
PLAYLIST_CACHE_SECONDS = 300
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
STREAMS_CACHE_SECONDS = 300
CACHE_DIR = STATE_DIR / 'cache'
_cache_refreshing: set[str] = set()
_cache_refreshing_lock = threading.Lock()

_playlist_cache: dict = {'at': 0.0, 'channels': [], 'header': ''}
_playlist_lock = threading.Lock()
_playlist_building = threading.Event()
_playlist_building.set()
_streams_cache: dict = {'at': 0.0, 'items': [], 'origin': ''}
_source_stats_cache: dict = {'at': 0.0, 'data': {}}
SOURCE_STATS_TTL = 120
_streams_lock = threading.Lock()
_git_lock = threading.Lock()


def _git_serialized(func):
    """Сериализует git-операции (publish/build/undo), чтобы не пересекались."""

    def wrapper(*args, **kwargs):
        with _git_lock:
            return func(*args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper
_streams_building = threading.Event()
_streams_building.set()

STATUS_LABELS = {
    'in_playlist': 'В плейлисте',
    'alive_parked': 'Живой, не выбран',
    'dead': 'Мёртв',
    'excluded': 'В чёрном списке',
    'blocked': 'Заблокирован',
}
PARKED_LABELS = STATUS_LABELS


def log(message: str) -> None:
    print(f'[panel {datetime.now():%H:%M:%S}] {message}', flush=True)


_batch: dict | None = None


def load_settings() -> dict:
    if _batch is not None and _batch.get('settings') is not None:
        return _batch['settings']
    return json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))


def playlist_url(settings: dict) -> str:
    base = (
        os.environ.get('BASE_URL')
        or settings.get('base_url')
        or f"https://{settings.get('github_user', 'USER')}.github.io/"
        f"{settings.get('github_repo', 'REPO')}/"
    )
    return base.rstrip('/') + '/playlist.m3u'


def _download_deadline(url: str, deadline: float = 12.0) -> bytes:
    """Скачивает целиком, но не дольше deadline секунд суммарно (не по сокету)."""
    started = time.time()
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    chunks: list[bytes] = []
    with urlopen(request, timeout=10) as response:
        while True:
            if time.time() - started > deadline:
                raise TimeoutError(f'скачивание дольше {deadline:.0f} с')
            chunk = response.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b''.join(chunks)


def _write_cache_atomic(cache_path: Path, payload: bytes) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    temp = cache_path.with_suffix(cache_path.suffix + f'.{uuid.uuid4().hex}.part')
    try:
        temp.write_bytes(payload)
        temp.replace(cache_path)
    finally:
        temp.unlink(missing_ok=True)


def refresh_cache_async(url: str, cache_name: str, deadline: float = 180.0) -> None:
    """Фоновая докачка в дисковый кэш: следующий запуск возьмёт уже её."""
    with _cache_refreshing_lock:
        if cache_name in _cache_refreshing:
            return
        _cache_refreshing.add(cache_name)

    def worker() -> None:
        try:
            payload = _download_deadline(url, deadline)
            cache_path = CACHE_DIR / cache_name
            _write_cache_atomic(cache_path, payload)
            log(f'кэш обновлён: {cache_name} ({len(payload) // 1024} КБ)')
        except Exception as error:  # noqa: BLE001
            log(f'кэш {cache_name}: фоновая закачка не удалась: {error}')
        finally:
            with _cache_refreshing_lock:
                _cache_refreshing.discard(cache_name)

    threading.Thread(target=worker, daemon=True).start()


def cached_text(
    url: str, cache_name: str, fallback_path: Path | None = None,
    deadline: float = 12.0, fresh: bool = False,
) -> tuple[str, str]:
    """Текст с GitHub; при медленной сети — дисковый кэш, затем локальный файл.

    Обычная загрузка отдаёт кэш/локальный файл сразу и обновляет кэш в фоне;
    fresh=True сначала пытается скачать со свежим дедлайном.
    """
    cache_path = CACHE_DIR / cache_name
    if not fresh and cache_path.exists():
        if time.time() - cache_path.stat().st_mtime > 300:
            refresh_cache_async(url, cache_name)
        return cache_path.read_text(encoding='utf-8', errors='replace'), 'cache'
    if not fresh and fallback_path is not None and fallback_path.exists():
        refresh_cache_async(url, cache_name)
        return fallback_path.read_text(encoding='utf-8', errors='replace'), 'local'
    try:
        payload = _download_deadline(url, deadline)
        _write_cache_atomic(cache_path, payload)
        return payload.decode('utf-8', errors='replace'), 'network'
    except Exception:  # noqa: BLE001
        if cache_path.exists():
            return cache_path.read_text(encoding='utf-8', errors='replace'), 'cache'
        if fallback_path is not None and fallback_path.exists():
            return fallback_path.read_text(encoding='utf-8', errors='replace'), 'local'
        raise


def fetch_playlist(force: bool = False) -> dict:
    while True:
        with _playlist_lock:
            fresh = time.time() - _playlist_cache['at'] < PLAYLIST_CACHE_SECONDS
            if _playlist_cache['channels'] and not force and fresh:
                return _playlist_cache
            if _playlist_building.is_set():
                if _playlist_cache['channels'] and not force:
                    return _playlist_cache
                _playlist_building.clear()
                builder = True
            else:
                builder = False
        if not builder:
            _playlist_building.wait(timeout=180)
            continue
        try:
            settings = load_settings()
            url = playlist_url(settings)
            # GitHub недоступен/медленный — дисковый кэш, затем последняя локальная сборка.
            text, _source = cached_text(
                url, 'playlist.m3u', ROOT / 'output' / 'playlist.m3u', fresh=force
            )
            channels: list[dict] = []
            current: dict | None = None
            header = text.splitlines()[1] if len(text.splitlines()) > 1 else ''
            for line in text.splitlines():
                line = line.strip()
                if line.startswith('#EXTINF'):
                    name_match = re.search(r'tvg-name="([^"]*)"', line)
                    group_match = re.search(r'group-title="([^"]*)"', line)
                    logo_match = re.search(r'tvg-logo="([^"]*)"', line)
                    id_match = re.search(r'tvg-id="([^"]*)"', line)
                    name = name_match.group(1) if name_match else line.rsplit(',', 1)[-1]
                    current = {
                        'name': name,
                        'group': group_match.group(1) if group_match else '',
                        'logo': logo_match.group(1) if logo_match else '',
                        'tvgId': id_match.group(1) if id_match else '',
                        'streams': [],
                    }
                    channels.append(current)
                elif line.startswith('http') and current is not None:
                    current['streams'].append(line)
                    current = None
            grouped: list[dict] = []
            grouped_by_key: dict[str, dict] = {}
            group_stats: dict[str, dict] = {}
            for channel in channels:
                display = group_display_name(channel['name']) or channel['name']
                key = canonical_key(display)
                entry = grouped_by_key.get(key)
                if entry is None:
                    entry = {
                        'name': display, 'group': channel['group'],
                        'logo': channel.get('logo', ''), 'streams': [], 'tvgId': '',
                    }
                    grouped_by_key[key] = entry
                    grouped.append(entry)
                if not entry['tvgId'] and channel.get('tvgId'):
                    entry['tvgId'] = channel['tvgId']
                entry['streams'].extend(channel['streams'])
                if not entry['group'] and channel['group']:
                    entry['group'] = channel['group']
                if not entry['logo'] and channel.get('logo'):
                    entry['logo'] = channel['logo']
                stats = group_stats.setdefault(channel['group'] or '', {
                    'names': set(), 'streams': 0, 'examples': [],
                })
                stats['streams'] += len(channel['streams'])
                if key not in stats['names']:
                    stats['names'].add(key)
                    stats['examples'].append(display)
            for entry in grouped:
                joined = ' '.join(entry['streams'][:8])
                entry['_keys'] = (canonical_key(entry['name']), canonical_key(joined))
                entry['_norms'] = (normalize(entry['name']), normalize(joined))
            with _playlist_lock:
                _playlist_cache.update({
                    'at': time.time(), 'channels': channels, 'header': header,
                    'grouped': grouped, 'groupStats': group_stats,
                })
            return _playlist_cache
        finally:
            _playlist_building.set()


def clean_display_name(name: str) -> str:
    """Убирает кодовые префиксы E-Kanon и ведущие номера из названия канала."""
    value = str(name or '').strip()
    if not value:
        return value
    value = strip_ekanon_prefix(value)
    for _ in range(8):
        match = re.match(r'^\s*([\w()+-]+)\s+', value)
        if not match:
            break
        token, rest = match.group(1), value[match.end():]
        junk = '.' in token or bool(re.fullmatch(r'\d{1,3}[.)]', token))
        if not junk or not any('\u0400' <= char <= '\u04ff' for char in rest):
            break
        value = rest.lstrip()
    return re.sub(r'\s+', ' ', value).strip()


QUALITY_TOKEN_RE = re.compile(
    r'(?i)(?:[\(\[]\s*(?:hd|fhd|uhd|4k|sd|\d{3,4}[pi])\s*[\)\]]|\b(?:hd|fhd|uhd|4k|sd)\b|ᴴᴰ)'
)


def strip_quality(name: str) -> str:
    """Убирает маркеры качества из имени, чтобы HD-варианты сходились в одну группу."""
    value = QUALITY_TOKEN_RE.sub(' ', name or '')
    return re.sub(r'\s+', ' ', value).strip()


def group_display_name(name: str) -> str:
    cleaned = clean_display_name(name)
    return strip_quality(cleaned) or cleaned


def _prepared_query(query: str) -> tuple[str, list[str]]:
    wanted = canonical_key(query)
    tokens = [token for token in normalize(query).split() if len(token) >= 2]
    return wanted, tokens


def _score_prepared(wanted: str, tokens: list[str], keys: tuple, norms: tuple) -> int:
    if not wanted:
        return 1
    score = 0
    key = keys[0] if keys else ''
    if key == wanted:
        score = 100
    elif key.startswith(wanted):
        score = 80
    elif wanted in key:
        score = 40
    else:
        for index, candidate in enumerate(keys[1:], start=1):
            if wanted in candidate:
                score = max(score, 20 - index)
    if tokens:
        if not all(any(token in norm for norm in norms) for token in tokens):
            return 0
        score = max(score, 60)
    elif not score:
        return 0
    return score


def prepare_item_search(*fields: str) -> tuple[tuple, tuple]:
    return (
        tuple(canonical_key(field) for field in fields),
        tuple(normalize(field) for field in fields),
    )


def match_score(query: str, *fields: str) -> int:
    """Насколько поле похоже на запрос: точное имя важнее подстроки в URL."""
    if not query.strip():
        return 1
    wanted, tokens = _prepared_query(query)
    keys, norms = prepare_item_search(*fields)
    return _score_prepared(wanted, tokens, keys, norms)


def _folded_tokens(value) -> list[str]:
    return [(t.translate(HOMOGLYPH_TABLE)) for t in normalize(value).split() if t]


def _channel_matches(query, *names) -> bool:
    q_tokens = _folded_tokens(query)
    if not q_tokens:
        return False
    q_joined = ''.join(q_tokens)
    for name in names:
        if not name:
            continue
        tokens = _folded_tokens(name)
        if not tokens:
            continue
        if ''.join(tokens) == q_joined:
            return True
        width = len(q_tokens)
        for start in range(len(tokens) - width + 1):
            if tokens[start:start + width] == q_tokens:
                return True
    return False


def state_url(settings: dict) -> str:
    return (
        f"https://raw.githubusercontent.com/{settings.get('github_user', 'USER')}/"
        f"{settings.get('github_repo', 'REPO')}/main/state/known_streams.json"
    )


def parse_rejected(settings: dict) -> dict[str, dict]:
    """Причины отсева из последней опубликованной rejected.m3u."""
    url = playlist_url(settings).replace('playlist.m3u', 'rejected.m3u')
    if not (CACHE_DIR / 'rejected.m3u').exists():
        # Причины отсева не критичны: качаем в фоне, в следующий раз будут.
        refresh_cache_async(url, 'rejected.m3u')
        return {}
    try:
        text, _source = cached_text(url, 'rejected.m3u', deadline=15.0)
    except Exception:  # noqa: BLE001
        return {}
    lines = text.splitlines()
    result: dict[str, dict] = {}
    for index, line in enumerate(lines):
        if not line.startswith('#EXTINF'):
            continue
        stream_url = next(
            (item.strip() for item in lines[index + 1:index + 4]
             if item.strip().startswith(('http://', 'https://'))),
            '',
        )
        if not stream_url:
            continue

        def attr(pattern: str) -> str:
            match = re.search(pattern, line)
            return match.group(1) if match else ''

        result[stream_url] = {
            'reason': attr(r'group-title="([^"]*)"'),
            'name': attr(r'tvg-name="([^"]*)"'),
            'source': attr(r'source="([^"]*)"'),
            'lastSeen': attr(r'last-seen="([^"]*)"'),
            'tvgId': attr(r'tvg-id="([^"]*)"'),
        }
    return result


def stream_extension(url: str) -> str:
    lowered = url.lower()
    for ext in ('m3u8', 'mpd', 'mp4', 'mkv', 'flv', 'ts'):
        if f'.{ext}' in lowered:
            return ext
    return 'other'


def stream_has_shift(url: str, name: str, stored_shift: int) -> bool:
    return bool(
        stored_shift
        or REQ_OFFSET_RE.search(url)
        or SHIFT_RE.search(name or '')
        or SHIFT_BARE_RE.search(name or '')
        or re.search(r'-(pl|m)\d{1,2}$', (urlparse(url).path or '').lower())
    )


_known_names_cache: dict = {'mtime': 0.0, 'map': {}}


def prettify_key(key: str) -> str:
    """Канонический ключ обратно в читаемый вид: «победаfd» -> «Победа FD»."""
    text = str(key).strip()
    match = re.search(r'(fhd|uhd|4k|h265|hevc|fd|hd|sd)(\d*)$', text)
    if match and match.start() > 2:
        text = text[:match.start()] + ' ' + text[match.start():].upper()
    return text[:1].upper() + text[1:] if text else text


def known_name_map() -> dict[str, str]:
    """Канонический ключ имени -> исходное название из индекса потоков (для подсказок слияний)."""
    cache_path = CACHE_DIR / 'known_streams.json'
    path = cache_path if cache_path.exists() else STATE_DIR / 'known_streams.json'
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _known_names_cache['mtime'] == mtime:
        return _known_names_cache['map']
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    mapping: dict[str, str] = {}
    for item in raw if isinstance(raw, list) else []:
        name = str(item.get('name') or '').strip()
        if name:
            mapping.setdefault(canonical_key(name), name)
    _known_names_cache.update({'mtime': mtime, 'map': mapping})
    return mapping


def fetch_streams(force: bool = False) -> dict:
    """Единый индекс всех известных потоков: в плейлисте, вне его, мёртвые, исключённые."""
    while True:
        with _streams_lock:
            fresh = (
                bool(_streams_cache['items'])
                and time.time() - _streams_cache['at'] < STREAMS_CACHE_SECONDS
            )
            if fresh and not force:
                return _streams_cache
            if _streams_building.is_set():
                if _streams_cache['items'] and not force:
                    return _streams_cache
                _streams_building.clear()
                builder = True
            else:
                builder = False
        if not builder:
            _streams_building.wait(timeout=300)
            continue
        try:
            return _build_streams(force)
        finally:
            _streams_building.set()


def is_blacklisted_channel(
    raw_name: str, resolved_name: str, excluded_names: set[str],
) -> bool:
    """Checks both source and displayed names against the channel-name blacklist."""
    return any(
        key and key in excluded_names
        for key in (canonical_key(raw_name), canonical_key(resolved_name))
    )


def _build_streams(force: bool = False) -> dict:
    settings = load_settings()
    raw: list = []
    origin = 'local'
    try:
        text, source = cached_text(
            state_url(settings), 'known_streams.json',
            STATE_DIR / 'known_streams.json', deadline=15.0, fresh=force,
        )
        raw = json.loads(text)
        origin = 'github' if source == 'network' else 'local'
    except Exception:  # noqa: BLE001
        raw = []
    rejected = parse_rejected(settings)
    published: dict[str, dict] = {}
    for channel in fetch_playlist()['channels']:
        for stream_url in channel['streams']:
            published[stream_url] = channel
    # Имя из опубликованного плейлиста по URL — тот же объект, что и ветка
    # setdefault ниже: имя плейлиста уже прошло переименования сборки.
    published_name_by_url = {
        url: str(channel.get('name') or '') for url, channel in published.items()
    }
    block_patterns = [str(p).lower() for p in settings.get('url_block_patterns', [])]
    exclude_urls = {str(item) for item in settings.get('exclude_urls', [])}
    excluded_names = {
        canonical_key(item) for item in settings.get('exclude_channels', [])
    }
    soft_urls = {str(item) for item in settings.get('soft_exclude_urls', [])}
    local_alive_urls = set(read_local_alive())
    preferred_rank = {
        str(url): index
        for index, url in enumerate(settings.get('preferred_stream_urls', []))
    }
    stream_names = {
        str(url): str(name)
        for url, name in (settings.get('stream_name_overrides') or {}).items()
    }
    name_overrides = {
        canonical_key(key): str(value)
        for key, value in (settings.get('name_overrides') or {}).items()
    }
    by_url: dict[str, dict] = {}
    for item in raw if isinstance(raw, list) else []:
        url = str(item.get('url', '')).strip()
        if not url:
            continue
        previous = by_url.get(url)
        if previous is None or str(item.get('last_seen', '')) > str(previous.get('last_seen', '')):
            by_url[url] = item
    for url, channel in published.items():
        by_url.setdefault(url, {
            'url': url, 'tvg_name': channel['name'], 'alive': True,
            'source': 'playlist', 'last_seen': '',
        })
    # В rejected.m3u группа — это подпись причины (REASON_LABELS), а не код:
    # обратный словарь возвращает исходный код, чтобы поле reason совпадало
    # с reject_reason из known_streams и работало с REASON_LABELS на фронте.
    label_to_code = {label: code for code, label in REASON_LABELS.items() if label}

    def rejected_code(info: dict) -> str:
        label_text = str(info.get('reason') or '').strip()
        if not label_text:
            return ''
        if label_text in REASON_LABELS:
            return label_text
        if label_text in label_to_code:
            return label_to_code[label_text]
        return label_text

    # Rejected-only потоки: URL только из rejected.m3u тоже попадают в индекс
    # (known и опубликованный плейлист выше по приоритету — setdefault через проверку).
    for url, info in rejected.items():
        if url in by_url:
            continue
        by_url[url] = {
            'url': url,
            'tvg_name': info.get('name') or '',
            'alive': False,
            'source': info.get('source') or '',
            'last_seen': info.get('lastSeen') or '',
            'tvg_id': info.get('tvgId') or '',
            'reject_reason': rejected_code(info),
        }
    # Анти-расщепление: сырой ключ known-имени -> финальное плейлистное имя.
    # Финальное имя здесь — resolve_name() от плейлистной базы, без
    # stream_name_overrides: ручной перенос одного потока не должен тянуть
    # неопубликованные потоки того же сырого имени в чужой канал (для самого
    # потока stream_override по-прежнему применяется ниже, высшим приоритетом).
    # При конфликте одного сырого ключа берём первое встреченное имя.
    published_final_by_raw_key: dict[str, str] = {}
    for pub_url, pub_name in published_name_by_url.items():
        if not pub_name:
            continue
        pub_item = by_url.get(pub_url) or {}
        raw_name = clean_display_name(
            pub_item.get('tvg_name') or pub_item.get('name')
            or (rejected.get(pub_url) or {}).get('name') or pub_url
        ) or pub_url
        raw_key = canonical_key(group_display_name(raw_name) or raw_name)
        if not raw_key or raw_key in published_final_by_raw_key:
            continue
        published_base = group_display_name(pub_name) or pub_name
        published_final_by_raw_key[raw_key] = resolve_name(published_base, name_overrides)
    items = []
    for url, item in by_url.items():
        rejected_info = rejected.get(url, {})
        name = clean_display_name(
            item.get('tvg_name') or item.get('name') or rejected_info.get('name') or url
        ) or url
        in_playlist = url in published
        alive = bool(item.get('alive')) or in_playlist or url in local_alive_urls
        code = '' if in_playlist else str(item.get('reject_reason') or '')
        if not in_playlist and not code and rejected_info.get('reason'):
            code = rejected_code(rejected_info)
        label = '' if in_playlist else (
            REASON_LABELS.get(code) or rejected_info.get('reason') or code or 'Недоступен'
        )
        blocked = any(pattern in url.lower() for pattern in block_patterns) or code == 'geoblock'
        excluded = (
            blocked
            or url in exclude_urls
            or code in ('excluded', 'soft')
            or rejected_info.get('reason') == 'Исключено вручную'
            or canonical_key(name) in excluded_names
        )
        if in_playlist:
            status = 'in_playlist'
        elif blocked:
            status = 'blocked'
        elif excluded:
            status = 'excluded'
        elif alive:
            status = 'alive_parked'
        else:
            status = 'dead'
        base_name = group_display_name(name) or name
        old_resolved_name = resolve_name(base_name, name_overrides)
        resolved_name = old_resolved_name
        # Приоритеты: stream_name_overrides > плейлист/карта > name_overrides
        # от сырой базы. Карта уже несёт resolve_name(), применённый один раз
        # к плейлистной базе, поэтому повторный resolve от сырой базы не делаем:
        # он дважды провёл бы цепочку переименований и увёл бы имя из группы.
        if in_playlist and published_name_by_url.get(url):
            # База группы — имя из плейлиста (результат переименований сборки),
            # а не сырое known-имя; сырое имя остаётся в поле name для поиска.
            published_base = (
                group_display_name(published_name_by_url[url])
                or published_name_by_url[url]
            )
            resolved_name = resolve_name(published_base, name_overrides)
        elif not in_playlist:
            mapped_name = published_final_by_raw_key.get(canonical_key(base_name))
            if mapped_name:
                resolved_name = mapped_name
        if canonical_key(resolved_name) != canonical_key(old_resolved_name):
            # Плейлист/карта заменили старое resolved-имя: оно уходит в чип «слито».
            merged_from = old_resolved_name
        elif canonical_key(resolved_name) != canonical_key(base_name):
            merged_from = base_name
        else:
            merged_from = ''
        custom_name = stream_names.get(url, '')
        if custom_name:
            # Поток перенесён в другой канал вручную (rename-stream).
            resolved_name = custom_name
            merged_from = ''
        base_name = resolved_name
        blacklisted = is_blacklisted_channel(name, base_name, excluded_names)
        items.append({
            'url': url,
            'name': name,
            'groupName': base_name,
            'groupKey': canonical_key(base_name),
            'mergedFrom': merged_from,
            'group': published[url]['group'] if in_playlist else '',
            'tvgId': item.get('tvg_id') or rejected_info.get('tvgId') or '',
            'source': item.get('source') or rejected_info.get('source') or '',
            'host': urlparse(url).netloc,
            'alive': alive,
            'reason': code,
            'reasonLabel': label,
            'status': status,
            'statusLabel': STATUS_LABELS.get(status, status),
            'excluded': excluded,
            'blacklisted': blacklisted,
            'blocked': blocked,
            'inPlaylist': in_playlist,
            'epg': bool(item.get('epg_id')),
            'epgId': (
                item.get('epg_id')
                or rejected_info.get('tvgId')
                or (published[url].get('tvgId') if in_playlist else '')
                or ''
            ),
            'shift': stream_has_shift(url, name, int(item.get('tvg_shift', 0) or 0)),
            'ext': stream_extension(url),
            'lastSeen': item.get('last_seen') or rejected_info.get('lastSeen') or '',
            'monitorScore': float(item.get('monitor_score', 0) or 0),
            'softExcluded': url in soft_urls,
            'localAlive': url in local_alive_urls,
            'preferredRank': preferred_rank.get(url),
            'customName': stream_names.get(url, ''),
        })
    items.sort(key=lambda entry: (
        entry['name'].lower(), not entry['inPlaylist'], not entry['alive'], entry['url'],
    ))
    prepared = [
        prepare_item_search(
            entry['name'], entry['groupName'], entry['url'], entry['tvgId'],
            entry.get('mergedFrom', ''),
        )
        for entry in items
    ]

    def _facet(key: str, seq: list | None = None) -> dict:
        counts: dict[str, int] = {}
        for entry in (items if seq is None else seq):
            counts[str(entry[key])] = counts.get(str(entry[key]), 0) + 1
        return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))

    facets = {
        'status': _facet('status'),
        'reason': _facet('reason'),
        'source': dict(list(_facet('source').items())[:80]),
        'group': _facet('group', [entry for entry in items if entry['group']]),
        'ext': _facet('ext'),
        'epg': _facet('epg'),
        'shift': _facet('shift'),
    }
    reason_labels: dict[str, str] = {}
    for entry in items:
        if entry['reason']:
            reason_labels[entry['reason']] = entry['reasonLabel']
    groups_by_key: dict[str, dict] = {}
    for entry in items:
        group_entry = groups_by_key.setdefault(entry['groupKey'], {
            'name': entry['groupName'], 'streams': [], 'inPlaylist': 0,
            'alive': 0, 'dead': 0, 'blacklisted': False, 'mergedFrom': set(),
        })
        group_entry['streams'].append(entry)
        group_entry['inPlaylist'] += bool(entry['inPlaylist'])
        group_entry['alive'] += bool(entry['alive'])
        group_entry['dead'] += 0 if entry['alive'] else 1
        group_entry['blacklisted'] = group_entry['blacklisted'] or entry['blacklisted']
        if entry.get('mergedFrom'):
            group_entry['mergedFrom'].add(entry['mergedFrom'])
    groups_index = []
    for group_entry in groups_by_key.values():
        group_entry['streams'].sort(key=lambda s: (
            s.get('preferredRank') if s.get('preferredRank') is not None else 9999,
            not s['inPlaylist'], not s['alive'], s['url'],
        ))
        groups_index.append({
            'name': group_entry['name'],
            'streams': group_entry['streams'],
            'total': len(group_entry['streams']),
            'inPlaylist': group_entry['inPlaylist'],
            'alive': group_entry['alive'],
            'dead': group_entry['dead'],
            'blacklisted': group_entry['blacklisted'],
            'mergedFrom': sorted(group_entry['mergedFrom']),
        })
    with _streams_lock:
        _streams_cache.update({
            'at': time.time(), 'items': items, 'origin': origin,
            'prepared': prepared, 'facets': facets,
            'reasonLabels': reason_labels, 'groupsIndex': groups_index,
        })
    return _streams_cache


_epg_cache: dict = {'at': 0.0, 'programs': {}}
_epg_lock = threading.Lock()
_epg_building = threading.Event()
_epg_building.set()
_EPG_TTL = 600
EPG_CACHE_DIR = ROOT / '.epg-cache'


def xmltv_time(value: str) -> datetime | None:
    value = (value or '').strip()
    for fmt in ('%Y%m%d%H%M%S %z', '%Y%m%d%H%M%S'):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def epg_file(force: bool = False) -> Path:
    """Скачивает EPG в кэш на диске (на 6 часов) и возвращает путь."""
    EPG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = EPG_CACHE_DIR / 'panel-epg.xml.gz'
    if path.exists() and not force and time.time() - path.stat().st_mtime < 6 * 3600:
        return path
    settings = load_settings()
    sources = [
        str(item) for item in [
            settings.get('epg_url', ''), *settings.get('extra_epg_urls', []),
        ] if item
    ]
    error: Exception | None = None
    for source in sources:
        for _attempt in range(2):
            temp = path.with_suffix('.part')
            try:
                request = Request(source, headers={'User-Agent': 'Mozilla/5.0'})
                with urlopen(request, timeout=120) as response, temp.open('wb') as out:
                    shutil.copyfileobj(response, out)
                temp.replace(path)
                return path
            except Exception as exc:  # noqa: BLE001
                error = exc
                temp.unlink(missing_ok=True)
    if path.exists():
        return path
    raise ValueError(f'EPG недоступен: {error}')


def load_epg_programs(force: bool = False) -> dict:
    """Программы передач и индекс имён EPG-каналов."""
    while True:
        with _epg_lock:
            if not force and _epg_cache['programs'] and time.time() - _epg_cache['at'] < _EPG_TTL:
                return _epg_cache
            if _epg_building.is_set():
                _epg_building.clear()
                builder = True
            else:
                builder = False
        if not builder:
            _epg_building.wait(timeout=600)
            continue
        try:
            import xml.etree.ElementTree as ET

            path = epg_file(force)
            now = datetime.now(timezone.utc)
            window_start = now - timedelta(hours=3)
            window_end = now + timedelta(hours=12)
            programs: dict[str, list[tuple]] = {}
            names_by_id: dict[str, list[str]] = {}
            root = None
            seen = 0
            with gzip.open(path, 'rb') as source:
                for event, element in ET.iterparse(source, events=('start', 'end')):
                    if event == 'start':
                        if root is None:
                            root = element
                        continue
                    seen += 1
                    if seen % 5000 == 0 and root is not None:
                        root.clear()
                    if element.tag == 'channel':
                        channel_id = element.get('id', '')
                        for node in element.findall('display-name'):
                            norm = normalize(fold_homoglyphs((node.text or '').strip()))
                            if channel_id and norm:
                                names_by_id.setdefault(channel_id, []).append(norm)
                        element.clear()
                        continue
                    if element.tag != 'programme':
                        continue
                    channel = element.get('channel', '')
                    start = xmltv_time(element.get('start', ''))
                    stop = xmltv_time(element.get('stop', ''))
                    title_node = element.find('title')
                    title = (title_node.text or '').strip() if title_node is not None else ''
                    element.clear()
                    if not channel or not start or not stop or not title:
                        continue
                    if stop < window_start or start > window_end:
                        continue
                    programs.setdefault(channel, []).append((start, stop, title))
            for entries in programs.values():
                entries.sort()
            name_index: dict[str, list[str]] = {}
            token_index: dict[str, set[str]] = {}
            for channel_id, names in names_by_id.items():
                for norm in names:
                    name_index.setdefault(norm, []).append(channel_id)
                    for token in norm.split():
                        if len(token) >= 3:
                            token_index.setdefault(token, set()).add(channel_id)
            with _epg_lock:
                _epg_cache.update({
                    'at': time.time(),
                    'programs': programs,
                    'names': name_index,
                    'tokens': {key: sorted(value) for key, value in token_index.items()},
                    'namesById': names_by_id,
                })
            log(f'EPG панели: программы для {len(programs)} каналов, имён {len(name_index)}')
            return _epg_cache
        finally:
            _epg_building.set()


def resolve_epg_name(name: str, cache: dict) -> str:
    """Ищет channel id по имени канала: точное совпадение, затем все слова."""
    norm = normalize(fold_homoglyphs(name))
    if not norm:
        return ''
    exact = (cache.get('names') or {}).get(norm)
    if exact:
        return exact[0]
    tokens = [token for token in norm.split() if len(token) >= 3]
    if not tokens:
        return ''
    tokens_index = cache.get('tokens') or {}
    candidates: set[str] | None = None
    for token in tokens:
        ids = set(tokens_index.get(token) or [])
        if not ids:
            return ''
        candidates = ids if candidates is None else candidates & ids
        if not candidates:
            return ''
    names_by_id = cache.get('namesById') or {}
    best: dict[str, int] = {}
    for channel_id in candidates or ():
        for candidate in names_by_id.get(channel_id, []):
            candidate_tokens = candidate.split()
            if all(token in candidate_tokens for token in tokens):
                extra = len(candidate_tokens) - len(tokens)
                best[channel_id] = min(best.get(channel_id, extra), extra)
    ranked = sorted((extra, channel_id) for channel_id, extra in best.items())
    if not ranked:
        return ''
    if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
        return ''  # неоднозначно — лучше не угадывать
    return ranked[0][1]


def epg_now(ids: list[str], names: list[str] | None = None, force: bool = False) -> dict:
    """Текущая (или ближайшая) передача для запрошенных channel id и имён."""
    settings = load_settings()
    offset = timedelta(minutes=int(settings.get('epg_offset_minutes', 0) or 0))
    cache = load_epg_programs(force)
    programs = cache['programs']
    now = datetime.now(timezone.utc)

    def info(channel_id: str) -> dict | None:
        entries = programs.get(channel_id) or []
        if not entries:
            return None
        shifted = [(start + offset, stop + offset, title) for start, stop, title in entries]
        current = next(((s, e, t) for s, e, t in shifted if s <= now <= e), None)
        upcoming = next(((s, e, t) for s, e, t in shifted if s > now), None)
        chosen = current or upcoming
        if not chosen:
            return None
        start, stop, title = chosen
        return {
            'title': title,
            'start': start.isoformat(),
            'stop': stop.isoformat(),
            'startLocal': start.astimezone().strftime('%H:%M'),
            'stopLocal': stop.astimezone().strftime('%H:%M'),
            'covering': current is not None,
        }

    items: dict[str, dict] = {}
    for channel_id in ids[:300]:
        value = info(channel_id)
        if value:
            items[channel_id] = value
    name_items: dict[str, dict] = {}
    for name in (names or [])[:300]:
        channel_id = resolve_epg_name(name, cache)
        if not channel_id:
            continue
        value = info(channel_id)
        if value:
            name_items[name] = value
    return {
        'items': items,
        'nameItems': name_items,
        'offsetMinutes': int(offset.total_seconds() // 60),
    }


def resolve_name(name: str, overrides: dict[str, str]) -> str:
    """Проводит имя по цепочке слияний/переименований без зацикливания."""
    seen: set[str] = set()
    current = name
    while True:
        key = canonical_key(current)
        if key in seen or key not in overrides:
            return current
        seen.add(key)
        current = str(overrides[key])


def atomic_write_text(path: Path, text: str, encoding: str = 'utf-8') -> None:
    """Запись через temp + os.replace: читатель никогда не видит обрезанный файл."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f'.{uuid.uuid4().hex}.part')
    try:
        temp.write_text(text, encoding=encoding)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def backup_file(path: Path, reason: str) -> str:
    if not path.exists():
        return ''
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    target = BACKUP_DIR / f'{path.stem}-{stamp}{path.suffix}'
    shutil.copy2(path, target)
    backups = sorted(BACKUP_DIR.glob(f'{path.stem}-*'))
    for old in backups[:-MAX_BACKUPS]:
        old.unlink(missing_ok=True)
    return target.name


def backup_target(name: str) -> Path:
    if 'settings' in name:
        return SETTINGS_PATH
    if 'favorites' in name:
        return FAVORITES_PATH
    if name.startswith('update'):
        return UPDATE_WORKFLOW
    if name.startswith('source_candidates'):
        return CANDIDATES_PATH
    if name.startswith('disabled_sources'):
        return ROOT / 'config' / 'disabled_sources.txt'
    if name.startswith('sources'):
        return SOURCES_PATH
    return ROOT / 'config' / 'disabled_sources.txt'


def append_journal(
    action: str, payload: dict, backup: str, extra_backups: list[str] | None = None
) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        'time': datetime.now(timezone.utc).isoformat(),
        'action': action,
        'payload': payload,
        'backup': backup,
    }
    if extra_backups:
        entry['extraBackups'] = extra_backups
    with JOURNAL_PATH.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + '\n')


def mark_pending(actions: list[str], count: int | None = None) -> None:
    """Запоминает, что настройки изменены, но плейлист ещё не опубликован заново."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    previous = read_pending() or {}
    merged = list(dict.fromkeys([*(previous.get('actions') or []), *actions]))
    total = int(previous.get('count') or 0) + (count if count is not None else len(actions))
    atomic_write_text(
        PENDING_PATH,
        json.dumps(
            {'time': datetime.now(timezone.utc).isoformat(), 'actions': merged, 'count': total},
            ensure_ascii=False,
        ),
    )


def read_pending() -> dict | None:
    if not PENDING_PATH.exists():
        return None
    try:
        return json.loads(PENDING_PATH.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return None


def clear_pending() -> None:
    PENDING_PATH.unlink(missing_ok=True)


def read_local_alive() -> dict[str, datetime]:
    """Свежие подтверждения локальной проверки: url -> когда проверен."""
    if not LOCAL_ALIVE_PATH.exists():
        return {}
    try:
        payload = json.loads(LOCAL_ALIVE_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    entries = payload.get('urls') if isinstance(payload, dict) else payload
    max_age = int(load_settings().get('local_alive_max_age_days', 30))
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
    fresh: dict[str, datetime] = {}
    for url, stamp in (entries or {}).items():
        try:
            seen = datetime.fromisoformat(str(stamp))
        except ValueError:
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        if seen >= cutoff:
            fresh[str(url)] = seen
    return fresh


def record_local_probes(results: list[dict]) -> None:
    """Записывает успешные локальные проверки; неуспешные снимают метку."""
    try:
        current = read_local_alive()
        changed = False
        now = datetime.now(timezone.utc)
        for item in results:
            url = str(item.get('url') or '').strip()
            if not url:
                continue
            if item.get('ok'):
                if url not in current:
                    changed = True
                current[url] = now
            elif url in current:
                del current[url]
                changed = True
        if not changed:
            return
        payload = {'urls': {url: stamp.isoformat() for url, stamp in sorted(current.items())}}
        atomic_write_text(
            LOCAL_ALIVE_PATH,
            json.dumps(payload, ensure_ascii=False, indent=1) + '\n',
        )
        mark_pending(['local-probe'])
    except Exception:  # noqa: BLE001 - диагностика не должна падать из-за учёта
        log('record_local_probes: не удалось записать local_alive')


def settings_match_head() -> bool:
    """Настройки на диске совпадают с опубликованными (HEAD)?"""
    try:
        result = git([
            'diff', '--quiet', 'HEAD', '--',
            'config/settings.json', '.github/workflows/update.yml',
            'config/disabled_sources.txt',
            'config/sources.txt', 'config/source_candidates.txt',
        ])
        return result.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def reconcile_pending() -> dict | None:
    """Снимает устаревшую пометку, если всё уже совпадает с опубликованным."""
    pending = read_pending()
    if pending and settings_match_head():
        clear_pending()
        return None
    return pending


def invalidate_caches() -> None:
    """Сбрасывает кэш опубликованного плейлиста после изменений файлов.

    Кэш индекса потоков не трогаем: его холодная загрузка с GitHub занимает
    десятки секунд, а клиент после сохранения и так запрашивает force=1.
    """
    _playlist_cache.update({'at': 0.0})


def read_journal_entries(limit_lines: int | None = None) -> list[dict]:
    if not JOURNAL_PATH.exists():
        return []
    entries: list[dict] = []
    with JOURNAL_PATH.open('r', encoding='utf-8') as handle:
        lines = deque(handle, maxlen=limit_lines) if limit_lines else handle
        for line in lines:
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                log(f'журнал: пропущена битая строка: {line.strip()[:80]!r}')
    return entries


def read_journal(limit: int = 50) -> list[dict]:
    return read_journal_entries(limit_lines=limit * 3)[-limit:][::-1]


@_git_serialized
def undo_last() -> str:
    entries = read_journal_entries()
    entry = next(
        (item for item in reversed(entries) if item.get('backup') and not item.get('undone')),
        None,
    )
    if entry is None:
        raise ValueError('Нет правок для отмены')
    for name in [entry['backup'], *entry.get('extraBackups', [])]:
        backup = BACKUP_DIR / name
        if not backup.exists():
            raise ValueError(f'Бэкап не найден: {name}')
        target = backup_target(name)
        backup_file(target, 'undo')
        shutil.copy2(backup, target)
    entry['undone'] = True
    atomic_write_text(
        JOURNAL_PATH,
        '\n'.join(json.dumps(item, ensure_ascii=False) for item in entries) + '\n',
    )
    # Отмена могла вернуть настройки ровно к опубликованному состоянию.
    if settings_match_head():
        clear_pending()
    else:
        mark_pending(['undo'])
    return f'Отменено: {entry["action"]}'


def run_selftest() -> tuple[bool, str]:
    result = subprocess.run(
        [sys.executable, '-X', 'utf8', str(ROOT / 'scripts' / 'selftest.py')],
        cwd=ROOT, capture_output=True, text=True, creationflags=NO_WINDOW,
        encoding='utf-8', errors='replace', timeout=120,
    )
    output = ((result.stdout or '') + (result.stderr or '')).strip().splitlines()[-1:] or ['']
    return result.returncode == 0, output[0]


def save_settings(settings: dict, action: str, payload: dict) -> str:
    if _batch is not None:
        _batch['entries'].append({'action': action, 'payload': payload})
        return ''
    backup = backup_file(SETTINGS_PATH, action)
    text = json.dumps(settings, ensure_ascii=False, indent=2) + '\n'
    atomic_write_text(SETTINGS_PATH, text)
    try:
        ok, summary = run_selftest()
    except Exception as error:  # noqa: BLE001 - таймаут/падение selftest тоже откатываем
        if backup:
            shutil.copy2(BACKUP_DIR / backup, SETTINGS_PATH)
        raise ValueError(f'selftest не завершился, изменения отменены: {error}') from error
    if not ok:
        if backup:
            shutil.copy2(BACKUP_DIR / backup, SETTINGS_PATH)
        raise ValueError(f'selftest не прошёл, изменения отменены: {summary}')
    append_journal(action, payload, backup)
    if action != 'settings-update':
        mark_pending([action])
    return backup


def save_text(path: Path, text: str, action: str, payload: dict) -> str:
    if _batch is not None:
        if path.name == 'disabled_sources.txt':
            _batch['disabled'] = text
        _batch['entries'].append({'action': action, 'payload': payload})
        return ''
    backup = backup_file(path, action)
    atomic_write_text(path, text)
    append_journal(action, payload, backup)
    mark_pending([action])
    return backup


def unique_append(items: list, value: str) -> None:
    if value not in items:
        items.append(value)


def apply_action(body: dict) -> str:
    action = str(body.get('type', ''))
    settings = load_settings()

    if action == 'exclude':
        names = body.get('names') or [body.get('name', '')]
        for name in [str(item).strip() for item in names if str(item).strip()]:
            unique_append(settings.setdefault('exclude_channels', []), name)
        save_settings(settings, action, {'names': names})
        return f'В чёрном списке: {len(names)}'

    if action == 'include':
        name = str(body.get('name', '')).strip()
        key = canonical_key(name)
        settings['exclude_channels'] = [
            item for item in settings.get('exclude_channels', [])
            if canonical_key(item) != key
        ]
        settings['exclude_name_contains'] = [
            item for item in settings.get('exclude_name_contains', [])
            if canonical_key(item) != key
        ]
        save_settings(settings, action, {'name': name})
        return f'Возвращено: {name}'

    if action in ('merge', 'rename'):
        source = str(body.get('from') or body.get('name') or '').strip()
        target = str(body.get('into') or body.get('to') or '').strip()
        if not source or not target:
            raise ValueError('Нужны исходное и новое названия')
        settings.setdefault('name_overrides', {})[canonical_key(source)] = target
        save_settings(settings, action, {'from': source, 'to': target})
        return f'{source} → {target}'

    if action == 'category':
        name = str(body.get('name', '')).strip()
        # «Без категории» = пустая строка: различаем отсутствие ключа
        # (payload.get('category') is None) и явный category="".
        if body.get('category') is not None:
            raw_group = body.get('category')
        else:
            raw_group = body.get('group')
        if not name or raw_group is None:
            raise ValueError('Нужны канал и категория')
        group = str(raw_group).strip()
        settings.setdefault('category_exact_names', {})[name] = group
        save_settings(settings, action, {'name': name, 'group': group})
        return f'{name} → {group}' if group else f'{name} → без категории'

    if action == 'prefer':
        name = str(body.get('name', '')).strip()
        index = int(body.get('index', 1))
        chosen = str(body.get('url', '')).strip()
        if not chosen:
            cached = fetch_playlist()
            candidates = [c for c in cached['channels'] if canonical_key(c['name']) == canonical_key(name)]
            urls = [url for channel in candidates for url in channel['streams']]
            if len(urls) < index:
                raise ValueError(f'У канала {name} только {len(urls)} потоков')
            chosen = urls[index - 1]
        preferred = [item for item in settings.get('preferred_stream_urls', []) if item != chosen]
        preferred.insert(0, chosen)
        settings['preferred_stream_urls'] = preferred
        save_settings(settings, action, {'name': name, 'index': index, 'url': chosen})
        return f'Первым: {name} → поток {index}'

    if action == 'block-url':
        pattern = str(body.get('pattern', '')).strip()
        if not pattern:
            raise ValueError('Нужен домен или URL')
        unique_append(settings.setdefault('url_block_patterns', []), pattern)
        save_settings(settings, action, {'pattern': pattern})
        return f'Заблокирован источник: {pattern}'

    if action == 'unblock-url':
        pattern = str(body.get('pattern', '')).strip()
        patterns = [str(item) for item in settings.get('url_block_patterns', [])]
        if pattern not in patterns:
            raise ValueError('Такой блокировки нет')
        settings['url_block_patterns'] = [item for item in patterns if item != pattern]
        save_settings(settings, action, {'pattern': pattern})
        return f'Блокировка снята: {pattern}'

    if action == 'category-create':
        name = str(body.get('name', '')).strip()
        if not name:
            raise ValueError('Нужно имя категории')
        order = settings.setdefault('category_order', [])
        if name not in order:
            # «Разное» должна оставаться последней категорией.
            if 'Разное' in order:
                order.insert(order.index('Разное'), name)
            else:
                order.append(name)
        save_settings(settings, action, {'name': name})
        return f'Категория создана: {name}'

    if action == 'category-rename':
        old = str(body.get('from', '')).strip()
        new = str(body.get('to', '')).strip()
        if not old or not new:
            raise ValueError('Нужны старое и новое имена')
        settings['category_order'] = [
            new if item == old else item for item in settings.get('category_order', [])
        ]
        for key, value in list(settings.items()):
            if isinstance(value, str) and value == old:
                settings[key] = new
            elif isinstance(value, list) and value and all(isinstance(x, str) for x in value):
                settings[key] = [new if x == old else x for x in value]
            elif isinstance(value, dict):
                renamed = {}
                for k, v in value.items():
                    if k == old:
                        k = new
                    if isinstance(v, str) and v == old:
                        v = new
                    renamed[k] = v
                settings[key] = renamed
        save_settings(settings, action, {'from': old, 'to': new})
        return f'{old} → {new}'

    if action == 'category-order':
        order = [str(item) for item in body.get('order', []) if str(item).strip()]
        if not order:
            raise ValueError('Пустой порядок категорий')
        settings['category_order'] = order
        save_settings(settings, action, {'order': order})
        return 'Порядок категорий сохранён'

    if action == 'channel-order':
        raw_names = body.get('names')
        if not isinstance(raw_names, list):
            raise ValueError('Нужен список имён каналов')
        if len(raw_names) > 3000:
            raise ValueError('Слишком длинный список каналов')
        visible: list[str] = []
        visible_keys: set[str] = set()
        for item in raw_names:
            if not isinstance(item, str):
                raise ValueError('Имена каналов должны быть строками')
            clean = item.strip()
            if not clean:
                continue
            key = canonical_key(clean)
            if key and key not in visible_keys:
                visible_keys.add(key)
                visible.append(clean)
        if not visible:
            raise ValueError('Пустой порядок каналов')
        old_order = settings.get('channel_order', [])
        if not isinstance(old_order, list):
            old_order = []
        result: list[str] = []
        seen_keys: set[str] = set()
        inserted = False
        for old_name in old_order:
            if not isinstance(old_name, str) or not old_name.strip():
                continue
            old_key = canonical_key(old_name)
            if not old_key or old_key in seen_keys:
                continue
            seen_keys.add(old_key)
            if old_key in visible_keys:
                if not inserted:
                    result.extend(visible)
                    inserted = True
                continue
            result.append(old_name.strip())
        if not inserted:
            result.extend(visible)
        settings['channel_order'] = result
        save_settings(settings, action, {'names': visible})
        return 'Порядок каналов сохранён'

    if action == 'channel-order-reset':
        settings['channel_order'] = []
        save_settings(settings, action, {'names': []})
        return 'Ручной порядок каналов сброшен'

    if action == 'source-toggle':
        source = str(body.get('source', '')).strip()
        disabled_path = ROOT / 'config' / 'disabled_sources.txt'
        if _batch is not None and _batch.get('disabled') is not None:
            current_text = _batch['disabled']
        elif disabled_path.exists():
            current_text = disabled_path.read_text(encoding='utf-8')
        else:
            current_text = ''
        lines = [
            line for line in current_text.splitlines()
            if line.strip() and not line.startswith('#')
        ]
        if body.get('enabled'):
            lines = [line for line in lines if line != source]
        else:
            unique_append(lines, source)
        save_text(
            disabled_path, '# Источники, отключённые вручную\n' + '\n'.join(lines) + '\n',
            action, {'source': source, 'enabled': bool(body.get('enabled'))},
        )
        return f'Источник {"включён" if body.get("enabled") else "отключён"}'

    if action == 'force-include':
        urls = body.get('urls') or [body.get('url')]
        urls = [str(item).strip() for item in urls if str(item).strip()]
        name = str(body.get('name', '')).strip()
        if not urls:
            raise ValueError('Нужен URL потока')
        for url in urls:
            unique_append(settings.setdefault('force_include_urls', []), url)
            settings['exclude_urls'] = [
                item for item in settings.get('exclude_urls', []) if item != url
            ]
        if name:
            key = canonical_key(name)
            settings['exclude_channels'] = [
                item for item in settings.get('exclude_channels', [])
                if canonical_key(item) != key
            ]
            settings['exclude_name_contains'] = [
                item for item in settings.get('exclude_name_contains', [])
                if canonical_key(item) != key
            ]
        save_settings(settings, action, {'urls': urls, 'name': name})
        return f'Возвращено в плейлист: {len(urls)}'

    if action == 'exclude-url':
        urls = body.get('urls') or [body.get('url', '')]
        urls = [str(item).strip() for item in urls if str(item).strip()]
        if not urls:
            raise ValueError('Нужен URL потока')
        for url in urls:
            unique_append(settings.setdefault('exclude_urls', []), url)
            settings['force_include_urls'] = [
                item for item in settings.get('force_include_urls', []) if item != url
            ]
        save_settings(settings, action, {'urls': urls})
        return f'URL в чёрном списке: {len(urls)}'

    if action == 'undo':
        if _batch is not None:
            raise ValueError('Отмену нельзя добавить в черновик')
        return undo_last()

    if action == 'settings-update':
        workflow_text = UPDATE_WORKFLOW.read_text(encoding='utf-8')
        if SCHEDULE_START not in workflow_text or SCHEDULE_END not in workflow_text:
            raise ValueError('В update.yml нет маркеров расписания PANEL-SCHEDULE')
        times = sorted({str(item).strip() for item in body.get('schedule', []) if str(item).strip()})
        if not times:
            raise ValueError('Нужно хотя бы одно время обновления')
        cron_lines(times)  # проверка формата
        refresh = int(body.get('refreshHours', settings.get('refresh_hours', 3)))
        if not 1 <= refresh <= 24:
            raise ValueError('refresh_hours должен быть от 1 до 24')
        settings['update_schedule_msk'] = times
        settings['refresh_hours'] = refresh
        save_settings(settings, action, {'schedule': times, 'refreshHours': refresh})
        write_schedule(times)
        return 'Расписание сохранено'

    if action == 'settings-update-epg':
        epg_url = str(body.get('epgUrl', '')).strip()
        extras = [str(item).strip() for item in body.get('extraEpgUrls', []) if str(item).strip()]
        for url in [epg_url, *extras]:
            if not url.startswith(('http://', 'https://')):
                raise ValueError(f'Неверный URL EPG: {url}')
        offset = int(body.get('epgOffsetMinutes', 0))
        if not -720 <= offset <= 720:
            raise ValueError('Сдвиг EPG: от -720 до 720 минут')
        settings['epg_url'] = epg_url
        settings['extra_epg_urls'] = extras
        settings['include_epg_in_header'] = bool(body.get('includeEpgInHeader', False))
        settings['epg_offset_minutes'] = offset
        settings['epg_use_for_names'] = bool(body.get('epgUseForNames', True))
        save_settings(settings, action, {
            'epgUrl': epg_url, 'extraEpgUrls': extras, 'offset': offset,
            'includeHeader': settings['include_epg_in_header'],
            'useForNames': settings['epg_use_for_names'],
        })
        return 'Настройки EPG сохранены'

    if action == 'settings-update-logos':
        logo = str(body.get('logoSource', 'auto')).lower()
        if logo not in ('auto', 'epg', 'playlist'):
            raise ValueError('logoSource: auto, epg или playlist')
        settings['logo_source'] = logo
        settings['logo_enabled'] = bool(body.get('logoEnabled', True))
        settings['logo_preview'] = bool(body.get('logoPreview', True))
        overrides = {
            str(name): str(url).strip()
            for name, url in (body.get('logoOverrides') or {}).items()
            if str(url).strip()
        }
        settings['logo_overrides'] = overrides
        save_settings(settings, action, {
            'logoSource': logo, 'logoEnabled': settings['logo_enabled'],
            'logoPreview': settings['logo_preview'], 'overrides': len(overrides),
        })
        return 'Настройки логотипов сохранены'

    if action in ('soft-exclude-url', 'soft-include-url'):
        urls = body.get('urls') or [body.get('url')]
        urls = [str(item).strip() for item in urls if str(item).strip()]
        if not urls:
            raise ValueError('Нужен URL потока')
        soft = [str(item) for item in settings.get('soft_exclude_urls', [])]
        if action == 'soft-exclude-url':
            for url in urls:
                unique_append(soft, url)
                settings['force_include_urls'] = [
                    item for item in settings.get('force_include_urls', []) if item != url
                ]
        else:
            soft = [item for item in soft if item not in urls]
            settings['exclude_urls'] = [
                item for item in settings.get('exclude_urls', []) if item not in urls
            ]
        settings['soft_exclude_urls'] = soft
        save_settings(settings, action, {'urls': urls})
        return f'{"Скрыто" if action == "soft-exclude-url" else "Возвращено"}: {len(urls)}'

    if action == 'reorder-streams':
        urls = [str(item).strip() for item in body.get('urls', []) if str(item).strip()]
        if not urls:
            raise ValueError('Нужен порядок URL')
        preferred = [
            str(item) for item in settings.get('preferred_stream_urls', [])
            if item not in urls
        ]
        settings['preferred_stream_urls'] = urls + preferred
        save_settings(settings, action, {'urls': urls})
        return f'Порядок сохранён: {len(urls)} потоков'

    if action == 'logo-override':
        name = str(body.get('name', '')).strip()
        logo = str(body.get('logo', '')).strip()
        if not name:
            raise ValueError('Нужно имя канала')
        overrides = {
            key: value for key, value in (settings.get('logo_overrides') or {}).items()
            if key != name
        }
        if logo:
            overrides[name] = logo
        settings['logo_overrides'] = overrides
        save_settings(settings, action, {'name': name, 'logo': logo})
        return f'Логотип {"сохранён" if logo else "сброшен"}: {name}'

    if action == 'rename-stream':
        url = str(body.get('url', '')).strip()
        name = str(body.get('name', '')).strip()
        if not url:
            raise ValueError('Нужен URL потока')
        overrides = dict(settings.get('stream_name_overrides') or {})
        if name:
            overrides[url] = name
        else:
            overrides.pop(url, None)
        settings['stream_name_overrides'] = overrides
        save_settings(settings, action, {'url': url, 'name': name})
        return f'Поток переименован: {name}' if name else 'Переименование потока снято'

    if action == 'add-stream':
        url = str(body.get('url', '')).strip()
        name = str(body.get('name', '')).strip()
        group = str(body.get('group', '') or '').strip()
        tvg_id = str(body.get('tvgId') or body.get('tvg-id') or '').strip()
        referrer = str(body.get('referrer', '') or '').strip()
        user_agent = str(body.get('userAgent', '') or '').strip()
        parsed_url = urlparse(url)
        if (
            parsed_url.scheme.lower() not in ('http', 'https')
            or not parsed_url.netloc
            or any(char.isspace() for char in url)
        ):
            raise ValueError('Нужен URL http/https')
        if not name:
            raise ValueError('Нужно имя канала')

        def safe_attr(value: str) -> str:
            return value.replace('\r', ' ').replace('\n', ' ').replace('"', "'")

        favorites_text = (
            FAVORITES_PATH.read_text(encoding='utf-8')
            if FAVORITES_PATH.exists() else ''
        )
        pending_append = (
            (_batch.get('favoritesAppend', '') or '') if _batch is not None else ''
        )
        existing_lines = {
            line.strip()
            for line in (favorites_text + '\n' + pending_append).splitlines()
        }
        if url in existing_lines:
            return f'Уже добавлен: {name}'

        display_name = name.replace('\r', ' ').replace('\n', ' ')
        lines = [
            f'#EXTINF:-1 group-title="{safe_attr(group or "Разное")}" '
            f'tvg-id="{safe_attr(tvg_id)}" '
            f'tvg-name="{safe_attr(display_name)}",{display_name}'
        ]
        if referrer:
            lines.append(
                f'#EXTVLCOPT:http-referrer={referrer.replace(chr(13), " ").replace(chr(10), " ")}'
            )
        if user_agent:
            lines.append(
                f'#EXTVLCOPT:http-user-agent={user_agent.replace(chr(13), " ").replace(chr(10), " ")}'
            )
        lines.append(url)
        append_text = '\n'.join(lines) + '\n'
        payload = {'name': name, 'url': url}
        if _batch is not None:
            buffered = _batch.get('favoritesAppend', '') or ''
            if buffered and not buffered.endswith('\n'):
                buffered += '\n'
            _batch['favoritesAppend'] = buffered + append_text
            _batch['entries'].append({'action': action, 'payload': payload})
            return f'Добавлено: {name}'

        backup = backup_file(FAVORITES_PATH, 'add-stream')
        if favorites_text.strip():
            base_text = favorites_text
            if not base_text.endswith('\n'):
                base_text += '\n'
        else:
            base_text = '#EXTM3U\n'
        atomic_write_text(FAVORITES_PATH, base_text + append_text)
        append_journal('add-stream', payload, backup)
        mark_pending(['add-stream'])
        return f'Добавлено: {name}'

    if action in ('candidate-add', 'source-add'):
        url = str(body.get('url', '')).strip()
        parsed_url = urlparse(url)
        if (
            parsed_url.scheme.lower() not in ('http', 'https')
            or not parsed_url.netloc
            or any(char.isspace() for char in url)
        ):
            raise ValueError('Нужен URL http/https')
        if action == 'candidate-add':
            target_path = CANDIDATES_PATH
            buffer_key = 'candidatesAppend'
        else:
            target_path = SOURCES_PATH
            buffer_key = 'sourcesAppend'
        existing_text = (
            target_path.read_text(encoding='utf-8')
            if target_path.exists() else ''
        )
        pending_append = (
            (_batch.get(buffer_key, '') or '') if _batch is not None else ''
        )
        existing_lines = {
            line.strip()
            for line in (existing_text + '\n' + pending_append).splitlines()
            if line.strip() and not line.strip().startswith('#')
        }
        if url in existing_lines:
            return f'Уже есть: {url}'
        payload = {'url': url}
        if _batch is not None:
            buffered = _batch.get(buffer_key, '') or ''
            if buffered and not buffered.endswith('\n'):
                buffered += '\n'
            _batch[buffer_key] = buffered + url + '\n'
            _batch['entries'].append({'action': action, 'payload': payload})
            return f'Добавлено: {url}'
        backup = backup_file(target_path, action)
        base_text = existing_text
        if base_text and not base_text.endswith('\n'):
            base_text += '\n'
        atomic_write_text(target_path, base_text + url + '\n')
        append_journal(action, payload, backup)
        mark_pending([action])
        return f'Добавлено: {url}'

    raise ValueError(f'Неизвестное действие: {action}')


def git(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['git', *args], cwd=ROOT, capture_output=True, text=True,
        creationflags=NO_WINDOW,
        encoding='utf-8', errors='replace', timeout=120,
    )


_await_cache: dict = {'at': 0.0, 'value': False, 'key': ''}


def awaiting_build(header: str) -> bool:
    """Настройки в git уже новее опубликованного плейлиста: сборка ещё не применила их."""
    match = re.search(r'Generated (\S+)', header or '')
    if not match:
        return False
    stamp = match.group(1)
    now = time.time()
    if _await_cache['key'] == stamp and now - _await_cache['at'] < 20:
        return bool(_await_cache['value'])
    try:
        generated = datetime.fromisoformat(stamp).timestamp()
        result = git(['log', '-1', '--format=%ct', '--', 'config/settings.json'])
        committed = int((result.stdout or '').strip() or 0)
    except Exception:  # noqa: BLE001 - git недоступен/таймаут: просто не бирюзовая стадия
        return False
    value = committed > generated + 10
    _await_cache.update({'at': now, 'value': value, 'key': stamp})
    return value


_git_summary_cache: dict = {'at': 0.0, 'data': None}


def git_summary(force: bool = False) -> dict:
    now = time.time()
    if not force and _git_summary_cache['data'] is not None and now - _git_summary_cache['at'] < 10:
        return dict(_git_summary_cache['data'])
    status = git(['status', '--short'])
    diff = git(['diff', '--stat'])
    data = {
        'dirty': bool(status.stdout.strip()),
        'status': status.stdout.strip(),
        'stat': diff.stdout.strip(),
    }
    _git_summary_cache.update({'at': now, 'data': data})
    return dict(data)


@_git_serialized
def publish(message: str) -> str:
    if not message.strip():
        message = 'chore: panel update'
    git(['add', '-A'])
    staged = git(['diff', '--cached', '--quiet'])
    if staged.returncode == 0:
        clear_pending()
        return 'Нет изменений для публикации'
    commit = git(['commit', '-m', message])
    if commit.returncode != 0:
        raise ValueError(commit.stderr.strip() or 'commit не удался')
    pull = git(['pull', '--rebase', '--autostash', 'origin', 'main'])
    if pull.returncode != 0:
        git(['rebase', '--abort'])
        raise ValueError(pull.stderr.strip() or 'pull --rebase не удался')
    helper = Path(sys.executable).with_name('pythonw.exe')
    push = subprocess.run(
        ['git', '-c', f'credential.helper=!{helper} E:/tmp/gitcred.py', 'push', 'origin', 'HEAD:main'],
        cwd=ROOT, capture_output=True, text=True, creationflags=NO_WINDOW,
        encoding='utf-8', errors='replace', timeout=180,
    )
    if push.returncode != 0:
        raise ValueError(push.stderr.strip() or 'push не удался')
    clear_pending()
    return 'Опубликовано'


@_git_serialized
def run_build(no_probe: bool = True) -> dict:
    command = [sys.executable, '-X', 'utf8', str(ROOT / 'scripts' / 'build.py')]
    if no_probe:
        command.append('--no-probe')
    started = time.time()
    result = subprocess.run(
        command, cwd=ROOT, capture_output=True, text=True, creationflags=NO_WINDOW,
        encoding='utf-8', errors='replace', timeout=3600,
    )
    output = ((result.stdout or '') + (result.stderr or '')).splitlines()
    return {
        'ok': result.returncode == 0,
        'seconds': round(time.time() - started),
        'tail': output[-25:],
    }


PLAYER_PATHS = {
    'vlc': [
        r'C:\Program Files\VideoLAN\VLC\vlc.exe',
        r'C:\Program Files (x86)\VideoLAN\VLC\vlc.exe',
    ],
    'mpv': [
        r'C:\Program Files\mpv\mpv.exe',
        r'C:\Program Files\mpv.net\mpv.net.exe',
        r'C:\Program Files (x86)\mpv\mpv.exe',
    ],
}


def resolve_player(name: str) -> str:
    """Ищет плеер в PATH и по стандартным путям Windows."""
    found = shutil.which(name)
    if found:
        return found
    for candidate in PLAYER_PATHS.get(name, []):
        if Path(candidate).exists():
            return candidate
    return ''


def available_players() -> dict:
    return {name: resolve_player(name) for name in ('vlc', 'mpv')}


def cron_lines(times: list[str]) -> list[str]:
    """Переводит времена МСК в UTC-строки cron (по одной на минуту)."""
    by_minute: dict[int, set[int]] = {}
    for item in times:
        match = re.fullmatch(r'(\d{1,2}):(\d{2})', str(item).strip())
        if not match:
            raise ValueError(f'Неверное время: {item}')
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour > 23 or minute > 59:
            raise ValueError(f'Неверное время: {item}')
        total = (hour * 60 + minute - 180) % (24 * 60)
        by_minute.setdefault(total % 60, set()).add(total // 60)
    return [
        f"- cron: '{minute} {','.join(str(h) for h in sorted(hours))} * * *'"
        for minute, hours in sorted(by_minute.items())
    ]


def write_schedule(times: list[str]) -> None:
    text = UPDATE_WORKFLOW.read_text(encoding='utf-8')
    if SCHEDULE_START not in text or SCHEDULE_END not in text:
        raise ValueError('В update.yml нет маркеров расписания PANEL-SCHEDULE')
    block = '\n'.join([
        SCHEDULE_START,
        f'    # {", ".join(times)} МСК (UTC+3)',
        *[f'    {line}' for line in cron_lines(times)],
        f'    {SCHEDULE_END}',
    ])
    pattern = re.compile(
        re.escape(SCHEDULE_START) + r'.*?' + re.escape(SCHEDULE_END), re.S
    )
    if _batch is not None:
        _batch['schedule'] = times
        _batch['entries'].append({'action': 'schedule', 'payload': {'times': times}})
        return
    backup = backup_file(UPDATE_WORKFLOW, 'schedule')
    atomic_write_text(UPDATE_WORKFLOW, pattern.sub(block, text, count=1))
    append_journal('schedule', {'times': times}, backup)
    mark_pending(['schedule'])


_batch_lock = threading.RLock()


def apply_batch(actions: list[dict]) -> str:
    with _batch_lock:
        return _apply_batch(actions)


def _apply_batch(actions: list[dict]) -> str:
    """Применяет все действия к одной копии настроек и сохраняет один раз."""
    global _batch
    actions = [item for item in actions if isinstance(item, dict) and item.get('type')]
    if not actions:
        raise ValueError('Пустой черновик')
    _batch = {
        'settings': json.loads(SETTINGS_PATH.read_text(encoding='utf-8')),
        'entries': [],
        'schedule': None,
        'disabled': None,
        'favoritesAppend': '',
        'candidatesAppend': '',
        'sourcesAppend': '',
        'messages': [],
    }
    try:
        for item in actions:
            _batch['messages'].append(apply_action(dict(item)))
        entries = _batch['entries']
        settings = _batch['settings']
        backup = backup_file(SETTINGS_PATH, 'batch')
        atomic_write_text(
            SETTINGS_PATH,
            json.dumps(settings, ensure_ascii=False, indent=2) + '\n',
        )
        try:
            ok, summary = run_selftest()
        except Exception as error:  # noqa: BLE001
            if backup:
                shutil.copy2(BACKUP_DIR / backup, SETTINGS_PATH)
            raise ValueError(f'selftest не завершился, изменения отменены: {error}') from error
        if not ok:
            if backup:
                shutil.copy2(BACKUP_DIR / backup, SETTINGS_PATH)
            raise ValueError(f'selftest не прошёл, изменения отменены: {summary}')
        extras: list[str] = []
        try:
            if _batch['schedule'] is not None:
                times = _batch['schedule']
                text = UPDATE_WORKFLOW.read_text(encoding='utf-8')
                block = '\n'.join([
                    SCHEDULE_START,
                    f'    # {", ".join(times)} МСК (UTC+3)',
                    *[f'    {line}' for line in cron_lines(times)],
                    f'    {SCHEDULE_END}',
                ])
                pattern = re.compile(
                    re.escape(SCHEDULE_START) + r'.*?' + re.escape(SCHEDULE_END), re.S
                )
                schedule_backup = backup_file(UPDATE_WORKFLOW, 'batch-schedule')
                if schedule_backup:
                    extras.append(schedule_backup)
                atomic_write_text(UPDATE_WORKFLOW, pattern.sub(block, text, count=1))
            if _batch['disabled'] is not None:
                disabled_path = ROOT / 'config' / 'disabled_sources.txt'
                disabled_backup = backup_file(disabled_path, 'batch-source')
                if disabled_backup:
                    extras.append(disabled_backup)
                atomic_write_text(disabled_path, _batch['disabled'])
            if _batch.get('favoritesAppend'):
                favorites_backup = backup_file(FAVORITES_PATH, 'batch-favorites')
                if favorites_backup:
                    extras.append(favorites_backup)
                current_favorites = (
                    FAVORITES_PATH.read_text(encoding='utf-8')
                    if FAVORITES_PATH.exists() else '#EXTM3U\n'
                )
                if current_favorites and not current_favorites.endswith('\n'):
                    current_favorites += '\n'
                favorites_append = _batch['favoritesAppend']
                if not favorites_append.endswith('\n'):
                    favorites_append += '\n'
                atomic_write_text(
                    FAVORITES_PATH, current_favorites + favorites_append
                )
            if _batch.get('candidatesAppend'):
                candidates_backup = backup_file(CANDIDATES_PATH, 'batch-candidate')
                if candidates_backup:
                    extras.append(candidates_backup)
                current_candidates = (
                    CANDIDATES_PATH.read_text(encoding='utf-8')
                    if CANDIDATES_PATH.exists() else ''
                )
                if current_candidates and not current_candidates.endswith('\n'):
                    current_candidates += '\n'
                candidates_append = _batch['candidatesAppend']
                if not candidates_append.endswith('\n'):
                    candidates_append += '\n'
                atomic_write_text(
                    CANDIDATES_PATH, current_candidates + candidates_append
                )
            if _batch.get('sourcesAppend'):
                sources_backup = backup_file(SOURCES_PATH, 'batch-source-add')
                if sources_backup:
                    extras.append(sources_backup)
                current_sources = (
                    SOURCES_PATH.read_text(encoding='utf-8')
                    if SOURCES_PATH.exists() else ''
                )
                if current_sources and not current_sources.endswith('\n'):
                    current_sources += '\n'
                sources_append = _batch['sourcesAppend']
                if not sources_append.endswith('\n'):
                    sources_append += '\n'
                atomic_write_text(
                    SOURCES_PATH, current_sources + sources_append
                )
        except Exception:
            if backup:
                shutil.copy2(BACKUP_DIR / backup, SETTINGS_PATH)
            for name in extras:
                shutil.copy2(BACKUP_DIR / name, backup_target(name))
            raise
        append_journal(
            'batch',
            {'actions': entries, 'messages': _batch['messages']},
            backup,
            extras,
        )
        changed = [entry['action'] for entry in entries if entry['action'] != 'settings-update']
        if changed:
            mark_pending(changed)
        return f'Сохранено действий: {len(entries)}'
    finally:
        _batch = None


def settings_payload(settings: dict) -> dict:
    return {
        'schedule': settings.get('update_schedule_msk', []),
        'refreshHours': settings.get('refresh_hours', 3),
        'epgUrl': settings.get('epg_url', ''),
        'extraEpgUrls': settings.get('extra_epg_urls', []),
        'includeEpgInHeader': settings.get('include_epg_in_header', False),
        'epgOffsetMinutes': settings.get('epg_offset_minutes', 0),
        'epgUseForNames': settings.get('epg_use_for_names', True),
        'logoSource': settings.get('logo_source', 'auto'),
        'logoEnabled': settings.get('logo_enabled', True),
        'logoPreview': settings.get('logo_preview', True),
        'logoOverrides': settings.get('logo_overrides', {}),
    }


_proxy_manifests: dict[str, tuple[float, bytes]] = {}
_proxy_manifests_lock = threading.Lock()
_PROXY_MANIFEST_TTL = 4.0


_HOMOGLYPHS = str.maketrans({
    'а': 'a', 'в': 'b', 'е': 'e', 'к': 'k', 'м': 'm', 'н': 'h', 'о': 'o',
    'р': 'p', 'с': 'c', 'т': 't', 'у': 'y', 'х': 'x', 'і': 'i', 'ј': 'j',
    'ѕ': 's', 'ԛ': 'q', 'ԝ': 'w', 'ғ': 'f', 'ӏ': 'l',
    'А': 'A', 'В': 'B', 'Е': 'E', 'К': 'K', 'М': 'M', 'Н': 'H', 'О': 'O',
    'Р': 'P', 'С': 'C', 'Т': 'T', 'У': 'Y', 'Х': 'X', 'І': 'I', 'Ј': 'J',
    'Ѕ': 'S', 'Ԛ': 'Q', 'Ԝ': 'W', 'Ғ': 'F', 'Ӏ': 'I',
})


def fold_homoglyphs(value: str) -> str:
    """Приводит похожие кириллические и латинские буквы к одному виду."""
    return (value or '').translate(_HOMOGLYPHS)


def proxy_url(url: str) -> str:
    return '/api/proxy?url=' + quote(url, safe='')


def rewrite_manifest(text: str, base_url: str) -> str:
    """Переписывает все ссылки манифеста на локальный прокси."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append(line)
            continue
        if stripped.startswith('#'):
            lines.append(re.sub(
                r'(URI=")([^"]+)(")',
                lambda m: m.group(1) + proxy_url(urljoin(base_url, m.group(2))) + m.group(3),
                line,
            ))
        else:
            lines.append(proxy_url(urljoin(base_url, stripped)))
    return '\n'.join(lines) + '\n'


_ffmpeg_cache: str | None = None


def find_ffmpeg() -> str:
    global _ffmpeg_cache
    if _ffmpeg_cache:
        return _ffmpeg_cache
    candidates = [shutil.which('ffmpeg')]
    candidates += [str(p) for p in sorted(Path(r'E:\tools\ffmpeg').glob(r'*\bin\ffmpeg.exe'))]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            _ffmpeg_cache = candidate
            return candidate
    raise RuntimeError('ffmpeg не найден на этом компьютере')


_transcode_sessions: dict[str, dict] = {}
_transcode_lock = threading.Lock()
TRANSCODE_TTL_SECONDS = 900
MAX_TRANSCODE_SESSIONS = 8


def _transcode_root() -> Path:
    root = Path(tempfile.gettempdir()) / 'iptv-hls'
    root.mkdir(parents=True, exist_ok=True)
    return root


def stop_transcode(session_id: str) -> None:
    with _transcode_lock:
        session = _transcode_sessions.pop(session_id, None)
    if not session:
        return
    proc = session.get('proc')
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    log_handle = session.get('log')
    if log_handle:
        try:
            log_handle.close()
        except OSError:
            pass
    shutil.rmtree(session.get('dir'), ignore_errors=True)


def sweep_transcodes() -> None:
    now = time.time()
    cutoff = now - TRANSCODE_TTL_SECONDS
    with _transcode_lock:
        stale = [
            sid for sid, item in _transcode_sessions.items()
            if item.get('last', 0) < cutoff
            or (
                item.get('proc') is not None
                and item['proc'].poll() is not None
                and item.get('last', 0) < now - 120
            )
        ]
    for sid in stale:
        stop_transcode(sid)


def start_transcode(url: str, mode: str = 'audio') -> dict:
    """ffmpeg: выход — HLS; режим зависит от mode.

    audio: видео копируется, звук (MP3) перекодируется в AAC.
        Нужно там, где браузерный MSE не берёт звук исходного потока
        (например, Firefox не поддерживает audio/mpeg у mpegts.js).
    full: видео перекодируется в H.264, звук — в AAC.
        Нужно для потоков с MPEG2-видео (MSE его не декодирует):
        звук есть, картинки нет, ошибок нет.
    """
    if mode not in ('audio', 'full'):
        raise ValueError(f'Неизвестный режим перекодирования: {mode!r}')
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError('Недопустимый URL для перекодирования')
    sweep_transcodes()
    while True:
        with _transcode_lock:
            if len(_transcode_sessions) < MAX_TRANSCODE_SESSIONS:
                break
            oldest = min(
                _transcode_sessions,
                key=lambda sid: _transcode_sessions[sid].get('last', 0),
            )
        stop_transcode(oldest)
    ffmpeg = find_ffmpeg()
    session_id = uuid.uuid4().hex[:16]
    directory = _transcode_root() / session_id
    directory.mkdir(parents=True, exist_ok=True)
    playlist = directory / 'playlist.m3u8'
    if mode == 'full':
        # -g 48: GOP ~2с при 25fps под hls_time 2 — сегменты режутся по
        # ключевым кадрам. Масштаб не трогаем (MPEG2 обычно SD).
        codec_options = [
            '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'zerolatency',
            '-pix_fmt', 'yuv420p', '-g', '48',
            '-c:a', 'aac', '-b:a', '96k', '-ac', '2',
        ]
    else:
        codec_options = ['-c:v', 'copy', '-c:a', 'aac', '-b:a', '96k', '-ac', '2']
    command = [
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
        '-user_agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        '-headers', f'Referer: {parsed.scheme}://{parsed.netloc}/\r\n',
        '-probesize', '5M', '-analyzeduration', '10M',
        '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '2',
        '-fflags', '+genpts', '-i', url,
        '-map', '0:v:0', '-map', '0:a:0?',
        *codec_options,
        '-f', 'hls', '-hls_time', '2', '-hls_list_size', '20',
        '-hls_flags', 'delete_segments+independent_segments',
        str(playlist),
    ]
    log_handle = open(directory / 'ffmpeg.log', 'ab')
    try:
        proc = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=log_handle,
            creationflags=NO_WINDOW,
        )
    except Exception:
        log_handle.close()
        raise
    with _transcode_lock:
        _transcode_sessions[session_id] = {
            'proc': proc, 'dir': directory, 'last': time.time(), 'url': url,
            'mode': mode, 'log': log_handle,
        }
    deadline = time.time() + 25
    while time.time() < deadline:
        if playlist.is_file():
            return {'id': session_id, 'url': f'/api/hls/{session_id}/playlist.m3u8'}
        if proc.poll() is not None:
            break
        time.sleep(0.3)
    stop_transcode(session_id)
    raise ValueError('ffmpeg не смог начать перекодирование потока')


def _enabled_sources() -> list[str]:
    """config/sources.txt минус config/disabled_sources.txt (как в overview)."""

    def read_entries(path: Path) -> list[str]:
        if not path.exists():
            return []
        return [
            line.strip()
            for line in path.read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]

    disabled = set(read_entries(ROOT / 'config' / 'disabled_sources.txt'))
    enabled = [
        entry for entry in read_entries(ROOT / 'config' / 'sources.txt')
        if entry not in disabled
    ]
    return list(dict.fromkeys(enabled))


def source_search(query_text: str, wanted_tvg_id: str = '') -> dict:
    """Ищет потоки канала q во внешних источниках (config/sources.txt)."""
    settings = load_settings()
    q = (query_text or '').strip()
    tvg_id = (wanted_tvg_id or '').strip()
    wanted_lower = tvg_id.lower()
    sources = _enabled_sources()
    sources_dir = CACHE_DIR / 'sources'

    try:
        playlist_urls = {
            url
            for channel in fetch_playlist()['channels']
            for url in channel['streams']
        }
    except Exception:  # noqa: BLE001 - без плейлиста уровень будет ниже, поиск не падаем
        playlist_urls = set()
    known_urls: set[str] = set()
    try:
        known_text, _known_source = cached_text(
            state_url(settings), 'known_streams.json',
            STATE_DIR / 'known_streams.json', deadline=15.0,
        )
        known_raw = json.loads(known_text)
        if isinstance(known_raw, list):
            known_urls = {
                str(entry.get('url', '')).strip()
                for entry in known_raw
                if isinstance(entry, dict) and str(entry.get('url', '')).strip()
            }
    except Exception:  # noqa: BLE001
        known_urls = set()
    try:
        rejected_urls = set(parse_rejected(settings).keys())
    except Exception:  # noqa: BLE001
        rejected_urls = set()
    block_patterns = [
        str(pattern).lower() for pattern in settings.get('url_block_patterns', [])
        if str(pattern)
    ]

    def known_level(url: str) -> tuple[str, int]:
        if url in playlist_urls:
            return 'playlist', 0
        if url in known_urls:
            return 'known', 1
        if url in rejected_urls:
            return 'rejected', 2
        return 'new', 3

    deadline_end = time.time() + 120.0

    def process(source: str) -> tuple[str, list[dict], bool, bool]:
        is_http = urlparse(source).scheme.lower() in ('http', 'https')
        from_cache = False
        try:
            if is_http:
                cache_path = sources_dir / (
                    f"{hashlib.sha1(source.encode('utf-8')).hexdigest()[:16]}.m3u"
                )
                fresh = False
                try:
                    fresh = (
                        cache_path.exists()
                        and time.time() - cache_path.stat().st_mtime < 7 * 24 * 3600
                    )
                except OSError:
                    fresh = False
                if fresh:
                    text_bytes = cache_path.read_bytes()
                    from_cache = True
                else:
                    remaining = deadline_end - time.time()
                    if remaining <= 0:
                        if not cache_path.exists():
                            return source, [], False, False
                        text_bytes = cache_path.read_bytes()
                        from_cache = True
                    else:
                        try:
                            text_bytes = _download_deadline(
                                source, deadline=min(20.0, remaining)
                            )
                            sources_dir.mkdir(parents=True, exist_ok=True)
                            try:
                                _write_cache_atomic(cache_path, text_bytes)
                            except Exception:  # noqa: BLE001 - кэш не критичен
                                pass
                            from_cache = True
                        except Exception:  # noqa: BLE001
                            if not cache_path.exists():
                                return source, [], False, False
                            text_bytes = cache_path.read_bytes()
                            from_cache = True
            else:
                local_path = Path(source)
                if not local_path.is_absolute():
                    local_path = ROOT / local_path
                text_bytes = local_path.read_bytes()
            text = text_bytes.decode('utf-8-sig', errors='replace')
            entries = parse_m3u(text, source)
        except Exception:  # noqa: BLE001 - провалы источников пропускаем молча
            return source, [], False, False

        if is_http:
            short_source = urlparse(source).netloc or Path(urlparse(source).path).name
        else:
            short_source = Path(source).name
        candidates: list[dict] = []
        for entry in entries:
            curl = (entry.url or '').strip()
            if not curl.lower().startswith(('http://', 'https://')):
                continue
            display_name = (entry.tvg_name or entry.name or '').strip() or curl
            exact_tvg = bool(
                wanted_lower and (entry.tvg_id or '').strip().lower() == wanted_lower
            )
            raw_score = match_score(q, display_name, entry.tvg_name, curl, entry.tvg_id)
            if not (
                exact_tvg
                or _channel_matches(q, display_name, entry.tvg_name)
                or raw_score >= 80
            ):
                continue
            score = max(raw_score, 100) if exact_tvg else raw_score
            level, rank = known_level(curl)
            candidates.append({
                'name': display_name,
                'url': curl,
                'source': short_source,
                'tvgId': entry.tvg_id or '',
                'groupName': entry.group or '',
                'alreadyKnown': level,
                'blocked': any(pattern in curl.lower() for pattern in block_patterns),
                'score': score,
                '_exact': exact_tvg,
                '_rank': rank,
            })
        return source, candidates, True, from_cache

    best: dict[str, dict] = {}
    sources_ok = 0
    cached_files = 0
    if sources:
        executor = ThreadPoolExecutor(max_workers=8)
        try:
            futures = [executor.submit(process, source) for source in sources]
            try:
                for future in as_completed(futures, timeout=135):
                    try:
                        _source, candidates, ok, from_cache = future.result()
                    except Exception:  # noqa: BLE001
                        continue
                    if ok:
                        sources_ok += 1
                    if from_cache:
                        cached_files += 1
                    for candidate in candidates:
                        existing = best.get(candidate['url'])
                        if existing is None:
                            best[candidate['url']] = candidate
                            continue
                        new_key = (
                            0 if candidate['_exact'] else 1,
                            candidate['_rank'], -candidate['score'],
                        )
                        old_key = (
                            0 if existing['_exact'] else 1,
                            existing['_rank'], -existing['score'],
                        )
                        if new_key < old_key:
                            best[candidate['url']] = candidate
            except TimeoutError:
                pass
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    ordered = sorted(
        best.values(),
        key=lambda item: (
            0 if item['_exact'] else 1,
            item['_rank'], -item['score'],
            item['name'].lower(), item['url'],
        ),
    )
    results = [
        {
            key: candidate[key]
            for key in (
                'name', 'url', 'source', 'tvgId', 'groupName',
                'alreadyKnown', 'blocked', 'score',
            )
        }
        for candidate in ordered[:200]
    ]
    return {
        'q': q,
        'tvgId': tvg_id,
        'results': results,
        'sourcesOk': sources_ok,
        'sourcesTotal': len(sources),
        'cachedFiles': cached_files,
    }


_CIS_PREFIXES = ('ru', 'by', 'ua', 'kz', 'am', 'az', 'ge', 'kg', 'md', 'tj', 'tm', 'uz')
_CYRILLIC_RE = re.compile(r'[\u0400-\u04ff]')
_CIS_ID_RE = re.compile(r'\.(ru|by|ua|kz|am|az|ge|kg|md|tj|tm|uz)@', re.I)


def _read_url_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding='utf-8').splitlines()
        if line.strip() and not line.strip().startswith('#')
    ]


def _known_stream_urls() -> set[str]:
    try:
        settings = load_settings()
        known_text, _known_source = cached_text(
            state_url(settings), 'known_streams.json',
            STATE_DIR / 'known_streams.json', deadline=15.0,
        )
        known_raw = json.loads(known_text)
    except Exception:  # noqa: BLE001
        return set()
    if not isinstance(known_raw, list):
        return set()
    return {
        str(entry.get('url', '')).strip()
        for entry in known_raw
        if isinstance(entry, dict) and str(entry.get('url', '')).strip()
    }


def _cached_playlist_text(
    url: str, deadline: float = 20.0, deadline_end: float | None = None
) -> str:
    """Плейлист из того же кэша sources (TTL 7 дней), что и source_search."""
    sources_dir = CACHE_DIR / 'sources'
    cache_path = sources_dir / (
        f"{hashlib.sha1(url.encode('utf-8')).hexdigest()[:16]}.m3u"
    )
    try:
        fresh = (
            cache_path.exists()
            and time.time() - cache_path.stat().st_mtime < 7 * 24 * 3600
        )
    except OSError:
        fresh = False
    if fresh:
        return cache_path.read_bytes().decode('utf-8-sig', errors='replace')
    if deadline_end is not None:
        remaining = deadline_end - time.time()
        effective = min(deadline, remaining)
    else:
        effective = deadline
    if effective <= 0:
        if cache_path.exists():
            return cache_path.read_bytes().decode('utf-8-sig', errors='replace')
        raise TimeoutError('Превышен общий дедлайн скачивания плейлиста')
    try:
        payload = _download_deadline(url, deadline=effective)
        sources_dir.mkdir(parents=True, exist_ok=True)
        try:
            _write_cache_atomic(cache_path, payload)
        except Exception:  # noqa: BLE001 - кэш не критичен
            pass
    except Exception:  # noqa: BLE001
        if cache_path.exists():
            return cache_path.read_bytes().decode('utf-8-sig', errors='replace')
        raise
    return payload.decode('utf-8-sig', errors='replace')


def _stats_from_entries(entries) -> dict:
    channels: set[str] = set()
    streams = 0
    for entry in entries:
        url = (entry.url or '').strip()
        if not url.lower().startswith(('http://', 'https://')):
            continue
        streams += 1
        display = group_display_name(clean_display_name(entry.tvg_name or entry.name or '')) or entry.name or ''
        key = canonical_key(display)
        if key:
            channels.add(key)
    return {'channels': len(channels), 'streams': streams}


def source_stats(force: bool = False) -> dict:
    """Статистика по источникам: каналы/потоки/обновление. Только локальные данные, без сети."""
    now = time.time()
    if not force and _source_stats_cache['data'] and now - _source_stats_cache['at'] < SOURCE_STATS_TTL:
        return _source_stats_cache['data']
    settings = load_settings()
    sources = [
        line.strip()
        for line in SOURCES_PATH.read_text(encoding='utf-8').splitlines()
        if line.strip() and not line.startswith('#')
    ] if SOURCES_PATH.exists() else []

    # Агрегаты из known_streams — запасной путь для источников без локального кэша.
    known_by_source: dict[str, dict] = {}
    try:
        cache_path = CACHE_DIR / 'known_streams.json'
        path = cache_path if cache_path.exists() else STATE_DIR / 'known_streams.json'
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raw = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            src = str(item.get('source') or '').strip()
            url = str(item.get('url') or '').strip()
            if not src or not url.lower().startswith(('http://', 'https://')):
                continue
            agg = known_by_source.setdefault(src, {'streams': 0, 'names': set(), 'last': ''})
            agg['streams'] += 1
            display = group_display_name(clean_display_name(str(item.get('tvg_name') or item.get('name') or '')))
            key = canonical_key(display)
            if key:
                agg['names'].add(key)
            seen = str(item.get('last_seen') or '')
            if seen > agg['last']:
                agg['last'] = seen

    result: dict[str, dict] = {}
    for source in sources:
        entry = {'channels': None, 'streams': None, 'updated': None}
        text = None
        updated_ts = None
        if source.lower().startswith(('http://', 'https://')):
            cache_path = CACHE_DIR / 'sources' / (
                f"{hashlib.sha1(source.encode('utf-8')).hexdigest()[:16]}.m3u"
            )
            try:
                if cache_path.exists():
                    text = cache_path.read_bytes().decode('utf-8-sig', errors='replace')
                    updated_ts = cache_path.stat().st_mtime
            except OSError:
                text = None
        else:
            local_path = ROOT / source
            try:
                if local_path.is_file():
                    text = local_path.read_text(encoding='utf-8-sig', errors='replace')
                    updated_ts = local_path.stat().st_mtime
            except OSError:
                text = None
        if text is not None:
            try:
                stats = _stats_from_entries(parse_m3u(text, source))
                entry['channels'] = stats['channels']
                entry['streams'] = stats['streams']
            except Exception:  # noqa: BLE001 - статистика не критична
                pass
            if updated_ts:
                entry['updated'] = datetime.fromtimestamp(updated_ts, timezone.utc).isoformat(timespec='minutes')
        if entry['streams'] is None:
            agg = known_by_source.get(source)
            if agg:
                entry['channels'] = len(agg['names'])
                entry['streams'] = agg['streams']
                entry['updated'] = agg['last'] or None
        result[source] = entry
    _source_stats_cache.update({'at': now, 'data': result})
    return result


def _entry_relevant(entry) -> bool:
    name = getattr(entry, 'name', '') or ''
    tvg_name = getattr(entry, 'tvg_name', '') or ''
    tvg_id = getattr(entry, 'tvg_id', '') or ''
    return bool(
        _CYRILLIC_RE.search(name)
        or _CYRILLIC_RE.search(tvg_name)
        or _CIS_ID_RE.search(tvg_id)
        or _CIS_ID_RE.search(name)
        or _CIS_ID_RE.search(tvg_name)
    )


def _raw_from_html(html_url: str) -> str:
    match = re.match(r'https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$', html_url)
    if not match:
        return ''
    owner, repo, branch, path = match.groups()
    if not path.lower().endswith(('.m3u', '.m3u8')):
        return ''
    return f'https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}'


def _iptv_org_candidates_jsdelivr() -> list[dict]:
    """Фолбэк листинга, когда api.github.com без токена отдаёт rate-limit (403)."""
    request = Request(
        'https://data.jsdelivr.com/v1/packages/gh/iptv-org/iptv@master',
        headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'},
    )
    with urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode('utf-8', errors='replace'))
    streams = None
    for item in payload.get('files', []) if isinstance(payload, dict) else []:
        if isinstance(item, dict) and item.get('name') == 'streams':
            streams = item
            break
    if streams is None:
        return []
    results: list[dict] = []
    for item in streams.get('files') or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '')
        if not name.lower().endswith(('.m3u', '.m3u8')):
            continue
        results.append({
            'name': name,
            'download_url': (
                'https://raw.githubusercontent.com/iptv-org/iptv/master/streams/'
                + quote(name)
            ),
        })
    return results


def _iptv_org_candidates() -> list[dict]:
    cache_path = CACHE_DIR / 'iptv-streams-list.json'
    data = None
    try:
        fresh = (
            cache_path.exists()
            and time.time() - cache_path.stat().st_mtime < 6 * 3600
        )
    except OSError:
        fresh = False
    if fresh:
        try:
            data = json.loads(cache_path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            data = None
    if data is None:
        try:
            request = Request(
                'https://api.github.com/repos/iptv-org/iptv/contents/streams',
                headers={
                    'User-Agent': 'Mozilla/5.0',
                    'Accept': 'application/vnd.github+json',
                },
            )
            with urlopen(request, timeout=30) as response:
                payload = response.read()
            data = json.loads(payload.decode('utf-8', errors='replace'))
            try:
                _write_cache_atomic(cache_path, payload)
            except Exception:  # noqa: BLE001 - кэш не критичен
                pass
        except Exception:  # noqa: BLE001
            if cache_path.exists():
                try:
                    data = json.loads(cache_path.read_text(encoding='utf-8'))
                except Exception:  # noqa: BLE001
                    data = []
            else:
                data = []
            if not data:
                try:
                    fallback = _iptv_org_candidates_jsdelivr()
                except Exception:  # noqa: BLE001
                    fallback = []
                if fallback:
                    data = fallback
                    try:
                        _write_cache_atomic(
                            cache_path,
                            json.dumps(data, ensure_ascii=False).encode('utf-8'),
                        )
                    except Exception:  # noqa: BLE001 - кэш не критичен
                        pass
    if not isinstance(data, list):
        try:
            data = _iptv_org_candidates_jsdelivr()
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(data, list):
            return []
    results: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '')
        lowered = name.lower()
        if not lowered.endswith(('.m3u', '.m3u8')):
            continue
        if not lowered.startswith(_CIS_PREFIXES):
            continue
        url = str(item.get('download_url') or '').strip()
        if not url:
            continue
        results.append({'url': url, 'source': 'iptv-org', 'name': name})
    return results


def _github_search_candidates(q: str, token: str) -> tuple[list[dict], str]:
    if q:
        queries = [f'extension:m3u "{q}"', f'extension:m3u8 "{q}"']
    else:
        try:
            cfg = json.loads(
                (ROOT / 'config' / 'watchdog.json').read_text(encoding='utf-8')
            )
        except Exception:  # noqa: BLE001
            cfg = {}
        queries = (
            [str(item) for item in cfg.get('discovery_queries', []) if str(item).strip()]
            if isinstance(cfg, dict) else []
        )
    found: list[dict] = []
    note = ''
    for query in queries:
        api_url = 'https://api.github.com/search/code?q=' + quote(query) + '&per_page=20'
        request = Request(
            api_url,
            headers={
                'User-Agent': 'Mozilla/5.0',
                'Accept': 'application/vnd.github+json',
                'Authorization': f'Bearer {token}',
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode('utf-8', errors='replace'))
        except HTTPError as error:
            if error.code in (403, 429):
                note = (
                    f'GitHub Code Search недоступен: rate-limit (HTTP {error.code})'
                    ' — показаны частичные результаты'
                )
                break
            note = (
                f'GitHub Code Search недоступен: HTTP {error.code}'
                ' — показаны частичные результаты'
            )
            continue
        except Exception:  # noqa: BLE001
            continue
        items = payload.get('items') if isinstance(payload, dict) else []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            html_url = str(item.get('html_url') or '')
            raw = _raw_from_html(html_url)
            if not raw:
                continue
            name = str(item.get('name') or '').strip()
            if not name:
                name = html_url.rstrip('/').rsplit('/', 1)[-1] or raw.rsplit('/', 1)[-1]
            found.append({'url': raw, 'source': 'github-search', 'name': name})
    return found, note


def playlist_search(
    query_text: str, wanted_tvg_id: str = '', mode: str = 'channel'
) -> dict:
    """Ищет новые плейлисты (iptv-org + опционально GitHub Code Search).

    mode='channel' (дефолт) — плейлисты, содержащие канал q, со статистикой.
    mode='playlist' — сами плейлисты по подстроке q в имени/url, без статистики.
    """
    q = (query_text or '').strip()
    tvg_id = (wanted_tvg_id or '').strip()
    is_playlist = (mode or 'channel').strip() == 'playlist'
    token = (os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN') or '').strip()
    token_used = bool(token)
    existing_sources = set(_read_url_lines(SOURCES_PATH))
    existing_candidates = set(_read_url_lines(CANDIDATES_PATH))
    by_url: dict[str, dict] = {}

    def add_candidate(candidate: dict) -> None:
        url = str(candidate.get('url') or '').strip()
        if not url or url in existing_sources or url in by_url:
            return
        by_url[url] = {
            'url': url,
            'source': candidate.get('source', ''),
            'name': str(candidate.get('name') or '') or url,
            'total': None,
            'matched': None,
            'fresh': None,
            'relevant': None,
            'alreadyCandidate': url in existing_candidates,
        }

    for candidate in _iptv_org_candidates():
        add_candidate(candidate)
    github_note = ''
    if token:
        gh_candidates, github_note = _github_search_candidates(q, token)
        for candidate in gh_candidates:
            add_candidate(candidate)
    results = list(by_url.values())
    if is_playlist and q:
        q_lower = q.lower()
        results = [
            item for item in results
            if q_lower in item['name'].lower() or q_lower in item['url'].lower()
        ]
    if q and not is_playlist:
        iptv_results = [item for item in results if item['source'] == 'iptv-org']
        if iptv_results:
            known_urls = _known_stream_urls()
            wanted_lower = tvg_id.lower()
            deadline_end = time.time() + 120.0

            def compute(result_item: dict):
                url = result_item['url']
                try:
                    text = _cached_playlist_text(
                        url, deadline=20.0, deadline_end=deadline_end
                    )
                    entries = parse_m3u(text, url)
                except Exception:  # noqa: BLE001
                    return result_item, None
                matched = 0
                fresh = 0
                relevant = 0
                for entry in entries:
                    entry_url = (entry.url or '').strip()
                    if entry_url and entry_url not in known_urls:
                        fresh += 1
                    if _entry_relevant(entry):
                        relevant += 1
                    exact_tvg = bool(
                        wanted_lower
                        and (entry.tvg_id or '').strip().lower() == wanted_lower
                    )
                    if exact_tvg or _channel_matches(
                        q, entry.name, entry.tvg_name
                    ):
                        matched += 1
                return result_item, {
                    'total': len(entries),
                    'matched': matched,
                    'fresh': fresh,
                    'relevant': relevant,
                }

            executor = ThreadPoolExecutor(max_workers=8)
            try:
                futures = [executor.submit(compute, item) for item in iptv_results]
                try:
                    for future in as_completed(futures, timeout=135):
                        try:
                            result_item, stats = future.result()
                        except Exception:  # noqa: BLE001
                            continue
                        if stats:
                            result_item.update(stats)
                except TimeoutError:
                    pass
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

    if q and not is_playlist:
        results = [
            item for item in results
            if not (item.get('matched') == 0 and item.get('total') is not None)
        ]

    if is_playlist:
        results.sort(key=lambda item: (item['name'].lower(), item['url']))
    else:
        def sort_key(item: dict):
            matched = item['matched'] if item['matched'] is not None else -1
            fresh = item['fresh'] if item['fresh'] is not None else -1
            return (-matched, -fresh, item['url'])

        results.sort(key=sort_key)
    results = results[:25]
    if not token_used:
        note = (
            'GitHub Code Search недоступен без токена GITHUB_TOKEN'
            ' — показан только каталог iptv-org'
        )
    elif github_note:
        note = github_note
    else:
        note = ''
    return {
        'q': q,
        'tvgId': tvg_id,
        'tokenUsed': token_used,
        'note': note,
        'results': results,
    }


def playlist_check(url: str, query_text: str = '', wanted_tvg_id: str = '') -> dict:
    """Статистика одного плейлиста + живая проба нескольких потоков."""
    clean_url = (url or '').strip()
    q = (query_text or '').strip()
    tvg_id = (wanted_tvg_id or '').strip()
    try:
        text = _cached_playlist_text(clean_url, deadline=60.0)
    except Exception as error:  # noqa: BLE001
        return {'error': f'Не удалось скачать плейлист: {error}'[:500]}
    entries = parse_m3u(text, clean_url)
    known_urls = _known_stream_urls()
    wanted_lower = tvg_id.lower()
    fresh_entries = []
    matched_entries = []
    relevant = 0
    for entry in entries:
        entry_url = (entry.url or '').strip()
        if entry_url and entry_url not in known_urls:
            fresh_entries.append(entry)
        if _entry_relevant(entry):
            relevant += 1
        exact_tvg = bool(
            wanted_lower and (entry.tvg_id or '').strip().lower() == wanted_lower
        )
        if not q and not tvg_id:
            is_matched = True
        elif exact_tvg:
            is_matched = True
        elif q:
            is_matched = _channel_matches(q, entry.name, entry.tvg_name)
        else:
            is_matched = False
        if is_matched:
            matched_entries.append(entry)
    pool_entries = matched_entries if matched_entries else fresh_entries
    try:
        block_patterns = [
            str(pattern).lower()
            for pattern in load_settings().get('url_block_patterns', [])
            if str(pattern)
        ]
    except Exception:  # noqa: BLE001
        block_patterns = []
    unblocked_entries = [
        entry for entry in pool_entries
        if not any(
            pattern in (entry.url or '').lower() for pattern in block_patterns
        )
    ]
    alive_pool = unblocked_entries if unblocked_entries else pool_entries
    sample_urls = [
        (entry.url or '').strip()
        for entry in alive_pool[:8]
        if (entry.url or '').strip().lower().startswith(('http://', 'https://'))
    ]

    def quick_probe(probe_target: str) -> bool:
        try:
            request = Request(
                probe_target,
                headers={'User-Agent': 'Mozilla/5.0', 'Accept': '*/*'},
            )
            with urlopen(request, timeout=8) as response:
                return response.status in (200, 206) and bool(response.read(128))
        except Exception:  # noqa: BLE001
            return False

    alive = 0
    if sample_urls:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for future in as_completed(
                [pool.submit(quick_probe, item) for item in sample_urls]
            ):
                try:
                    if future.result():
                        alive += 1
                except Exception:  # noqa: BLE001
                    pass
    names_source = matched_entries if matched_entries else entries
    sample_names = [
        (entry.tvg_name or entry.name or entry.url or '').strip()
        for entry in names_source[:5]
    ]
    sample_names = [name for name in sample_names if name]
    return {
        'url': clean_url,
        'total': len(entries),
        'fresh': len(fresh_entries),
        'relevant': relevant,
        'matched': len(matched_entries),
        'aliveSample': {'alive': alive, 'tested': len(sample_urls)},
        'sampleNames': sample_names,
    }


def probe_url(url: str) -> dict:
    started = time.time()
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': '*/*'})
            with urlopen(request, timeout=20) as response:
                chunk = response.read(256)
            return {
                'ok': bool(chunk),
                'status': response.status,
                'ms': round((time.time() - started) * 1000),
                'contentType': response.headers.get('Content-Type', ''),
            }
        except Exception as error:  # noqa: BLE001
            last_error = error
            if attempt == 0:
                time.sleep(1)
    return {
        'ok': False,
        'status': type(last_error).__name__,
        'ms': round((time.time() - started) * 1000),
        'error': str(last_error)[:200],
    }


def preview_url(url: str, player: str) -> str:
    if player in ('vlc', 'mpv'):
        executable = resolve_player(player)
        if not executable:
            raise ValueError(f'{player} не найден на этом компьютере')
        subprocess.Popen([executable, url])
        return f'Открыто в {player}'
    webbrowser.open(url)
    return 'Открыто в браузере'


def export_playlist(mode: str, category: str = '') -> str:
    cached = fetch_playlist()
    channels = cached['channels']
    if category:
        channels = [c for c in channels if c['group'] == category]
    lines = ['#EXTM3U']
    seen: set[str] = set()
    for channel in channels:
        key = canonical_key(channel['name'])
        if mode == 'single' and key in seen:
            continue
        seen.add(key)
        for url in channel['streams']:
            safe_name = str(channel['name']).replace('"', '').replace('\r', ' ').replace('\n', ' ')
            safe_group = str(channel['group']).replace('"', '').replace('\r', ' ').replace('\n', ' ')
            lines.append(f'#EXTINF:-1 tvg-name="{safe_name}" group-title="{safe_group}",{safe_name}')
            lines.append(url)
    return '\n'.join(lines) + '\n'


class PanelHandler(BaseHTTPRequestHandler):
    server_version = 'IPTVPanel/1.0'

    def log_message(self, message: str, *args: object) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        headers = dict(extra or {})
        accepts_gzip = 'gzip' in (self.headers.get('Accept-Encoding') or '').lower()
        compressible = not content_type.startswith(('video/', 'audio/', 'image/'))
        if body and len(body) > 1024 and accepts_gzip and compressible:
            body = gzip.compress(body, 6)
            headers['Content-Encoding'] = 'gzip'
            headers['Vary'] = 'Accept-Encoding'
        headers.setdefault('Cache-Control', 'no-store')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

    def _read_body(self) -> dict:
        length = int(self.headers.get('Content-Length') or 0)
        if not length:
            return {}
        if length > 10_000_000:
            raise ValueError('Слишком большой запрос')
        return json.loads(self.rfile.read(length).decode('utf-8'))

    def _serve_hls(self, path: str) -> None:
        parts = [part for part in path.split('/') if part]
        if len(parts) != 4:
            self._send(404, b'Not found', 'text/plain; charset=utf-8')
            return
        session_id, filename = parts[2], parts[3]
        if not re.fullmatch(r'[a-f0-9]{16}', session_id) or not (
            filename == 'playlist.m3u8' or re.fullmatch(r'[\w-]+\.ts', filename)
        ):
            self._send(404, b'Not found', 'text/plain; charset=utf-8')
            return
        with _transcode_lock:
            session = _transcode_sessions.get(session_id)
            if session:
                session['last'] = time.time()
        if not session:
            self._send(404, b'Not found', 'text/plain; charset=utf-8')
            return
        file_path = Path(session['dir']) / filename
        if not file_path.is_file():
            self._send(404, b'Not found', 'text/plain; charset=utf-8')
            return
        content_type = 'application/vnd.apple.mpegurl' if filename.endswith('.m3u8') else 'video/mp2t'
        self._send(200, file_path.read_bytes(), content_type, {'Cache-Control': 'no-store'})

    def _serve_proxy(self, url: str) -> None:
        """Отдаёт поток с чужого сервера через панель: обходит CORS и проверку Referer."""
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError('Недопустимый URL для прокси')
        with _proxy_manifests_lock:
            cached = _proxy_manifests.get(url)
        if cached and time.time() - cached[0] < _PROXY_MANIFEST_TTL:
            self._send(200, cached[1], 'application/vnd.apple.mpegurl', {'Cache-Control': 'no-store'})
            return
        range_header = self.headers.get('Range')

        def upstream(user_agent: str, referer: bool):
            request_headers = {'User-Agent': user_agent, 'Accept': '*/*', 'Accept-Encoding': 'identity'}
            if referer:
                request_headers['Referer'] = f'{parsed.scheme}://{parsed.netloc}/'
            if range_header:
                request_headers['Range'] = range_header
            return urlopen(Request(url, headers=request_headers), timeout=30)

        try:
            response = upstream('Mozilla/5.0 (Windows NT 10.0; Win64; x64)', True)
        except (HTTPError, URLError, OSError):
            try:
                # Часть провайдеров отдаёт 500 браузерному агенту, но пускает VLC.
                response = upstream('VLC/3.0.20 LibVLC/3.0.20', False)
            except (HTTPError, URLError, OSError) as second:
                code = getattr(second, 'code', 502)
                body = f'Upstream: HTTP {code}'.encode()
                self.send_response(code)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionAbortedError):
                    return
                return
        with response:
            content_type = response.headers.get('Content-Type', 'application/octet-stream')
            first = response.read(1024)
            encoding = response.headers.get('Content-Encoding', '').lower()
            is_gzip = 'gzip' in encoding or first[:2] == b'\x1f\x8b'
            if first.lstrip().startswith(b'#EXTM3U') or 'mpegurl' in content_type.lower() or is_gzip:
                raw = first + response.read(5_000_000)
                if is_gzip:
                    try:
                        raw = gzip.decompress(raw)
                    except OSError:
                        pass
                text = raw.decode('utf-8', 'replace')
                body = rewrite_manifest(text, url).encode('utf-8')
                with _proxy_manifests_lock:
                    _proxy_manifests[url] = (time.time(), body)
                    if len(_proxy_manifests) > 500:
                        oldest = sorted(_proxy_manifests.items(), key=lambda pair: pair[1][0])[:200]
                        for key, _value in oldest:
                            _proxy_manifests.pop(key, None)
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionAbortedError):
                    return
                return
            self.send_response(response.status)
            self.send_header('Content-Type', content_type)
            has_length = bool(response.headers.get('Content-Length'))
            for key in ('Content-Range', 'Accept-Ranges', 'Content-Length'):
                value = response.headers.get(key)
                if value:
                    self.send_header(key, value)
            self.end_headers()
            chunk = first
            delivered = len(first)
            empty_streak = 0
            last_progress = time.time()
            while True:
                try:
                    while chunk:
                        self.wfile.write(chunk)
                        delivered += len(chunk)
                        last_progress = time.time()
                        chunk = response.read(65536)
                except (BrokenPipeError, ConnectionAbortedError):
                    response.close()
                    return
                except OSError:
                    # Заголовки уже отправлены: второй ответ клиенту не пишем, тихо закрываемся.
                    response.close()
                    return
                # Серверы вроде Astra закрывают живой поток через несколько секунд:
                # переподключаемся и продолжаем отдавать тот же поток клиенту.
                response.close()
                if range_header or has_length:
                    return
                if time.time() - last_progress > 30:
                    return
                if delivered < 65536:
                    empty_streak += 1
                    if empty_streak >= 3:
                        return
                else:
                    empty_streak = 0
                delivered = 0
                time.sleep(0.3)
                try:
                    response = upstream('Mozilla/5.0 (Windows NT 10.0; Win64; x64)', True)
                    chunk = response.read(65536)
                except Exception:  # noqa: BLE001
                    return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        try:
            if parsed.path == '/api/ping':
                self._json(200, {'ok': True})
                return
            if parsed.path == '/api/settings':
                self._json(200, settings_payload(load_settings()))
                return
            if parsed.path == '/api/players':
                self._json(200, available_players())
                return
            if parsed.path == '/api/source-search':
                q_value = query.get('q', '')
                tvg_value = query.get('tvgId', '')
                if not q_value.strip() or len(q_value) > 120 or len(tvg_value) > 120:
                    self._json(
                        400,
                        {'error': 'Нужен параметр q длиной до 120 символов'},
                    )
                    return
                self._json(200, source_search(q_value, tvg_value))
                return
            if parsed.path == '/api/playlist-search':
                q_value = query.get('q', '')
                tvg_value = query.get('tvgId', '')
                mode_value = (query.get('mode') or 'channel').strip()
                if len(q_value) > 120 or len(tvg_value) > 120:
                    self._json(
                        400,
                        {'error': 'Параметры q и tvgId должны быть длиной до 120 символов'},
                    )
                    return
                if mode_value not in ('channel', 'playlist'):
                    self._json(
                        400,
                        {'error': 'Параметр mode должен быть channel или playlist'},
                    )
                    return
                self._json(200, playlist_search(q_value, tvg_value, mode_value))
                return
            if parsed.path == '/api/playlist-check':
                check_url = query.get('url', '')
                q_value = query.get('q', '')
                tvg_value = query.get('tvgId', '')
                parsed_check = urlparse(check_url)
                if (
                    parsed_check.scheme.lower() not in ('http', 'https')
                    or not parsed_check.netloc
                    or any(char.isspace() for char in check_url)
                    or len(q_value) > 120
                    or len(tvg_value) > 120
                ):
                    self._json(
                        400,
                        {'error': 'Нужен URL http/https, q и tvgId длиной до 120 символов'},
                    )
                    return
                self._json(200, playlist_check(check_url, q_value, tvg_value))
                return
            if parsed.path == '/api/epg-now':
                ids = [item for item in query.get('ids', '').split(',') if item]
                raw_names = query.get('names', '')
                names = json.loads(raw_names) if raw_names.startswith('[') else [
                    item for item in raw_names.split(',') if item
                ]
                self._json(200, epg_now(ids, names, force=query.get('force') == '1'))
                return
            if parsed.path in ('/api/overview', '/api/state'):
                settings = load_settings()
                cached = fetch_playlist(force=query.get('force') == '1')
                backups = sorted(BACKUP_DIR.glob('*'), reverse=True)[:30] if BACKUP_DIR.exists() else []
                stats = cached.get('groupStats')
                if stats is not None:
                    category_counts = {
                        group: len(entry['names']) for group, entry in stats.items() if group
                    }
                    category_details: dict[str, dict] = {}
                    for group_name in settings.get('category_order', []):
                        entry = stats.get(group_name)
                        category_details[group_name] = {
                            'channels': len(entry['names']) if entry else 0,
                            'streams': entry['streams'] if entry else 0,
                            'examples': list(entry['examples']) if entry else [],
                        }
                else:
                    unique_by_group: dict[str, set[str]] = {}
                    for channel in cached['channels']:
                        display = group_display_name(channel['name']) or channel['name']
                        unique_by_group.setdefault(channel['group'] or '', set()).add(canonical_key(display))
                    category_counts = {
                        group: len(names) for group, names in unique_by_group.items() if group
                    }
                    category_details = {}
                    for group_name in settings.get('category_order', []):
                        seen_names: set[str] = set()
                        examples: list[str] = []
                        stream_total = 0
                        for channel in cached['channels']:
                            if (channel['group'] or '') != group_name:
                                continue
                            stream_total += len(channel['streams'])
                            display = group_display_name(channel['name']) or channel['name']
                            key = canonical_key(display)
                            if key not in seen_names:
                                seen_names.add(key)
                                examples.append(display)
                        category_details[group_name] = {
                            'channels': len(seen_names),
                            'streams': stream_total,
                            'examples': examples,
                        }
                self._json(200, {
                    'published': cached['header'],
                    'awaitingBuild': awaiting_build(cached['header']),
                    'channels': len(cached['channels']),
                    'streams': sum(len(c['streams']) for c in cached['channels']),
                    'categories': settings.get('category_order', []),
                    'categoryCounts': category_counts,
                    'categoryDetails': category_details,
                    'counts': {
                        'excluded': len(settings.get('exclude_channels', [])),
                        'merges': len(settings.get('name_overrides', {})),
                        'preferred': len(settings.get('preferred_stream_urls', [])),
                        'blocked': len(settings.get('url_block_patterns', [])),
                    },
                    'sources': [
                        line.strip()
                        for line in (ROOT / 'config' / 'sources.txt').read_text(encoding='utf-8').splitlines()
                        if line.strip() and not line.startswith('#')
                    ],
                    'sourceStats': source_stats(force=query.get('force') == '1'),
                    'blockedPatterns': settings.get('url_block_patterns', []),
                    'players': available_players(),
                    'panelSettings': settings_payload(settings),
                    'disabledSources': [
                        line.strip()
                        for line in ((ROOT / 'config' / 'disabled_sources.txt').read_text(encoding='utf-8').splitlines()
                                     if (ROOT / 'config' / 'disabled_sources.txt').exists() else [])
                        if line.strip() and not line.startswith('#')
                    ],
                    'git': git_summary(query.get('force') == '1'),
                    'pendingBuild': reconcile_pending(),
                    'backups': [
                        {'name': item.name, 'time': datetime.fromtimestamp(item.stat().st_mtime).isoformat(timespec='minutes')}
                        for item in backups
                    ],
                    'journal': read_journal(20),
                })
                return
            if parsed.path == '/api/channels':
                cached = fetch_playlist(force=query.get('force') == '1')
                limit = min(int(query.get('limit', 150)), 5000)
                query_text = query.get('q', '')
                group = query.get('group', '')
                settings = load_settings()
                soft_urls = {
                    str(url) for url in settings.get('soft_exclude_urls', [])
                }
                exact_names = {
                    canonical_key(name)
                    for name in (settings.get('category_exact_names') or {})
                }
                preferred_urls = {
                    str(url) for url in settings.get('preferred_stream_urls', [])
                }
                logo_map = settings.get('logo_overrides') or {}
                logo_keys = (
                    {canonical_key(name) for name in logo_map}
                    if isinstance(logo_map, dict) else set()
                )
                excluded_keys = {
                    canonical_key(str(name)) for name in settings.get('exclude_channels', [])
                }
                merge_sources: dict[str, list[str]] = {}
                for src_key, target in (settings.get('name_overrides') or {}).items():
                    merge_sources.setdefault(canonical_key(str(target)), []).append(str(src_key))
                name_by_key = known_name_map()

                def channel_marks(entry: dict) -> list[str]:
                    marks = []
                    key = canonical_key(entry['name'])
                    if key in excluded_keys:
                        marks.append('в чёрном списке')
                    if key in exact_names:
                        marks.append('категория')
                    if any(url in preferred_urls for url in entry['streams']):
                        marks.append('первым поток')
                    if key in logo_keys:
                        marks.append('логотип')
                    def squash(value: str) -> str:
                        return re.sub(r'[\s\-]+', '', value)

                    others = [src for src in merge_sources.get(key, []) if squash(src) != squash(key)]
                    if others:
                        labels = [name_by_key.get(src) or prettify_key(src) for src in others]
                        marks.append('слияние: ' + ', '.join(labels))
                    return marks
                grouped = cached.get('grouped')
                if grouped is None:
                    by_key: dict[str, dict] = {}
                    grouped = []
                    for channel in cached['channels']:
                        display = group_display_name(channel['name']) or channel['name']
                        key = canonical_key(display)
                        entry = by_key.get(key)
                        if entry is None:
                            entry = {
                                'name': display, 'group': channel['group'],
                                'logo': channel.get('logo', ''), 'streams': [], 'tvgId': '',
                            }
                            by_key[key] = entry
                            grouped.append(entry)
                        if not entry['tvgId'] and channel.get('tvgId'):
                            entry['tvgId'] = channel['tvgId']
                        entry['streams'].extend(channel['streams'])
                        if not entry['group'] and channel['group']:
                            entry['group'] = channel['group']
                        if not entry['logo'] and channel.get('logo'):
                            entry['logo'] = channel['logo']
                    for entry in grouped:
                        joined = ' '.join(entry['streams'][:8])
                        entry['_keys'] = (canonical_key(entry['name']), canonical_key(joined))
                        entry['_norms'] = (normalize(entry['name']), normalize(joined))
                wanted, tokens = _prepared_query(query_text)
                scored = []
                for entry in grouped:
                    if group == '__none__':
                        if entry.get('group'):
                            continue
                    elif group and entry['group'] != group:
                        continue
                    if query_text.strip():
                        if '_keys' in entry:
                            score = _score_prepared(wanted, tokens, entry['_keys'], entry['_norms'])
                        else:
                            score = match_score(
                                query_text, entry['name'], ' '.join(entry['streams'][:8])
                            )
                        if score <= 0:
                            continue
                    else:
                        score = 1
                    scored.append((score, entry))
                scored.sort(key=lambda pair: (-pair[0], pair[1]['name'].lower()))
                result = [
                    {
                        'name': entry['name'],
                        'group': entry['group'],
                        'logo': entry.get('logo', ''),
                        'streams': entry['streams'][:8],
                        'softUrls': [url for url in entry['streams'][:8] if url in soft_urls],
                        'count': len(entry['streams']),
                        'tvgId': entry.get('tvgId', ''),
                        'marks': channel_marks(entry),
                    }
                    for _score, entry in scored[:limit]
                ]
                group_counts: dict[str, int] = {}
                for entry in grouped:
                    if entry['group']:
                        group_counts[entry['group']] = group_counts.get(entry['group'], 0) + 1
                self._json(200, {
                    'channels': result,
                    'total': len(scored),
                    'facets': {
                        'group': dict(sorted(
                            group_counts.items(),
                            key=lambda pair: (-pair[1], pair[0]),
                        )),
                    },
                })
                return
            if parsed.path == '/api/streams':
                cached = fetch_streams(force=query.get('force') == '1')
                all_items = cached['items']

                def csv(key: str) -> set[str]:
                    return {item for item in query.get(key, '').split(',') if item}

                query_text = query.get('q', '')
                statuses = csv('status')
                reasons = csv('reason')
                alive = query.get('alive', '')
                source = query.get('source', '')
                host = query.get('host', '').lower()
                group = query.get('group', '')
                epg = query.get('epg', '')
                shift = query.get('shift', '')
                exts = csv('ext')
                min_score = float(query.get('minScore', 0) or 0)
                sort = query.get('sort', 'name')
                grouped = query.get('grouped', '1') != '0'
                included_only = query.get('included') == '1'
                limit = min(int(query.get('limit', 100)), 1000)
                offset = max(int(query.get('offset', 0)), 0)

                prepared = cached.get('prepared')
                if query_text.strip() and prepared and len(prepared) == len(all_items):
                    wanted, tokens = _prepared_query(query_text)
                    scores = [
                        _score_prepared(wanted, tokens, keys, norms) for keys, norms in prepared
                    ]
                elif query_text.strip():
                    scores = [
                        match_score(query_text, item['name'], item['groupName'], item['url'], item['tvgId'])
                        for item in all_items
                    ]
                else:
                    scores = [0] * len(all_items)

                def matches(item: dict, score: int) -> bool:
                    return (
                        (not query_text.strip() or score > 0)
                        and (not statuses or item['status'] in statuses)
                        and (not reasons or item['reason'] in reasons)
                        and (alive == '' or item['alive'] == (alive == '1'))
                        and (not source or item['source'] == source)
                        and (not host or host in item['host'].lower())
                        and (not group or item['group'] == group)
                        and (epg == '' or item['epg'] == (epg == '1'))
                        and (shift == '' or item['shift'] == (shift == '1'))
                        and (not exts or item['ext'] in exts)
                        and (not included_only or item['inPlaylist'])
                        and item['monitorScore'] >= min_score
                    )

                matched_pairs = [
                    (item, score) for item, score in zip(all_items, scores) if matches(item, score)
                ]
                matched = [item for item, _score in matched_pairs]
                matched_urls = {item['url'] for item in matched}
                relevance = {item['url']: score for item, score in matched_pairs if score > 0}

                def stream_sort(item: dict) -> tuple:
                    lead = (-relevance.get(item['url'], 0),) if query_text.strip() else ()
                    return lead + sort_tail(item)

                def sort_tail(item: dict) -> tuple:
                    if sort == 'status':
                        order = list(STATUS_LABELS)
                        rank = order.index(item['status']) if item['status'] in order else len(order)
                        return (rank, item['name'].lower())
                    if sort == 'lastSeen':
                        return (item['lastSeen'], item['name'].lower())
                    if sort == 'score':
                        return (-item['monitorScore'], item['name'].lower())
                    return (
                        item['name'].lower(), not item['inPlaylist'],
                        not item['alive'], item['url'],
                    )

                page: list = []
                total_groups = 0
                if grouped:
                    groups_index = cached.get('groupsIndex')
                    if groups_index is None:
                        grouped_by_key: dict[str, dict] = {}
                        for item in all_items:
                            gentry = grouped_by_key.setdefault(item['groupKey'], {
                                'name': item['groupName'], 'streams': [],
                                'inPlaylist': 0, 'alive': 0, 'dead': 0,
                                'blacklisted': False, 'mergedFrom': set(),
                            })
                            gentry['streams'].append(item)
                            gentry['inPlaylist'] += bool(item['inPlaylist'])
                            gentry['alive'] += bool(item['alive'])
                            gentry['dead'] += 0 if item['alive'] else 1
                            gentry['blacklisted'] = (
                                gentry['blacklisted'] or item['blacklisted']
                            )
                            if item.get('mergedFrom'):
                                gentry['mergedFrom'].add(item['mergedFrom'])
                        groups_index = []
                        for gentry in grouped_by_key.values():
                            gentry['streams'].sort(key=lambda s: (
                                s.get('preferredRank') if s.get('preferredRank') is not None else 9999,
                                not s['inPlaylist'], not s['alive'], s['url'],
                            ))
                            groups_index.append({
                                'name': gentry['name'], 'streams': gentry['streams'],
                                'total': len(gentry['streams']),
                                'inPlaylist': gentry['inPlaylist'], 'alive': gentry['alive'],
                                'dead': gentry['dead'],
                                'blacklisted': gentry['blacklisted'],
                                'mergedFrom': sorted(gentry['mergedFrom']),
                            })
                    groups = []
                    for entry in groups_index:
                        hits = [s for s in entry['streams'] if s['url'] in matched_urls]
                        if not hits:
                            continue
                        streams = (
                            hits + [s for s in entry['streams'] if s['url'] not in matched_urls]
                        )[:60]
                        groups.append({
                            'name': entry['name'], 'streams': streams,
                            'matched': len(hits), 'total': entry['total'],
                            'inPlaylist': entry['inPlaylist'],
                            'alive': entry['alive'], 'dead': entry['dead'],
                            'blacklisted': entry['blacklisted'],
                            'mergedFrom': entry['mergedFrom'],
                        })
                    groups.sort(key=lambda item: stream_sort(item['streams'][0]))
                    total_groups = len(groups)
                    page = groups[offset:offset + limit]
                else:
                    matched.sort(key=stream_sort)
                    page = matched[offset:offset + limit]

                facets = cached.get('facets')
                if facets is None:
                    def facet(items: list, key: str) -> dict:
                        counts: dict[str, int] = {}
                        for item in items:
                            counts[str(item[key])] = counts.get(str(item[key]), 0) + 1
                        return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))

                    facets = {
                        'status': facet(all_items, 'status'),
                        'reason': facet(all_items, 'reason'),
                        'source': dict(list(facet(all_items, 'source').items())[:80]),
                        'group': facet([item for item in all_items if item['group']], 'group'),
                        'ext': facet(all_items, 'ext'),
                        'epg': facet(all_items, 'epg'),
                        'shift': facet(all_items, 'shift'),
                    }
                reason_labels = cached.get('reasonLabels')
                if reason_labels is None:
                    reason_labels = {}
                    for item in all_items:
                        if item['reason']:
                            reason_labels[item['reason']] = item['reasonLabel']
                self._json(200, {
                    'groups': page if grouped else [],
                    'items': [] if grouped else page,
                    'total': len(matched),
                    'totalGroups': total_groups,
                    'origin': cached['origin'],
                    'facets': facets,
                    'reasonLabels': reason_labels,
                    'statusLabels': STATUS_LABELS,
                })
                return
            if parsed.path == '/api/export':
                mode = query.get('mode', 'single')
                text = export_playlist(mode, query.get('category', ''))
                self._send(
                    200, text.encode('utf-8'), 'audio/x-mpegurl',
                    {'Content-Disposition': 'attachment; filename="playlist-export.m3u"'},
                )
                return
            if parsed.path == '/api/proxy':
                self._serve_proxy(query.get('url', ''))
                return
            if parsed.path.startswith('/api/hls/'):
                self._serve_hls(parsed.path)
                return
            static = (UI_DIR / (parsed.path.lstrip('/') or 'index.html')).resolve()
            if static.is_file() and static.is_relative_to(UI_DIR.resolve()):
                types = {
                    '.html': 'text/html; charset=utf-8',
                    '.js': 'text/javascript; charset=utf-8',
                    '.css': 'text/css; charset=utf-8',
                    '.svg': 'image/svg+xml',
                    '.json': 'application/json; charset=utf-8',
                    '.ico': 'image/x-icon',
                    '.png': 'image/png',
                }
                self._send(200, static.read_bytes(), types.get(static.suffix, 'application/octet-stream'))
                return
            self._send(404, b'Not found', 'text/plain')
        except (BrokenPipeError, ConnectionAbortedError):
            return
        except Exception as error:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            self._json(500, {'error': str(error)})

    def _post_allowed(self) -> bool:
        """Мутирующие запросы — только со своего же локального origin (не DNS-rebinding)."""
        port = self.server.server_address[1]
        allowed = {f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}'}
        if (self.headers.get('Host') or '').lower() not in allowed:
            return False
        origin = self.headers.get('Origin') or ''
        if origin and urlparse(origin).netloc.lower() not in allowed:
            return False
        return True

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._post_allowed():
            self._json(403, {'error': 'Запрещённый источник запроса'})
            return
        try:
            body = self._read_body()
            if parsed.path == '/api/quit':
                self._json(200, {'ok': True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if parsed.path == '/api/transcode-start':
                result = start_transcode(
                    str(body.get('url', '')), str(body.get('mode') or 'audio')
                )
                self._json(200, {'ok': True, **result})
                return
            if parsed.path == '/api/transcode-stop':
                stop_transcode(str(body.get('id', '')))
                self._json(200, {'ok': True})
                return
            if parsed.path == '/api/action':
                with _batch_lock:
                    if body.get('type') == 'apply-batch':
                        message = apply_batch(body.get('actions') or [])
                    else:
                        message = apply_action(body)
                invalidate_caches()
                self._json(200, {'ok': True, 'message': message})
                return
            if parsed.path == '/api/build':
                result = run_build(bool(body.get('noProbe', True)))
                invalidate_caches()
                self._json(200, result)
                return
            if parsed.path == '/api/publish':
                message = publish(str(body.get('message', '')))
                invalidate_caches()
                self._json(200, {'ok': True, 'message': message})
                return
            if parsed.path == '/api/undo':
                message = undo_last()
                invalidate_caches()
                self._json(200, {'ok': True, 'message': message})
                return
            if parsed.path == '/api/restore':
                name = str(body.get('name', ''))
                if not name or Path(name).name != name:
                    raise ValueError('Неверное имя бэкапа')
                backup = BACKUP_DIR / name
                if not backup.is_file():
                    raise ValueError('Бэкап не найден')
                target = backup_target(name)
                backup_file(target, 'restore')
                shutil.copy2(backup, target)
                append_journal('restore', {'backup': name}, '')
                invalidate_caches()
                mark_pending(['restore'])
                self._json(200, {'ok': True, 'message': f'Восстановлено: {name}'})
                return
            if parsed.path == '/api/probe':
                probe_target = str(body.get('url', ''))
                probe_result = probe_url(probe_target)
                record_local_probes([{'url': probe_target, **probe_result}])
                self._json(200, probe_result)
                return
            if parsed.path == '/api/probe-batch':
                urls = [str(item) for item in body.get('urls', [])][:60]
                with ThreadPoolExecutor(max_workers=10) as pool:
                    results = list(pool.map(
                        lambda item: {'url': item, **probe_url(item)}, urls
                    ))
                record_local_probes(results)
                self._json(200, {'results': results})
                return
            if parsed.path == '/api/preview':
                self._json(200, {'ok': True, 'message': preview_url(
                    str(body.get('url', '')), str(body.get('player', 'browser'))
                )})
                return
            self._json(404, {'error': 'Not found'})
        except Exception as error:  # noqa: BLE001
            self._json(400, {'error': str(error)})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8760)
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    address = ('127.0.0.1', args.port)
    server = ThreadingHTTPServer(address, PanelHandler)
    url = f'http://127.0.0.1:{args.port}/'
    log(f'Панель: {url}')
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    def _reaper() -> None:
        while True:
            time.sleep(60)
            sweep_transcodes()

    threading.Thread(target=_reaper, daemon=True).start()

    def warm() -> None:
        for attempt in range(3):
            if attempt:
                time.sleep(2)
            all_ok = True
            for path in ('/api/streams?limit=1', '/api/overview'):
                try:
                    with urlopen(
                        f'http://127.0.0.1:{args.port}{path}', timeout=120
                    ) as response:
                        response.read()
                except Exception as error:  # noqa: BLE001
                    all_ok = False
                    try:
                        log(f'Прогрев индекса не удался ({path}): {error}')
                    except Exception:  # noqa: BLE001
                        pass
            if all_ok:
                break

    threading.Timer(1.0, warm).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for session_id in list(_transcode_sessions):
            stop_transcode(session_id)
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
