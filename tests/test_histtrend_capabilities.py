"""Tests for HistoryTrend QuickScript compilation, HT* tag rebinding, and dotfield validation."""
from __future__ import annotations

import pytest

from windowsmaker_mcp import bytecode, qscript


def _sample_tags() -> dict[str, dict]:
    return {
        'demo_history': {'name': 'demo_history', 'id': 100, 'type': 'MemoryDisc'},
        'histtrend': {'name': 'HistTrend', 'id': 201, 'type': 'HistoryTrend'},
        'histtrend_02': {'name': 'HistTrend_02', 'id': 203, 'type': 'HistoryTrend'},
        'ht1': {'name': 'HT1', 'id': 204, 'type': 'HistoryTrend'},
        'histtrendpenscale': {'name': 'HistTrendPenScale', 'id': 202, 'type': 'MemoryInt'},
        'temp_sp': {'name': 'Temp_SP', 'id': 301, 'type': 'MemoryReal'},
        'pump_run': {'name': 'Pump_Run', 'id': 101, 'type': 'MemoryDisc'},
    }


def _assert_bytecode_valid(compiled: qscript.CompiledBytecode) -> None:
    recs = compiled.to_tlv_records()
    s1_payload = recs[1].payload
    s2_payload = recs[4].payload
    i1 = bytecode.inspect_bytecode_tag_refs(0x802B, s1_payload, stream_kind='tokenized')
    i2 = bytecode.inspect_bytecode_tag_refs(0x802B, s2_payload, stream_kind='pcode')
    assert i1['supported'], f'S1 failed inspect: {i1}'
    assert i2['supported'], f'S2 failed inspect: {i2}'


def test_ht_scroll_present_zoom_and_dotfield_compilation():
    tags = _sample_tags()
    scripts = (
        'demo_history = 0;\r\nHTScrollLeft( "HistTrend", 10.0 );',
        'demo_history = 0;\r\nHTScrollLeft( "HistTrend", 90.0 );',
        'demo_history = 0;\r\nHTScrollRight( "HistTrend", 10.0 );',
        'demo_history = 0;\r\nHTScrollRight( "HistTrend", 90.0 );',
        'demo_history = 1;\r\nHTUpdateToCurrentTime( "HistTrend" );',
        'HTZoomIn( "HistTrend", "Center" );',
        'HTZoomOut( "HistTrend", "Center" );',
        'HistTrend.ChartLength = 3600;',
        (
            'HistTrend.MinRange = HTGetAutoScaleValue( HistTrend.Name, HistTrend.UpdateCount, 0, 5, "AutoScaleMin" );\r\n'
            'HistTrend.MaxRange = HTGetAutoScaleValue( HistTrend.Name, HistTrend.UpdateCount, 0, 5, "AutoScaleMax" );'
        ),
        'HistTrend.ScooterPosLeft = HistTrend.ScooterPosLeft - 0.0009;',
        'HistTrend.ScooterPosRight = HistTrend.ScooterPosRight + 0.0009;',
    )
    for src in scripts:
        compiled = qscript.compile_script(src, tags)
        _assert_bytecode_valid(compiled)

    exprs = (
        ('HTGetPenName( "HistTrend", HistTrend.UpdateCount, 1 )', 'message'),
        ('HTGetValueAtScooter( "HistTrend", HistTrend.UpdateCount, 1, HistTrend.ScooterPosLeft, 1, "Value" )', 'real'),
        ('HTGetValueAtZone( "HistTrend", HistTrend.UpdateCount, HistTrend.ScooterPosLeft, HistTrend.ScooterPosRight, 1, "Min" )', 'real'),
        ('HTGetValueAtScooter( "HistTrend", HistTrend.UpdateCount, 1, HistTrend.ScooterPosLeft, 1, "PenValid" ) <> 0', 'discrete'),
        ('HTGetScaleValue( HistTrend.Name, HistTrend.UpdateCount, HistTrendPenScale, HistTrend.MinRange, HistTrend.MaxRange, 0.5 )', 'real'),
        ('StringMid( StringFromTime( HistTrend.ChartStart + HistTrend.ChartLength * 0.7500, 3 ), 5, 6 )', 'message'),
        ('StringFromTime( HTGetTimeAtScooter( HistTrend.Name, HistTrend.UpdateCount, 1, HistTrend.ScooterPosLeft ), 3 )', 'message'),
    )
    for src, exp_type in exprs:
        compiled = qscript.compile_expression(src, tags, expected_type=exp_type)
        _assert_bytecode_valid(compiled)


def test_void_ht_and_unverified_htsetpenname_guards():
    tags = _sample_tags()
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='Void function'):
        qscript.compile_expression('HTUpdateToCurrentTime( "HistTrend" )', tags)
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='Void function'):
        qscript.compile_script('Temp_SP = HTScrollLeft( "HistTrend", 10.0 );', tags)
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='only valid on'):
        qscript.compile_expression('Pump_Run.ChartLength', tags)
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='Unverified or unsupported built-in function'):
        qscript.compile_script('HTSetPenName( "HistTrend", 1, "Tag1" );', tags)


def test_ht_trend_string_literal_rebind_adjusts_if_else_branch_offsets():
    tags = _sample_tags()
    src = (
        '{ comment HTUpdateToCurrentTime("HistTrend") }\r\n'
        'IF demo_history == 1 THEN\r\n'
        '    HTUpdateToCurrentTime( "HistTrend" );\r\n'
        'ELSE\r\n'
        '    HTScrollLeft( "HistTrend", 10.0 );\r\n'
        'ENDIF;'
    )
    compiled = qscript.compile_script(src, tags)
    recs = compiled.to_tlv_records()
    s1_orig = recs[1].payload
    s2_orig = recs[4].payload

    # Grow string: "HistTrend" (9) -> "HistTrend_02" (12) (+3 bytes in THEN and +3 bytes in ELSE)
    new_src, n_src = bytecode.substitute_ht_trend_strings_in_source(src, {'HistTrend': 'HistTrend_02'})
    assert n_src == 2
    assert '{ comment HTUpdateToCurrentTime("HistTrend") }' in new_src
    assert 'HTUpdateToCurrentTime( "HistTrend_02" )' in new_src
    assert 'HTScrollLeft( "HistTrend_02", 10.0 )' in new_src

    s1_grown, c1 = bytecode.rewrite_bytecode_tag_ids(
        0x802B, s1_orig, {201: 203}, stream_kind='tokenized', trend_str_map={'HistTrend': 'HistTrend_02'}
    )
    s2_grown, c2 = bytecode.rewrite_bytecode_tag_ids(
        0x802B, s2_orig, {201: 203}, stream_kind='pcode', trend_str_map={'HistTrend': 'HistTrend_02'}
    )
    assert c1 == 2 and c2 == 2
    # Must match fresh qscript compilation byte-for-byte!
    fresh_grown = qscript.compile_script(new_src, tags).to_tlv_records()
    assert s1_grown == fresh_grown[1].payload
    assert s2_grown == fresh_grown[4].payload

    # Shrink string: "HistTrend_02" (12) -> "HT1" (3) (-9 bytes in THEN and -9 bytes in ELSE)
    s1_shrunk, cs1 = bytecode.rewrite_bytecode_tag_ids(
        0x802B, s1_grown, {203: 204}, stream_kind='tokenized', trend_str_map={'HistTrend_02': 'HT1'}
    )
    s2_shrunk, cs2 = bytecode.rewrite_bytecode_tag_ids(
        0x802B, s2_grown, {203: 204}, stream_kind='pcode', trend_str_map={'HistTrend_02': 'HT1'}
    )
    assert cs1 == 2 and cs2 == 2
    shrunk_src, _ = bytecode.substitute_ht_trend_strings_in_source(new_src, {'HistTrend_02': 'HT1'})
    fresh_shrunk = qscript.compile_script(shrunk_src, tags).to_tlv_records()
    assert s1_shrunk == fresh_shrunk[1].payload
    assert s2_shrunk == fresh_shrunk[4].payload
