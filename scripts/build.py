#!/usr/bin/env python3
"""Сборщик автообновляемого медиа-плейлиста.

Что делает:
  1. скачивает публичные M3U-источники из config/sources.txt;
  2. оставляет каналы России/СНГ (или каналы с совпавшим EPG);
  3. автоматически сопоставляет каналы с XMLTV (iptvx.one) по tvg-id/имени;
  4. проверяет потоки через ffprobe и оставляет до N рабочих потоков на канал
     (плеер при включённом folding сам переключится на следующий);
  5. сортирует каналы по категориям и даёт им официальные имена;
  6. публикует playlist.m3u и урезанный epg.xml.gz в output/.

Запуск в GitHub Actions: python scripts/build.py
Локальная проверка без ffprobe: python scripts/build.py --no-probe --epg-file <путь к epg.xml.gz>
"""

from __future__ import annotations

import argparse
import csv
import difflib
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr

ROOT = Path(__file__).resolve().parent.parent
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
MARK_RE = re.compile(r'[ⓈⓉⒼⓏⓇⓎⒻⒽⓁ✓]')
QUALITY_RE = re.compile(r'\b(hd|sd|4k|uhd|fhd|hdr|hevc|\d{3,4}[ip])\b', re.IGNORECASE)
BRACKET_RE = re.compile(r'[\(\[][^\)\]]*[\)\]]')
PAREN_RE = re.compile(r'\(([^)]*)\)')
SQUARE_RE = re.compile(r'\[[^\]]*\]')
SHIFT_RE = re.compile(r'\(\s*([+-]\d{1,2})\s*\)')
SHIFT_BARE_RE = re.compile(r'(?<!\w)\+(\d{1,2})\b', re.UNICODE)
REQ_OFFSET_RE = re.compile(r'req_offset[=_](\d+)', re.IGNORECASE)
QUALITY_ONLY_RE = re.compile(r'(hd|sd|4k|uhd|fhd|hdr|hevc|\d{3,4}[ip])', re.IGNORECASE)
COUNTRY_TAGS = {
    'RU', 'BY', 'UA', 'KZ', 'AM', 'AZ', 'GE', 'KG', 'MD', 'TJ', 'TM', 'UZ',
}
IGNORED_PARENS = {'архив', 'archive', 'архивная версия', 'запись', 'recap'}
BAD_CHARS_RE = re.compile(r'[^\w ]+', re.UNICODE)
EKANON_RE = re.compile(r'\.E\.F', re.IGNORECASE)
EKANON_TAIL_RE = re.compile(r'[0-9. ]*')
SPACE_RE = re.compile(r'\s+')

REASON_LABELS = {
    'probe': 'Не проходит проверку',
    'decode': 'Не декодируется',
    'black': 'Черный экран',
    'static': 'Застывший кадр',
    'hls': 'Просроченный или архив',
    'language': 'Не русский язык',
    'region': 'Региональный канал',
    'geoblock': 'Заглушка провайдера',
    'soft': 'Скрыт вручную',
    'excluded': 'Исключено вручную',
    '': 'Недоступен',
}

DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
)


def log(message: str) -> None:
    print(f'[{datetime.now(timezone.utc).strftime("%H:%M:%S")}] {message}', flush=True)


def normalize(value: str) -> str:
    """Приводит название канала к виду, пригодному для сравнения с EPG."""
    text = (value or '').lower().replace('ё', 'е')
    text = MARK_RE.sub(' ', text)
    text = BRACKET_RE.sub(' ', text)
    text = QUALITY_RE.sub(' ', text)
    text = BAD_CHARS_RE.sub(' ', text)
    text = SPACE_RE.sub(' ', text).strip()
    return text


def kept_parentheses(value: str) -> list[str]:
    """Скобки, которые нужно сохранить: регион/версия, но не HD/гео/сдвиг."""
    result: list[str] = []
    for inner in PAREN_RE.findall(value or ''):
        inner = inner.strip()
        if not inner:
            continue
        if QUALITY_ONLY_RE.fullmatch(inner):
            continue
        if re.fullmatch(r'[+-]?\d{1,2}', inner):
            continue
        if inner.upper() in COUNTRY_TAGS:
            continue
        if inner.lower() in IGNORED_PARENS:
            continue
        result.append(inner)
    return result


HOMOGLYPH_TABLE = str.maketrans('abcehkmoptxy', 'авсенкмортху')


def canonical_key(value: str) -> str:
    """Ключ для слияния имён: «ТВ3», «ТВ-3» и «ТВ 3» дают один ключ.

    В названиях часто смешаны латинские и кириллические двойники
    («РБK» с латинской K) — в кириллическом имени латиницу приводим к кириллице.
    """
    text = ''.join(char for char in (value or '').lower() if char.isalnum())
    text = text.replace('ё', 'е')
    if any('\u0400' <= char <= '\u04ff' for char in text):
        text = text.translate(HOMOGLYPH_TABLE)
    return text


def strip_ekanon_prefix(text: str) -> str:
    """Убирает мусорные префиксы E-Kanon до реального названия канала."""
    matches = list(EKANON_RE.finditer(text[:100]))
    if not matches:
        return text
    end = matches[-1].end()
    if any('\u0400' <= char <= '\u04ff' for char in text[:end]):
        return text
    tail = EKANON_TAIL_RE.match(text[end:])
    return text[end + (tail.end() if tail else 0):].lstrip()


def clean_official(value: str) -> str:
    """Читаемое имя: убирает HD/гео/сдвиг, но сохраняет регион в скобках."""
    text = (value or '').strip()
    text = strip_ekanon_prefix(text)
    text = MARK_RE.sub(' ', text)
    text = SHIFT_RE.sub(' ', text)
    text = SHIFT_BARE_RE.sub(' ', text)
    text = SQUARE_RE.sub(' ', text)

    def strip_unneeded(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner in kept_parentheses(value):
            return match.group(0)
        return ' '

    text = PAREN_RE.sub(strip_unneeded, text)
    text = QUALITY_RE.sub(' ', text)
    text = SPACE_RE.sub(' ', text).strip(' -–—')
    return text


def has_cyrillic(value: str) -> bool:
    return any('\u0400' <= char <= '\u04ff' for char in (value or ''))


def pick_russian_name(candidates: list[str], fallback: str = '') -> str:
    """Предпочитает кириллическое имя, не меняя английские каналы на случайный fallback."""
    cleaned = [clean_official(candidate) for candidate in candidates]
    cleaned = [candidate for candidate in cleaned if candidate]
    if not cleaned:
        return clean_official(fallback)
    russian = [candidate for candidate in cleaned if has_cyrillic(candidate)]
    if russian:
        return russian[0]
    return clean_official(fallback) or cleaned[0]


def pick_official_name(override: str, candidates: list[str], fallback: str = '') -> str:
    """Ручное переименование всегда выше автоматических справочников."""
    if clean_official(override):
        return clean_official(override)
    return pick_russian_name(candidates, fallback)


def resolve_name_override(value: str, overrides: dict[str, str]) -> str:
    """Finds an override using both raw and quality/region-cleaned name keys."""
    cleaned = clean_official(value)
    for candidate in (value, cleaned):
        for key in (canonical_key(candidate), normalize(candidate)):
            override = overrides.get(key)
            if override:
                return clean_official(override)
    return ''


def resolve_tvg_id_override(tvg_id: str, overrides: dict[str, str]) -> str:
    key = (tvg_id or '').split('@', 1)[0].strip().lower()
    return clean_official(overrides.get(key, ''))


def database_name_aliases(rows: list[dict[str, str | None]]) -> dict[str, str]:
    """Source/alt names with a verified Cyrillic alternative → Russian display name."""
    aliases: dict[str, str] = {}
    for row in rows:
        alternatives = [
            part.strip() for part in (row.get('alt_names') or '').split(';')
        ]
        russian = [name for name in alternatives if has_cyrillic(name)]
        if not russian:
            continue
        official = clean_official(russian[0])
        for alias in [row.get('name') or '', *alternatives]:
            key = canonical_key(clean_official(alias))
            if key:
                aliases.setdefault(key, official)
    return aliases


def resolve_russian_alias(candidates: list[str], alias_index: dict[str, str]) -> str:
    """Resolves only exact aliases backed by the channel database."""
    for candidate in candidates:
        key = canonical_key(clean_official(candidate))
        if key and key in alias_index:
            return alias_index[key]
    return ''


def with_source_details(official: str, source_name: str, shift: int) -> str:
    """Добавляет к каноническому имени регион и сдвиг из исходного плейлиста."""
    name = official.strip()
    for region in kept_parentheses(source_name):
        if region not in name:
            name = f'{name} ({region})'
    if '|' in source_name:
        detail = clean_official(source_name.split('|')[-1])
        if detail and detail.lower() not in name.lower() and len(detail) <= 40:
            name = f'{name} ({detail})'
    if shift and f'{shift:+d}' not in name:
        name = f'{name} ({shift:+d})'
    return name


def pick_display_name(raw_names: list[str], source_name: str) -> str:
    """Выбирает лучший display-name из XMLTV для данного канала."""
    cleaned = [clean_official(name) for name in raw_names]
    cleaned = [name for name in cleaned if name]
    if not cleaned:
        return clean_official(source_name)

    counts: dict[str, int] = {}
    for name in cleaned:
        counts[name] = counts.get(name, 0) + 1
    source_norm = normalize(source_name)
    best = max(
        cleaned,
        key=lambda name: (
            has_cyrillic(name),
            counts[name],
            difflib.SequenceMatcher(None, normalize(name), source_norm).ratio(),
            -len(name),
        ),
    )
    return best


def load_canonical_names(settings: dict) -> dict[str, str]:
    """site_id iptvx.one → чистое русское имя из iptv-org/epg."""
    url = settings.get(
        'canonical_names_url',
        'https://raw.githubusercontent.com/iptv-org/epg/master/'
        'sites/epg.iptvx.one/epg.iptvx.one.channels.xml',
    )
    try:
        root = ET.fromstring(fetch_text(url, timeout=60))
    except Exception as error:
        log(f'Не удалось загрузить справочник имён: {error}')
        return {}
    names: dict[str, str] = {}
    for element in root.iter('channel'):
        site_id = (element.get('site_id') or '').strip()
        name = clean_official(element.text or '')
        if site_id and name:
            names[site_id] = name
    log(f'Справочник официальных имён: {len(names)} записей')
    return names


def load_database_names(
    settings: dict,
) -> tuple[dict[str, str], dict[str, set[str]], dict[str, str]]:
    """ID iptv-org → (русское имя, категории из базы каналов)."""
    url = settings.get(
        'channels_csv_url',
        'https://raw.githubusercontent.com/iptv-org/database/master/data/channels.csv',
    )
    try:
        raw = fetch_text(url, timeout=120)
    except Exception as error:
        log(f'Не удалось загрузить channels.csv: {error}')
        return {}, {}, {}
    names: dict[str, str] = {}
    categories: dict[str, set[str]] = {}
    topic_map = settings.get('database_category_map', {})
    rows = list(csv.DictReader(io.StringIO(raw)))
    aliases = database_name_aliases(rows)
    for row in rows:
        channel_id = (row.get('id') or '').strip()
        if not channel_id:
            continue
        alternatives = [part.strip() for part in (row.get('alt_names') or '').split(';')]
        russian = [
            part for part in alternatives
            if any('\u0400' <= char <= '\u04ff' for char in part)
        ]
        name = clean_official(russian[0] if russian else row.get('name', ''))
        if name:
            names[channel_id.lower()] = name
        raw_categories = {
            part.strip().lower() for part in (row.get('categories') or '').split(';')
        }
        topics = set()
        for raw in raw_categories:
            for key, topic in topic_map.items():
                if key.lower() == raw:
                    topics.add(topic)
                    break
        if topics:
            categories[channel_id.lower()] = topics
    log(
        f'Справочник iptv-org/database: {len(names)} имён, '
        f'{len(categories)} категорий, {len(aliases)} русских алиасов'
    )
    return names, categories, aliases


def assign_category(channel: Channel, settings: dict) -> str:
    # Ручная категория из панели важнее ключевых слов.
    exact_keys = {
        canonical_key(value)
        for value in (channel.official_name, channel.tvg_name, channel.name)
        if value
    }
    for exact_name, exact_value in settings.get('category_exact_names', {}).items():
        if canonical_key(exact_name) in exact_keys:
            return exact_value
    name = normalize(f'{channel.name} {channel.official_name}')
    if any(keyword in name for keyword in settings.get('dnr_keywords', [])):
        return settings.get('dnr_category', 'ДНР')
    if any(normalize(keyword) in name for keyword in settings.get('region_keywords', [])):
        return settings.get('region_category', 'Регионы')
    if any(normalize(keyword) in name for keyword in settings.get('relax_name_keywords', [])):
        return settings.get('relax_category', 'Релакс')

    cng_category = settings.get('cng_category', 'СНГ')

    def unverified_fallback() -> str:
        if channel.trust_source in ('monitor', 'trusted', 'whitelist'):
            return settings.get('stable_category', 'Стабильные потоки')
        return settings.get('fallback_category', 'Дополнение')
    country = channel.country.strip().upper()
    tvg_id = (channel.tvg_id or '').lower()
    epg_id = (channel.epg_id or '').lower()
    is_russian = (
        country == 'RU'
        or '.ru@' in tvg_id
        or '.ru@' in epg_id
        or any(keyword in name for keyword in settings.get('russian_name_keywords', []))
    )
    is_cis = (
        (country in settings.get('country_categories', {}) and country != 'RU')
        or any(keyword in name for keyword in settings.get('cng_name_keywords', []))
        or any(suffix in tvg_id for suffix in settings.get('cng_id_suffixes', []))
        or any(suffix in epg_id for suffix in settings.get('cng_id_suffixes', []))
    )
    if is_cis:
        return cng_category

    primary = channel.group.split(';')[0].strip()
    normalized = normalize(primary)
    mapping = settings.get('category_map', {})
    mapped = ''
    for key, value in mapping.items():
        if normalize(key) == normalized:
            mapped = value
            break
    if not mapped:
        for key, value in mapping.items():
            if normalize(key) and normalize(key) in normalized:
                mapped = value
                break

    if is_russian:
        if mapped in settings.get('topic_categories', []):
            return mapped
        for db_id in {tvg_id.split('@')[0], epg_id.split('@')[0]}:
            for topic in settings.get('_database_categories', {}).get(db_id, ()):
                if topic in settings.get('topic_categories', []):
                    return topic
        for topic in settings.get('_epg_categories', {}).get(epg_id, ()):
            if topic in settings.get('topic_categories', []):
                return topic
        for topic, keywords in settings.get('topic_name_keywords', {}).items():
            if any(keyword in name for keyword in keywords):
                return topic
        return unverified_fallback()
    if mapped:
        return mapped
    if '.ru@' in tvg_id or '.ru@' in epg_id:
        return unverified_fallback()
    return settings.get('default_category', 'Дополнение')


@dataclass
class Channel:
    name: str
    tvg_name: str
    tvg_id: str
    logo: str
    group: str
    country: str
    url: str
    user_agent: str = ''
    referrer: str = ''
    source: str = ''
    norm_name: str = ''
    epg_id: str = ''
    epg_score: float = 0.0
    score: int = -1
    official_name: str = ''
    category: str = ''
    ch_number: int = 0
    tvg_shift: int = 0
    forced: bool = False
    reject_reason: str = ''
    trust_source: str = ''
    monitor_score: float = 0
    alive_days: int = 0
    light_check: bool = False
    last_seen: str = ''
    attrs: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.norm_name = normalize(self.tvg_name or self.name)


def index_russian_names_by_tvg_id(channels: list[Channel]) -> dict[str, str]:
    """Indexes observed Cyrillic channel names by their specific Russian tvg-id."""
    counts_by_id: dict[str, dict[str, int]] = {}
    for channel in channels:
        tvg_id = (channel.tvg_id or '').split('@', 1)[0].strip().lower()
        if not tvg_id.endswith('.ru'):
            continue
        name = clean_official(channel.tvg_name or channel.name)
        if not name or not has_cyrillic(name):
            continue
        counts = counts_by_id.setdefault(tvg_id, {})
        counts[name] = counts.get(name, 0) + 1
    return {
        tvg_id: max(names, key=names.get)
        for tvg_id, names in counts_by_id.items()
    }


def resolve_russian_tvg_name(tvg_id: str, names_by_tvg_id: dict[str, str]) -> str:
    key = (tvg_id or '').split('@', 1)[0].strip().lower()
    return names_by_tvg_id.get(key, '')


def read_settings(path: Path) -> dict:
    with path.open('r', encoding='utf-8') as handle:
        return json.load(handle)


def channel_to_state(channel: Channel) -> dict:
    return {
        'name': channel.name,
        'tvg_name': channel.tvg_name,
        'tvg_id': channel.tvg_id,
        'logo': channel.logo,
        'group': channel.group,
        'country': channel.country,
        'url': channel.url,
        'user_agent': channel.user_agent,
        'referrer': channel.referrer,
        'source': channel.source,
        'tvg_shift': channel.tvg_shift,
        'epg_id': channel.epg_id,
        'epg_score': channel.epg_score,
        'score': channel.score,
        'alive': channel.score >= 0,
        'reject_reason': channel.reject_reason,
        'trust_source': channel.trust_source,
        'monitor_score': channel.monitor_score,
        'alive_days': channel.alive_days,
        'last_seen': channel.last_seen or datetime.now(timezone.utc).isoformat(),
    }


def load_ru_monitor(settings: dict) -> dict[str, dict]:
    """Проверки из российской сети (home-ru) как авторитетный источник."""
    url = settings.get('ru_monitor_url', '')
    if not url or not settings.get('ru_monitor_enabled', True):
        return {}
    try:
        raw = json.loads(fetch_text(url, timeout=60))
    except Exception as error:
        log(f'EPG-монитор RU недоступен: {error}')
        return {}
    result: dict[str, dict] = {}
    for item in raw:
        stream_url = (item.get('url') or '').strip()
        if not stream_url:
            continue
        result[stream_url] = item
    log(f'Монитор RU: {len(result)} потоков с адресами')
    return result


def fresh_local_alive(entries: dict, max_age_days: int = 30, now: datetime | None = None) -> set[str]:
    """URL из локальной проверки панели, ещё не протухшие."""
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=max_age_days)
    fresh: set[str] = set()
    for url, stamp in (entries or {}).items():
        try:
            seen = datetime.fromisoformat(str(stamp))
        except ValueError:
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        if seen >= cutoff:
            fresh.add(str(url).strip())
    return fresh


def load_local_alive(max_age_days: int = 30) -> set[str]:
    """Потоки, подтверждённые локальной проверкой из панели (state/local_alive.json)."""
    path = ROOT / 'state' / 'local_alive.json'
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return set()
    entries = payload.get('urls') if isinstance(payload, dict) else payload
    result = fresh_local_alive(entries or {}, max_age_days)
    if result:
        log(f'Локально подтверждённых потоков: {len(result)}')
    return result


LOGO_PACK_REPO = 'tv-logo/tv-logos'
LOGO_PACK_BRANCH = 'main'
LOGO_PACK_CDN = f'https://cdn.jsdelivr.net/gh/{LOGO_PACK_REPO}@{LOGO_PACK_BRANCH}/'
LOGO_PACK_FOLDERS = (
    'countries/russia', 'countries/ukraine', 'countries/azerbaijan',
    'countries/lithuania', 'countries/international',
)

_TRANSLIT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'kh', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'shch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
    'і': 'i', 'ї': 'yi', 'є': 'ye', 'ґ': 'g',
}
_TRANSLIT_ALT = {'х': 'x', 'й': 'i', 'ы': 'y', 'щ': 'sch', 'ё': 'e', 'ю': 'iu', 'я': 'ia'}

LOGO_PACK_ALIASES = {
    'первыйканал': ('channel-one',),
    'россия1': ('russia-1',),
    'россия24': ('russia-24',),
    'рентв': ('ren-tv',),
    'спас': ('spas',),
    'культура': ('kultura', 'russia-culture'),
    'россиякультура': ('kultura', 'russia-culture'),
    'мир': ('mir',),
    'твцентр': ('tvcentr', 'tvc'),
    'звезда': ('zvezda',),
    'украина': ('ukraine-1',),
    'україна': ('ukraine-1',),
}
LOGO_PACK_NAME_ALIASES = {
    '1+1': ('1-plus-1',),
    '2+2': ('2-plus-2',),
}


def _transliterate(text: str, alt: bool = False) -> str:
    return ''.join(_TRANSLIT_ALT.get(char, _TRANSLIT.get(char, char)) if alt else _TRANSLIT.get(char, char) for char in text.lower())


def logo_slug_variants(name: str, epg_id: str = '') -> list[str]:
    """Варианты слага для поиска логотипа в паке tv-logo по имени/EPG-id канала."""
    variants: list[str] = []

    def add(value: str) -> None:
        cleaned = re.sub(r'[^a-z0-9]+', '-', value.lower()).strip('-')
        if cleaned and cleaned not in variants:
            variants.append(cleaned)

    for raw in (name, epg_id):
        lowered = str(raw or '').lower().replace('ё', 'е')
        if not lowered.strip():
            continue
        for slug in LOGO_PACK_NAME_ALIASES.get(re.sub(r'\s+', ' ', lowered).strip(), ()):
            add(slug)
        squashed = re.sub(r'[^a-zа-я0-9ієїґ]+', '', lowered)
        for slug in LOGO_PACK_ALIASES.get(squashed, ()):
            add(slug)
        tokens = [token for token in re.split(r'[^a-zа-я0-9ієїґ]+', lowered) if token]
        for alt in (False, True):
            converted = [_transliterate(token, alt) for token in tokens]
            add('-'.join(converted))
            add(''.join(converted))
            if converted and converted[-1] == 'tv':
                add('-'.join(converted[:-1]))
                add(''.join(converted[:-1]))
    return variants


def load_logo_pack(settings: dict) -> dict[str, str]:
    """Индекс логотипов tv-logo (единый стиль для тёмных фонов): слаг → URL."""
    if not settings.get('logo_pack_enabled', True):
        return {}
    paths: list[str] = []
    headers = {'Accept': 'application/vnd.github+json'}
    token = os.environ.get('GITHUB_TOKEN', '')
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        raw = json.loads(fetch_text(
            f'https://api.github.com/repos/{LOGO_PACK_REPO}/git/trees/{LOGO_PACK_BRANCH}?recursive=1',
            timeout=60, headers=headers,
        ))
        paths = [
            item['path'] for item in raw.get('tree', [])
            if item.get('type') == 'blob'
            and item['path'].lower().endswith(('.png', '.svg'))
            and item['path'].startswith(('countries/', 'misc/'))
        ]
    except Exception as error:  # noqa: BLE001
        log(f'Логотипы tv-logo: API недоступен ({error}), беру листинги папок')
        for folder in LOGO_PACK_FOLDERS:
            try:
                html = fetch_text(
                    f'https://github.com/{LOGO_PACK_REPO}/tree/{LOGO_PACK_BRANCH}/{folder}',
                    timeout=60,
                )
                paths.extend(sorted(set(re.findall(
                    r'"path":"(' + re.escape(folder) + r'/[^"/]+\.(?:png|svg))"', html, flags=re.I
                ))))
            except Exception as folder_error:  # noqa: BLE001
                log(f'Логотипы tv-logo ({folder}): {folder_error}')
    def _pack_priority(path: str) -> int:
        for rank, folder in enumerate(LOGO_PACK_FOLDERS):
            if path.startswith(folder + '/'):
                return rank
        return len(LOGO_PACK_FOLDERS) if path.startswith('countries/') else len(LOGO_PACK_FOLDERS) + 1

    paths.sort(key=lambda p: (_pack_priority(p), p))
    index: dict[str, str] = {}
    for path in paths:
        stem = path.rsplit('.', 1)[0].rsplit('/', 1)[-1].lower()
        url = LOGO_PACK_CDN + path
        for key in {stem, re.sub(r'-[a-z]{2}$', '', stem)}:
            if key:
                index.setdefault(key, url)
    if index:
        log(f'Логотипы tv-logo: {len(index)} ключей из {len(paths)} файлов')
    return index


WW_LOGO_CDN = 'https://cdn.worldwide-tv.dev/database/logos/'
WW_LOGO_DATA = (
    'https://raw.githubusercontent.com/worldwide-tv-logos/database/'
    + LOGO_PACK_BRANCH + '/data/'
)


def build_ww_index(channels: list[dict], external_ids: list[dict], logos: list[dict]) -> dict:
    """Индексы worldwide-tv-logos по CSV базы: iptv-org id / имя / слаг → ch_id."""
    logo_variants: dict[str, set[str]] = {}
    for row in logos:
        logo_variants.setdefault(str(row.get('channel') or ''), set()).add(str(row.get('variant') or ''))
    parents = {
        str(row.get('id') or ''): str(row.get('parent') or '')
        for row in channels if row.get('id')
    }

    def has_logo(ch_id: str) -> bool:
        seen: set[str] = set()
        current = ch_id
        while current and current not in seen:
            seen.add(current)
            if logo_variants.get(current):
                return True
            current = parents.get(current, '')
        return False

    by_iptv: dict[str, str] = {}
    for row in external_ids:
        if str(row.get('source') or '').startswith('iptv-org'):
            by_iptv.setdefault(str(row.get('external_id') or '').lower(), str(row.get('channel_id') or ''))
    by_name: dict[str, str] = {}
    by_slug: dict[str, str] = {}
    for row in channels:
        ch_id = str(row.get('id') or '')
        if not ch_id or not has_logo(ch_id):
            continue
        names = [str(row.get('name') or '')]
        names += [a.strip() for a in str(row.get('aliases') or '').split(';') if a.strip()]
        for nm in names:
            if nm:
                by_name.setdefault(canonical_key(nm), ch_id)
        slug = str(row.get('slug') or '').lower()
        if slug:
            by_slug.setdefault(slug, ch_id)
            by_slug.setdefault(slug.rsplit('.', 1)[0] if '.' in slug else slug, ch_id)
    return {
        'by_iptv': by_iptv, 'by_name': by_name, 'by_slug': by_slug,
        'logos': logo_variants, 'parents': parents,
    }


def ww_logo_url(index: dict, ch_id: str) -> str:
    """URL логотипа worldwide (тёмный вариант предпочтителен), с наследованием от родителя."""
    parents = index.get('parents') or {}
    variants_by_channel = index.get('logos') or {}
    seen: set[str] = set()
    current = ch_id
    while current and current not in seen:
        seen.add(current)
        variants = variants_by_channel.get(current) or set()
        if variants:
            suffix = '.white' if 'white' in variants else ''
            return WW_LOGO_CDN + current + suffix + '.png'
        current = parents.get(current, '')
    return ''


def load_worldwide_logos(settings: dict) -> dict:
    """Индекс worldwide-tv-logos: единый очищенный стиль, тёмные варианты для тёмных тем."""
    if not settings.get('ww_logo_enabled', True):
        return {}
    try:
        parsed = {}
        for name in ('channels', 'external_ids', 'logos'):
            parsed[name] = list(csv.DictReader(io.StringIO(
                fetch_text(WW_LOGO_DATA + name + '.csv', timeout=120)
            )))
        index = build_ww_index(parsed['channels'], parsed['external_ids'], parsed['logos'])
        log(f"Логотипы worldwide-tv: каналов с логотипами {len(index['logos'])}")
        return index
    except Exception as error:  # noqa: BLE001
        log(f'Логотипы worldwide-tv недоступны: {error}')
        return {}


def load_known_streams(path: Path, max_age_days: int) -> list[Channel]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as error:
        log(f'Не удалось прочитать состояние потоков: {error}')
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    restored: list[Channel] = []
    for item in payload:
        try:
            seen = datetime.fromisoformat(item['last_seen'])
        except (KeyError, ValueError):
            continue
        if seen < cutoff:
            continue
        restored.append(
            Channel(
                name=item.get('name', ''),
                tvg_name=item.get('tvg_name', item.get('name', '')),
                tvg_id=item.get('tvg_id', ''),
                logo=item.get('logo', ''),
                group=item.get('group', ''),
                country=item.get('country', ''),
                url=item.get('url', ''),
                user_agent=item.get('user_agent', ''),
                referrer=item.get('referrer', ''),
                source='state',
                tvg_shift=int(item.get('tvg_shift', 0) or 0),
                epg_id=item.get('epg_id', ''),
                epg_score=float(item.get('epg_score', 0) or 0),
                score=int(item.get('score', -1)),
                reject_reason=item.get('reject_reason', ''),
                trust_source=item.get('trust_source', ''),
                monitor_score=float(item.get('monitor_score', 0)),
                alive_days=int(item.get('alive_days', 0) or 0),
                last_seen=item.get('last_seen', ''),
            )
        )
    log(f'Из состояния восстановлено потоков: {len(restored)}')
    return restored


def save_known_streams(path: Path, channels: list[Channel]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state = [channel_to_state(channel) for channel in channels]
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=1) + '\n', encoding='utf-8'
    )
    log(f'Состояние сохранено: {len(state)} потоков '
        f'({sum(1 for item in state if item["alive"])} живых)')


def fetch_text(url: str, timeout: int = 90, headers: dict | None = None) -> str:
    merged = {'User-Agent': DEFAULT_UA, **(headers or {})}
    request = Request(url, headers=merged)
    with urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return raw.decode('utf-8-sig', errors='replace')


def fetch_binary(url: str, destination: Path, timeout: int = 180) -> None:
    request = Request(url, headers={'User-Agent': DEFAULT_UA})
    destination.parent.mkdir(parents=True, exist_ok=True)
    with urlopen(request, timeout=timeout) as response, destination.open('wb') as out:
        while chunk := response.read(1024 * 1024):
            out.write(chunk)


def parse_m3u(text: str, source: str) -> list[Channel]:
    channels: list[Channel] = []
    pending: tuple[dict[str, str], str, list[tuple[str, str]]] | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith('#EXTINF:'):
            attrs = dict(ATTR_RE.findall(line))
            name = line.rsplit(',', 1)[-1].strip() if ',' in line else ''
            pending = (attrs, name, [])
        elif line.startswith('#EXTVLCOPT:') and pending is not None:
            key, sep, value = line[len('#EXTVLCOPT:'):].partition('=')
            if sep:
                pending[2].append((key.strip().lower(), value.strip()))
        elif line and not line.startswith('#') and pending is not None:
            attrs, name, options = pending
            name = unquote(name)
            attrs = {key: unquote(value) for key, value in attrs.items()}
            shift_match = SHIFT_RE.search(name)
            tvg_shift = int(shift_match.group(1)) if shift_match else 0
            if not tvg_shift:
                id_shift = re.search(r'-(pl|m)(\d{1,2})$', attrs.get('tvg-id', '').lower())
                if id_shift:
                    value = int(id_shift.group(2))
                    tvg_shift = value if id_shift.group(1) == 'pl' else -value
            if not tvg_shift and REQ_OFFSET_RE.search(line):
                # req_offset — запись с временным сдвигом, а не прямой эфир.
                tvg_shift = 1
            if not tvg_shift:
                bare_shift = SHIFT_BARE_RE.search(name)
                if bare_shift:
                    value = int(bare_shift.group(1))
                    if -12 <= value <= 12:
                        tvg_shift = value
            if not -12 <= tvg_shift <= 12:
                tvg_shift = 0
            user_agent = attrs.get('http-user-agent', '')
            referrer = attrs.get('http-referrer', '')
            for key, value in options:
                if key == 'http-user-agent':
                    user_agent = value
                elif key == 'http-referrer':
                    referrer = value
            channels.append(
                Channel(
                    name=name,
                    tvg_name=attrs.get('tvg-name', name),
                    tvg_id=attrs.get('tvg-id', ''),
                    logo=attrs.get('tvg-logo', ''),
                    group=attrs.get('group-title', ''),
                    country=attrs.get('tvg-country', ''),
                    url=line,
                    user_agent=user_agent,
                    referrer=referrer,
                    source=source,
                    tvg_shift=tvg_shift,
                    attrs=attrs,
                )
            )
            pending = None
    return channels


def epg_icon_url(channel_xml: str) -> str:
    match = re.search(r'<icon[^>]+src="([^"]+)"', channel_xml or '')
    return match.group(1) if match else ''


def load_epg_channels(
    epg_path: Path,
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, str], dict[str, str], dict[str, str]]:
    """Читает только блок <channel> в начале XMLTV (до первого <programme>)."""
    by_id: dict[str, list[str]] = {}
    raw_by_id: dict[str, list[str]] = {}
    xml_by_id: dict[str, str] = {}
    tv_attrs: dict[str, str] = {}
    icons_by_id: dict[str, str] = {}

    with gzip.open(epg_path, 'rb') as source:
        context = ET.iterparse(source, events=('start', 'end'))
        for event, element in context:
            if event == 'start' and element.tag == 'tv':
                tv_attrs = dict(element.attrib)
            elif event == 'start' and element.tag == 'programme':
                break
            elif event == 'end' and element.tag == 'channel':
                channel_id = element.get('id', '')
                if channel_id:
                    names = []
                    raw_names = []
                    for node in element.findall('display-name'):
                        raw = (node.text or '').strip()
                        normalized = normalize(raw)
                        if normalized:
                            names.append(normalized)
                            raw_names.append(raw)
                    by_id[channel_id] = names
                    raw_by_id[channel_id] = raw_names
                    xml_by_id[channel_id] = ET.tostring(element, encoding='unicode')
                    icon = epg_icon_url(xml_by_id[channel_id])
                    if icon:
                        icons_by_id[channel_id] = icon
                element.clear()

    log(f'EPG: прочитано {len(by_id)} каналов')
    return by_id, raw_by_id, xml_by_id, tv_attrs, icons_by_id


def build_name_index(by_id: dict[str, list[str]]) -> tuple[dict[str, list[str]], list[str]]:
    name_to_ids: dict[str, list[str]] = {}
    for channel_id, names in by_id.items():
        for name in names:
            name_to_ids.setdefault(name, []).append(channel_id)
    return name_to_ids, list(name_to_ids)


def build_token_index(name_to_ids: dict[str, list[str]]) -> dict[str, list[str]]:
    """Дешёвый индекс по словам названия: не перебираем все тысячи каналов EPG."""
    index: dict[str, set[str]] = {}
    for name, ids in name_to_ids.items():
        for token in name.split():
            if len(token) >= 3:
                index.setdefault(token, set()).update(ids)
    return {token: sorted(ids) for token, ids in index.items()}


def match_epg(
    channel: Channel,
    by_id: dict[str, list[str]],
    name_to_ids: dict[str, list[str]],
    token_index: dict[str, list[str]],
) -> tuple[str, float]:
    if channel.tvg_id and channel.tvg_id in by_id:
        return channel.tvg_id, 1.0

    candidates = [channel.norm_name, normalize(channel.name)]
    for candidate in candidates:
        if candidate and candidate in name_to_ids:
            return name_to_ids[candidate][0], 1.0

    best_id, best_score = '', 0.0
    for candidate in candidates:
        if not candidate:
            continue
        scores: dict[str, float] = {}
        for token in candidate.split():
            if len(token) < 3:
                continue
            ids = token_index.get(token, [])
            if len(ids) > 300:  # слишком общее слово — мало пользы
                continue
            for channel_id in ids:
                if channel_id in scores:
                    continue
                score = max(
                    difflib.SequenceMatcher(None, candidate, known).ratio()
                    for known in by_id[channel_id][:4]
                )
                if score >= 0.82:
                    scores[channel_id] = score
        if scores:
            channel_id = max(scores, key=scores.get)
            if scores[channel_id] > best_score:
                best_id, best_score = channel_id, scores[channel_id]
    return best_id, best_score


def is_blocked(channel: Channel, settings: dict) -> bool:
    haystack = f'{channel.name} {channel.group}'.lower()
    for word in settings.get('exclude_words', []):
        if word.lower() in haystack:
            return True
    return not channel.url.lower().startswith(('http://', 'https://'))


def is_priority(channel: Channel, wanted: set[str]) -> bool:
    return canonical_key(channel.tvg_name or channel.name) in wanted


def in_focus(channel: Channel, settings: dict) -> bool:
    codes = {str(code).upper() for code in settings.get('countries', [])}
    if channel.country.strip().upper() in codes:
        return True
    tvg_id = channel.tvg_id.lower()
    if any(suffix in tvg_id for suffix in settings.get('tvg_id_suffixes', [])):
        return True
    group = normalize(channel.group)
    name = normalize(channel.name)
    for word in settings.get('country_words', []):
        normalized = normalize(word)
        if not normalized:
            continue
        if normalized in group:
            return True
        # Слова вроде «Georgia» дают ложные срабатывания в названиях,
        # поэтому в имени канала ищем только кириллические варианты.
        cyrillic = any('\u0400' <= char <= '\u04ff' for char in normalized)
        if cyrillic and normalized in name:
            return True
    return False


def probe(channel: Channel, settings: dict) -> int:
    """Возвращает оценку потока (чем больше, тем лучше) или -1, если мёртв."""
    command = ['ffprobe', '-v', 'error', '-print_format', 'json', '-show_streams', '-show_format']
    headers = [f'User-Agent: {channel.user_agent or settings.get("user_agent", DEFAULT_UA)}']
    if channel.referrer:
        headers.append(f'Referer: {channel.referrer}')
    command += ['-headers', '\r\n'.join(headers) + '\r\n', channel.url]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=int(settings.get('probe_timeout_seconds', 12)),
        )
    except (subprocess.TimeoutExpired, OSError):
        return -1
    if result.returncode != 0:
        return -1
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        return -1

    videos = [stream for stream in info.get('streams', []) if stream.get('codec_type') == 'video']
    if not videos:
        return -1
    width = int(videos[0].get('width') or 0)
    height = int(videos[0].get('height') or 0)
    score = width * height or 1
    if channel.url.startswith('https://'):
        score += 1_000_000
    return score


def probe_with_retry(channel: Channel, settings: dict) -> int:
    for _attempt in range(max(1, int(settings.get('probe_retries', 2)))):
        score = probe(channel, settings)
        if score >= 0:
            return score
    return -1


def inspect_manifest(url: str, channel: Channel, settings: dict) -> str | None:
    headers = {
        'User-Agent': channel.user_agent or settings.get('user_agent', DEFAULT_UA),
    }
    if channel.referrer:
        headers['Referer'] = channel.referrer
    try:
        with urlopen(Request(url, headers=headers), timeout=12) as response:
            return response.read(200_000).decode('utf-8', errors='replace')
    except Exception:
        return None


def black_frame_ok(channel: Channel, settings: dict) -> bool:
    """Отсекает потоки, у которых первые секунды — чёрный экран."""
    command = [
        'ffmpeg', '-hide_banner', '-v', 'info',
        '-user_agent', channel.user_agent or settings.get('user_agent', DEFAULT_UA),
    ]
    if channel.referrer:
        command += ['-headers', f'Referer: {channel.referrer}\r\n']
    command += [
        '-ss', '2',
        '-i', channel.url,
        '-t', str(int(settings.get('black_check_seconds', 8))),
        '-vf', 'blackdetect=d=4:pix_th=0.10',
        '-f', 'null', '-',
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=int(settings.get('decode_timeout_seconds', 15)) + 8,
        )
    except (subprocess.TimeoutExpired, OSError):
        return True  # не удалось проверить — не наказываем
    if result.returncode != 0:
        return False
    return 'black_start:' not in result.stderr


def static_frame_ok(channel: Channel, settings: dict) -> bool:
    """Отсекает потоки с застывшей рекламной картинкой вместо эфира."""
    def frame(at_second: int) -> bytes | None:
        command = [
            'ffmpeg', '-v', 'error',
            '-user_agent', channel.user_agent or settings.get('user_agent', DEFAULT_UA),
            '-ss', str(at_second),
            '-i', channel.url,
            '-frames:v', '1',
            '-vf', 'scale=32:18,format=gray',
            '-f', 'rawvideo', '-',
        ]
        if channel.referrer:
            command.insert(4, '-headers')
            command.insert(5, f'Referer: {channel.referrer}\r\n')
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=int(settings.get('decode_timeout_seconds', 15)),
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode != 0:
            return None
        return result.stdout[:576] if len(result.stdout) >= 576 else None

    first_at = int(settings.get('static_frame_first_second', 3))
    second_at = first_at + int(settings.get('static_frame_interval_seconds', 7))
    first = frame(first_at)
    second = frame(second_at)
    if first is None or second is None:
        return True  # проверить не удалось — не наказываем поток
    difference = sum(abs(a - b) for a, b in zip(first, second)) / len(first)
    return difference >= float(settings.get('static_diff_threshold', 2.0))


def hls_freshness_ok(channel: Channel, settings: dict) -> bool:
    """Отсекает VOD/заглушки и сильно просроченные HLS-плейлисты."""
    url = channel.url
    if '.m3u8' not in url.lower():
        return True
    if not settings.get('hls_check', True):
        return True

    body = inspect_manifest(url, channel, settings)
    if body is None:
        return True  # проверить не удалось — не наказываем stream
    if '#EXT-X-ENDLIST' in body or 'PLAYLIST-TYPE:VOD' in body.upper():
        return False
    lowered = body.lower()
    if any(word in lowered for word in ('geoblock', 'geo-block', 'not available', 'access denied')):
        return False

    dates = re.findall(r'#EXT-X-PROGRAM-DATE-TIME:([^\r\n]+)', body)
    if not dates:
        variants = [
            line.strip() for line in body.splitlines()
            if line.strip() and not line.startswith('#')
        ]
        if variants:
            variant_url = urljoin(url, variants[0])
            variant = inspect_manifest(variant_url, channel, settings)
            if variant and '#EXT-X-ENDLIST' in variant:
                return False
            dates = re.findall(r'#EXT-X-PROGRAM-DATE-TIME:([^\r\n]+)', variant or '')
    if dates:
        try:
            stamp = datetime.fromisoformat(dates[-1].strip().replace('Z', '+00:00'))
            age_minutes = (datetime.now(timezone.utc) - stamp).total_seconds() / 60
            if age_minutes > int(settings.get('max_segment_age_minutes', 120)):
                return False
        except ValueError:
            pass
    return True


def decode_frame_ok(channel: Channel, settings: dict) -> bool:
    """Пробует реально декодировать кадр — ловит «живые» ffprobe-заглушки."""
    command = [
        'ffmpeg', '-v', 'error',
        '-user_agent', channel.user_agent or settings.get('user_agent', DEFAULT_UA),
    ]
    if channel.referrer:
        command += ['-headers', f'Referer: {channel.referrer}\r\n']
    command += ['-i', channel.url, '-frames:v', '1', '-f', 'null', '-']
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=int(settings.get('decode_timeout_seconds', 15)),
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def quick_alive(channel: Channel, settings: dict) -> bool:
    """Лёгкая проверка для каналов без EPG: ответ сервера, без ffprobe/декодирования."""
    headers = {'User-Agent': channel.user_agent or settings.get('user_agent', DEFAULT_UA)}
    if channel.referrer:
        headers['Referer'] = channel.referrer
    try:
        with urlopen(
            Request(channel.url, headers=headers), timeout=int(settings.get('quick_timeout_seconds', 5))
        ) as response:
            return response.status in (200, 206) and bool(response.read(64))
    except Exception:
        return False


def check_streams(channels: list[Channel], settings: dict, no_probe: bool) -> None:
    monitor = settings.get('_ru_monitor', {})
    local_alive = settings.get('_local_alive') or set()
    prefixes = tuple(settings.get('trusted_source_prefixes', []))

    def mark_trusted(channel: Channel) -> None:
        if channel.forced:
            channel.trust_source = 'whitelist'
            channel.score = 1
            return
        entry = monitor.get(channel.url.strip())
        if (
            entry
            and entry.get('included') is True
            and float(entry.get('score') or 0) >= int(settings.get('ru_monitor_min_score', 50))
        ):
            channel.trust_source = 'monitor'
            channel.monitor_score = float(entry.get('score') or 0)
            channel.score = 1000 + channel.monitor_score
            if entry.get('ua_required') and not channel.user_agent:
                channel.user_agent = DEFAULT_UA
            return
        if channel.url.strip() in local_alive:
            # Работает с домашнего IP, хотя облачная проверка его не осилила.
            channel.trust_source = 'local'
            channel.score = 500
            return
        if prefixes and channel.url.startswith(prefixes):
            channel.trust_source = 'trusted'
            channel.score = 500

    for channel in channels:
        mark_trusted(channel)
        if no_probe and not channel.trust_source:
            channel.score = 1

    if no_probe:
        return

    untrusted = [channel for channel in channels if not channel.trust_source]
    checkable = [channel for channel in untrusted if not channel.light_check]
    light = [channel for channel in untrusted if channel.light_check]
    trusted_count = len(channels) - len(untrusted)
    if trusted_count:
        log(f'Доверенных потоков без облачной проверки: {trusted_count}')

    workers = int(settings.get('parallel', 16))
    if light:
        log(f'Быстрая проверка {len(light)} потоков без EPG…')
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(quick_alive, channel, settings): channel for channel in light}
            for future in as_completed(futures):
                channel = futures[future]
                if future.result():
                    channel.score = 1
                else:
                    channel.score = -1
                    channel.reject_reason = 'probe'
        log(f'Живых после быстрой проверки: '
            f'{sum(1 for channel in light if channel.score >= 0)} из {len(light)}')

    log(f'Проверяю {len(checkable)} потоков ({workers} параллельно) через ffprobe…')
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(probe_with_retry, channel, settings): channel for channel in checkable}
        for future in as_completed(futures):
            futures[future].score = future.result()
            if futures[future].score < 0:
                futures[future].reject_reason = 'probe'
    alive = [channel for channel in checkable if channel.score >= 0]
    log(f'Живых потоков после ffprobe: {len(alive)} из {len(checkable)}')

    if alive and settings.get('decode_check', True):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(decode_frame_ok, channel, settings): channel for channel in alive
            }
            for future in as_completed(futures):
                if not future.result():
                    futures[future].score = -1
                    futures[future].reject_reason = 'decode'
        alive = [channel for channel in checkable if channel.score >= 0]
        log(f'Живых потоков после декодирования кадра: {len(alive)}')

    if alive and settings.get('black_check', True):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(black_frame_ok, channel, settings): channel for channel in alive
            }
            for future in as_completed(futures):
                if not future.result():
                    futures[future].score = -1
                    futures[future].reject_reason = 'black'
        alive = [channel for channel in checkable if channel.score >= 0]
        log(f'Живых потоков после проверки на чёрный экран: {len(alive)}')

    if alive and settings.get('static_check', True):
        static_rejected = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(static_frame_ok, channel, settings): channel for channel in alive
            }
            for future in as_completed(futures):
                if not future.result():
                    futures[future].score = -1
                    futures[future].reject_reason = 'static'
                    static_rejected += 1
        settings['_static_rejected'] = static_rejected
        alive = [channel for channel in checkable if channel.score >= 0]
        log(f'Живых потоков после проверки на статику: {len(alive)} '
            f'(отсеяно {static_rejected})')

    if alive and settings.get('hls_check', True):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(hls_freshness_ok, channel, settings): channel for channel in alive
            }
            for future in as_completed(futures):
                if not future.result():
                    futures[future].score = -1
                    futures[future].reject_reason = 'hls'
        log(f'Живых потоков после проверки HLS: '
            f'{sum(1 for channel in checkable if channel.score >= 0)}')


def stability_key(channel: Channel, settings: dict) -> tuple:
    """Стабильные и проверенные потоки идут первыми."""
    reputation = settings.get('_source_reputation', {}).get(channel.source, {})
    trust_rank = {
        'monitor': 5,
        'whitelist': 4,
        'trusted': 3,
    }.get(channel.trust_source, 2 if channel.score >= 0 else 0)
    priority_names = settings.get('_priority_names', set())
    preferred_rank = settings.get('_preferred_stream_rank', {}).get(channel.url, 999)
    group_key = canonical_key(clean_official(channel.tvg_name or channel.name))
    primary_url = settings.get('_primary_urls', {}).get(group_key, '')
    # Ранее выбранный основной поток держим первым, пока он жив:
    # от его URL зависит, узнает ли плеер канал после обновления плейлиста.
    is_primary = bool(primary_url) and channel.url == primary_url
    return (
        preferred_rank,
        1 if is_primary else 0,
        trust_rank,
        min(int(channel.alive_days), 30),
        round(float(channel.monitor_score), 2),
        round(float(reputation.get('alive_ratio', 0) or 0), 3),
        int(reputation.get('days', 0) or 0),
        channel.norm_name in priority_names,
        channel.epg_score,
        bool(channel.epg_id),
        max(0, int(channel.score)),
    )


def write_info_channel(output_dir: Path, base_url: str, settings: dict) -> str:
    """Делает крошечный чёрный поток для канала со временем обновления."""
    if not settings.get('info_channel_enabled', True):
        return ''
    if not base_url.startswith(('http://', 'https://')):
        return ''
    if not shutil.which('ffmpeg'):
        log('ffmpeg не найден — канал «Обновление плейлиста» пропущен')
        return ''
    output_dir.mkdir(parents=True, exist_ok=True)
    segment = output_dir / 'info.ts'
    if not segment.exists():
        command = [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=25:d=2',
            '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono',
            '-t', '2', '-c:v', 'libx264', '-preset', 'ultrafast',
            '-c:a', 'aac', '-f', 'mpegts', str(segment),
        ]
        try:
            subprocess.run(command, capture_output=True, text=True, timeout=120)
        except (subprocess.TimeoutExpired, OSError):
            segment.unlink(missing_ok=True)
    if not segment.exists():
        return ''
    (output_dir / 'info.m3u8').write_text(
        '#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n'
        '#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:2.0,\ninfo.ts\n#EXT-X-ENDLIST\n',
        encoding='utf-8',
    )
    return f'{base_url.rstrip("/")}/info.m3u8'


def validate_playlist(streams: list[Channel], settings: dict) -> None:
    """Перед публикацией проверяем структуру плейлиста."""
    by_number: dict[int, str] = {}
    for channel in streams:
        if channel.ch_number <= 0:
            continue
        name = channel.official_name or channel.name
        if channel.ch_number in by_number and by_number[channel.ch_number] != name:
            raise ValueError('дубли ch-number у разных каналов')
        by_number[channel.ch_number] = name
    if any(channel.tvg_shift for channel in streams):
        raise ValueError('в плейлисте найден tvg-shift')
    if len(by_number) < int(settings.get('min_channels', 20)):
        raise ValueError(f'слишком мало каналов: {len(by_number)}')


def write_playlist(streams: list[Channel], output_dir: Path, settings: dict, base_url: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    refresh = int(settings.get('refresh_hours', 6))
    unique_channels = len({stream.ch_number for stream in streams if stream.ch_number > 0})
    header = f'#EXTM3U refresh="{refresh}"'
    if settings.get('include_epg_in_header', False):
        epg_sources = [
            str(url) for url in [settings.get('epg_url', ''), *settings.get('extra_epg_urls', [])]
            if url
        ]
        if epg_sources:
            header += f' url-tvg="{",".join(epg_sources)}"'
    lines = [
        header,
        f'# Generated {datetime.now(timezone.utc).isoformat()} — '
        f'{unique_channels} channels / {len(streams)} streams',
        f'# Live streams: {sum(1 for c in streams if c.score >= 0)}, '
        f'backup streams: {sum(1 for c in streams if c.score < 0)}',
    ]
    info_url = write_info_channel(output_dir, base_url, settings)
    if info_url:
        msk = datetime.now(timezone.utc) + timedelta(hours=3)
        stamp = msk.strftime('%d.%m %H:%M МСК')
        lines.insert(
            3,
            f'#EXTINF:-1 ch-number="0" group-title="Инфо" '
            f'tvg-name="Обновлено: {stamp}",Обновлено: {stamp}',
        )
        lines.insert(4, info_url)

    def safe(value: str) -> str:
        return value.replace('"', "'")

    for channel in streams:
        name = (
            (settings.get('stream_name_overrides') or {}).get(channel.url)
            or channel.official_name
            or clean_official(channel.name)
        )
        attrs = [f'ch-number="{channel.ch_number}"']
        if channel.epg_id:
            attrs.append(f'tvg-id="{safe(channel.epg_id)}"')
        attrs.append(f'tvg-name="{safe(name)}"')
        overrides = settings.get('_logo_overrides') or {
            canonical_key(name): url
            for name, url in settings.get('logo_overrides', {}).items() if url
        }
        override = (
            overrides.get(canonical_key(name))
            or overrides.get(canonical_key(channel.tvg_name or channel.name))
        )
        pack_url = ''
        logo_pack = settings.get('_logo_pack') or {}
        if logo_pack and not override:
            for variant in (
                logo_slug_variants(name, channel.epg_id or '')
                + logo_slug_variants(channel.tvg_name or '', '')
            ):
                pack_url = logo_pack.get(variant, '')
                if pack_url:
                    break
        ww_url = ''
        ww_index = settings.get('_ww_logos') or {}
        if ww_index and not override and not pack_url:
            ww_candidates: list[str] = []
            for raw_id in (channel.tvg_id or '', channel.epg_id or ''):
                hit = ww_index.get('by_iptv', {}).get(str(raw_id).lower()) if raw_id else ''
                if hit:
                    ww_candidates.append(hit)
            for nm in (name, channel.tvg_name or ''):
                if nm:
                    hit = ww_index.get('by_name', {}).get(canonical_key(nm), '')
                    if hit:
                        ww_candidates.append(hit)
            for variant in (
                logo_slug_variants(name, channel.epg_id or '')
                + logo_slug_variants(channel.tvg_name or '', '')
            ):
                hit = ww_index.get('by_slug', {}).get(variant, '')
                if hit:
                    ww_candidates.append(hit)
            for ch_id in ww_candidates:
                ww_url = ww_logo_url(ww_index, ch_id)
                if ww_url:
                    break
        epg_icon = (settings.get('_epg_icons') or {}).get(channel.epg_id or '', '')
        if override:
            attrs.append(f'tvg-logo="{safe(override)}"')
        elif settings.get('logo_enabled', True) and (pack_url or ww_url or epg_icon or channel.logo):
            attrs.append(f'tvg-logo="{safe(pack_url or ww_url or epg_icon or channel.logo)}"')
        # Пустая категория («без категории» вручную) — group-title не пишем вовсе.
        if channel.category:
            attrs.append(f'group-title="{safe(channel.category)}"')
        lines.append(f'#EXTINF:-1 {" ".join(attrs)},{name}')
        if channel.user_agent:
            lines.append(f'#EXTVLCOPT:http-user-agent={channel.user_agent}')
        if channel.referrer:
            lines.append(f'#EXTVLCOPT:http-referrer={channel.referrer}')
        lines.append(channel.url)
    (output_dir / 'playlist.m3u').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    log(f'Плейлист записан: {unique_channels} каналов, {len(streams)} потоков')


def write_status(
    prepared: list[dict], output_dir: Path, report: dict, settings: dict
) -> None:
    """Публикует простой отчёт о рабочих и резервных каналах."""
    dead = [
        item['name'] for item in prepared
        if not any(stream.score >= 0 for stream in item['streams'])
    ]
    lines = [
        f"# Статус плейлиста — {report['generated_at']}",
        '',
        f"Каналов всего: {report['channels']}",
        f"Потоков всего: {report['streams']}",
        f"Рабочих потоков: {report['live_streams']}",
        f"Резервных потоков в плейлисте: {report['backup_streams']}",
        f"Отслеживается потоков всего: {report['tracked_streams']}",
        f"Отсеяно статикой: {report['static_rejected']}",
        f"Подтверждено монитором RU: {report['monitor_trusted']}",
        f"Доверенных источников: {report['trusted_sources']}",
        f"Белый список: {report['whitelisted']}",
        f"Проверено облаком: {report['live_streams'] - report['monitor_trusted'] - report['trusted_sources'] - report['whitelisted']}",
        f"Из них сейчас нерабочих: {report['tracked_dead']}",
        f"Каналов без рабочего потока: {len(dead)}",
        f"Каналов, где все потоки отсеяны проверкой: {report.get('all_rejected_channels', 0)}",
        f"Отсеяно по языку эфира: {report.get('language_rejected', 0)}",
        f"Отсеяно региональных каналов: {report.get('region_rejected', 0)}",
        f"Отсеяно потоков с заглушкой провайдера: {report.get('geoblock_rejected', 0)}",
        f"Скрыто вручную (soft): {report.get('soft_rejected', 0)}",
        '',
    ]
    watchdog_path = ROOT / 'state' / 'watchdog.json'
    if watchdog_path.exists():
        try:
            watchdog = json.loads(watchdog_path.read_text(encoding='utf-8'))
            if watchdog.get('warnings'):
                lines.append('Авто-смотритель:')
                lines.extend(f'- {warning}' for warning in watchdog['warnings'])
                lines.append('')
        except (OSError, ValueError):
            pass
    if report.get('build_warnings'):
        lines.append('Проверка сборки:')
        lines.extend(f'- {warning}' for warning in report['build_warnings'])
        lines.append('')
    schedule = settings.get('update_schedule_msk', [])
    if schedule:
        lines.append(f"Обновления (МСК): {', '.join(str(item) for item in schedule)}")
        try:
            msk_now = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)
            moments = sorted(
                datetime.strptime(str(item), '%H:%M').time() for item in schedule
            )
            upcoming = next((m for m in moments if m > msk_now.time()), None)
            if upcoming is None:
                upcoming = moments[0]
                msk_now += timedelta(days=1)
            next_update = msk_now.replace(
                hour=upcoming.hour, minute=upcoming.minute, second=0, microsecond=0
            )
            lines.append(f"Ближайшее обновление: {next_update:%d.%m %H:%M} МСК")
        except (TypeError, ValueError):
            pass
        lines.append('')
    category_counts: dict[str, int] = {}
    for item in prepared:
        category_counts[item['category']] = category_counts.get(item['category'], 0) + 1
    if category_counts:
        lines.append('Каналы по категориям:')
        for category in settings.get('category_order', []):
            if category in category_counts:
                lines.append(f'- {category}: {category_counts[category]}')
        for category, count in sorted(category_counts.items()):
            if category not in settings.get('category_order', []):
                lines.append(f'- {category}: {count}')
        lines.append('')
    if dead:
        lines.append('Каналы только с резервными (сейчас не отвечают):')
        lines.extend(f'- {name}' for name in dead)
    else:
        lines.append('Все каналы имеют хотя бы один рабочий поток.')
    (output_dir / 'status.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    log(f'Статус записан: {len(dead)} каналов без рабочего потока')


def write_rejected(
    channels: list[Channel],
    output_dir: Path,
    excluded: list[Channel] | None = None,
    language_rejected: list[Channel] | None = None,
    region_rejected: list[Channel] | None = None,
    geoblock_rejected: list[Channel] | None = None,
    soft_rejected: list[Channel] | None = None,
) -> None:
    """Публикует список отсеянных потоков с причиной — для ручной проверки."""
    def safe(value: str) -> str:
        return value.replace('"', "'")

    rejected = [channel for channel in channels if channel.score < 0]
    for channel in excluded or []:
        channel.reject_reason = 'excluded'
        channel.score = -1
        rejected.append(channel)
    for channel in language_rejected or []:
        channel.score = -1
        rejected.append(channel)
    for channel in region_rejected or []:
        channel.score = -1
        rejected.append(channel)
    for channel in geoblock_rejected or []:
        channel.score = -1
        rejected.append(channel)
    for channel in soft_rejected or []:
        channel.score = -1
        rejected.append(channel)

    counts: dict[str, int] = {}
    for channel in rejected:
        label = REASON_LABELS.get(channel.reject_reason, channel.reject_reason or 'Недоступен')
        counts[label] = counts.get(label, 0) + 1
    summary = ', '.join(
        f'{label} — {count}'
        for label, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    )
    lines = [
        '#EXTM3U',
        f'# Generated {datetime.now(timezone.utc).isoformat()}',
        f'# Всего потоков: {len(rejected)}',
        f'# Причины: {summary}',
    ]
    rejected.sort(
        key=lambda channel: (
            REASON_LABELS.get(channel.reject_reason, channel.reject_reason or 'Недоступен'),
            channel.official_name or clean_official(channel.name),
        )
    )
    for channel in rejected:
        name = channel.official_name or clean_official(channel.name)
        reason = REASON_LABELS.get(channel.reject_reason, channel.reject_reason or 'Недоступен')
        attrs = [
            f'group-title="{safe(reason)}"',
            f'tvg-name="{safe(name)}"',
        ]
        epg_id = channel.epg_id or channel.tvg_id
        if epg_id:
            attrs.append(f'tvg-id="{safe(epg_id)}"')
        if channel.source:
            attrs.append(f'source="{safe(channel.source)}"')
        if channel.last_seen:
            attrs.append(f'last-seen="{safe(channel.last_seen)}"')
        lines.append(f'#EXTINF:-1 {" ".join(attrs)},{safe(name)}')
        lines.append(channel.url)
    (output_dir / 'rejected.m3u').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    log(f'Список отсеянных потоков: {len(rejected)}')


def shift_programme_time(value: str, minutes: int) -> str:
    try:
        moment = datetime.strptime(value.strip(), '%Y%m%d%H%M%S %z')
    except ValueError:
        return value
    return (moment + timedelta(minutes=minutes)).strftime('%Y%m%d%H%M%S %z')


def write_epg(
    epg_path: Path,
    output_dir: Path,
    selected_ids: set[str],
    xml_by_id: dict[str, str],
    tv_attrs: dict[str, str],
    offset_minutes: int = 0,
) -> None:
    target = output_dir / 'epg.xml.gz'
    attributes = ' '.join(f'{key}={quoteattr(value)}' for key, value in tv_attrs.items())
    with gzip.open(target, 'wt', encoding='utf-8', newline='\n') as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write('<!DOCTYPE tv SYSTEM "https://iptvx.one/xmltv.dtd">\n')
        out.write(f'<tv {attributes}>\n')
        for channel_id in sorted(selected_ids):
            if channel_id in xml_by_id:
                out.write(xml_by_id[channel_id] + '\n')
        with gzip.open(epg_path, 'rb') as source:
            for _event, element in ET.iterparse(source, events=('end',)):
                if element.tag == 'programme' and element.get('channel') in selected_ids:
                    if offset_minutes:
                        for attr in ('start', 'stop'):
                            if element.get(attr):
                                element.set(attr, shift_programme_time(element.get(attr), offset_minutes))
                    out.write(ET.tostring(element, encoding='unicode') + '\n')
                if element.tag in ('channel', 'programme'):
                    element.clear()
        out.write('</tv>\n')
    log(f'EPG записан: {len(selected_ids)} каналов, {target.stat().st_size // 1024} КБ')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config' / 'settings.json')
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'output')
    parser.add_argument('--epg-file', type=Path, help='Локальный epg.xml.gz для теста')
    parser.add_argument('--no-probe', action='store_true', help='Не проверять потоки (тест логики)')
    args = parser.parse_args()

    settings = read_settings(args.config)
    settings['_ru_monitor'] = load_ru_monitor(settings)
    settings['_local_alive'] = load_local_alive(
        int(settings.get('local_alive_max_age_days', 30))
    )
    settings['_logo_pack'] = load_logo_pack(settings)
    settings['_ww_logos'] = load_worldwide_logos(settings)
    primary_path = ROOT / 'state' / 'channel_primary_urls.json'
    try:
        settings['_primary_urls'] = json.loads(primary_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings['_primary_urls'] = {}
    source_file = ROOT / settings.get('sources_file', 'config/sources.txt')
    base_url = os.environ.get('BASE_URL') or settings.get('base_url') or (
        f'https://{settings.get("github_user", "USER")}.github.io/'
        f'{settings.get("github_repo", "REPO")}/'
    )

    epg_context = (
        nullcontext(args.epg_file.resolve()) if args.epg_file else _download_epg(settings)
    )
    with epg_context as epg_path:
        by_id, raw_by_id, xml_by_id, tv_attrs, icons_by_id = load_epg_channels(epg_path)
        settings['_epg_icons'] = icons_by_id
        name_to_ids, _name_keys = build_name_index(by_id)
        token_index = build_token_index(name_to_ids)
        priority_names = {canonical_key(name) for name in settings.get('priority_channels', [])}
        excluded_names = {canonical_key(name) for name in settings.get('exclude_channels', [])}
        exclude_contains = [
            str(token).lower() for token in settings.get('exclude_name_contains', [])
        ]

        language_ids: set[str] = set()
        language_names: set[str] = set()
        if settings.get('language_filter_enabled', True):
            for url in settings.get('language_lists', []):
                try:
                    text = fetch_text(url, timeout=60)
                except Exception as error:
                    log(f'Языковой список недоступен {url}: {error}')
                    continue
                for entry in parse_m3u(text, url):
                    if entry.tvg_id:
                        language_ids.add(entry.tvg_id.split('@')[0].lower())
                    language_names.add(
                        canonical_key(clean_official(entry.tvg_name or entry.name))
                    )
            log(f'Языковой фильтр: {len(language_ids)} id, {len(language_names)} названий')
        settings['_language_ids'] = language_ids
        settings['_language_names'] = language_names

        def language_allowed(channel: Channel) -> bool:
            """Оставляем каналы с русским/украинским/белорусским языком эфира."""
            if not settings.get('language_filter_enabled', True):
                return True
            if channel.forced or is_priority(channel, priority_names):
                return True
            name = normalize(f'{channel.name} {channel.tvg_name}')
            if any(normalize(word) in name for word in settings.get('dnr_keywords', [])):
                return True
            if any('\u0400' <= char <= '\u04ff' for char in (channel.name or '') + (channel.tvg_name or '')):
                # Кириллическое название — канал из русскоязычного пространства.
                return True
            tvg_id = (channel.tvg_id or '').strip().lower()
            if tvg_id:
                if tvg_id.split('@')[0] in language_ids:
                    return True
                return canonical_key(clean_official(channel.tvg_name or channel.name)) in language_names
            if any(
                pattern in channel.url.lower()
                for pattern in settings.get('language_block_cdns', [])
            ):
                return False
            return canonical_key(clean_official(channel.tvg_name or channel.name)) in language_names

        excluded_raw = [
            str(name).strip().lower()
            for name in settings.get('exclude_channels', [])
            if str(name).strip()
        ]

        def name_excluded(value: str) -> bool:
            """Точное название, его вариант «• Город/Область» или мусорная подстрока."""
            low = (value or '').lower()
            return (
                canonical_key(value) in excluded_names
                or any(
                    re.match(re.escape(name) + r'\s*•', low) for name in excluded_raw
                )
                or any(token in low for token in exclude_contains)
            )

        settings['_priority_names'] = priority_names
        # Ранг всегда выше обычных потоков (у них 999), даже если список длинный.
        settings['_preferred_stream_rank'] = {
            str(url).strip(): 10000 - index
            for index, url in enumerate(settings.get('preferred_stream_urls', []))
        }
        settings['_logo_overrides'] = {
            canonical_key(name): str(url)
            for name, url in settings.get('logo_overrides', {}).items() if url
        }
        settings['_priority_epg_ids'] = {
            canonical_key(name): str(epg_id)
            for name, epg_id in settings.get('priority_epg_ids', {}).items()
            if epg_id
        }
        watchdog_state_path = ROOT / 'state' / 'watchdog.json'
        settings['_source_reputation'] = {}
        if watchdog_state_path.exists():
            try:
                settings['_source_reputation'] = json.loads(
                    watchdog_state_path.read_text(encoding='utf-8')
                ).get('reputation', {})
            except ValueError:
                pass
        canonical_names = load_canonical_names(settings)
        database_names, database_categories, database_aliases = load_database_names(settings)
        settings['_database_categories'] = database_categories
        settings['_russian_aliases'] = database_aliases
        name_overrides = settings.get('name_overrides', {})
        # Ключи могут быть записаны с «ё»/пунктуацией, а ищем по каноническому ключу.
        for _key, _value in list(name_overrides.items()):
            name_overrides.setdefault(canonical_key(_key), _value)

        channels: list[Channel] = []
        disabled_file = ROOT / 'config' / 'disabled_sources.txt'
        disabled_sources = {
            line.strip() for line in disabled_file.read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.startswith('#')
        } if disabled_file.exists() else set()
        for line in source_file.read_text(encoding='utf-8').splitlines():
            url = line.strip()
            if not url or url.startswith('#') or url in disabled_sources:
                continue
            try:
                if url.startswith(('http://', 'https://')):
                    text = fetch_text(url)
                else:
                    text = (ROOT / url).read_text(encoding='utf-8-sig')
                found = parse_m3u(text, url)
                channels.extend(found)
                log(f'Источник {url}: {len(found)} каналов')
            except Exception as error:  # источник может временно лежать
                log(f'Источник {url} недоступен: {error}')

        state_path = ROOT / settings.get('state_file', 'state/known_streams.json')
        channels.extend(
            load_known_streams(
                state_path,
                int(settings.get('state_max_age_days', 14)),
            )
        )
        settings['_russian_names_by_tvg_id'] = index_russian_names_by_tvg_id(channels)
        forced_urls = set(settings.get('force_include_urls', []))
        id_overrides = settings.get('epg_id_overrides', {})
        for channel in channels:
            if channel.url in forced_urls:
                channel.forced = True
                channel.score = 1
            if channel.epg_id in id_overrides:
                channel.epg_id = id_overrides[channel.epg_id]

        kept: list[Channel] = []
        reserve: list[Channel] = []
        excluded_channels: list[Channel] = []
        excluded_urls: set[str] = {
            str(url).strip() for url in settings.get('exclude_urls', [])
        }
        soft_urls: set[str] = {
            str(url).strip() for url in settings.get('soft_exclude_urls', [])
        }
        build_warnings: list[str] = []
        soft_rejected: list[Channel] = []
        soft_skipped = 0
        language_rejected: list[Channel] = []
        language_skipped = 0
        region_rejected: list[Channel] = []
        region_skipped = 0
        geoblock_rejected: list[Channel] = []
        geoblock_skipped = 0
        shifted_skipped = 0
        seen_urls: set[str] = set()
        for channel in channels:
            if is_blocked(channel, settings):
                continue
            raw_name = (channel.name or '') + ' ' + (channel.tvg_name or '')
            if name_excluded(channel.tvg_name or channel.name) or name_excluded(channel.name):
                excluded_channels.append(channel)
                excluded_urls.add(channel.url.strip())
                continue
            url_key = channel.url.strip()
            if not url_key or url_key in seen_urls:
                continue
            if url_key in excluded_urls:
                excluded_channels.append(channel)
                continue
            if url_key in soft_urls and not channel.forced:
                channel.reject_reason = 'soft'
                soft_rejected.append(channel)
                soft_skipped += 1
                continue
            if any(
                str(pattern).lower() in url_key.lower()
                for pattern in settings.get('url_block_patterns', [])
            ):
                channel.reject_reason = 'geoblock'
                geoblock_rejected.append(channel)
                geoblock_skipped += 1
                continue
            if not channel.tvg_shift and (
                REQ_OFFSET_RE.search(url_key) or SHIFT_BARE_RE.search(raw_name)
            ):
                # Состояние хранит tvg_shift=0 — проверяем сдвиг заново по URL/имени.
                channel.tvg_shift = 1
            if (
                not channel.forced
                and not settings.get('include_shifted_channels', False)
                and channel.tvg_shift
            ):
                shifted_skipped += 1
                continue
            if not language_allowed(channel):
                channel.reject_reason = 'language'
                language_rejected.append(channel)
                language_skipped += 1
                continue
            seen_urls.add(url_key)
            if in_focus(channel, settings) or is_priority(channel, priority_names):
                if settings.get('epg_use_for_names', True):
                    channel.epg_id, channel.epg_score = match_epg(
                        channel, by_id, name_to_ids, token_index
                    )
                if channel.epg_id in id_overrides:
                    channel.epg_id = id_overrides[channel.epg_id]
                kept.append(channel)
            else:
                channel.light_check = True
                reserve.append(channel)

        minimum = int(settings.get('min_channels', 20))
        if len(kept) < minimum and settings.get('epg_use_for_names', True):
            log('Мало каналов в фокусе — пробую спасти каналы с совпавшим EPG')
            for channel in reserve:
                epg_id, epg_score = match_epg(channel, by_id, name_to_ids, token_index)
                if epg_id:
                    channel.epg_id, channel.epg_score = epg_id, epg_score
                    kept.append(channel)
        if settings.get('publish_without_epg', False):
            # Пользователь подключает EPG отдельно — совпадение с телегидой
            # не требуется для публикации рабочего потока.
            kept_urls = {channel.url for channel in kept}
            for channel in reserve:
                if channel.url not in kept_urls:
                    kept.append(channel)
                    kept_urls.add(channel.url)

        if shifted_skipped:
            build_warnings.append(
                f'Пропущено потоков с часовым сдвигом (+N/-plN/req_offset): {shifted_skipped}'
            )
        if excluded_channels:
            build_warnings.append(f'Исключено вручную потоков: {len(excluded_channels)}')
        if language_skipped:
            build_warnings.append(f'Отсеяно по языку эфира: {language_skipped}')
        if region_skipped:
            build_warnings.append(f'Отсеяно региональных каналов: {region_skipped}')
        if geoblock_skipped:
            build_warnings.append(f'Отсеяно потоков с заглушкой провайдера: {geoblock_skipped}')
        if soft_skipped:
            build_warnings.append(f'Скрыто вручную потоков: {soft_skipped}')
        log(f'После фильтрации: {len(kept)} потоков')
        check_streams(kept, settings, args.no_probe)
        for channel in kept:
            if channel.score >= 0:
                channel.alive_days = min(30, channel.alive_days + 1)
            else:
                channel.alive_days = 0
        save_known_streams(state_path, kept)

        groups: dict[str, list[Channel]] = {}
        for channel in kept:
            # Группируем по очищенному имени: «Первый канал», «Первый канал (576p)»
            # и сдвинутые варианты не должны давать разные записи с разными потоками.
            group_key = canonical_key(clean_official(channel.tvg_name or channel.name))
            groups.setdefault(group_key, []).append(channel)
        max_streams = int(settings.get('max_streams_per_channel', 3))
        prepared: list[dict] = []
        publish_dead = bool(settings.get('keep_dead_streams', False))
        all_rejected_groups = 0
        min_sources = int(settings.get('min_sources', 1))
        for norm_name, options in groups.items():
            independent_sources = {
                channel.source for channel in options if channel.source != 'state'
            }
            if (
                min_sources > 1
                and len(independent_sources) < min_sources
                and not any(channel.forced for channel in options)
                and not is_priority(options[0], priority_names)
            ):
                continue
            candidates = [channel for channel in options if channel.score >= 0]
            if not candidates:
                # Канал без живого потока в плейлист не попадает,
                # но все его URL остаются в state и проверяются в следующих запусках.
                all_rejected_groups += 1
                if not publish_dead:
                    continue
                candidates = list(options)
            elif publish_dead:
                candidates.extend(channel for channel in options if channel.score < 0)
            candidates.sort(key=lambda item: stability_key(item, settings), reverse=True)
            working: list[Channel] = []
            unverified = 0
            unverified_limit = max(1, int(settings.get('max_unverified_streams', 2)))
            for stream in candidates:
                if stream.trust_source in ('trusted', 'whitelist'):
                    if unverified >= unverified_limit:
                        continue
                    unverified += 1
                working.append(stream)
                if len(working) >= max_streams:
                    break
            distinct_ids = {stream.epg_id for stream in working if stream.epg_id}
            canonical_id = settings.get('_priority_epg_ids', {}).get(norm_name, '')
            if len(distinct_ids) > 1:
                build_warnings.append(
                    f'{clean_official(working[0].tvg_name or working[0].name)}: '
                    f'разные EPG-id у потоков ({len(distinct_ids)})'
                )
            group_epg_id = canonical_id or next(
                (c.epg_id for c in working if c.epg_id), ''
            )
            for stream in working:
                if group_epg_id:
                    stream.epg_id = group_epg_id
                stream.tvg_shift = 0
            best = working[0]
            base_id = best.tvg_id.split('@')[0].lower()
            override = (
                resolve_tvg_id_override(
                    best.tvg_id,
                    settings.get('tvg_id_name_overrides', {}),
                )
                or resolve_name_override(best.tvg_name or best.name, name_overrides)
            )
            epg_name = (
                pick_display_name(raw_by_id.get(best.epg_id, []), best.name)
                if best.epg_id
                else ''
            )
            russian_alias = resolve_russian_alias(
                [best.tvg_name, best.name, epg_name],
                settings['_russian_aliases'],
            )
            russian_tvg_name = resolve_russian_tvg_name(
                best.tvg_id,
                settings['_russian_names_by_tvg_id'],
            )
            if override:
                official = clean_official(override)
            elif russian_tvg_name:
                official = russian_tvg_name
            elif russian_alias:
                official = russian_alias
            else:
                official = pick_official_name(
                    '',
                    [
                        canonical_names.get(best.epg_id, ''),
                        database_names.get(base_id, ''),
                        epg_name,
                        best.tvg_name,
                        best.name,
                    ],
                    fallback=clean_official(best.tvg_name or best.name),
                )
            official = with_source_details(official, best.name, 0)
            category = assign_category(best, settings)
            for stream in working:
                stream.official_name = official
                stream.category = category
                stream.tvg_shift = best.tvg_shift
            prepared.append({
                'name': official, 'category': category, 'streams': working,
            })

        if settings.get('epg_use_for_names', True):
            epg_by_name = {
                canonical_key(item['name']): item['streams'][0].epg_id
                for item in prepared
                if item['streams'][0].epg_id
            }
            for item in prepared:
                if item['streams'][0].epg_id:
                    continue
                inherited = epg_by_name.get(canonical_key(item['name']))
                if inherited:
                    for stream in item['streams']:
                        stream.epg_id = inherited

        merged: dict[str, dict] = {}
        for item in prepared:
            key = canonical_key(item['name'])
            if key not in merged:
                merged[key] = item
                continue
            known_urls = {stream.url for stream in merged[key]['streams']}
            for stream in item['streams']:
                if stream.url not in known_urls:
                    known_urls.add(stream.url)
                    merged[key]['streams'].append(stream)
        prepared = list(merged.values())
        for item in prepared:
            name = resolve_name_override(item['name'], name_overrides) or item['name']
            # Чистка до финального слияния: «71. РБК» и «РБК» должны стать одним каналом.
            name = re.sub(r'^\d+[.)]\s*', '', name).replace('|', ' • ')
            item['name'] = name
            for stream in item['streams']:
                stream.official_name = name
            category = assign_category(item['streams'][0], settings)
            item['category'] = category
            for stream in item['streams']:
                stream.category = category

        # После финальных name_overrides разные исходные имена могут стать
        # одинаковыми («Channel One Russia» и «Первый канал») — сливаем повторно.
        final_merged: dict[str, dict] = {}
        for item in prepared:
            key = canonical_key(item['name'])
            if key not in final_merged:
                final_merged[key] = item
                continue
            target = final_merged[key]
            known_urls = {stream.url for stream in target['streams']}
            for stream in item['streams']:
                if stream.url not in known_urls:
                    known_urls.add(stream.url)
                    target['streams'].append(stream)
        prepared = list(final_merged.values())
        unverified_limit = max(1, int(settings.get('max_unverified_streams', 2)))
        for item in prepared:
            combined = sorted(
                item['streams'], key=lambda stream: stability_key(stream, settings), reverse=True
            )
            selected: list[Channel] = []
            unverified = 0
            for stream in combined:
                if stream.trust_source in ('trusted', 'whitelist'):
                    if unverified >= unverified_limit:
                        continue
                    unverified += 1
                selected.append(stream)
                if len(selected) >= max_streams:
                    break
            item['streams'] = selected
            for stream in selected:
                stream.official_name = item['name']
                stream.category = item['category']

        # Исключение действует и на финальное имя после name_overrides/EPG.
        kept_prepared: list[dict] = []
        for item in prepared:
            if name_excluded(item['name']):
                for stream in item['streams']:
                    stream.reject_reason = 'excluded'
                    stream.score = -1
                    excluded_channels.append(stream)
                continue
            if (
                settings.get('region_filter_enabled', True)
                and item['category'] not in {
                    settings.get('dnr_category', 'ДНР'),
                    settings.get('region_category', 'Регионы'),
                    settings.get('cng_category', 'СНГ'),
                    'Инфо',
                }
                and any(
                    str(word).lower().replace('ё', 'е')
                    in (item['name'] or '').lower().replace('ё', 'е')
                    for word in settings.get('region_block_keywords', [])
                )
            ):
                for stream in item['streams']:
                    stream.reject_reason = 'region'
                    stream.score = -1
                    region_rejected.append(stream)
                region_skipped += 1
                continue
            kept_prepared.append(item)
        prepared = kept_prepared

        category_order = settings.get('category_order', [])
        # Ручной порядок из панели: перечисленные каналы идут первыми
        # в заданной последовательности независимо от категории.
        manual_index: dict[str, int] = {}
        raw_channel_order = settings.get('channel_order', [])
        if isinstance(raw_channel_order, list):
            for index, raw_name in enumerate(raw_channel_order):
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                key = canonical_key(raw_name)
                if key and key not in manual_index:
                    manual_index[key] = index

        def order_key(item: dict) -> tuple[int, int, str]:
            category = item['category']
            try:
                position = category_order.index(category)
            except ValueError:
                position = len(category_order)
            return (
                manual_index.get(canonical_key(item['name']), len(manual_index)),
                position,
                item['name'].lower(),
            )

        prepared.sort(key=order_key)
        final_streams: list[Channel] = []
        for number, item in enumerate(prepared, start=1):
            for stream in item['streams']:
                stream.ch_number = number
                final_streams.append(stream)

        if len(prepared) < minimum:
            log(f'ОШИБКА: живых каналов {len(prepared)} < минимума {minimum}; публикация отменена')
            return 2

        try:
            validate_playlist(final_streams, settings)
        except ValueError as error:
            log(f'ОШИБКА валидации плейлиста: {error}; публикация отменена')
            return 2
        write_playlist(final_streams, args.output_dir, settings, base_url)
        write_epg(
            epg_path,
            args.output_dir,
            {c.epg_id for c in final_streams if c.epg_id},
            xml_by_id,
            tv_attrs,
            int(settings.get('epg_offset_minutes', 0)),
        )

        report = {
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'channels': len(prepared),
            'streams': len(final_streams),
            'live_streams': sum(1 for channel in final_streams if channel.score >= 0),
            'backup_streams': sum(1 for channel in final_streams if channel.score < 0),
            'tracked_streams': len(kept),
            'static_rejected': settings.get('_static_rejected', 0),
            'monitor_trusted': sum(1 for c in final_streams if c.trust_source == 'monitor'),
            'trusted_sources': sum(1 for c in final_streams if c.trust_source == 'trusted'),
            'whitelisted': sum(1 for c in final_streams if c.trust_source == 'whitelist'),
            'tracked_dead': sum(1 for channel in kept if channel.score < 0),
            'with_epg': sum(1 for item in prepared if item['streams'][0].epg_id),
            'categories': sorted({item['category'] for item in prepared}),
            'sources': len([line for line in source_file.read_text(encoding='utf-8').splitlines()
                            if line.strip() and not line.startswith('#')]),
            'base_url': base_url,
            'build_warnings': build_warnings,
            'all_rejected_channels': all_rejected_groups,
            'language_rejected': language_skipped,
            'region_rejected': region_skipped,
            'geoblock_rejected': geoblock_skipped,
            'soft_rejected': soft_skipped,
        }
        (args.output_dir / 'report.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
        )
        write_status(prepared, args.output_dir, report, settings)
        write_rejected(
            kept, args.output_dir, excluded_channels,
            language_rejected, region_rejected, geoblock_rejected, soft_rejected,
        )
        primary_urls = settings.get('_primary_urls', {})
        for item in prepared:
            if item['streams']:
                primary_urls[canonical_key(item['name'])] = item['streams'][0].url
        primary_path.parent.mkdir(parents=True, exist_ok=True)
        primary_path.write_text(
            json.dumps(primary_urls, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
            encoding='utf-8',
        )
        log(f'Готово: {report["channels"]} каналов, {report["streams"]} потоков, '
            f'{report["with_epg"]} с EPG')
    return 0


class _download_epg:
    """Контекстный менеджер: скачивает EPG во временный файл и удаляет его."""

    def __init__(self, settings: dict) -> None:
        self.settings = settings
        self.path: Path | None = None

    def __enter__(self) -> Path:
        import tempfile

        directory = Path(tempfile.mkdtemp(prefix='iptv-epg-'))
        self.path = directory / 'epg.xml.gz'
        primary = os.environ.get('EPG_URL') or self.settings['epg_url']
        sources = [primary] + [
            url for url in self.settings.get('extra_epg_urls', [])
            if url and url != primary
        ]
        last_error: Exception | None = None
        for epg_url in sources:
            log(f'Скачиваю EPG: {epg_url}')
            for attempt in range(3):
                try:
                    fetch_binary(epg_url, self.path)
                    last_error = None
                    break
                except Exception as error:
                    last_error = error
                    if attempt < 2:
                        log(f'EPG недоступен (попытка {attempt + 1}/3): {error}; повторяю')
                        time.sleep(5 * (attempt + 1))
            if last_error is None:
                break
            log(f'Источник EPG не подошёл: {epg_url}')
        if last_error is not None:
            raise last_error
        log(f'EPG скачан: {self.path.stat().st_size // (1024 * 1024)} МБ')
        return self.path

    def __exit__(self, *_args: object) -> None:
        if self.path:
            self.path.unlink(missing_ok=True)
            self.path.parent.rmdir()


if __name__ == '__main__':
    sys.exit(main())
