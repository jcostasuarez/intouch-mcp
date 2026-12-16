from pathlib import Path
from types import SimpleNamespace

import pytest

from windowsmaker_mcp import common
from windowsmaker_mcp.binscripts import read_all


def test_window_index_and_titles(tmp_path):
    (tmp_path / 'ww_wdws.ndx').write_bytes('  2 zeta\r\n  1 Alpha\r\nnoise\r\n 10 Navegaci\xf3n\r\n'.encode('cp1252'))
    assert common.read_window_index(tmp_path) == [{'number': 2, 'title': 'zeta'}, {'number': 1, 'title': 'Alpha'},
                                                  {'number': 10, 'title': 'Navegación'}]
    assert common.window_titles(tmp_path) == ['Alpha', 'Navegación', 'zeta']
    assert common.read_window_index(tmp_path / 'missing') == []


@pytest.mark.parametrize('encoding', ['utf-16', 'utf-16-be', 'utf-8-sig', 'cp1252'])
def test_window_index_bom_aware(tmp_path, encoding):
    text = '  1 Principal\r\n  2 Producción\r\n'
    raw = text.encode(encoding)
    if encoding == 'utf-16-be':
        raw = b'\xfe\xff' + raw
    (tmp_path / 'ww_wdws.ndx').write_bytes(raw)
    assert common.read_window_index(tmp_path) == [
        {'number': 1, 'title': 'Principal'},
        {'number': 2, 'title': 'Producción'},
    ]


def test_binscripts_uses_the_same_index(tmp_path):
    (tmp_path / 'ww_wdws.ndx').write_text('  1 Main\n')
    assert read_all(tmp_path)['window'] == []  # no win00001.win: skipped, not an error


@pytest.mark.parametrize('value, multiline, message', [
    ('', False, 'non-empty'), ('a' * 11, False, 'at most 10'), (' a', False, 'single line'),
    ('a\nb', False, 'single line'), ('a\x01', True, 'control'), ('≥', False, 'cp1252'), (3, False, 'string')])
def test_check_text_rejects(value, multiline, message):
    with pytest.raises(ValueError, match=message):
        common.check_text(value, 'x', 10, multiline)


def test_check_text_accepts():
    assert common.check_text('A\r\n\tB', 'x', 10, multiline=True) == 'A\r\n\tB'
    assert common.check_text('', 'x', 10, required=False) == ''


def test_text_normalisation():
    assert common.crlf('a\nb\rc\r\nd') == 'a\r\nb\r\nc\r\nd'
    assert common.script_lines('\r\n    IF A THEN  \r\n        B = 1;\r\n    ENDIF;\r\n\r\n') == \
        ['IF A THEN', '    B = 1;', 'ENDIF;']


@pytest.mark.parametrize('path', [r'C:\a,b', 'C:\\a"b', r'C:\ñ', r'C:\x-light'])
def test_command_path_rejects_delimiters(path):
    with pytest.raises(ValueError):
        common.check_command_path(path)


def test_ids_json_and_sizes(tmp_path):
    identity = common.new_id()
    assert common.ID_PATTERN.fullmatch(identity)
    common.write_json(tmp_path / 'a.json', {'x': 'ñ'})
    assert common.read_json(tmp_path / 'a.json') == {'x': 'ñ'}
    assert not (tmp_path / 'a.tmp').exists()
    assert common.tree_size(tmp_path) == (tmp_path / 'a.json').stat().st_size
    assert common.tree_size(tmp_path / 'missing') == 0
    assert not common.has_links(tmp_path)


def test_write_json_uses_unique_temp_file_and_cleans_up_on_error(tmp_path, monkeypatch):
    target = tmp_path / 'record.json'
    fixed_tmp = tmp_path / 'record.tmp'
    fixed_tmp.write_text('do-not-touch', encoding='utf-8')
    seen_tmp = []
    real_replace = common.os.replace

    def track_replace(src, dst):
        seen_tmp.append(Path(src))
        return real_replace(src, dst)

    monkeypatch.setattr(common.os, 'replace', track_replace)
    common.write_json(target, {'ok': True})
    assert common.read_json(target) == {'ok': True}
    assert fixed_tmp.read_text(encoding='utf-8') == 'do-not-touch'
    assert len(seen_tmp) == 1
    assert seen_tmp[0].parent == tmp_path
    assert seen_tmp[0] != fixed_tmp

    # On failure during replace, no stray temp file is left behind.
    def fail_replace(src, dst):
        raise OSError('disk full')

    monkeypatch.setattr(common.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='disk full'):
        common.write_json(target, {'ok': False})
    assert [p.name for p in sorted(tmp_path.iterdir())] == ['record.json', 'record.tmp']
    assert common.read_json(target) == {'ok': True}


def test_has_links_detects_ntfs_junction_without_path_is_junction(tmp_path, monkeypatch):
    child = tmp_path / 'linked_dir'
    child.mkdir()

    class Py311Entry:
        """Simulates a Python 3.11 Path object lacking .is_junction()."""
        def __init__(self, real_path: Path):
            self._real = real_path

        def is_symlink(self):
            return False

        def __fspath__(self):
            return str(self._real)

    monkeypatch.setattr(common.os, 'name', 'nt')
    monkeypatch.setattr(
        common.os,
        'lstat',
        lambda p: SimpleNamespace(st_file_attributes=common.FILE_ATTRIBUTE_REPARSE_POINT),
    )
    assert common._is_junction(Py311Entry(child)) is True

    monkeypatch.setattr(common.os, 'lstat', lambda p: SimpleNamespace(st_file_attributes=0))
    assert common._is_junction(Py311Entry(child)) is False

    # Verify has_links integrates _is_junction for directory entries.
    monkeypatch.setattr(common, '_is_junction', lambda p: p.name == 'linked_dir')
    assert common.has_links(tmp_path) is True


def test_atomic_write_bytes_creates_parents_and_cleans_up_on_error(tmp_path, monkeypatch):
    target = tmp_path / 'nested' / 'sub' / 'blob.bin'
    seen_tmp: list[Path] = []
    real_replace = common.os.replace

    def track_replace(src, dst):
        seen_tmp.append(Path(src))
        return real_replace(src, dst)

    monkeypatch.setattr(common.os, 'replace', track_replace)
    common.atomic_write_bytes(target, b'\x01\x02\x03\x04')
    assert target.read_bytes() == b'\x01\x02\x03\x04'
    assert len(seen_tmp) == 1
    assert seen_tmp[0].parent == target.parent
    assert seen_tmp[0].name.startswith('.blob.bin.')
    assert seen_tmp[0].name.endswith('.tmp')

    # Error during os.replace leaves original intact and unlinks temp file.
    def fail_replace(src, dst):
        raise OSError('replace failed')

    monkeypatch.setattr(common.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='replace failed'):
        common.atomic_write_bytes(target, b'\xFF\xFF')
    assert target.read_bytes() == b'\x01\x02\x03\x04'
    assert [p.name for p in target.parent.iterdir()] == ['blob.bin']


def test_remove_tree_handles_readonly_files_and_missing_path(tmp_path, monkeypatch):
    import stat as stat_mod

    # No-op on missing path.
    common.remove_tree(tmp_path / 'does_not_exist')

    # Removes nested tree containing read-only files cleanly.
    tree = tmp_path / 'ro_tree'
    sub = tree / 'inner'
    sub.mkdir(parents=True)
    ro_file = sub / 'locked.dat'
    ro_file.write_bytes(b'data')
    ro_file.chmod(stat_mod.S_IREAD)
    common.remove_tree(tree)
    assert not tree.exists()

    # Verify Python 3.11 fallback uses onerror= instead of onexc=.
    tree311 = tmp_path / 'py311_tree'
    tree311.mkdir()
    captured: dict = {}

    def fake_rmtree(path, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(common.sys, 'version_info', (3, 11, 9))
    monkeypatch.setattr(common.shutil, 'rmtree', fake_rmtree)
    common.remove_tree(tree311)
    assert 'onerror' in captured and 'onexc' not in captured


def test_colorref_helpers():
    assert common.HEX_COLOR_RE.fullmatch('#aB09Ff')
    assert not common.HEX_COLOR_RE.fullmatch('aB09Ff')
    assert not common.HEX_COLOR_RE.fullmatch('#FFF')

    # Win32 COLORREF is 0x00BBGGRR = r | (g << 8) | (b << 16).
    expected = 0x12 | (0x34 << 8) | (0x56 << 16)
    assert common.parse_colorref('#123456') == expected
    assert common.parse_colorref('#123456'.lower()) == expected
    assert common.parse_colorref((0x12, 0x34, 0x56)) == expected
    assert common.parse_colorref([0x12, 0x34, 0x56]) == expected
    assert common.parse_colorref(expected) == expected
    assert common.parse_colorref(0) == 0
    assert common.parse_colorref(0xFFFFFF) == 0xFFFFFF

    assert common.colorref_to_hex(expected) == '#123456'
    assert common.colorref_to_hex(0) == '#000000'
    assert common.colorref_to_hex(0x00FFFFFF) == '#FFFFFF'
    assert common.color_hex_to_rgb_str('#123456') == 'RGB(18 52 86)'
    assert common.color_hex_to_rgb_str('#00ff80') == 'RGB(0 255 128)'

    for bad in (True, False, -1, 0x1000000, '#12345', '123456', (True, 0, 0), (256, 0, 0), (-1, 0, 0), (1, 2), None):
        with pytest.raises(ValueError):
            common.parse_colorref(bad)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        common.color_hex_to_rgb_str('invalid')


def test_check_window_name_matches_windows_semantics():
    from windowsmaker_mcp import windows as wnd

    assert common.check_window_name('Main_01') == 'Main_01'
    assert common.check_window_name('Navegación', offline=True) == 'Navegación'

    for bad_ascii in ('', ' Main', 'Main ', 'A"B', 'Navegación', 'x' * 33, 123):
        with pytest.raises(ValueError) as exc_common:
            common.check_window_name(bad_ascii)  # type: ignore[arg-type]
        with pytest.raises(ValueError) as exc_wnd:
            wnd.check_window_name(bad_ascii)  # type: ignore[arg-type]
        assert str(exc_common.value) == str(exc_wnd.value)

    for bad_offline in ('', ' Main', 'a' * 33, 'A\x01B', 'A\x7fB', 'A\x85B', 'A"B', 'A/B', 'A\\B', 'A*B', 'A?B', '≥'):
        with pytest.raises(ValueError) as exc_common:
            common.check_window_name(bad_offline, offline=True)
        with pytest.raises(ValueError) as exc_wnd:
            wnd.check_window_name(bad_offline, offline=True)
        assert str(exc_common.value) == str(exc_wnd.value)


def test_check_cp1252():
    assert common.check_cp1252('Producción € ñ', 'title') == 'Producción € ñ'
    with pytest.raises(ValueError, match='title.*cp1252'):
        common.check_cp1252('Value ≥ 10', 'title')
    with pytest.raises(ValueError, match='field must be a string'):
        common.check_cp1252(42, 'field')  # type: ignore[arg-type]


def test_strip_qscript_comments_and_unclosed_brace():
    src = (
        'TagA = "keep { not a comment } and \\"quote\\"";\n'
        '{ line1\n'
        '  line2 }\n'
        'TagB = 1; { unclosed comment at EOF\n'
        'TagC = 2;'
    )
    stripped = common.strip_qscript_comments(src)
    assert len(stripped) == len(src)
    assert stripped.count('\n') == src.count('\n')
    assert '"keep { not a comment } and \\"quote\\""' in stripped
    assert 'TagA' in stripped
    assert 'TagB = 1;' in stripped
    assert 'line1' not in stripped
    assert 'line2' not in stripped
    assert 'unclosed comment' not in stripped
    assert 'TagC' not in stripped

    # Unchanged fast path when no '{' exists.
    plain = 'IF A == 1 THEN B = "ok"; ENDIF;'
    assert common.strip_qscript_comments(plain) == plain


def test_substitute_tag_names_counted_and_boundaries():
    mapping = {'TagA': 'NewA', 'TagA_Long': 'NewLong', 'Super\\Member': 'Other\\Item'}
    text = (
        'taga = TagA.Value + Other.TagA + TagA_Long + '
        'Super\\TagA + TagA\\Child + Super\\Member + '
        '"TagA \\"TagA\\"" + { TagA comment } + { unclosed TagA'
    )
    out, count = common.substitute_tag_names_counted(text, mapping)
    assert count == 4  # taga, TagA.Value, TagA_Long, Super\Member
    assert out == (
        'NewA = NewA.Value + Other.TagA + NewLong + '
        'Super\\TagA + TagA\\Child + Other\\Item + '
        '"TagA \\"TagA\\"" + { TagA comment } + { unclosed TagA'
    )
    assert common.substitute_tag_names(text, mapping) == out

    # Identity replacement counts 0.
    same, same_count = common.substitute_tag_names_counted('TagA = 1;', {'TagA': 'TagA'})
    assert same == 'TagA = 1;'
    assert same_count == 0

    # Empty text or mapping is a clean no-op.
    assert common.substitute_tag_names_counted('', mapping) == ('', 0)
    assert common.substitute_tag_names_counted('TagA', {}) == ('TagA', 0)

    # Custom is_ident_char predicate.
    custom_out, custom_count = common.substitute_tag_names_counted(
        'TagA + XTagA + Other.TagA',
        {'TagA': 'Replaced'},
        is_ident_char=lambda ch: ch.isalnum() or ch == '_',
    )
    assert custom_out == 'Replaced + XTagA + Other.TagA'
    assert custom_count == 1
