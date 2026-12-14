#!/usr/bin/env python3
"""Авто-смотритель источников: испытательный срок, репутация, автооткат.

Работает детерминированно, без LLM. Запускается раз в сутки из Actions.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))

from build import fetch_text, parse_m3u  # noqa: E402

CYRILLIC_RE = re.compile(r'[\u0400-\u04ff]')
CIS_ID_RE = re.compile(r'\.(ru|by|ua|kz|am|az|ge|kg|md|tj|tm|uz)@|\.(ru|by|ua|kz)@', re.I)
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36'


def log(message: str) -> None:
    print(f'[watchdog {datetime.now(timezone.utc):%H:%M:%S}] {message}', flush=True)


def load_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default.copy()


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        line.strip() for line in path.read_text(encoding='utf-8').splitlines()
        if line.strip() and not line.startswith('#')
    ]


def parse_iso(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def relevant(channel) -> bool:
    return bool(
        CYRILLIC_RE.search(channel.name)
        or CIS_ID_RE.search(channel.tvg_id or '')
        or CIS_ID_RE.search(channel.name)
    )


def alive_sample(urls: list[str], size: int) -> tuple[int, int]:
    sample = urls[:size]
    if not sample:
        return 0, 0

    def check(url: str) -> bool:
        try:
            with urlopen(Request(url, headers={'User-Agent': USER_AGENT}), timeout=15) as response:
                return response.status in (200, 206) and bool(response.read(128))
        except Exception:
            return False

    alive = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for future in as_completed([pool.submit(check, url) for url in sample]):
            if future.result():
                alive += 1
    return alive, len(sample)


def gh_api(path: str, token: str) -> object:
    headers = {
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'iptv-watchdog',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'
    with urlopen(Request('https://api.github.com' + path, headers=headers), timeout=30) as response:
        return json.load(response)


def raw_from_html(html_url: str) -> str:
    match = re.match(r'https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$', html_url)
    if not match:
        return ''
    owner, repo, branch, path = match.groups()
    if not path.lower().endswith(('.m3u', '.m3u8')):
        return ''
    return f'https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}'


def discover_candidates(config: dict, known: set[str], existing: set[str]) -> list[str]:
    """Ищет новые плейлисты через GitHub Code Search и каталог iptv-org/streams."""
    import os
    from urllib.parse import quote

    token = os.environ.get('GITHUB_TOKEN', '')
    found: list[str] = []
    if not config.get('discovery_enabled', True):
        return found
    if not token:
        log('GITHUB_TOKEN не найден — пропускаю Code Search-запросы, листинг iptv-org выполняю без токена')

    if token:
        for query in config.get('discovery_queries', []):
            if len(found) >= int(config.get('discovery_max_per_run', 10)):
                break
            try:
                result = gh_api('/search/code?q=' + quote(query) + '&per_page=20', token)
            except Exception as error:
                log(f'Code Search недоступен ({query[:40]}): {str(error)[:120]}')
                continue
            for item in result.get('items', []):
                raw = raw_from_html(item.get('html_url', ''))
                if raw and raw not in known and raw not in existing and raw not in found:
                    found.append(raw)

    try:
        listing = gh_api('/repos/iptv-org/iptv/contents/streams', token)
    except Exception as error:
        log(f'Каталог iptv-org/streams недоступен: {str(error)[:120]}')
        listing = []
    prefixes = tuple(config.get('discovery_stream_prefixes', ('ru', 'by', 'ua', 'kz')))
    for item in listing if isinstance(listing, list) else []:
        name = item.get('name', '')
        if not name.endswith(('.m3u', '.m3u8')) or not name.lower().startswith(prefixes):
            continue
        raw = item.get('download_url', '')
        if raw and raw not in known and raw not in existing and raw not in found:
            found.append(raw)

    return found[:int(config.get('discovery_max_per_run', 10))]


def main() -> int:
    config = load_json(ROOT / 'config' / 'watchdog.json', {})
    if not config.get('enabled', True):
        log('Отключено в config/watchdog.json')
        return 0

    state_path = ROOT / 'state' / 'watchdog.json'
    state = load_json(state_path, {'candidates': {}, 'reputation': {}, 'warnings': []})
    state.setdefault('candidates', {})
    state.setdefault('reputation', {})
    state['generated_at'] = datetime.now(timezone.utc).isoformat()
    state['warnings'] = []

    sources_file = ROOT / config.get('sources_file', 'config/sources.txt')
    candidates_file = ROOT / config.get('candidate_file', 'config/source_candidates.txt')
    disabled_file = ROOT / config.get('disabled_file', 'config/disabled_sources.txt')
    settings_file = ROOT / 'config' / 'settings.json'
    known_file = ROOT / 'state' / 'known_streams.json'
    last_run_file = ROOT / 'state' / 'last_run.json'

    sources = read_lines(sources_file)
    disabled = set(read_lines(disabled_file))
    candidates = read_lines(candidates_file)
    known_payload = load_json(known_file, [])
    if isinstance(known_payload, dict):
        known = set(known_payload.get('streams', {}).keys())
        stream_items = list(known_payload.get('streams', {}).values())
    else:
        known = {item.get('url', '') for item in known_payload}
        stream_items = known_payload

    discovered = discover_candidates(
        config, known, set(candidates) | set(sources) | disabled
    )
    if discovered:
        candidates.extend(discovered)
        candidates_file.write_text('\n'.join(candidates) + '\n', encoding='utf-8')
        log(f'Обнаружено новых кандидатов: {len(discovered)}')
    state['discovered'] = discovered

    now = datetime.now(timezone.utc)
    added: list[str] = []
    disabled_now: list[str] = []
    reenabled: list[str] = []

    # 1. Кандидаты: испытательный срок перед добавлением.
    trial_days = int(config.get('trial_days', 3))
    for url in candidates:
        if url in sources or url in disabled:
            continue
        record = state['candidates'].setdefault(
            url, {'first_seen': now.isoformat(), 'status': 'trial'}
        )
        if record.get('status') in ('added', 'rejected'):
            continue
        try:
            channels = parse_m3u(fetch_text(url, timeout=60), url)
        except Exception as error:
            record['status'] = 'trial'
            record['error'] = str(error)[:200]
            record['last_checked'] = now.isoformat()
            continue
        fresh = [channel for channel in channels if channel.url not in known]
        relevant_count = sum(1 for channel in fresh if relevant(channel))
        alive, tested = alive_sample(
            [channel.url for channel in fresh], int(config.get('candidate_probe_size', 8))
        )
        record.update({
            'new_streams': len(fresh),
            'relevant': relevant_count,
            'alive': alive,
            'tested': tested,
            'last_checked': now.isoformat(),
        })
        good = (
            len(fresh) >= int(config.get('min_new_streams', 20))
            and (relevant_count / max(1, len(fresh))) >= float(config.get('min_relevant_ratio', 0.35))
            and (alive / max(1, tested)) >= float(config.get('min_alive_ratio', 0.30))
            and not any(word in (channel.name.lower() for channel in fresh) for word in ('xxx', 'porn', 'adult'))
        )
        age = now - parse_iso(record['first_seen'])
        if good and age >= timedelta(days=trial_days) and len(added) < int(config.get('max_added_per_run', 3)):
            sources.append(url)
            added.append(url)
            record['status'] = 'added'
            state['last_added'] = url
            log(f'Добавлен источник: {url}')
        elif not good:
            record['status'] = 'trial'
    if added:
        sources_file.write_text('\n'.join(sources) + '\n', encoding='utf-8')

    # 2. Репутация источников по состоянию потоков.
    by_source: dict[str, list[bool]] = defaultdict(list)
    for item in stream_items:
        source = item.get('source', '')
        if source.startswith('http'):
            by_source[source].append(bool(item.get('alive')))
    for source, flags in by_source.items():
        rep = state['reputation'].setdefault(source, {'days': 0, 'alive_ratio': 0.0, 'status': 'ok'})
        ratio = sum(flags) / len(flags)
        rep['days'] += 1
        rep['alive_ratio'] = round(ratio, 3)
        if ratio < float(config.get('min_source_alive_ratio', 0.10)) and rep['days'] >= int(config.get('min_source_days', 3)):
            if source not in disabled and len(disabled_now) < int(config.get('max_disabled_per_run', 2)):
                disabled.add(source)
                disabled_now.append(source)
                rep['status'] = 'disabled'
                log(f'Отключён источник: {source}')
        elif source in disabled and ratio >= float(config.get('min_source_alive_ratio', 0.10)) + 0.10:
            disabled.discard(source)
            reenabled.append(source)
            rep['status'] = 'ok'
            log(f'Включён обратно источник: {source}')
    if disabled_now or reenabled:
        disabled_file.write_text('\n'.join(sorted(disabled)) + '\n', encoding='utf-8')

    # 3. Автооткат при резком падении качества.
    previous = load_json(last_run_file, {}).get('channels', 0)
    last_channels = state.get('last_channels', previous)
    if previous and last_channels and previous < last_channels * (1 - float(config.get('quality_drop_threshold', 0.10))):
        rollback = state.get('last_added', '')
        if rollback and rollback in sources:
            sources.remove(rollback)
            sources_file.write_text('\n'.join(sources) + '\n', encoding='utf-8')
            state['candidates'].setdefault(rollback, {})['status'] = 'rejected'
            state['warnings'].append(f'Автооткат: {rollback} — каналов стало {previous} вместо {last_channels}')
            log(f'Автооткат: {rollback}')
    state['last_channels'] = previous

    # 4. Обучение по белому списку: популярные хосты становятся доверенными.
    settings = load_json(settings_file, {})
    hosts: dict[str, int] = defaultdict(int)
    for url in settings.get('force_include_urls', []):
        match = re.match(r'(https?://[^/]+)/', url)
        if match:
            hosts[match.group(1) + '/'] += 1
    trusted = list(settings.get('trusted_source_prefixes', []))
    trusted_added = []
    for host, count in hosts.items():
        if count >= 2 and host not in trusted:
            trusted.append(host)
            trusted_added.append(host)
    if trusted_added:
        settings['trusted_source_prefixes'] = trusted
        settings_file.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
        )
        log(f'Доверенные хосты по белому списку: {trusted_added}')

    # 5. Самодиагностика.
    if not last_run_file.exists():
        state['warnings'].append('Нет state/last_run.json — проверьте основной workflow')
    if not candidates:
        state['warnings'].append('Список кандидатов пуст — добавить source_candidates.txt')

    state['added'] = added
    state['disabled'] = disabled_now
    state['reenabled'] = reenabled
    state['trusted_added'] = trusted_added
    save_json(state_path, state)
    log(
        f'Итого: кандидатов {len(candidates)}, добавлено {len(added)}, '
        f'отключено {len(disabled_now)}, предупреждений {len(state["warnings"])}'
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
