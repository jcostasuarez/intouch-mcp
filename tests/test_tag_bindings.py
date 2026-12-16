"""Disagreement between an editor label and the IDs saved in a window or script."""
import pytest

from windowsmaker_mcp import bytecode as bc, common, tlv, winobjects as wo
from test_bytecode import (_sample_tag_by_name, _build_synthetic_win, _build_simple_obj,
                           _link_expr, _link_direct_tag, _bc_pair, _s1_expr_tag, _s2_expr_tag,
                           _s1_tag_assign, _s2_tag_assign)


def _window(*links):
    return _build_synthetic_win(title='Main', objects_list=[_build_simple_obj(link_recs=l) for l in links])


def _expr(source, token, program=None):
    return _link_expr(581, source, _bc_pair(_s1_expr_tag(token), _s2_expr_tag(token if program is None else program)))


@pytest.mark.parametrize('source', ['Pump1_Run', 'Pump2_Run'])
@pytest.mark.parametrize('link', [
    _expr('Pump1_Run', 11),
    _expr('Pump1_Run', 10, 11),
    _link_direct_tag(401, 'Pump1_Run', 11),
])
def test_reject_one_sided_substitution(source, link):
    with pytest.raises(ValueError, match='tag binding'):
        bc.substitute_tags_in_win_bytes(_window(link), {source: 'Pump_IO_RO'}, _sample_tag_by_name())


def test_scope_and_unrelated_changes_do_not_repair_a_preexisting_difference():
    tags = _sample_tag_by_name()
    data = _window(_expr('Missing', 11), _expr('Pump2_Run', 11), _expr('Pump1_Run', 10))
    with pytest.raises(ValueError, match='tag binding'):
        bc.substitute_tags_in_win_bytes(data, {'Pump2_Run': 'Pump1_Run'}, tags)
    scoped, _ = bc.substitute_tags_in_win_bytes(data, {'Pump2_Run': 'Pump1_Run'}, tags, object_index=1)
    unrelated, _ = bc.substitute_tags_in_win_bytes(data, {'Pump1_Run': 'Pump2_Run'}, tags)
    for updated in [scoped, unrelated]:
        assert wo.parse_win(updated).objects[0].to_bytes() == wo.parse_win(data).objects[0].to_bytes()


def test_permuted_ids_are_not_equivalent_even_with_equal_replacement_counts():
    payload = tlv.serialize([
        tlv.build_record(0x102, tlv.encode_tlv_text('Pump1_Run = Pump2_Run;')),
        *_bc_pair(_s1_tag_assign(11, 10), _s2_tag_assign(11, 10, tcode=1)),
        tlv.build_record(0),
    ])
    with pytest.raises(ValueError, match='tag binding'):
        bc.substitute_tags_in_script_bytes(payload, {'Pump1_Run': 'Pump2_Run'}, _sample_tag_by_name())


def test_mismatched_data_change_trigger_is_protected():
    payload = tlv.serialize([tlv.build_record(0xf8, tlv.encode_u32(11)),
                             tlv.build_record(0x116, tlv.encode_tlv_text('Pump1_Run')),
                             tlv.build_record(0)])
    with pytest.raises(ValueError, match='tag binding'):
        bc.substitute_tags_in_script_bytes(payload, {'Pump1_Run': 'Pump2_Run'}, _sample_tag_by_name())


def test_binding_lexer_keeps_only_real_tag_references_in_source_order():
    names = {'demo': 10, 'other': 20, 'unit\\demo': 30}
    text = r'DEMO.Value = Unit\Demo + Other; {Demo} Show "Demo"; ?i:Demo = Demo;'
    assert common.qscript_tag_ids(text, names) == [10, 30, 20, 10]


def test_only_compiled_order_disagrees_with_source():
    payload = tlv.serialize([
        tlv.build_record(0x102, tlv.encode_tlv_text('Pump1_Run = Pump2_Run;')),
        *_bc_pair(_s1_tag_assign(10, 11), _s2_tag_assign(11, 10, tcode=1)),
        tlv.build_record(0),
    ])
    with pytest.raises(ValueError, match='tag binding'):
        bc.substitute_tags_in_script_bytes(payload, {'Pump1_Run': 'Pump2_Run'}, _sample_tag_by_name())
