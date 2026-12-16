"""Tests for offline project version & metadata detection (src/windowsmaker_mcp/project_meta.py)."""
from __future__ import annotations

import struct

import pytest

from windowsmaker_mcp import project_meta as pm
from windowsmaker_mcp import tlv


@pytest.mark.parametrize('encoding, sample', [
    ('utf-16-be', '[InTouch]\r\nAppName0=Planta Se\xf1al\r\n'),
    ('utf-16-le', '[InTouch]\r\nAppName0=Planta Se\xf1al\r\n'),
    ('utf-8-sig', '[InTouch]\r\nAppName0=Planta Se\xf1al\r\n'),
    ('cp1252', '[InTouch]\r\nAppName0=Planta Se\xf1al\r\n'),
])
def test_decode_and_encode_text_preserves_exact_encoding_and_bom(encoding, sample):
    raw = pm.encode_text_with_encoding(sample, encoding)
    if encoding == 'utf-16-be':
        assert raw.startswith(b'\xfe\xff')
    elif encoding == 'utf-16-le':
        assert raw.startswith(b'\xff\xfe')
    elif encoding == 'utf-8-sig':
        assert raw.startswith(b'\xef\xbb\xbf')
    text, detected = pm.decode_text_with_encoding(raw)
    assert detected == encoding
    assert text == sample
    assert not text.startswith('\ufeff')
    assert pm.encode_text_with_encoding(text, detected) == raw


@pytest.mark.parametrize('content, exp_release, exp_res', [
    (b'10.5\r\n1024\r\n768\r\n', '10.5', [1024, 768]),
    (b'10.60\r\n1280 1024\r\n', '10.6', [1280, 1024]),
    (b'17.3.000\r\n1920x1080\r\n', '17.3', [1920, 1080]),
    (b'Version=17.0.100\r\nWidth=1920\r\nHeight=1200\r\n', '17.0', [1920, 1200]),
    (pm.encode_text_with_encoding('17.3\r\n1920\r\n1080\r\n', 'utf-16-le'), '17.3', [1920, 1080]),
    (pm.encode_text_with_encoding('10.6\r\n1024\r\n768\r\n', 'utf-16-be'), '10.6', [1024, 768]),
    (struct.pack('<HHII', 17, 3, 1920, 1080), '17.3', [1920, 1080]),
])
def test_parse_vers_res_variants(content, exp_release, exp_res, tmp_path):
    path = tmp_path / 'vers_res.inf'
    path.write_bytes(content)
    parsed = pm.parse_vers_res(path)
    assert parsed is not None
    assert parsed['release'] == exp_release
    assert parsed['resolution'] == exp_res


def test_parse_vers_res_missing_and_empty(tmp_path):
    assert pm.parse_vers_res(tmp_path / 'vers_res.inf') is None
    (tmp_path / 'vers_res.inf').write_bytes(b'')
    empty = pm.parse_vers_res(tmp_path / 'vers_res.inf')
    assert empty['release'] is None and empty['resolution'] is None


def test_parse_app_ver_variants(tmp_path):
    assert pm.parse_app_ver(tmp_path / 'app.ver') is None

    # Text version
    assert pm.parse_app_ver_bytes(b'10.5.000\r\n')['release'] == '10.5'
    # Key-value
    kv = pm.parse_app_ver_bytes(b'InTouchVersion=17.3.100\r\nApplicationVersionNo=42\r\n')
    assert kv['release'] == '17.3' and kv['counter'] == 42
    # Pure counter
    cnt = pm.parse_app_ver_bytes(b'128\r\n')
    assert cnt['counter'] == 128 and cnt['release'] is None
    # Binary <HH version
    assert pm.parse_app_ver_bytes(struct.pack('<HH', 10, 6))['release'] == '10.6'
    # Binary <II version
    assert pm.parse_app_ver_bytes(struct.pack('<II', 17, 3))['release'] == '17.3'
    # Binary embedded UTF-16LE version string
    blob = b'\x00\x00' + 'InTouch 17.2'.encode('utf-16-le') + b'\x00\x00'
    assert pm.parse_app_ver_bytes(blob)['release'] == '17.2'


def _write_win(path, fmt_ver=2020, screen=(1024, 768)):
    data = b''.join([
        tlv.build_record(50).to_bytes(),
        tlv.build_record(60, tlv.encode_i32(fmt_ver)).to_bytes(),
        tlv.build_record(61, tlv.encode_i32(screen[0])).to_bytes(),
        tlv.build_record(62, tlv.encode_i32(screen[1])).to_bytes(),
        tlv.build_record(0x2C).to_bytes(),
    ])
    path.write_bytes(data)


@pytest.mark.parametrize('vers_text, expected_release, expected_family', [
    ('10.5\r\n1024\r\n768\r\n', '10.5', '2012'),
    ('10.6\r\n1280\r\n1024\r\n', '10.6', '2012'),
    ('17.0\r\n1920\r\n1080\r\n', '17.0', '2017'),
    ('17.3.000\r\n1920\r\n1080\r\n', '17.3', '2017'),
])
def test_detect_project_release_2012_and_2017(tmp_path, vers_text, expected_release, expected_family):
    (tmp_path / 'INTOUCH.INI').write_text('[InTouch]\r\nAppName0=Plant\r\n', encoding='cp1252')
    (tmp_path / 'vers_res.inf').write_text(vers_text, encoding='cp1252')
    (tmp_path / 'ww_wdws.ndx').write_text('  1 Main\r\n', encoding='cp1252')
    _write_win(tmp_path / 'win00001.win', fmt_ver=2160 if expected_family == '2017' else 2020)

    info = pm.detect_project_release(tmp_path)
    assert info['release'] == expected_release
    assert info['family'] == expected_family
    assert info['is_modern_app'] is False
    assert info['warnings'] == []
    assert 'vers_res.inf' in info['sources']
    assert 'INTOUCH.INI' in info['sources']
    assert '.win' in info['sources']
    assert info['sources']['.win']['format_versions'] == [2160 if expected_family == '2017' else 2020]


def test_detect_modern_galaxy_2017_app_with_repository_and_ide_warnings(tmp_path):
    ini = '[intouch]\r\nRepositoryName=Galaxy_Plant01\r\nIDEManagedApp=1\r\n'
    (tmp_path / 'INTOUCH.INI').write_bytes(pm.encode_text_with_encoding(ini, 'utf-16-le'))

    info = pm.detect_project_release(tmp_path)
    assert info['release'] == '17.x'
    assert info['family'] == '2017'
    assert info['is_modern_app'] is True
    assert any('RepositoryName' in w for w in info['warnings'])
    assert any('IDEManagedApp' in w for w in info['warnings'])

    # Adding vers_res.inf refines 17.x to exact 17.3 while keeping warnings
    (tmp_path / 'vers_res.inf').write_text('17.3\r\n1920\r\n1080\r\n', encoding='cp1252')
    info2 = pm.detect_project_release(tmp_path)
    assert info2['release'] == '17.3'
    assert info2['family'] == '2017'
    assert info2['resolution'] == [1920, 1080]
    assert len(info2['warnings']) == 2


def test_detect_missing_files_and_conflicting_sources(tmp_path):
    empty_dir = tmp_path / 'empty'
    empty_dir.mkdir()
    info = pm.detect_project_release(empty_dir)
    assert info['release'] is None
    assert info['family'] == 'unknown'
    assert info['sources'] == {}
    assert info['warnings'] == []
    assert info['resolution'] is None

    conflict_dir = tmp_path / 'conflict'
    conflict_dir.mkdir()
    (conflict_dir / 'vers_res.inf').write_text('10.5\r\n1024\r\n768\r\n', encoding='cp1252')
    (conflict_dir / 'app.ver').write_text('Version=17.3\r\n', encoding='cp1252')
    cinfo = pm.detect_project_release(conflict_dir)
    assert cinfo['release'] == '10.5'
    assert any('Conflicting' in w for w in cinfo['warnings'])


@pytest.mark.parametrize('fmt_ver, exp_release, exp_family, res, os_ver', [
    (2008, 'legacy', 'legacy', [800, 600], [4, 0]),
    (2013, '10.0', 'legacy', [1024, 768], [5, 1]),
    (2018, '10.1', 'legacy', [1280, 1024], [5, 1]),
    (2020, '10.5/10.6', '2012', [1366, 768], [5, 1]),
    (2160, '17.3', '2017', [1920, 1080], [6, 2]),
])
def test_binary_22byte_vers_res_encode_and_parse(fmt_ver, exp_release, exp_family, res, os_ver, tmp_path):
    raw = pm.encode_vers_res_bytes(
        res[0], res[1], fmt_ver,
        magic=25, field4=3, os_major=os_ver[0], os_minor=os_ver[1],
    )
    assert len(raw) == 22
    assert struct.unpack('<HHIHIII', raw) == (res[0], res[1], fmt_ver, 25, 3, os_ver[0], os_ver[1])

    parsed = pm.parse_vers_res_bytes(raw)
    assert parsed['encoding'] == 'binary'
    assert parsed['resolution'] == res
    assert parsed['format_version'] == fmt_ver
    assert parsed['release'] == exp_release
    assert parsed['magic'] == 25
    assert parsed['field4'] == 3
    assert parsed['os_version'] == os_ver
    assert pm.release_family(parsed['release']) == exp_family

    # Full project detection with binary vers_res.inf (no Galaxy/RepositoryName)
    proj = tmp_path / f'proj_{fmt_ver}'
    proj.mkdir()
    (proj / 'vers_res.inf').write_bytes(raw)
    (proj / 'INTOUCH.INI').write_text('[InTouch]\r\nAppName0=SynthApp\r\n', encoding='cp1252')
    info = pm.detect_project_release(proj)
    assert info['format_version'] == fmt_ver
    assert info['release'] == exp_release
    assert info['family'] == exp_family
    assert info['resolution'] == res
    assert info['is_modern_app'] is False
    assert info['warnings'] == []


def test_detect_standalone_2017_via_win_rid60_fallback_without_vers_res_or_repository(tmp_path):
    # No vers_res.inf, no RepositoryName/IDEManagedApp — detects 2017 solely via .win rid=60 (2160)
    (tmp_path / 'INTOUCH.INI').write_text('[InTouch]\r\nAppName0=Standalone2017\r\n', encoding='cp1252')
    (tmp_path / 'ww_wdws.ndx').write_text('    1 Main\r\n', encoding='cp1252')
    _write_win(tmp_path / 'win00001.win', fmt_ver=2160, screen=(1920, 1080))

    info = pm.detect_project_release(tmp_path)
    assert info['family'] == '2017'
    assert info['release'] == '17.3'
    assert info['format_version'] == 2160
    assert info['is_modern_app'] is False
    assert info['warnings'] == []


def test_binary_vers_res_2020_refined_by_exact_app_ver_without_false_conflict(tmp_path):
    (tmp_path / 'vers_res.inf').write_bytes(pm.encode_vers_res_bytes(1366, 768, 2020))
    (tmp_path / 'app.ver').write_text('10.6\r\n', encoding='cp1252')
    info = pm.detect_project_release(tmp_path)
    assert info['release'] == '10.6'
    assert info['family'] == '2012'
    assert info['format_version'] == 2020
    assert info['warnings'] == []

    # Real conflict (binary 2020 vs text 17.3) still raises a conflict warning
    (tmp_path / 'app.ver').write_text('17.3\r\n', encoding='cp1252')
    conflict = pm.detect_project_release(tmp_path)
    assert conflict['release'] == '10.5/10.6'
    assert any('Conflicting' in w for w in conflict['warnings'])


def test_update_vers_res_resolution_binary_preserves_trailing_18_bytes(tmp_path):
    orig = pm.encode_vers_res_bytes(1366, 768, 2020, magic=25, field4=3, os_major=5, os_minor=1)
    vr_path = tmp_path / 'vers_res.inf'
    vr_path.write_bytes(orig)

    res = pm.update_vers_res_resolution(tmp_path, 1920, 1080)
    assert res['encoding'] == 'binary'
    assert res['previous_resolution'] == [1366, 768]
    assert res['resolution'] == [1920, 1080]
    assert res['format_version'] == 2020
    assert res['changed'] is True

    updated = vr_path.read_bytes()
    assert len(updated) == 22
    assert updated[4:] == orig[4:]
    parsed = pm.parse_vers_res_bytes(updated)
    assert parsed['resolution'] == [1920, 1080]
    assert parsed['format_version'] == 2020
    assert parsed['os_version'] == [5, 1]

    # Updating to the same resolution reports changed=False
    res_same = pm.update_vers_res_resolution(tmp_path, 1920, 1080)
    assert res_same['changed'] is False


@pytest.mark.parametrize('encoding, before, expected_after', [
    ('cp1252', '10.5\r\n1024\r\n768\r\n', '10.5\r\n1920\r\n1080\r\n'),
    ('cp1252', '10.60\r\n1280 1024\r\n', '10.60\r\n1920 1080\r\n'),
    ('cp1252', '17.3.000\r\n1280x720\r\n', '17.3.000\r\n1920x1080\r\n'),
    ('cp1252', 'Version=17.0.100\r\nWidth=1024\r\nHeight=768\r\n', 'Version=17.0.100\r\nWidth=1920\r\nHeight=1080\r\n'),
    ('utf-16-le', '17.3\r\n1280\r\n720\r\n', '17.3\r\n1920\r\n1080\r\n'),
    ('utf-16-be', '10.6\r\n1024\r\n768\r\n', '10.6\r\n1920\r\n1080\r\n'),
])
def test_update_vers_res_resolution_text_variants_preserve_encoding(encoding, before, expected_after, tmp_path):
    vr_path = tmp_path / 'vers_res.inf'
    vr_path.write_bytes(pm.encode_text_with_encoding(before, encoding))

    res = pm.update_vers_res_resolution(tmp_path, 1920, 1080)
    assert res['encoding'] == encoding
    assert res['resolution'] == [1920, 1080]
    assert res['changed'] is True

    raw_after = vr_path.read_bytes()
    text_after, enc_after = pm.decode_text_with_encoding(raw_after)
    assert enc_after == encoding
    assert text_after == expected_after


def test_encode_and_update_vers_res_validation_errors(tmp_path):
    with pytest.raises(ValueError):
        pm.encode_vers_res_bytes(0, 768)
    with pytest.raises(ValueError):
        pm.encode_vers_res_bytes(True, 768)
    with pytest.raises(ValueError):
        pm.update_vers_res_resolution(tmp_path, 100, 100)
    with pytest.raises(FileNotFoundError):
        pm.update_vers_res_resolution(tmp_path, 1024, 768)
    (tmp_path / 'vers_res.inf').write_bytes(b'\x00' * 10)
    with pytest.raises(ValueError, match='Unsupported binary'):
        pm.update_vers_res_resolution(tmp_path, 1024, 768)
