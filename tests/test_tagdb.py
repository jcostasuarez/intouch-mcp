"""Synthetic unit tests for 100% offline tagname.x parsing, CSV export, and patch validation."""
from __future__ import annotations

from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import engineering, tagdb


# ---------------------------------------------------------------------------
# Synthetic tagname.x binary builder (clean test data only)
# ---------------------------------------------------------------------------

def _put_cstr(buf: bytearray, offset: int, max_len: int, text: str) -> None:
    encoded = text.encode('cp1252')[: max_len - 1]
    buf[offset : offset + len(encoded)] = encoded
    buf[offset + len(encoded)] = 0


def _make_header(
    slot_count: int,
    *,
    magic: int = tagdb.TAGNAME_X_MAGIC,
    version: int = 8,
    free_list_head: int = 0,
    xdb_signature: bool = True,
) -> bytes:
    hdr = bytearray(tagdb.HEADER_SIZE)
    struct.pack_into('<II', hdr, 0, magic, version)
    struct.pack_into('<HH', hdr, 12, slot_count, free_list_head)
    if xdb_signature:
        hdr[tagdb.XDB_SIGNATURE_OFFSET : tagdb.XDB_SIGNATURE_OFFSET + 4] = tagdb.XDB_SIGNATURE
    else:
        struct.pack_into('<I', hdr, tagdb.XDB_SIGNATURE_OFFSET, 1)
    return bytes(hdr)


def _make_slot(
    name: str,
    type_byte: int,
    *,
    comment: str = '',
    scope_byte: int = 0x00,
    group_id: int = 1,
    flags: int = 0,
    deleted: bool = False,
    free_next: int = 0,
    # Discrete fields
    initial_disc: int = 0,
    alarm_state_byte: int = 0x7A,
    on_msg: str = '',
    off_msg: str = '',
    alarm_pri: int = 1,
    # Analog fields
    eng_units: str = '',
    initial_value: int | float = 0,
    min_val: int | float = 0,
    max_val: int | float = 100,
    min_raw: int | float = 0,
    max_raw: int | float = 100,
    # Message fields
    max_length: int = 131,
    initial_message: str = '',
    # IO fields
    access_id: int = 3,
    item_name: str = '',
) -> bytes:
    slot = bytearray(tagdb.SLOT_SIZE)
    _put_cstr(slot, 0, 33, name)
    if deleted:
        # InTouch deletes a tag by zeroing byte 0 of name and chaining u16@90.
        slot[0] = 0
        struct.pack_into('<H', slot, 90, free_next)
    _put_cstr(slot, 33, 51, comment)
    slot[84] = type_byte
    slot[86] = scope_byte
    struct.pack_into('<H', slot, 88, group_id)
    struct.pack_into('<I', slot, 328, flags)

    tag_type = tagdb.TAG_TYPE_MAP.get(type_byte, '')
    if tag_type in tagdb.DISC_SECTIONS:
        slot[104] = initial_disc
        slot[105] = alarm_state_byte
        _put_cstr(slot, 106, 16, on_msg)
        _put_cstr(slot, 122, 16, off_msg)
        struct.pack_into('<H', slot, 138, alarm_pri)
        if tag_type == 'IODisc':
            struct.pack_into('<I', slot, 140, access_id)
            _put_cstr(slot, 144, 80, item_name)
    elif tag_type in tagdb.INT_SECTIONS:
        _put_cstr(slot, 130, 34, eng_units)
        struct.pack_into('<iii', slot, 164, int(initial_value), int(min_val), int(max_val))
        if tag_type == 'IOInt':
            struct.pack_into('<I', slot, 200, access_id)
            _put_cstr(slot, 204, 80, item_name)
            struct.pack_into('<ii', slot, 288, int(min_raw), int(max_raw))
    elif tag_type in tagdb.REAL_SECTIONS:
        _put_cstr(slot, 130, 34, eng_units)
        struct.pack_into('<fff', slot, 164, float(initial_value), float(min_val), float(max_val))
        if tag_type == 'IOReal':
            struct.pack_into('<I', slot, 200, access_id)
            _put_cstr(slot, 204, 80, item_name)
            struct.pack_into('<ff', slot, 288, float(min_raw), float(max_raw))
    elif tag_type in tagdb.MSG_SECTIONS:
        slot[104] = max_length
        _put_cstr(slot, 105, 132, initial_message)
        if tag_type == 'IOMsg':
            struct.pack_into('<I', slot, 240, access_id)
            _put_cstr(slot, 244, 80, item_name)
    return bytes(slot)


def _write_tagname_x(path: Path, slots: list[bytes], *, xdb_signature: bool = True, free_list_head: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _make_header(len(slots), xdb_signature=xdb_signature, free_list_head=free_list_head) + b''.join(slots)
    path.write_bytes(data)
    return path


def _build_full_sample(tmp_path: Path, *, xdb_signature: bool = True) -> Path:
    """Build a synthetic project with all canonical tag types, system tags, deleted/empty slots, and CP1252."""
    slots = [
        # id=1 (slot 0): $System AlarmGroup
        _make_slot('$System', 0xD9, comment='System', scope_byte=0xFF, group_id=0),
        # id=2 (slot 1): $Hour system IOInt (ReadOnly)
        _make_slot('$Hour', 0xCB, comment='Hour', scope_byte=0xFF, group_id=0),
        # id=3 (slot 2): custom user AlarmGroup
        _make_slot('AlarmasPlanta', 0xD9, comment='Grupo de alarmas', group_id=1),
        # id=4 (slot 3): deleted slot (non-zero residual bytes)
        _make_slot('OldDeletedTag', 0xD3, comment='Previously deleted', deleted=True, free_next=0),
        # id=5 (slot 4): all-zero empty slot
        bytes(tagdb.SLOT_SIZE),
        # id=6 (slot 5): IODisc ReadOnly=Yes
        _make_slot(
            'Alarma_Nivel_Bajo', 0xC9, comment='Sensor nivel mínimo en tolva',
            scope_byte=0x02, group_id=3, flags=tagdb.FLAG_LOGGED,
            initial_disc=0, alarm_state_byte=0x78, on_msg='ACTIVA', off_msg='NORMAL',
            alarm_pri=5, item_name='401001:1',
        ),
        # id=7 (slot 6): IODisc ReadOnly=No
        _make_slot(
            'Cmd_Bomba_1', 0xCA, comment='Comando marcha bomba',
            scope_byte=0x02, group_id=1, initial_disc=1, alarm_state_byte=0x7A,
            on_msg='ON', off_msg='OFF', item_name='401002:0',
        ),
        # id=8 (slot 7): IOInt ReadOnly=Yes
        _make_slot(
            'PLC_Estado', 0xCB, comment='Palabra de estado',
            scope_byte=0x02, group_id=1, eng_units='cnt',
            initial_value=0, min_val=0, max_val=65535, min_raw=0, max_raw=65535,
            item_name='402001',
        ),
        # id=9 (slot 8): IOInt ReadOnly=No
        _make_slot(
            'SP_Velocidad', 0xCC, comment='Consigna velocidad (RPM)',
            scope_byte=0x02, group_id=1, flags=tagdb.FLAG_LOGGED | tagdb.FLAG_RETENTIVE,
            eng_units='RPM', initial_value=500, min_val=-32768, max_val=32767,
            min_raw=-32768, max_raw=32767, item_name='402010',
        ),
        # id=10 (slot 9): IOReal ReadOnly=Yes
        _make_slot(
            'Presion_Linea', 0xCD, comment='Presión en cañería',
            scope_byte=0x02, group_id=1, eng_units='bar',
            initial_value=1.5, min_val=0.0, max_val=25.0, min_raw=0.0, max_raw=10000.0,
            item_name='403001 F',
        ),
        # id=11 (slot 10): IOReal ReadOnly=No
        _make_slot(
            'SP_Temperatura', 0xCE, comment='Temperatura objetivo °C',
            scope_byte=0x02, group_id=1, eng_units='C',
            initial_value=45.5, min_val=-10.0, max_val=200.0, min_raw=0.0, max_raw=200.0,
            item_name='403005 F',
        ),
        # id=12 (slot 11): IOMsg ReadOnly=Yes
        _make_slot(
            'PLC_BatchID', 0xCF, comment='Lote actual en PLC',
            scope_byte=0x02, group_id=1, max_length=32, initial_message='INIT',
            item_name='404001-404016 M',
        ),
        # id=13 (slot 12): IOMsg ReadOnly=No
        _make_slot(
            'PLC_Receta', 0xD0, comment='Nombre receta',
            scope_byte=0x02, group_id=1, max_length=64, initial_message='STD\\',
            item_name='404020-404030 M',
        ),
        # id=14 (slot 13): MemoryDisc
        _make_slot(
            'Modo_Automático', 0xD1, comment='Selección automático/manual',
            group_id=1, flags=tagdb.FLAG_EVENT_LOGGED,
            initial_disc=0, alarm_state_byte=0x79, on_msg='Automático', off_msg='Manual',
            alarm_pri=2,
        ),
        # id=15 (slot 14): MemoryInt
        _make_slot(
            'Contador_Piezas', 0xD3, comment='Piezas producidas',
            group_id=1, eng_units='u', initial_value=10, min_val=0, max_val=1000,
        ),
        # id=16 (slot 15): MemoryReal with Spanish CP1252 ñ
        _make_slot(
            'Tamaño_Lote', 0xD5, comment='Tamaño estándar en ñandú',
            group_id=1, eng_units='kg', initial_value=12.5, min_val=0.0, max_val=500.0,
        ),
        # id=17 (slot 16): MemoryMsg
        _make_slot(
            'Operador_Turno', 0xD7, comment='Operador asignado\\',
            group_id=1, flags=tagdb.FLAG_RETENTIVE, max_length=40, initial_message='Sin asignar',
        ),
        # id=18 (slot 17): GroupVar
        _make_slot('Grupo_Var1', 0xDA, comment='Variable de grupo', group_id=1),
        # id=19 (slot 18): HistoryTrend
        _make_slot('Tendencia_1', 0xDE, comment='Tendencia histórica', group_id=1),
        # id=20 (slot 19): TagID
        _make_slot('Ref_TagID', 0xDF, comment='Referencia TagID', group_id=1),
        # id=21 (slot 20): IndirectDisc
        _make_slot('Ind_Disc_1', 0xE0, comment='Indirecto discreto', group_id=1),
        # id=22 (slot 21): IndirectAnalog
        _make_slot('Ind_Ana_1', 0xE1, comment='Indirecto analógico', group_id=1),
        # id=23 (slot 22): IndirectMsg
        _make_slot('Ind_Msg_1', 0xE2, comment='Indirecto mensaje', group_id=1),
        # id=24 (slot 23): SuperTag
        _make_slot('Motor1', 0xE3, comment='SuperTag motor', group_id=1),
    ]
    _write_tagname_x(tmp_path / 'tagname.x', slots, xdb_signature=xdb_signature, free_list_head=4)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Binary header & slot reader tests
# ---------------------------------------------------------------------------

def test_read_tagname_x_2017_and_2012_headers(tmp_path):
    app_2017 = _build_full_sample(tmp_path / 'app2017', xdb_signature=True)
    app_2012 = _build_full_sample(tmp_path / 'app2012', xdb_signature=False)

    res17 = tagdb.read_tagname_x(app_2017 / 'tagname.x')
    res12 = tagdb.read_tagname_x(app_2012)  # directory path also accepted

    assert res17['source'] == 'tagname.x'
    assert res17['header']['magic'] == 0xABCD1234
    assert res17['header']['format_version'] == 8
    assert res17['header']['has_xdb_signature'] is True
    assert res17['header']['free_list_head'] == 4

    assert res12['header']['has_xdb_signature'] is False
    assert res12['count'] == res17['count'] == 22
    assert res12['slot_count'] == 24
    assert res12['user_count'] == 20
    assert res12['system_count'] == 2
    assert res12['deleted_count'] == 1
    assert res12['empty_count'] == 1


@pytest.mark.parametrize('payload,match', [
    (b'short', 'file too small'),
    (b'\x00' * 512, 'Invalid tagname.x magic'),
    (_make_header(1) + b'\x00' * 100, 'not a multiple of 512'),
])
def test_read_tagname_x_corrupt_files_raise(tmp_path, payload, match):
    bad = tmp_path / 'tagname.x'
    bad.write_bytes(payload)
    with pytest.raises(ValueError, match=match):
        tagdb.read_tagname_x(bad)


def test_read_tagname_x_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        tagdb.read_tagname_x(tmp_path / 'missing.x')
    with pytest.raises(FileNotFoundError):
        tagdb.read_tagname_x(tmp_path)


def test_read_tagname_x_all_types_ids_cp1252_and_fields(tmp_path):
    app = _build_full_sample(tmp_path)
    res = tagdb.read_tagname_x(app / 'tagname.x')

    # Deleted & empty slots skipped, IDs are strictly 1-based (slot_index + 1).
    assert 'olddeletedtag' not in res['by_name']
    assert 4 not in res['by_id']
    assert 5 not in res['by_id']

    sys_tag = res['by_id'][1]
    assert sys_tag['name'] == '$System'
    assert sys_tag['slot_index'] == 0
    assert sys_tag['is_system'] is True
    assert sys_tag['type'] == 'AlarmGroup'

    hour_tag = res['by_name']['$hour']
    assert hour_tag['id'] == 2
    assert hour_tag['is_system'] is True
    assert hour_tag['type'] == 'IOInt'
    assert hour_tag['read_only'] is True

    # IODisc ReadOnly=Yes with custom AlarmGroup resolved from group_id=3
    iod = res['by_name']['alarma_nivel_bajo']
    assert iod['id'] == 6 and iod['slot_index'] == 5
    assert iod['type'] == 'IODisc'
    assert iod['read_only'] is True
    assert iod['group'] == 'AlarmasPlanta'
    assert iod['comment'] == 'Sensor nivel mínimo en tolva'
    assert iod['logged'] is True and iod['retentive'] is False
    assert iod['initial_disc'] == 'Off'
    assert iod['alarm_state'] == 'On'
    assert iod['on_msg'] == 'ACTIVA' and iod['off_msg'] == 'NORMAL'
    assert iod['alarm_pri'] == 5
    assert iod['item_name'] == '401001:1'

    # IODisc ReadOnly=No
    assert res['by_name']['cmd_bomba_1']['read_only'] is False
    assert res['by_name']['cmd_bomba_1']['initial_disc'] == 'On'

    # IOInt
    ioi = res['by_name']['sp_velocidad']
    assert ioi['type'] == 'IOInt' and ioi['read_only'] is False
    assert ioi['logged'] is True and ioi['retentive'] is True
    assert ioi['eng_units'] == 'RPM'
    assert ioi['initial_value'] == 500
    assert ioi['min_eu'] == -32768 and ioi['max_eu'] == 32767
    assert ioi['min_raw'] == -32768 and ioi['max_raw'] == 32767
    assert ioi['item_name'] == '402010'

    # IOReal ReadOnly=Yes & No
    assert res['by_name']['presion_linea']['read_only'] is True
    assert res['by_name']['sp_temperatura']['read_only'] is False
    assert res['by_name']['sp_temperatura']['initial_value'] == pytest.approx(45.5)
    assert res['by_name']['sp_temperatura']['min_eu'] == pytest.approx(-10.0)
    assert res['by_name']['sp_temperatura']['max_eu'] == pytest.approx(200.0)

    # Spanish CP1252 tagname & comment on MemoryReal
    mreal = res['by_name']['tamaño_lote']
    assert mreal['name'] == 'Tamaño_Lote'
    assert mreal['comment'] == 'Tamaño estándar en ñandú'
    assert mreal['min_value'] == pytest.approx(0.0)
    assert mreal['max_value'] == pytest.approx(500.0)

    # MemoryDisc with AlarmState='Off' (0x79) & Spanish OnMsg
    mdisc = res['by_name']['modo_automático']
    assert mdisc['event_logged'] is True
    assert mdisc['alarm_state'] == 'Off'
    assert mdisc['on_msg'] == 'Automático'

    # MemoryMsg & IOMsg
    mmsg = res['by_name']['operador_turno']
    assert mmsg['max_length'] == 40
    assert mmsg['initial_message'] == 'Sin asignar'
    assert mmsg['retentive'] is True
    assert res['by_name']['plc_batchid']['read_only'] is True
    assert res['by_name']['plc_receta']['read_only'] is False
    assert res['by_name']['plc_receta']['item_name'] == '404020-404030 M'

    # Other canonical sections
    expected_types = {
        'AlarmGroup': 2, 'IODisc': 2, 'IOInt': 3, 'IOReal': 2, 'IOMsg': 2,
        'MemoryDisc': 1, 'MemoryInt': 1, 'MemoryReal': 1, 'MemoryMsg': 1,
        'GroupVar': 1, 'HistoryTrend': 1, 'TagID': 1,
        'IndirectDisc': 1, 'IndirectAnalog': 1, 'IndirectMsg': 1, 'SuperTag': 1,
    }
    assert res['type_counts'] == expected_types


def test_read_tagname_x_unknown_type_byte_and_nan_float(tmp_path):
    slot_unk = _make_slot('MysteryTag', 0xFE, comment='Unknown type')
    slot_nan = bytearray(_make_slot('NanReal', 0xD5, comment='Corrupt float'))
    struct.pack_into('<f', slot_nan, 164, float('nan'))
    p = _write_tagname_x(tmp_path / 'tagname.x', [slot_unk, bytes(slot_nan)])

    res = tagdb.read_tagname_x(p)
    assert res['by_name']['mysterytag']['type'] == 'Unknown_0xFE'
    assert res['by_name']['nanreal']['initial_value'] is None


# ---------------------------------------------------------------------------
# 2. Offline DBDump-compatible CSV exporter tests
# ---------------------------------------------------------------------------

def test_export_tagname_x_to_csv_roundtrip_with_parse_dump(tmp_path, no_windowmaker):
    app = _build_full_sample(tmp_path / 'app')
    out_csv = tmp_path / 'exports' / 'offline_dump.csv'

    summary = tagdb.export_tagname_x_to_csv(app, out_csv, include_system=False)
    assert summary['source'] == 'tagname.x'
    assert summary['csv_path'] == str(out_csv)
    assert summary['count'] == 20  # 22 active minus 2 system tags
    assert summary['include_system'] is False
    assert not list(out_csv.parent.glob('*.tmp'))  # atomic write left no temp files

    # Parse back with engineering.parse_dump() — must succeed with ZERO errors!
    parsed = engineering.parse_dump(out_csv)
    total_records = sum(len(s['records']) for s in parsed.values())
    assert total_records == 20

    # Verify Spanish CP1252, trailing backslash safety, and numeric/IO columns survived!
    mreal_rec = next(r for r in parsed['MemoryReal']['records'] if r['Name'] == 'Tamaño_Lote')
    assert mreal_rec['Comment'] == 'Tamaño estándar en ñandú'
    assert mreal_rec['MaxValue'] == '500'

    mmsg_rec = next(r for r in parsed['MemoryMsg']['records'] if r['Name'] == 'Operador_Turno')
    assert mmsg_rec['Comment'] == 'Operador asignado\\'
    assert mmsg_rec['MaxLength'] == '40'

    iomsg_rec = next(r for r in parsed['IOMsg']['records'] if r['Name'] == 'PLC_Receta')
    assert iomsg_rec['InitialMessage'] == 'STD\\'
    assert iomsg_rec['ReadOnly'] == 'No'

    iodisc_rec = next(r for r in parsed['IODisc']['records'] if r['Name'] == 'Alarma_Nivel_Bajo')
    assert iodisc_rec['Group'] == 'AlarmasPlanta'
    assert iodisc_rec['ReadOnly'] == 'Yes'
    assert iodisc_rec['ItemName'] == '401001:1'

    # System tags excluded when include_system=False
    all_names = {r['Name'] for sec in parsed.values() for r in sec['records']}
    assert '$System' not in all_names
    assert '$Hour' not in all_names

    # engineering.make_patch works directly against the offline-exported CSV (including analog alarms & %/CP1252 names)!
    patch_bytes, review = engineering.make_patch(parsed, [
        {'section': 'MemoryInt', 'name': 'Contador_Piezas', 'fields': {
            'MaxValue': '2000', 'HiAlarmState': 'On', 'HiAlarmValue': '1500', 'HiAlarmPri': '500',
        }},
        {'section': 'MemoryReal', 'name': 'Batch%Conc', 'fields': {'Comment': 'Concentración'}},
    ])
    assert b':MemoryInt,MaxValue,HiAlarmState,HiAlarmValue,HiAlarmPri' in patch_bytes
    assert b'Batch%Conc' in patch_bytes
    assert review[0]['action'] == 'update'
    assert review[1]['action'] == 'create'


def test_export_tagname_x_to_csv_include_system_and_empty_db(tmp_path):
    app = _build_full_sample(tmp_path / 'app')
    out_all = tmp_path / 'all.csv'
    summary_all = tagdb.export_tagname_x_to_csv(app, out_all, include_system=True)
    assert summary_all['count'] == 22
    parsed_all = engineering.parse_dump(out_all)
    all_names = {r['Name'] for sec in parsed_all.values() for r in sec['records']}
    assert '$System' in all_names and '$Hour' in all_names

    # Database with only system tags + deleted slot still exports valid parseable CSV.
    empty_app = tmp_path / 'empty_app'
    empty_app.mkdir()
    _write_tagname_x(empty_app / 'tagname.x', [
        _make_slot('$System', 0xD9, scope_byte=0xFF, group_id=0),
        _make_slot('Gone', 0xD3, deleted=True),
    ])
    out_empty = tmp_path / 'empty.csv'
    summary_empty = tagdb.export_tagname_x_to_csv(empty_app, out_empty, include_system=False)
    assert summary_empty['count'] == 0
    parsed_empty = engineering.parse_dump(out_empty)
    assert 'MemoryDisc' in parsed_empty and parsed_empty['MemoryDisc']['records'] == []


# ---------------------------------------------------------------------------
# 3. Offline tag patch validator tests
# ---------------------------------------------------------------------------

def test_validate_patch_offline_valid_changes(tmp_path, no_windowmaker):
    app = _build_full_sample(tmp_path)
    res = tagdb.validate_patch_offline(app, [
        # DBDump-style create (omitted action)
        {
            'section': 'MemoryInt',
            'name': 'Nuevo_Tag_1',
            'fields': {'MinValue': '0', 'MaxValue': '500', 'InitialValue': '25', 'Comment': 'OK'},
        },
        # Explicit create with Spanish CP1252 and SuperTag member separator
        {
            'action': 'create',
            'section': 'IOReal',
            'name': 'Cañería\\Presión%',
            'fields': {'MinEU': '0', 'MaxEU': '10.5', 'MinRaw': '0', 'MaxRaw': '4095', 'InitialValue': '2.5'},
        },
        # Explicit modify existing tag (case-insensitive match)
        {
            'action': 'modify',
            'name': 'contador_piezas',
            'fields': {'MaxValue': '5000', 'InitialValue': '100'},
        },
        # Explicit delete existing tag (produces cross-ref warning, still valid)
        {
            'action': 'delete',
            'name': 'Grupo_Var1',
        },
    ])
    assert res['valid'] is True
    assert res['errors'] == []
    assert res['checked'] == 4
    assert res['execution_mode'] == 'offline'
    assert any('deleting tag' in w.lower() for w in res['warnings'])


def test_validate_patch_offline_rejects_name_system_duplicate_and_type_errors(tmp_path, no_windowmaker):
    app = _build_full_sample(tmp_path)
    res = tagdb.validate_patch_offline(app, [
        # Name > 32 chars
        {'section': 'MemoryInt', 'name': 'A' * 33, 'fields': {}},
        # Name starts with digit
        {'section': 'MemoryInt', 'name': '9InvalidStart', 'fields': {}},
        # Name with space / operator
        {'section': 'MemoryInt', 'name': 'Bad Tag+1', 'fields': {}},
        # System '$' tag overwrite
        {'section': 'IOInt', 'name': '$Hour', 'fields': {'Comment': 'hacked'}},
        # New '$' tag creation blocked
        {'action': 'create', 'section': 'MemoryDisc', 'name': '$CustomSys', 'fields': {}},
        # Type change on existing tag
        {'section': 'MemoryReal', 'name': 'Contador_Piezas', 'fields': {'MaxValue': '100'}},
        # Duplicate change (case-insensitive)
        {'section': 'MemoryInt', 'name': 'DupTag', 'fields': {}},
        {'section': 'MemoryInt', 'name': 'duptag', 'fields': {}},
        # Create already-existing tag
        {'action': 'create', 'section': 'MemoryInt', 'name': 'Contador_Piezas', 'fields': {}},
        # Modify non-existent tag
        {'action': 'modify', 'section': 'MemoryInt', 'name': 'DoesNotExist', 'fields': {'Comment': 'x'}},
        # Delete non-existent tag
        {'action': 'delete', 'name': 'AlsoMissing'},
    ])
    assert res['valid'] is False
    assert res['checked'] == 11
    assert res['execution_mode'] == 'offline'
    joined = '\n'.join(res['errors'])
    assert 'exceeds maximum length' in joined
    assert 'must start with a letter' in joined
    assert 'disallowed whitespace' in joined
    assert "system tag '$Hour'" in joined
    assert "system tag '$CustomSys'" in joined
    assert 'cannot change tag type' in joined
    assert 'duplicate change' in joined
    assert 'already exists' in joined
    assert 'does not exist' in joined


def test_validate_patch_offline_numeric_ranges_and_existing_bound_merge(tmp_path):
    app = _build_full_sample(tmp_path)
    # Contador_Piezas in tagname.x has initial_value=10, min_value=0, max_value=1000.
    res = tagdb.validate_patch_offline(app, [
        # MinValue > MaxValue
        {'section': 'MemoryInt', 'name': 'BadMemRange', 'fields': {'MinValue': '100', 'MaxValue': '10'}},
        # MinEU > MaxEU
        {'section': 'IOReal', 'name': 'BadEURange', 'fields': {'MinEU': '50.0', 'MaxEU': '5.0'}},
        # MinRaw > MaxRaw
        {'section': 'IOInt', 'name': 'BadRawRange', 'fields': {'MinRaw': '4000', 'MaxRaw': '100'}},
        # InitialValue outside [MinValue, MaxValue]
        {
            'section': 'MemoryReal',
            'name': 'BadInit',
            'fields': {'MinValue': '0', 'MaxValue': '100', 'InitialValue': '150'},
        },
        # Partial modify on existing Contador_Piezas: raising MinValue to 50 puts existing InitialValue (10) out of range!
        {
            'action': 'modify',
            'name': 'Contador_Piezas',
            'fields': {'MinValue': '50'},
        },
        # Partial modify on existing Contador_Piezas: setting MaxValue to -5 violates MinValue (0) <= MaxValue (-5)!
        {
            'action': 'modify',
            'name': 'SP_Velocidad',
            'fields': {'MinEU': '40000'},  # > existing MaxEU (32767)
        },
        # Non-finite / invalid numeric string
        {'section': 'MemoryReal', 'name': 'BadNum', 'fields': {'MaxValue': 'not_a_number'}},
        # Out of int32 range
        {'section': 'MemoryInt', 'name': 'HugeInt', 'fields': {'MaxValue': '9999999999'}},
        # Message MaxLength > 131
        {'section': 'MemoryMsg', 'name': 'TooLongMsg', 'fields': {'MaxLength': '200'}},
        # Bad InitialDisc
        {'section': 'MemoryDisc', 'name': 'BadDisc', 'fields': {'InitialDisc': 'Maybe'}},
    ])
    assert res['valid'] is False
    assert len(res['errors']) >= 10
    joined = '\n'.join(res['errors'])
    assert 'MinValue (100) must be <= MaxValue (10)' in joined
    assert 'MinEU (50) must be <= MaxEU (5)' in joined
    assert 'MinRaw (4000) must be <= MaxRaw (100)' in joined
    assert 'InitialValue (150) outside [MinValue=0, MaxValue=100]' in joined
    assert 'InitialValue (10) outside [MinValue=50, MaxValue=1000]' in joined
    assert 'MinEU (40000) must be <= MaxEU (32767)' in joined
    assert 'Invalid numeric value' in joined
    assert '32-bit integer range' in joined
    assert 'MaxLength (200) must be an integer between 1 and 131' in joined
    assert 'InitialDisc must be On/Off/0/1' in joined


def test_validate_patch_offline_warnings_and_legacy_comment_only_edit(tmp_path):
    # Create a tag with legacy out-of-order bounds; Comment-only modify must NOT fail!
    slots = [
        _make_slot('$System', 0xD9, scope_byte=0xFF, group_id=0),
        _make_slot('LegacyInt', 0xD3, initial_value=500, min_val=100, max_val=50),
    ]
    _write_tagname_x(tmp_path / 'tagname.x', slots)

    res_empty = tagdb.validate_patch_offline(tmp_path, [])
    assert res_empty['valid'] is True
    assert res_empty['checked'] == 0
    assert res_empty['warnings']

    res = tagdb.validate_patch_offline(tmp_path, [
        {
            'action': 'modify',
            'name': 'LegacyInt',
            'fields': {'Comment': 'A' * 60},  # > 50 chars -> warning, not error
        },
        {
            'section': 'MemoryMsg',
            'name': 'ShortMsg',
            'fields': {'MaxLength': '5', 'InitialMessage': 'LongerThan5'},
        },
        {
            'section': 'MemoryInt',
            'name': 'FloatOnInt',
            'fields': {'MinValue': '0', 'MaxValue': '100', 'InitialValue': '12.5'},
        },
    ])
    assert res['valid'] is True
    assert res['errors'] == []
    w_joined = '\n'.join(res['warnings'])
    assert 'stores max 50' in w_joined
    assert 'exceeds MaxLength (5)' in w_joined
    assert 'not an integer' in w_joined


def test_tagdb_does_not_import_engineering_and_owns_schema_constants():
    import ast
    import inspect
    import subprocess
    import sys

    # 1. Static AST check: tagdb.py must have zero imports referencing engineering.
    tree = ast.parse(inspect.getsource(tagdb))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert 'engineering' not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert 'engineering' not in (node.module or '')
            for alias in node.names:
                assert alias.name != 'engineering'

    # 2. Schema constants match engineering.py identically; dead constant pruned.
    assert tagdb.SECTIONS == engineering.SECTIONS
    assert tagdb.NUMERIC_FIELDS == engineering.NUMERIC_FIELDS
    assert not hasattr(tagdb, 'ANALOG_SECTIONS')
    assert not hasattr(tagdb, '_atomic_write_bytes')

    # 3. Runtime check in a fresh interpreter: importing tagdb does NOT load engineering.
    import os

    src_root = str(Path(tagdb.__file__).resolve().parents[1])
    proc = subprocess.run(
        [
            sys.executable,
            '-c',
            (
                'import sys; '
                'import windowsmaker_mcp.tagdb; '
                'assert "windowsmaker_mcp.engineering" not in sys.modules'
            ),
        ],
        env={**os.environ, 'PYTHONPATH': src_root},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
