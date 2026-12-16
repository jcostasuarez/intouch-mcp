"""100% Offline ``.win`` object parser, report generator, SVG renderer, and lossless editor.

Supports InTouch 2012 (10.5/10.6, format 2020) and InTouch 2017 (17.x, format 2160)
binary ``.win`` window files without launching WindowMaker, DBDump, DBLoad, or UAC.

Binary container format:
* Standard little-endian TLV records ``[total_size: u32][rid: u32][count: u32][body]``
  (parsed via :mod:`windowsmaker_mcp.tlv`) PLUS two verified inline binary escapes:
  1. Immediately after ``rid=0x00D0`` (``<I`` length), ``dib_len`` raw bytes of an
     inline Win32 DIB (``BITMAPINFOHEADER`` + palette/masks + pixel data).
  2. Immediately after ``rid=0x00E2`` (``'ocxgot'``, ``'wc'``, ``'wzalmobj'``, ...),
     when followed by magic ``0xABCD1235`` (``<I``), an inline GOT blob
     ``[magic: u32][payload_size: u32][payload: payload_size bytes]``.
* Object framing:
  * ``0x2A .. 0x2F``: standard object
  * ``0x2B .. 0x2E``: Group / Cell container (recursive children)
  * ``0x2C .. 0x30``: SmartSymbol / nested symbol container (recursive children)
  * Optional trailing animation link block ``0x31 (0x8001 .. 0x800E)* 0x800F``
    immediately following the object's closing marker.
  * ``0x33`` end-of-objects marker, followed by ``0x00`` EOF sentinel.

Every parsed token retains its exact raw bytes so ``serialize_win(parse_win(data)) == data``
holds 100% byte-for-byte on real InTouch 2012 and 2017 ``.win`` files.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
import hashlib
import html as html_mod
import json
import math
from pathlib import Path
import re
import struct
from typing import Any
from xml.sax.saxutils import escape as xml_escape, quoteattr as xml_quoteattr

from .common import (
    QSCRIPT_PROTECTED_RE,
    atomic_write_bytes,
    color_hex_to_rgb_str,
    colorref_to_hex,
    parse_colorref,
    read_window_index,
)
from . import project_meta, tlv, winfiles

# ------------------------------------------------------------------ binary format constants

GOT_MAGIC = 0xABCD1235

# Header record IDs
RID_TITLE = 0x0013
RID_COMMENT = 0x0014
RID_BG_COLOR = 0x0017
RID_WIN_WIDTH = 0x0021
RID_WIN_HEIGHT = 0x0022
RID_FORMAT_VERSION = 0x003C
RID_SCREEN_WIDTH = 0x003D
RID_SCREEN_HEIGHT = 0x003E
RID_SCRIPT_FLAG = 0x00FB
RID_WHILE_SHOWING_MS = 0x00FC
RID_WHILE_SHOWING_MS_V17 = 0x00FF

# Object framing record IDs
RID_OBJ_START = 0x002A
RID_OBJ_END = 0x002F
RID_GROUP_START = 0x002B
RID_GROUP_END = 0x002E
RID_SYMBOL_START = 0x002C
RID_SYMBOL_END = 0x0030
RID_LINKS_START = 0x0031
RID_OBJECTS_END = 0x0033
RID_EOF = 0x0000

OPEN_TO_CLOSE: dict[int, int] = {
    RID_OBJ_START: RID_OBJ_END,
    RID_GROUP_START: RID_GROUP_END,
    RID_SYMBOL_START: RID_SYMBOL_END,
}
CLOSE_RIDS = frozenset(OPEN_TO_CLOSE.values())
OPEN_RIDS = frozenset(OPEN_TO_CLOSE.keys())

# Object property record IDs
RID_FONT = 0x0023
RID_TEXT_ALIGN = 0x0024
RID_CAPTION = 0x0025
RID_POINT_COUNT = 0x0026
RID_POINT = 0x0027
RID_ROUND_RX = 0x0028
RID_ROUND_RY = 0x0029
RID_OBJ_TYPE = 0x002D
RID_PEN = 0x0035
RID_BRUSH = 0x0036
RID_BBOX = 0x0037
RID_POINT_A = 0x0038
RID_POINT_B = 0x0039
RID_OBJ_FLAGS = 0x003F
RID_DIB_LEN = 0x00D0
RID_CONTROL_START = 0x00E1
RID_CONTROL_KIND = 0x00E2
RID_CONTROL_META = 0x00E3
RID_BUTTON_FONT = 0x013C
RID_OBJ_ID_A = 0x0140
RID_OBJ_ID_B = 0x0141
RID_ARCHESTRA_MARKER = 0x01A0
RID_ARCHESTRA_LEN = 0x01A1
RID_ARCHESTRA_DATA = 0x01A2

# Wizard / SmartSymbol (object types 19 / 20) property record IDs
RID_WIZARD_HEADER = 0x0111
RID_WIZARD_PROP = 0x0112
RID_WIZARD_PROPS_END = 0x0113
RID_WIZARD_PROP_DATA = 0x0114
RID_WIZARD_BBOX = 0x0115
RID_WIZARD_PROP_EXPR = 0x0117

# RealTimeTrend (object type 14) property record IDs
RID_RT_TREND_BG_COLOR = 0x0043
RID_RT_TREND_BORDER_COLOR = 0x0044
RID_RT_TREND_GRID_COLORS = (0x0051, 0x0052, 0x0053, 0x0054)
RID_RT_TREND_H_DIVS = 0x0055
RID_RT_TREND_V_DIVS = 0x0058
RID_RT_TREND_MIN_RANGE = 0x005E
RID_RT_TREND_MAX_RANGE = 0x005F
RID_RT_TREND_PEN_ENABLED = 0x0098
RID_RT_TREND_PEN_WIDTH = 0x005C
RID_RT_TREND_PEN_COLOR = 0x005D
RID_RT_TREND_FONT = 0x00E6

# HistTrend (object type 16) property record IDs (empirically verified in live InTouch 17.3 WindowViewer)
RID_TREND_BORDER_COLOR = 0x00A7  # Outer chart border color
RID_TREND_BG_COLOR = 0x00A8      # Interior chart plot background color
RID_TREND_GRID_COLORS = (0x00B5, 0x00B6, 0x00B7, 0x00B8)
RID_TREND_H_DIVS = 0x00B9
RID_TREND_V_DIVS = 0x00BC
RID_TREND_PEN_WIDTH = 0x00C0
RID_TREND_PEN_COLOR = 0x00C1

# ActiveX / WinControl inline GOT blob offsets (relative to payload after 8B [magic][payload_size])
GOT_RECT16_OFFSET = 0x4A
GOT_NAME_OFFSET = 0x5A
GOT_OCX_ITEM_MARKER = b'COcxItem'
GOT_CLSID_OFFSET = 0xF9
OLE2_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'

# wztrend 0x0114 allPens fixed layout: 8 slots x 117B NUL-padded CP1252 (wizard dialog cache)
WZTREND_ALLPENS_SLOTS = 8
WZTREND_ALLPENS_SLOT_SIZE = 117
WZTREND_ALLPENS_SIZE = WZTREND_ALLPENS_SLOTS * WZTREND_ALLPENS_SLOT_SIZE

# Animation link record IDs
RID_LINK_START = 0x8001
RID_LINK_TYPE = 0x8002
RID_LINK_FLAGS = 0x8003
RID_LINK_EXPR = 0x8004
RID_VISIBILITY_STATE = 0x8007
RID_LINK_TAG = 0x8009
RID_LINK_SCRIPT = 0x800D
RID_LINK_END = 0x800E
RID_LINKS_END = 0x800F
VISIBILITY_VISIBLE_ON = 0x074E   # Visible State: On  (visible when expression is True)
VISIBILITY_VISIBLE_OFF = 0x074F  # Visible State: Off (visible when expression is False)
RID_DIRECT_TAG_ID = 0x802A
RID_BYTECODE_B = 0x802B
RID_BYTECODE_C = 0x802C
RID_BYTECODE_D = 0x802D
RID_ACTION_SLOT_FLAG = 0x803C
RID_TOOLTIP = 0x803E
RID_SHOW_GRAPHIC_START = 0xA000
RID_SHOW_GRAPHIC_COUNT = 0xA001
RID_SHOW_GRAPHIC_EXTRA = 0xA002
RID_SHOW_GRAPHIC_WIN = 0xA003

OBJECT_TYPES: dict[int, str] = {
    2: 'Bitmap',
    3: 'Ellipse',
    4: 'Group',
    5: 'Line',
    6: 'HVLine',
    7: 'Polygon',
    8: 'Polyline',
    9: 'Rectangle',
    10: 'RoundRect',
    12: 'Cell',
    13: 'Text',
    14: 'RealTimeTrend',
    16: 'HistTrend',
    17: 'Button',
    18: 'WinControl',
    19: 'SmartSymbol',
    20: 'SmartSymbol',
    21: 'ActiveX',
    24: 'ArchestrASymbol',
}

LINK_TYPES: dict[int, str] = {
    201: 'Line Color - Discrete Expression',
    202: 'Line Color - Analog Expression',
    203: 'Line Color - Discrete Alarm',
    204: 'Line Color - Analog Alarm',
    301: 'Fill Color - Discrete Expression',
    302: 'Fill Color - Analog Expression',
    303: 'Fill Color - Discrete Alarm',
    304: 'Fill Color - Analog Alarm',
    401: 'Touch Pushbuttons - Discrete Value',
    402: 'Push Button - Action Script',
    403: 'Touch Pushbuttons - Show Window',
    404: 'Touch Pushbuttons - Hide Window',
    483: 'Tooltip',
    501: 'Location - Horizontal',
    502: 'Location - Vertical',
    511: 'Object Size - Width',
    512: 'Object Size - Height',
    531: 'Percent Fill - Vertical',
    551: 'Percent Fill - Horizontal',
    571: 'Orientation',
    581: 'Visibility - Discrete Expression',
    583: 'Blink',
    585: 'Disable - Discrete Expression',
    607: 'User Inputs - Discrete',
    608: 'User Inputs - Analog',
    609: 'User Inputs - String',
    611: 'Value Display - Analog',
    612: 'Value Display - String',
    613: 'Value Display - Discrete',
    701: 'Slider - Horizontal',
    702: 'Slider - Vertical',
    801: 'Text Color - Discrete Expression',
    802: 'Text Color - Analog Expression',
    803: 'Text Color - Discrete Alarm',
    804: 'Text Color - Analog Alarm',
}

# Empirically verified expected P-code result types per 0x8002 link type ID.
LINK_EXPECTED_TYPES: dict[int, str] = {
    201: 'discrete',  # Line Color - Discrete Expression
    202: 'real',      # Line Color - Analog Expression
    301: 'discrete',  # Fill Color - Discrete Expression
    302: 'real',      # Fill Color - Analog Expression
    501: 'real',      # Location - Horizontal
    502: 'real',      # Location - Vertical
    511: 'real',      # Object Size - Width
    512: 'real',      # Object Size - Height
    531: 'real',      # Percent Fill - Vertical
    551: 'real',      # Percent Fill - Horizontal
    571: 'real',      # Orientation
    581: 'discrete',  # Visibility - Discrete Expression
    583: 'discrete',  # Blink
    585: 'discrete',  # Disable - Discrete Expression
    611: 'real',      # Value Display - Analog
    612: 'message',   # Value Display - String
    613: 'discrete',  # Value Display - Discrete
    701: 'real',      # Slider - Horizontal
    702: 'real',      # Slider - Vertical
    801: 'discrete',  # Text Color - Discrete Expression
    802: 'real',      # Text Color - Analog Expression
}

# Link types that bind directly to a single tag via 0x8009 (tagname) + 0x802A (u32 tag_id).
DIRECT_TAG_LINK_TYPES: frozenset[int] = frozenset({
    203, 204, 303, 304, 401, 607, 608, 609, 803, 804,
})

# Shorthand link-kind aliases accepted by set_link_expression alongside integer IDs and full LINK_TYPES names.
LINK_KIND_ALIASES: dict[str, int] = {
    'line_color_discrete': 201,
    'line_color_analog': 202,
    'line_color_discrete_alarm': 203,
    'line_color_analog_alarm': 204,
    'fill_color_discrete': 301,
    'fill_color_analog': 302,
    'fill_color_discrete_alarm': 303,
    'fill_color_analog_alarm': 304,
    'discrete_value': 401,
    'touch_discrete': 401,
    'action_script': 402,
    'action': 402,
    'show_window': 403,
    'hide_window': 404,
    'location_horizontal': 501,
    'location_vertical': 502,
    'size_width': 511,
    'size_height': 512,
    'percent_fill_vertical': 531,
    'percent_fill_horizontal': 551,
    'orientation': 571,
    'visibility': 581,
    'blink': 583,
    'disable': 585,
    'user_input_discrete': 607,
    'user_input_analog': 608,
    'user_input_string': 609,
    'value_display_analog': 611,
    'value_display_string': 612,
    'value_display_discrete': 613,
    'slider_horizontal': 701,
    'slider_vertical': 702,
    'text_color_discrete': 801,
    'text_color_analog': 802,
    'text_color_discrete_alarm': 803,
    'text_color_analog_alarm': 804,
}

# Canonical 0x803C trigger-slot indices inside Push Button - Action Script (type 402).
ACTION_SCRIPT_TRIGGER_NAMES: tuple[str, ...] = (
    'on_left_click',
    'while_left_down',
    'on_left_up',
    'on_right_click',
    'while_right_down',
    'on_right_up',
    'on_center_click',
    'while_center_down',
    'on_center_up',
    'on_left_double_click',
    'on_right_double_click',
    'on_center_double_click',
    'on_key_down',
)

ACTION_SCRIPT_TRIGGERS: dict[str, int] = {
    **{name: idx for idx, name in enumerate(ACTION_SCRIPT_TRIGGER_NAMES)},
    'on_left_click_key_down': 0,
    'on left click/key down': 0,
    'while_left_key_down': 1,
    'while left/key down': 1,
    'on_left_key_up': 2,
    'on left/key up': 2,
    'on right click': 3,
    'while right down': 4,
    'on right up': 5,
    'on center click': 6,
    'while center down': 7,
    'on center up': 8,
    'on left double click': 9,
    'on right double click': 10,
    'on center double click': 11,
}

_LINK_NAME_TO_ID: dict[str, int] = {name.casefold(): tid for tid, name in LINK_TYPES.items()}


def resolve_link_type_id(selector: int | str) -> int | None:
    """Resolve an integer ID, shorthand alias, or full ``LINK_TYPES`` name to a ``0x8002`` type ID."""
    if isinstance(selector, bool):
        return None
    if isinstance(selector, int):
        return selector if selector > 0 else None
    if not isinstance(selector, str):
        return None
    raw = selector.strip()
    if not raw:
        return None
    cf = raw.casefold()
    if cf in LINK_KIND_ALIASES:
        return LINK_KIND_ALIASES[cf]
    if cf in _LINK_NAME_TO_ID:
        return _LINK_NAME_TO_ID[cf]
    norm = re.sub(r'[^a-z0-9]+', '_', cf).strip('_')
    if norm in LINK_KIND_ALIASES:
        return LINK_KIND_ALIASES[norm]
    if raw.isdigit():
        val = int(raw)
        return val if val > 0 else None
    return None


def infer_link_expected_type(link_type_id: int | None) -> str | None:
    """Infer the expected QuickScript P-code type (``'discrete'``/``'real'``/``'message'``/``None``) for a link."""
    if link_type_id is None:
        return None
    return LINK_EXPECTED_TYPES.get(link_type_id)

# Win32 GDI pen / brush style names
PEN_STYLES: dict[int, str] = {
    0: 'solid',
    1: 'dash',
    2: 'dot',
    3: 'dashdot',
    4: 'dashdotdot',
    5: 'null',
    6: 'insideframe',
}

BRUSH_STYLES: dict[int, str] = {
    0: 'solid',
    1: 'null',
    2: 'hatched',
    3: 'pattern',
}

# Keywords / built-in functions ignored during InTouch expression tag extraction
_INTOUCH_KEYWORDS = frozenset({
    'AND', 'OR', 'NOT', 'MOD', 'SHL', 'SHR', 'IF', 'THEN', 'ELSE', 'ENDIF',
    'FOR', 'TO', 'STEP', 'NEXT', 'WHILE', 'ENDWHILE', 'RETURN', 'CALL',
    'DIM', 'AS', 'INTEGER', 'REAL', 'DISCRETE', 'MESSAGE',
    'TRUE', 'FALSE', 'ON', 'OFF',
    'SHOW', 'HIDE', 'HIDESELF', 'SHOWAT', 'SHOWTOPLEFTAT', 'WINDOWSTATE',
    'PLAYSOUND', 'SENDKEYS', 'STARTAPP', 'WWCONTROL', 'ACTIVATEAPP',
    'ACK', 'ALMSELECTALL', 'ALMSELECTGROUP', 'ALMSELECTITEM', 'ALMSELECTPRIORITY',
    'ALMSELECTTAG', 'ALMUNSELECTALL', 'DIALOGSTRINGENTRY', 'DIALOGVALUEENTRY',
    'STRINGLEN', 'STRINGLEFT', 'STRINGRIGHT', 'STRINGMID', 'STRINGTRIM',
    'STRINGUPPER', 'STRINGLOWER', 'STRINGFROMINTG', 'STRINGFROMREAL',
    'STRINGTOINTG', 'STRINGTOREAL', 'TEXT', 'ABS', 'SIN', 'COS', 'TAN',
    'SQRT', 'LOG', 'EXP', 'ROUND', 'TRUNC', 'SGN', 'PI', 'INFOINTOUCHAPPDIR',
    'INFOWIN32', 'GETACCOUNTSTATUS', 'LOGONCURRENTUSER', 'POSTLOGONDIALOG',
    'PRINTWINDOW', 'PRINTSCREEN', 'WWEXEC', 'RELOADWINDOWVIEWER',
    'OPENWINDOWLIST', 'CLOSESELFWINDOW', 'EXIT',
})

_EXPR_PREFIX_RE = re.compile(r'^\?[A-Za-z]:')
_IDENT_RE = re.compile(r'(?<![A-Za-z0-9_$#@.\'\"])(\$?[A-Za-z_][A-Za-z0-9_$#@\-]*)(?:\.[A-Za-z0-9_]+)?')
_ARCHESTRA_TAG_ASCII_RE = re.compile(
    rb'InTouch:([A-Za-z_$#@][A-Za-z0-9_$\-#@]*(?:\.[A-Za-z0-9_]+)?)',
    re.IGNORECASE,
)
_ARCHESTRA_TAG_UTF16_RE = re.compile(
    rb'I\x00n\x00T\x00o\x00u\x00c\x00h\x00:\x00((?:[A-Za-z0-9_$\-#@.]\x00)+)',
    re.IGNORECASE,
)
_XML_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_ARCHESTRA_INSTANCE_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_ARCHESTRA_EXPR_OP_RE = re.compile(r'(?:[+\-*/=<>()!,\[\];]|(?<![A-Za-z0-9_])(?:AND|OR|NOT|MOD|SHL|SHR)(?![A-Za-z0-9_]))', re.IGNORECASE)

ARCHESTRA_DATA_TYPES: dict[int, str] = {
    1: 'Boolean',
    2: 'Integer',
    3: 'Float',
    4: 'Double',
    5: 'Int32',
    6: 'Double',
    7: 'String',
}
ARCHESTRA_VALUE_KINDS: dict[int, str] = {
    2: 'constant',
    3: 'reference',
    4: 'expression',
}
MAPPING_TABLE_FILE = 'MappingTable.aaMap'


# ------------------------------------------------------------------ lossless AST types


@dataclass(frozen=True)
class InlineBlob:
    """Lossless inline raw binary escape embedded in a ``.win`` stream.

    ``kind`` is one of ``'dib'`` (after ``0x00D0``), ``'got'`` (``0xABCD1235`` after
    ``0x00E2``), or ``'trailing'`` (non-TLV trailing bytes after EOF).
    """

    kind: str
    raw: bytes
    offset: int = 0

    @property
    def total_size(self) -> int:
        return len(self.raw)

    def to_bytes(self) -> bytes:
        return self.raw


WinToken = tlv.TlvRecord | InlineBlob


def _decode_pen(payload: bytes) -> dict[str, Any] | None:
    if len(payload) < 16:
        return None
    style, width, height, colorref = struct.unpack_from('<IIII', payload, 0)
    color_hex = colorref_to_hex(colorref)
    return {
        'style': style,
        'style_name': PEN_STYLES.get(style, f'style_{style}'),
        'width': width,
        'height': height,
        'colorref': colorref,
        'color_hex': color_hex,
    }


def _decode_brush(payload: bytes) -> dict[str, Any] | None:
    if len(payload) < 12:
        return None
    style, colorref, hatch = struct.unpack_from('<III', payload, 0)
    color_hex = colorref_to_hex(colorref)
    return {
        'style': style,
        'style_name': BRUSH_STYLES.get(style, f'style_{style}'),
        'colorref': colorref,
        'color_hex': color_hex,
        'hatch': hatch,
    }


def _decode_logfont(payload: bytes) -> dict[str, Any] | None:
    if len(payload) < 60:
        return None
    (
        lf_height,
        lf_width,
        lf_escapement,
        lf_orientation,
        lf_weight,
        lf_italic,
        lf_underline,
        lf_strikeout,
        lf_charset,
        lf_out_prec,
        lf_clip_prec,
        lf_quality,
        lf_pitch_family,
    ) = struct.unpack_from('<lllllBBBBBBBB', payload, 0)
    face_name = payload[28:60].split(b'\x00', 1)[0].decode('cp1252', errors='replace')
    return {
        'height': lf_height,
        'width': lf_width,
        'escapement': lf_escapement,
        'orientation': lf_orientation,
        'weight': lf_weight,
        'italic': bool(lf_italic),
        'underline': bool(lf_underline),
        'strikeout': bool(lf_strikeout),
        'charset': lf_charset,
        'face_name': face_name,
    }


def _read_7bit_int(buf: bytes, off: int) -> tuple[int, int]:
    """Read a .NET ``BinaryWriter`` 7-bit LEB128 unsigned integer from ``buf`` at ``off``."""
    val = 0
    shift = 0
    size = len(buf)
    while True:
        if off >= size or shift > 35:
            raise ValueError('Truncated or invalid 7-bit integer in ArchestrA payload')
        b = buf[off]
        off += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, off
        shift += 7


def _write_7bit_int(val: int) -> bytes:
    """Encode a non-negative integer in .NET ``BinaryWriter`` 7-bit LEB128 format."""
    if val < 0:
        raise ValueError(f'7-bit integer must be non-negative: {val}')
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _read_7bit_str(buf: bytes, off: int) -> tuple[str, int]:
    """Read a .NET ``BinaryWriter`` 7-bit length-prefixed UTF-8 string."""
    n, off = _read_7bit_int(buf, off)
    end = off + n
    if end > len(buf):
        raise ValueError(f'Truncated 7-bit string (need {n} bytes at offset {off})')
    return buf[off:end].decode('utf-8'), end


def _write_7bit_str(text: str) -> bytes:
    """Encode ``text`` as a .NET ``BinaryWriter`` 7-bit length-prefixed UTF-8 string."""
    enc = text.encode('utf-8')
    return _write_7bit_int(len(enc)) + enc


def _parse_archestra_wizard_block(
    payload: bytes,
    pos: int,
    limit: int,
) -> tuple[dict[str, Any], int] | None:
    """Parse one Situation Awareness Wizard Options block inside ``0x01A2``."""
    if pos + 13 > limit:
        return None
    b0 = payload[pos]
    pos += 1
    v1, g_len = struct.unpack_from('<II', payload, pos)
    pos += 8
    if g_len > 256 or pos + g_len + 8 > limit:
        return None
    guid = payload[pos:pos + g_len]
    pos += g_len
    v2, cnt_ids = struct.unpack_from('<II', payload, pos)
    pos += 8
    if cnt_ids > 4096 or pos + 4 * cnt_ids + 4 > limit:
        return None
    pos += 4 * cnt_ids
    cnt_n1 = struct.unpack_from('<I', payload, pos)[0]
    pos += 4
    if cnt_n1 > 4096:
        return None
    for _ in range(cnt_n1):
        if pos >= limit:
            return None
        _, pos = _read_7bit_str(payload, pos)
    if pos + 4 > limit:
        return None
    cnt_n2 = struct.unpack_from('<I', payload, pos)[0]
    pos += 4
    if cnt_n2 > 4096:
        return None
    for _ in range(cnt_n2):
        if pos >= limit:
            return None
        _, pos = _read_7bit_str(payload, pos)
    if pos + 4 > limit:
        return None
    cnt_opts = struct.unpack_from('<I', payload, pos)[0]
    pos += 4
    if cnt_opts > 512:
        return None
    opts: list[tuple[str, str]] = []
    for _ in range(cnt_opts):
        if pos >= limit:
            return None
        k, pos = _read_7bit_str(payload, pos)
        if pos >= limit:
            return None
        v, pos = _read_7bit_str(payload, pos)
        opts.append((k, v))
    if pos > limit:
        return None
    return {'b0': b0, 'v1': v1, 'guid': guid, 'v2': v2, 'opts': opts}, pos


def parse_archestra_blob(payload: bytes) -> dict[str, Any] | None:
    """Parse a structured InTouch 2017 ArchestrA ``0x01A2`` .NET payload losslessly.

    Returns ``None`` when ``payload`` does not match the structured .NET serialization
    layout (e.g. minimal synthetic payloads or unrecognized future format revisions).
    """
    if len(payload) < 120:
        return None
    try:
        magic, name_bytes = struct.unpack_from('<II', payload, 0)
        if name_bytes == 0 or 8 + name_bytes + 89 + 22 > len(payload):
            return None
        raw_name_bytes = payload[8:8 + name_bytes]
        raw_name = raw_name_bytes.decode('utf-16-le').rstrip('\x00')
        if not raw_name:
            return None

        off = 8 + name_bytes
        if off + 8 > len(payload) - 22:
            return None
        local_symbol_index, inner_cap = struct.unpack_from('<II', payload, off)
        expected_cap = len(payload) - (off + 8) - 22
        if inner_cap != expected_cap or inner_cap < 81:
            return None
        inner_limit = len(payload) - 22
        wizard_options: dict[str, str] | None = None
        pre_hdr: bytes | None = None
        if payload[off + 8] == 0x21 and off + 17 <= inner_limit:
            # Situation Awareness / ArchestrA Wizard Symbol with Wizard Options prefix (v1 > 0, 16B GUID, 2x wizard block + 37B bbox tail).
            w_v1, w_glen = struct.unpack_from('<II', payload, off + 9)
            if w_v1 > 0 and w_glen == 16:
                wb1_res = _parse_archestra_wizard_block(payload, off + 8, inner_limit)
                if wb1_res is not None:
                    wb1, p1 = wb1_res
                    if p1 + 24 <= inner_limit and all(b == 0 for b in payload[p1:p1 + 24]):
                        wb2_res = _parse_archestra_wizard_block(payload, p1 + 24, inner_limit)
                        if wb2_res is not None:
                            _wb2, p2 = wb2_res
                            pre_end = p2 + 2 + 37
                            if (
                                pre_end <= inner_limit
                                and payload[p2:p2 + 2] == b'\x00\x00'
                                and payload[p2 + 2 + 16] == 0
                                and payload[p2 + 2 + 33:pre_end] == b'\x00\x00\x01\x00'
                            ):
                                pre_hdr = payload[off:pre_end]
                                wizard_options = dict(wb1['opts'])
                                off = pre_end
        if pre_hdr is None:
            pre_hdr = payload[off:off + 89]
            off += 89

        instance_name, off = _read_7bit_str(payload, off)
        if off + 55 > len(payload) - 22:
            return None
        mid_hdr = payload[off:off + 54]
        off += 54

        has_cp = payload[off]
        off += 1
        list_lead: int | None = None
        cps: list[dict[str, Any]] = []
        if has_cp:
            cp_count = struct.unpack_from('<I', payload, off)[0]
            off += 4
            if cp_count > 512:
                return None
            list_lead = payload[off]
            off += 1
            for _ in range(cp_count):
                cp_lead = payload[off]
                off += 1
                cp_name, off = _read_7bit_str(payload, off)
                g1_len = struct.unpack_from('<I', payload, off)[0]
                off += 4
                if g1_len > 256 or off + g1_len > len(payload) - 22:
                    return None
                g1 = payload[off:off + g1_len]
                off += g1_len
                g2_len = struct.unpack_from('<I', payload, off)[0]
                off += 4
                if g2_len > 256 or off + g2_len > len(payload) - 22:
                    return None
                g2 = payload[off:off + g2_len]
                off += g2_len
                b_flag = payload[off]
                off += 1
                ver_str, off = _read_7bit_str(payload, off)
                b_zero = payload[off]
                off += 1
                data_type = struct.unpack_from('<I', payload, off)[0]
                off += 4
                value_str, off = _read_7bit_str(payload, off)
                expr_mode, value_kind, f3 = struct.unpack_from('<III', payload, off)
                off += 12
                if value_kind == 3:  # Direct tag/attribute reference
                    ref_count = struct.unpack_from('<I', payload, off)[0]
                    off += 4
                    if ref_count > 128:
                        return None
                    refs: list[tuple[str, int, int]] = []
                    for _ in range(ref_count):
                        r_str, off = _read_7bit_str(payload, off)
                        r_flag = payload[off]
                        off += 1
                        r_idx = struct.unpack_from('<I', payload, off)[0]
                        off += 4
                        refs.append((r_str, r_flag, r_idx))
                    arr_trail = payload[off]
                    off += 1
                    val_data: tuple[Any, ...] = ('ref', refs, arr_trail)
                elif value_kind == 2:  # Constant literal value
                    const_type = struct.unpack_from('<I', payload, off)[0]
                    off += 4
                    c_lead = payload[off]
                    off += 1
                    if const_type == 1:
                        raw_v: bytes | str = payload[off:off + 1]
                        off += 1
                    elif const_type in (3, 5):
                        raw_v = payload[off:off + 4]
                        off += 4
                    elif const_type in (2, 4, 6):
                        raw_v = payload[off:off + 8]
                        off += 8
                    elif const_type == 7:
                        raw_v, off = _read_7bit_str(payload, off)
                    else:
                        return None
                    c_trail = payload[off]
                    off += 1
                    val_data = ('const', const_type, c_lead, raw_v, c_trail)
                elif value_kind == 4:  # Compiled QuickScript.NET expression
                    has_comp = payload[off]
                    off += 1
                    comp_len, comp_pad = struct.unpack_from('<II', payload, off)
                    off += 8
                    if off + comp_len > len(payload) - 22:
                        return None
                    comp_blob = payload[off:off + comp_len]
                    off += comp_len
                    ref_count = struct.unpack_from('<I', payload, off)[0]
                    off += 4
                    if ref_count > 128:
                        return None
                    refs = []
                    for _ in range(ref_count):
                        r_str, off = _read_7bit_str(payload, off)
                        r_flag = payload[off]
                        off += 1
                        r_idx = struct.unpack_from('<I', payload, off)[0]
                        off += 4
                        refs.append((r_str, r_flag, r_idx))
                    arr_trail = payload[off]
                    off += 1
                    val_data = ('expr', has_comp, comp_pad, comp_blob, refs, arr_trail)
                else:
                    return None
                has_desc = payload[off]
                off += 1
                desc: str | None = None
                if has_desc:
                    desc, off = _read_7bit_str(payload, off)
                cp_name2, off = _read_7bit_str(payload, off)
                if cp_name2 not in (cp_name, ''):
                    return None
                cp_end = payload[off:off + 4]
                off += 4
                cps.append({
                    'cp_lead': cp_lead,
                    'name': cp_name,
                    'name2': cp_name2,
                    'g1': g1,
                    'g2': g2,
                    'b_flag': b_flag,
                    'ver_str': ver_str,
                    'b_zero': b_zero,
                    'data_type': data_type,
                    'value': value_str,
                    'expr_mode': expr_mode,
                    'value_kind': value_kind,
                    'f3': f3,
                    'val_data': val_data,
                    'has_desc': has_desc,
                    'desc': desc,
                    'cp_end': cp_end,
                })

        post_cp_flag = payload[off]
        off += 1
        elem_id = struct.unpack_from('<I', payload, off)[0]
        off += 4
        qual_name, off = _read_7bit_str(payload, off)
        post_qn = payload[off:off + 13]
        off += 13
        table_count = struct.unpack_from('<I', payload, off)[0]
        off += 4
        if table_count > 32:
            return None
        tables: list[tuple[int, list[tuple[Any, ...]]]] = []
        for _ in range(table_count):
            tag = payload[off]
            off += 1
            cnt = struct.unpack_from('<I', payload, off)[0]
            off += 4
            if cnt > 512:
                return None
            entries: list[tuple[Any, ...]] = []
            if tag == 0x0E:
                for _ in range(cnt):
                    gkey, off = _read_7bit_str(payload, off)
                    fl = payload[off]
                    off += 1
                    pname, off = _read_7bit_str(payload, off)
                    pval, off = _read_7bit_str(payload, off)
                    tr = payload[off:off + 2]
                    off += 2
                    entries.append((gkey, fl, pname, pval, tr))
            elif tag == 0x0D:
                for _ in range(cnt):
                    ekey, off = _read_7bit_str(payload, off)
                    fl = payload[off]
                    off += 1
                    orig, off = _read_7bit_str(payload, off)
                    repl, off = _read_7bit_str(payload, off)
                    eid2, off = _read_7bit_str(payload, off)
                    tr12 = payload[off:off + 12]
                    off += 12
                    zstr, off = _read_7bit_str(payload, off)
                    entries.append((ekey, fl, orig, repl, eid2, tr12, zstr))
            else:
                return None
            tables.append((tag, entries))

        tail = payload[off:]
        zero_pad_len = len(tail) - 22
        if zero_pad_len < 0 or any(b != 0 for b in tail[:zero_pad_len]):
            return None
        end22 = tail[zero_pad_len:]
        seq = struct.unpack_from('<I', end22, 18)[0]

        return {
            'magic': magic,
            'raw_name_bytes': raw_name_bytes,
            'raw_name': raw_name,
            'local_symbol_index': local_symbol_index,
            'inner_cap': inner_cap,
            'pre_hdr': pre_hdr,
            'instance_name': instance_name,
            'mid_hdr': mid_hdr,
            'has_cp': has_cp,
            'list_lead': list_lead,
            'cps': cps,
            'post_cp_flag': post_cp_flag,
            'elem_id': elem_id,
            'qual_name': qual_name,
            'post_qn': post_qn,
            'tables': tables,
            'zero_pad_len': zero_pad_len,
            'end22': end22,
            'sequence': seq,
            'wizard_options': wizard_options,
        }
    except (ValueError, struct.error, IndexError, UnicodeDecodeError):
        return None


def encode_archestra_blob(parsed: dict[str, Any]) -> bytes:
    """Re-serialize a parsed ArchestrA ``0x01A2`` dict losslessly, auto-sizing its inner buffer."""
    inner = bytearray()
    inner += parsed['pre_hdr'][8:]
    inner += _write_7bit_str(parsed['instance_name'])
    inner += parsed['mid_hdr']
    inner.append(parsed['has_cp'])
    if parsed['has_cp']:
        inner += struct.pack('<I', len(parsed['cps']))
        inner.append(parsed['list_lead'])
        for cp in parsed['cps']:
            inner.append(cp['cp_lead'])
            inner += _write_7bit_str(cp['name'])
            inner += struct.pack('<I', len(cp['g1'])) + cp['g1']
            inner += struct.pack('<I', len(cp['g2'])) + cp['g2']
            inner.append(cp['b_flag'])
            inner += _write_7bit_str(cp['ver_str'])
            inner.append(cp['b_zero'])
            inner += struct.pack('<I', cp['data_type'])
            inner += _write_7bit_str(cp['value'])
            inner += struct.pack('<III', cp['expr_mode'], cp['value_kind'], cp['f3'])
            vd = cp['val_data']
            if vd[0] == 'ref':
                _, refs, arr_trail = vd
                inner += struct.pack('<I', len(refs))
                for r_str, r_flag, r_idx in refs:
                    inner += _write_7bit_str(r_str)
                    inner.append(r_flag)
                    inner += struct.pack('<I', r_idx)
                inner.append(arr_trail)
            elif vd[0] == 'const':
                _, const_type, c_lead, raw_v, c_trail = vd
                inner += struct.pack('<I', const_type)
                inner.append(c_lead)
                if const_type == 7:
                    inner += _write_7bit_str(raw_v)
                else:
                    inner += raw_v
                inner.append(c_trail)
            elif vd[0] == 'expr':
                _, has_comp, comp_pad, comp_blob, refs, arr_trail = vd
                inner.append(has_comp)
                inner += struct.pack('<II', len(comp_blob), comp_pad)
                inner += comp_blob
                inner += struct.pack('<I', len(refs))
                for r_str, r_flag, r_idx in refs:
                    inner += _write_7bit_str(r_str)
                    inner.append(r_flag)
                    inner += struct.pack('<I', r_idx)
                inner.append(arr_trail)
            else:
                raise ValueError(f'Unsupported ArchestrA custom property val_data kind: {vd[0]!r}')
            inner.append(cp['has_desc'])
            if cp['has_desc']:
                inner += _write_7bit_str(cp['desc'])
            inner += _write_7bit_str(cp.get('name2', cp['name']))
            inner += cp['cp_end']
    inner.append(parsed['post_cp_flag'])
    inner += struct.pack('<I', parsed['elem_id'])
    inner += _write_7bit_str(parsed['qual_name'])
    inner += parsed['post_qn']
    inner += struct.pack('<I', len(parsed['tables']))
    for tag, entries in parsed['tables']:
        inner.append(tag)
        inner += struct.pack('<I', len(entries))
        if tag == 0x0E:
            for gkey, fl, pname, pval, tr in entries:
                inner += _write_7bit_str(gkey)
                inner.append(fl)
                inner += _write_7bit_str(pname)
                inner += _write_7bit_str(pval)
                inner += tr
        elif tag == 0x0D:
            for ekey, fl, orig, repl, eid2, tr12, zstr in entries:
                inner += _write_7bit_str(ekey)
                inner.append(fl)
                inner += _write_7bit_str(orig)
                inner += _write_7bit_str(repl)
                inner += _write_7bit_str(eid2)
                inner += tr12
                inner += _write_7bit_str(zstr)
        else:
            raise ValueError(f'Unsupported ArchestrA override table tag: 0x{tag:02X}')

    inner_used = len(inner)
    orig_cap = int(parsed['inner_cap'])
    if inner_used <= orig_cap:
        new_cap = orig_cap
    else:
        new_cap = max(256, 1 << (inner_used - 1).bit_length())
    pad_len = new_cap - inner_used

    out = bytearray()
    out += struct.pack('<II', parsed['magic'], len(parsed['raw_name_bytes']))
    out += parsed['raw_name_bytes']
    out += struct.pack('<II', int(parsed['local_symbol_index']), new_cap)
    out += inner
    out += b'\x00' * pad_len
    out += parsed['end22']
    return bytes(out)


def read_archestra_mapping(app: Path | str) -> dict[str, Any] | None:
    """Read InTouch 2017 ``MappingTable.aaMap`` losslessly, or return ``None`` if absent."""
    path = Path(app) / MAPPING_TABLE_FILE
    if not path.is_file():
        return None
    raw = path.read_bytes()
    off = 0
    if len(raw) < 12:
        raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: shorter than 12 bytes')
    version = struct.unpack_from('<I', raw, off)[0]
    off += 4
    map_id, off = _read_7bit_str(raw, off)
    if off + 4 > len(raw):
        raise ValueError(f'Truncated {MAPPING_TABLE_FILE} window count')
    win_count = struct.unpack_from('<I', raw, off)[0]
    off += 4
    windows_order: list[int] = []
    windows_map: dict[int, list[int]] = {}
    for _ in range(win_count):
        if off + 8 > len(raw):
            raise ValueError(f'Truncated {MAPPING_TABLE_FILE} window entry')
        wnum, scnt = struct.unpack_from('<II', raw, off)
        off += 8
        if wnum in windows_map or scnt > (len(raw) - off) // 4:
            raise ValueError(f'Invalid or duplicate {MAPPING_TABLE_FILE} entry for window {wnum}')
        sidxs = list(struct.unpack_from(f'<{scnt}I', raw, off))
        off += 4 * scnt
        windows_order.append(wnum)
        windows_map[wnum] = sidxs
    if off + 4 > len(raw):
        raise ValueError(f'Truncated {MAPPING_TABLE_FILE} symbol count')
    sym_count = struct.unpack_from('<I', raw, off)[0]
    off += 4
    symbols: list[str] = []
    for _ in range(sym_count):
        sym, off = _read_7bit_str(raw, off)
        symbols.append(sym)
    if off != len(raw):
        raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: {len(raw) - off} unexpected trailing bytes')
    if len({s.casefold() for s in symbols}) != len(symbols):
        raise ValueError(f'Ambiguous symbol names in {MAPPING_TABLE_FILE}')
    for number, ids in windows_map.items():
        if any(i >= sym_count for i in ids):
            raise ValueError(f'{MAPPING_TABLE_FILE}: symbol index out of range for window {number}')
    return {
        'version': version,
        'map_id': map_id,
        'windows_order': windows_order,
        'windows': windows_map,
        'symbols': symbols,
    }


def serialize_archestra_mapping(mapping: dict[str, Any]) -> bytes:
    """Serialize a ``MappingTable.aaMap`` dict back to exact binary bytes."""
    out = bytearray()
    out += struct.pack('<I', int(mapping['version']))
    out += _write_7bit_str(str(mapping['map_id']))
    win_order = list(mapping.get('windows_order') or mapping['windows'].keys())
    out += struct.pack('<I', len(win_order))
    for wnum in win_order:
        sidxs = mapping['windows'][wnum]
        out += struct.pack('<II', int(wnum), len(sidxs))
        if sidxs:
            out += struct.pack(f'<{len(sidxs)}I', *(int(i) for i in sidxs))
    syms = list(mapping['symbols'])
    out += struct.pack('<I', len(syms))
    for sym in syms:
        out += _write_7bit_str(str(sym))
    return bytes(out)


def write_archestra_mapping(app: Path | str, mapping: dict[str, Any]) -> bytes:
    """Atomically write ``MappingTable.aaMap`` inside ``app`` and return the written bytes."""
    data = serialize_archestra_mapping(mapping)
    atomic_write_bytes(Path(app) / MAPPING_TABLE_FILE, data)
    return data


def ensure_window_symbol_mapping(
    mapping: dict[str, Any],
    window_number: int,
    raw_symbol_name: str,
) -> tuple[int, bool]:
    """Ensure ``window_number`` maps ``raw_symbol_name`` in ``mapping``; return ``(local_index, changed)``."""
    symbols: list[str] = mapping['symbols']
    wanted_cf = raw_symbol_name.casefold()
    global_idx = next((i for i, s in enumerate(symbols) if s.casefold() == wanted_cf), None)
    if global_idx is None:
        raise ValueError(
            f'ArchestrA symbol {raw_symbol_name!r} is not registered in {MAPPING_TABLE_FILE} '
            f'(available: {symbols}); only symbols already present in the application can be copied offline'
        )
    windows_map: dict[int, list[int]] = mapping['windows']
    windows_order: list[int] = mapping.setdefault('windows_order', list(windows_map.keys()))
    changed = False
    if window_number not in windows_map:
        windows_map[window_number] = [global_idx]
        windows_order.append(window_number)
        return 0, True
    sidxs = windows_map[window_number]
    if global_idx in sidxs:
        return sidxs.index(global_idx), False
    sidxs.append(global_idx)
    changed = True
    return len(sidxs) - 1, changed


def decode_archestra_payload(payload: bytes) -> dict[str, Any]:
    """Decode symbol metadata, custom properties, substitute strings, and InTouch tags from ``0x01A2``."""
    raw_symbol_name = ''
    symbol_name = ''
    if len(payload) >= 8:
        _magic, name_bytes = struct.unpack_from('<II', payload, 0)
        if name_bytes > 0 and 8 + name_bytes <= len(payload):
            raw_symbol_name = payload[8:8 + name_bytes].decode('utf-16-le', errors='replace').rstrip('\x00')
            symbol_name = raw_symbol_name[7:] if raw_symbol_name.startswith('Symbol:') else raw_symbol_name

    refs: list[str] = []
    seen: set[str] = set()
    for match in _ARCHESTRA_TAG_ASCII_RE.finditer(payload):
        tag_ref = match.group(1).decode('ascii', errors='ignore')
        if tag_ref and tag_ref.casefold() not in seen:
            seen.add(tag_ref.casefold())
            refs.append(tag_ref)
    for match in _ARCHESTRA_TAG_UTF16_RE.finditer(payload):
        tag_ref = match.group(1).decode('utf-16-le', errors='ignore')
        if tag_ref and tag_ref.casefold() not in seen:
            seen.add(tag_ref.casefold())
            refs.append(tag_ref)

    base_tags: list[str] = []
    seen_base: set[str] = set()
    for ref in refs:
        base = ref.split('.', 1)[0]
        if base and base.casefold() not in seen_base:
            seen_base.add(base.casefold())
            base_tags.append(base)

    result: dict[str, Any] = {
        'symbol_name': symbol_name,
        'raw_name': raw_symbol_name,
        'references': refs,
        'tags': base_tags,
    }

    parsed = parse_archestra_blob(payload)
    if parsed is not None:
        custom_props: list[dict[str, Any]] = []
        for cp in parsed['cps']:
            vkind = cp['value_kind']
            mode = ARCHESTRA_VALUE_KINDS.get(vkind, f'kind_{vkind}')
            cp_out: dict[str, Any] = {
                'name': cp['name'],
                'value': cp['value'],
                'mode': mode,
                'data_type': cp['data_type'],
                'data_type_name': ARCHESTRA_DATA_TYPES.get(cp['data_type'], f'type_{cp["data_type"]}'),
                'editable_offline': vkind in (2, 3),
            }
            if cp.get('desc'):
                cp_out['description'] = cp['desc']
            custom_props.append(cp_out)

        sub_strings: dict[str, str] = {}
        for tag, entries in parsed['tables']:
            if tag == 0x0D:
                for _ekey, _fl, orig, repl, _eid2, _tr12, _zstr in entries:
                    sub_strings[orig] = repl

        result['instance_name'] = parsed['instance_name']
        result['qualified_name'] = parsed['qual_name']
        result['local_symbol_index'] = parsed['local_symbol_index']
        result['sequence'] = parsed['sequence']
        result['custom_properties'] = custom_props
        result['substitute_strings'] = sub_strings
        if parsed.get('wizard_options') is not None:
            result['wizard_options'] = dict(parsed['wizard_options'])
        result['structured'] = True

    return result


_decode_archestra_payload = decode_archestra_payload


def _extract_tags_from_expression(expr: str) -> list[str]:
    """Extract likely InTouch tag names from an expression or script statement."""
    if not expr:
        return []
    cleaned = _EXPR_PREFIX_RE.sub('', expr.strip())
    parts = QSCRIPT_PROTECTED_RE.split(cleaned)
    found: list[str] = []
    seen: set[str] = set()
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            continue  # inside quoted string or { comment }
        # Skip function calls `FuncName(` by checking the next non-space char.
        for match in _IDENT_RE.finditer(part):
            ident = match.group(1)
            end_pos = match.end()
            rest = part[end_pos:].lstrip()
            if rest.startswith('('):
                continue  # QuickFunction or built-in function call
            if ident.upper() in _INTOUCH_KEYWORDS:
                continue
            if ident.casefold() not in seen:
                seen.add(ident.casefold())
                found.append(ident)
    return found


def _decode_links(
    link_records: Sequence[WinToken],
    window_map: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Decode ``0x31 (0x8001 .. 0x800E)* 0x800F`` into structured link dicts."""
    links: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_show_graphic = False

    for item in link_records:
        if not isinstance(item, tlv.TlvRecord):
            continue
        rid = item.rid
        if rid == RID_LINK_START:
            current = {
                'type_id': None,
                'type': None,
                'expression': None,
                'tagname': None,
                'statement': None,
                'trigger_scripts': {},
                '_action_slot_idx': -1,
                'tooltip': None,
                'window_numbers': [],
                'show_graphic': None,
            }
            in_show_graphic = False
        elif rid == RID_LINK_END:
            if current is not None:
                if current['type'] is None and current['type_id'] is not None:
                    current['type'] = LINK_TYPES.get(current['type_id'], f'Link({current["type_id"]})')
                if window_map and current['window_numbers']:
                    current['windows'] = [window_map.get(n, f'win{n:05d}') for n in current['window_numbers']]
                # Trim empty optional fields for readability while keeping predictable keys.
                compact: dict[str, Any] = {
                    'type_id': current['type_id'],
                    'type': current['type'],
                }
                if current['expression'] is not None:
                    compact['expression'] = current['expression']
                if current['tagname'] is not None:
                    compact['tagname'] = current['tagname']
                if current['statement'] is not None:
                    compact['statement'] = current['statement']
                if current['trigger_scripts'] and (
                    len(current['trigger_scripts']) > 1
                    or next(iter(current['trigger_scripts'])) != ACTION_SCRIPT_TRIGGER_NAMES[0]
                ):
                    compact['trigger_scripts'] = current['trigger_scripts']
                if current['tooltip'] is not None:
                    compact['tooltip'] = current['tooltip']
                if current['window_numbers']:
                    compact['window_numbers'] = current['window_numbers']
                    if 'windows' in current:
                        compact['windows'] = current['windows']
                if current['show_graphic'] is not None:
                    compact['show_graphic'] = current['show_graphic']
                links.append(compact)
            current = None
            in_show_graphic = False
        elif current is not None:
            if rid == RID_LINK_TYPE:
                tid = tlv.decode_u32(item.payload)
                current['type_id'] = tid
                if tid is not None:
                    current['type'] = LINK_TYPES.get(tid, f'Link({tid})')
            elif rid == RID_LINK_EXPR:
                current['expression'] = tlv.decode_tlv_text(item.payload)
            elif rid == RID_LINK_TAG:
                current['tagname'] = tlv.decode_tlv_text(item.payload)
            elif rid == RID_ACTION_SLOT_FLAG:
                current['_action_slot_idx'] += 1
            elif rid == RID_LINK_SCRIPT:
                stmt_text = tlv.decode_tlv_text(item.payload)
                if current['statement'] is None:
                    current['statement'] = stmt_text
                slot_idx = current['_action_slot_idx']
                if slot_idx >= 0:
                    slot_name = (
                        ACTION_SCRIPT_TRIGGER_NAMES[slot_idx]
                        if slot_idx < len(ACTION_SCRIPT_TRIGGER_NAMES)
                        else f'slot_{slot_idx}'
                    )
                    current['trigger_scripts'][slot_name] = stmt_text
            elif rid == RID_TOOLTIP:
                current['tooltip'] = tlv.decode_tlv_text(item.payload)
            elif rid == RID_SHOW_GRAPHIC_START:
                in_show_graphic = True
                current['show_graphic'] = {'count': None, 'window_numbers': [], 'extra': []}
            elif rid == RID_SHOW_GRAPHIC_COUNT:
                cnt = tlv.decode_u32(item.payload)
                if in_show_graphic and current['show_graphic'] is not None:
                    current['show_graphic']['count'] = cnt
            elif rid == RID_SHOW_GRAPHIC_EXTRA:
                if in_show_graphic and current['show_graphic'] is not None:
                    txt = tlv.decode_tlv_text(item.payload) if item.payload else ''
                    current['show_graphic']['extra'].append(txt)
            elif rid == RID_SHOW_GRAPHIC_WIN:
                win_num = tlv.decode_u32(item.payload)
                if win_num is not None:
                    current['window_numbers'].append(win_num)
                    if in_show_graphic and current['show_graphic'] is not None:
                        current['show_graphic']['window_numbers'].append(win_num)

    return links


@dataclass
class WinObject:
    """Lossless representation of one ``.win`` object block and its attached links.

    ``body`` stores direct TLV records, inline blobs (DIB/GOT), and recursive child
    :class:`WinObject` blocks in their exact original byte order.
    """

    open_record: tlv.TlvRecord
    body: list[WinToken | WinObject]
    close_record: tlv.TlvRecord
    link_records: list[WinToken] = field(default_factory=list)

    def to_bytes(self) -> bytes:
        parts = [self.open_record.to_bytes()]
        for item in self.body:
            parts.append(item.to_bytes())
        parts.append(self.close_record.to_bytes())
        for item in self.link_records:
            parts.append(item.to_bytes())
        return b''.join(parts)

    def clone(self) -> WinObject:
        """Return an independent deep copy preserving every byte identically."""
        new_body: list[WinToken | WinObject] = [
            item.clone() if isinstance(item, WinObject) else item
            for item in self.body
        ]
        return WinObject(
            open_record=self.open_record,
            body=new_body,
            close_record=self.close_record,
            link_records=list(self.link_records),
        )

    @property
    def frame_rid(self) -> int:
        return self.open_record.rid

    @property
    def children(self) -> list[WinObject]:
        return [item for item in self.body if isinstance(item, WinObject)]

    @property
    def records(self) -> list[tlv.TlvRecord]:
        return [item for item in self.body if isinstance(item, tlv.TlvRecord)]

    @property
    def blobs(self) -> list[InlineBlob]:
        return [item for item in self.body if isinstance(item, InlineBlob)]

    def _first_record(self, rid: int) -> tlv.TlvRecord | None:
        for item in self.body:
            if isinstance(item, tlv.TlvRecord) and item.rid == rid:
                return item
        return None

    def _all_records(self, rid: int) -> list[tlv.TlvRecord]:
        return [item for item in self.body if isinstance(item, tlv.TlvRecord) and item.rid == rid]

    @property
    def object_type_id(self) -> int | None:
        rec = self._first_record(RID_OBJ_TYPE)
        return tlv.decode_u32(rec.payload) if rec is not None else None

    @property
    def object_type(self) -> str:
        tid = self.object_type_id
        if tid is None:
            if self.frame_rid == RID_GROUP_START:
                return 'Group'
            if self.frame_rid == RID_SYMBOL_START:
                return 'SmartSymbol'
            return 'Unknown'
        return OBJECT_TYPES.get(tid, f'Unknown({tid})')

    @property
    def raw_bbox(self) -> tuple[int, int, int, int] | None:
        rec = self._first_record(RID_BBOX)
        if rec is not None and len(rec.payload) >= 16:
            return struct.unpack_from('<4i', rec.payload, 0)
        return None

    @property
    def point_a(self) -> tuple[int, int] | None:
        rec = self._first_record(RID_POINT_A)
        if rec is not None and len(rec.payload) >= 8:
            return struct.unpack_from('<2i', rec.payload, 0)
        return None

    @property
    def point_b(self) -> tuple[int, int] | None:
        rec = self._first_record(RID_POINT_B)
        if rec is not None and len(rec.payload) >= 8:
            return struct.unpack_from('<2i', rec.payload, 0)
        return None

    @property
    def points(self) -> list[tuple[int, int]]:
        pts: list[tuple[int, int]] = []
        for rec in self._all_records(RID_POINT):
            if len(rec.payload) >= 8:
                pts.append(struct.unpack_from('<2i', rec.payload, 0))
        return pts

    @property
    def bbox(self) -> tuple[int, int, int, int] | None:
        box = self.raw_bbox
        if box is not None:
            return box
        # Lines (type 5 / 6) store endpoints in 0x38 / 0x39 instead of 0x37.
        pa, pb = self.point_a, self.point_b
        if pa is not None and pb is not None:
            return (min(pa[0], pb[0]), min(pa[1], pb[1]), max(pa[0], pb[0]), max(pa[1], pb[1]))
        pts = self.points
        if pts:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            return (min(xs), min(ys), max(xs), max(ys))
        # Container (Group / Cell / SmartSymbol) fallback: union of child bboxes.
        child_boxes = [c.bbox for c in self.children if c.bbox is not None]
        if child_boxes:
            return (
                min(b[0] for b in child_boxes),
                min(b[1] for b in child_boxes),
                max(b[2] for b in child_boxes),
                max(b[3] for b in child_boxes),
            )
        return None

    @property
    def x(self) -> int | None:
        b = self.bbox
        return b[0] if b is not None else None

    @property
    def y(self) -> int | None:
        b = self.bbox
        return b[1] if b is not None else None

    @property
    def width(self) -> int | None:
        b = self.bbox
        return (b[2] - b[0]) if b is not None else None

    @property
    def height(self) -> int | None:
        b = self.bbox
        return (b[3] - b[1]) if b is not None else None

    @property
    def location(self) -> dict[str, int] | None:
        b = self.bbox
        if b is None:
            return None
        return {'x': b[0], 'y': b[1], 'width': b[2] - b[0], 'height': b[3] - b[1]}

    @property
    def corner_radius(self) -> tuple[int, int] | None:
        rx_rec = self._first_record(RID_ROUND_RX)
        ry_rec = self._first_record(RID_ROUND_RY)
        if rx_rec is None and ry_rec is None:
            return None
        rx = tlv.decode_i32(rx_rec.payload) if rx_rec is not None else 0
        ry = tlv.decode_i32(ry_rec.payload) if ry_rec is not None else 0
        return (rx or 0, ry or 0)

    @property
    def pen(self) -> dict[str, Any] | None:
        rec = self._first_record(RID_PEN)
        return _decode_pen(rec.payload) if rec is not None else None

    @property
    def brush(self) -> dict[str, Any] | None:
        rec = self._first_record(RID_BRUSH)
        return _decode_brush(rec.payload) if rec is not None else None

    @property
    def font(self) -> dict[str, Any] | None:
        rec = self._first_record(RID_FONT) or self._first_record(RID_BUTTON_FONT)
        return _decode_logfont(rec.payload) if rec is not None else None

    @property
    def caption(self) -> str | None:
        rec = self._first_record(RID_CAPTION)
        return tlv.decode_tlv_text(rec.payload) if rec is not None else None

    @property
    def align(self) -> int | None:
        rec = self._first_record(RID_TEXT_ALIGN)
        return tlv.decode_u32(rec.payload) if rec is not None else None

    @property
    def object_id(self) -> int | None:
        rec = self._first_record(RID_OBJ_ID_A) or self._first_record(RID_OBJ_ID_B)
        return tlv.decode_u32(rec.payload) if rec is not None else None

    @property
    def control_kind(self) -> str | None:
        rec = self._first_record(RID_CONTROL_KIND)
        return tlv.decode_tlv_text(rec.payload) if rec is not None else None

    @property
    def tooltip(self) -> str | None:
        rec = self._first_record(RID_TOOLTIP)
        if rec is not None:
            return tlv.decode_tlv_text(rec.payload)
        for item in self.link_records:
            if isinstance(item, tlv.TlvRecord) and item.rid == RID_TOOLTIP:
                return tlv.decode_tlv_text(item.payload)
        return None

    @property
    def archestra(self) -> dict[str, Any] | None:
        rec = self._first_record(RID_ARCHESTRA_DATA)
        if rec is None:
            return None
        return decode_archestra_payload(rec.payload)

    @property
    def wizard(self) -> dict[str, Any] | None:
        """Decode verified Wizard / SmartSymbol (type 19/20) ``0x0111``/``0x0112``/``0x0114``/``0x0117`` metadata."""
        if self.object_type_id not in (19, 20):
            return None
        hdr_rec = self._first_record(RID_WIZARD_HEADER)
        has_props = any(
            isinstance(item, tlv.TlvRecord) and item.rid == RID_WIZARD_PROP
            for item in self.body
        )
        if hdr_rec is None and not has_props:
            return None

        kind: str | None = None
        if hdr_rec is not None and hdr_rec.payload:
            kind = hdr_rec.payload[:32].split(b'\x00', 1)[0].decode('cp1252', errors='replace') or None

        props: dict[str, Any] = {}
        body = self.body
        body_len = len(body)
        for i, tok in enumerate(body):
            if not isinstance(tok, tlv.TlvRecord):
                continue
            if tok.rid == RID_WIZARD_PROPS_END:
                break
            if tok.rid != RID_WIZARD_PROP or len(tok.payload) < 52:
                continue
            pname = tok.payload[8:40].split(b'\x00', 1)[0].decode('cp1252', errors='replace')
            if not pname:
                continue
            if i + 1 < body_len and isinstance(body[i + 1], tlv.TlvRecord):
                nxt = body[i + 1]
                if nxt.rid == RID_WIZARD_PROP_DATA:
                    if pname == 'allPens' and len(nxt.payload) == WZTREND_ALLPENS_SIZE:
                        props[pname] = [
                            nxt.payload[
                                slot * WZTREND_ALLPENS_SLOT_SIZE:(slot + 1) * WZTREND_ALLPENS_SLOT_SIZE
                            ].split(b'\x00', 1)[0].decode('cp1252', errors='replace')
                            for slot in range(WZTREND_ALLPENS_SLOTS)
                        ]
                    elif pname == 'ww_font' and len(nxt.payload) >= 60:
                        props[pname] = _decode_logfont(nxt.payload)
                    else:
                        props[pname] = nxt.payload.split(b'\x00', 1)[0].decode('cp1252', errors='replace')
                elif nxt.rid == RID_WIZARD_PROP_EXPR:
                    flag = tlv.decode_u32(nxt.payload)
                    if (
                        flag
                        and i + 2 < body_len
                        and isinstance(body[i + 2], tlv.TlvRecord)
                        and body[i + 2].rid == RID_LINK_EXPR
                    ):
                        props[pname] = tlv.decode_tlv_text(body[i + 2].payload)
                    else:
                        props[pname] = ''

        out: dict[str, Any] = {
            'kind': kind,
            'properties': props,
        }
        bbox_rec = self._first_record(RID_WIZARD_BBOX)
        if bbox_rec is not None and len(bbox_rec.payload) >= 16:
            out['bbox'] = list(struct.unpack_from('<4i', bbox_rec.payload, 0))
        if isinstance(props.get('wcCLSID'), str) and props['wcCLSID']:
            out['clsid'] = props['wcCLSID']
        if isinstance(props.get('wcBaseClassName'), str) and props['wcBaseClassName']:
            out['base_class'] = props['wcBaseClassName']
        if isinstance(props.get('wcName'), str) and props['wcName']:
            out['control_name'] = props['wcName']
        if isinstance(props.get('wcTagname'), str) and props['wcTagname']:
            out['tagname'] = props['wcTagname']
        if isinstance(props.get('allPens'), list):
            out['all_pens'] = props['allPens']
        if isinstance(props.get('histTrend'), str) and props['histTrend']:
            out['hist_trend'] = props['histTrend']
        if isinstance(props.get('penScale'), str) and props['penScale']:
            out['pen_scale'] = props['penScale']
        return out

    @property
    def activex(self) -> dict[str, Any] | None:
        """Decode verified read-only ActiveX (type 21) GOT header metadata, keeping OLE2 storage untouched."""
        if self.object_type_id != 21:
            return None
        got = next((b for b in self.blobs if b.kind == 'got'), None)
        out: dict[str, Any] = {
            'control_kind': self.control_kind,
            'got_size': len(got.raw) if got is not None else 0,
            'has_ocx_item': False,
            'has_ole2_storage': False,
        }
        if got is None or len(got.raw) < 8:
            return out
        magic, _payload_size = struct.unpack_from('<II', got.raw, 0)
        if magic != GOT_MAGIC:
            return out
        payload = got.raw[8:]
        out['payload_size'] = len(payload)
        if len(payload) >= GOT_RECT16_OFFSET + 8:
            out['rect16'] = list(struct.unpack_from('<4h', payload, GOT_RECT16_OFFSET))
        if len(payload) > GOT_NAME_OFFSET:
            raw_name = payload[GOT_NAME_OFFSET:GOT_NAME_OFFSET + 33].split(b'\x00', 1)[0]
            if raw_name and all(32 <= b < 127 for b in raw_name):
                out['instance_name'] = raw_name.decode('ascii')
        has_ocx = GOT_OCX_ITEM_MARKER in payload[:0x110]
        out['has_ocx_item'] = has_ocx
        if has_ocx and len(payload) >= GOT_CLSID_OFFSET + 16:
            d1, d2, d3 = struct.unpack_from('<IHH', payload, GOT_CLSID_OFFSET)
            d4 = payload[GOT_CLSID_OFFSET + 8:GOT_CLSID_OFFSET + 10].hex().upper()
            d5 = payload[GOT_CLSID_OFFSET + 10:GOT_CLSID_OFFSET + 16].hex().upper()
            out['clsid'] = f'{{{d1:08X}-{d2:04X}-{d3:04X}-{d4}-{d5}}}'
        ole_off = payload.find(OLE2_MAGIC)
        if ole_off != -1:
            out['has_ole2_storage'] = True
            out['ole2_offset'] = ole_off
        return out

    @property
    def trend(self) -> dict[str, Any] | None:
        if self.object_type_id == 14:
            bg_rec = self._first_record(RID_RT_TREND_BG_COLOR)
            border_rec = self._first_record(RID_RT_TREND_BORDER_COLOR)
            h_rec = self._first_record(RID_RT_TREND_H_DIVS)
            v_rec = self._first_record(RID_RT_TREND_V_DIVS)
            min_rec = self._first_record(RID_RT_TREND_MIN_RANGE)
            max_rec = self._first_record(RID_RT_TREND_MAX_RANGE)
            font_rec = self._first_record(RID_RT_TREND_FONT)

            grid_colors: list[str] = []
            for grid_rid in RID_RT_TREND_GRID_COLORS:
                grec = self._first_record(grid_rid)
                if grec is not None:
                    cval = tlv.decode_u32(grec.payload)
                    if cval is not None:
                        grid_colors.append(colorref_to_hex(cval))

            pens: list[dict[str, Any]] = []
            recs = self.records
            rec_count = len(recs)
            idx = 0
            while idx < rec_count:
                if recs[idx].rid == RID_RT_TREND_PEN_ENABLED:
                    enabled_val = tlv.decode_u32(recs[idx].payload)
                    expr: str | None = None
                    width: int | None = None
                    color_val: int | None = None
                    j = idx + 1
                    while j < rec_count and recs[j].rid not in (RID_RT_TREND_PEN_ENABLED, RID_RT_TREND_FONT, 0x0041):
                        if recs[j].rid == RID_LINK_EXPR and expr is None:
                            expr = tlv.decode_tlv_text(recs[j].payload)
                        elif recs[j].rid == RID_RT_TREND_PEN_WIDTH and width is None:
                            width = tlv.decode_u32(recs[j].payload)
                        elif recs[j].rid == RID_RT_TREND_PEN_COLOR and color_val is None:
                            color_val = tlv.decode_u32(recs[j].payload)
                        j += 1
                    pens.append({
                        'pen': len(pens) + 1,
                        'enabled': bool(enabled_val),
                        'expression': expr,
                        'width': width,
                        'color': colorref_to_hex(color_val) if color_val is not None else None,
                    })
                    idx = j
                else:
                    idx += 1

            bg_val = tlv.decode_u32(bg_rec.payload) if bg_rec is not None else None
            border_val = tlv.decode_u32(border_rec.payload) if border_rec is not None else None
            rt_out: dict[str, Any] = {
                'kind': 'RealTimeTrend',
                'bg_color': colorref_to_hex(bg_val) if bg_val is not None else None,
                'border_color': colorref_to_hex(border_val) if border_val is not None else None,
                'grid_colors': grid_colors,
                'h_divisions': tlv.decode_u32(h_rec.payload) if h_rec is not None else None,
                'v_divisions': tlv.decode_u32(v_rec.payload) if v_rec is not None else None,
                'min_range': (
                    struct.unpack_from('<d', min_rec.payload, 0)[0]
                    if min_rec is not None and len(min_rec.payload) >= 8
                    else None
                ),
                'max_range': (
                    struct.unpack_from('<d', max_rec.payload, 0)[0]
                    if max_rec is not None and len(max_rec.payload) >= 8
                    else None
                ),
                'pens': pens,
            }
            if font_rec is not None:
                rt_font = _decode_logfont(font_rec.payload)
                if rt_font is not None:
                    rt_out['font'] = rt_font
            return rt_out

        if self.object_type_id != 16:
            return None
        tag_rec = self._first_record(RID_LINK_TAG)
        tid_rec = self._first_record(RID_DIRECT_TAG_ID)
        bg_rec = self._first_record(RID_TREND_BG_COLOR)
        border_rec = self._first_record(RID_TREND_BORDER_COLOR)
        h_rec = self._first_record(RID_TREND_H_DIVS)
        v_rec = self._first_record(RID_TREND_V_DIVS)

        grid_colors = []
        for grid_rid in RID_TREND_GRID_COLORS:
            grec = self._first_record(grid_rid)
            if grec is not None:
                cval = tlv.decode_u32(grec.payload)
                if cval is not None:
                    grid_colors.append(colorref_to_hex(cval))

        widths = [tlv.decode_u32(r.payload) for r in self._all_records(RID_TREND_PEN_WIDTH)]
        colors = [tlv.decode_u32(r.payload) for r in self._all_records(RID_TREND_PEN_COLOR)]
        pens = []
        for pen_idx in range(min(8, len(widths), len(colors))):
            w = widths[pen_idx]
            c = colors[pen_idx]
            if w is not None and c is not None:
                pens.append({
                    'pen': pen_idx + 1,
                    'width': w,
                    'color': colorref_to_hex(c),
                })

        bg_val = tlv.decode_u32(bg_rec.payload) if bg_rec is not None else None
        border_val = tlv.decode_u32(border_rec.payload) if border_rec is not None else None
        return {
            'tagname': tlv.decode_tlv_text(tag_rec.payload) if tag_rec is not None else None,
            'tag_id': tlv.decode_u32(tid_rec.payload) if tid_rec is not None else None,
            'bg_color': colorref_to_hex(bg_val) if bg_val is not None else None,
            'border_color': colorref_to_hex(border_val) if border_val is not None else None,
            'grid_colors': grid_colors,
            'h_divisions': tlv.decode_u32(h_rec.payload) if h_rec is not None else None,
            'v_divisions': tlv.decode_u32(v_rec.payload) if v_rec is not None else None,
            'pens': pens,
        }

    @property
    def links(self) -> list[dict[str, Any]]:
        return _decode_links(self.link_records)

    def collect_tags(self) -> set[str]:
        """Collect all referenced tag names across this object, its links, ArchestrA data, and children."""
        tags: set[str] = set()
        for link in self.links:
            if link.get('tagname'):
                tags.add(link['tagname'].split('.', 1)[0])
            if link.get('expression'):
                tags.update(_extract_tags_from_expression(link['expression']))
            if link.get('statement'):
                tags.update(_extract_tags_from_expression(link['statement']))
        # SmartSymbol body can carry direct 0x8004 expressions.
        for rec in self._all_records(RID_LINK_EXPR):
            tags.update(_extract_tags_from_expression(tlv.decode_tlv_text(rec.payload)))
        arch = self.archestra
        if arch:
            tags.update(arch['tags'])
        for child in self.children:
            tags.update(child.collect_tags())
        return tags

    def collect_archestra_symbols(self) -> set[str]:
        symbols: set[str] = set()
        arch = self.archestra
        if arch and arch['symbol_name']:
            symbols.add(arch['symbol_name'])
        for child in self.children:
            symbols.update(child.collect_archestra_symbols())
        return symbols

    def to_dict(
        self,
        *,
        index: int | None = None,
        window_map: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        """Convert this object into a clean, JSON-serializable report dictionary."""
        loc = self.location
        pen = self.pen
        brush = self.brush
        font = self.font
        caption = self.caption
        tooltip = self.tooltip
        arch = self.archestra
        wiz = self.wizard
        ax = self.activex
        links = _decode_links(self.link_records, window_map=window_map)

        properties: dict[str, Any] = {}
        if caption is not None:
            properties['Caption'] = caption
        if tooltip is not None:
            properties['Tooltip'] = tooltip
        if pen is not None:
            properties['Line Color'] = pen['color_hex']
            properties['Line Width'] = pen['width']
            properties['Line Style'] = pen['style_name']
        if brush is not None:
            properties['Fill Color'] = brush['color_hex']
            properties['Fill Style'] = brush['style_name']
        if font is not None:
            properties['Font'] = font['face_name']
            properties['Font Height'] = font['height']
        if self.control_kind:
            properties['Control Kind'] = self.control_kind
        if arch and arch['symbol_name']:
            properties['Object Name'] = arch['symbol_name']
        if arch and arch.get('instance_name'):
            properties['Instance Name'] = arch['instance_name']
        if wiz is not None:
            if wiz.get('kind'):
                properties['Wizard Kind'] = wiz['kind']
            if wiz.get('control_name') and 'Object Name' not in properties:
                properties['Object Name'] = wiz['control_name']
            if wiz.get('clsid'):
                properties['CLSID'] = wiz['clsid']
        if ax is not None:
            if ax.get('instance_name') and 'Object Name' not in properties:
                properties['Object Name'] = ax['instance_name']
            if ax.get('clsid') and 'CLSID' not in properties:
                properties['CLSID'] = ax['clsid']

        out: dict[str, Any] = {}
        if index is not None:
            out['index'] = index
        out['type'] = self.object_type
        out['type_id'] = self.object_type_id
        out['location'] = loc
        if self.bbox is not None:
            out['bbox'] = list(self.bbox)
        out['properties'] = properties
        if pen is not None:
            out['pen'] = pen
        if brush is not None:
            out['brush'] = brush
        if font is not None:
            out['font'] = font
        if caption is not None:
            out['caption'] = caption
        if tooltip is not None:
            out['tooltip'] = tooltip
        if self.object_type_id in (5, 6) and self.point_a is not None and self.point_b is not None:
            out['endpoints'] = [list(self.point_a), list(self.point_b)]
        elif self.point_a is not None:
            out['anchor'] = list(self.point_a)
        pts = self.points
        if pts:
            out['points'] = [list(p) for p in pts]
        cr = self.corner_radius
        if cr is not None:
            out['corner_radius'] = list(cr)
        if self.object_id is not None:
            out['object_id'] = self.object_id
        if self.control_kind is not None:
            out['control_kind'] = self.control_kind
        if arch is not None:
            out['archestra'] = arch
        if wiz is not None:
            out['wizard'] = wiz
        if ax is not None:
            out['activex'] = ax
        trend = self.trend
        if trend is not None:
            out['trend'] = trend
        out['links'] = links
        if self.children:
            out['children'] = [
                child.to_dict(index=i, window_map=window_map)
                for i, child in enumerate(self.children)
            ]
        return out


@dataclass
class WinDocument:
    """Lossless structured representation of an entire InTouch ``.win`` file."""

    header_records: list[WinToken]
    objects: list[WinObject]
    trailing_records: list[WinToken]

    def walk_objects(self) -> Iterable[WinObject]:
        """Yield top-level and nested objects in file order."""
        for root in self.objects:
            yield from _collect_descendants(root)

    def to_bytes(self) -> bytes:
        parts = [item.to_bytes() for item in self.header_records]
        parts.extend(obj.to_bytes() for obj in self.objects)
        parts.extend(item.to_bytes() for item in self.trailing_records)
        return b''.join(parts)

    def header_metadata(self) -> dict[str, Any]:
        """Decode window header fields and scripts from ``header_records``."""
        slots = ['on_show', 'while_showing', 'on_hide']
        info: dict[str, Any] = {
            'title': None,
            'comment': '',
            'width': None,
            'height': None,
            'screen_width': None,
            'screen_height': None,
            'bg_color': None,
            'format_version': None,
            'while_showing_ms': None,
            'on_show': '',
            'while_showing': '',
            'on_hide': '',
        }
        slot = -1
        pending: str | None = None
        for item in self.header_records:
            if not isinstance(item, tlv.TlvRecord):
                continue
            rid = item.rid
            if rid in (RID_BYTECODE_B, RID_BYTECODE_C, RID_BYTECODE_D):
                continue
            payload = item.payload
            if rid == RID_TITLE and (item.count > 0 or info['title'] is None):
                info['title'] = tlv.decode_tlv_text(payload)
            elif rid == RID_COMMENT:
                info['comment'] = tlv.decode_tlv_text(payload)
            elif rid == RID_WIN_WIDTH and info['width'] is None:
                info['width'] = tlv.decode_i32(payload)
            elif rid == RID_WIN_HEIGHT and info['height'] is None:
                info['height'] = tlv.decode_i32(payload)
            elif rid == RID_SCREEN_WIDTH and info['screen_width'] is None:
                info['screen_width'] = tlv.decode_i32(payload)
            elif rid == RID_SCREEN_HEIGHT and info['screen_height'] is None:
                info['screen_height'] = tlv.decode_i32(payload)
            elif rid == RID_FORMAT_VERSION and info['format_version'] is None:
                info['format_version'] = tlv.decode_u32(payload)
            elif rid == RID_BG_COLOR and len(payload) >= 3:
                info['bg_color'] = colorref_to_hex(
                    payload[0] | (payload[1] << 8) | (payload[2] << 16)
                )
            elif rid == RID_SCRIPT_FLAG:
                slot += 1
                flag = tlv.decode_i32(payload)
                pending = slots[slot] if (flag and slot < len(slots)) else None
            elif rid == RID_LINK_EXPR and pending is not None:
                info[pending] = tlv.decode_tlv_text(payload)
                pending = None
            elif rid in (RID_WHILE_SHOWING_MS, RID_WHILE_SHOWING_MS_V17):
                info['while_showing_ms'] = tlv.decode_i32(payload)
        return info

    @property
    def title(self) -> str | None:
        return self.header_metadata()['title']

    @property
    def width(self) -> int | None:
        return self.header_metadata()['width']

    @property
    def height(self) -> int | None:
        return self.header_metadata()['height']

    @property
    def bg_color(self) -> str | None:
        return self.header_metadata()['bg_color']


# ------------------------------------------------------------------ stream tokenizer & parser


def _tokenize_win(data: bytes, *, strict: bool = False) -> list[WinToken]:
    """Tokenize a ``.win`` binary stream into TLV records plus inline DIB/GOT escapes."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError('Input .win data must be bytes')
    buf = bytes(data)
    size = len(buf)
    if size < 12:
        raise ValueError('Invalid .win file: shorter than 12-byte TLV header')

    tokens: list[WinToken] = []
    pos = 0
    while pos < size:
        if pos + 12 > size:
            raise ValueError(f'Truncated TLV record header at offset {pos}')
        total, rid, count = struct.unpack_from('<III', buf, pos)
        if total < 12 or pos + total > size:
            raise ValueError(f'Malformed TLV record at offset {pos}: total={total}, rid=0x{rid:X}')
        raw = buf[pos:pos + total]
        rec = tlv.decode_record(raw, rid, count, pos, strict=strict)
        tokens.append(rec)
        pos += total

        # Escape 1: inline DIB immediately following 0x00D0 length record.
        if rid == RID_DIB_LEN:
            dib_len = tlv.decode_u32(rec.payload)
            if dib_len is None or pos + dib_len > size:
                raise ValueError(f'Malformed inline DIB after 0x00D0 at offset {pos}: len={dib_len}')
            if dib_len > 0:
                tokens.append(InlineBlob(kind='dib', raw=buf[pos:pos + dib_len], offset=pos))
                pos += dib_len

        # Escape 2: inline GOT blob (magic 0xABCD1235) immediately following 0x00E2.
        elif rid == RID_CONTROL_KIND and pos + 8 <= size:
            magic, payload_size = struct.unpack_from('<II', buf, pos)
            if magic == GOT_MAGIC:
                blob_end = pos + 8 + payload_size
                if blob_end > size:
                    raise ValueError(
                        f'Truncated inline GOT blob (0xABCD1235) at offset {pos}: payload_size={payload_size}'
                    )
                tokens.append(InlineBlob(kind='got', raw=buf[pos:blob_end], offset=pos))
                pos = blob_end

        if rid == RID_EOF and count == 0:
            if pos < size:
                tokens.append(InlineBlob(kind='trailing', raw=buf[pos:], offset=pos))
                pos = size
            break

    if strict:
        records = (r for r in tokens if isinstance(r, tlv.TlvRecord))
        for _ in tlv.checked_stream(records, size=size):
            pass
    return tokens


def _parse_object_at(tokens: Sequence[WinToken], idx: int) -> tuple[WinObject, int]:
    """Recursively parse one ``WinObject`` block + optional trailing ``0x31..0x800F`` links."""
    open_rec = tokens[idx]
    if not isinstance(open_rec, tlv.TlvRecord) or open_rec.rid not in OPEN_TO_CLOSE:
        raise ValueError(f'Expected object start record at token {idx}')
    close_rid = OPEN_TO_CLOSE[open_rec.rid]
    idx += 1
    body: list[WinToken | WinObject] = []
    close_rec: tlv.TlvRecord | None = None

    while idx < len(tokens):
        tok = tokens[idx]
        if isinstance(tok, tlv.TlvRecord):
            if tok.rid == close_rid:
                close_rec = tok
                idx += 1
                break
            if tok.rid in OPEN_TO_CLOSE:
                child, idx = _parse_object_at(tokens, idx)
                body.append(child)
                continue
            if tok.rid in CLOSE_RIDS:
                raise ValueError(
                    f'Mismatched object closing marker 0x{tok.rid:X} at offset {tok.offset} '
                    f'(expected 0x{close_rid:X})'
                )
        body.append(tok)
        idx += 1

    if close_rec is None:
        raise ValueError(
            f'Unterminated object starting with 0x{open_rec.rid:X} at offset {open_rec.offset}'
        )

    # Optional trailing animation link block (0x31 ... 0x800F).
    link_records: list[WinToken] = []
    if idx < len(tokens):
        nxt = tokens[idx]
        if isinstance(nxt, tlv.TlvRecord) and nxt.rid == RID_LINKS_START:
            link_records.append(nxt)
            idx += 1
            closed_links = False
            while idx < len(tokens):
                ltok = tokens[idx]
                link_records.append(ltok)
                idx += 1
                if isinstance(ltok, tlv.TlvRecord) and ltok.rid == RID_LINKS_END:
                    closed_links = True
                    break
            if not closed_links:
                raise ValueError(f'Unterminated 0x31 link block after object at offset {open_rec.offset}')

    return WinObject(
        open_record=open_rec,
        body=body,
        close_record=close_rec,
        link_records=link_records,
    ), idx


def parse_win(data: bytes, *, strict: bool = False) -> WinDocument:
    """Parse a complete ``.win`` binary file into a lossless :class:`WinDocument`."""
    tokens = _tokenize_win(data, strict=strict)
    header_records: list[WinToken] = []
    objects: list[WinObject] = []
    trailing_records: list[WinToken] = []

    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if isinstance(tok, tlv.TlvRecord) and (
            tok.rid in OPEN_RIDS or tok.rid in (RID_OBJECTS_END, RID_EOF)
        ):
            break
        header_records.append(tok)
        idx += 1

    while idx < n:
        tok = tokens[idx]
        if isinstance(tok, tlv.TlvRecord) and tok.rid in OPEN_RIDS:
            obj, idx = _parse_object_at(tokens, idx)
            objects.append(obj)
            continue
        break

    while idx < n:
        trailing_records.append(tokens[idx])
        idx += 1

    return WinDocument(
        header_records=header_records,
        objects=objects,
        trailing_records=trailing_records,
    )


def checked_window(path: Path, title: str) -> WinDocument:
    """Strict boundary for reports and edits. Keep parse_win lossless for diagnostics."""
    if not path.is_file():
        raise ValueError(f'File not found: {path.name}')
    raw = path.read_bytes()
    if not raw.startswith(struct.pack('<III', 12, 0x32, 0)):
        raise ValueError(f'Invalid window start marker in {path.name}')
    try:
        doc = parse_win(raw, strict=True)
        for obj in doc.walk_objects():
            _validate_object_frame(obj)
    except (ValueError, RecursionError, struct.error) as exc:
        raise ValueError(f'Incomplete window {path.name}: {exc}') from exc
    meta = doc.header_metadata()
    end = [(t.rid, t.count) for t in doc.trailing_records if isinstance(t, tlv.TlvRecord)]
    if end != [(RID_OBJECTS_END, 0), (RID_EOF, 0)]:
        raise ValueError(f'Incomplete window {path.name}: missing or unexpected end markers')
    if not meta['title'] or meta['title'] != title:
        raise ValueError(f'Window title does not match index: {path.name} ({title!r})')
    required = (0x32, RID_FORMAT_VERSION, RID_TITLE, RID_WIN_WIDTH, RID_WIN_HEIGHT,
                RID_SCREEN_WIDTH, RID_SCREEN_HEIGHT)
    ids = [r.rid for r in doc.header_records if isinstance(r, tlv.TlvRecord)]
    if (any(ids.count(rid) != 1 for rid in required) or not meta['format_version']
            or any((meta[k] or 0) <= 0 for k in ('width', 'height', 'screen_width', 'screen_height'))):
        raise ValueError(f'Incomplete window header: {path.name}')
    return doc


def _validate_object_frame(obj: WinObject) -> None:
    types = obj._all_records(RID_OBJ_TYPE)
    if len(types) != 1 or len(types[0].payload) != 4:
        raise ValueError(f'Invalid object type at offset {obj.open_record.offset}')
    lengths = obj._all_records(RID_ARCHESTRA_LEN)
    symbols = obj._all_records(RID_ARCHESTRA_DATA)
    if lengths or symbols:
        if (len(lengths) != 1 or len(symbols) != 1 or len(lengths[0].payload) != 4
                or tlv.decode_u32(lengths[0].payload) != len(symbols[0].payload)):
            raise ValueError(f'Invalid ArchestrA length at offset {obj.open_record.offset}')
    for rec in obj.records:
        if rec.rid in (RID_BBOX, RID_WIZARD_BBOX) and len(rec.payload) != 16:
            raise ValueError(f'Invalid object bounds at offset {rec.offset}')
        if rec.rid in (RID_LINK_START, RID_LINK_END, RID_LINKS_START, RID_LINKS_END):
            raise ValueError(f'Unexpected link delimiter inside object at offset {rec.offset}')
    if not obj.link_records:
        return
    opened = typed = False
    for r in obj.link_records[1:-1]:
        if not isinstance(r, tlv.TlvRecord):
            raise ValueError(f'Unexpected inline blob in link at offset {r.offset}')
        if r.rid in (RID_LINK_START, RID_LINK_END) and r.count:
            raise ValueError(f'Invalid link delimiter at offset {r.offset}')
        if r.rid == RID_SHOW_GRAPHIC_WIN and len(r.payload) != 4:
            raise ValueError(f'Invalid window number at offset {r.offset}')
        if r.rid == RID_LINK_START and not opened:
            opened, typed = True, False
        elif r.rid == RID_LINK_END and opened and typed:
            opened = False
        elif r.rid == RID_LINK_TYPE and opened and not typed and len(r.payload) == 4:
            typed = True
        elif not opened or r.rid in (RID_LINK_START, RID_LINK_END, RID_LINK_TYPE, RID_LINKS_START):
            raise ValueError(f'Malformed animation link at offset {r.offset}')
    if opened:
        raise ValueError(f'Missing link end 0x800E at offset {obj.link_records[-1].offset}')


def serialize_win(doc: WinDocument) -> bytes:
    """Serialize a :class:`WinDocument` back to exact binary ``.win`` bytes."""
    return doc.to_bytes()


ALARM_VIEWER = '2f19f8ad-75e6-4828-b1c1-2857e4faf9ce'
CHECKBOX = re.compile(r'CheckBox(?:_?\d+)?', re.IGNORECASE)
MAX_EXAMPLES = 20


class WindowAudit:
    """Accumulate bounded diagnostics during a single pass over the parsed documents."""

    def __init__(self, mapping: dict | None, reference: dict | None = None):
        self.mapping = mapping
        self.reference = reference
        self.rows = []
        self.counts = Counter()
        self.symbols = 0
        self.windows = 0

    def inspect(self, number: int, doc: WinDocument) -> None:
        self.windows += 1
        findings = Counter()
        examples = {}
        local_map = self.mapping['windows'].get(number, []) if self.mapping else []

        def finding(code: str, index: int, **detail) -> None:
            findings[code] += 1
            group = examples.setdefault(code, [])
            if len(group) < MAX_EXAMPLES:
                group.append(dict(walk_index=index, **detail))

        width, height = doc.width, doc.height
        for i, obj in enumerate(doc.walk_objects()):
            kind = obj.object_type_id
            # A wizard and its embedded control are a single risk, not two controls.
            if kind == 21:
                clsid = (obj.activex or {}).get('clsid', '')
                if clsid.strip('{}').casefold() == ALARM_VIEWER:
                    finding('alarm_viewer', i)
            if kind == 19 and any(c.object_type_id == 18 for c in obj.children):
                name = (obj.wizard or {}).get('control_name', '')
                if isinstance(name, str) and CHECKBOX.fullmatch(name):
                    finding('checkbox', i)
            box = obj.bbox
            if box is not None and width and height:
                x, y, right, bottom = box
                if (x >= width or y >= height or right < 0 or bottom < 0
                        or (right == 0 and x < 0) or (bottom == 0 and y < 0)):
                    finding('outside_canvas', i, bounds=list(box), type_id=kind)
                elif x < 0 or y < 0 or right > width or bottom > height:
                    finding('clipped', i, bounds=list(box), type_id=kind)
            if kind != 24:
                continue
            self.symbols += 1
            data = obj.archestra or {}
            local = data.get('local_symbol_index')
            symbol = data.get('raw_name')
            if not isinstance(local, int) or not 0 <= local < len(local_map) or not isinstance(symbol, str):
                finding('unresolved_symbol', i, local_index=local)
                continue
            slot = local_map[local]
            names = self.mapping['symbols']
            if not 0 <= slot < len(names) or names[slot].casefold() != symbol.casefold():
                finding('unresolved_symbol', i, local_index=local, global_index=slot)
            elif self.reference is not None:
                reference = self.reference['symbols']
                actual = reference[slot] if slot < len(reference) else None
                if actual is None or actual.casefold() != symbol.casefold():
                    finding('reference_mismatch', i, global_index=slot, symbol=symbol, reference=actual)
        if findings:
            self.rows.append(dict(number=number, window=doc.title, width=doc.width, height=doc.height,
                                  counts=dict(findings), examples=examples))
            self.counts.update(findings)

    def result(self, errors: list[dict]) -> dict:
        risks = [row['number'] for row in self.rows
                 if row['counts'].get('alarm_viewer') or row['counts'].get('checkbox')]
        result = dict(scanned_windows=self.windows, archestra_objects=self.symbols,
                      counts=dict(self.counts), findings=self.rows, errors=errors,
                      native_print_risk_windows=risks, galaxy_queried=False,
                      scan_complete=not errors and bool(self.windows))
        if self.reference is not None:
            ref = self.reference['symbols']
            local = self.mapping['symbols'] if self.mapping else []
            result['reference_comparison'] = dict(
                local_symbols=len(local), reference_symbols=len(ref),
                ordered_lists_match=[s.casefold() for s in local] == [s.casefold() for s in ref],
            )
        return result


@dataclass
class WindowDependencies:
    """Cross-file checks shared by reports and transactions. Never resolve links by title alone."""

    titles: dict[int, str]
    mapping: dict | None
    navigation: dict[int, set[int]] = field(default_factory=dict)
    controls: set[int] = field(default_factory=set)
    symbols: set[int] = field(default_factory=set)
    instances: dict[str, int] = field(default_factory=dict)

    @classmethod
    def read(cls, app: Path, titles: dict[int, str]) -> WindowDependencies:
        mapping = read_archestra_mapping(app)
        if mapping is not None:
            missing = mapping['windows'].keys() - titles.keys()
            if missing:
                raise ValueError(f'{MAPPING_TABLE_FILE}: unknown window numbers {sorted(missing)}')
            if serialize_archestra_mapping(mapping) != (app / MAPPING_TABLE_FILE).read_bytes():
                raise ValueError(f'Cannot rewrite {MAPPING_TABLE_FILE} losslessly')
        return cls(titles, mapping)

    def inspect(self, number: int, doc: WinDocument) -> None:
        targets = self.navigation[number] = set()
        if any(_contains_activex(obj) for obj in doc.objects):
            self.controls.add(number)
        for root in doc.objects:
            for obj in _collect_descendants(root):
                for link in obj.links:
                    if link['type_id'] not in (403, 404):
                        continue
                    nums = link.get('window_numbers', [])
                    if not nums or link.get('show_graphic', {}).get('count') != len(nums):
                        raise ValueError(f'{doc.title}: malformed Show/Hide Window link')
                    for n in nums:
                        if n not in self.titles:
                            raise ValueError(f'{doc.title}: navigation target {n} missing from ww_wdws.ndx')
                        targets.add(n)
                ax = obj.activex
                if ax and ax.get('instance_name'):
                    self._register(number, 'ActiveX', ax['instance_name'])
                data = obj._first_record(RID_ARCHESTRA_DATA)
                if data is None and obj.object_type_id != 24:
                    continue
                self.symbols.add(number)
                parsed = parse_archestra_blob(data.payload) if data else None
                if not parsed or encode_archestra_blob(parsed) != data.payload:
                    raise ValueError(f'{doc.title}: unsupported or incomplete ArchestrA symbol')
                self._register(number, 'ArchestrA', parsed['qual_name'])
                local = parsed['local_symbol_index']
                ids = self.mapping['windows'].get(number, []) if self.mapping else []
                if (local >= len(ids)
                        or self.mapping['symbols'][ids[local]].casefold() != parsed['raw_name'].casefold()):
                    raise ValueError(f'{doc.title}: {MAPPING_TABLE_FILE} does not resolve '
                                     f'{parsed["raw_name"]!r} at local index {local} in window {number}')

    def _register(self, number: int, kind: str, name: str) -> None:
        key = f'{kind}:{name.casefold()}'
        if not name or key in self.instances:
            raise ValueError(f'Invalid or duplicate {kind} instance {name!r} in window {number}')
        self.instances[key] = number

    def plan(self, changes: list[dict], screens: dict, *, offline: bool) -> dict:
        """Follow live window identities through a batch, even when a file number is reused."""
        numbers = {title.casefold(): n for n, title in self.titles.items()}
        names = dict(self.titles)
        identities = {n: n for n in names}
        outgoing = self.navigation.copy()
        controls = self.controls.copy()
        symbols = self.symbols.copy()
        mapping = self.mapping
        if mapping:
            mapping = {**mapping, 'windows': mapping['windows'].copy(),
                       'windows_order': mapping['windows_order'].copy()}
        updates = []
        for step, change in enumerate(changes, start=1):
            action = change['action']
            key = change.get('window', '').casefold()
            src = numbers.get(key)
            if action == 'update_properties':
                continue
            if action == 'rename':
                del numbers[key]
                names[src] = change['new_name']
                numbers[names[src].casefold()] = src
                continue
            screen = screens[change['screen_id']] if 'screen_id' in change else None
            same = action == 'replace' and screen.title.casefold() == key and offline
            if action in ('delete', 'replace'):
                if mapping and src in mapping['windows']:
                    updates.append({'remove': src})
                    mapping['windows_order'].remove(src)
                    del mapping['windows'][src]
                symbols.discard(src)
                controls.discard(src)
                if not same:
                    del names[src], numbers[key], identities[src], outgoing[src]
                if action == 'delete':
                    continue
            num = src if same else winfiles.next_window_number(names.items())
            if not same:
                identities[num] = -step  # each creation is distinct, even at the same number
            if action == 'duplicate':
                if src in controls:
                    raise ValueError(f'Cannot duplicate {names[src]!r}: ActiveX instance registration '
                                     'cannot be duplicated safely offline')
                names[num] = change['new_name']
                outgoing[num] = outgoing[src]
                if src in symbols:
                    symbols.add(num)
                    ids = mapping['windows'][src].copy()
                    mapping['windows_order'].append(num)
                    mapping['windows'][num] = ids
                    updates.append({'duplicate': src, 'number': num, 'step': step, 'indices': ids})
            else:
                names[num] = screen.title
                outgoing[num] = set()
                for title in screen.target_windows():
                    target = numbers.get(title.casefold())
                    if target is None:
                        if offline:
                            raise ValueError(f'Navigation target {title!r} must exist before {screen.title!r}')
                        continue
                    outgoing[num].add(identities[target])
            numbers[names[num].casefold()] = num
        live = set(identities.values())
        for num, refs in outgoing.items():
            for missing in refs - live:
                raise ValueError(f'Navigation from {names[num]!r} to {self.titles.get(missing, missing)!r} '
                                 'would break or target a different window. Remove the link first.')
        result = {'expected_index': {title: n for n, title in names.items()}} if offline else {}
        if offline and updates:
            result['mapping_updates'] = updates
            result['mapping_expected_sha256'] = hashlib.sha256(serialize_archestra_mapping(mapping)).hexdigest()
        return result


def apply_window_mapping(app: Path, updates: list[dict], expected: str) -> None:
    mapping = read_archestra_mapping(app)
    if mapping is None:
        raise ValueError(f'Missing {MAPPING_TABLE_FILE}')
    for item in updates:
        if 'remove' in item:
            n = item['remove']
            mapping['windows_order'].remove(n)
            del mapping['windows'][n]
        else:
            n = item['number']
            if n in mapping['windows'] or mapping['windows'][item['duplicate']] != item['indices']:
                raise ValueError(f'Unexpected {MAPPING_TABLE_FILE} entry for window {n}')
            mapping['windows_order'].append(n)
            mapping['windows'][n] = item['indices']
    write_archestra_mapping(app, mapping)
    if hashlib.sha256((app / MAPPING_TABLE_FILE).read_bytes()).hexdigest() != expected:
        raise ValueError(f'{MAPPING_TABLE_FILE} does not match the plan')


def requalify_window_symbols(data: bytes, number: int) -> bytes:
    """Like copy_object into an empty window, preserving original sequence and local indices."""
    doc = parse_win(data)
    for obj in _collect_archestra_objects(doc.objects):
        record = obj._first_record(RID_ARCHESTRA_DATA)
        parsed = parse_archestra_blob(record.payload)
        if not parsed or encode_archestra_blob(parsed) != record.payload:
            raise ValueError('Cannot duplicate an unrecognized ArchestrA symbol')
        parsed['qual_name'] = f'Window{number}.{parsed["instance_name"]}'
        _set_archestra_records(obj, encode_archestra_blob(parsed))
    return doc.to_bytes()


# ------------------------------------------------------------------ offline window report


def window_document_to_report(
    doc: WinDocument,
    *,
    file_name: str = '',
    window_map: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Convert a parsed :class:`WinDocument` into a structured offline window report dict."""
    hdr = doc.header_metadata()
    scripts = {
        'on_show': hdr['on_show'],
        'while_showing': hdr['while_showing'],
        'on_hide': hdr['on_hide'],
        'while_showing_ms': hdr['while_showing_ms'],
    }
    window_scripts = {k: hdr[k] for k in ('on_show', 'while_showing', 'on_hide') if hdr[k]}

    objects_out: list[dict[str, Any]] = []
    tag_set: set[str] = set()
    archestra_set: set[str] = set()

    for script_text in (hdr['on_show'], hdr['while_showing'], hdr['on_hide']):
        tag_set.update(_extract_tags_from_expression(script_text))

    for i, obj in enumerate(doc.objects):
        objects_out.append(obj.to_dict(index=i, window_map=window_map))
        tag_set.update(obj.collect_tags())
        archestra_set.update(obj.collect_archestra_symbols())

    tags_sorted = sorted(tag_set, key=str.casefold)
    archestra_sorted = sorted(archestra_set, key=str.casefold)

    return {
        'title': hdr['title'],
        'file': file_name,
        'width': hdr['width'],
        'height': hdr['height'],
        'screen_width': hdr['screen_width'],
        'screen_height': hdr['screen_height'],
        'bg_color': hdr['bg_color'],
        'format_version': hdr['format_version'],
        'comment': hdr['comment'],
        'scripts': scripts,
        'window_scripts': window_scripts,
        'objects': objects_out,
        'object_count': len(objects_out),
        'tags_referenced': tags_sorted,
        'tags': tags_sorted,
        'archestra_symbols': archestra_sorted,
    }


def parse_window_file(
    path: Path | str,
    *,
    window_map: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Parse a single ``.win`` file offline and return a structured window report dict."""
    win_path = Path(path)
    doc = parse_win(win_path.read_bytes())
    return window_document_to_report(doc, file_name=win_path.name, window_map=window_map)


def _render_report_html(report: dict[str, Any]) -> str:
    """Render a window report HTML page compatible with :func:`windows.parse_report`."""
    title = report.get('title') or report.get('file') or 'Window'
    lines: list[str] = [
        '<html><head><meta charset="utf-8">',
        f'<title>{html_mod.escape(title)}</title></head><body>',
    ]

    def add_line(text: str = '') -> None:
        lines.append(f'{text}<br>')

    add_line(f'Window: {html_mod.escape(title)}')
    if report.get('comment'):
        add_line(f'Comment: {html_mod.escape(report["comment"])}')
    if report.get('width') is not None and report.get('height') is not None:
        add_line(f'Dimensions: {report["width"]} x {report["height"]}')
    if report.get('bg_color'):
        add_line(f'Background Color: {color_hex_to_rgb_str(report["bg_color"])}')

    ws = report.get('window_scripts') or {}
    if any(ws.values()):
        add_line(f'Window Scripts for {html_mod.escape(title)}')
        for key, heading in (
            ('on_show', 'Script on Show:'),
            ('while_showing', 'Script While Showing:'),
            ('on_hide', 'Script on Hide:'),
        ):
            body = ws.get(key)
            if body:
                add_line(heading)
                for sline in body.replace('\r\n', '\n').split('\n'):
                    add_line('            ' + html_mod.escape(sline))

    for obj in report.get('objects', []):
        add_line(f'Object Type: {html_mod.escape(str(obj["type"]))}')
        loc = obj.get('location')
        if loc is not None:
            left = loc['x']
            top = loc['y']
            right = left + loc['width']
            bottom = top + loc['height']
            add_line(f'    Location: left: {left} top: {top} right: {right} bottom: {bottom}')
        props = obj.get('properties') or {}
        if 'Caption' in props:
            add_line(f'    Caption: {html_mod.escape(str(props["Caption"]))}')
        if 'Object Name' in props:
            add_line(f'    Object Name: {html_mod.escape(str(props["Object Name"]))}')
        if 'Instance Name' in props:
            add_line(f'    Instance Name: {html_mod.escape(str(props["Instance Name"]))}')
        if 'Tooltip' in props:
            add_line(f'    Tooltip: {html_mod.escape(str(props["Tooltip"]))}')
        arch = obj.get('archestra')
        if isinstance(arch, dict):
            for cp in arch.get('custom_properties') or ():
                add_line(
                    f'    Custom Property: {html_mod.escape(str(cp["name"]))} = '
                    f'{html_mod.escape(str(cp["value"]))} ({html_mod.escape(str(cp.get("mode", "")))})'
                )
            for s_orig, s_repl in (arch.get('substitute_strings') or {}).items():
                add_line(
                    f'    Substitute String: {html_mod.escape(str(s_orig))} = {html_mod.escape(str(s_repl))}'
                )
        pen = obj.get('pen')
        if pen is not None:
            add_line(f'    Line Color: {color_hex_to_rgb_str(pen["color_hex"])}')
        brush = obj.get('brush')
        if brush is not None:
            add_line(f'    Fill Color: {color_hex_to_rgb_str(brush["color_hex"])}')
        font = obj.get('font')
        if font is not None:
            add_line(f'    Font: {html_mod.escape(font["face_name"])}')
        for link in obj.get('links', []):
            add_line('    Link:')
            if link.get('type'):
                add_line(f'        Type: {html_mod.escape(str(link["type"]))}')
            if link.get('expression') is not None:
                add_line(f'        Expression: {html_mod.escape(str(link["expression"]))}')
            if link.get('tagname') is not None:
                add_line(f'        Tagname: {html_mod.escape(str(link["tagname"]))}')
            if link.get('windows'):
                add_line(f'        Windows: {html_mod.escape(", ".join(link["windows"]))}')
            if link.get('statement'):
                add_line('        Statement:')
                for sline in str(link['statement']).replace('\r\n', '\n').split('\n'):
                    add_line('            ' + html_mod.escape(sline))

    tags = report.get('tags_referenced') or []
    add_line(f'Database entries used in {html_mod.escape(title)}')
    if tags:
        add_line(' '.join(html_mod.escape(t) for t in tags))

    lines.append('</body></html>')
    return '\n'.join(lines) + '\n'


def build_offline_report(
    app: Path | str,
    window_titles: list[str] | None = None,
    out_dir: Path | str | None = None,
    *,
    published_app: Path | None = None,
    window_digest: str | None = None,
) -> dict[str, Any]:
    """Generate a complete 100% offline window report from ``ww_wdws.ndx`` + ``.win`` files.

    Optionally writes per-window ``.svg`` previews, WindowMaker-compatible ``.html``
    pages, ``appinfo.txt`` index (parseable by :func:`windows.report_windows` and
    :func:`windows.parse_report`), and ``report.json`` into ``out_dir``.
    """
    app_path = Path(app)
    if not app_path.is_dir():
        raise ValueError(f'Application directory not found: {app_path}')

    entries = read_window_index(app_path)
    window_map = {entry['number']: entry['title'] for entry in entries}

    if window_titles is not None:
        by_cf = {entry['title'].casefold(): entry for entry in entries}
        selected: list[dict[str, Any]] = []
        seen_cf: set[str] = set()
        for wanted in window_titles:
            if not isinstance(wanted, str) or not wanted.strip():
                raise ValueError(f'Invalid window title filter: {wanted!r}')
            cf = wanted.casefold()
            if cf not in by_cf:
                raise ValueError(f'Window not found in ww_wdws.ndx: {wanted!r}')
            if cf not in seen_cf:
                seen_cf.add(cf)
                selected.append(by_cf[cf])
    else:
        selected = list(entries)

    out_path = Path(out_dir) if out_dir is not None else None
    if out_path is not None:
        out_path.mkdir(parents=True, exist_ok=True)

    windows_list: list[dict[str, Any]] = []
    windows_by_title: dict[str, dict[str, Any]] = {}
    all_tags: set[str] = set()
    all_symbols: set[str] = set()
    errors: list[dict[str, str]] = []
    try:
        winfiles.read_index_file(app_path, strict=True)
    except ValueError as exc:
        errors.append({'file': 'ww_wdws.ndx', 'error': str(exc)})
    indexed = {f"win{entry['number']:05d}.win" for entry in entries}
    for path in app_path.glob('win[0-9][0-9][0-9][0-9][0-9].win'):
        if path.name.casefold() not in indexed:
            errors.append({'file': path.name, 'error': 'File missing from ww_wdws.ndx'})
    meta = project_meta.detect_project_release(app_path)
    if meta.get('format_conflict'):
        errors.append({'file': 'ww_wdws.ndx', 'error': 'Conflicting project and window formats'})
    try:
        dependencies = WindowDependencies.read(app_path, window_map)
    except (OSError, ValueError) as exc:
        dependencies = None
        errors.append({'file': MAPPING_TABLE_FILE, 'error': str(exc)})
    audit = WindowAudit(dependencies.mapping if dependencies else None)
    appinfo_links: list[str] = []

    for entry in selected:
        num = entry['number']
        index_title = entry['title']
        stem = f'win{num:05d}'
        win_path = app_path / f'{stem}.win'
        if not win_path.is_file():
            errors.append({'window': index_title, 'file': win_path.name, 'error': 'File not found'})
            continue
        try:
            doc = checked_window(win_path, index_title)
            wrep = window_document_to_report(doc, file_name=win_path.name, window_map=window_map)
            audit.inspect(num, doc)
        except (ValueError, struct.error, OSError) as exc:
            errors.append({'window': index_title, 'file': win_path.name, 'error': str(exc)})
            continue

        if (wrep['format_version'] not in (2020, 2160)
                or project_meta.format_version_to_release(wrep['format_version'])[1] != meta['family']):
            errors.append({'window': index_title, 'file': win_path.name, 'error': 'Unsupported or mixed window format'})
        wrep['number'] = num
        wrep['index_title'] = index_title
        if dependencies:
            try:
                dependencies.inspect(num, doc)
            except ValueError as exc:
                # Keep readable details for diagnostics, but never authorize edits with this report.
                errors.append({'window': index_title, 'file': win_path.name, 'error': str(exc)})

        if out_path is not None:
            svg_file = out_path / f'{stem}.svg'
            svg_file.write_text(render_window_svg(doc), encoding='utf-8')
            html_file = out_path / f'{stem}.html'
            html_file.write_text(_render_report_html(wrep), encoding='utf-8')
            wrep['svg_path'] = str(svg_file)
            wrep['html_path'] = str(html_file)
            appinfo_links.append(f'<a href="{html_file.name}">{html_mod.escape(index_title)}</a><br>')

        all_tags.update(wrep['tags_referenced'])
        all_symbols.update(wrep['archestra_symbols'])
        windows_list.append(wrep)
        windows_by_title[index_title] = wrep

    result: dict[str, Any] = {
        'app': str(published_app or app_path),
        'window_digest': window_digest,
        'mode': 'offline',
        'window_count': len(windows_list),
        'windows': windows_list,
        'windows_by_title': windows_by_title,
        'tags_referenced': sorted(all_tags, key=str.casefold),
        'archestra_symbols': sorted(all_symbols, key=str.casefold),
        'preflight': audit.result(errors),
        'out_dir': str(out_path) if out_path is not None else None,
        'errors': errors,
    }

    if out_path is not None:
        appinfo_path = out_path / 'appinfo.txt'
        appinfo_html = (
            '<html><head><meta charset="utf-8"><title>Application Information</title></head><body>\n'
            + '\n'.join(appinfo_links)
            + '\n</body></html>\n'
        )
        appinfo_path.write_text(appinfo_html, encoding='utf-8')
        report_json_path = out_path / 'report.json'
        # Keep the in-memory API, but persist each object tree only once.
        index = {**result, 'schema_version': 2, 'windows': [], 'windows_by_title': {}}
        for window in windows_list:
            name = f"win{window['number']:05d}.json"
            payload = json.dumps(window, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            atomic_write_bytes(out_path / name, payload)
            summary = {k: window[k] for k in ('number', 'title', 'index_title', 'file', 'width',
                                               'height', 'format_version', 'object_count')}
            index['windows'].append({**summary, 'details': name})
            index['windows_by_title'][window['index_title']] = name
        atomic_write_bytes(report_json_path, json.dumps(index, ensure_ascii=False).encode('utf-8'))
        result['appinfo_path'] = str(appinfo_path)
        result['report_json_path'] = str(report_json_path)

    return result


# ------------------------------------------------------------------ offline SVG renderer


def _clean_xml_text(text: str) -> str:
    return _XML_CTRL_RE.sub('', text)


def _xml_text(text: str) -> str:
    return xml_escape(_clean_xml_text(text))


def _xml_attr(value: Any) -> str:
    return xml_quoteattr(_clean_xml_text(str(value)))


def _svg_stroke_attrs(pen: dict[str, Any] | None, *, default_color: str = '#000000') -> str:
    if pen is None:
        return f'stroke={_xml_attr(default_color)} stroke-width="1"'
    if pen['style'] == 5:  # PS_NULL
        return 'stroke="none"'
    width = max(1, pen['width']) if pen['width'] > 0 else 1
    attrs = [f'stroke={_xml_attr(pen["color_hex"])}', f'stroke-width="{width}"']
    dash_map = {
        1: '6,3',        # PS_DASH
        2: '2,2',        # PS_DOT
        3: '6,2,2,2',    # PS_DASHDOT
        4: '6,2,2,2,2,2',  # PS_DASHDOTDOT
    }
    if pen['style'] in dash_map:
        attrs.append(f'stroke-dasharray="{dash_map[pen["style"]]}"')
    return ' '.join(attrs)


def _svg_fill_attr(brush: dict[str, Any] | None, *, default_fill: str = 'none') -> str:
    if brush is None:
        return f'fill={_xml_attr(default_fill)}'
    if brush['style'] == 1:  # BS_NULL / HOLLOW
        return 'fill="none"'
    return f'fill={_xml_attr(brush["color_hex"])}'


def _render_labeled_box(
    x: int,
    y: int,
    w: int,
    h: int,
    label: str,
    *,
    fill: str,
    stroke: str,
    text_color: str = '#1F2937',
    data_type: str,
) -> str:
    rw = max(1, w)
    rh = max(1, h)
    font_size = max(9, min(14, rh // 3 if rh >= 18 else 9))
    cx = x + rw / 2
    cy = y + rh / 2
    return (
        f'<g data-type={_xml_attr(data_type)}>'
        f'<rect x="{x}" y="{y}" width="{rw}" height="{rh}" '
        f'fill={_xml_attr(fill)} stroke={_xml_attr(stroke)} stroke-width="1" stroke-dasharray="4,2"/>'
        f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" dominant-baseline="central" '
        f'font-family="sans-serif" font-size="{font_size}" fill={_xml_attr(text_color)}>'
        f'{_xml_text(label)}</text>'
        '</g>'
    )


def _render_object_svg(obj: WinObject) -> str:
    tid = obj.object_type_id
    otype = obj.object_type
    pen = obj.pen
    brush = obj.brush
    bbox = obj.bbox

    # Container objects: render children in z-order.
    if obj.children:
        inner = ''.join(_render_object_svg(child) for child in obj.children)
        return f'<g data-type={_xml_attr(otype)}>{inner}</g>'

    # Lines / HVLines (5, 6)
    if tid in (5, 6):
        pa, pb = obj.point_a, obj.point_b
        if pa is None or pb is None:
            if bbox is None:
                return ''
            pa, pb = (bbox[0], bbox[1]), (bbox[2], bbox[3])
        return (
            f'<line data-type={_xml_attr(otype)} '
            f'x1="{pa[0]}" y1="{pa[1]}" x2="{pb[0]}" y2="{pb[1]}" '
            f'{_svg_stroke_attrs(pen)}/>'
        )

    # Polygon (7) / Polyline (8)
    if tid in (7, 8):
        pts = obj.points
        if not pts:
            return ''
        pts_str = ' '.join(f'{px},{py}' for px, py in pts)
        if tid == 7:
            return (
                f'<polygon data-type="Polygon" points={_xml_attr(pts_str)} '
                f'{_svg_fill_attr(brush)} {_svg_stroke_attrs(pen)}/>'
            )
        return (
            f'<polyline data-type="Polyline" points={_xml_attr(pts_str)} '
            f'fill="none" {_svg_stroke_attrs(pen)}/>'
        )

    if bbox is None:
        return ''
    left, top, right, bottom = bbox
    w = max(0, right - left)
    h = max(0, bottom - top)

    # Rectangle (9)
    if tid == 9:
        return (
            f'<rect data-type="Rectangle" x="{left}" y="{top}" width="{w}" height="{h}" '
            f'{_svg_fill_attr(brush)} {_svg_stroke_attrs(pen)}/>'
        )

    # RoundRect (10)
    if tid == 10:
        cr = obj.corner_radius or (0, 0)
        rx = max(0, cr[0] / 2.0)
        ry = max(0, cr[1] / 2.0)
        return (
            f'<rect data-type="RoundRect" x="{left}" y="{top}" width="{w}" height="{h}" '
            f'rx="{rx:.1f}" ry="{ry:.1f}" {_svg_fill_attr(brush)} {_svg_stroke_attrs(pen)}/>'
        )

    # Ellipse (3)
    if tid == 3:
        cx = left + w / 2.0
        cy = top + h / 2.0
        rx = w / 2.0
        ry = h / 2.0
        return (
            f'<ellipse data-type="Ellipse" cx="{cx:.1f}" cy="{cy:.1f}" rx="{rx:.1f}" ry="{ry:.1f}" '
            f'{_svg_fill_attr(brush)} {_svg_stroke_attrs(pen)}/>'
        )

    # Text (13)
    if tid == 13:
        caption = obj.caption or ''
        font = obj.font
        face = (font['face_name'] if font and font['face_name'] else 'sans-serif')
        font_size = max(8, abs(font['height'])) if (font and font['height']) else max(10, h or 13)
        weight = 'bold' if (font and font['weight'] >= 600) else 'normal'
        fstyle = 'italic' if (font and font['italic']) else 'normal'
        fill = pen['color_hex'] if pen is not None else '#000000'
        align = obj.align
        if align == 1:
            anchor = 'middle'
            tx = left + w / 2.0
        elif align == 2:
            anchor = 'end'
            tx = float(right)
        else:
            anchor = 'start'
            tx = float(left)
        text_lines = caption.replace('\r\n', '\n').split('\n')
        base_y = top + font_size * 0.85
        if len(text_lines) == 1:
            return (
                f'<text data-type="Text" x="{tx:.1f}" y="{base_y:.1f}" '
                f'text-anchor="{anchor}" font-family={_xml_attr(face)} '
                f'font-size="{font_size}" font-weight="{weight}" font-style="{fstyle}" '
                f'fill={_xml_attr(fill)}>{_xml_text(text_lines[0])}</text>'
            )
        tspans = ''.join(
            f'<tspan x="{tx:.1f}" dy="{0 if idx == 0 else font_size * 1.15:.1f}">{_xml_text(line)}</tspan>'
            for idx, line in enumerate(text_lines)
        )
        return (
            f'<text data-type="Text" x="{tx:.1f}" y="{base_y:.1f}" '
            f'text-anchor="{anchor}" font-family={_xml_attr(face)} '
            f'font-size="{font_size}" font-weight="{weight}" font-style="{fstyle}" '
            f'fill={_xml_attr(fill)}>{tspans}</text>'
        )

    # Button (17)
    if tid == 17:
        caption = obj.caption or ''
        font = obj.font
        face = (font['face_name'] if font and font['face_name'] else 'Tahoma')
        font_size = max(9, abs(font['height'])) if (font and font['height']) else 13
        weight = 'bold' if (font and font['weight'] >= 600) else 'normal'
        fstyle = 'italic' if (font and font['italic']) else 'normal'
        text_color = pen['color_hex'] if pen is not None else '#000000'
        cx = left + w / 2.0
        cy = top + h / 2.0
        return (
            '<g data-type="Button">'
            f'<rect x="{left}" y="{top}" width="{w}" height="{h}" fill="#D4D0C8" stroke="#404040" stroke-width="1"/>'
            f'<line x1="{left + 1}" y1="{top + 1}" x2="{right - 1}" y2="{top + 1}" stroke="#FFFFFF" stroke-width="1"/>'
            f'<line x1="{left + 1}" y1="{top + 1}" x2="{left + 1}" y2="{bottom - 1}" stroke="#FFFFFF" stroke-width="1"/>'
            f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" dominant-baseline="central" '
            f'font-family={_xml_attr(face)} font-size="{font_size}" font-weight="{weight}" '
            f'font-style="{fstyle}" fill={_xml_attr(text_color)}>{_xml_text(caption)}</text>'
            '</g>'
        )

    # Special / embedded objects -> clean labeled boxes.
    if tid == 2:
        return _render_labeled_box(left, top, w, h, 'Bitmap', fill='#E5E7EB', stroke='#6B7280', data_type='Bitmap')
    if tid in (14, 16):
        lbl = 'RealTimeTrend' if tid == 14 else 'HistTrend'
        return _render_labeled_box(left, top, w, h, lbl, fill='#EFF6FF', stroke='#2563EB', data_type=lbl)
    if tid == 21:
        ctrl = obj.control_kind or 'ActiveX'
        return _render_labeled_box(
            left, top, w, h, f'ActiveX ({ctrl})', fill='#FEF3C7', stroke='#D97706', data_type='ActiveX'
        )
    if tid == 18:
        ctrl = obj.control_kind or 'WinControl'
        return _render_labeled_box(
            left, top, w, h, f'Control ({ctrl})', fill='#FEF3C7', stroke='#B45309', data_type='WinControl'
        )
    if tid == 24:
        arch = obj.archestra
        sym = arch['symbol_name'] if (arch and arch['symbol_name']) else 'ArchestrASymbol'
        sub_map = (arch.get('substitute_strings') or {}) if arch else {}
        sub_label = next(
            (v for k, v in sub_map.items() if k.casefold() == 'label' and v),
            None,
        )
        svg_lbl = f'ArchestrA: {sym} ({sub_label})' if sub_label else f'ArchestrA: {sym}'
        return _render_labeled_box(
            left, top, w, h, svg_lbl, fill='#ECFDF5', stroke='#059669', data_type='ArchestrASymbol'
        )
    if tid in (19, 20):
        return _render_labeled_box(
            left, top, w, h, 'SmartSymbol', fill='#F3E8FF', stroke='#7C3AED', data_type='SmartSymbol'
        )

    return _render_labeled_box(left, top, w, h, otype, fill='#F3F4F6', stroke='#9CA3AF', data_type=otype)


def render_window_svg(doc: WinDocument | bytes | Path | str) -> str:
    """Render a ``.win`` document into a self-contained SVG preview string."""
    if isinstance(doc, (bytes, bytearray, memoryview)):
        parsed = parse_win(bytes(doc))
    elif isinstance(doc, (Path, str)):
        parsed = parse_win(Path(doc).read_bytes())
    elif isinstance(doc, WinDocument):
        parsed = doc
    else:
        raise ValueError(f'Expected WinDocument, bytes, or Path: {type(doc).__name__}')

    hdr = parsed.header_metadata()
    boxes = [o.bbox for o in parsed.objects if o.bbox is not None]
    max_r = max((b[2] for b in boxes), default=800)
    max_b = max((b[3] for b in boxes), default=600)
    width = hdr['width'] if (hdr['width'] and hdr['width'] > 0) else max(1, max_r)
    height = hdr['height'] if (hdr['height'] and hdr['height'] > 0) else max(1, max_b)
    bg_color = hdr['bg_color'] or '#C0C0C0'
    title = hdr['title'] or 'InTouch Window'

    parts: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}">'
        ),
        f'<title>{_xml_text(title)}</title>',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill={_xml_attr(bg_color)}/>',
    ]
    for obj in parsed.objects:
        rendered = _render_object_svg(obj)
        if rendered:
            parts.append(rendered)
    parts.append('</svg>')
    return '\n'.join(parts) + '\n'


# ------------------------------------------------------------------ lossless offline object editor


def _resolve_object_index(doc: WinDocument, op: dict[str, Any], *, op_name: str) -> int:
    has_obj_idx = 'object_index' in op and op['object_index'] is not None
    has_idx = 'index' in op and op['index'] is not None
    if has_obj_idx and has_idx:
        raise ValueError(f'{op_name}: specify either object_index or index, not both')
    idx = op['object_index'] if has_obj_idx else op.get('index')
    if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < len(doc.objects)):
        raise ValueError(f'{op_name}: object_index out of range (0..{len(doc.objects) - 1}): {idx!r}')
    return idx


def _resolve_target_object(doc: WinDocument, op: dict[str, Any], *, op_name: str) -> int:
    """Resolve an object index from ``object_index``/``index`` OR an exact unambiguous ``bbox``."""
    has_idx = ('object_index' in op and op['object_index'] is not None) or (
        'index' in op and op['index'] is not None
    )
    has_bbox = 'bbox' in op and op['bbox'] is not None
    if has_idx == has_bbox:
        raise ValueError(f'{op_name} requires exactly one of object_index or bbox')
    if has_idx:
        return _resolve_object_index(doc, op, op_name=op_name)
    raw_bbox = op['bbox']
    if (
        not isinstance(raw_bbox, (list, tuple))
        or len(raw_bbox) != 4
        or any(isinstance(v, bool) or not isinstance(v, int) for v in raw_bbox)
    ):
        raise ValueError(f'{op_name} bbox must be [x, y, width, height] integers: {raw_bbox!r}')
    target_xywh = tuple(raw_bbox)
    matches = [
        i for i, o in enumerate(doc.objects)
        if o.bbox is not None and (o.x, o.y, o.width, o.height) == target_xywh
    ]
    if not matches:
        raise ValueError(f'{op_name}: no object found with exact bbox {list(target_xywh)}')
    if len(matches) > 1:
        raise ValueError(
            f'{op_name}: ambiguous bbox {list(target_xywh)} matches object indices {matches}'
        )
    return matches[0]


def _validate_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f'{name} must be an integer: {val!r}')
    return val


def _transform_point(
    px: int,
    py: int,
    *,
    old_x: int,
    old_y: int,
    old_w: int,
    old_h: int,
    new_x: int,
    new_y: int,
    new_w: int,
    new_h: int,
) -> tuple[int, int]:
    if new_w == old_w and new_h == old_h:
        return (px + (new_x - old_x), py + (new_y - old_y))
    sx = (new_w / old_w) if old_w > 0 else 1.0
    sy = (new_h / old_h) if old_h > 0 else 1.0
    nx = round(new_x + (px - old_x) * sx)
    ny = round(new_y + (py - old_y) * sy)
    return (nx, ny)


def sync_got_bounds(raw: bytes, before: tuple[int, ...], after: tuple[int, ...]) -> bytes:
    """Only rewrite an embedded RECT16 that mirrors the original object bounds."""
    pos = 8 + GOT_RECT16_OFFSET
    if len(raw) < pos + 8 or struct.unpack_from('<I', raw)[0] != GOT_MAGIC:
        return raw
    if struct.unpack_from('<4h', raw, pos) != before:
        return raw
    if any(not -32768 <= v <= 32767 for v in after):
        raise ValueError(f'Transformed GOT RECT16 coordinates out of signed 16-bit range: {after}')
    return raw[:pos] + struct.pack('<4h', *after) + raw[pos + 8:]


def _transform_object_geometry(
    obj: WinObject,
    *,
    old_x: int,
    old_y: int,
    old_w: int,
    old_h: int,
    new_x: int,
    new_y: int,
    new_w: int,
    new_h: int,
) -> None:
    """Losslessly update ``0x37``, ``0x38``, ``0x39``, ``0x27``, ``0x0115``, and matching GOT ``RECT16`` records."""
    dx = new_x - old_x
    dy = new_y - old_y
    pure_translate = (new_w == old_w and new_h == old_h)
    tid = obj.object_type_id
    pre_bbox = obj.raw_bbox

    for i, item in enumerate(obj.body):
        if isinstance(item, WinObject):
            _transform_object_geometry(
                item,
                old_x=old_x,
                old_y=old_y,
                old_w=old_w,
                old_h=old_h,
                new_x=new_x,
                new_y=new_y,
                new_w=new_w,
                new_h=new_h,
            )
            continue
        if not isinstance(item, tlv.TlvRecord):
            continue

        if item.rid in (RID_BBOX, RID_WIZARD_BBOX) and len(item.payload) >= 16:
            l, t, r, b = struct.unpack_from('<4i', item.payload, 0)
            nl, nt = _transform_point(
                l, t,
                old_x=old_x, old_y=old_y, old_w=old_w, old_h=old_h,
                new_x=new_x, new_y=new_y, new_w=new_w, new_h=new_h,
            )
            nr, nb = _transform_point(
                r, b,
                old_x=old_x, old_y=old_y, old_w=old_w, old_h=old_h,
                new_x=new_x, new_y=new_y, new_w=new_w, new_h=new_h,
            )
            new_payload = struct.pack('<4i', nl, nt, nr, nb) + item.payload[16:]
            obj.body[i] = tlv.build_record(item.rid, new_payload)

        elif item.rid in (RID_POINT_A, RID_POINT_B) and len(item.payload) >= 8:
            # ArchestrA Embedded Symbols (type 24) store native design size in 0x38/0x39,
            # NOT screen coordinates — leave them untouched.
            if tid == 24:
                continue
            px, py = struct.unpack_from('<2i', item.payload, 0)
            if tid == 13 and not pure_translate:
                # For Text objects, shift anchor/offset by translation delta.
                npx, npy = px + dx, py + dy
            else:
                npx, npy = _transform_point(
                    px, py,
                    old_x=old_x, old_y=old_y, old_w=old_w, old_h=old_h,
                    new_x=new_x, new_y=new_y, new_w=new_w, new_h=new_h,
                )
            new_payload = struct.pack('<2i', npx, npy) + item.payload[8:]
            obj.body[i] = tlv.build_record(item.rid, new_payload)

        elif item.rid == RID_POINT and len(item.payload) >= 8:
            px, py = struct.unpack_from('<2i', item.payload, 0)
            npx, npy = _transform_point(
                px, py,
                old_x=old_x, old_y=old_y, old_w=old_w, old_h=old_h,
                new_x=new_x, new_y=new_y, new_w=new_w, new_h=new_h,
            )
            new_payload = struct.pack('<2i', npx, npy) + item.payload[8:]
            obj.body[i] = tlv.build_record(RID_POINT, new_payload)

    if tid in (18, 21) and pre_bbox is not None:
        post_bbox = obj.raw_bbox
        if post_bbox is not None and post_bbox != pre_bbox:
            for i, item in enumerate(obj.body):
                if isinstance(item, InlineBlob) and item.kind == 'got':
                    raw = sync_got_bounds(item.raw, pre_bbox, post_bbox)
                    obj.body[i] = InlineBlob(kind='got', raw=raw, offset=item.offset)

    if tid == 24:
        _sync_archestra_geometry(
            obj,
            old_w=old_w,
            old_h=old_h,
            new_x=new_x,
            new_y=new_y,
            new_w=new_w,
            new_h=new_h,
        )


def _set_archestra_records(obj: WinObject, new_blob: bytes) -> None:
    """Update ``0x01A2`` (data) and ``0x01A1`` (length) records on an ArchestrA object in place."""
    replaced_data = False
    replaced_len = False
    for i, item in enumerate(obj.body):
        if not isinstance(item, tlv.TlvRecord):
            continue
        if item.rid == RID_ARCHESTRA_DATA:
            obj.body[i] = tlv.build_record(RID_ARCHESTRA_DATA, new_blob)
            replaced_data = True
        elif item.rid == RID_ARCHESTRA_LEN:
            obj.body[i] = tlv.build_record(RID_ARCHESTRA_LEN, struct.pack('<I', len(new_blob)))
            replaced_len = True
    if not replaced_data:
        raise ValueError('ArchestrASymbol object has no 0x01A2 payload record')
    if not replaced_len:
        # Insert length record immediately before 0x01A2 if missing
        for i, item in enumerate(obj.body):
            if isinstance(item, tlv.TlvRecord) and item.rid == RID_ARCHESTRA_DATA:
                obj.body.insert(i, tlv.build_record(RID_ARCHESTRA_LEN, struct.pack('<I', len(new_blob))))
                break


def _sync_archestra_geometry(
    obj: WinObject,
    *,
    old_w: int,
    old_h: int,
    new_x: int,
    new_y: int,
    new_w: int,
    new_h: int,
) -> None:
    """Keep internal .NET float bbox/origin/scale coordinates in ``0x01A2`` synchronized with TLV ``0x37``."""
    data_rec = obj._first_record(RID_ARCHESTRA_DATA)
    if data_rec is None:
        return
    parsed = parse_archestra_blob(data_rec.payload)
    if parsed is None:
        return
    pre = bytearray(parsed['pre_hdr'])
    mid = bytearray(parsed['mid_hdr'])
    end = bytearray(parsed['end22'])
    fx, fy, fw, fh = float(new_x), float(new_y), float(new_w), float(new_h)
    bbox1_off = len(pre) - 37
    bbox2_off = len(pre) - 20
    old_px, old_py, old_pw, old_ph = struct.unpack_from('<4f', pre, bbox1_off)
    ocx, ocy, sx, sy, rot = struct.unpack_from('<5f', mid, 34)
    # Preserve the symbol's internal origin ratio relative to its float bounding box.
    # Standard symbols sit at (0.5, 0.5), whereas Situation Awareness symbols
    # (e.g. SA_Trend_MultiPen) can carry an asymmetric internal origin (e.g. ~0.379, ~0.388)
    # that InTouch uses as the transform anchor when compiling .win -> .wvw.
    rel_x = ((ocx - old_px) / old_pw) if old_pw > 0.0 else 0.5
    rel_y = ((ocy - old_py) / old_ph) if old_ph > 0.0 else 0.5
    if new_w != old_w:
        denom_w = old_pw if old_pw > 0.0 else float(old_w)
        if denom_w > 0.0:
            sx = sx * (fw / denom_w)
        out_pw = fw
        cx = fx + rel_x * fw
    else:
        out_pw = old_pw if old_pw > 0.0 else fw
        cx = fx + (ocx - old_px) if old_pw > 0.0 else (fx + fw / 2.0)
    if new_h != old_h:
        denom_h = old_ph if old_ph > 0.0 else float(old_h)
        if denom_h > 0.0:
            sy = sy * (fh / denom_h)
        out_ph = fh
        cy = fy + rel_y * fh
    else:
        out_ph = old_ph if old_ph > 0.0 else fh
        cy = fy + (ocy - old_py) if old_ph > 0.0 else (fy + fh / 2.0)
    struct.pack_into('<4f', pre, bbox1_off, fx, fy, out_pw, out_ph)
    struct.pack_into('<4f', pre, bbox2_off, fx, fy, out_pw, out_ph)
    struct.pack_into('<5f', mid, 34, cx, cy, sx, sy, rot)
    struct.pack_into('<4f', end, 0, fx, fy, fw, fh)
    parsed['pre_hdr'] = bytes(pre)
    parsed['mid_hdr'] = bytes(mid)
    parsed['end22'] = bytes(end)
    _set_archestra_records(obj, encode_archestra_blob(parsed))


def _collect_archestra_objects(objects: Sequence[WinObject]) -> list[WinObject]:
    found: list[WinObject] = []
    for obj in objects:
        if obj._first_record(RID_ARCHESTRA_DATA) is not None:
            found.append(obj)
        if obj.children:
            found.extend(_collect_archestra_objects(obj.children))
    return found


def _existing_archestra_state(doc: WinDocument) -> tuple[set[str], int, str | None]:
    """Return ``(used_instance_names_cf, max_sequence, window_prefix)`` across ``doc``."""
    used_cf: set[str] = set()
    max_seq = 0
    win_prefix: str | None = None
    for obj in _collect_archestra_objects(doc.objects):
        rec = obj._first_record(RID_ARCHESTRA_DATA)
        if rec is None:
            continue
        parsed = parse_archestra_blob(rec.payload)
        if parsed is None:
            continue
        used_cf.add(parsed['instance_name'].casefold())
        if parsed['sequence'] > max_seq:
            max_seq = parsed['sequence']
        if win_prefix is None and '.' in parsed['qual_name']:
            win_prefix = parsed['qual_name'].split('.', 1)[0]
    return used_cf, max_seq, win_prefix


def _next_unique_archestra_name(
    current_name: str,
    symbol_name: str,
    used_cf: set[str],
) -> str:
    """Generate a unique ArchestrA instance name in a window (preserving symbol stems like ``1by10``)."""
    if current_name.casefold() not in used_cf:
        return current_name
    if symbol_name and current_name.casefold().startswith(symbol_name.casefold()):
        stem = current_name[:len(symbol_name)]
    else:
        stem = re.sub(r'\d+$', '', current_name) or current_name
    n = 1
    while True:
        candidate = f'{stem}{n}'
        if candidate.casefold() not in used_cf:
            return candidate
        n += 1


def _validate_archestra_instance_name(name: Any, *, op_name: str) -> str:
    if not isinstance(name, str) or not _ARCHESTRA_INSTANCE_NAME_RE.fullmatch(name):
        raise ValueError(
            f'{op_name}: instance_name must match [A-Za-z_][A-Za-z0-9_]{{0,63}}: {name!r}'
        )
    return name


def _prepare_cloned_archestra(
    cloned: WinObject,
    target_doc: WinDocument,
    *,
    target_window_number: int | None = None,
    symbol_local_indices: dict[str, int] | None = None,
    instance_name: str | None = None,
    op_name: str = 'copy_object',
) -> list[dict[str, Any]]:
    """Assign unique instance names, sequence IDs, and local symbol indices to cloned ArchestrA objects."""
    arch_objs = _collect_archestra_objects([cloned])
    if not arch_objs:
        if instance_name is not None:
            raise ValueError(f'{op_name}: instance_name is only valid when copying an ArchestrASymbol')
        return []
    if instance_name is not None and len(arch_objs) > 1:
        raise ValueError(f'{op_name}: instance_name cannot be used when copying multiple ArchestrASymbols')

    used_cf, max_seq, target_prefix = _existing_archestra_state(target_doc)
    updated_info: list[dict[str, Any]] = []
    for arch_obj in arch_objs:
        rec = arch_obj._first_record(RID_ARCHESTRA_DATA)
        if rec is None:
            continue
        parsed = parse_archestra_blob(rec.payload)
        if parsed is None:
            continue
        raw_name = parsed['raw_name']
        sym_name = raw_name[7:] if raw_name.startswith('Symbol:') else raw_name
        if instance_name is not None:
            new_iname = _validate_archestra_instance_name(instance_name, op_name=op_name)
            if new_iname.casefold() in used_cf:
                raise ValueError(
                    f'{op_name}: ArchestrA instance_name {new_iname!r} already exists in target window'
                )
        else:
            new_iname = _next_unique_archestra_name(parsed['instance_name'], sym_name, used_cf)
        used_cf.add(new_iname.casefold())

        max_seq += 1
        end = bytearray(parsed['end22'])
        struct.pack_into('<I', end, 18, max_seq)
        parsed['end22'] = bytes(end)
        parsed['sequence'] = max_seq

        parsed['instance_name'] = new_iname
        if target_prefix:
            parsed['qual_name'] = f'{target_prefix}.{new_iname}'
        elif target_window_number is not None:
            parsed['qual_name'] = f'Window{target_window_number}.{new_iname}'
        elif '.' in parsed['qual_name']:
            src_prefix = parsed['qual_name'].split('.', 1)[0]
            parsed['qual_name'] = f'{src_prefix}.{new_iname}'
        else:
            parsed['qual_name'] = new_iname

        if symbol_local_indices is not None:
            u0 = symbol_local_indices.get(raw_name.casefold())
            if u0 is not None:
                parsed['local_symbol_index'] = u0

        _set_archestra_records(arch_obj, encode_archestra_blob(parsed))
        updated_info.append({
            'symbol_name': sym_name,
            'instance_name': new_iname,
            'local_symbol_index': parsed['local_symbol_index'],
            'sequence': max_seq,
        })
    return updated_info


def _encode_cp1252_payload(text: str, original_payload: bytes, *, rid: int) -> bytes:
    """Encode ``text`` as CP1252 preserving fixed-width padding for 131B tooltips or NUL termination."""
    try:
        encoded = text.encode('cp1252')
    except UnicodeEncodeError as exc:
        raise ValueError(f'String cannot be encoded in CP1252: {text!r}') from exc

    if rid == RID_TOOLTIP and len(original_payload) == 131:
        if len(encoded) > 130:
            raise ValueError(f'Tooltip exceeds 130 CP1252 bytes: {len(encoded)} bytes')
        return encoded + b'\x00' * (131 - len(encoded))

    nul_terminated = (b'\x00' in original_payload) or len(original_payload) == 0
    return encoded + (b'\x00' if nul_terminated else b'')


def _apply_string_substitution_to_text(
    current: str,
    replacements: dict[str, str],
    *,
    exact: bool,
) -> str:
    if exact:
        return replacements.get(current, current)
    if not replacements:
        return current
    # Simultaneous single-pass replacement (longest match first) so swaps like
    # {'Start': 'Stop', 'Stop': 'Start'} do not clobber each other.
    ordered = sorted((k for k in replacements if k), key=len, reverse=True)
    if not ordered:
        return current
    pattern = re.compile('|'.join(re.escape(k) for k in ordered))
    return pattern.sub(lambda m: replacements[m.group(0)], current)


def _substitute_strings_in_object(
    obj: WinObject,
    replacements: dict[str, str],
    *,
    exact: bool,
) -> int:
    """Replace strings in ``0x25`` captions and ``0x803E`` tooltips recursively; return count changed."""
    changed = 0

    for i, item in enumerate(obj.body):
        if isinstance(item, WinObject):
            changed += _substitute_strings_in_object(item, replacements, exact=exact)
            continue
        if isinstance(item, tlv.TlvRecord) and item.rid in (RID_CAPTION, RID_TOOLTIP):
            old_text = tlv.decode_tlv_text(item.payload)
            new_text = _apply_string_substitution_to_text(old_text, replacements, exact=exact)
            if new_text != old_text:
                new_payload = _encode_cp1252_payload(new_text, item.payload, rid=item.rid)
                obj.body[i] = tlv.build_record(item.rid, new_payload)
                changed += 1

    for i, item in enumerate(obj.link_records):
        if isinstance(item, tlv.TlvRecord) and item.rid == RID_TOOLTIP:
            old_text = tlv.decode_tlv_text(item.payload)
            new_text = _apply_string_substitution_to_text(old_text, replacements, exact=exact)
            if new_text != old_text:
                new_payload = _encode_cp1252_payload(new_text, item.payload, rid=RID_TOOLTIP)
                obj.link_records[i] = tlv.build_record(RID_TOOLTIP, new_payload)
                changed += 1

    return changed


def _op_delete_object(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    idx = _resolve_target_object(doc, op, op_name='delete_object')
    removed = doc.objects.pop(idx)
    return {
        'op': 'delete_object',
        'deleted_index': idx,
        'type': removed.object_type,
        'location': removed.location,
    }


def _op_move_resize_object(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    idx = _resolve_object_index(doc, op, op_name='move_resize_object')
    obj = doc.objects[idx]
    box = obj.bbox
    if box is None:
        raise ValueError(f'move_resize_object: object {idx} ({obj.object_type}) has no bounding box')

    old_x, old_y = box[0], box[1]
    old_w, old_h = box[2] - box[0], box[3] - box[1]

    geom_keys = ('dx', 'dy', 'x', 'y', 'width', 'height')
    if not any(op.get(k) is not None for k in geom_keys):
        raise ValueError('move_resize_object requires at least one of dx, dy, x, y, width, height')

    if op.get('dx') is not None and op.get('x') is not None:
        raise ValueError('move_resize_object: specify either dx or x, not both')
    if op.get('dy') is not None and op.get('y') is not None:
        raise ValueError('move_resize_object: specify either dy or y, not both')

    new_x = _validate_int(op['x'], 'x') if op.get('x') is not None else old_x + (
        _validate_int(op['dx'], 'dx') if op.get('dx') is not None else 0
    )
    new_y = _validate_int(op['y'], 'y') if op.get('y') is not None else old_y + (
        _validate_int(op['dy'], 'dy') if op.get('dy') is not None else 0
    )
    new_w = _validate_int(op['width'], 'width') if op.get('width') is not None else old_w
    new_h = _validate_int(op['height'], 'height') if op.get('height') is not None else old_h

    if op.get('width') is not None and new_w < 0:
        raise ValueError(f'move_resize_object: width must be >= 0: {new_w}')
    if op.get('height') is not None and new_h < 0:
        raise ValueError(f'move_resize_object: height must be >= 0: {new_h}')

    _transform_object_geometry(
        obj,
        old_x=old_x,
        old_y=old_y,
        old_w=old_w,
        old_h=old_h,
        new_x=new_x,
        new_y=new_y,
        new_w=new_w,
        new_h=new_h,
    )
    return {
        'op': 'move_resize_object',
        'object_index': idx,
        'before': {'x': old_x, 'y': old_y, 'width': old_w, 'height': old_h},
        'after': obj.location,
    }


def _op_substitute_strings(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    replacements: dict[str, str]
    if 'replacements' in op and op['replacements'] is not None:
        raw_map = op['replacements']
    elif 'strings' in op and op['strings'] is not None:
        raw_map = op['strings']
    elif 'old' in op and 'new' in op:
        raw_map = {op['old']: op['new']}
    else:
        raise ValueError('substitute_strings requires replacements/strings dict or old+new keys')

    if not isinstance(raw_map, dict) or not raw_map:
        raise ValueError('substitute_strings requires a non-empty string mapping')
    replacements = {}
    for old, new in raw_map.items():
        if not isinstance(old, str) or not old:
            raise ValueError(f'substitute_strings: old string must be non-empty str: {old!r}')
        if not isinstance(new, str):
            raise ValueError(f'substitute_strings: new string must be str: {new!r}')
        try:
            new.encode('cp1252')
        except UnicodeEncodeError as exc:
            raise ValueError(f'substitute_strings: replacement cannot be encoded as CP1252: {new!r}') from exc
        replacements[old] = new

    exact = bool(op.get('exact', False))
    scoped = ('object_index' in op and op['object_index'] is not None) or (
        'index' in op and op['index'] is not None
    )
    if scoped:
        idx = _resolve_object_index(doc, op, op_name='substitute_strings')
        targets = [doc.objects[idx]]
        scope_info: int | str = idx
    else:
        targets = doc.objects
        scope_info = 'window'

    changed_records = 0
    for target in targets:
        changed_records += _substitute_strings_in_object(target, replacements, exact=exact)

    return {
        'op': 'substitute_strings',
        'scope': scope_info,
        'exact': exact,
        'changed_records': changed_records,
    }


def _collect_descendants(obj: WinObject) -> list[WinObject]:
    out = [obj]
    for child in obj.children:
        out.extend(_collect_descendants(child))
    return out


def _apply_brush_style(obj: WinObject, op: dict[str, Any], *, create_if_missing: bool) -> dict[str, Any]:
    brush_idx = next(
        (i for i, item in enumerate(obj.body) if isinstance(item, tlv.TlvRecord) and item.rid == RID_BRUSH),
        None,
    )
    if brush_idx is None and not create_if_missing:
        return {}
    if brush_idx is not None and len(obj.body[brush_idx].payload) >= 12:
        old_rec = obj.body[brush_idx]
        b_style, b_colorref, b_hatch = struct.unpack_from('<III', old_rec.payload, 0)
        tail = old_rec.payload[12:]
    else:
        b_style, b_colorref, b_hatch, tail = 0, 0x00FFFFFF, 0, b''

    updated: dict[str, Any] = {}
    if op.get('fill_color') is not None:
        b_colorref = parse_colorref(op['fill_color'])
        updated['fill_color'] = colorref_to_hex(b_colorref)
    if op.get('fill_style') is not None:
        b_style = _validate_int(op['fill_style'], 'fill_style')
        if not (0 <= b_style <= 10):
            raise ValueError(f'style_object: invalid fill_style {b_style}')
        updated['fill_style'] = b_style

    new_brush = tlv.build_record(RID_BRUSH, struct.pack('<III', b_style, b_colorref, b_hatch) + tail)
    if brush_idx is not None:
        obj.body[brush_idx] = new_brush
    else:
        obj.body.append(new_brush)
    return updated


def _apply_pen_style(obj: WinObject, op: dict[str, Any], *, create_if_missing: bool) -> dict[str, Any]:
    pen_idx = next(
        (i for i, item in enumerate(obj.body) if isinstance(item, tlv.TlvRecord) and item.rid == RID_PEN),
        None,
    )
    if pen_idx is None and not create_if_missing:
        return {}
    if pen_idx is not None and len(obj.body[pen_idx].payload) >= 16:
        old_rec = obj.body[pen_idx]
        p_style, p_width, p_height, p_colorref = struct.unpack_from('<IIII', old_rec.payload, 0)
        tail = old_rec.payload[16:]
    else:
        p_style, p_width, p_height, p_colorref, tail = 0, 1, 1, 0, b''

    updated: dict[str, Any] = {}
    if op.get('line_color') is not None:
        p_colorref = parse_colorref(op['line_color'])
        updated['line_color'] = colorref_to_hex(p_colorref)
    if op.get('line_width') is not None:
        lw = _validate_int(op['line_width'], 'line_width')
        if not (0 <= lw <= 255):
            raise ValueError(f'style_object: line_width must be 0..255: {lw}')
        if p_height == p_width:
            p_height = lw
        p_width = lw
        updated['line_width'] = lw
    if op.get('line_style') is not None:
        p_style = _validate_int(op['line_style'], 'line_style')
        if not (0 <= p_style <= 6):
            raise ValueError(f'style_object: invalid line_style {p_style}')
        updated['line_style'] = p_style

    new_pen = tlv.build_record(
        RID_PEN, struct.pack('<IIII', p_style, p_width, p_height, p_colorref) + tail
    )
    if pen_idx is not None:
        obj.body[pen_idx] = new_pen
    else:
        obj.body.append(new_pen)
    return updated


def _apply_font_style(obj: WinObject, op: dict[str, Any]) -> dict[str, Any] | None:
    font_idx = next(
        (
            i
            for i, item in enumerate(obj.body)
            if isinstance(item, tlv.TlvRecord) and item.rid in (RID_FONT, RID_BUTTON_FONT)
        ),
        None,
    )
    if font_idx is None or len(obj.body[font_idx].payload) < 60:
        return None
    old_rec = obj.body[font_idx]
    buf = bytearray(old_rec.payload)
    updated: dict[str, Any] = {}

    if op.get('font_height') is not None:
        fh = _validate_int(op['font_height'], 'font_height')
        if fh == 0 or abs(fh) > 1000:
            raise ValueError(f'style_object: font_height must be non-zero in -1000..1000: {fh}')
        old_fh, old_fw = struct.unpack_from('<ll', buf, 0)
        struct.pack_into('<l', buf, 0, fh)
        if old_fw != 0 and old_fh != 0:
            scaled_fw = round(old_fw * (abs(fh) / abs(old_fh)))
            if scaled_fw == 0:
                scaled_fw = 1 if old_fw > 0 else -1
            struct.pack_into('<l', buf, 4, scaled_fw)
        updated['font_height'] = fh

    if op.get('font_weight') is not None:
        fw = _validate_int(op['font_weight'], 'font_weight')
        if not (0 <= fw <= 1000):
            raise ValueError(f'style_object: font_weight must be 0..1000: {fw}')
        struct.pack_into('<l', buf, 16, fw)
        updated['font_weight'] = fw

    if op.get('font_italic') is not None:
        if not isinstance(op['font_italic'], bool):
            raise ValueError(f'style_object: font_italic must be bool: {op["font_italic"]!r}')
        buf[20] = 1 if op['font_italic'] else 0
        updated['font_italic'] = op['font_italic']

    if op.get('font_name') is not None:
        fname = op['font_name']
        if not isinstance(fname, str) or not fname.strip():
            raise ValueError(f'style_object: font_name must be a non-empty string: {fname!r}')
        try:
            encoded_name = fname.encode('cp1252')
        except UnicodeEncodeError as exc:
            raise ValueError(f'style_object: font_name cannot be encoded in CP1252: {fname!r}') from exc
        if len(encoded_name) > 31:
            raise ValueError(f'style_object: font_name exceeds 31 CP1252 bytes: {fname!r}')
        buf[28:60] = encoded_name + b'\x00' * (32 - len(encoded_name))
        updated['font_name'] = fname

    obj.body[font_idx] = tlv.build_record(old_rec.rid, bytes(buf))
    return updated


def _find_body_record_index(obj: WinObject, rid: int) -> int | None:
    return next(
        (i for i, item in enumerate(obj.body) if isinstance(item, tlv.TlvRecord) and item.rid == rid),
        None,
    )


def _apply_trend_style(obj: WinObject, op: dict[str, Any]) -> dict[str, Any] | None:
    """Apply HistTrend (type 16) or RealTimeTrend (type 14) color/grid/pen style edits to ``obj``."""
    tid = obj.object_type_id
    if tid == 16:
        label = 'HistTrend'
        bg_rid = RID_TREND_BG_COLOR
        border_rid = RID_TREND_BORDER_COLOR
        grid_rids = RID_TREND_GRID_COLORS
        pen_w_rid = RID_TREND_PEN_WIDTH
        pen_c_rid = RID_TREND_PEN_COLOR
        max_pens = 8
    elif tid == 14:
        label = 'RealTimeTrend'
        bg_rid = RID_RT_TREND_BG_COLOR
        border_rid = RID_RT_TREND_BORDER_COLOR
        grid_rids = RID_RT_TREND_GRID_COLORS
        pen_w_rid = RID_RT_TREND_PEN_WIDTH
        pen_c_rid = RID_RT_TREND_PEN_COLOR
        max_pens = 4
    else:
        return None
    updated: dict[str, Any] = {}

    if op.get('trend_bg_color') is not None:
        cval = parse_colorref(op['trend_bg_color'])
        idx = _find_body_record_index(obj, bg_rid)
        if idx is None:
            raise ValueError(f'style_object: {label} object has no 0x{bg_rid:04X} chart background record')
        obj.body[idx] = tlv.build_record(bg_rid, tlv.encode_u32(cval))
        updated['trend_bg_color'] = colorref_to_hex(cval)

    if op.get('trend_border_color') is not None:
        cval = parse_colorref(op['trend_border_color'])
        idx = _find_body_record_index(obj, border_rid)
        if idx is None:
            raise ValueError(f'style_object: {label} object has no 0x{border_rid:04X} border color record')
        obj.body[idx] = tlv.build_record(border_rid, tlv.encode_u32(cval))
        updated['trend_border_color'] = colorref_to_hex(cval)

    if op.get('trend_grid_color') is not None:
        cval = parse_colorref(op['trend_grid_color'])
        grid_hits = 0
        for grid_rid in grid_rids:
            idx = _find_body_record_index(obj, grid_rid)
            if idx is not None:
                obj.body[idx] = tlv.build_record(grid_rid, tlv.encode_u32(cval))
                grid_hits += 1
        if grid_hits == 0:
            raise ValueError(
                f'style_object: {label} object has no 0x{grid_rids[0]:04X}..0x{grid_rids[-1]:04X} grid color records'
            )
        updated['trend_grid_color'] = colorref_to_hex(cval)

    if op.get('pen_colors') is not None:
        raw_pc = op['pen_colors']
        if not isinstance(raw_pc, dict) or not raw_pc:
            raise ValueError(f'style_object: pen_colors must be a non-empty dict mapping pen 1..{max_pens} -> color')
        color_indices = [
            i for i, item in enumerate(obj.body)
            if isinstance(item, tlv.TlvRecord) and item.rid == pen_c_rid
        ]
        applied_pc: dict[int, str] = {}
        for raw_pen, raw_col in raw_pc.items():
            try:
                pen_num = int(raw_pen) if not isinstance(raw_pen, bool) else -1
            except (TypeError, ValueError) as exc:
                raise ValueError(f'style_object: invalid pen number {raw_pen!r} in pen_colors') from exc
            if not (1 <= pen_num <= max_pens):
                raise ValueError(f'style_object: pen number must be in 1..{max_pens} for {label}, got {raw_pen!r}')
            if pen_num > len(color_indices):
                raise ValueError(f'style_object: {label} only has {len(color_indices)} pen color slots')
            cval = parse_colorref(raw_col)
            obj.body[color_indices[pen_num - 1]] = tlv.build_record(pen_c_rid, tlv.encode_u32(cval))
            applied_pc[pen_num] = colorref_to_hex(cval)
        updated['pen_colors'] = applied_pc

    if op.get('pen_widths') is not None:
        raw_pw = op['pen_widths']
        if not isinstance(raw_pw, dict) or not raw_pw:
            raise ValueError(f'style_object: pen_widths must be a non-empty dict mapping pen 1..{max_pens} -> width')
        width_indices = [
            i for i, item in enumerate(obj.body)
            if isinstance(item, tlv.TlvRecord) and item.rid == pen_w_rid
        ]
        applied_pw: dict[int, int] = {}
        for raw_pen, raw_w in raw_pw.items():
            try:
                pen_num = int(raw_pen) if not isinstance(raw_pen, bool) else -1
            except (TypeError, ValueError) as exc:
                raise ValueError(f'style_object: invalid pen number {raw_pen!r} in pen_widths') from exc
            if not (1 <= pen_num <= max_pens):
                raise ValueError(f'style_object: pen number must be in 1..{max_pens} for {label}, got {raw_pen!r}')
            if pen_num > len(width_indices):
                raise ValueError(f'style_object: {label} only has {len(width_indices)} pen width slots')
            wval = _validate_int(raw_w, f'pen_widths[{pen_num}]')
            if not (1 <= wval <= 10):
                raise ValueError(f'style_object: pen width must be in 1..10, got {wval}')
            obj.body[width_indices[pen_num - 1]] = tlv.build_record(pen_w_rid, tlv.encode_u32(wval))
            applied_pw[pen_num] = wval
        updated['pen_widths'] = applied_pw

    return updated


def _op_style_object(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    idx = _resolve_object_index(doc, op, op_name='style_object')
    obj = doc.objects[idx]

    trend_style_keys = (
        'trend_bg_color',
        'trend_border_color',
        'trend_grid_color',
        'pen_colors',
        'pen_widths',
    )
    style_keys = (
        'fill_color',
        'fill_style',
        'line_color',
        'line_width',
        'line_style',
        'font_height',
        'font_name',
        'font_weight',
        'font_italic',
        *trend_style_keys,
    )
    if not any(op.get(k) is not None for k in style_keys):
        raise ValueError(f'style_object requires at least one style field from {style_keys}')

    recursive = op.get('recursive', False)
    if not isinstance(recursive, bool):
        raise ValueError(f'style_object: recursive must be bool: {recursive!r}')

    raw_target_types = op.get('target_types')
    target_types_cf: frozenset[str] | None = None
    if raw_target_types is not None:
        if (
            not isinstance(raw_target_types, (list, tuple))
            or not raw_target_types
            or any(not isinstance(t, str) or not t.strip() for t in raw_target_types)
        ):
            raise ValueError('style_object: target_types must be a non-empty list of object type names')
        target_types_cf = frozenset(t.strip().casefold() for t in raw_target_types)

    targets = _collect_descendants(obj) if recursive else [obj]
    if target_types_cf is not None:
        targets = [t for t in targets if t.object_type.casefold() in target_types_cf]
        if not targets:
            raise ValueError(
                f'style_object: object {idx} ({obj.object_type}) matched no target of type(s) '
                f'{list(raw_target_types)}'
            )
    updated_fields: dict[str, Any] = {}
    styled_targets: set[int] = set()

    # 0x36 Brush (fill_color / fill_style)
    if op.get('fill_color') is not None or op.get('fill_style') is not None:
        any_brush = False
        for t_i, target in enumerate(targets):
            upd = _apply_brush_style(target, op, create_if_missing=(not recursive and target_types_cf is None))
            if upd:
                updated_fields.update(upd)
                styled_targets.add(t_i)
                any_brush = True
        if recursive and not any_brush and target_types_cf is None:
            upd = _apply_brush_style(obj, op, create_if_missing=True)
            updated_fields.update(upd)
            styled_targets.add(0)

    # 0x35 Pen (line_color / line_width / line_style)
    if (
        op.get('line_color') is not None
        or op.get('line_width') is not None
        or op.get('line_style') is not None
    ):
        any_pen = False
        for t_i, target in enumerate(targets):
            upd = _apply_pen_style(target, op, create_if_missing=(not recursive and target_types_cf is None))
            if upd:
                updated_fields.update(upd)
                styled_targets.add(t_i)
                any_pen = True
        if recursive and not any_pen and target_types_cf is None:
            upd = _apply_pen_style(obj, op, create_if_missing=True)
            updated_fields.update(upd)
            styled_targets.add(0)

    # 0x23 / 0x13C LOGFONTA (font_height / font_name / font_weight / font_italic)
    if any(op.get(k) is not None for k in ('font_height', 'font_name', 'font_weight', 'font_italic')):
        font_hits = 0
        for t_i, target in enumerate(targets):
            upd = _apply_font_style(target, op)
            if upd is not None:
                updated_fields.update(upd)
                styled_targets.add(t_i)
                font_hits += 1
        if font_hits == 0:
            raise ValueError(f'style_object: object {idx} ({obj.object_type}) has no LOGFONTA font record')

    # HistTrend (type 16) and RealTimeTrend (type 14) color/grid/pen style properties
    if any(op.get(k) is not None for k in trend_style_keys):
        trend_hits = 0
        for t_i, target in enumerate(targets):
            upd = _apply_trend_style(target, op)
            if upd is not None:
                updated_fields.update(upd)
                styled_targets.add(t_i)
                trend_hits += 1
        if trend_hits == 0:
            raise ValueError(
                f'style_object: object {idx} ({obj.object_type}) has no HistTrend or RealTimeTrend target'
            )

    res = {
        'op': 'style_object',
        'object_index': idx,
        'updated': updated_fields,
    }
    if recursive or target_types_cf is not None:
        res['recursive'] = recursive
        res['styled_objects'] = len(styled_targets)
    if target_types_cf is not None:
        res['target_types'] = list(raw_target_types)
    return res


def _contains_activex(obj: WinObject) -> bool:
    """True when ``obj`` is or recursively contains an ActiveX (type 21) or OCXGOT (type 20) control."""
    if obj.object_type_id in (20, 21):
        return True
    if obj.control_kind and obj.control_kind.casefold() == 'ocxgot':
        return True
    hdr = obj._first_record(RID_WIZARD_HEADER)
    if hdr is not None and hdr.payload[:7].rstrip(b'\x00').decode('cp1252', errors='ignore').casefold() == 'ocxgot':
        return True
    return any(_contains_activex(child) for child in obj.children)


def _contains_histtrend_or_wztrend(obj: WinObject) -> bool:
    """True when ``obj`` is a classic HistTrend (type 16) or a wztrend (type 19) container."""
    if obj.object_type_id == 16:
        return True
    hdr = obj._first_record(RID_WIZARD_HEADER)
    if hdr is not None and hdr.payload[:8].rstrip(b'\x00').decode('cp1252', errors='ignore').casefold() == 'wztrend':
        return True
    return any(_contains_histtrend_or_wztrend(child) for child in obj.children)


def _op_duplicate_object(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    idx = _resolve_object_index(doc, op, op_name='duplicate_object')
    dx = _validate_int(op.get('dx', 0), 'dx')
    dy = _validate_int(op.get('dy', 0), 'dy')

    if _contains_activex(doc.objects[idx]):
        raise ValueError(
            'duplicate_object: cloning ActiveX / OCXGOT objects (type 20/21) is refused offline because '
            'duplicate wcName / itguid.cfg registration and OLE2 instance state are not yet verified'
        )

    cloned = doc.objects[idx].clone()
    if dx != 0 or dy != 0:
        box = cloned.bbox
        if box is not None:
            ox, oy = box[0], box[1]
            ow, oh = box[2] - box[0], box[3] - box[1]
            _transform_object_geometry(
                cloned,
                old_x=ox,
                old_y=oy,
                old_w=ow,
                old_h=oh,
                new_x=ox + dx,
                new_y=oy + dy,
                new_w=ow,
                new_h=oh,
            )

    arch_updates = _prepare_cloned_archestra(cloned, doc, op_name='duplicate_object')
    doc.objects.append(cloned)
    new_index = len(doc.objects) - 1
    result: dict[str, Any] = {
        'op': 'duplicate_object',
        'source_index': idx,
        'new_index': new_index,
        'dx': dx,
        'dy': dy,
        'location': cloned.location,
    }
    if arch_updates:
        result['archestra'] = arch_updates[0] if len(arch_updates) == 1 else arch_updates
    return result


def _op_set_archestra_properties(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    """Edit custom properties, substitute strings, and/or instance_name on an existing ArchestrASymbol."""
    idx = _resolve_target_object(doc, op, op_name='set_archestra_properties')
    obj = doc.objects[idx]
    if obj.object_type != 'ArchestrASymbol':
        raise ValueError(
            f'set_archestra_properties: object {idx} is {obj.object_type!r}, not ArchestrASymbol'
        )
    data_rec = obj._first_record(RID_ARCHESTRA_DATA)
    if data_rec is None:
        raise ValueError(f'set_archestra_properties: object {idx} has no 0x01A2 ArchestrA payload')
    parsed = parse_archestra_blob(data_rec.payload)
    if parsed is None:
        raise ValueError(
            f'set_archestra_properties: object {idx} has an unstructured or unsupported 0x01A2 payload'
        )

    cp_updates = op.get('custom_properties')
    sub_updates = op.get('substitute_strings')
    new_iname = op.get('instance_name')
    if cp_updates is None and sub_updates is None and new_iname is None:
        raise ValueError(
            'set_archestra_properties requires at least one of custom_properties, substitute_strings, or instance_name'
        )

    before_summary: dict[str, Any] = {}
    after_summary: dict[str, Any] = {}

    if cp_updates is not None:
        if not isinstance(cp_updates, dict) or not cp_updates:
            raise ValueError('set_archestra_properties: custom_properties must be a non-empty dict')
        before_cp: dict[str, str] = {}
        after_cp: dict[str, str] = {}
        cps_by_exact = {cp['name']: cp for cp in parsed['cps']}
        cps_by_cf = {cp['name'].casefold(): cp for cp in parsed['cps']}
        avail_names = [cp['name'] for cp in parsed['cps']]

        for prop_key, raw_val in cp_updates.items():
            if not isinstance(prop_key, str) or not prop_key:
                raise ValueError(f'set_archestra_properties: invalid custom property name {prop_key!r}')
            cp = cps_by_exact.get(prop_key) or cps_by_cf.get(prop_key.casefold())
            if cp is None:
                raise ValueError(
                    f'set_archestra_properties: object {idx} ({parsed["instance_name"]}) has no custom property '
                    f'{prop_key!r}; available: {avail_names}'
                )
            vkind = cp['value_kind']
            old_val = cp['value']
            if vkind == 4:
                raise ValueError(
                    f'set_archestra_properties: custom property {cp["name"]!r} uses a compiled QuickScript.NET '
                    f'expression ({old_val!r}) and cannot be edited offline; only direct references and '
                    'constant custom properties can be edited offline'
                )
            if vkind == 3:
                if not isinstance(raw_val, str) or not raw_val.strip():
                    raise ValueError(
                        f'set_archestra_properties: reference custom property {cp["name"]!r} requires a non-empty string'
                    )
                if any(ch in raw_val for ch in ('\x00', '\r', '\n')):
                    raise ValueError(
                        f'set_archestra_properties: reference custom property {cp["name"]!r} must be single-line'
                    )
                if _ARCHESTRA_EXPR_OP_RE.search(raw_val):
                    raise ValueError(
                        f'set_archestra_properties: {cp["name"]!r} value {raw_val!r} looks like an expression; '
                        'offline editing supports direct tag/attribute references (e.g. "InTouch:MyTag"), not '
                        'compiled QuickScript.NET expressions'
                    )
                _, refs, arr_trail = cp['val_data']
                if len(refs) != 1:
                    raise ValueError(
                        f'set_archestra_properties: reference custom property {cp["name"]!r} has {len(refs)} '
                        'internal reference slots (expected 1)'
                    )
                _old_r, r_flag, r_idx = refs[0]
                new_str = raw_val.strip()
                cp['value'] = new_str
                cp['val_data'] = ('ref', [(new_str, r_flag, r_idx)], arr_trail)
            elif vkind == 2:
                _, const_type, c_lead, _old_raw_v, c_trail = cp['val_data']
                if const_type == 1:
                    if isinstance(raw_val, bool):
                        bval = raw_val
                    elif isinstance(raw_val, str) and raw_val.strip().casefold() in ('true', 'false'):
                        bval = raw_val.strip().casefold() == 'true'
                    else:
                        raise ValueError(
                            f'set_archestra_properties: boolean property {cp["name"]!r} requires True/False: {raw_val!r}'
                        )
                    new_str = 'True' if bval else 'False'
                    new_raw_v: bytes | str = b'\x01' if bval else b'\x00'
                elif const_type in (3, 5):
                    if isinstance(raw_val, bool):
                        raise ValueError(f'set_archestra_properties: integer property {cp["name"]!r} got bool')
                    try:
                        ival = int(raw_val) if isinstance(raw_val, int) else int(str(raw_val).strip())
                    except ValueError as exc:
                        raise ValueError(
                            f'set_archestra_properties: integer property {cp["name"]!r} invalid int: {raw_val!r}'
                        ) from exc
                    if not (-2_147_483_648 <= ival <= 2_147_483_647):
                        raise ValueError(
                            f'set_archestra_properties: integer property {cp["name"]!r} out of Int32 range: {ival}'
                        )
                    new_str = str(ival)
                    new_raw_v = struct.pack('<i', ival)
                elif const_type in (2, 4, 6):
                    if isinstance(raw_val, bool):
                        raise ValueError(f'set_archestra_properties: numeric property {cp["name"]!r} got bool')
                    try:
                        fval = float(raw_val) if isinstance(raw_val, (int, float)) else float(str(raw_val).strip())
                    except ValueError as exc:
                        raise ValueError(
                            f'set_archestra_properties: numeric property {cp["name"]!r} invalid number: {raw_val!r}'
                        ) from exc
                    if not math.isfinite(fval):
                        raise ValueError(
                            f'set_archestra_properties: numeric property {cp["name"]!r} must be finite: {raw_val!r}'
                        )
                    new_str = raw_val.strip() if isinstance(raw_val, str) else str(raw_val)
                    new_raw_v = struct.pack('<d', fval)
                elif const_type == 7:
                    if not isinstance(raw_val, str) or '\x00' in raw_val:
                        raise ValueError(
                            f'set_archestra_properties: string property {cp["name"]!r} requires a string without NUL'
                        )
                    new_str = raw_val
                    new_raw_v = raw_val
                    # Also keep any matching 0x0E override table entry synchronized!
                    for tag, entries in parsed['tables']:
                        if tag == 0x0E:
                            for ei, (gkey, fl, pname, _pval, tr) in enumerate(entries):
                                if pname.casefold() == cp['name'].casefold():
                                    entries[ei] = (gkey, fl, pname, new_str, tr)
                else:
                    raise ValueError(
                        f'set_archestra_properties: unsupported constant type {const_type} on {cp["name"]!r}'
                    )
                cp['value'] = new_str
                cp['val_data'] = ('const', const_type, c_lead, new_raw_v, c_trail)
            else:
                raise ValueError(
                    f'set_archestra_properties: unsupported value_kind {vkind} on {cp["name"]!r}'
                )

            before_cp[cp['name']] = old_val
            after_cp[cp['name']] = cp['value']
        before_summary['custom_properties'] = before_cp
        after_summary['custom_properties'] = after_cp

    if sub_updates is not None:
        if not isinstance(sub_updates, dict) or not sub_updates:
            raise ValueError('set_archestra_properties: substitute_strings must be a non-empty dict')
        sub_table = next((entries for tag, entries in parsed['tables'] if tag == 0x0D), None)
        if sub_table is None or not sub_table:
            raise ValueError(
                f'set_archestra_properties: object {idx} ({parsed["instance_name"]}) has no substitute string slots'
            )
        avail_subs = [e[2] for e in sub_table]
        before_sub: dict[str, str] = {}
        after_sub: dict[str, str] = {}
        for sub_key, new_text in sub_updates.items():
            if not isinstance(sub_key, str) or not sub_key:
                raise ValueError(f'set_archestra_properties: invalid substitute string key {sub_key!r}')
            if not isinstance(new_text, str) or '\x00' in new_text:
                raise ValueError(
                    f'set_archestra_properties: substitute string value for {sub_key!r} must be a string without NUL'
                )
            match_idx = next((ei for ei, e in enumerate(sub_table) if e[2] == sub_key), None)
            if match_idx is None:
                match_idx = next(
                    (ei for ei, e in enumerate(sub_table) if e[2].casefold() == sub_key.casefold()),
                    None,
                )
            if match_idx is None:
                raise ValueError(
                    f'set_archestra_properties: object {idx} ({parsed["instance_name"]}) has no substitute string '
                    f'{sub_key!r}; available: {avail_subs}'
                )
            ekey, fl, orig, old_repl, eid2, tr12, zstr = sub_table[match_idx]
            sub_table[match_idx] = (ekey, fl, orig, new_text, eid2, tr12, zstr)
            before_sub[orig] = old_repl
            after_sub[orig] = new_text
        before_summary['substitute_strings'] = before_sub
        after_summary['substitute_strings'] = after_sub

    if new_iname is not None:
        validated_name = _validate_archestra_instance_name(new_iname, op_name='set_archestra_properties')
        old_iname = parsed['instance_name']
        if validated_name.casefold() != old_iname.casefold():
            other_used: set[str] = set()
            for other in _collect_archestra_objects(doc.objects):
                if other is obj:
                    continue
                orec = other._first_record(RID_ARCHESTRA_DATA)
                oparsed = parse_archestra_blob(orec.payload) if orec is not None else None
                if oparsed is not None:
                    other_used.add(oparsed['instance_name'].casefold())
            if validated_name.casefold() in other_used:
                raise ValueError(
                    f'set_archestra_properties: instance_name {validated_name!r} already exists in window'
                )
        parsed['instance_name'] = validated_name
        if '.' in parsed['qual_name']:
            prefix = parsed['qual_name'].split('.', 1)[0]
            parsed['qual_name'] = f'{prefix}.{validated_name}'
        else:
            parsed['qual_name'] = validated_name
        before_summary['instance_name'] = old_iname
        after_summary['instance_name'] = validated_name

    new_blob = encode_archestra_blob(parsed)
    _set_archestra_records(obj, new_blob)

    return {
        'op': 'set_archestra_properties',
        'object_index': idx,
        'symbol_name': parsed['raw_name'][7:] if parsed['raw_name'].startswith('Symbol:') else parsed['raw_name'],
        'instance_name': parsed['instance_name'],
        'before': before_summary,
        'after': after_summary,
    }


def _op_copy_object(
    doc: WinDocument,
    op: dict[str, Any],
    *,
    source_docs: dict[str, WinDocument] | None = None,
    target_window_number: int | None = None,
    symbol_local_indices: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Copy an object losslessly from ``source_window`` into ``doc`` with optional repositioning."""
    if not source_docs:
        raise ValueError('copy_object requires source_docs')
    src_win = op.get('source_window')
    src_file = op.get('source_file')
    src_doc = None
    if isinstance(src_file, str):
        src_doc = source_docs.get(src_file.casefold())
    if src_doc is None and isinstance(src_win, str):
        src_doc = source_docs.get(src_win.casefold())
    if src_doc is None:
        raise ValueError(f'copy_object: source window {src_win!r} not found in source_docs')

    has_idx = op.get('source_index') is not None
    has_bbox = op.get('source_bbox') is not None
    if has_idx == has_bbox:
        raise ValueError('copy_object requires exactly one of source_index or source_bbox')
    if has_idx:
        src_idx = _resolve_object_index(src_doc, {'object_index': op['source_index']}, op_name='copy_object')
    else:
        src_idx = _resolve_target_object(src_doc, {'bbox': op['source_bbox']}, op_name='copy_object')

    if _contains_activex(src_doc.objects[src_idx]):
        raise ValueError(
            'copy_object: cloning ActiveX / OCXGOT objects (type 20/21) is refused offline because '
            'duplicate wcName / itguid.cfg registration and OLE2 instance state are not yet verified'
        )

    cloned = src_doc.objects[src_idx].clone()
    orig_loc = cloned.location

    geom_keys = ('dx', 'dy', 'x', 'y', 'width', 'height')
    if any(op.get(k) is not None for k in geom_keys):
        box = cloned.bbox
        if box is None:
            raise ValueError(f'copy_object: source object {src_idx} ({cloned.object_type}) has no bounding box')
        if op.get('dx') is not None and op.get('x') is not None:
            raise ValueError('copy_object: specify either dx or x, not both')
        if op.get('dy') is not None and op.get('y') is not None:
            raise ValueError('copy_object: specify either dy or y, not both')
        old_x, old_y = box[0], box[1]
        old_w, old_h = box[2] - box[0], box[3] - box[1]
        new_x = _validate_int(op['x'], 'x') if op.get('x') is not None else old_x + (
            _validate_int(op['dx'], 'dx') if op.get('dx') is not None else 0
        )
        new_y = _validate_int(op['y'], 'y') if op.get('y') is not None else old_y + (
            _validate_int(op['dy'], 'dy') if op.get('dy') is not None else 0
        )
        new_w = _validate_int(op['width'], 'width') if op.get('width') is not None else old_w
        new_h = _validate_int(op['height'], 'height') if op.get('height') is not None else old_h
        if op.get('width') is not None and new_w < 0:
            raise ValueError(f'copy_object: width must be >= 0: {new_w}')
        if op.get('height') is not None and new_h < 0:
            raise ValueError(f'copy_object: height must be >= 0: {new_h}')
        _transform_object_geometry(
            cloned,
            old_x=old_x,
            old_y=old_y,
            old_w=old_w,
            old_h=old_h,
            new_x=new_x,
            new_y=new_y,
            new_w=new_w,
            new_h=new_h,
        )

    arch_updates = _prepare_cloned_archestra(
        cloned,
        doc,
        target_window_number=target_window_number,
        symbol_local_indices=symbol_local_indices,
        instance_name=op.get('instance_name'),
        op_name='copy_object',
    )
    doc.objects.append(cloned)
    new_index = len(doc.objects) - 1
    result: dict[str, Any] = {
        'op': 'copy_object',
        'source_window': src_win,
        'source_index': src_idx,
        'new_index': new_index,
        'type': cloned.object_type,
        'caption': cloned.caption,
        'source_location': orig_loc,
        'location': cloned.location,
    }
    if arch_updates:
        result['archestra'] = arch_updates[0] if len(arch_updates) == 1 else arch_updates
    return result


def _find_link_spans(link_records: Sequence[WinToken]) -> list[dict[str, Any]]:
    """Return structural spans ``(start, end, link_index, type_id, type_name)`` for ``0x8001..0x800E`` blocks."""
    spans: list[dict[str, Any]] = []
    start: int | None = None
    type_id: int | None = None
    for i, item in enumerate(link_records):
        if not isinstance(item, tlv.TlvRecord):
            continue
        if item.rid == RID_LINK_START:
            start = i
            type_id = None
        elif item.rid == RID_LINK_END:
            if start is not None:
                type_name = LINK_TYPES.get(type_id, f'Link({type_id})') if type_id is not None else 'Unknown'
                spans.append({
                    'link_index': len(spans),
                    'start': start,
                    'end': i,
                    'type_id': type_id,
                    'type_name': type_name,
                })
            start = None
            type_id = None
        elif start is not None and item.rid == RID_LINK_TYPE and type_id is None:
            type_id = tlv.decode_u32(item.payload)
    return spans


def _consume_bytecode_run(records: Sequence[WinToken], start: int, end: int) -> int:
    """Return index immediately past any contiguous ``0x802C``/``0x802B``/``0x802D`` records in ``[start, end)``."""
    pos = start
    while pos < end:
        item = records[pos]
        if isinstance(item, tlv.TlvRecord) and item.rid in (RID_BYTECODE_C, RID_BYTECODE_B, RID_BYTECODE_D):
            pos += 1
        else:
            break
    return pos


def _extract_compiled_records(compiled: Any, *, op_name: str) -> list[tlv.TlvRecord]:
    """Normalize a ``CompiledBytecode`` object or sequence of bytecode ``TlvRecord``s."""
    raw_recs = compiled.to_tlv_records() if hasattr(compiled, 'to_tlv_records') else compiled
    if not isinstance(raw_recs, (list, tuple)) or not raw_recs:
        raise ValueError(f'{op_name}: compiled bytecode must be a non-empty list of TLV records')
    out: list[tlv.TlvRecord] = []
    for rec in raw_recs:
        if not isinstance(rec, tlv.TlvRecord) or rec.rid not in (RID_BYTECODE_C, RID_BYTECODE_B, RID_BYTECODE_D):
            raise ValueError(
                f'{op_name}: compiled bytecode contains invalid record {rec!r} '
                '(expected 0x802C/0x802B/0x802D TlvRecord)'
            )
        out.append(rec)
    return out


def _lookup_tag_entry(tag_name: str, tag_by_name: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if not isinstance(tag_by_name, dict):
        return None
    direct = tag_by_name.get(tag_name)
    if isinstance(direct, dict):
        return direct
    target_cf = tag_name.casefold()
    for raw_key, entry in tag_by_name.items():
        if not isinstance(entry, dict):
            continue
        ename = entry.get('name')
        if isinstance(ename, str) and ename.casefold() == target_cf:
            return entry
        if isinstance(raw_key, str) and raw_key.casefold() == target_cf:
            return entry
    return None


def _resolve_action_trigger(trigger: int | str) -> tuple[int, str]:
    """Resolve an action-script trigger selector to ``(slot_index, canonical_name)``."""
    if isinstance(trigger, bool):
        raise ValueError(f'set_action_script: invalid trigger {trigger!r}')
    if isinstance(trigger, int):
        if 0 <= trigger < len(ACTION_SCRIPT_TRIGGER_NAMES):
            return trigger, ACTION_SCRIPT_TRIGGER_NAMES[trigger]
        raise ValueError(
            f'set_action_script: trigger index must be 0..{len(ACTION_SCRIPT_TRIGGER_NAMES) - 1}, got {trigger}'
        )
    if not isinstance(trigger, str) or not trigger.strip():
        raise ValueError(f'set_action_script: invalid trigger {trigger!r}')
    raw = trigger.strip().casefold()
    if raw in ACTION_SCRIPT_TRIGGERS:
        idx = ACTION_SCRIPT_TRIGGERS[raw]
        return idx, ACTION_SCRIPT_TRIGGER_NAMES[idx]
    norm = re.sub(r'[^a-z0-9]+', '_', raw).strip('_')
    if norm in ACTION_SCRIPT_TRIGGERS:
        idx = ACTION_SCRIPT_TRIGGERS[norm]
        return idx, ACTION_SCRIPT_TRIGGER_NAMES[idx]
    raise ValueError(
        f'set_action_script: unknown trigger {trigger!r}. '
        f'Allowed: {list(ACTION_SCRIPT_TRIGGER_NAMES)}'
    )


def _select_link_span(
    spans: list[dict[str, Any]],
    op: dict[str, Any],
    *,
    obj_idx: int,
    op_name: str,
) -> dict[str, Any]:
    """Select one ``0x8001..0x800E`` span by ``link_index`` and/or ``link``/``link_kind``/``link_type``."""
    link_index = op.get('link_index')
    raw_sel = op.get('link_type')
    if raw_sel is None:
        raw_sel = op.get('link_kind')
    if raw_sel is None:
        raw_sel = op.get('link')

    if link_index is None and raw_sel is None:
        raise ValueError(f'{op_name}: specify link/link_kind/link_type or link_index')

    resolved_tid: int | None = None
    if raw_sel is not None:
        resolved_tid = resolve_link_type_id(raw_sel)
        if resolved_tid is None:
            raise ValueError(f'{op_name}: unrecognized link selector {raw_sel!r}')

    if link_index is not None:
        if isinstance(link_index, bool) or not isinstance(link_index, int) or not (0 <= link_index < len(spans)):
            raise ValueError(
                f'{op_name}: link_index {link_index!r} out of range for object {obj_idx} '
                f'(has {len(spans)} link(s))'
            )
        span = spans[link_index]
        if resolved_tid is not None and span['type_id'] != resolved_tid:
            raise ValueError(
                f'{op_name}: link_index {link_index} on object {obj_idx} has type '
                f'{span["type_id"]} ({span["type_name"]}), expected {resolved_tid}'
            )
        return span

    matches = [s for s in spans if s['type_id'] == resolved_tid]
    if not matches:
        expected_name = LINK_TYPES.get(resolved_tid, f'Link({resolved_tid})')
        raise ValueError(
            f'{op_name}: object {obj_idx} has no {expected_name} (type {resolved_tid}) link to edit'
        )
    if len(matches) > 1:
        raise ValueError(
            f'{op_name}: object {obj_idx} has {len(matches)} links of type {resolved_tid}; '
            'specify link_index to disambiguate'
        )
    return matches[0]


def _op_set_link_expression(
    doc: WinDocument,
    op: dict[str, Any],
    *,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    compile_expression: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    idx = _resolve_target_object(doc, op, op_name='set_link_expression')
    obj = doc.objects[idx]

    create_if_missing = op.get('create_if_missing', False)
    if not isinstance(create_if_missing, bool):
        raise ValueError(f'set_link_expression: create_if_missing must be bool: {create_if_missing!r}')
    visible_when_true = op.get('visible_when_true')
    if visible_when_true is not None and not isinstance(visible_when_true, bool):
        raise ValueError(f'set_link_expression: visible_when_true must be bool: {visible_when_true!r}')

    expression = op.get('expression')
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError('set_link_expression: expression must be a non-empty string')
    if any(ch in expression for ch in ('\x00', '\r', '\n')):
        raise ValueError('set_link_expression: expression must be a single-line string without NUL characters')
    try:
        expression.encode('cp1252')
    except UnicodeEncodeError as exc:
        raise ValueError(f'set_link_expression: expression cannot be encoded in CP1252: {expression!r}') from exc

    spans = _find_link_spans(obj.link_records) if obj.link_records else []
    raw_sel = op.get('link_type')
    if raw_sel is None:
        raw_sel = op.get('link_kind')
    if raw_sel is None:
        raw_sel = op.get('link')
    resolved_tid = resolve_link_type_id(raw_sel) if raw_sel is not None else None

    if not obj.link_records and not create_if_missing:
        raise ValueError(f'set_link_expression: object {idx} ({obj.object_type}) has no animation links')

    # Create a new Visibility (581) link when create_if_missing=True and none exists on this object.
    if create_if_missing and op.get('link_index') is None and not any(s['type_id'] == resolved_tid for s in spans):
        if resolved_tid != 581:
            raise ValueError(
                'set_link_expression: create_if_missing is only supported for Visibility (581) links'
            )
        expected_type = op.get('expected_type') or infer_link_expected_type(581)
        if op.get('bytecode_records') is not None:
            compiled_recs = _extract_compiled_records(op['bytecode_records'], op_name='set_link_expression')
        else:
            if compile_expression is None or tag_by_name is None:
                raise ValueError(
                    'set_link_expression requires tag_by_name and compile_expression '
                    '(or pre-compiled bytecode_records)'
                )
            compiled = compile_expression(expression, tag_by_name, expected_type=expected_type)
            compiled_recs = _extract_compiled_records(compiled, op_name='set_link_expression')

        vis_on = True if visible_when_true is None else visible_when_true
        vis_code = VISIBILITY_VISIBLE_ON if vis_on else VISIBILITY_VISIBLE_OFF
        new_span: list[tlv.TlvRecord] = [
            tlv.build_record(RID_LINK_START),
            tlv.build_record(RID_LINK_TYPE, tlv.encode_u32(581)),
            tlv.build_record(RID_LINK_FLAGS, b'\x00'),
            tlv.build_record(RID_LINK_EXPR, expression.encode('cp1252') + b'\x00'),
            *compiled_recs,
            tlv.build_record(RID_VISIBILITY_STATE, tlv.encode_u32(vis_code)),
            tlv.build_record(RID_LINK_END),
        ]
        if not obj.link_records:
            obj.link_records = [
                tlv.build_record(RID_LINKS_START),
                *new_span,
                tlv.build_record(RID_LINKS_END),
            ]
        else:
            end_pos = len(obj.link_records)
            if isinstance(obj.link_records[-1], tlv.TlvRecord) and obj.link_records[-1].rid == RID_LINKS_END:
                end_pos -= 1
            obj.link_records[end_pos:end_pos] = new_span
        return {
            'op': 'set_link_expression',
            'object_index': idx,
            'link_index': len(spans),
            'link_type_id': 581,
            'link_type': LINK_TYPES[581],
            'kind': 'expression',
            'expected_type': expected_type,
            'created': True,
            'visible_when_true': vis_on,
            'before': None,
            'after': expression,
            'bytecode_records': len(compiled_recs),
        }

    span = _select_link_span(spans, op, obj_idx=idx, op_name='set_link_expression')
    if span['type_id'] == 402:
        raise ValueError(
            f'set_link_expression: link {span["link_index"]} on object {idx} is an Action Script (402); '
            'use set_action_script instead'
        )
    if visible_when_true is not None and span['type_id'] != 581:
        raise ValueError(
            f'set_link_expression: visible_when_true is only valid on Visibility (581) links, '
            f'not {span["type_name"]} ({span["type_id"]})'
        )

    span_start, span_end = span['start'], span['end']
    expr_idx: int | None = None
    tag_idx: int | None = None
    for pos in range(span_start + 1, span_end):
        rec = obj.link_records[pos]
        if not isinstance(rec, tlv.TlvRecord):
            continue
        if rec.rid == RID_LINK_EXPR and expr_idx is None:
            expr_idx = pos
        elif rec.rid == RID_LINK_TAG and tag_idx is None:
            tag_idx = pos

    if expr_idx is not None:
        old_rec = obj.link_records[expr_idx]
        assert isinstance(old_rec, tlv.TlvRecord)
        old_text = tlv.decode_tlv_text(old_rec.payload)
        expected_type = op.get('expected_type')
        if expected_type is None:
            expected_type = infer_link_expected_type(span['type_id'])

        if op.get('bytecode_records') is not None:
            compiled_recs = _extract_compiled_records(op['bytecode_records'], op_name='set_link_expression')
        else:
            if compile_expression is None or tag_by_name is None:
                raise ValueError(
                    'set_link_expression requires tag_by_name and compile_expression '
                    '(or pre-compiled bytecode_records)'
                )
            compiled = compile_expression(expression, tag_by_name, expected_type=expected_type)
            compiled_recs = _extract_compiled_records(compiled, op_name='set_link_expression')

        new_src_rec = tlv.build_record(
            RID_LINK_EXPR,
            tlv.encode_matching_tlv_text(expression, old_rec.payload),
        )
        bc_end = _consume_bytecode_run(obj.link_records, expr_idx + 1, span_end)
        obj.link_records[expr_idx:bc_end] = [new_src_rec, *compiled_recs]
        if span['type_id'] == 581 and visible_when_true is not None:
            delta = (1 + len(compiled_recs)) - (bc_end - expr_idx)
            new_span_end = span_end + delta
            vis_code = VISIBILITY_VISIBLE_ON if visible_when_true else VISIBILITY_VISIBLE_OFF
            vis_rec = tlv.build_record(RID_VISIBILITY_STATE, tlv.encode_u32(vis_code))
            vis_pos = next(
                (
                    p for p in range(span_start + 1, new_span_end)
                    if isinstance(obj.link_records[p], tlv.TlvRecord)
                    and obj.link_records[p].rid == RID_VISIBILITY_STATE
                ),
                None,
            )
            if vis_pos is not None:
                obj.link_records[vis_pos] = vis_rec
            else:
                obj.link_records.insert(new_span_end, vis_rec)
        res_out: dict[str, Any] = {
            'op': 'set_link_expression',
            'object_index': idx,
            'link_index': span['link_index'],
            'link_type_id': span['type_id'],
            'link_type': span['type_name'],
            'kind': 'expression',
            'expected_type': expected_type,
            'before': old_text,
            'after': expression,
            'bytecode_records': len(compiled_recs),
        }
        if span['type_id'] == 581 and visible_when_true is not None:
            res_out['visible_when_true'] = visible_when_true
        return res_out

    if tag_idx is not None:
        old_rec = obj.link_records[tag_idx]
        assert isinstance(old_rec, tlv.TlvRecord)
        old_text = tlv.decode_tlv_text(old_rec.payload)
        tag_name = expression.strip()

        resolved_tag_id = op.get('tag_id')
        if resolved_tag_id is None:
            if tag_by_name is None:
                raise ValueError(
                    'set_link_expression on a direct-tag link (0x8009/0x802A) requires tag_by_name (or tag_id)'
                )
            entry = _lookup_tag_entry(tag_name, tag_by_name)
            if entry is None:
                raise ValueError(
                    f'set_link_expression: direct-link tag {tag_name!r} does not exist in tag_by_name'
                )
            resolved_tag_id = entry.get('id')
        if (
            isinstance(resolved_tag_id, bool)
            or not isinstance(resolved_tag_id, int)
            or not (1 <= resolved_tag_id <= 0xEFFF)
        ):
            raise ValueError(
                f'set_link_expression: invalid direct tag ID {resolved_tag_id!r} for {tag_name!r}'
            )

        new_tag_rec = tlv.build_record(
            RID_LINK_TAG,
            tlv.encode_matching_tlv_text(tag_name, old_rec.payload),
        )
        new_id_rec = tlv.build_record(RID_DIRECT_TAG_ID, tlv.encode_u32(resolved_tag_id))
        has_802a = (
            tag_idx + 1 < span_end
            and isinstance(obj.link_records[tag_idx + 1], tlv.TlvRecord)
            and obj.link_records[tag_idx + 1].rid == RID_DIRECT_TAG_ID
        )
        end_pos = tag_idx + 2 if has_802a else tag_idx + 1
        obj.link_records[tag_idx:end_pos] = [new_tag_rec, new_id_rec]
        return {
            'op': 'set_link_expression',
            'object_index': idx,
            'link_index': span['link_index'],
            'link_type_id': span['type_id'],
            'link_type': span['type_name'],
            'kind': 'direct_tag',
            'tag_id': resolved_tag_id,
            'before': old_text,
            'after': tag_name,
            'bytecode_records': 1,
        }

    raise ValueError(
        f'set_link_expression: link {span["type_name"]!r} on object {idx} has no editable '
        'expression (0x8004) or direct tag (0x8009) record'
    )


def _op_set_action_script(
    doc: WinDocument,
    op: dict[str, Any],
    *,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    compile_script: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    idx = _resolve_target_object(doc, op, op_name='set_action_script')
    obj = doc.objects[idx]
    if not obj.link_records:
        raise ValueError(f'set_action_script: object {idx} ({obj.object_type}) has no animation links')

    script = op.get('script')
    if not isinstance(script, str):
        raise ValueError('set_action_script: script must be a string')
    if '\x00' in script:
        raise ValueError('set_action_script: script cannot contain NUL characters')
    try:
        script.encode('cp1252')
    except UnicodeEncodeError as exc:
        raise ValueError('set_action_script: script cannot be encoded in CP1252') from exc

    spans = _find_link_spans(obj.link_records)
    link_index = op.get('link_index')
    if link_index is not None:
        span = _select_link_span(
            spans,
            {'link_index': link_index, 'link_type': 402},
            obj_idx=idx,
            op_name='set_action_script',
        )
    else:
        action_spans = [s for s in spans if s['type_id'] == 402]
        if len(action_spans) != 1:
            raise ValueError(
                f'set_action_script: object {idx} must have exactly one Push Button - Action Script (402) link '
                f'(found {len(action_spans)})'
            )
        span = action_spans[0]

    raw_trigger = op.get('trigger')
    if raw_trigger is None:
        raw_trigger = op.get('condition_type')
    requested_slot: tuple[int, str] | None = (
        _resolve_action_trigger(raw_trigger) if raw_trigger is not None else None
    )

    if op.get('bytecode_records') is not None:
        compiled_recs = _extract_compiled_records(op['bytecode_records'], op_name='set_action_script')
    else:
        if compile_script is None or tag_by_name is None:
            raise ValueError(
                'set_action_script requires tag_by_name and compile_script '
                '(or pre-compiled bytecode_records)'
            )
        compiled = compile_script(script, tag_by_name)
        compiled_recs = _extract_compiled_records(compiled, op_name='set_action_script')

    span_start, span_end = span['start'], span['end']
    slot_entries: list[dict[str, Any]] = []
    standalone_scripts: list[int] = []
    pos = span_start + 1
    while pos < span_end:
        rec = obj.link_records[pos]
        if isinstance(rec, tlv.TlvRecord) and rec.rid == RID_ACTION_SLOT_FLAG:
            flag_val = tlv.decode_u32(rec.payload) or 0
            src_idx: int | None = None
            if (
                pos + 1 < span_end
                and isinstance(obj.link_records[pos + 1], tlv.TlvRecord)
                and obj.link_records[pos + 1].rid == RID_LINK_SCRIPT
            ):
                src_idx = pos + 1
            slot_entries.append({
                'slot_idx': len(slot_entries),
                'flag_idx': pos,
                'flag': flag_val,
                'src_idx': src_idx,
            })
            pos = (src_idx + 1) if src_idx is not None else (pos + 1)
            continue
        if isinstance(rec, tlv.TlvRecord) and rec.rid == RID_LINK_SCRIPT:
            standalone_scripts.append(pos)
        pos += 1

    if slot_entries:
        if requested_slot is not None:
            slot_num, trigger_name = requested_slot
            if slot_num >= len(slot_entries):
                raise ValueError(
                    f'set_action_script: trigger slot {slot_num} ({trigger_name}) exceeds '
                    f'available 0x803C slots ({len(slot_entries)}) on object {idx}'
                )
            chosen = slot_entries[slot_num]
        else:
            active_slots = [s for s in slot_entries if s['src_idx'] is not None]
            if len(active_slots) == 1:
                chosen = active_slots[0]
            elif len(active_slots) == 0:
                chosen = slot_entries[0]
            else:
                names = [
                    ACTION_SCRIPT_TRIGGER_NAMES[s['slot_idx']]
                    if s['slot_idx'] < len(ACTION_SCRIPT_TRIGGER_NAMES)
                    else str(s['slot_idx'])
                    for s in active_slots
                ]
                raise ValueError(
                    f'set_action_script: object {idx} has multiple active action script triggers {names}; '
                    'specify trigger to disambiguate'
                )
            slot_num = chosen['slot_idx']
            trigger_name = (
                ACTION_SCRIPT_TRIGGER_NAMES[slot_num]
                if slot_num < len(ACTION_SCRIPT_TRIGGER_NAMES)
                else f'slot_{slot_num}'
            )

        if chosen['src_idx'] is not None:
            src_pos = chosen['src_idx']
            old_rec = obj.link_records[src_pos]
            assert isinstance(old_rec, tlv.TlvRecord)
            old_text = tlv.decode_tlv_text(old_rec.payload)
            new_src_rec = tlv.build_record(
                RID_LINK_SCRIPT,
                tlv.encode_matching_tlv_text(script, old_rec.payload),
            )
            bc_end = _consume_bytecode_run(obj.link_records, src_pos + 1, span_end)
            obj.link_records[src_pos:bc_end] = [new_src_rec, *compiled_recs]
        else:
            old_text = ''
            flag_pos = chosen['flag_idx']
            obj.link_records[flag_pos] = tlv.build_record(RID_ACTION_SLOT_FLAG, tlv.encode_u32(1))
            new_src_rec = tlv.build_record(
                RID_LINK_SCRIPT,
                tlv.encode_tlv_text(script, encoding='cp1252', nul_terminated=True),
            )
            obj.link_records[flag_pos + 1:flag_pos + 1] = [new_src_rec, *compiled_recs]
    else:
        if requested_slot is not None and requested_slot[0] != 0:
            raise ValueError(
                f'set_action_script: object {idx} action script has no 0x803C trigger-slot table '
                f'to select trigger {requested_slot[1]!r}'
            )
        if len(standalone_scripts) != 1:
            raise ValueError(
                f'set_action_script: object {idx} action script has {len(standalone_scripts)} 0x800D record(s) '
                '(expected 1)'
            )
        src_pos = standalone_scripts[0]
        old_rec = obj.link_records[src_pos]
        assert isinstance(old_rec, tlv.TlvRecord)
        old_text = tlv.decode_tlv_text(old_rec.payload)
        new_src_rec = tlv.build_record(
            RID_LINK_SCRIPT,
            tlv.encode_matching_tlv_text(script, old_rec.payload),
        )
        bc_end = _consume_bytecode_run(obj.link_records, src_pos + 1, span_end)
        obj.link_records[src_pos:bc_end] = [new_src_rec, *compiled_recs]
        trigger_name = requested_slot[1] if requested_slot is not None else ACTION_SCRIPT_TRIGGER_NAMES[0]

    return {
        'op': 'set_action_script',
        'object_index': idx,
        'link_index': span['link_index'],
        'link_type_id': 402,
        'link_type': LINK_TYPES[402],
        'trigger': trigger_name,
        'before': old_text,
        'after': script,
        'bytecode_records': len(compiled_recs),
    }


def _op_set_tooltip(doc: WinDocument, op: dict[str, Any]) -> dict[str, Any]:
    """Add, update, or remove a static Tooltip link (Link 483) on an existing object."""
    idx = _resolve_target_object(doc, op, op_name='set_tooltip')
    obj = doc.objects[idx]
    raw_tip = op.get('tooltip')
    if raw_tip is None:
        new_tip = ''
    elif isinstance(raw_tip, str):
        new_tip = raw_tip
    else:
        raise ValueError('set_tooltip: tooltip must be a string or None')
    if any(ch in new_tip for ch in ('\x00', '\r', '\n')):
        raise ValueError('set_tooltip: tooltip must be a single-line string without NUL characters')
    try:
        encoded = new_tip.encode('cp1252')
    except UnicodeEncodeError as exc:
        raise ValueError(f'set_tooltip: tooltip cannot be encoded in CP1252: {new_tip!r}') from exc
    if len(encoded) > 130:
        raise ValueError(f'set_tooltip: tooltip exceeds 130 CP1252 bytes ({len(encoded)})')

    old_tip = obj.tooltip
    spans = _find_link_spans(obj.link_records) if obj.link_records else []
    tip_spans = [s for s in spans if s['type_id'] == 483]

    if not new_tip:
        # Remove existing Tooltip link(s)
        for sp in reversed(tip_spans):
            del obj.link_records[sp['start']:sp['end'] + 1]
        if obj.link_records and not _find_link_spans(obj.link_records):
            obj.link_records.clear()
        return {
            'op': 'set_tooltip',
            'object_index': idx,
            'before': old_tip,
            'after': None,
            'removed': len(tip_spans),
        }

    buf131 = encoded + (b'\x00' * (131 - len(encoded)))
    if tip_spans:
        # Update existing Link 483 in place preserving its original 0x804A ID
        sp = tip_spans[0]
        replaced = False
        for pos in range(sp['start'] + 1, sp['end']):
            rec = obj.link_records[pos]
            if isinstance(rec, tlv.TlvRecord) and rec.rid == RID_TOOLTIP:
                obj.link_records[pos] = tlv.build_record(RID_TOOLTIP, buf131)
                replaced = True
                break
        if not replaced:
            raise ValueError(f'set_tooltip: existing Link 483 on object {idx} has no 0x803E text record')
    else:
        digest = hashlib.sha256(f'tooltip:{idx}:{new_tip}'.encode('utf-8')).digest()
        uid = struct.unpack_from('<I', digest, 0)[0] or 1
        new_recs = [
            tlv.build_record(RID_LINK_START),
            tlv.build_record(RID_LINK_TYPE, tlv.encode_u32(483)),
            tlv.build_record(0x8003, b'\x00'),
            tlv.build_record(0x803D, tlv.encode_u32(2)),
            tlv.build_record(RID_TOOLTIP, buf131),
            tlv.build_record(0x804A, tlv.encode_u32(uid)),
            tlv.build_record(0x804C, tlv.encode_u32(1)),
            tlv.build_record(RID_LINK_END),
        ]
        if obj.link_records:
            insert_at = len(obj.link_records) - 1
            obj.link_records[insert_at:insert_at] = new_recs
        else:
            obj.link_records.extend([
                tlv.build_record(RID_LINKS_START),
                *new_recs,
                tlv.build_record(RID_LINKS_END),
            ])

    return {
        'op': 'set_tooltip',
        'object_index': idx,
        'before': old_tip,
        'after': new_tip,
    }


def _op_set_trend_pens(
    doc: WinDocument,
    op: dict[str, Any],
    *,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    compile_expression: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Update pen expressions (1..4) on a ``RealTimeTrend`` (type 14) offline.

    Refuses ``HistTrend`` (type 16) / ``wztrend`` (type 19) because authoritative runtime pens
    live outside ``.win`` in ``tagname.x`` (HistoryTrend tag slot offsets 104..119, 8x u16 tag IDs)
    and ``retentiv.h`` (8x u32 tag IDs) rather than solely in ``.win`` ``0x0114 allPens``.
    """
    idx = _resolve_target_object(doc, op, op_name='set_trend_pens')
    obj = doc.objects[idx]
    if _contains_histtrend_or_wztrend(obj):
        raise ValueError(
            f'set_trend_pens: object {idx} ({obj.object_type}) is a classic HistTrend/wztrend whose '
            'authoritative runtime pens are stored outside the .win file in tagname.x (HistoryTrend '
            'tag slot offsets 104..119, 8x u16 tag IDs) and retentiv.h (8x u32 tag IDs); mutating only '
            '.win 0x0114 allPens would not update runtime pens and is refused offline. Only RealTimeTrend '
            '(type 14) pens 1..4 are supported.'
        )
    if obj.object_type_id != 14:
        raise ValueError(
            f'set_trend_pens: object {idx} is {obj.object_type!r} (type {obj.object_type_id}), '
            'expected RealTimeTrend (type 14)'
        )

    raw_pens = op.get('pens')
    if not isinstance(raw_pens, dict) or not raw_pens:
        raise ValueError('set_trend_pens: pens must be a non-empty dict mapping pen 1..4 -> expression or None/""')

    pos98 = [
        i for i, item in enumerate(obj.body)
        if isinstance(item, tlv.TlvRecord) and item.rid == RID_RT_TREND_PEN_ENABLED
    ]
    if not pos98:
        raise ValueError(f'set_trend_pens: RealTimeTrend object {idx} has no 0x0098 pen slot records')

    raw_bc_by_pen = op.get('bytecode_by_pen')
    bc_by_pen: dict[int, Any] = {}
    if raw_bc_by_pen is not None:
        if not isinstance(raw_bc_by_pen, dict):
            raise ValueError('set_trend_pens: bytecode_by_pen must be a dict mapping pen number -> bytecode records')
        for k, v in raw_bc_by_pen.items():
            try:
                pnum = int(k) if not isinstance(k, bool) else -1
            except (TypeError, ValueError) as exc:
                raise ValueError(f'set_trend_pens: invalid pen number {k!r} in bytecode_by_pen') from exc
            bc_by_pen[pnum] = v

    # Validate & compile every requested pen upfront before mutating obj.body.
    planned: dict[int, tuple[str | None, list[tlv.TlvRecord]]] = {}
    for raw_pen, raw_expr in raw_pens.items():
        try:
            pen_num = int(raw_pen) if not isinstance(raw_pen, bool) else -1
        except (TypeError, ValueError) as exc:
            raise ValueError(f'set_trend_pens: invalid pen number {raw_pen!r}') from exc
        if not (1 <= pen_num <= 4):
            raise ValueError(f'set_trend_pens: RealTimeTrend pen number must be in 1..4, got {raw_pen!r}')
        if pen_num in planned:
            raise ValueError(f'set_trend_pens: duplicate pen number {pen_num}')
        if pen_num > len(pos98):
            raise ValueError(
                f'set_trend_pens: RealTimeTrend object {idx} only has {len(pos98)} pen slot(s)'
            )
        if raw_expr is None or (isinstance(raw_expr, str) and not raw_expr.strip()):
            planned[pen_num] = (None, [])
            continue
        if not isinstance(raw_expr, str):
            raise ValueError(f'set_trend_pens: pen {pen_num} expression must be a string or None')
        if any(ch in raw_expr for ch in ('\x00', '\r', '\n')):
            raise ValueError(f'set_trend_pens: pen {pen_num} expression must be single-line without NUL')
        try:
            enc = raw_expr.encode('cp1252')
        except UnicodeEncodeError as exc:
            raise ValueError(f'set_trend_pens: pen {pen_num} expression cannot be encoded in CP1252') from exc
        if len(enc) > 1023:
            raise ValueError(f'set_trend_pens: pen {pen_num} expression exceeds 1023 CP1252 bytes')

        if pen_num in bc_by_pen:
            compiled_recs = _extract_compiled_records(bc_by_pen[pen_num], op_name='set_trend_pens')
        else:
            if compile_expression is None or tag_by_name is None:
                raise ValueError(
                    'set_trend_pens requires tag_by_name and compile_expression (or pre-compiled bytecode_by_pen)'
                )
            compiled = compile_expression(raw_expr, tag_by_name, expected_type='real')
            compiled_recs = _extract_compiled_records(compiled, op_name='set_trend_pens')
        planned[pen_num] = (raw_expr, compiled_recs)

    before_pens: dict[int, str | None] = {}
    after_pens: dict[int, str | None] = {}
    total_bc_recs = 0

    # Mutate slots from highest pen index down to lowest so earlier indices remain valid.
    for pen_num in sorted(planned, reverse=True):
        p_start = pos98[pen_num - 1]
        p_end = pos98[pen_num] if pen_num < len(pos98) else len(obj.body)
        old_expr: str | None = None
        cursor = p_start + 1
        if (
            cursor < p_end
            and isinstance(obj.body[cursor], tlv.TlvRecord)
            and obj.body[cursor].rid == RID_LINK_EXPR
        ):
            old_expr = tlv.decode_tlv_text(obj.body[cursor].payload)
            cursor = _consume_bytecode_run(obj.body, cursor + 1, p_end)
        else:
            cursor = _consume_bytecode_run(obj.body, cursor, p_end)

        new_expr, compiled_recs = planned[pen_num]
        if new_expr is None:
            replacement: list[WinToken | WinObject] = [
                tlv.build_record(RID_RT_TREND_PEN_ENABLED, tlv.encode_u32(0)),
            ]
        else:
            replacement = [
                tlv.build_record(RID_RT_TREND_PEN_ENABLED, tlv.encode_u32(1)),
                tlv.build_record(RID_LINK_EXPR, new_expr.encode('cp1252') + b'\x00'),
                *compiled_recs,
            ]
            total_bc_recs += len(compiled_recs)

        obj.body[p_start:cursor] = replacement
        before_pens[pen_num] = old_expr
        after_pens[pen_num] = new_expr

    return {
        'op': 'set_trend_pens',
        'object_index': idx,
        'object_type': 'RealTimeTrend',
        'before': dict(sorted(before_pens.items())),
        'after': dict(sorted(after_pens.items())),
        'bytecode_records': total_bc_recs,
    }


_OP_HANDLERS = {
    'delete_object': _op_delete_object,
    'move_resize_object': _op_move_resize_object,
    'substitute_strings': _op_substitute_strings,
    'style_object': _op_style_object,
    'duplicate_object': _op_duplicate_object,
    'set_tooltip': _op_set_tooltip,
    'set_archestra_properties': _op_set_archestra_properties,
}

_COMPILED_OP_NAMES = frozenset({'set_link_expression', 'set_action_script', 'set_trend_pens'})
_CROSS_WINDOW_OP_NAMES = frozenset({'copy_object'})
_ALL_OP_NAMES = frozenset(_OP_HANDLERS) | _COMPILED_OP_NAMES | _CROSS_WINDOW_OP_NAMES


def apply_object_ops_bytes(
    data: bytes,
    ops: list[dict[str, Any]],
    *,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    compile_expression: Callable[..., Any] | None = None,
    compile_script: Callable[..., Any] | None = None,
    source_docs: dict[str, WinDocument] | None = None,
    target_window_number: int | None = None,
    symbol_local_indices: dict[str, int] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Apply lossless offline object mutations to raw ``.win`` bytes.

    Supported ops (specified via ``op`` or ``action`` key):
    * ``delete_object``: by ``object_index`` or exact ``bbox`` ``[x, y, w, h]``
    * ``move_resize_object``: by ``object_index`` with ``dx/dy`` or ``x/y/width/height``
    * ``substitute_strings``: replaces in ``0x25`` captions & ``0x803E`` tooltips (CP1252-validated)
    * ``style_object``: updates ``fill_color``/``fill_style`` (``0x36``),
      ``line_color``/``line_width``/``line_style`` (``0x35``),
      ``font_height``/``font_name``/``font_weight``/``font_italic`` (``0x23``/``0x13C``),
      or ``HistTrend`` (16) / ``RealTimeTrend`` (14) chart/grid/pen colors and pen widths
    * ``duplicate_object``: deep-clones object (with all links & compiled bytecode) at ``(dx, dy)``;
      refuses ActiveX/``OCXGOT`` (types 20/21)
    * ``set_tooltip``: adds, updates, or clears native Link 483 static tooltip
    * ``set_archestra_properties``: edits direct-reference/constant custom properties, substitute
      strings, and/or ``instance_name`` on an existing 2017 ArchestrASymbol (``0x01A2`` + ``0x01A1``)
    * ``copy_object``: losslessly copies any object (including SmartSymbols and ArchestrASymbols;
      refuses ActiveX/``OCXGOT``) from ``source_window`` into this window with optional repositioning
    * ``set_link_expression``: updates an existing link's ``0x8004`` expression + compiled
      ``0x802C``/``0x802B``/``0x802D`` bytecode (via ``compile_expression`` + ``tag_by_name`` or
      pre-compiled ``bytecode_records``) or direct-tag ``0x8009`` + ``0x802A`` pair
    * ``set_action_script``: updates an existing ``402`` Action Script link's ``0x800D`` statement +
      compiled ``0x802C``/``0x802B``/``0x802D`` bytecode (via ``compile_script`` + ``tag_by_name`` or
      pre-compiled ``bytecode_records``)
    * ``set_trend_pens``: updates ``RealTimeTrend`` (type 14) pens ``1..4`` (``0x0098`` + ``0x8004`` +
      compiled ``expected_type='real'`` bytecode, or disables with ``None``/``""``); refuses
      ``HistTrend`` (type 16) / ``wztrend`` (type 19) whose runtime pens live in ``tagname.x``/``retentiv.h``
    """
    if not isinstance(ops, list):
        raise ValueError('ops must be a list of operation dicts')

    doc = parse_win(data)
    count_before = len(doc.objects)
    results: list[dict[str, Any]] = []

    for i, op in enumerate(ops):
        if not isinstance(op, dict):
            raise ValueError(f'Op {i}: expected a dict, got {type(op).__name__}')
        op_name = op.get('op') or op.get('action')
        if not isinstance(op_name, str) or op_name not in _ALL_OP_NAMES:
            raise ValueError(
                f'Op {i}: unsupported op {op_name!r}. Allowed: {sorted(_ALL_OP_NAMES)}'
            )
        if op_name == 'set_link_expression':
            results.append(
                _op_set_link_expression(
                    doc,
                    op,
                    tag_by_name=tag_by_name,
                    compile_expression=compile_expression,
                )
            )
        elif op_name == 'set_action_script':
            results.append(
                _op_set_action_script(
                    doc,
                    op,
                    tag_by_name=tag_by_name,
                    compile_script=compile_script,
                )
            )
        elif op_name == 'set_trend_pens':
            results.append(
                _op_set_trend_pens(
                    doc,
                    op,
                    tag_by_name=tag_by_name,
                    compile_expression=compile_expression,
                )
            )
        elif op_name == 'copy_object':
            results.append(
                _op_copy_object(
                    doc,
                    op,
                    source_docs=source_docs,
                    target_window_number=target_window_number,
                    symbol_local_indices=symbol_local_indices,
                )
            )
        else:
            results.append(_OP_HANDLERS[op_name](doc, op))

    updated_bytes = serialize_win(doc)
    summary = {
        'ops_applied': len(results),
        'object_count_before': count_before,
        'object_count_after': len(doc.objects),
        'changed': updated_bytes != data,
        'results': results,
    }
    return updated_bytes, summary


def apply_object_ops_file(
    path: Path | str,
    ops: list[dict[str, Any]],
    *,
    tag_by_name: dict[str, dict[str, Any]] | None = None,
    compile_expression: Callable[..., Any] | None = None,
    compile_script: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read a ``.win`` file, apply lossless offline object ops, and atomically write if changed."""
    win_path = Path(path)
    original = win_path.read_bytes()
    updated, summary = apply_object_ops_bytes(
        original,
        ops,
        tag_by_name=tag_by_name,
        compile_expression=compile_expression,
        compile_script=compile_script,
    )
    if updated != original:
        atomic_write_bytes(win_path, updated)
    return {'file': str(win_path), **summary}
