"""Clean synthetic tests for the InTouch QuickScript bytecode compiler (qscript.py)."""
from __future__ import annotations

import struct

import pytest

from windowsmaker_mcp import bytecode, qscript, tlv
from windowsmaker_mcp.qscript import (
    CompiledBytecode,
    UnsupportedQuickScriptError,
    can_compile_expression,
    can_compile_script,
    compile_expression,
    compile_script,
)


def _make_tags() -> dict[str, dict]:
    """Synthetic tag database covering every InTouch tag family."""
    rows = [
        {'id': 1, 'name': '$System', 'type': 'AlarmGroup'},
        {'id': 20, 'name': '$OperatorEntered', 'type': 'IOMsg'},
        {'id': 23, 'name': '$AccessLevel', 'type': 'IOInt'},
        {'id': 101, 'name': 'Pump_Run', 'type': 'MemoryDisc'},
        {'id': 102, 'name': 'Valve_Open', 'type': 'IODisc'},
        {'id': 103, 'name': 'Ind_Flag', 'type': 'IndirectDisc'},
        {'id': 201, 'name': 'Batch_Count', 'type': 'MemoryInt'},
        {'id': 202, 'name': 'Status_Word', 'type': 'IOInt'},
        {'id': 203, 'name': 'Conn_Id', 'type': 'MemoryInt'},
        {'id': 204, 'name': 'Err_Code', 'type': 'MemoryInt'},
        {'id': 301, 'name': 'Temp_SP', 'type': 'MemoryReal'},
        {'id': 302, 'name': 'Flow_PV', 'type': 'IOReal'},
        {'id': 303, 'name': 'Ind_Analog', 'type': 'IndirectAnalog'},
        {'id': 401, 'name': 'Status_Msg', 'type': 'MemoryMsg'},
        {'id': 402, 'name': 'Remote_Msg', 'type': 'IOMsg'},
        {'id': 403, 'name': 'Ind_Msg', 'type': 'IndirectMsg'},
        {'id': 404, 'name': 'App_Path', 'type': 'MemoryMsg'},
        {'id': 501, 'name': 'Motor1\\Speed', 'type': 'MemoryInt'},
        {'id': 502, 'name': 'Line-1_Ready', 'type': 'MemoryDisc'},
        {'id': 601, 'name': 'Trend_Hist', 'type': 'HistoryTrend'},
    ]
    return {r['name'].lower(): r for r in rows}


def _assert_roundtrip(compiled: CompiledBytecode) -> None:
    """Verify compiled output parses cleanly via bytecode.inspect_bytecode_tag_refs()."""
    i1 = bytecode.inspect_bytecode_tag_refs(bytecode.RID_BYTECODE_DATA, compiled.stream1, stream_kind='tokenized')
    i2 = bytecode.inspect_bytecode_tag_refs(bytecode.RID_BYTECODE_DATA, compiled.stream2, stream_kind='pcode')
    assert i1['supported'], f'Stream 1 rejected by bytecode parser: {i1}'
    assert i2['supported'], f'Stream 2 rejected by bytecode parser: {i2}'
    assert i1['end_offset'] == len(compiled.stream1)
    assert i2['end_offset'] == len(compiled.stream2)
    assert i1['unique_tag_ids'] == compiled.tag_ids
    assert i2['unique_tag_ids'] == compiled.tag_ids

    recs = compiled.to_tlv_records()
    assert len(recs) == 6
    assert [r.rid for r in recs] == [0x802C, 0x802B, 0x802D, 0x802C, 0x802B, 0x802D]
    assert tlv.decode_u32(recs[0].payload) == len(recs[1].payload)
    assert tlv.decode_u32(recs[3].payload) == len(recs[4].payload)
    assert len(recs[1].payload) % 8 == 0
    assert len(recs[4].payload) % 8 == 0
    assert bytecode.inspect_bytecode_tag_refs(0x802B, recs[1].payload, stream_kind='tokenized')['supported']
    assert bytecode.inspect_bytecode_tag_refs(0x802B, recs[4].payload, stream_kind='pcode')['supported']
    assert bytecode.inspect_bytecode_tag_refs(0x802D, recs[2].payload)['supported']
    assert bytecode.inspect_bytecode_tag_refs(0x802D, recs[5].payload)['supported']

    # Verify raw TLV serialization round-trip.
    blob = tlv.serialize(recs)
    reparsed = tlv.parse(blob, stop_at_sentinel=False, strict=False)
    assert [r.rid for r in reparsed] == [0x802C, 0x802B, 0x802D, 0x802C, 0x802B, 0x802D]


# ------------------------------------------------------------------ literals & expressions


def test_compile_literals():
    tags = _make_tags()

    # Discrete literals 0 and 1 -> 0x0C
    c0 = compile_expression('0', tags)
    assert c0.mode == 'expression'
    assert c0.stream1 == b'\x0C\x00\x08'
    assert c0.stream2 == b'\x0C\x00\x08'
    assert c0.tag_ids == []
    _assert_roundtrip(c0)

    c1 = compile_expression('1', tags)
    assert c1.stream1 == b'\x0C\x01\x08'
    assert c1.stream2 == b'\x0C\x01\x08'
    _assert_roundtrip(c1)

    # Analog expected_type wraps discrete 0 in 0x15 (Disc->Real) and int in 0x12 (Int->Real)
    c0_real = compile_expression('0', tags, expected_type='real')
    assert c0_real.stream1 == b'\x0C\x00\x08'
    assert c0_real.stream2 == b'\x15\x0C\x00\x08'
    _assert_roundtrip(c0_real)

    c_int = compile_expression('64000', tags, expected_type='real')
    assert c_int.stream1 == b'\x0D' + struct.pack('<i', 64000) + b'64000\x00\x08'
    assert c_int.stream2 == b'\x12\x0D' + struct.pack('<i', 64000) + b'\x08'
    _assert_roundtrip(c_int)

    # Real literal -> 0x0E
    c_real = compile_expression('3.25', tags)
    assert c_real.stream1 == b'\x0E' + struct.pack('<f', 3.25) + b'3.25\x00\x08'
    assert c_real.stream2 == b'\x0E' + struct.pack('<f', 3.25) + b'\x08'
    _assert_roundtrip(c_real)

    # String literal with CP1252 accent, Windows backslash, and escaped quote
    c_str = compile_expression(r'"C:\Data\CaféSignal \"OK\""', tags)
    expected_bytes = 'C:\\Data\\CaféSignal "OK"'.encode('cp1252') + b'\x00'
    assert c_str.stream1 == b'\x0F' + expected_bytes + b'\x08'
    assert c_str.stream2 == b'\x0F' + expected_bytes + b'\x08'
    _assert_roundtrip(c_str)


def test_compile_tags_supertags_and_dotfields():
    tags = _make_tags()

    # Case-insensitive tag lookup + SuperTag '\' + hyphenated tag
    c_tag = compile_expression('pump_run', tags)
    assert c_tag.stream1 == struct.pack('<BHB', 0x06, 101, 0x08)
    assert c_tag.stream2 == struct.pack('<BHHB', 0x06, 101, 0, 0x08)
    assert c_tag.tag_ids == [101]
    _assert_roundtrip(c_tag)

    c_super = compile_expression('Motor1\\Speed', tags)
    assert c_super.tag_ids == [501]
    _assert_roundtrip(c_super)

    c_hyph = compile_expression('Line-1_Ready', tags)
    assert c_hyph.tag_ids == [502]
    _assert_roundtrip(c_hyph)

    # All 16 integer bit dotfields .00 .. .15 -> 0x0026 .. 0x0035
    for bit in range(16):
        c_bit = compile_expression(f'Status_Word.{bit:02d}', tags)
        assert c_bit.stream1 == struct.pack('<BHHB', 0x26, 202, 0x0026 + bit, 0x08)
        assert c_bit.stream2 == struct.pack('<BHHB', 0x26, 202, 0x0026 + bit, 0x08)
        assert c_bit.tag_ids == [202]
        _assert_roundtrip(c_bit)

    # .Comment dotfield -> 0x004D
    c_cmt = compile_expression('Pump_Run.Comment', tags)
    assert c_cmt.stream1 == struct.pack('<BHHB', 0x26, 101, 0x004D, 0x08)
    assert c_cmt.stream2 == struct.pack('<BHHB', 0x26, 101, 0x004D, 0x08)
    _assert_roundtrip(c_cmt)


def test_operator_precedence_arithmetic_and_string_concat():
    tags = _make_tags()

    # Arithmetic precedence: Batch_Count + 2 * 3 -> ADD(TAG, MUL(2, 3))
    c1 = compile_expression('Batch_Count + 2 * 3', tags)
    assert c1.stream2 == (
        b'\x01'
        + struct.pack('<BHH', 0x06, 201, 0)
        + b'\x03'
        + struct.pack('<Bi', 0x0D, 2)
        + struct.pack('<Bi', 0x0D, 3)
        + b'\x08'
    )
    _assert_roundtrip(c1)

    # Parentheses override precedence: (Batch_Count + 2) * 3
    c2 = compile_expression('(Batch_Count + 2) * 3', tags)
    assert c2.stream2 == (
        b'\x03\x01'
        + struct.pack('<BHH', 0x06, 201, 0)
        + struct.pack('<Bi', 0x0D, 2)
        + struct.pack('<Bi', 0x0D, 3)
        + b'\x08'
    )
    assert 0x0A in c2.stream1 and 0x0B in c2.stream1
    _assert_roundtrip(c2)

    # Verified division (0x02) and subtraction (0x04) opcodes + analog root cast (0x12)
    c_div = compile_expression('Status_Word / 10', tags, expected_type='real')
    assert c_div.stream2 == (
        b'\x12\x02'
        + struct.pack('<BHH', 0x06, 202, 0)
        + struct.pack('<Bi', 0x0D, 10)
        + b'\x08'
    )
    _assert_roundtrip(c_div)

    c_sub = compile_expression('Batch_Count - Status_Word', tags, expected_type='real')
    assert c_sub.stream2 == (
        b'\x12\x04'
        + struct.pack('<BHH', 0x06, 201, 0)
        + struct.pack('<BHH', 0x06, 202, 0)
        + b'\x08'
    )
    _assert_roundtrip(c_sub)

    # Mixed Int + Real promotes Int via 0x12
    c_mix = compile_expression('Batch_Count + Temp_SP', tags)
    assert c_mix.stream2 == (
        b'\x01\x12'
        + struct.pack('<BHH', 0x06, 201, 0)
        + struct.pack('<BHH', 0x06, 301, 0)
        + b'\x08'
    )
    _assert_roundtrip(c_mix)

    # String concatenation uses 0x01 in S1 and 0x3F in S2
    c_cat = compile_expression('App_Path + "\\file.txt"', tags)
    assert 0x01 in c_cat.stream1
    assert c_cat.stream2 == (
        b'\x3F'
        + struct.pack('<BHH', 0x06, 404, 0)
        + b'\x0F\\file.txt\x00\x08'
    )
    _assert_roundtrip(c_cat)


def test_comparisons_and_logical_precedence():
    tags = _make_tags()

    # Discrete == 1 promotes both sides with 0x16 and cmp_type=2
    c_eq = compile_expression('Pump_Run == 1', tags)
    assert c_eq.stream2 == (
        b'\x1C\x02\x16'
        + struct.pack('<BHH', 0x06, 101, 0)
        + b'\x16\x0C\x01\x08'
    )
    _assert_roundtrip(c_eq)

    # All 6 comparison operators
    for sym, op in [('==', 0x1C), ('<', 0x1D), ('>', 0x1E), ('<>', 0x1F), ('<=', 0x20), ('>=', 0x21)]:
        c = compile_expression(f'$AccessLevel {sym} 5000', tags)
        assert c.stream2[0] == op
        assert c.stream2[1] == 0x02
        _assert_roundtrip(c)

    # Message comparison uses cmp_type=4
    c_msg = compile_expression('$OperatorEntered == "None"', tags)
    assert c_msg.stream2 == (
        b'\x1C\x04'
        + struct.pack('<BHH', 0x06, 20, 0)
        + b'\x0FNone\x00\x08'
    )
    _assert_roundtrip(c_msg)

    # Logical precedence: Pump_Run OR NOT Valve_Open AND Status_Word.00
    # -> OR(Pump_Run, AND(NOT(Valve_Open), Status_Word.00))
    c_log = compile_expression('Pump_Run OR NOT Valve_Open AND Status_Word.00', tags)
    assert c_log.stream2 == (
        b'\x24'
        + struct.pack('<BHH', 0x06, 101, 0)
        + b'\x23\x25'
        + struct.pack('<BHH', 0x06, 102, 0)
        + struct.pack('<BHH', 0x26, 202, 0x0026)
        + b'\x08'
    )
    _assert_roundtrip(c_log)


# ------------------------------------------------------------------ statements


def test_empty_and_comment_only_scripts():
    tags = _make_tags()

    c_empty = compile_script('', tags)
    assert c_empty.mode == 'script'
    assert c_empty.stream1 == b'\x08'
    assert c_empty.stream2 == b'\x08\x5A'
    assert c_empty.tag_ids == []
    _assert_roundtrip(c_empty)

    c_cmt = compile_script('{ header comment }\r\n   { second comment }\r\n', tags)
    assert c_cmt.stream1 == b'\x07{ header comment }\r\n   { second comment }\r\n\x00\x08'
    assert c_cmt.stream2 == b'\x08\x5A'
    _assert_roundtrip(c_cmt)


def test_assignments_across_all_tag_types_and_dotfields():
    tags = _make_tags()
    script = (
        'Pump_Run = 1;\r\n'
        'Valve_Open = Err_Code;\r\n'
        'Ind_Flag = 0;\r\n'
        'Batch_Count = 1;\r\n'
        'Status_Word = 42;\r\n'
        'Temp_SP = 3.5;\r\n'
        'Flow_PV = Batch_Count;\r\n'
        'Ind_Analog = Pump_Run;\r\n'
        'Status_Msg = "Ready";\r\n'
        'Remote_Msg = Status_Msg;\r\n'
        'Ind_Msg = "";\r\n'
        'Status_Word.09 = Pump_Run;\r\n'
        'Pump_Run.Comment = "Active";\r\n'
    )
    c = compile_script(script, tags)
    _assert_roundtrip(c)
    assert c.stream2.endswith(b'\x08\x5A')
    assert c.tag_ids == [101, 102, 103, 201, 202, 204, 301, 302, 303, 401, 402, 403]

    # Verify exact LHS type bytes & RHS casts in key assignments:
    # Valve_Open (IODisc -> 0x01) = Err_Code (MemoryInt) -> 0x11 Int->Disc cast
    assert b'\x05\x06\x01' + struct.pack('<H', 102) + b'\x11' + struct.pack('<BHH', 0x06, 204, 0) in c.stream2
    # Batch_Count (MemoryInt -> 0x02) = 1 (DISC) -> 0x16 Disc->Int cast
    assert b'\x05\x06\x02' + struct.pack('<H', 201) + b'\x16\x0C\x01' in c.stream2
    # Flow_PV (IOReal -> 0x03) = Batch_Count (MemoryInt) -> 0x12 Int->Real cast
    assert b'\x05\x06\x03' + struct.pack('<H', 302) + b'\x12' + struct.pack('<BHH', 0x06, 201, 0) in c.stream2
    # Ind_Analog (IndirectAnalog -> 0x03) = Pump_Run (MemoryDisc) -> 0x15 Disc->Real cast
    assert b'\x05\x06\x03' + struct.pack('<H', 303) + b'\x15' + struct.pack('<BHH', 0x06, 101, 0) in c.stream2
    # Status_Word.09 (dotfield 0x002F -> 0x01) = Pump_Run
    assert b'\x05\x26\x01' + struct.pack('<HH', 202, 0x002F) + struct.pack('<BHH', 0x06, 101, 0) in c.stream2
    # Pump_Run.Comment (dotfield 0x004D -> 0x04) = "Active"
    assert b'\x05\x26\x04' + struct.pack('<HH', 101, 0x004D) + b'\x0FActive\x00' in c.stream2


def test_nested_if_else_and_jump_offsets():
    tags = _make_tags()
    script = (
        'IF Pump_Run == 1 AND Valve_Open == 1 THEN\r\n'
        '    IF Ind_Flag == 1 THEN\r\n'
        '        Ind_Flag = 0;\r\n'
        '    ELSE\r\n'
        '        IF Batch_Count > 10 THEN\r\n'
        '            Ind_Flag = 1;\r\n'
        '        ENDIF;\r\n'
        '    ENDIF;\r\n'
        'ENDIF;'
    )
    c = compile_script(script, tags)
    # bytecode._Stream2PCodeParser strictly validates EVERY else_off and endif_off!
    _assert_roundtrip(c)
    assert c.tag_ids == [101, 102, 103, 201]

    # Simple IF without ELSE: else_off == 0, endif_off == len(then_body)
    simple = compile_script('IF Pump_Run THEN HideSelf; ENDIF;', tags)
    _assert_roundtrip(simple)
    # S2: 18 [06 65 00 00 00] [00 00] [02 00] [2E 08] [08 5A]
    assert simple.stream2 == (
        b'\x18'
        + struct.pack('<BHH', 0x06, 101, 0)
        + struct.pack('<HH', 0, 2)
        + b'\x2E\x08'
        + b'\x08\x5A'
    )


def test_show_hide_hideself_startapp_and_zero_arg_call():
    tags = _make_tags()
    script = (
        'Hide "Overview";\r\n'
        'Show "Café History";\r\n'
        'StartApp App_Path;\r\n'
        'StartApp "C:\\Tools\\app.exe";\r\n'
        'CALL RefreshData( );\r\n'
        'HideSelf;\r\n'
    )
    c = compile_script(script, tags)
    _assert_roundtrip(c)
    assert c.stream2 == (
        b'\x28\x0FOverview\x00'
        + b'\x27\x0F' + 'Café History'.encode('cp1252') + b'\x00'
        + b'\x30' + struct.pack('<BHH', 0x06, 404, 0)
        + b'\x30\x0FC:\\Tools\\app.exe\x00'
        + b'\x54\x0FRefreshData\x00'
        + b'\x2E'
        + b'\x08\x5A'
    )


def test_dim_locals_and_verified_builtin_functions():
    tags = _make_tags()
    script = (
        'DIM ok AS DISCRETE;\r\n'
        'DIM res AS INTEGER;\r\n'
        'DIM ratio AS REAL;\r\n'
        'DIM buf AS MESSAGE;\r\n'
        'App_Path = InfoInTouchAppDir();\r\n'
        'res = InfoFile(App_Path, 4, 1);\r\n'
        'IF (res <> 1) THEN\r\n'
        '    ITXCreateDirectory(App_Path);\r\n'
        'ENDIF;\r\n'
        'res = FileReadMessage("cfg.ini", 0, Status_Msg, 0);\r\n'
        'res = FileReadMessage("cfg.ini", res, buf, 0);\r\n'
        'Err_Code = SQLConnect(Conn_Id, "DSN=Test");\r\n'
        'Status_Msg = SQLErrorMsg(Err_Code);\r\n'
        'SQLDisconnect(Conn_Id);\r\n'
        'ShowAt("Popup_Alarm", 400, 300);\r\n'
        'MessageBox("Done", "Title", 10);\r\n'
        'ok = Logoff();\r\n'
        'ratio = 2.5;\r\n'
    )
    c = compile_script(script, tags)
    _assert_roundtrip(c)
    assert c.tag_ids == [203, 204, 401, 404]

    # Verify nested verified expression functions: StringMid(StringFromTimeLocal(...), 4, 5)
    c_expr = compile_expression('StringMid(StringFromTimeLocal(Batch_Count, 2), 4, 5)', tags)
    _assert_roundtrip(c_expr)
    assert c_expr.tag_ids == [201]


def _expected_extfn_hdr(dll: str, export: str, ret1: int, ret2: int, argc: int) -> bytes:
    dll_b = dll.encode('cp1252') + b'\x00'
    exp_b = export.encode('cp1252') + b'\x00'
    extra = b'\x00' * (4 * argc)
    return (
        bytes([0x40])
        + struct.pack('<H', len(dll_b)) + dll_b
        + struct.pack('<H', len(exp_b)) + exp_b
        + struct.pack('<IBH', 0, 1, len(extra)) + extra
        + struct.pack('<HHH', ret1, ret2, argc)
    )


def test_sql_query_and_stringfromintg_functions():
    """Verify exact Stream 1 + Stream 2 encoding for the 7 InTouch 17.3 verified functions."""
    tags = _make_tags()

    # 1. SQLSetStatement(Conn_Id, "EXEC sp_Test")
    c_set = compile_script('Err_Code = SQLSetStatement(Conn_Id, "EXEC sp_Test");', tags)
    _assert_roundtrip(c_set)
    assert c_set.stream2 == (
        b'\x05\x06\x02' + struct.pack('<H', 204)
        + _expected_extfn_hdr('WWSQL', 'SQLSetStatement', 2, 2, 2)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<BHH', 0x06, 203, 0)
        + struct.pack('<BHH', 0x41, 5, 4) + b'\x0FEXEC sp_Test\x00'
        + b'\x08\x5A'
    )

    # 2. SQLAppendStatement(Conn_Id, ", @n = " + StringFromIntg(Batch_Count, 10))
    c_app = compile_script(
        'Err_Code = SQLAppendStatement(Conn_Id, ", @n = " + StringFromIntg(Batch_Count, 10));',
        tags,
    )
    _assert_roundtrip(c_app)
    assert c_app.stream2 == (
        b'\x05\x06\x02' + struct.pack('<H', 204)
        + _expected_extfn_hdr('WWSQL', 'SQLAppendStatement', 2, 2, 2)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<BHH', 0x06, 203, 0)
        + struct.pack('<BHH', 0x41, 5, 4) + b'\x3F'
        + b'\x0F, @n = \x00'
        + _expected_extfn_hdr('wwscript', 'StringFromIntg', 5, 4, 2)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<BHH', 0x06, 201, 0)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<Bi', 0x0D, 10)
        + b'\x08\x5A'
    )

    # 3. SQLExecute(Conn_Id, "BindList", 0) -> arg[2] literal 0 gets 0x16 DISC->INT cast
    c_exec = compile_script('Err_Code = SQLExecute(Conn_Id, "BindList", 0);', tags)
    _assert_roundtrip(c_exec)
    assert c_exec.stream2 == (
        b'\x05\x06\x02' + struct.pack('<H', 204)
        + _expected_extfn_hdr('WWSQL', 'SQLExecute', 2, 2, 3)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<BHH', 0x06, 203, 0)
        + struct.pack('<BHH', 0x41, 5, 4) + b'\x0FBindList\x00'
        + struct.pack('<BHH', 0x41, 2, 2) + b'\x16\x0C\x00'
        + b'\x08\x5A'
    )

    # 4. SQLFirst, SQLNext, SQLEnd (1-arg INT -> INT)
    for fn_name in ('SQLFirst', 'SQLNext', 'SQLEnd'):
        c_row = compile_script(f'Err_Code = {fn_name}(Conn_Id);', tags)
        _assert_roundtrip(c_row)
        assert c_row.stream2 == (
            b'\x05\x06\x02' + struct.pack('<H', 204)
            + _expected_extfn_hdr('WWSQL', fn_name, 2, 2, 1)
            + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<BHH', 0x06, 203, 0)
            + b'\x08\x5A'
        )

    # 5. StringFromIntg with Discrete tag (0x16 cast) and local DIM AS INTEGER (atype=0x50)
    c_sfi_disc = compile_expression('StringFromIntg(Pump_Run, 10)', tags, expected_type='message')
    _assert_roundtrip(c_sfi_disc)
    assert c_sfi_disc.stream2 == (
        _expected_extfn_hdr('wwscript', 'StringFromIntg', 5, 4, 2)
        + struct.pack('<BHH', 0x41, 2, 2) + b'\x16' + struct.pack('<BHH', 0x06, 101, 0)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<Bi', 0x0D, 10)
        + b'\x08'
    )

    c_sfi_local = compile_script(
        'DIM cmd AS INTEGER;\r\nStatus_Msg = "cmd=" + StringFromIntg(cmd, 10);',
        tags,
    )
    _assert_roundtrip(c_sfi_local)
    assert (
        _expected_extfn_hdr('wwscript', 'StringFromIntg', 5, 4, 2)
        + struct.pack('<BHH', 0x41, 2, 0x50) + struct.pack('<BH', 0x4D, 0)
        + struct.pack('<BHH', 0x41, 2, 2) + struct.pack('<Bi', 0x0D, 10)
    ) in c_sfi_local.stream2


def test_sql_and_string_polling_script():
    """End-to-end synthetic script combining while_showing and action scripts."""
    tags = _make_tags()
    script = (
        '{ Sample SQL query + StringFromIntg polling script }\r\n'
        'DIM cmd AS INTEGER;\r\n'
        'DIM err AS INTEGER;\r\n'
        'DIM sqlfin AS INTEGER;\r\n'
        'IF Batch_Count <> 0 OR Status_Word >= 50 THEN\r\n'
        '  cmd = Batch_Count;\r\n'
        '  IF cmd >= 2 AND cmd <= 11 THEN\r\n'
        '    Err_Code = SQLSetStatement(Conn_Id, "EXEC dbo.sp_Action @cmd = " + StringFromIntg(cmd, 10));\r\n'
        '    Err_Code = SQLAppendStatement(Conn_Id, ", @flag = " + StringFromIntg(Pump_Run, 10) + ", @usr = \'" + $OperatorEntered + "\';");\r\n'
        '    Err_Code = SQLExecute(Conn_Id, "Bind_Action", 0);\r\n'
        '    IF Err_Code == 0 THEN\r\n'
        '      Err_Code = SQLFirst(Conn_Id);\r\n'
        '    ENDIF;\r\n'
        '    IF Err_Code <> 0 THEN\r\n'
        '      Status_Msg = "DB error: " + StringMid(SQLErrorMsg(Err_Code), 1, 100);\r\n'
        '    ENDIF;\r\n'
        '    sqlfin = SQLEnd(Conn_Id);\r\n'
        '  ENDIF;\r\n'
        '  Err_Code = SQLSetStatement(Conn_Id, "EXEC dbo.sp_Rows;");\r\n'
        '  Err_Code = SQLExecute(Conn_Id, "Bind_Rows", 0);\r\n'
        '  err = Err_Code;\r\n'
        '  IF Err_Code == 0 THEN\r\n'
        '    Err_Code = SQLFirst(Conn_Id);\r\n'
        '  ENDIF;\r\n'
        '  IF Err_Code == 0 THEN\r\n'
        '    Remote_Msg = Status_Msg;\r\n'
        '    Err_Code = SQLNext(Conn_Id);\r\n'
        '  ELSE\r\n'
        '    Remote_Msg = "";\r\n'
        '  ENDIF;\r\n'
        '  sqlfin = SQLEnd(Conn_Id);\r\n'
        '  IF err <> 0 THEN\r\n'
        '    Status_Msg = "Code " + StringFromIntg(err, 10) + " failed.";\r\n'
        '  ELSE\r\n'
        '    Show "QueuePopup";\r\n'
        '  ENDIF;\r\n'
        'ENDIF;'
    )
    c = compile_script(script, tags)
    _assert_roundtrip(c)
    assert c.tag_ids == [20, 101, 201, 202, 203, 204, 401, 402]

    # Verify tag ID rewrite works cleanly across all SQL + StringFromIntg calls.
    recs = c.to_tlv_records()
    s1_new, n1 = bytecode.rewrite_bytecode_tag_ids(0x802B, recs[1].payload, {203: 903}, stream_kind='tokenized')
    s2_new, n2 = bytecode.rewrite_bytecode_tag_ids(0x802B, recs[4].payload, {203: 903}, stream_kind='pcode')
    assert n1 == 10 and n2 == 10
    assert 903 in bytecode.inspect_bytecode_tag_refs(0x802B, s1_new, stream_kind='tokenized')['unique_tag_ids']
    assert 903 in bytecode.inspect_bytecode_tag_refs(0x802B, s2_new, stream_kind='pcode')['unique_tag_ids']


def test_strict_discrete_type_guards():
    """InTouch 17.3 rejects non-Discrete values in IF/NOT/AND/OR/discrete link contexts,
    while preserving verified INT->DISC (0x11) coercion in assignments."""
    tags = _make_tags()

    # Non-discrete tags/locals rejected in discrete contexts
    for bad_expr in ('Batch_Count', 'Temp_SP', 'Status_Msg', 'NOT Batch_Count', 'Batch_Count AND Pump_Run', 'Pump_Run OR Batch_Count'):
        with pytest.raises(UnsupportedQuickScriptError, match='requires a Discrete expression'):
            compile_expression(bad_expr, tags, expected_type='discrete')

    for bad_script in (
        'IF Batch_Count THEN Pump_Run = 1; ENDIF;',
        'IF NOT Batch_Count THEN Pump_Run = 1; ENDIF;',
        'DIM n AS INTEGER;\r\nIF n THEN Pump_Run = 1; ENDIF;',
        'IF Batch_Count OR Pump_Run THEN Pump_Run = 1; ENDIF;',
    ):
        with pytest.raises(UnsupportedQuickScriptError, match='requires a Discrete expression'):
            compile_script(bad_script, tags)

    # Explicit comparisons and true Discrete expressions succeed
    for good_expr in ('0', '1', 'Pump_Run', 'Status_Word.00', 'Batch_Count <> 0', 'NOT (Batch_Count <> 0)'):
        _assert_roundtrip(compile_expression(good_expr, tags, expected_type='discrete'))
    _assert_roundtrip(compile_script('IF Batch_Count <> 0 THEN Pump_Run = 1; ENDIF;', tags))

    # Assignments still allow empirically verified 0x11 INT->DISC coercion
    c_assign = compile_script('DIM ok AS DISCRETE;\r\nValve_Open = Err_Code;\r\nok = Logoff();', tags)
    _assert_roundtrip(c_assign)
    assert b'\x05\x06\x01' + struct.pack('<H', 102) + b'\x11' + struct.pack('<BHH', 0x06, 204, 0) in c_assign.stream2
    assert b'\x05\x4D\x4F\x00\x00\x11' in c_assign.stream2


def test_bytecode_tag_id_rewrite_roundtrip():
    """Compiled bytecode must be 100% rewritable via bytecode.rewrite_bytecode_tag_ids()."""
    tags = _make_tags()
    c = compile_script('IF Pump_Run == 1 THEN Status_Word.02 = 1; ENDIF;', tags)
    recs = c.to_tlv_records()
    s1_new, n1 = bytecode.rewrite_bytecode_tag_ids(0x802B, recs[1].payload, {101: 701, 202: 702}, stream_kind='tokenized')
    s2_new, n2 = bytecode.rewrite_bytecode_tag_ids(0x802B, recs[4].payload, {101: 701, 202: 702}, stream_kind='pcode')
    assert n1 == 2 and n2 == 2
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s1_new, stream_kind='tokenized')['unique_tag_ids'] == [701, 702]
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s2_new, stream_kind='pcode')['unique_tag_ids'] == [701, 702]


# ------------------------------------------------------------------ error & safety rejection tests


@pytest.mark.parametrize(
    'source, expected_substr',
    [
        ('', 'cannot be empty'),
        ('{ comment only }', 'cannot be empty'),
        ('UnknownTag == 1', 'Unknown tag'),
        ('$System', 'unsupported tag type'),
        ('Trend_Hist', 'unsupported tag type'),
        ('Pump_Run.Name', 'only valid on'),
        ('Pump_Run.Alarm', 'Unverified or unsupported dotfield'),
        ('Status_Word.16', 'Unverified or unsupported dotfield'),
        ('Pump_Run.00', 'only valid on'),
        ('Abs(Batch_Count)', 'Unverified or unsupported built-in function'),
        ('Round(Temp_SP, 1)', 'Unverified or unsupported built-in function'),
        ('WWControl("App", "Close")', 'Unverified or unsupported built-in function'),
        ('ShowAt("Win", 10)', 'expects 3 argument'),
        ('StringFromIntg(Batch_Count)', 'expects 2 argument'),
        ('StringFromIntg(Status_Msg, 10)', 'Unsupported type coercion'),
        ('SQLSetStatement(Conn_Id)', 'expects 2 argument'),
        ('SQLSetStatement(Conn_Id, Batch_Count)', 'Unsupported type coercion'),
        ('SQLAppendStatement(Conn_Id)', 'expects 2 argument'),
        ('SQLExecute(Conn_Id, "Bind")', 'expects 3 argument'),
        ('SQLFirst()', 'expects 1 argument'),
        ('SQLNext()', 'expects 1 argument'),
        ('SQLEnd()', 'expects 1 argument'),
        ('NOT Batch_Count', 'requires a Discrete expression'),
        ('Batch_Count AND Pump_Run', 'requires a Discrete expression'),
        ('Pump_Run OR Batch_Count', 'requires a Discrete expression'),
        ('Batch_Count MOD 2', 'MOD'),
        ('+Batch_Count', 'Unary'),
        ('-Temp_SP', 'Unary'),
        ('?i:$AccessLevel < 7000', 'SmartSymbol'),
        ('#ThisControl.Value', 'ActiveX'),
        ('"unclosed string', 'Unterminated string'),
        ('{ unclosed comment', 'Unterminated block comment'),
        ('Status_Msg + Batch_Count', 'Cannot concatenate'),
        ('Status_Msg == 1', 'Cannot compare'),
        ('Pump_Run = 1;', 'Unexpected token'),
        ('Status_Msg == "bad \U0001F680"', 'cp1252'),
        ('Pump_Run\x00', 'NUL'),
    ],
)
def test_compile_expression_rejects_unsupported(source: str, expected_substr: str):
    tags = _make_tags()
    with pytest.raises(UnsupportedQuickScriptError, match=expected_substr):
        compile_expression(source, tags)
    ok, reason = can_compile_expression(source, tags)
    assert ok is False
    assert reason is not None and expected_substr.lower() in reason.lower()


@pytest.mark.parametrize(
    'source, expected_substr',
    [
        ('UnknownTag = 1;', 'Unknown tag'),
        ('Pump_Run.Alarm = 1;', 'Unverified or unsupported dotfield'),
        ('Pump_Run = Temp_SP;', 'Unsupported type coercion'),
        ('Batch_Count = "text";', 'Unsupported type coercion'),
        ('Status_Msg = 10;', 'Unsupported type coercion'),
        ('Show 123;', 'Message/string'),
        ('DIM i AS INTEGER;\r\nFOR i = 1 TO 10 STEP 2\r\nNEXT;', 'STEP'),
        ('FOR Batch_Count = 1 TO 10\r\nBatch_Count = 2;', 'Expected NEXT'),
        ('FOR Temp_SP = 1 TO 10\r\nNEXT;', 'must be Integer'),
        ('WHILE Pump_Run == 1\r\nENDWHILE;', 'Unsupported QuickScript statement keyword'),
        ('CALL MyFunc(Batch_Count);', 'with arguments'),
        ('DIM a, b AS INTEGER;', 'Multi-variable DIM'),
        ('DIM x AS INTEGER; DIM x AS INTEGER;', 'Duplicate DIM'),
        ('DIM x AS BOGUS;', 'Unsupported DIM type'),
        ('SQLConnect(123, "DSN=x");', 'By-ref argument'),
        ('SQLConnect(Status_Msg, "DSN=x");', 'By-ref argument'),
        ('IF Pump_Run THEN Batch_Count = 1;', 'Expected ENDIF'),
        ('IF Pump_Run THEN Batch_Count = 1; ENDIF', 'Expected ";"'),
        ('IF Batch_Count THEN Pump_Run = 1; ENDIF;', 'requires a Discrete expression'),
        ('Pump_Run == 1', 'Expected "="'),
        ('PlaySound("alarm.wav", 0);', 'Unverified or unsupported built-in function'),
        ('?i:Tag = 0;', 'SmartSymbol'),
        ('Status_Msg = #ThisControl.ColumnValue(0);', 'ActiveX'),
    ],
)
def test_compile_script_rejects_unsupported(source: str, expected_substr: str):
    tags = _make_tags()
    with pytest.raises(UnsupportedQuickScriptError, match=expected_substr):
        compile_script(source, tags)
    ok, reason = can_compile_script(source, tags)
    assert ok is False
    assert reason is not None and expected_substr.lower() in reason.lower()


def test_can_compile_helpers_success():
    tags = _make_tags()
    assert can_compile_expression('Status_Word.05 AND Pump_Run', tags) == (True, None)
    assert can_compile_expression('Batch_Count / 10', tags, expected_type='real') == (True, None)
    assert can_compile_script('Show "Main"; Pump_Run = 1;', tags) == (True, None)


def test_compile_verified_sql_and_logmessage_builtins():
    """Verify SQLSelect, SQLInsert, SQLUpdate, SQLPrev, SQLNumRows, and LogMessage compile cleanly."""
    tags = _make_tags()
    src = (
        'Batch_Count = SQLSelect(Status_Word, "v_Jobs", "Bind_Jobs", "Step=1", "Orden ASC");\n'
        'Batch_Count = SQLNumRows(Status_Word);\n'
        'Batch_Count = SQLPrev(Status_Word);\n'
        'Batch_Count = SQLInsert(Status_Word, "WO_Mgm", "Bind_MGM");\n'
        'Batch_Count = SQLUpdate(Status_Word, "Weights_BK", "Bind_BK", "");\n'
        'LogMessage("OK: " + StringFromIntg(Batch_Count, 10));'
    )
    assert can_compile_script(src, tags) == (True, None)
    compiled = compile_script(src, tags)
    for export in (b'WWSQL\x00', b'SQLSelect\x00', b'SQLNumRows\x00', b'SQLPrev\x00', b'SQLInsert\x00', b'SQLUpdate\x00', b'DebugScript\x00'):
        assert export in compiled.stream2, f'Missing {export!r} in Stream 2 bytecode'


def test_compile_native_0x35_builtins():
    """Verify 0x35 native builtins (Text, StringToIntg, StringToReal) byte-for-byte against 17.3."""
    tags = _make_tags()

    # Text(Batch_Count, "0#") -> INT coerced to REAL via 0x12
    c_text_int = compile_expression('Text(Batch_Count, "0#")', tags)
    _assert_roundtrip(c_text_int)
    assert c_text_int.stream1 == (
        struct.pack('<BHB', 0x35, 0x0004, 0x0A)
        + struct.pack('<BH', 0x06, 201)
        + b'\x34\x07 \x00\x0F0#\x00\x0B\x08'
    )
    assert c_text_int.stream2 == (
        struct.pack('<BHH', 0x35, 0x0004, 2)
        + b'\x12' + struct.pack('<BHH', 0x06, 201, 0)
        + b'\x0F0#\x00\x08'
    )

    # Text(Temp_SP, "0.00") -> already REAL, no 0x12 cast
    c_text_real = compile_expression('Text(Temp_SP, "0.00")', tags)
    _assert_roundtrip(c_text_real)
    assert c_text_real.stream2 == (
        struct.pack('<BHH', 0x35, 0x0004, 2)
        + struct.pack('<BHH', 0x06, 301, 0)
        + b'\x0F0.00\x00\x08'
    )

    # StringToIntg(Status_Msg) -> 0x35 0x0005, returns INT
    c_s2i = compile_script('Batch_Count = StringToIntg(Status_Msg);', tags)
    _assert_roundtrip(c_s2i)
    assert c_s2i.stream1 == (
        struct.pack('<BH', 0x06, 201)
        + b'\x07 \x00\x05\x07 \x00'
        + struct.pack('<BHB', 0x35, 0x0005, 0x0A)
        + struct.pack('<BH', 0x06, 401)
        + b'\x0B\x09\x08'
    )
    assert c_s2i.stream2 == (
        b'\x05\x06\x02' + struct.pack('<H', 201)
        + struct.pack('<BHH', 0x35, 0x0005, 1)
        + struct.pack('<BHH', 0x06, 401, 0)
        + b'\x08\x5A'
    )

    # StringToReal(Status_Msg) -> 0x35 0x0006, returns REAL
    c_s2r = compile_script('Temp_SP = StringToReal(Status_Msg);', tags)
    _assert_roundtrip(c_s2r)
    assert c_s2r.stream2 == (
        b'\x05\x06\x03' + struct.pack('<H', 301)
        + struct.pack('<BHH', 0x35, 0x0006, 1)
        + struct.pack('<BHH', 0x06, 401, 0)
        + b'\x08\x5A'
    )

    # Arity & type guards
    with pytest.raises(UnsupportedQuickScriptError, match='expects 2 argument'):
        compile_expression('Text(Batch_Count)', tags)
    with pytest.raises(UnsupportedQuickScriptError, match='Unsupported type coercion'):
        compile_expression('StringToIntg(Batch_Count)', tags)


def test_compile_unary_minus_and_real_to_int_cast():
    """Verify unary '-' (S1 0x04, S2 0x10) and REAL->INT cast (0x13) byte-for-byte."""
    tags = _make_tags()

    # -9999 and -5 in comparison
    c_cmp = compile_expression('Err_Code <> -9999 AND Err_Code <> 0 AND Err_Code <> -5', tags)
    _assert_roundtrip(c_cmp)
    assert c_cmp.stream2 == (
        b'\x23\x23'
        + b'\x1F\x02' + struct.pack('<BHH', 0x06, 204, 0) + b'\x10' + struct.pack('<Bi', 0x0D, 9999)
        + b'\x1F\x02' + struct.pack('<BHH', 0x06, 204, 0) + b'\x16\x0C\x00'
        + b'\x1F\x02' + struct.pack('<BHH', 0x06, 204, 0) + b'\x10' + struct.pack('<Bi', 0x0D, 5)
        + b'\x08'
    )

    # -1 promotes discrete 1 via 0x16 before 0x10
    c_neg1 = compile_expression('-1', tags)
    _assert_roundtrip(c_neg1)
    assert c_neg1.stream1 == b'\x04\x0C\x01\x08'
    assert c_neg1.stream2 == b'\x10\x16\x0C\x01\x08'

    # -1000 as real wraps 0x10 in 0x12
    c_neg_real = compile_expression('-1000', tags, expected_type='real')
    _assert_roundtrip(c_neg_real)
    assert c_neg_real.stream2 == b'\x12\x10' + struct.pack('<Bi', 0x0D, 1000) + b'\x08'

    # -Batch_Count
    c_neg_tag = compile_expression('-Batch_Count', tags)
    _assert_roundtrip(c_neg_tag)
    assert c_neg_tag.stream2 == b'\x10' + struct.pack('<BHH', 0x06, 201, 0) + b'\x08'

    # REAL -> INT coercion via 0x13
    c_r2i = compile_script('Batch_Count = Temp_SP / 3.6;', tags)
    _assert_roundtrip(c_r2i)
    assert c_r2i.stream2 == (
        b'\x05\x06\x02' + struct.pack('<H', 201)
        + b'\x13\x02' + struct.pack('<BHH', 0x06, 301, 0) + struct.pack('<Bf', 0x0E, 3.6)
        + b'\x08\x5A'
    )


def test_compile_for_to_next_loops_and_quickfunction_local_base():
    """Verify FOR..TO..NEXT (local & tag counters) and 1-based QuickFunction locals."""
    tags = _make_tags()

    # 1. Local counter (0-based in standalone script)
    src_local = (
        'DIM i AS INTEGER;\r\n'
        'FOR i = 1 TO Batch_Count\r\n'
        '    IF Status_Word <> 0 THEN\r\n'
        '        Status_Word = Status_Word - 1;\r\n'
        '    ENDIF;\r\n'
        'NEXT;'
    )
    c_local = compile_script(src_local, tags)
    _assert_roundtrip(c_local)
    assert b'\x42\x05\x4D\x50\x00\x00\x16\x0C\x01' + struct.pack('<BHH', 0x06, 201, 0) + b'\x00' in c_local.stream2

    # 2. Tag counter
    src_tag = (
        'FOR Batch_Count = 1 TO Status_Word\r\n'
        '    CALL StepTask();\r\n'
        'NEXT;'
    )
    c_tag = compile_script(src_tag, tags)
    _assert_roundtrip(c_tag)
    expected_body = b'\x54\x0FStepTask\x00\x08'
    assert c_tag.stream2 == (
        b'\x42\x05\x06\x02' + struct.pack('<H', 201)
        + b'\x16\x0C\x01'
        + struct.pack('<BHH', 0x06, 202, 0)
        + b'\x00'
        + struct.pack('<H', len(expected_body))
        + expected_body
        + b'\x08\x5A'
    )

    # 3. QuickFunction local_base_index=1
    c_qf = compile_script('DIM x AS INTEGER;\r\nDIM y AS MESSAGE;\r\nx = 1;\r\ny = "ok";', tags, local_base_index=1)
    _assert_roundtrip(c_qf)
    assert struct.pack('<BH', 0x4D, 1) + b'x\x00' in c_qf.stream1
    assert struct.pack('<BH', 0x4D, 2) + b'y\x00' in c_qf.stream1
    assert b'\x05\x4D\x50\x01\x00\x16\x0C\x01' in c_qf.stream2
    assert b'\x05\x4D\x52\x02\x00\x0Fok\x00' in c_qf.stream2


def test_compile_verified_file_string_and_math_builtins():
    """Verify FileDelete, FileWriteMessage, StringFromReal, StringTrim, StringCompare, and Int."""
    tags = _make_tags()
    src = (
        'DIM line AS MESSAGE;\r\n'
        'line = Text(Batch_Count, "0#") + ";" + StringFromReal(Temp_SP, 3, "f") + ";" + StringTrim(Status_Msg, 2);\r\n'
        'Err_Code = FileDelete("C:\\Demo\\tmp.csv");\r\n'
        'FileWriteMessage("C:\\Demo\\tmp.csv", -1, line, 1);\r\n'
        'IF StringCompare(Status_Msg, "OK") == 0 THEN\r\n'
        '    Batch_Count = Int(StringToReal(Remote_Msg) * 100);\r\n'
        'ENDIF;'
    )
    c = compile_script(src, tags)
    _assert_roundtrip(c)
    for marker in (
        b'StringFromReal\x00',
        b'StringTrim\x00',
        b'FileDelete\x00',
        b'FileWriteMessage\x00',
        b'wwscriptex\x00',
        b'StringCompare\x00',
        b'wwint\x00',
    ):
        assert marker in c.stream2, f'Missing {marker!r} in Stream 2 bytecode'
    # Verify double-slot extra_len=16 on StringFromReal and extra_len=8 on Int(wwint)
    assert b'StringFromReal\x00\x00\x00\x00\x00\x01\x10\x00' in c.stream2
    assert b'wwint\x00\x00\x00\x00\x00\x01\x08\x00' in c.stream2
