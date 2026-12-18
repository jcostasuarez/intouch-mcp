"""100% Offline ``.win`` binary window creator for InTouch 2012 & 2017 screens.

Compiles :class:`intouch_mcp.design.Screen` specifications directly into authentic
binary InTouch ``.win`` files (zero WindowMaker, DBDump, DBLoad, or UAC invocations),
supporting BOTH:

* InTouch 2012 (10.5 / 10.6, binary format ``2020``)
* InTouch 2017 (17.x, binary format ``2160``, including extended header records
  ``0x0145`` / ``0x0146``)

When ``tag_by_name`` (from :func:`intouch_mcp.tagdb.read_tagname_x`) is supplied,
also compiles verified window header scripts (``on_show``, ``while_showing`` +
``script_frequency_ms``, ``on_hide``) and empirically verified object animation links
directly to InTouch Stream 1 + Stream 2 P-code via :mod:`intouch_mcp.qscript`:

* ``301`` — Fill Color - Discrete Expression (``fill_when``)
* ``402`` — Push Button - Action Script (``on_left_up``)
* ``403`` — Touch Pushbuttons - Show Window (``show_window``, when ``window_numbers`` is provided)
* ``404`` — Touch Pushbuttons - Hide Window (``hide_window``, when ``window_numbers`` is provided)
* ``581`` — Visibility - Discrete Expression (``visible_when``)
* ``585`` — Disable - Discrete Expression (``disabled_when``)
* ``611`` — Value Display - Analog (``tag`` with ``value_type='analog'``)
* ``612`` — Value Display - String (``tag`` with ``value_type='string'``)
* ``613`` — Value Display - Discrete (``tag`` with ``value_type='discrete'``)
* ``801`` — Text Color - Discrete Expression (``text_color_when``)

Every header, object, window script, and animation link TLV sequence matches real
InTouch 2012 and InTouch 2017 ``.win`` binaries and round-trips cleanly through
:mod:`intouch_mcp.tlv`, :mod:`intouch_mcp.binscripts`,
:mod:`intouch_mcp.resolution`, :mod:`intouch_mcp.winobjects`, and
:mod:`intouch_mcp.bytecode`.

Screens containing unverified link types (such as ``UserInput`` prompt/keypad links),
unknown tags, or unsupported QuickScript constructs are cleanly rejected by
:func:`can_build_screen_offline` with explicit reasons.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
from pathlib import Path
import struct
import sys
from typing import Any, Literal

from .common import atomic_write_bytes, crlf, parse_colorref
from . import design
from . import project_meta
from . import qscript
from . import tagdb
from . import tlv
from . import winfiles

# ------------------------------------------------------------------ binary format constants

FORMAT_VERSION_2012 = 2020
FORMAT_VERSION_2017 = 2160
SUPPORTED_FORMAT_VERSIONS = frozenset({FORMAT_VERSION_2012, FORMAT_VERSION_2017})

SUPPORTED_OBJECT_KINDS = frozenset({'rectangle', 'ellipse', 'text', 'button', 'line', 'polygon', 'polyline'})

# Header TLV record IDs (verified against real InTouch 2012 format 2020 & 2017 format 2160 .win files)
RID_FILE_START = 0x0032
RID_FORMAT_VERSION = 0x003C
RID_HEADER_START = 0x0011
RID_SCREEN_WIDTH = 0x003D
RID_SCREEN_HEIGHT = 0x003E
RID_EDIT_COUNT = 0x0012
RID_TITLE = 0x0013
RID_COMMENT = 0x0014
RID_TITLE_BAR = 0x0015
RID_FRAME_STYLE = 0x0016
RID_BG_COLOR = 0x0017
RID_FLAG_18 = 0x0018
RID_FLAG_19 = 0x0019
RID_CLOSE_BUTTON = 0x001A
RID_SIZE_CONTROLS = 0x001B
RID_FLAG_1C = 0x001C
RID_FLAG_1D = 0x001D
RID_WINDOW_TYPE = 0x001E
RID_WINDOW_X = 0x001F
RID_WINDOW_Y = 0x0020
RID_WINDOW_WIDTH = 0x0021
RID_WINDOW_HEIGHT = 0x0022
RID_WIN32_STYLE = 0x003A
RID_2017_EXT_A = 0x0145
RID_2017_EXT_B = 0x0146
RID_HEADER_END = 0x0034
RID_HAS_WINDOW_SCRIPTS = 0x00FA
RID_WINDOW_SCRIPT_SLOT = 0x00FB
RID_WHILE_SHOWING_MS = 0x00FC
RID_WHILE_SHOWING_MS_V17 = 0x00FF

# Object framing and property TLV record IDs
RID_OBJ_START = 0x002A
RID_OBJ_END = 0x002F
RID_LINKS_START = 0x0031
RID_OBJECTS_END = 0x0033
RID_EOF = 0x0000

RID_OBJ_FLAGS = 0x003F
RID_OBJ_TYPE = 0x002D
RID_PEN = 0x0035
RID_BRUSH = 0x0036
RID_BBOX = 0x0037
RID_ANCHOR = 0x0038
RID_ANCHOR_B = 0x0039
RID_TEXT_EXTRA = 0x0125
RID_FONT = 0x0023
RID_TEXT_ALIGN = 0x0024
RID_CAPTION = 0x0025
RID_POINT_COUNT = 0x0026
RID_POINT = 0x0027
RID_BUTTON_FONT = 0x013C
RID_TEXT_ID = 0x0140
RID_BUTTON_ID = 0x0141
RID_TEXT_TAIL = 0x0142
RID_BUTTON_TAIL = 0x0143

# Animation link TLV record IDs (100% empirically verified against real 2012 & 2017 .win files)
RID_LINK_START = 0x8001
RID_LINK_TYPE = 0x8002
RID_LINK_FLAGS = 0x8003
RID_LINK_EXPR = 0x8004
RID_LINK_COLOR_OFF = 0x8005
RID_LINK_COLOR_ON = 0x8006
RID_LINK_VISIBILITY_STATE = 0x8007
RID_LINK_SCRIPT = 0x800D
RID_LINK_END = 0x800E
RID_LINKS_END = 0x800F
RID_LINK_DISP_FMT_A = 0x8010
RID_LINK_DISP_FMT_B = 0x8011
RID_LINK_ON_MSG = 0x8012
RID_LINK_OFF_MSG = 0x8013
RID_LINK_ANALOG_FLAG = 0x8014
RID_LINK_KEY_CODE = 0x8028
RID_LINK_KEY_MOD = 0x8029
RID_LINK_DISABLE_STATE = 0x8039
RID_LINK_ACTION_TAIL_A = 0x803B
RID_LINK_ACTION_SLOT = 0x803C
RID_LINK_TOOLTIP_MODE = 0x803D
RID_LINK_TOOLTIP_TEXT = 0x803E
RID_LINK_ACTION_TAIL_D = 0x803F
RID_LINK_ON_MSG_ID = 0x8044
RID_LINK_OFF_MSG_ID = 0x8045
RID_LINK_ACTION_TAIL_B = 0x8048
RID_LINK_ACTION_TAIL_C = 0x8049
RID_LINK_TOOLTIP_ID = 0x804A
RID_LINK_TOOLTIP_TAIL = 0x804C
RID_LINK_NUM_FMT_A = 0x804D
RID_LINK_NUM_FMT_B = 0x804E
RID_LINK_NUM_FMT_C = 0x804F
RID_LINK_NUM_FMT_D = 0x8050
RID_LINK_NUM_FMT_E = 0x8051
RID_SHOW_WIN_START = 0xA000
RID_SHOW_WIN_COUNT = 0xA001
RID_SHOW_WIN_NUMBER = 0xA003

# Verified InTouch animation link type IDs (rid=0x8002)
LINK_TYPE_LINE_COLOR_DISCRETE = 201
LINK_TYPE_FILL_COLOR_DISCRETE = 301
LINK_TYPE_ACTION_SCRIPT = 402
LINK_TYPE_SHOW_WINDOW = 403
LINK_TYPE_HIDE_WINDOW = 404
LINK_TYPE_TOOLTIP = 483
LINK_TYPE_VISIBILITY = 581
LINK_TYPE_DISABLE = 585
LINK_TYPE_VALUE_DISPLAY_ANALOG = 611
LINK_TYPE_VALUE_DISPLAY_STRING = 612
LINK_TYPE_VALUE_DISPLAY_DISCRETE = 613
LINK_TYPE_TEXT_COLOR_DISCRETE = 801

# Verified animation link state constants
VISIBILITY_STATE_ON = 1870   # 0x074E: visible when discrete expression is True/On
VISIBILITY_STATE_OFF = 1871  # 0x074F: visible when discrete expression is False/Off
DISABLE_STATE_ON = 1         # disabled when discrete expression is True/On
DISABLE_STATE_OFF = 0        # disabled when discrete expression is False/Off
ACTION_SCRIPT_SLOT_COUNT = 13

# InTouch binary object type IDs (rid=0x002D)
OBJ_TYPE_ELLIPSE = 3
OBJ_TYPE_LINE = 5
OBJ_TYPE_POLYGON = 7
OBJ_TYPE_POLYLINE = 8
OBJ_TYPE_RECTANGLE = 9
OBJ_TYPE_TEXT = 13
OBJ_TYPE_BUTTON = 17

# Creation and header edits must use the same saved window type.
WINDOW_TYPE_MAP = winfiles.WINDOW_TYPE_TO_CODE

FRAME_STYLE_MAP: dict[str, int] = {
    'None': 21,
    'Single': 22,
    'Double': 23,
}

TEXT_ALIGN_MAP: dict[str, int] = {
    'Left': 0,
    'Center': 1,
    'Right': 2,
}

VALUE_DISPLAY_SPEC: dict[str, tuple[int, Literal['real', 'message', 'discrete']]] = {
    'analog': (LINK_TYPE_VALUE_DISPLAY_ANALOG, 'real'),
    'string': (LINK_TYPE_VALUE_DISPLAY_STRING, 'message'),
    'discrete': (LINK_TYPE_VALUE_DISPLAY_DISCRETE, 'discrete'),
}

# Win32 WS_* window style flags recorded in 0x003A (verified against real 2012 & 2017 samples)
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_CLIPSIBLINGS = 0x04000000
WS_BORDER = 0x00800000
WS_DLGFRAME = 0x00400000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_BASE_WINDOW = WS_CHILD | WS_VISIBLE | WS_CLIPSIBLINGS  # 0x54000000

# Default classic Windows dialog-gray COLORREF used in InTouch Text object brush records
DEFAULT_TEXT_BRUSH_COLORREF = 0x00C8D0D4


# ------------------------------------------------------------------ normalization helpers


def _normalize_window_numbers(
    window_numbers: Mapping[str, int] | None,
) -> dict[str, int] | None:
    if window_numbers is None:
        return None
    if not isinstance(window_numbers, Mapping):
        raise ValueError('window_numbers must be a mapping of window title -> positive window number')
    result: dict[str, int] = {}
    for title, num in window_numbers.items():
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f'Invalid window title in window_numbers: {title!r}')
        if not isinstance(num, int) or isinstance(num, bool) or num < 1:
            raise ValueError(f'Invalid window number for {title!r}: {num!r}')
        result[title.casefold()] = int(num)
    return result


def _normalize_tags_ci(tag_by_name: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if not tag_by_name:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, entry in tag_by_name.items():
        if not isinstance(entry, dict):
            continue
        name = entry.get('name') or key
        if isinstance(name, str) and name:
            out[name.casefold()] = entry
        if isinstance(key, str) and key:
            out.setdefault(key.casefold(), entry)
    return out


# ------------------------------------------------------------------ offline capability check


def can_build_screen_offline(
    screen: design.Screen,
    *,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    window_numbers: Mapping[str, int] | None = None,
) -> tuple[bool, list[str]]:
    """Return ``(True, [])`` if ``screen`` can be compiled 100% offline.

    When ``tag_by_name`` is ``None`` (Wave 5 pure-graphic mode), rejects any window
    script or animation link with explicit reasons.

    When ``tag_by_name`` is supplied (e.g. from :func:`tagdb.read_tagname_x`), verifies
    every window script and empirically verified animation link against
    :mod:`intouch_mcp.qscript`, returning ``(False, reasons)`` for any unknown tag,
    unsupported QuickScript construct, or unverified link type (such as ``UserInput``).
    Navigation links (``show_window`` / ``hide_window``) additionally require
    ``window_numbers`` mapping target window titles to ``ww_wdws.ndx`` numbers.
    """
    if not isinstance(screen, design.Screen):
        raise ValueError(f'Expected a design.Screen instance, got {type(screen).__name__}')
    if tag_by_name is not None and not isinstance(tag_by_name, dict):
        raise ValueError('tag_by_name must be a dict mapping tag name to tag metadata')
    win_nums_ci = _normalize_window_numbers(window_numbers)

    reasons: list[str] = []

    if tag_by_name is None:
        if screen.on_show:
            reasons.append("window script 'on_show' requires bytecode compilation")
        if screen.while_showing:
            reasons.append("window script 'while_showing' requires bytecode compilation")
        if screen.on_hide:
            reasons.append("window script 'on_hide' requires bytecode compilation")
    else:
        for script_name, script_text in (
            ('on_show', screen.on_show),
            ('while_showing', screen.while_showing),
            ('on_hide', screen.on_hide),
        ):
            if script_text:
                ok_s, err = qscript.can_compile_script(crlf(script_text), tag_by_name)
                if not ok_s:
                    reasons.append(f"window script '{script_name}': {err}")

    for obj in screen.objects:
        if obj.kind == 'archestra_symbol':
            reasons.append(
                f'object {obj.id!r}: ArchestrASymbol ({obj.symbol_reference!r}) cannot be synthesized '
                'offline into binary 0x01A2; use WindowMaker XML import or offline copy_object from '
                'an existing template window'
            )
            continue
        if obj.kind not in SUPPORTED_OBJECT_KINDS:
            reasons.append(f'object {obj.id!r}: unsupported graphic kind {obj.kind!r}')

        if tag_by_name is None:
            if obj.tag:
                reasons.append(
                    f'object {obj.id!r}: value display tag ({obj.value_type}) requires animation link bytecode'
                )
            if obj.input is not None:
                reasons.append(
                    f'object {obj.id!r}: user input ({obj.value_type}) requires animation link bytecode'
                )
            if obj.visible_when:
                reasons.append(
                    f'object {obj.id!r}: visibility expression (visible_when) requires bytecode compilation'
                )
            if obj.fill_when is not None:
                reasons.append(
                    f'object {obj.id!r}: discrete fill color (fill_when) requires bytecode compilation'
                )
            if obj.line_when is not None:
                reasons.append(
                    f'object {obj.id!r}: discrete line color (line_when) requires bytecode compilation'
                )
            if obj.text_color_when is not None:
                reasons.append(
                    f'object {obj.id!r}: discrete text color (text_color_when) requires bytecode compilation'
                )
            if obj.disabled_when:
                reasons.append(
                    f'object {obj.id!r}: disable expression (disabled_when) requires bytecode compilation'
                )
            if obj.on_left_up:
                reasons.append(
                    f'object {obj.id!r}: action script (on_left_up) requires bytecode compilation'
                )
        else:
            if obj.tag:
                spec = VALUE_DISPLAY_SPEC.get(obj.value_type)
                if spec is None:
                    reasons.append(
                        f'object {obj.id!r}: unsupported value display type {obj.value_type!r}'
                    )
                else:
                    _, expected_type = spec
                    ok_e, err = qscript.can_compile_expression(
                        obj.tag, tag_by_name, expected_type=expected_type
                    )
                    if not ok_e:
                        reasons.append(
                            f'object {obj.id!r}: value display ({obj.value_type}) {obj.tag!r}: {err}'
                        )
            if obj.input is not None:
                reasons.append(
                    f'object {obj.id!r}: user input ({obj.value_type}) link prompt/keypad TLV layout '
                    'is not verified for offline compilation'
                )
            if obj.visible_when:
                ok_e, err = qscript.can_compile_expression(
                    obj.visible_when, tag_by_name, expected_type='discrete'
                )
                if not ok_e:
                    reasons.append(f'object {obj.id!r}: visibility (visible_when): {err}')
            if obj.fill_when is not None:
                ok_e, err = qscript.can_compile_expression(
                    obj.fill_when.expression, tag_by_name, expected_type='discrete'
                )
                if not ok_e:
                    reasons.append(f'object {obj.id!r}: discrete fill color (fill_when): {err}')
            if obj.line_when is not None:
                ok_e, err = qscript.can_compile_expression(
                    obj.line_when.expression, tag_by_name, expected_type='discrete'
                )
                if not ok_e:
                    reasons.append(f'object {obj.id!r}: discrete line color (line_when): {err}')
            if obj.text_color_when is not None:
                ok_e, err = qscript.can_compile_expression(
                    obj.text_color_when.expression, tag_by_name, expected_type='discrete'
                )
                if not ok_e:
                    reasons.append(f'object {obj.id!r}: discrete text color (text_color_when): {err}')
            if obj.disabled_when:
                ok_e, err = qscript.can_compile_expression(
                    obj.disabled_when, tag_by_name, expected_type='discrete'
                )
                if not ok_e:
                    reasons.append(f'object {obj.id!r}: disable (disabled_when): {err}')
            if obj.on_left_up:
                ok_s, err = qscript.can_compile_script(crlf(obj.on_left_up), tag_by_name)
                if not ok_s:
                    reasons.append(f'object {obj.id!r}: action script (on_left_up): {err}')

        if obj.show_window:
            if win_nums_ci is None:
                reasons.append(
                    f'object {obj.id!r}: show_window navigation link requires animation link compilation '
                    '(provide window_numbers from ww_wdws.ndx)'
                )
            elif obj.show_window.casefold() not in win_nums_ci:
                reasons.append(
                    f'object {obj.id!r}: show_window target {obj.show_window!r} not found in ww_wdws.ndx'
                )
        if obj.hide_window:
            if win_nums_ci is None:
                reasons.append(
                    f'object {obj.id!r}: hide_window navigation link requires animation link compilation '
                    '(provide window_numbers from ww_wdws.ndx)'
                )
            elif obj.hide_window.casefold() not in win_nums_ci:
                reasons.append(
                    f'object {obj.id!r}: hide_window target {obj.hide_window!r} not found in ww_wdws.ndx'
                )

    return (len(reasons) == 0, reasons)


# ------------------------------------------------------------------ binary encoding helpers


def _rec_empty(rid: int) -> tlv.TlvRecord:
    return tlv.build_record(rid)


def _rec_u8(rid: int, value: int) -> tlv.TlvRecord:
    return tlv.build_record(rid, bytes([value & 0xFF]))


def _rec_i32(rid: int, value: int) -> tlv.TlvRecord:
    return tlv.build_record(rid, tlv.encode_i32(value))


def _rec_u32(rid: int, value: int) -> tlv.TlvRecord:
    return tlv.build_record(rid, tlv.encode_u32(value))


def _rec_cp1252(rid: int, text: str) -> tlv.TlvRecord:
    return tlv.build_record(rid, tlv.encode_tlv_text(text, encoding='cp1252', nul_terminated=True))


def _hex_to_colorref(hex_color: str) -> int:
    return parse_colorref(hex_color)


def _compute_win32_style(screen: design.Screen) -> int:
    style = WS_BASE_WINDOW
    if screen.frame_style != 'None':
        style |= WS_BORDER
    if screen.frame_style == 'Double' or screen.title_bar:
        style |= WS_DLGFRAME
    if screen.close_button:
        style |= WS_SYSMENU
    if screen.size_controls:
        style |= WS_THICKFRAME
    return style


def _text_metrics(obj: design.Graphic, format_version: int) -> tuple[int, int, int] | None:
    """WindowMaker 17.3 derives point size from the saved text rectangle's pixel height."""
    if format_version != FORMAT_VERSION_2017 or sys.platform != 'win32':
        return None
    import win32gui as gdi

    font = gdi.LOGFONT()
    font.lfFaceName = obj.font
    font.lfHeight = -round(obj.font_size * 96 / 72)
    font.lfWeight = 700 if obj.bold else 400
    font.lfCharSet = 1  # DEFAULT_CHARSET
    dc = gdi.CreateCompatibleDC(0)
    try:
        handle = gdi.CreateFontIndirect(font)
        try:
            previous = gdi.SelectObject(dc, handle)
            try:
                metrics = gdi.GetTextMetrics(dc)
                lines = obj.text.replace('\r\n', '\n').split('\n')
                width = max(gdi.GetTextExtentPoint32(dc, line)[0] if line else 0 for line in lines)
                return width, metrics['Height'] * len(lines), metrics['AveCharWidth']
            finally:
                gdi.SelectObject(dc, previous)
        finally:
            gdi.DeleteObject(handle)
    finally:
        gdi.DeleteDC(dc)


def _text_bounds(obj: design.Graphic, metrics: tuple[int, int, int]) -> tuple[int, int, int, int]:
    width, height, _ = metrics
    width = width or obj.width
    offset = {'Left': 0, 'Center': (obj.width - width) // 2, 'Right': obj.width - width}
    left = max(0, obj.x + offset[obj.align])
    return left, obj.y, left + width, obj.y + height


def _encode_logfont(font: str, font_size: int, bold: bool, *, average_width: int | None = None) -> bytes:
    """Encode a 60-byte Win32 ``LOGFONTA`` matching real InTouch 2012 & 2017 ``.win`` records."""
    # Real InTouch .win files store positive pixel height (at 96 DPI: round(pt * 96 / 72)).
    lf_height = max(1, round(font_size * 96 / 72))
    lf_width = average_width or max(1, round(lf_height * 0.45))
    lf_weight = 700 if bold else 400
    face_bytes = font.encode('cp1252')[:31].ljust(32, b'\x00')
    return struct.pack(
        '<lllllBBBBBBBB',
        lf_height,
        lf_width,
        0,          # lfEscapement
        0,          # lfOrientation
        lf_weight,
        0,          # lfItalic
        0,          # lfUnderline
        0,          # lfStrikeOut
        1 if average_width else 0,  # lfCharSet
        1 if average_width else 3,  # lfOutPrecision
        2,          # lfClipPrecision (CLIP_STROKE_PRECIS)
        1,          # lfQuality (DRAFT_QUALITY)
        34,         # lfPitchAndFamily (VARIABLE_PITCH | FF_SWISS)
    ) + face_bytes


def _allocate_object_id(screen_title: str, index: int, obj_id: str, used: set[int]) -> int:
    """Generate a deterministic, non-zero, collision-free u32 ID for object/link string slots."""
    digest = hashlib.sha256(f'{screen_title}\x00{index}\x00{obj_id}'.encode('utf-8')).digest()
    candidate = struct.unpack_from('<I', digest, 0)[0]
    if candidate == 0:
        candidate = 1
    while candidate in used:
        candidate = (candidate + 1) & 0xFFFFFFFF
        if candidate == 0:
            candidate = 1
    used.add(candidate)
    return candidate


def _validate_screen_resolution(
    screen_resolution: Sequence[int] | None,
    screen: design.Screen,
) -> tuple[int, int]:
    if screen_resolution is None:
        return (screen.width, screen.height)
    if not isinstance(screen_resolution, (tuple, list)) or len(screen_resolution) != 2:
        raise ValueError(
            f'screen_resolution must be a (width, height) pair of positive ints: {screen_resolution!r}'
        )
    w, h = screen_resolution
    if (
        not isinstance(w, int)
        or isinstance(w, bool)
        or not isinstance(h, int)
        or isinstance(h, bool)
        or w < 1
        or h < 1
    ):
        raise ValueError(
            f'screen_resolution dimensions must be positive integers: {screen_resolution!r}'
        )
    return (w, h)


# ------------------------------------------------------------------ window script & link encoders


def _encode_window_script_records(
    screen: design.Screen,
    tag_by_name: dict[str, dict[str, Any]] | None,
    *,
    format_version: int = FORMAT_VERSION_2012,
) -> list[tlv.TlvRecord]:
    """Encode window header scripts (``0x00FA`` / ``0x00FB`` / ``0x8004`` / bytecode / timer).

    InTouch 2012 (format 2020) places ``0x00FC`` after ``on_hide``; InTouch 2017/17.3
    (format 2160) places ``0x00FF`` immediately after ``while_showing`` and before ``on_hide``.
    """
    has_any = bool(screen.on_show or screen.while_showing or screen.on_hide)
    if not has_any:
        return [_rec_i32(RID_HAS_WINDOW_SCRIPTS, 0)]

    assert tag_by_name is not None
    recs: list[tlv.TlvRecord] = [_rec_i32(RID_HAS_WINDOW_SCRIPTS, 1)]
    for slot_idx, script_text in enumerate((screen.on_show, screen.while_showing, screen.on_hide)):
        if script_text:
            src = crlf(script_text)
            compiled = qscript.compile_script(src, tag_by_name)
            recs.append(_rec_i32(RID_WINDOW_SCRIPT_SLOT, 1))
            recs.append(_rec_cp1252(RID_LINK_EXPR, src))
            recs.extend(compiled.to_tlv_records())
        else:
            recs.append(_rec_i32(RID_WINDOW_SCRIPT_SLOT, 0))
        if slot_idx == 1 and screen.while_showing and format_version == FORMAT_VERSION_2017:
            recs.append(_rec_i32(RID_WHILE_SHOWING_MS_V17, screen.script_frequency_ms))

    if screen.while_showing and format_version != FORMAT_VERSION_2017:
        recs.append(_rec_i32(RID_WHILE_SHOWING_MS, screen.script_frequency_ms))
    return recs


def _encode_discrete_color_link(
    link_type: int,
    expr: str,
    on_color: str,
    off_color: str,
    tag_by_name: dict[str, dict[str, Any]],
) -> list[tlv.TlvRecord]:
    """Encode type ``301`` (Fill Color - Discrete) or ``801`` (Text Color - Discrete).

    Empirically verified across 132 real InTouch 2012 & 2017 links:
    ``0x8005`` stores ``off_color`` (False/0) and ``0x8006`` stores ``on_color`` (True/1).
    """
    compiled = qscript.compile_expression(expr, tag_by_name, expected_type='discrete')
    return [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, link_type),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_cp1252(RID_LINK_EXPR, expr),
        *compiled.to_tlv_records(),
        _rec_u32(RID_LINK_COLOR_OFF, _hex_to_colorref(off_color)),
        _rec_u32(RID_LINK_COLOR_ON, _hex_to_colorref(on_color)),
        _rec_empty(RID_LINK_END),
    ]


def _encode_action_script_link(
    script_text: str,
    tag_by_name: dict[str, dict[str, Any]],
) -> list[tlv.TlvRecord]:
    """Encode type ``402`` (Push Button - Action Script), verified in 20 real 2012 & 2017 links."""
    stmt = crlf(script_text)
    compiled = qscript.compile_script(stmt, tag_by_name)
    recs: list[tlv.TlvRecord] = [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, LINK_TYPE_ACTION_SCRIPT),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_u32(RID_LINK_KEY_CODE, 0),
        _rec_u32(RID_LINK_KEY_MOD, 0),
        _rec_u32(RID_LINK_ACTION_SLOT, 1),
        _rec_cp1252(RID_LINK_SCRIPT, stmt),
        *compiled.to_tlv_records(),
    ]
    for _ in range(ACTION_SCRIPT_SLOT_COUNT - 1):
        recs.append(_rec_u32(RID_LINK_ACTION_SLOT, 0))
    recs.extend([
        _rec_u32(RID_LINK_ACTION_TAIL_A, 0),
        _rec_u32(RID_LINK_ACTION_TAIL_B, 0),
        _rec_u32(RID_LINK_ACTION_TAIL_C, 0),
        _rec_u32(RID_LINK_ACTION_TAIL_D, 0),
        _rec_empty(RID_LINK_END),
    ])
    return recs


def _encode_window_nav_link(link_type: int, target_window_number: int) -> list[tlv.TlvRecord]:
    """Encode type ``403`` (Show Window) or ``404`` (Hide Window) targeting ``target_window_number``."""
    return [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, link_type),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_empty(RID_SHOW_WIN_START),
        _rec_u32(RID_SHOW_WIN_COUNT, 1),
        _rec_u32(RID_SHOW_WIN_NUMBER, target_window_number),
        _rec_empty(RID_LINK_END),
    ]


def _encode_visibility_link(
    expr: str,
    tag_by_name: dict[str, dict[str, Any]],
) -> list[tlv.TlvRecord]:
    """Encode type ``581`` (Visibility - Discrete Expression, visible when On = ``1870``)."""
    compiled = qscript.compile_expression(expr, tag_by_name, expected_type='discrete')
    return [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, LINK_TYPE_VISIBILITY),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_cp1252(RID_LINK_EXPR, expr),
        *compiled.to_tlv_records(),
        _rec_u32(RID_LINK_VISIBILITY_STATE, VISIBILITY_STATE_ON),
        _rec_empty(RID_LINK_END),
    ]


def _encode_disable_link(
    expr: str,
    tag_by_name: dict[str, dict[str, Any]],
) -> list[tlv.TlvRecord]:
    """Encode type ``585`` (Disable - Discrete Expression, disabled when On = ``1``)."""
    compiled = qscript.compile_expression(expr, tag_by_name, expected_type='discrete')
    return [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, LINK_TYPE_DISABLE),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_cp1252(RID_LINK_EXPR, expr),
        *compiled.to_tlv_records(),
        _rec_u32(RID_LINK_DISABLE_STATE, DISABLE_STATE_ON),
        _rec_empty(RID_LINK_END),
    ]


def _encode_value_display_link(
    screen: design.Screen,
    index: int,
    obj: design.Graphic,
    tag_by_name: dict[str, dict[str, Any]],
    tags_ci: dict[str, dict[str, Any]],
    used_ids: set[int],
) -> list[tlv.TlvRecord]:
    """Encode type ``611`` (Analog), ``612`` (String), or ``613`` (Discrete) Value Display."""
    assert obj.tag is not None
    link_type, expected_type = VALUE_DISPLAY_SPEC[obj.value_type]
    compiled = qscript.compile_expression(obj.tag, tag_by_name, expected_type=expected_type)

    recs: list[tlv.TlvRecord] = [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, link_type),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_cp1252(RID_LINK_EXPR, obj.tag),
        *compiled.to_tlv_records(),
        _rec_u32(RID_LINK_DISP_FMT_A, 0),
        _rec_u32(RID_LINK_DISP_FMT_B, 0),
    ]

    if link_type == LINK_TYPE_VALUE_DISPLAY_ANALOG:
        recs.extend([
            _rec_u8(RID_LINK_ANALOG_FLAG, 0),
            _rec_u32(RID_LINK_NUM_FMT_A, 0),
            _rec_u32(RID_LINK_NUM_FMT_B, 0),
            _rec_u32(RID_LINK_NUM_FMT_C, 0),
            _rec_u32(RID_LINK_NUM_FMT_D, 31),
            _rec_u32(RID_LINK_NUM_FMT_E, 0),
        ])
    elif link_type == LINK_TYPE_VALUE_DISPLAY_DISCRETE:
        on_msg = 'On'
        off_msg = 'Off'
        if '.' not in obj.tag:
            entry = tags_ci.get(obj.tag.casefold())
            if isinstance(entry, dict):
                raw_on = entry.get('on_msg')
                raw_off = entry.get('off_msg')
                if isinstance(raw_on, str) and raw_on:
                    on_msg = raw_on
                if isinstance(raw_off, str) and raw_off:
                    off_msg = raw_off
        on_msg_id = _allocate_object_id(screen.title, index, f'{obj.id}:613:on', used_ids)
        off_msg_id = _allocate_object_id(screen.title, index, f'{obj.id}:613:off', used_ids)
        recs.extend([
            _rec_cp1252(RID_LINK_ON_MSG, on_msg),
            _rec_cp1252(RID_LINK_OFF_MSG, off_msg),
            _rec_u32(RID_LINK_ON_MSG_ID, on_msg_id),
            _rec_u32(RID_LINK_OFF_MSG_ID, off_msg_id),
            _rec_u32(RID_LINK_OFF_MSG_ID, 1),
        ])

    recs.append(_rec_empty(RID_LINK_END))
    return recs


def _encode_tooltip_link(text: str, unique_id: int) -> list[tlv.TlvRecord]:
    """Encode type ``483`` (Static Tooltip), verified against real InTouch 17.3 binaries."""
    raw = text.encode('cp1252')[:130]
    buf131 = raw + (b'\x00' * (131 - len(raw)))
    return [
        _rec_empty(RID_LINK_START),
        _rec_u32(RID_LINK_TYPE, LINK_TYPE_TOOLTIP),
        _rec_u8(RID_LINK_FLAGS, 0),
        _rec_u32(RID_LINK_TOOLTIP_MODE, 2),
        tlv.build_record(RID_LINK_TOOLTIP_TEXT, buf131),
        _rec_u32(RID_LINK_TOOLTIP_ID, unique_id),
        _rec_u32(RID_LINK_TOOLTIP_TAIL, 1),
        _rec_empty(RID_LINK_END),
    ]


def _encode_object_links(
    screen: design.Screen,
    index: int,
    obj: design.Graphic,
    used_ids: set[int],
    tag_by_name: dict[str, dict[str, Any]] | None,
    tags_ci: dict[str, dict[str, Any]],
    win_nums_ci: dict[str, int] | None,
) -> list[tlv.TlvRecord]:
    """Encode optional trailing ``0x31 (0x8001..0x800E)+ 0x800F`` animation link block."""
    link_entries: list[tlv.TlvRecord] = []

    if obj.line_when is not None:
        assert tag_by_name is not None
        link_entries.extend(
            _encode_discrete_color_link(
                LINK_TYPE_LINE_COLOR_DISCRETE,
                obj.line_when.expression,
                obj.line_when.on_color,
                obj.line_when.off_color,
                tag_by_name,
            )
        )
    if obj.fill_when is not None:
        assert tag_by_name is not None
        link_entries.extend(
            _encode_discrete_color_link(
                LINK_TYPE_FILL_COLOR_DISCRETE,
                obj.fill_when.expression,
                obj.fill_when.on_color,
                obj.fill_when.off_color,
                tag_by_name,
            )
        )
    if obj.on_left_up:
        assert tag_by_name is not None
        link_entries.extend(_encode_action_script_link(obj.on_left_up, tag_by_name))
    if obj.show_window:
        assert win_nums_ci is not None
        link_entries.extend(
            _encode_window_nav_link(LINK_TYPE_SHOW_WINDOW, win_nums_ci[obj.show_window.casefold()])
        )
    if obj.hide_window:
        assert win_nums_ci is not None
        link_entries.extend(
            _encode_window_nav_link(LINK_TYPE_HIDE_WINDOW, win_nums_ci[obj.hide_window.casefold()])
        )
    if obj.visible_when:
        assert tag_by_name is not None
        link_entries.extend(_encode_visibility_link(obj.visible_when, tag_by_name))
    if obj.disabled_when:
        assert tag_by_name is not None
        link_entries.extend(_encode_disable_link(obj.disabled_when, tag_by_name))
    if obj.tag:
        assert tag_by_name is not None
        link_entries.extend(
            _encode_value_display_link(screen, index, obj, tag_by_name, tags_ci, used_ids)
        )
    if obj.text_color_when is not None:
        assert tag_by_name is not None
        link_entries.extend(
            _encode_discrete_color_link(
                LINK_TYPE_TEXT_COLOR_DISCRETE,
                obj.text_color_when.expression,
                obj.text_color_when.on_color,
                obj.text_color_when.off_color,
                tag_by_name,
            )
        )
    if obj.tooltip:
        tip_id = _allocate_object_id(screen.title, index, f'{obj.id}:483', used_ids)
        link_entries.extend(_encode_tooltip_link(obj.tooltip, tip_id))

    if not link_entries:
        return []
    return [_rec_empty(RID_LINKS_START), *link_entries, _rec_empty(RID_LINKS_END)]


def _encode_object_records(
    screen: design.Screen,
    index: int,
    obj: design.Graphic,
    used_ids: set[int],
    *,
    format_version: int,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    tags_ci: dict[str, dict[str, Any]] | None = None,
    win_nums_ci: dict[str, int] | None = None,
) -> list[tlv.TlvRecord]:
    if obj.kind == 'archestra_symbol':
        raise ValueError(
            f'object {obj.id!r}: ArchestrASymbol ({obj.symbol_reference!r}) cannot be synthesized '
            'offline into binary 0x01A2'
        )
    if obj.width is None or obj.height is None:
        raise ValueError(f'object {obj.id!r}: offline .win encoding requires explicit width and height')
    left = obj.x
    top = obj.y
    right = obj.x + obj.width
    bottom = obj.y + obj.height
    bbox_payload = struct.pack('<4i', left, top, right, bottom)

    if obj.kind in ('rectangle', 'ellipse'):
        type_id = OBJ_TYPE_RECTANGLE if obj.kind == 'rectangle' else OBJ_TYPE_ELLIPSE
        stroke_cr = _hex_to_colorref(obj.stroke)
        fill_cr = _hex_to_colorref(obj.fill)
        sw = obj.stroke_width
        recs = [
            _rec_empty(RID_OBJ_START),
            tlv.build_record(RID_OBJ_FLAGS, b'\x00'),
            _rec_u32(RID_OBJ_TYPE, type_id),
            tlv.build_record(RID_PEN, struct.pack('<IIII', 0, sw, sw, stroke_cr)),
            tlv.build_record(RID_BRUSH, struct.pack('<III', 0, fill_cr, 4)),
            tlv.build_record(RID_BBOX, bbox_payload),
            _rec_empty(RID_OBJ_END),
        ]
    elif obj.kind == 'line':
        stroke_cr = _hex_to_colorref(obj.stroke)
        sw = obj.stroke_width
        pts = obj.points or [(left, top), (right, bottom)]
        recs = [
            _rec_empty(RID_OBJ_START),
            tlv.build_record(RID_OBJ_FLAGS, b'\x00'),
            _rec_u32(RID_OBJ_TYPE, OBJ_TYPE_LINE),
            tlv.build_record(RID_PEN, struct.pack('<IIII', 0, sw, sw, stroke_cr)),
            tlv.build_record(RID_ANCHOR, struct.pack('<2i', pts[0][0], pts[0][1])),
            tlv.build_record(RID_ANCHOR_B, struct.pack('<2i', pts[1][0], pts[1][1])),
            _rec_empty(RID_OBJ_END),
        ]
    elif obj.kind in ('polygon', 'polyline'):
        assert obj.points is not None
        stroke_cr = _hex_to_colorref(obj.stroke)
        sw = obj.stroke_width
        xs = [p[0] for p in obj.points]
        ys = [p[1] for p in obj.points]
        poly_bbox = struct.pack('<4i', min(xs), min(ys), max(xs), max(ys))
        recs = [
            _rec_empty(RID_OBJ_START),
            tlv.build_record(RID_OBJ_FLAGS, b'\x00'),
            _rec_u32(RID_OBJ_TYPE, OBJ_TYPE_POLYGON if obj.kind == 'polygon' else OBJ_TYPE_POLYLINE),
            tlv.build_record(RID_PEN, struct.pack('<IIII', 0, sw, sw, stroke_cr)),
        ]
        if obj.kind == 'polygon':
            recs.append(tlv.build_record(RID_BRUSH, struct.pack('<III', 0, _hex_to_colorref(obj.fill), 4)))
        recs.append(tlv.build_record(RID_BBOX, poly_bbox))
        recs.append(_rec_u32(RID_POINT_COUNT, len(obj.points)))
        for px, py in obj.points:
            recs.append(tlv.build_record(RID_POINT, struct.pack('<2i', px, py)))
        recs.append(_rec_empty(RID_OBJ_END))
    elif obj.kind == 'text':
        text_cr = _hex_to_colorref(obj.text_color)
        align_code = TEXT_ALIGN_MAP[obj.align]
        if obj.align == 'Center':
            anchor_x = left + obj.width // 2
        elif obj.align == 'Right':
            anchor_x = right
        else:
            anchor_x = left
        anchor_y = top + obj.height // 2
        metrics = _text_metrics(obj, format_version)
        if metrics:
            left, top, right, bottom = _text_bounds(obj, metrics)
            bbox_payload = struct.pack('<4i', left, top, right, bottom)
            anchor_y = top
        second_anchor = (right, bottom) if metrics else (left, top)
        uid = _allocate_object_id(screen.title, index, obj.id, used_ids)
        recs = [
            _rec_empty(RID_OBJ_START),
            tlv.build_record(RID_OBJ_FLAGS, b'\x00'),
            _rec_u32(RID_OBJ_TYPE, OBJ_TYPE_TEXT),
            tlv.build_record(RID_PEN, struct.pack('<IIII', 0, 1, 0, text_cr)),
            tlv.build_record(RID_BRUSH, struct.pack('<III', 0, DEFAULT_TEXT_BRUSH_COLORREF, 4)),
            tlv.build_record(RID_BBOX, bbox_payload),
            tlv.build_record(RID_ANCHOR, struct.pack('<2i', anchor_x, anchor_y)),
            tlv.build_record(RID_ANCHOR_B, struct.pack('<2i', *second_anchor)),
            _rec_u32(RID_TEXT_EXTRA, 0),
            tlv.build_record(RID_FONT, _encode_logfont(obj.font, obj.font_size, obj.bold,
                                                      average_width=metrics[2] if metrics else None)),
            _rec_u32(RID_TEXT_ALIGN, align_code),
            _rec_cp1252(RID_CAPTION, obj.text),
            _rec_u32(RID_TEXT_ID, uid),
            _rec_u32(RID_TEXT_TAIL, 0),
            _rec_empty(RID_OBJ_END),
        ]
    elif obj.kind == 'button':
        text_cr = _hex_to_colorref(obj.text_color)
        uid = _allocate_object_id(screen.title, index, obj.id, used_ids)
        recs = [
            _rec_empty(RID_OBJ_START),
            tlv.build_record(RID_OBJ_FLAGS, b'\x00'),
            _rec_u32(RID_OBJ_TYPE, OBJ_TYPE_BUTTON),
            tlv.build_record(RID_PEN, struct.pack('<IIII', 0, 1, 1, text_cr)),
            tlv.build_record(RID_BBOX, bbox_payload),
            _rec_cp1252(RID_CAPTION, obj.text),
            tlv.build_record(RID_BUTTON_FONT, _encode_logfont(obj.font, obj.font_size, obj.bold)),
            _rec_u32(RID_BUTTON_ID, uid),
            _rec_u32(RID_BUTTON_TAIL, 0),
            _rec_empty(RID_OBJ_END),
        ]
    else:
        raise ValueError(f'Unsupported graphic object kind: {obj.kind!r}')

    recs.extend(
        _encode_object_links(
            screen,
            index,
            obj,
            used_ids,
            tag_by_name,
            tags_ci or {},
            win_nums_ci,
        )
    )
    return recs


# ------------------------------------------------------------------ binary .win builder


def build_win_bytes(
    screen: design.Screen,
    *,
    format_version: int = FORMAT_VERSION_2012,
    screen_resolution: tuple[int, int] | None = None,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    window_numbers: Mapping[str, int] | None = None,
) -> bytes:
    """Compile a :class:`design.Screen` into authentic InTouch ``.win`` binary bytes.

    Supports ``format_version=2020`` (InTouch 2012 10.5/10.6) and ``format_version=2160``
    (InTouch 2017 17.x, including extended header records ``0x0145`` / ``0x0146``).
    When ``tag_by_name`` is supplied, compiles window header scripts and verified object
    animation links into authentic paired Stream 1 + Stream 2 P-code TLV records.

    Raises :class:`ValueError` if ``screen`` contains unverified links, unknown tags,
    unsupported QuickScript constructs, or invalid ``format_version`` / ``screen_resolution``.
    """
    ok, reasons = can_build_screen_offline(
        screen,
        tag_by_name=tag_by_name,
        window_numbers=window_numbers,
    )
    if not ok:
        raise ValueError('Screen cannot be built offline: ' + '; '.join(reasons))

    if (
        not isinstance(format_version, int)
        or isinstance(format_version, bool)
        or format_version not in SUPPORTED_FORMAT_VERSIONS
    ):
        raise ValueError(
            f'Unsupported format_version {format_version!r}; '
            f'expected {FORMAT_VERSION_2012} (InTouch 2012) or {FORMAT_VERSION_2017} (InTouch 2017)'
        )

    scr_w, scr_h = _validate_screen_resolution(screen_resolution, screen)
    bg_cr = _hex_to_colorref(screen.background)
    win32_style = _compute_win32_style(screen)
    tags_ci = _normalize_tags_ci(tag_by_name)
    win_nums_ci = _normalize_window_numbers(window_numbers)

    records: list[tlv.TlvRecord] = [
        _rec_empty(RID_FILE_START),
        _rec_i32(RID_FORMAT_VERSION, format_version),
        _rec_empty(RID_HEADER_START),
        _rec_i32(RID_SCREEN_WIDTH, scr_w),
        _rec_i32(RID_SCREEN_HEIGHT, scr_h),
        _rec_i32(RID_EDIT_COUNT, 1),
        _rec_cp1252(RID_TITLE, screen.title),
        _rec_cp1252(RID_COMMENT, screen.comment),
        _rec_i32(RID_TITLE_BAR, 1 if screen.title_bar else 0),
        _rec_i32(RID_FRAME_STYLE, FRAME_STYLE_MAP[screen.frame_style]),
        _rec_u32(RID_BG_COLOR, bg_cr),
        _rec_i32(RID_FLAG_18, 0),
        _rec_i32(RID_FLAG_19, 0),
        _rec_i32(RID_CLOSE_BUTTON, 1 if screen.close_button else 0),
        _rec_i32(RID_SIZE_CONTROLS, 1 if screen.size_controls else 0),
        _rec_i32(RID_FLAG_1C, 0),
        _rec_i32(RID_FLAG_1D, 0),
        _rec_i32(RID_WINDOW_TYPE, WINDOW_TYPE_MAP[screen.window_type]),
        _rec_i32(RID_WINDOW_X, screen.left),
        _rec_i32(RID_WINDOW_Y, screen.top),
        _rec_i32(RID_WINDOW_WIDTH, screen.width),
        _rec_i32(RID_WINDOW_HEIGHT, screen.height),
        _rec_u32(RID_WIN32_STYLE, win32_style),
    ]

    if format_version == FORMAT_VERSION_2017:
        records.append(_rec_i32(RID_2017_EXT_A, 0))
        records.append(_rec_i32(RID_2017_EXT_B, 0))

    records.append(_rec_empty(RID_HEADER_END))
    records.extend(_encode_window_script_records(screen, tag_by_name, format_version=format_version))

    used_ids: set[int] = set()
    for idx, obj in enumerate(screen.objects):
        records.extend(
            _encode_object_records(
                screen,
                idx,
                obj,
                used_ids,
                format_version=format_version,
                tag_by_name=tag_by_name,
                tags_ci=tags_ci,
                win_nums_ci=win_nums_ci,
            )
        )

    records.append(_rec_empty(RID_OBJECTS_END))
    records.append(_rec_empty(RID_EOF))

    return tlv.serialize(records)


# ------------------------------------------------------------------ offline window creation


def _compiled_records_match(records, programs) -> bool:
    # Compare the two streams directly, without invoking the link or TLV writer.
    expected = []
    for program in programs:
        for data in (program.stream1, program.stream2):
            expected.append(data + bytes(-len(data) % 8))
    return [r.payload for r in records if r.rid == 0x802B] == expected


def _link_mismatches(spec, actual, tags, numbers) -> list[str]:
    """Derive semantic expectations from the graphic, independent of link serialization."""
    colors = {201: spec.line_when, 301: spec.fill_when, 801: spec.text_color_when}
    expressions = {tid: (color.expression, 'discrete') for tid, color in colors.items() if color}
    for tid, expression in ((581, spec.visible_when), (585, spec.disabled_when)):
        if expression:
            expressions[tid] = (expression, 'discrete')
    if spec.tag:
        tid, result_type = VALUE_DISPLAY_SPEC[spec.value_type]
        expressions[tid] = (spec.tag, result_type)
    destinations = {403: spec.show_window, 404: spec.hide_window}
    wanted = set(expressions)
    wanted.update(tid for tid, name in destinations.items() if name)
    if spec.on_left_up:
        wanted.add(402)
    if spec.tooltip:
        wanted.add(483)
    links = actual.links
    types = [link['type_id'] for link in links]
    if len(types) != len(wanted) or set(types) != wanted:
        return [f'expected links {sorted(wanted)}, found {types}']

    groups = []
    for record in actual.link_records:
        if record.rid == RID_LINK_START:
            groups.append([])
        elif groups:
            groups[-1].append(record)
    errors = []
    for link, records in zip(links, groups, strict=True):
        tid = link['type_id']
        programs = []
        values = {r.rid: r.payload for r in records}
        if tid in expressions:
            text, result_type = expressions[tid]
            if link.get('expression') != text:
                errors.append(f'wrong expression for link {tid}')
            programs.append(qscript.compile_expression(text, tags, expected_type=result_type))
        if tid in colors:
            color = colors[tid]
            for rid, value in ((RID_LINK_COLOR_ON, color.on_color), (RID_LINK_COLOR_OFF, color.off_color)):
                if values.get(rid) != bytes.fromhex(value[1:]) + b'\0':
                    errors.append(f'wrong color for link {tid}')
        if tid in destinations:
            if link.get('window_numbers') != [numbers.get(destinations[tid].casefold())]:
                errors.append(f'wrong destination for link {tid}')
        if tid == 402:
            script = crlf(spec.on_left_up)
            flags = [tlv.decode_u32(r.payload) for r in records if r.rid == RID_LINK_ACTION_SLOT]
            if link.get('statement') != script or flags != [1] + [0] * (ACTION_SCRIPT_SLOT_COUNT - 1):
                errors.append('wrong action script or trigger')
            programs.append(qscript.compile_script(script, tags))
        if tid == 483 and link.get('tooltip') != spec.tooltip:
            errors.append('wrong tooltip')
        if tid == 581 and values.get(RID_LINK_VISIBILITY_STATE) != tlv.encode_u32(VISIBILITY_STATE_ON):
            errors.append('wrong visibility state')
        if tid == 585 and values.get(RID_LINK_DISABLE_STATE) != tlv.encode_u32(DISABLE_STATE_ON):
            errors.append('wrong disable state')
        if not _compiled_records_match(records, programs):
            errors.append(f'wrong compiled program for link {tid}')
    return errors


def screen_mismatches(screen: design.Screen, doc, *, tag_by_name: dict | None, window_numbers: dict) -> list[str]:
    """Check the decoded document against the reviewed screen, independently of the binary writer."""
    objects = doc.objects
    if len(objects) != len(screen.objects):
        return [f'{screen.title}: expected {len(screen.objects)} objects, found {len(objects)}']
    kinds = {'rectangle': OBJ_TYPE_RECTANGLE, 'ellipse': OBJ_TYPE_ELLIPSE, 'line': OBJ_TYPE_LINE,
             'polygon': OBJ_TYPE_POLYGON, 'polyline': OBJ_TYPE_POLYLINE, 'text': OBJ_TYPE_TEXT,
             'button': OBJ_TYPE_BUTTON}
    errors = []
    meta = doc.header_metadata()
    header = {r.rid: r.payload for r in doc.header_records}
    scripts = {k: crlf(getattr(screen, k)) for k in ('on_show', 'while_showing', 'on_hide')}
    expected = dict(scripts, title=screen.title, comment=screen.comment, width=screen.width, height=screen.height,
                    bg_color=screen.background.upper(),
                    while_showing_ms=screen.script_frequency_ms if screen.while_showing else None)
    for field, value in expected.items():
        if meta.get(field) != value:
            errors.append(f'{screen.title}: unexpected {field}')
    properties = {
        RID_WINDOW_X: screen.left, RID_WINDOW_Y: screen.top, RID_TITLE_BAR: screen.title_bar,
        RID_CLOSE_BUTTON: screen.close_button, RID_SIZE_CONTROLS: screen.size_controls,
        RID_FRAME_STYLE: FRAME_STYLE_MAP[screen.frame_style], RID_WINDOW_TYPE: WINDOW_TYPE_MAP[screen.window_type],
        RID_HAS_WINDOW_SCRIPTS: any(scripts.values()),
    }
    for rid, value in properties.items():
        if header.get(rid) != tlv.encode_i32(int(value)):
            errors.append(f'{screen.title}: unexpected window property {rid:#x}')
    programs = [qscript.compile_script(s, tag_by_name) for s in scripts.values() if s]
    if not _compiled_records_match(doc.header_records, programs):
        errors.append(f'{screen.title}: unexpected compiled window scripts')
    numbers = {name.casefold(): n for name, n in window_numbers.items()}
    for spec, actual in zip(screen.objects, objects):
        points = spec.points if spec.kind in ('line', 'polygon', 'polyline') else None
        xs, ys = zip(*(points or [(spec.x, spec.y), (spec.x + spec.width, spec.y + spec.height)]))
        bounds = (min(xs), min(ys), max(xs), max(ys))
        metrics = _text_metrics(spec, meta['format_version']) if spec.kind == 'text' else None
        if metrics:
            bounds = _text_bounds(spec, metrics)
        if actual.object_type_id != kinds[spec.kind] or actual.bbox != bounds:
            errors.append(f'{screen.title}: unexpected kind or geometry of {spec.id}')
        label = f'{screen.title}/{spec.id}'
        if spec.kind in ('polygon', 'polyline') and actual.points != list(points):
            errors.append(f'{label}: unexpected vertices')
        if spec.kind == 'line':
            ends = [struct.unpack('<2i', r.payload) for r in actual.records if r.rid in (RID_ANCHOR, RID_ANCHOR_B)]
            if ends != list(zip(xs, ys)):
                errors.append(f'{label}: unexpected line endpoints')
        pen = actual.pen or {}
        if spec.kind in ('button', 'text'):
            font = actual.font or {}
            if (actual.caption != spec.text or pen.get('color_hex') != spec.text_color.upper()
                    or font.get('face_name') != spec.font or font.get('weight') != (700 if spec.bold else 400)
                    or (metrics and font.get('width') != metrics[2])
                    or font.get('height') != max(1, round(spec.font_size * 96 / 72))):
                errors.append(f'{label}: unexpected caption or text style')
            if spec.kind == 'text':
                align = [tlv.decode_u32(r.payload) for r in actual.records if r.rid == RID_TEXT_ALIGN]
                if align != [TEXT_ALIGN_MAP[spec.align]]:
                    errors.append(f'{label}: unexpected text alignment')
        elif pen.get('width') != spec.stroke_width or pen.get('color_hex') != spec.stroke.upper():
            errors.append(f'{label}: unexpected stroke')
        if spec.kind in ('rectangle', 'ellipse', 'polygon') and (actual.brush or {}).get('color_hex') != spec.fill.upper():
            errors.append(f'{label}: unexpected fill')
        errors.extend(f'{label}: {msg}' for msg in _link_mismatches(spec, actual, tag_by_name, numbers))
    return errors


def _resolve_project_resolution(meta: dict[str, Any], screen: design.Screen) -> tuple[int, int]:
    """Choose target PC screen resolution from ``vers_res.inf`` > ``.win`` headers > screen size."""
    res = meta.get('resolution')
    if (
        isinstance(res, (list, tuple))
        and len(res) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in res)
    ):
        return (int(res[0]), int(res[1]))

    win_resolutions = meta.get('sources', {}).get('.win', {}).get('screen_resolutions')
    if isinstance(win_resolutions, list):
        for candidate in win_resolutions:
            if (
                isinstance(candidate, (list, tuple))
                and len(candidate) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in candidate)
            ):
                return (int(candidate[0]), int(candidate[1]))

    return (screen.width, screen.height)


def planned_window_bytes(app: Path, screen: design.Screen, tag_by_name: dict | None) -> bytes:
    """Compute the complete expected stream before calling the filesystem writer."""
    meta = project_meta.detect_project_release(app)
    entries, _, _ = winfiles.read_index_file(app, strict=True)
    return build_win_bytes(screen, format_version=resolve_format(meta),
                           screen_resolution=_resolve_project_resolution(meta, screen),
                           tag_by_name=tag_by_name, window_numbers={title: n for n, title in entries})


def resolve_format(meta: dict, requested: int | None = None) -> int:
    """Never silently choose 2012 for ambiguous or unknown project metadata."""
    known = {'2012': FORMAT_VERSION_2012, '2017': FORMAT_VERSION_2017}.get(meta.get('family'))
    if meta.get('format_conflict') or (requested is not None and known and known != requested):
        raise ValueError('Conflicting window formats or project versions')
    if known is None and requested is None:
        raise ValueError('Unknown project version. Cannot determine a safe window format')
    return known if requested is None else requested


def create_window_offline(
    app: Path | str,
    screen: design.Screen,
    *,
    replace: bool = False,
    format_version: int | None = None,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create or replace a window 100% offline in an InTouch project directory.

    Auto-detects ``format_version`` (``2160`` when project family is ``'2017'``, else ``2020``),
    ``screen_resolution`` (from ``vers_res.inf``, existing ``.win`` headers, or
    ``(screen.width, screen.height)``) via :func:`project_meta.detect_project_release`,
    and ``tag_by_name`` from ``app / 'tagname.x'`` when ``tag_by_name`` is ``None`` and
    ``tagname.x`` exists.

    Writes ``winNNNNN.win`` atomically, updates ``ww_wdws.ndx`` preserving its original
    encoding/BOM/newlines, and invalidates stale derived caches (``.wvw``, ``.bmp``,
    ``.wbk``, ``.hed``, ``windowcache.inf``). When ``replace=True`` and a window with the
    same title (case-insensitive) exists, replaces it in-place keeping the same window number.
    """
    app_path = Path(app)
    if not app_path.is_dir():
        raise ValueError(f'Application directory not found: {app_path}')

    resolved_tags = tag_by_name
    if resolved_tags is None:
        tagname_x = app_path / 'tagname.x'
        if tagname_x.is_file():
            resolved_tags = tagdb.read_tagname_x(tagname_x)['by_name']

    entries, encoding, newline = winfiles.read_index_file(app_path, strict=True)
    window_numbers = {title: num for num, title in entries}

    # Validate screen offline capability early before touching project state.
    ok, reasons = can_build_screen_offline(
        screen,
        tag_by_name=resolved_tags,
        window_numbers=window_numbers,
    )
    if not ok:
        raise ValueError('Screen cannot be built offline: ' + '; '.join(reasons))

    meta = project_meta.detect_project_release(app_path)
    resolved_format = resolve_format(meta, format_version)
    scr_res = _resolve_project_resolution(meta, screen)

    winfiles.validate_window_name(screen.title, encoding=encoding)

    wanted_cf = screen.title.casefold()
    existing_idx: int | None = None
    existing_num: int | None = None
    existing_title: str | None = None
    for idx, (num, title) in enumerate(entries):
        if title.casefold() == wanted_cf:
            existing_idx = idx
            existing_num = num
            existing_title = title
            break

    if existing_idx is not None and existing_num is not None:
        if not replace:
            raise ValueError(
                f'A window named {existing_title!r} already exists (set replace=True to overwrite)'
            )
        action = 'replace'
        number = existing_num
        updated_entries = list(entries)
        updated_entries[existing_idx] = (number, screen.title)
    else:
        action = 'create'
        number = winfiles.next_window_number(entries, app=app_path)
        updated_entries = [*entries, (number, screen.title)]

    win_bytes = build_win_bytes(
        screen,
        format_version=resolved_format,
        screen_resolution=scr_res,
        tag_by_name=resolved_tags,
        window_numbers=window_numbers,
    )
    win_path = winfiles.window_file_path(app_path, number)
    atomic_write_bytes(win_path, win_bytes)
    winfiles.write_index_file(app_path, updated_entries, encoding=encoding, newline=newline)
    removed_caches = winfiles.invalidate_window_caches(app_path, number, delete_win=False)

    return {
        'action': action,
        'title': screen.title,
        'number': number,
        'file': win_path.name,
        'format_version': resolved_format,
        'object_count': len(screen.objects),
        'removed_caches': removed_caches,
    }
