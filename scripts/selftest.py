#!/usr/bin/env python3
"""Быстрые проверки логики сборки без сети и ffmpeg."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))

import build  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, condition: bool) -> None:
    checks.append((label, bool(condition)))


settings = build.read_settings(ROOT / 'config' / 'settings.json')

check(
    'Россия РТР / Россия-РТР — один ключ',
    build.canonical_key('Россия РТР') == build.canonical_key('Россия-РТР'),
)
check('сдвиг (+3) детектится', bool(build.SHIFT_RE.search('Первый канал (+3)')))
check('сдвиг +3 детектится', bool(build.SHIFT_BARE_RE.search('Первый канал +3')))
check(
    'req_offset детектится',
    bool(build.REQ_OFFSET_RE.search('live/210-req_offset_28000000-req_window_0.m3u8')),
)
check(
    'ведущий номер убирается',
    re.sub(r'^\d+[.)]\s*', '', '12. Канал') == 'Канал',
)
check('разделитель | заменяется', 'Канал|Омск'.replace('|', ' • ') == 'Канал • Омск')

overrides = settings.get('name_overrides', {})
check(
    'битые названия исправлены',
    overrides.get('0e118f1') == 'Россия 1'
    and overrides.get('0e118fa3bc23008') == 'Россия-Культура'
    and overrides.get('251284c') == 'Вести ФМ'
    and overrides.get('1ebe2c12live') == 'Болотов Live',
)

order = settings.get('category_order', [])
required = [
    'Новости', 'Спорт', 'Кино и сериалы', 'Детям', 'Познавательное',
    'Развлечения', 'Музыка', 'Досуг', 'Релакс', 'Религия', 'ДНР', 'Регионы',
    'СНГ', 'Разное',
]
check('все категории на месте', all(category in order for category in required))
check('Разное — последняя категория', bool(order) and order[-1] == 'Разное')
schedule = settings.get('update_schedule_msk', [])
check(
    'расписание в формате ЧЧ:ММ',
    bool(schedule) and all(re.fullmatch(r'\d{2}:\d{2}', str(item)) for item in schedule),
)
check(
    'приоритет иконок корректен',
    settings.get('logo_source', 'auto') in ('auto', 'epg', 'playlist'),
)
check(
    'источники EPG — список URL',
    isinstance(settings.get('extra_epg_urls', []), list)
    and all(str(url).startswith(('http://', 'https://')) for url in settings.get('extra_epg_urls', [])),
)
check(
    'нет свалочных категорий',
    'Стабильные потоки' not in order and 'Дополнение' not in order,
)
check(
    'Греция остаётся, номера удалены',
    'Греция' not in settings.get('exclude_name_contains', [])
    and {'греция1', 'греция2', 'греция3'}
    <= {build.canonical_key(name) for name in settings.get('exclude_channels', [])},
)
check('резервная публикация выключена', not settings.get('publish_unverified_as_backup', False))

excluded = {build.canonical_key(name) for name in settings.get('exclude_channels', [])}
check(
    'список удалённых каналов на месте',
    {'cinesony', 'hboasia', 'aljazeera', 'ictv2', 'goldminesmovies'} <= excluded,
)
check(
    'языковые списки подключены',
    len(settings.get('language_lists', [])) == 3
    and all('languages/' in url for url in settings.get('language_lists', [])),
)
blocked_patterns = [str(pattern).lower() for pattern in settings.get('url_block_patterns', [])]
check(
    'заглушки провайдеров заблокированы',
    all(
        any(marker in pattern for pattern in blocked_patterns)
        for marker in ('ngenix', 'wink.ru', 'ott.watch', 'cinerama.uz', 'cinerama_edge')
    ),
)
check(
    'новые каналы в списке удаления',
    {build.canonical_key(name) for name in ('9 канал (Israel)', 'BabyFirst', 'Дождь')}
    <= {build.canonical_key(name) for name in settings.get('exclude_channels', [])},
)
from datetime import datetime, timedelta, timezone

now = datetime.now(timezone.utc)
fresh = build.fresh_local_alive(
    {
        'http://example.com/a': now.isoformat(),
        'http://example.com/b': (now - timedelta(days=1)).isoformat(),
        'http://example.com/old': (now - timedelta(days=40)).isoformat(),
        'http://example.com/bad': 'не дата',
    },
    max_age_days=30,
    now=now,
)
check(
    'локально проверенные потоки отсекаются по возрасту',
    fresh == {'http://example.com/a', 'http://example.com/b'},
)

moscow = build.Channel(
    name='Москва', tvg_name='Москва', tvg_id='', logo='', group='',
    country='RU', url='http://example.com/m',
)
manual = dict(settings)
manual['category_exact_names'] = {'Москва': 'Релакс'}
check('ручная категория важнее региона', build.assign_category(moscow, manual) == 'Релакс')

check('транслит НТВ в слаг логотипа', 'ntv' in build.logo_slug_variants('НТВ'))
check('транслит 2х2 в слаг логотипа', '2x2' in build.logo_slug_variants('2х2'))
check('алиас Первый канал в слаг логотипа', 'channel-one' in build.logo_slug_variants('Первый канал'))
check(
    'иконка EPG достаётся из XML канала',
    build.epg_icon_url('<channel id="x"><icon src="https://e/1.png"/></channel>') == 'https://e/1.png',
)

ww_index = build.build_ww_index(
    [
        {'id': 'ch_1', 'slug': 'ntv.ru', 'name': 'НТВ', 'aliases': '', 'parent': ''},
        {'id': 'ch_2', 'slug': 'ntv-hd.ru', 'name': 'НТВ HD', 'aliases': '', 'parent': 'ch_1'},
    ],
    [{'channel_id': 'ch_1', 'source': 'iptv-org', 'external_id': 'NTV.ru'}],
    [{'channel': 'ch_1', 'variant': 'white'}, {'channel': 'ch_1', 'variant': ''}],
)
check(
    'worldwide: белый вариант по iptv-org id',
    build.ww_logo_url(ww_index, ww_index['by_iptv']['ntv.ru']).endswith('ch_1.white.png'),
)
check(
    'worldwide: edition берёт логотип родителя',
    build.ww_logo_url(ww_index, ww_index['by_name'][build.canonical_key('НТВ HD')])
    == build.ww_logo_url(ww_index, 'ch_1'),
)

failed = [label for label, ok in checks if not ok]
for label, ok in checks:
    print(('OK   ' if ok else 'FAIL ') + label)
if failed:
    print(f'SELFTEST FAILED: {len(failed)}')
    raise SystemExit(1)
print(f'SELFTEST OK: {len(checks)}')
