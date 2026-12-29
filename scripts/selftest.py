#!/usr/bin/env python3
"""Быстрые проверки логики сборки без сети и ffmpeg."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))

import build  # noqa: E402
sys.path.insert(0, str(ROOT / 'tools'))
import panel  # noqa: E402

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
check(
    'чёрный список канала определяется по исходному и отображаемому имени',
    panel.is_blacklisted_channel(
        'English Channel',
        'Русский канал',
        {build.canonical_key('Русский канал')},
    )
    and not panel.is_blacklisted_channel(
        'Другой канал',
        'Третий канал',
        {build.canonical_key('Русский канал')},
    ),
)

check(
    'кириллическое имя предпочитается английскому',
    build.pick_russian_name(
        ['CNN International', 'Си-эн-эн', 'CNN'],
        fallback='CNN International',
    ) == 'Си-эн-эн',
)
check(
    'override находится даже при суффиксе качества в исходном имени',
    build.resolve_name_override(
        'Sarafan (576p)',
        {'sarafan': 'Сарафан'},
    ) == 'Сарафан',
)
check(
    'однобуквенное имя переопределяется только по точному tvg-id',
    build.resolve_tvg_id_override(
        'U.ru@SD',
        settings.get('tvg_id_name_overrides', {}),
    ) == 'Ю'
    and not build.resolve_tvg_id_override(
        'U',
        settings.get('tvg_id_name_overrides', {}),
    ),
)
check(
    'полное имя Смотрим 100% сопоставляется после очистки качества',
    build.resolve_name_override(
        'Smotrim 100% Prazdnik (1080p)',
        {
            build.canonical_key('smotrim 100% prazdnik'):
                'Смотрим 100% Праздник',
        },
    ) == 'Смотрим 100% Праздник',
)
check(
    'английский канал не получает вымышленное русское имя',
    build.pick_russian_name(
        ['CNN International', 'CNN'],
        fallback='CNN International',
    ) == 'CNN International',
)
check(
    'ручное переименование остаётся приоритетом',
    build.pick_official_name(
        'Россия 1',
        ['Russia 1', 'Россия 1'],
        fallback='Russia 1',
    ) == 'Россия 1',
)
check(
    'видимые латинские названия каналов имеют русские override',
    all(
        settings.get('name_overrides', {}).get(key) == value
        for key, value in {
            'match arena': 'Матч! Арена',
            'match boets': 'Матч! Боец',
            'match igra': 'Матч! Игра',
            'match premier': 'Матч! Премьер',
            'match strana': 'Матч! Страна',
            'match ultra': 'Матч! Ультра',
            'boks tv': 'Бокс ТВ',
            'mma-tv.com': 'ММА-ТВ',
            'russian extreme ultra': 'Русский Экстрим Ultra',
            'astrahan.ru sport': 'Астрахань спорт',
            'start triumf': 'Старт Триумф',
            'poekhali': 'Поехали!',
            'sarafan': 'Сарафан',
            'smotrim 100% k 1': 'Смотрим 100% К одному',
            'smotrim 100% prazdnik': 'Смотрим 100% Праздник',
            'smotrim 100% talk-show': 'Смотрим 100% Ток-шоу',
            'subbota!': 'Суббота!',
            'tnt (russia)': 'ТНТ',
            'tvoe tv': 'Твоё ТВ',
            'tvoye tv yumor': 'Твоё ТВ Юмор',
            'aris 24': 'Арис 24',
            'arkhyz 24': 'Архыз 24',
            'arktika 24': 'Арктика 24',
            'astrahan 24': 'Астрахань 24',
            'bashkortostan 24': 'Башкортостан 24',
            'belgorod 24': 'Белгород 24',
            '365 days tv': '365 дней ТВ',
            'city eden kinodok': 'Сити Эдем Кинодок',
            'doctor': 'Доктор',
            'glazami turista': 'Глазами туриста',
            'istoriya': 'История',
            'kto est kto': 'Кто есть кто',
            'nauka': 'Наука',
            'neizvestnaya planeta': 'Неизвестная планета',
            '1mus': 'Первый Музыкальный Канал',
            'apostrophe tv': 'Апостроф ТВ',
            'army tv': 'Армия ТВ',
            'avers': 'Аверс',
            'black sea tv': 'Черноморское ТВ',
            'dim': 'Дом',
            'eko tv': 'Эко ТВ',
            'espreso tv': 'Эспрессо ТВ',
            'first music channel': 'Первый Музыкальный Канал',
            'first music channel russia': 'Первый Музыкальный Канал Россия',
            'hit fm': 'Хит ФМ',
            'irt': 'ИРТ',
            'izmail tv': 'Измаил ТВ',
            'kus-kus': 'Кус-Кус',
            'lugansk 24': 'Луганск 24',
            'madaniyat': 'Маданият',
            'megogo music': 'MEGOGO Музыка',
            'mtrk': 'МТРК',
            'music': 'Музыка',
            'my ukraina+': 'Мы — Украина+',
            'pershyi': 'Первый (Украина)',
            'perviy informationniy': 'Первый информационный',
            'pervyy gorodskoy odessa': 'Первый городской (Одесса)',
            "pervyy muzykal'nyy by": 'Первый Музыкальный Канал',
            'radio mir': 'Радио Мир',
            'sonce': 'Солнце',
            'telekanal rai': 'Телеканал РАИ',
            'tv7 kharkiv': 'ТВ7 Харьков',
        }.items()
    ),
)
effective_overrides = dict(overrides)
for raw_name, russian_name in list(overrides.items()):
    effective_overrides.setdefault(build.canonical_key(raw_name), russian_name)
observed_names = {
    'DIM (576p)': 'Дом',
    'Eko TV (720p)': 'Эко ТВ',
    'Espreso TV (1080p)': 'Эспрессо ТВ',
    'First Music Channel (1080p)': 'Первый Музыкальный Канал',
    'First Music Channel Russia (1080p)': 'Первый Музыкальный Канал Россия',
    'Hit FM (1080p)': 'Хит ФМ',
    'IRT (720p)': 'ИРТ',
    'Izmail TV (384p)': 'Измаил ТВ',
    'Kus-Kus': 'Кус-Кус',
    'Lugansk 24 (576p)': 'Луганск 24',
    'Madaniyat': 'Маданият',
    'Megogo Music': 'MEGOGO Музыка',
    'MTRK (576p)': 'МТРК',
    'Music (480p) [Not 24/7]': 'Музыка',
    'My Ukraina+': 'Мы — Украина+',
    'Pershyi (1080p)': 'Первый (Украина)',
    'Perviy Informationniy HD (1080p)': 'Первый информационный',
    'Pervyy gorodskoy. Odessa (576p)': 'Первый городской (Одесса)',
    "Pervyy Muzykal'nyy BY": 'Первый Музыкальный Канал',
    'Apostrophe TV (1080p)': 'Апостроф ТВ',
    'Army TV (1080p)': 'Армия ТВ',
    'Avers (480p)': 'Аверс',
    'Black Sea TV': 'Черноморское ТВ',
    'Radio Mir (720p)': 'Радио Мир',
    'Sonce': 'Солнце',
    'Telekanal RAI (480p)': 'Телеканал РАИ',
    'TV7 Kharkiv (576p)': 'ТВ7 Харьков',
    '1Mus': 'Первый Музыкальный Канал',
    'Poekhali!': 'Поехали!',
    'Sarafan': 'Сарафан',
    'Smotrim 100% k 1 (1080p)': 'Смотрим 100% К одному',
    'Smotrim 100% Prazdnik (1080p)': 'Смотрим 100% Праздник',
    'Smotrim 100% Talk-show (1080p)': 'Смотрим 100% Ток-шоу',
    'Subbota! (1080p)': 'Суббота!',
    'TNT (Russia) HD (1080p)': 'ТНТ',
    'Tvoe TV (1080p)': 'Твоё ТВ',
    'Tvoye TV Yumor (1080p)': 'Твоё ТВ Юмор',
    'Aris 24 (720p) [Not 24/7]': 'Арис 24',
    'Arkhyz 24 (1080p)': 'Архыз 24',
    'Arktika 24 (1080p)': 'Арктика 24',
    'Astrahan 24 (720p)': 'Астрахань 24',
    'Bashkortostan 24 (1080p)': 'Башкортостан 24',
    'Belgorod 24 (1080p)': 'Белгород 24',
    '365 days TV (576p)': '365 дней ТВ',
    'City Eden KinoDok [Not 24/7]': 'Сити Эдем Кинодок',
    'Doctor (1080p)': 'Доктор',
    'Glazami Turista': 'Глазами туриста',
    'Istoriya (576p)': 'История',
    'Kto est kto (576p)': 'Кто есть кто',
    'Nauka (1080p)': 'Наука',
    'Neizvestnaya planeta': 'Неизвестная планета',
}
check(
    'имена со скриншотов разрешаются вместе с качеством/служебными суффиксами',
    all(
        build.resolve_name_override(name, effective_overrides) == russian_name
        for name, russian_name in observed_names.items()
    ),
)
same_id_names = build.index_russian_names_by_tvg_id([
    build.Channel(
        name='Sarafan', tvg_name='Sarafan', tvg_id='Sarafan.ru@SD',
        logo='', group='', country='RU', url='http://example.com/latin',
    ),
    build.Channel(
        name='Сарафан', tvg_name='Сарафан', tvg_id='Sarafan.ru@HD',
        logo='', group='', country='RU', url='http://example.com/cyrillic',
    ),
])
check(
    'кириллическое имя восстанавливается по тому же специфичному tvg-id',
    build.resolve_russian_tvg_name('Sarafan.ru@SD', same_id_names) == 'Сарафан',
)
generic_id_names = build.index_russian_names_by_tvg_id([
    build.Channel(
        name='Суббота!', tvg_name='Суббота!', tvg_id='super',
        logo='', group='', country='RU', url='http://example.com/generic',
    ),
])
check(
    'общий tvg-id не используется для подстановки имени',
    not build.resolve_russian_tvg_name('super', generic_id_names),
)
check(
    'русский алиас базы точно сопоставляется по имени источника',
    build.resolve_russian_alias(
        ['English Channel'],
        build.database_name_aliases([
            {'name': 'English Channel', 'alt_names': 'English Alias;Русский канал'},
        ]),
    ) == 'Русский канал',
)
check(
    'неподтверждённое сходство не выдумывает русское имя',
    not build.resolve_russian_alias(
        ['A2'],
        build.database_name_aliases([
            {'name': 'А2', 'alt_names': 'А2'},
        ]),
    ),
)
check(
    'pick_display_name предпочитает русское display-name',
    build.pick_display_name(
        ['CNN International', 'CNN International', 'Си-эн-эн'],
        'CNN International',
    ) == 'Си-эн-эн',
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
