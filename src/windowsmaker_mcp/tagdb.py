"""100% Offline binary ``tagname.x`` reader, DBDump CSV exporter, and tag patch validator.

Supports InTouch 2012 (10.5/10.6) and InTouch 2017 (17.x) without invoking
``wm.exe``, ``dbdump.exe``, or ``dbload.exe``.

Binary layout of ``tagname.x`` (verified against real InTouch 2012 R2 and 2017 U3
projects and cross-checked against vendor ``DBDump`` CSV exports):

* **512-byte file header** (``0x000..0x200``):
  - ``0x00`` (``<I``): magic ``0xABCD1234``.
  - ``0x04`` (``<I``): header format version (``8`` in both 2012 R2 and 2017 U3).
  - ``0x0C`` (``<H``): allocated slot count (matches ``(file_size - 512) // 512``).
  - ``0x0E`` (``<H``): 1-based head of deleted-slot free list (``0`` if none).
  - ``0x2C`` (``4s``): ``b'XDB_'`` signature on InTouch 2017 (absent on 2012 R2,
    where bytes ``0x2C..0x30`` hold ``u32(1)``).

* **Fixed 512-byte tag slots** starting at offset ``0x200``:
  - ``slot_index`` is 0-based (``0 .. slot_count - 1``); file offset is
    ``0x200 + slot_index * 0x200``.
  - Internal InTouch numeric tag ID (``id``) is **1-based** (``slot_index + 1``),
    confirmed independently by:
    1. ``$System`` resides at ``slot_index = 0`` -> ``id = 1``, and every user
       tag's ``group_id`` (``u16`` at slot offset ``88``) equals ``1``.
    2. Deleted-slot free list starts at header ``u16@0x0E`` and chains through
       slot ``u16@90`` using 1-based slot IDs, terminating at ``0``.
    3. ``HistoryTrend`` pen references (``u16`` at slot offsets ``104, 106, 112, 114``)
       use 1-based slot IDs.
  - Empty or deleted slots have ``slot[0] == 0x00`` (InTouch clears the first
    byte of the tag name to NUL when deleting a tag and links it into the free
    list while leaving residual bytes in the remainder of the slot).
  - Common fields (all active slots):
    - ``[0..33]``: CP1252 NUL-terminated tag name (max 32 chars).
    - ``[33..84]``: CP1252 NUL-terminated comment (max 50 chars).
    - ``[84]``: ``raw_type_byte`` identifying tag type and IO ReadOnly flag.
    - ``[86]``: scope byte (``0xFF`` = built-in system ``$`` tag, ``0x02`` = I/O,
      ``0x00`` = Memory / Group / Indirect / Trend).
    - ``[88..90]`` (``<H``): 1-based AlarmGroup tag ID (``0`` for system/root).
    - ``[328..332]`` (``<I``): flags bitmask (``0x01`` = Logged,
      ``0x02`` = EventLogged, ``0x10`` = RetentiveValue).
  - Type-specific verified fields:
    - Discrete (``MemoryDisc``, ``IODisc``): ``[104]`` InitialDisc (``0=Off, 1=On``),
      ``[105]`` AlarmState (``0x78=On, 0x79=Off, 0x7A=None``),
      ``[106..122]`` OnMsg, ``[122..138]`` OffMsg, ``[138..140]`` (``<H``) AlarmPri;
      ``IODisc`` adds ``[140..144]`` (``<I``) access_id and ``[144..224]`` ItemName.
    - Integer (``MemoryInt``, ``IOInt``): ``[130..164]`` EngUnits,
      ``[164..168]`` (``<i``) InitialValue, ``[168..172]`` (``<i``) MinValue/MinEU,
      ``[172..176]`` (``<i``) MaxValue/MaxEU; ``IOInt`` adds ``[200..204]`` (``<I``)
      access_id, ``[204..284]`` ItemName, ``[288..292]`` (``<i``) MinRaw,
      ``[292..296]`` (``<i``) MaxRaw.
    - Real (``MemoryReal``, ``IOReal``): same offsets as Integer, with ``<f``
      (IEEE-754 float32) for InitialValue, MinValue/MinEU, MaxValue/MaxEU,
      MinRaw, MaxRaw.
    - Message (``MemoryMsg``, ``IOMsg``): ``[104]`` (``u8``) MaxLength,
      ``[105..237]`` InitialMessage; ``IOMsg`` adds ``[240..244]`` (``<I``)
      access_id and ``[244..324]`` ItemName.
"""
from __future__ import annotations

import csv
import io
import math
from pathlib import Path
import re
import struct

from .common import atomic_write_bytes

SECTIONS = {'IOAccess', 'AlarmGroup', 'MemoryDisc', 'IODisc', 'MemoryInt', 'IOInt',
            'MemoryReal', 'IOReal', 'MemoryMsg', 'IOMsg', 'GroupVar', 'HistoryTrend',
            'TagID', 'IndirectDisc', 'IndirectAnalog', 'IndirectMsg', 'SuperTag'}
NUMERIC_FIELDS = {
    'initialvalue', 'minvalue', 'maxvalue', 'mineu', 'maxeu', 'minraw', 'maxraw',
    'deadband', 'valuedeadband', 'logdeadband', 'alarmdeadband',
    'alarmvaluedeadband', 'alarmdevdeadband',
    'lolovalue', 'lovalue', 'hivalue', 'hihivalue', 'minordevvalue', 'majordevvalue',
    'loloalarmvalue', 'loalarmvalue', 'hialarmvalue', 'hihialarmvalue',
    'minordevalarmvalue', 'majordevalarmvalue', 'rocalarmvalue',
    'devtarget', 'rocvalue', 'lolopri', 'lopri', 'hipri', 'hihipri',
    'loloalarmpri', 'loalarmpri', 'hialarmpri', 'hihialarmpri',
    'minordevalarmpri', 'majordevalarmpri', 'rocalarmpri',
    'minordevpri', 'majordevpri', 'rocpri', 'alarmpri', 'maxlength',
    'eventlogpri', 'alarmseverity', 'samplerate', 'scale', 'offset',
}

HEADER_SIZE = 512
SLOT_SIZE = 512
TAGNAME_X_MAGIC = 0xABCD1234
XDB_SIGNATURE = b'XDB_'
XDB_SIGNATURE_OFFSET = 44
MAX_TAGNAME_X_BYTES = 128_000_000

FLAG_LOGGED = 0x01
FLAG_EVENT_LOGGED = 0x02
FLAG_RETENTIVE = 0x10

INT32_MIN = -2_147_483_648
INT32_MAX = 2_147_483_647
MAX_TAG_NAME_LEN = 32
MAX_COMMENT_LEN = 50
MAX_MSG_LEN = 131

# Verified against real InTouch 2012 R2 & InTouch 2017 U3
# tagname.x binaries and DBDump CSV exports.
TAG_TYPE_MAP: dict[int, str] = {
    0xC9: 'IODisc',          # Read-Only I/O Discrete
    0xCA: 'IODisc',          # Read-Write I/O Discrete
    0xCB: 'IOInt',           # Read-Only I/O Integer
    0xCC: 'IOInt',           # Read-Write I/O Integer
    0xCD: 'IOReal',          # Read-Only I/O Real
    0xCE: 'IOReal',          # Read-Write I/O Real
    0xCF: 'IOMsg',           # Read-Only I/O Message
    0xD0: 'IOMsg',           # Read-Write I/O Message
    0xD1: 'MemoryDisc',      # Memory Discrete
    0xD3: 'MemoryInt',       # Memory Integer
    0xD5: 'MemoryReal',      # Memory Real
    0xD7: 'MemoryMsg',       # Memory Message
    0xD9: 'AlarmGroup',      # Alarm Group ($System and user alarm groups)
    0xDA: 'GroupVar',        # Group Variable
    0xDE: 'HistoryTrend',    # Historical Trend
    0xDF: 'TagID',           # Tag ID
    0xE0: 'IndirectDisc',    # Indirect Discrete
    0xE1: 'IndirectAnalog',  # Indirect Analog
    0xE2: 'IndirectMsg',     # Indirect Message
    0xE3: 'SuperTag',        # SuperTag
}

READ_ONLY_IO_TYPES: frozenset[int] = frozenset({0xC9, 0xCB, 0xCD, 0xCF})
IO_SECTIONS: frozenset[str] = frozenset({'IODisc', 'IOInt', 'IOReal', 'IOMsg'})
INT_SECTIONS: frozenset[str] = frozenset({'MemoryInt', 'IOInt'})
REAL_SECTIONS: frozenset[str] = frozenset({'MemoryReal', 'IOReal'})
DISC_SECTIONS: frozenset[str] = frozenset({'MemoryDisc', 'IODisc'})
MSG_SECTIONS: frozenset[str] = frozenset({'MemoryMsg', 'IOMsg'})
NON_TAG_SECTIONS: frozenset[str] = frozenset({'IOAccess', 'AlarmGroup'})

DISC_ALARM_STATES: dict[int, str] = {
    0x78: 'On',
    0x79: 'Off',
    0x7A: 'None',
}

_ANALOG_ALARM_COLUMNS: list[str] = [
    'AlarmValueDeadband', 'AlarmDevDeadband', 'Deadband', 'LogDeadband',
    'LoLoAlarmState', 'LoLoAlarmValue', 'LoLoAlarmPri',
    'LoAlarmState', 'LoAlarmValue', 'LoAlarmPri',
    'HiAlarmState', 'HiAlarmValue', 'HiAlarmPri',
    'HiHiAlarmState', 'HiHiAlarmValue', 'HiHiAlarmPri',
    'MinorDevAlarmState', 'MinorDevAlarmValue', 'MinorDevAlarmPri',
    'MajorDevAlarmState', 'MajorDevAlarmValue', 'MajorDevAlarmPri',
    'DevTarget', 'ROCAlarmState', 'ROCAlarmValue', 'ROCAlarmPri', 'ROCTimeBase',
    'AlarmComment',
]

# Canonical DBDump section export order & columns (subset of 100%-verified fields
# plus standard alarm/IO attributes so prepare_tag_changes & DBLoad work end-to-end).
CSV_SECTION_SCHEMAS: dict[str, list[str]] = {
    'AlarmGroup': ['Group', 'Comment'],
    'MemoryDisc': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'InitialDisc', 'OffMsg', 'OnMsg', 'AlarmState', 'AlarmPri', 'AlarmComment',
    ],
    'IODisc': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'InitialDisc', 'OffMsg', 'OnMsg', 'AlarmState', 'AlarmPri', 'AlarmComment',
        'AccessName', 'ItemName', 'ReadOnly',
    ],
    'MemoryInt': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'EngUnits', 'InitialValue', 'MinValue', 'MaxValue',
        *_ANALOG_ALARM_COLUMNS,
    ],
    'IOInt': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'EngUnits', 'InitialValue', 'MinEU', 'MaxEU', 'MinRaw', 'MaxRaw',
        *_ANALOG_ALARM_COLUMNS,
        'AccessName', 'ItemName', 'ReadOnly',
    ],
    'MemoryReal': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'EngUnits', 'InitialValue', 'MinValue', 'MaxValue',
        *_ANALOG_ALARM_COLUMNS,
    ],
    'IOReal': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'EngUnits', 'InitialValue', 'MinEU', 'MaxEU', 'MinRaw', 'MaxRaw',
        *_ANALOG_ALARM_COLUMNS,
        'AccessName', 'ItemName', 'ReadOnly',
    ],
    'MemoryMsg': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'MaxLength', 'InitialMessage',
    ],
    'IOMsg': [
        'Group', 'Comment', 'Logged', 'EventLogged', 'RetentiveValue',
        'MaxLength', 'InitialMessage', 'AccessName', 'ItemName', 'ReadOnly',
    ],
    'GroupVar': ['Group', 'Comment'],
    'HistoryTrend': ['Group', 'Comment'],
    'TagID': ['Group', 'Comment'],
    'IndirectDisc': ['Group', 'Comment', 'EventLogged', 'RetentiveValue'],
    'IndirectAnalog': ['Group', 'Comment', 'EventLogged', 'RetentiveValue'],
    'IndirectMsg': ['Group', 'Comment', 'EventLogged', 'RetentiveValue'],
    'SuperTag': ['Group', 'Comment'],
}

# InTouch allows CP1252 letters (e.g. Spanish 'ñ'), digits (not leading),
# '_', '$', '#', '@', '-', '%', and '\' (SuperTag member separator).
_TAG_NAME_FIRST_EXTRA = frozenset('_$#@')
_TAG_NAME_BODY_EXTRA = frozenset('_$-#@%\\')
_DISALLOWED_NAME_CHARS = re.compile(r'[\s\x00-\x1f"\',;:+*/=<>()\[\]{}!?|&^~`]')

_VALID_ACTIONS = frozenset({'create', 'modify', 'update', 'delete'})


def _resolve_tagname_x(path: Path) -> Path:
    """Accept either a ``tagname.x`` file path or a project folder containing it."""
    p = Path(path)
    if p.is_dir():
        candidate = p / 'tagname.x'
        if candidate.is_file():
            return candidate
        # Case-insensitive fallback on case-sensitive filesystems.
        for child in p.iterdir():
            if child.is_file() and child.name.lower() == 'tagname.x':
                return child
        raise FileNotFoundError(f'tagname.x not found in project directory: {p}')
    if not p.is_file():
        raise FileNotFoundError(f'tagname.x file not found: {p}')
    return p


def _decode_cstr(buf: bytes) -> str:
    """Decode a NUL-terminated CP1252 byte slice."""
    nul = buf.find(0)
    raw = buf[:nul] if nul != -1 else buf
    return raw.decode('cp1252', errors='replace')


def _safe_float(value: float) -> float | None:
    """Return finite float rounded away from binary32 noise, or None if non-finite."""
    if not math.isfinite(value):
        return None
    return float(value)


def _format_float(value: float | None) -> str:
    if value is None:
        return '0'
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f'{value:.7g}'


def _yes_no(flag: bool) -> str:
    return 'Yes' if flag else 'No'


def _parse_slot(slot: bytes, slot_index: int) -> dict | None:
    """Parse one 512-byte ``tagname.x`` slot; return ``None`` if empty or deleted."""
    if slot[0] == 0:
        return None

    name = _decode_cstr(slot[0:33])
    if not name:
        return None

    comment = _decode_cstr(slot[33:84])
    raw_type_byte = slot[84]
    scope_byte = slot[86]
    group_id = struct.unpack_from('<H', slot, 88)[0]
    flags = struct.unpack_from('<I', slot, 328)[0]

    tag_type = TAG_TYPE_MAP.get(raw_type_byte, f'Unknown_0x{raw_type_byte:02X}')
    is_system = (scope_byte == 0xFF) or name.startswith('$')

    entry: dict = {
        'id': slot_index + 1,
        'slot_index': slot_index,
        'name': name,
        'comment': comment,
        'type': tag_type,
        'raw_type_byte': raw_type_byte,
        'is_system': is_system,
        'group_id': group_id,
        'group': '',
        'logged': bool(flags & FLAG_LOGGED),
        'event_logged': bool(flags & FLAG_EVENT_LOGGED),
        'retentive': bool(flags & FLAG_RETENTIVE),
    }

    if tag_type in IO_SECTIONS:
        entry['read_only'] = raw_type_byte in READ_ONLY_IO_TYPES

    if tag_type in DISC_SECTIONS:
        entry['initial_disc'] = 'On' if slot[104] == 1 else 'Off'
        entry['alarm_state'] = DISC_ALARM_STATES.get(slot[105], 'None')
        entry['on_msg'] = _decode_cstr(slot[106:122])
        entry['off_msg'] = _decode_cstr(slot[122:138])
        entry['alarm_pri'] = struct.unpack_from('<H', slot, 138)[0]
        if tag_type == 'IODisc':
            entry['access_id'] = struct.unpack_from('<I', slot, 140)[0]
            entry['item_name'] = _decode_cstr(slot[144:224])

    elif tag_type in INT_SECTIONS:
        entry['eng_units'] = _decode_cstr(slot[130:164])
        init_val, min_val, max_val = struct.unpack_from('<iii', slot, 164)
        entry['initial_value'] = init_val
        if tag_type == 'MemoryInt':
            entry['min_value'] = min_val
            entry['max_value'] = max_val
        else:
            entry['min_eu'] = min_val
            entry['max_eu'] = max_val
            min_raw, max_raw = struct.unpack_from('<ii', slot, 288)
            entry['min_raw'] = min_raw
            entry['max_raw'] = max_raw
            entry['access_id'] = struct.unpack_from('<I', slot, 200)[0]
            entry['item_name'] = _decode_cstr(slot[204:284])

    elif tag_type in REAL_SECTIONS:
        entry['eng_units'] = _decode_cstr(slot[130:164])
        init_val, min_val, max_val = struct.unpack_from('<fff', slot, 164)
        entry['initial_value'] = _safe_float(init_val)
        if tag_type == 'MemoryReal':
            entry['min_value'] = _safe_float(min_val)
            entry['max_value'] = _safe_float(max_val)
        else:
            entry['min_eu'] = _safe_float(min_val)
            entry['max_eu'] = _safe_float(max_val)
            min_raw, max_raw = struct.unpack_from('<ff', slot, 288)
            entry['min_raw'] = _safe_float(min_raw)
            entry['max_raw'] = _safe_float(max_raw)
            entry['access_id'] = struct.unpack_from('<I', slot, 200)[0]
            entry['item_name'] = _decode_cstr(slot[204:284])

    elif tag_type in MSG_SECTIONS:
        entry['max_length'] = slot[104]
        entry['initial_message'] = _decode_cstr(slot[105:237])
        if tag_type == 'IOMsg':
            entry['access_id'] = struct.unpack_from('<I', slot, 240)[0]
            entry['item_name'] = _decode_cstr(slot[244:324])

    return entry


def read_tagname_x(path: Path) -> dict:
    """Parse an InTouch binary ``tagname.x`` file completely offline.

    ``path`` may be either the ``tagname.x`` file itself or a project directory
    containing ``tagname.x``.

    Returns::

        {
            'source': 'tagname.x',
            'path': str,
            'header': {
                'magic': int,
                'format_version': int,
                'header_slot_count': int,
                'free_list_head': int,
                'has_xdb_signature': bool,
            },
            'slot_count': int,
            'count': int,
            'user_count': int,
            'system_count': int,
            'deleted_count': int,
            'empty_count': int,
            'tags': [...],
            'by_name': {name_lower: tag, ...},
            'by_id': {id_1based: tag, ...},
            'type_counts': {section_name: int, ...},
        }
    """
    file_path = _resolve_tagname_x(path)
    file_size = file_path.stat().st_size
    if file_size > MAX_TAGNAME_X_BYTES:
        raise ValueError(f'tagname.x exceeds {MAX_TAGNAME_X_BYTES} byte safety limit: {file_size}')
    if file_size < HEADER_SIZE:
        raise ValueError(f'Invalid tagname.x: file too small ({file_size} bytes, minimum {HEADER_SIZE})')
    if (file_size - HEADER_SIZE) % SLOT_SIZE != 0:
        raise ValueError(
            f'Invalid tagname.x: body size {file_size - HEADER_SIZE} is not a multiple of {SLOT_SIZE} bytes'
        )

    data = file_path.read_bytes()
    if len(data) != file_size:
        raise ValueError('tagname.x size changed during read')
    magic, format_version = struct.unpack_from('<II', data, 0)
    if magic != TAGNAME_X_MAGIC:
        raise ValueError(f'Invalid tagname.x magic: expected 0x{TAGNAME_X_MAGIC:08X}, got 0x{magic:08X}')

    header_slot_count, free_list_head = struct.unpack_from('<HH', data, 12)
    has_xdb_signature = data[XDB_SIGNATURE_OFFSET:XDB_SIGNATURE_OFFSET + 4] == XDB_SIGNATURE
    slot_count = (file_size - HEADER_SIZE) // SLOT_SIZE
    if format_version != 8:
        raise ValueError(f'Unsupported tagname.x format version {format_version}')
    if slot_count != header_slot_count:
        raise ValueError(f'Invalid tagname.x slot count: header declares {header_slot_count}, found {slot_count}')
    free = free_list_head
    seen = set()
    while free:
        offset = HEADER_SIZE + (free - 1) * SLOT_SIZE
        if free > slot_count or free in seen or data[offset] != 0:
            raise ValueError(f'Invalid tagname.x free list at slot {free}')
        seen.add(free)
        free = struct.unpack_from('<H', data, offset + 90)[0]

    tags: list[dict] = []
    by_name: dict[str, dict] = {}
    by_id: dict[int, dict] = {}
    type_counts: dict[str, int] = {}
    user_count = 0
    system_count = 0
    deleted_count = 0
    empty_count = 0

    for slot_index in range(slot_count):
        offset = HEADER_SIZE + slot_index * SLOT_SIZE
        slot = data[offset:offset + SLOT_SIZE]
        if slot[0] == 0:
            if any(slot):
                deleted_count += 1
            else:
                empty_count += 1
            continue

        entry = _parse_slot(slot, slot_index)
        if entry is None:
            empty_count += 1
            continue

        tags.append(entry)
        key = entry['name'].lower()
        if key in by_name:
            raise ValueError(f"Ambiguous tag {entry['name']!r} in slots {by_name[key]['id']} and {entry['id']}")
        by_name[key] = entry
        by_id[entry['id']] = entry
        tag_type = entry['type']
        type_counts[tag_type] = type_counts.get(tag_type, 0) + 1
        if entry['is_system']:
            system_count += 1
        else:
            user_count += 1

    # Second pass: resolve 1-based group_id -> AlarmGroup tag name (e.g. 1 -> '$System').
    for entry in tags:
        gid = entry['group_id']
        if gid and gid in by_id:
            entry['group'] = by_id[gid]['name']

    return {
        'source': 'tagname.x',
        'path': str(file_path),
        'header': {
            'magic': magic,
            'format_version': format_version,
            'header_slot_count': header_slot_count,
            'free_list_head': free_list_head,
            'has_xdb_signature': has_xdb_signature,
        },
        'slot_count': slot_count,
        'count': len(tags),
        'user_count': user_count,
        'system_count': system_count,
        'deleted_count': deleted_count,
        'empty_count': empty_count,
        'tags': tags,
        'by_name': by_name,
        'by_id': by_id,
        'type_counts': type_counts,
    }


def _csv_row_for_tag(section: str, tag: dict) -> list[str]:
    """Serialize one parsed ``tagname.x`` tag dict into DBDump CSV row values."""
    group = tag.get('group') or '$System'
    comment = tag.get('comment', '')
    logged = _yes_no(bool(tag.get('logged', False)))
    event_logged = _yes_no(bool(tag.get('event_logged', False)))
    retentive = _yes_no(bool(tag.get('retentive', False)))

    if section == 'AlarmGroup':
        return [tag['name'], group, comment]
    if section == 'MemoryDisc':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            tag.get('initial_disc', 'Off'),
            tag.get('off_msg', ''),
            tag.get('on_msg', ''),
            tag.get('alarm_state', 'None'),
            str(tag.get('alarm_pri', 1)),
            tag.get('alarm_comment', ''),
        ]
    if section == 'IODisc':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            tag.get('initial_disc', 'Off'),
            tag.get('off_msg', ''),
            tag.get('on_msg', ''),
            tag.get('alarm_state', 'None'),
            str(tag.get('alarm_pri', 1)),
            tag.get('alarm_comment', ''),
            tag.get('access_name', ''),
            tag.get('item_name', ''),
            _yes_no(bool(tag.get('read_only', False))),
        ]
    analog_alarm_blanks = [''] * len(_ANALOG_ALARM_COLUMNS)
    if section == 'MemoryInt':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            tag.get('eng_units', ''),
            str(tag.get('initial_value', 0)),
            str(tag.get('min_value', 0)),
            str(tag.get('max_value', 0)),
            *analog_alarm_blanks,
        ]
    if section == 'IOInt':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            tag.get('eng_units', ''),
            str(tag.get('initial_value', 0)),
            str(tag.get('min_eu', 0)),
            str(tag.get('max_eu', 0)),
            str(tag.get('min_raw', 0)),
            str(tag.get('max_raw', 0)),
            *analog_alarm_blanks,
            tag.get('access_name', ''),
            tag.get('item_name', ''),
            _yes_no(bool(tag.get('read_only', False))),
        ]
    if section == 'MemoryReal':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            tag.get('eng_units', ''),
            _format_float(tag.get('initial_value', 0.0)),
            _format_float(tag.get('min_value', 0.0)),
            _format_float(tag.get('max_value', 0.0)),
            *analog_alarm_blanks,
        ]
    if section == 'IOReal':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            tag.get('eng_units', ''),
            _format_float(tag.get('initial_value', 0.0)),
            _format_float(tag.get('min_eu', 0.0)),
            _format_float(tag.get('max_eu', 0.0)),
            _format_float(tag.get('min_raw', 0.0)),
            _format_float(tag.get('max_raw', 0.0)),
            *analog_alarm_blanks,
            tag.get('access_name', ''),
            tag.get('item_name', ''),
            _yes_no(bool(tag.get('read_only', False))),
        ]
    if section == 'MemoryMsg':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            str(tag.get('max_length', MAX_MSG_LEN)),
            tag.get('initial_message', ''),
        ]
    if section == 'IOMsg':
        return [
            tag['name'], group, comment, logged, event_logged, retentive,
            str(tag.get('max_length', MAX_MSG_LEN)),
            tag.get('initial_message', ''),
            tag.get('access_name', ''),
            tag.get('item_name', ''),
            _yes_no(bool(tag.get('read_only', False))),
        ]
    if section in ('IndirectDisc', 'IndirectAnalog', 'IndirectMsg'):
        return [tag['name'], group, comment, event_logged, retentive]
    # GroupVar, HistoryTrend, TagID, SuperTag
    return [tag['name'], group, comment]


def export_tagname_x_to_csv(app: Path, out_csv: Path, include_system: bool = False) -> dict:
    """Export ``tagname.x`` directly to a DBDump-compatible CP1252 CSV file offline.

    The output starts with ``:MODE=ASK`` and emits canonical DBDump sections
    parseable by :func:`windowsmaker_mcp.engineering.parse_dump` with zero errors.
    Writes atomically via a sibling temporary file and :func:`os.replace`.
    """
    parsed = read_tagname_x(app)
    out_path = Path(out_csv)

    grouped: dict[str, list[dict]] = {}
    skipped_unknown = 0
    for tag in parsed['tags']:
        if tag['is_system'] and not include_system:
            continue
        sec = tag['type']
        if sec not in CSV_SECTION_SCHEMAS:
            skipped_unknown += 1
            continue
        grouped.setdefault(sec, []).append(tag)

    stream = io.StringIO(newline='')
    header_writer = csv.writer(stream, lineterminator='\r\n', quoting=csv.QUOTE_MINIMAL)
    # Quote all data cells so trailing backslashes in comments/messages are never
    # misinterpreted as DBDump line continuations by engineering.parse_dump().
    row_writer = csv.writer(stream, lineterminator='\r\n', quoting=csv.QUOTE_ALL)

    header_writer.writerow([':MODE=ASK'])

    section_counts: dict[str, int] = {}
    exported_total = 0

    for sec, columns in CSV_SECTION_SCHEMAS.items():
        rows = grouped.get(sec)
        if not rows:
            continue
        header_writer.writerow([':' + sec] + columns)
        for tag in rows:
            row_writer.writerow(_csv_row_for_tag(sec, tag))
        section_counts[sec] = len(rows)
        exported_total += len(rows)

    if not section_counts:
        # Ensure engineering.parse_dump() always sees at least one recognized section.
        header_writer.writerow([':MemoryDisc'] + CSV_SECTION_SCHEMAS['MemoryDisc'])
        section_counts['MemoryDisc'] = 0

    payload = stream.getvalue().encode('cp1252', errors='replace')
    atomic_write_bytes(out_path, payload)

    result = {
        'source': 'tagname.x',
        'csv_path': str(out_path),
        'count': exported_total,
        'sections': section_counts,
        'include_system': include_system,
    }
    if skipped_unknown:
        result['skipped_unknown'] = skipped_unknown
    return result


def _is_valid_tag_name(name: str) -> tuple[bool, str | None]:
    """Validate an InTouch tag name (length <= 32, CP1252-encodable, legal chars)."""
    if not isinstance(name, str) or not name:
        return False, 'Tag name must be a non-empty string'
    if len(name) > MAX_TAG_NAME_LEN:
        return False, f'Tag name {name!r} exceeds maximum length of {MAX_TAG_NAME_LEN} characters ({len(name)})'
    try:
        name.encode('cp1252')
    except UnicodeEncodeError:
        return False, f'Tag name {name!r} contains characters not representable in CP1252'
    if _DISALLOWED_NAME_CHARS.search(name):
        return False, f'Tag name {name!r} contains disallowed whitespace, control, or operator characters'
    first = name[0]
    if not (first.isalpha() or first in _TAG_NAME_FIRST_EXTRA):
        return False, f'Tag name {name!r} must start with a letter or one of _, $, #, @'
    if name.startswith('\\') or name.endswith('\\') or '\\\\' in name:
        return False, f'Tag name {name!r} has malformed SuperTag member separator'
    for ch in name[1:]:
        if not (ch.isalnum() or ch in _TAG_NAME_BODY_EXTRA):
            return False, f'Tag name {name!r} contains invalid character {ch!r}'
    return True, None


def _parse_finite_number(raw) -> tuple[float | None, str | None]:
    """Parse int/float/numeric string to finite float; return ``(value, error)``."""
    if isinstance(raw, bool):
        return None, f'Boolean value {raw!r} is not a valid numeric value'
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, 'Numeric value cannot be empty'
        try:
            val = float(text)
        except ValueError:
            return None, f'Invalid numeric value {raw!r}'
    else:
        return None, f'Expected numeric value, got {type(raw).__name__}'
    if not math.isfinite(val):
        return None, f'Numeric value must be finite, got {raw!r}'
    return val, None


def _check_int32(val: float, field_label: str, tag_name: str, errors: list[str], warnings: list[str]) -> None:
    if val < INT32_MIN or val > INT32_MAX:
        errors.append(
            f'{tag_name}: {field_label}={val:g} is outside signed 32-bit integer range [{INT32_MIN}, {INT32_MAX}]'
        )
    elif not val.is_integer():
        warnings.append(f'{tag_name}: {field_label}={val} is not an integer and will be truncated on integer tag')


def validate_patch_offline(app: Path, changes: list[dict]) -> dict:
    """Validate proposed tag changes purely offline against ``tagname.x``.

    Accepts DBDump-style changes ``{'section', 'name', 'fields'}`` and/or explicit
    action changes ``{'action': 'create'|'modify'|'update'|'delete', 'name', ...}``.
    Checks:
    - Tag name syntax, CP1252 encodability, and length <= 32.
    - Protection against creating, modifying, or deleting system ``$`` tags.
    - Duplicate changes targeting the same tag (case-insensitive).
    - Existence rules (``create`` must not already exist; ``modify``/``delete`` must exist).
    - Prohibition on changing an existing tag's type/section.
    - Numeric bounds consistency (``MinValue <= MaxValue``, ``MinEU <= MaxEU``,
      ``MinRaw <= MaxRaw``, ``InitialValue`` within active bounds — merging with
      existing bounds from ``tagname.x`` on partial modifications).
    - Message ``MaxLength`` range (1..131) and comment length warnings (> 50).

    Returns::

        {
            'valid': bool,
            'errors': [...],
            'warnings': [...],
            'checked': int,
            'execution_mode': 'offline',
        }
    """
    parsed = read_tagname_x(app)
    by_name: dict[str, dict] = parsed['by_name']

    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(changes, list):
        return {
            'valid': False,
            'errors': ['changes must be a list of tag change dicts'],
            'warnings': [],
            'checked': 0,
            'execution_mode': 'offline',
        }

    if not changes:
        return {
            'valid': True,
            'errors': [],
            'warnings': ['No tag changes supplied'],
            'checked': 0,
            'execution_mode': 'offline',
        }

    seen_names: set[str] = set()
    checked = 0

    for idx, change in enumerate(changes):
        checked += 1
        prefix = f'change[{idx}]'
        if not isinstance(change, dict):
            errors.append(f'{prefix}: change entry must be a dict')
            continue

        raw_action = change.get('action')
        if raw_action is not None:
            if not isinstance(raw_action, str) or raw_action.lower() not in _VALID_ACTIONS:
                errors.append(
                    f'{prefix}: invalid action {raw_action!r} (expected create, modify, update, or delete)'
                )
                continue
            action = 'modify' if raw_action.lower() == 'update' else raw_action.lower()
        else:
            action = None

        name = change.get('name')
        ok_name, name_err = _is_valid_tag_name(name)
        if not ok_name:
            errors.append(f'{prefix}: {name_err}')
            continue

        key = name.lower()
        existing = by_name.get(key)

        if key in seen_names:
            errors.append(f'{prefix}: duplicate change for tag {name!r}')
        seen_names.add(key)

        # System '$' tag protection.
        if name.startswith('$') or (existing is not None and existing['is_system']):
            errors.append(f'{prefix}: cannot overwrite or modify system tag {name!r}')
            continue

        # Infer action if omitted.
        effective_action = action or ('modify' if existing is not None else 'create')

        if action == 'create' and existing is not None:
            errors.append(f'{prefix}: cannot create tag {name!r}; tag already exists as {existing["type"]}')
            continue
        if action in ('modify', 'delete') and existing is None:
            errors.append(f'{prefix}: cannot {action} tag {name!r}; tag does not exist in tagname.x')
            continue

        raw_section = change.get('section') or change.get('type')
        if raw_section is not None:
            if not isinstance(raw_section, str) or raw_section not in SECTIONS:
                errors.append(f'{prefix}: unknown tag section/type {raw_section!r} for tag {name!r}')
                continue

        if effective_action == 'create' and raw_section is None:
            errors.append(f'{prefix}: section/type is required when creating tag {name!r}')
            continue

        if existing is not None and raw_section is not None:
            # IOAccess lives in dde.cfg (separate namespace from tagname.x).
            if raw_section != 'IOAccess' and raw_section != existing['type']:
                errors.append(
                    f'{prefix}: cannot change tag type of {name!r} from {existing["type"]} to {raw_section}'
                )
                continue

        target_section = raw_section or (existing['type'] if existing is not None else None)

        if effective_action == 'delete':
            warnings.append(
                f'{prefix}: deleting tag {name!r} — verify no windows or scripts still reference it'
            )
            continue

        # Validate fields payload.
        fields = change.get('fields')
        if fields is None:
            if effective_action == 'modify':
                warnings.append(f'{prefix}: modify change for {name!r} specifies no fields')
            fields = {}
        elif not isinstance(fields, dict):
            errors.append(f'{prefix}: fields for tag {name!r} must be a dict')
            continue
        elif effective_action == 'modify' and not fields:
            warnings.append(f'{prefix}: modify change for {name!r} specifies empty fields')

        fields_ci: dict[str, tuple[str, object]] = {}
        field_error = False
        for fkey, fval in fields.items():
            if not isinstance(fkey, str) or not fkey:
                errors.append(f'{prefix}: invalid field name {fkey!r} for tag {name!r}')
                field_error = True
                continue
            low = fkey.lower()
            if low in fields_ci:
                errors.append(f'{prefix}: duplicate attribute {fkey!r} for tag {name!r}')
                field_error = True
                continue
            if isinstance(fval, str):
                if any(ch in fval for ch in '\r\n\x00'):
                    errors.append(f'{prefix}: field {fkey!r} for tag {name!r} contains CR, LF, or NUL')
                    field_error = True
                    continue
                try:
                    fval.encode('cp1252')
                except UnicodeEncodeError:
                    errors.append(f'{prefix}: field {fkey!r} for tag {name!r} is not CP1252-encodable')
                    field_error = True
                    continue
            fields_ci[low] = (fkey, fval)

        if field_error:
            continue

        # Comment length check (tagname.x stores at most 50 bytes + NUL).
        if 'comment' in fields_ci:
            cval = str(fields_ci['comment'][1])
            if len(cval) > MAX_COMMENT_LEN:
                warnings.append(
                    f'{prefix}: Comment for {name!r} is {len(cval)} chars (InTouch stores max {MAX_COMMENT_LEN})'
                )

        # Parse all supplied numeric fields.
        parsed_nums: dict[str, float] = {}
        num_error = False
        for low, (orig_key, raw_val) in fields_ci.items():
            if low in NUMERIC_FIELDS:
                num, nerr = _parse_finite_number(raw_val)
                if nerr is not None:
                    errors.append(f'{prefix}: {name}.{orig_key}: {nerr}')
                    num_error = True
                else:
                    parsed_nums[low] = num  # type: ignore[assignment]
        if num_error:
            continue

        # Integer 32-bit range checks.
        if target_section in INT_SECTIONS:
            for k in ('initialvalue', 'minvalue', 'maxvalue', 'mineu', 'maxeu', 'minraw', 'maxraw'):
                if k in parsed_nums:
                    _check_int32(parsed_nums[k], fields_ci[k][0], f'{prefix} ({name})', errors, warnings)

        # Resolve effective MinValue/MaxValue, MinEU/MaxEU, MinRaw/MaxRaw (merging existing tag values).
        def _resolve_bound(field_key: str, existing_key: str) -> float | None:
            if field_key in parsed_nums:
                return parsed_nums[field_key]
            if existing is not None and existing.get(existing_key) is not None:
                return float(existing[existing_key])
            return None

        # MemoryInt / MemoryReal bounds: MinValue <= MaxValue
        min_val = _resolve_bound('minvalue', 'min_value')
        max_val = _resolve_bound('maxvalue', 'max_value')
        if ('minvalue' in parsed_nums or 'maxvalue' in parsed_nums) and min_val is not None and max_val is not None:
            if min_val > max_val:
                errors.append(f'{prefix}: {name}: MinValue ({min_val:g}) must be <= MaxValue ({max_val:g})')

        # IOInt / IOReal EU bounds: MinEU <= MaxEU
        min_eu = _resolve_bound('mineu', 'min_eu')
        max_eu = _resolve_bound('maxeu', 'max_eu')
        if ('mineu' in parsed_nums or 'maxeu' in parsed_nums) and min_eu is not None and max_eu is not None:
            if min_eu > max_eu:
                errors.append(f'{prefix}: {name}: MinEU ({min_eu:g}) must be <= MaxEU ({max_eu:g})')

        # IOInt / IOReal Raw bounds: MinRaw <= MaxRaw
        min_raw = _resolve_bound('minraw', 'min_raw')
        max_raw = _resolve_bound('maxraw', 'max_raw')
        if ('minraw' in parsed_nums or 'maxraw' in parsed_nums) and min_raw is not None and max_raw is not None:
            if min_raw > max_raw:
                errors.append(f'{prefix}: {name}: MinRaw ({min_raw:g}) must be <= MaxRaw ({max_raw:g})')

        # InitialValue within bounds when specified (or when bounds are narrowed on an existing tag).
        init_val = _resolve_bound('initialvalue', 'initial_value')
        if init_val is not None and ('initialvalue' in parsed_nums or 'minvalue' in parsed_nums or 'maxvalue' in parsed_nums or 'mineu' in parsed_nums or 'maxeu' in parsed_nums):
            lo, hi, lo_name, hi_name = None, None, '', ''
            if target_section in ('MemoryInt', 'MemoryReal') or ('minvalue' in parsed_nums or 'maxvalue' in parsed_nums):
                lo, hi, lo_name, hi_name = min_val, max_val, 'MinValue', 'MaxValue'
            elif target_section in ('IOInt', 'IOReal') or ('mineu' in parsed_nums or 'maxeu' in parsed_nums):
                lo, hi, lo_name, hi_name = min_eu, max_eu, 'MinEU', 'MaxEU'
            if lo is not None and hi is not None and lo <= hi:
                if init_val < lo or init_val > hi:
                    errors.append(
                        f'{prefix}: {name}: InitialValue ({init_val:g}) outside [{lo_name}={lo:g}, {hi_name}={hi:g}]'
                    )
            elif lo is not None and init_val < lo:
                errors.append(f'{prefix}: {name}: InitialValue ({init_val:g}) < {lo_name} ({lo:g})')
            elif hi is not None and init_val > hi:
                errors.append(f'{prefix}: {name}: InitialValue ({init_val:g}) > {hi_name} ({hi:g})')

        # Message MaxLength & InitialMessage checks.
        if target_section in MSG_SECTIONS or 'maxlength' in parsed_nums:
            max_len = _resolve_bound('maxlength', 'max_length')
            if 'maxlength' in parsed_nums:
                ml = parsed_nums['maxlength']
                if not ml.is_integer() or ml < 1 or ml > MAX_MSG_LEN:
                    errors.append(
                        f'{prefix}: {name}: MaxLength ({ml:g}) must be an integer between 1 and {MAX_MSG_LEN}'
                    )
            if 'initialmessage' in fields_ci:
                imsg = str(fields_ci['initialmessage'][1])
                if len(imsg) > MAX_MSG_LEN:
                    errors.append(
                        f'{prefix}: {name}: InitialMessage length ({len(imsg)}) exceeds {MAX_MSG_LEN}'
                    )
                elif max_len is not None and 1 <= max_len <= MAX_MSG_LEN and len(imsg) > int(max_len):
                    warnings.append(
                        f'{prefix}: {name}: InitialMessage length ({len(imsg)}) exceeds MaxLength ({int(max_len)})'
                    )

        # Discrete InitialDisc / AlarmState sanity checks.
        if target_section in DISC_SECTIONS:
            if 'initialdisc' in fields_ci:
                val_s = str(fields_ci['initialdisc'][1]).strip()
                if val_s.lower() not in ('on', 'off', '0', '1'):
                    errors.append(f'{prefix}: {name}: InitialDisc must be On/Off/0/1, got {val_s!r}')
            if 'alarmstate' in fields_ci:
                val_s = str(fields_ci['alarmstate'][1]).strip()
                if val_s.lower() not in ('on', 'off', 'none'):
                    errors.append(f'{prefix}: {name}: AlarmState must be On/Off/None, got {val_s!r}')

    return {
        'valid': len(errors) == 0,
        'errors': errors,
        'warnings': warnings,
        'checked': checked,
        'execution_mode': 'offline',
    }
