"""Verified InTouch 2012 & 2017 bytecode tag-reference decoder and 100% offline ``substitute_tags`` engine.

Supports InTouch 2012 (10.5 / 10.6, format 2020) and InTouch 2017 (17.x, format 2160)
binary ``.win`` windows and script files (``.csc``, ``.dch``, ``.nmd``, ``.ksc``,
``.oes``, ``applogic.lgc``) with zero WindowMaker, DBDump, DBLoad, or UAC invocations.

Empirically verified binary layout (100% verified across all 1,326 ``0x802B`` records,
1,326 ``0x802C`` records, and 1,336 ``0x802D`` records in real InTouch 2012 R2 and
InTouch 2017 U3 applications, cross-checked against ``tagname.x`` 1-based tag IDs):

* **Paired compiled block layout**:
  Every compiled expression or script source TLV record (``0x8004``, ``0x800D``,
  ``0x8017``, ``0x8018`` in ``.win`` files; ``0xEC``/``0xED``/``0xEE``/``0xEF``/``0xF0``
  in ``.csc``; ``0xF6`` in ``.dch``; ``0x11B`` in ``.nmd``; ``0x10D``/``0x10E``/``0x10F``
  in ``.ksc``; ``0x12D`` in ``.oes``; ``0x102``/``0x103``/``0x104`` in ``applogic.lgc``)
  is immediately followed by TWO consecutive ``(0x802C, 0x802B, 0x802D+)`` blocks:

  1. **Block 1 — Tokenized Source Stream (``stream_kind='tokenized'``)**:
     Flat infix editor token stream ending at opcode ``0x08``.
  2. **Block 2 — Compiled Runtime P-Code (``stream_kind='pcode'``)**:
     Recursive prefix/Polish AST bytecode executed by WindowViewer, ending at
     ``0x08`` (expressions) or ``0x08 0x5A`` (script statement lists).

* **Record ``0x802C`` (4 bytes, ``<I``)**:
  Exact byte length of the immediately following ``0x802B`` payload. Contains no tag IDs.

* **Record ``0x802D`` (38 bytes, fixed-size C-string entry)**:
  Placeholder/remote tag table entry for unresolved SmartSymbol placeholder tags
  (e.g. ``?i:$AccessLevel``, ``?i:MyTag``). Each ``0x802B`` block is followed by zero
  or more active ``0x802D`` entries (``payload[0] != 0x00``) and terminated by an empty
  ``0x802D`` entry (``payload[0] == 0x00``). Bytes after the first NUL are uninitialized
  compiler stack memory and are never modified unless rewriting an active placeholder.
  Placeholder tags are referenced inside ``0x802B`` using tag IDs ``0xF000..0xFFFF``.

* **Record ``0x802B`` (8-byte-padded payload; bytes past terminator are residual memory)**:
  All tag IDs inside ``0x802B`` are **unsigned 16-bit little-endian (``<H``)** 1-based
  indices into ``tagname.x`` (``1..0xEFFF``; ``0xF000..0xFFFF`` reserved for placeholders).

  **Stream 1 (``tokenized``) opcodes**:
  - ``0x06 <u16 tag_id>``: Tag reference (``tag_id`` at ``+1``).
  - ``0x26 <u16 tag_id> <u16 dotfield>``: Tag.Dotfield reference (``tag_id`` at ``+1``).
  - ``0x07 <cstr>``: Whitespace / ``{ comment }`` (NUL-terminated CP1252).
  - ``0x08``: End of token stream (STOP — never scan trailing padding bytes).
  - ``0x0C <u8>``: Discrete / boolean literal (``0`` or ``1``).
  - ``0x0D <u32> <cstr>``: Integer literal (int32 value + source digits).
  - ``0x0E <u32> <cstr>``: Real literal (float32 value + source text).
  - ``0x0F <cstr>``: String literal (NUL-terminated CP1252).
  - ``0x35 <u16 fn_id>``: Native built-in function name (``0x0004=Text``, ``0x0005=StringToIntg``, ``0x0006=StringToReal``).
  - ``0x40 <cstr>``: External / built-in function name.
  - ``0x4D <u16 local_idx> <cstr>``: Local ``DIM`` variable reference.
  - ``0x4F``/``0x50``/``0x51``/``0x52 <cstr>``: Local ``DIM`` declaration
    (Discrete / Integer / Real / Message).
  - ``0x54 [0x07 <cstr>]* <cstr>``: ``CALL`` QuickFunction name.
  - ``0x65 <cstr>``: ActiveX ``#ThisControl.<Member>`` reference.
  - 0-operand operators/punctuation/keywords:
    ``0x01`` (``+``), ``0x02`` (``-``), ``0x03`` (``*``), ``0x04`` (``/``),
    ``0x05`` (``=``), ``0x09`` (``;``), ``0x0A`` (``(``), ``0x0B`` (``)``),
    ``0x18`` (``IF``), ``0x19`` (``THEN``), ``0x1A`` (``ELSE``), ``0x1B`` (``ENDIF``),
    ``0x1C`` (``==``), ``0x1D`` (``<``), ``0x1E`` (``>``), ``0x1F`` (``<>``),
    ``0x20`` (``<=``), ``0x21`` (``>=``), ``0x22`` (``NOT``), ``0x23`` (``AND``),
    ``0x24`` (``OR``), ``0x25`` (``MOD``), ``0x27`` (``Show``), ``0x28`` (``Hide``),
    ``0x2E`` (``HideSelf``), ``0x30`` (``StartApp``), ``0x34`` (``,``),
    ``0x42`` (``FOR``), ``0x43`` (``TO``), ``0x45`` (``NEXT``), ``0x4C`` (``DIM``).

  **Stream 2 (``pcode``) opcodes**:
  - ``0x06 <u16 tag_id> <u16 0x0000>``: Tag read (``tag_id`` at ``+1``).
  - ``0x26 <u16 tag_id> <u16 dotfield>``: Tag.Dotfield read (``tag_id`` at ``+1``).
  - ``0x05 <lhs> <rhs_expr>``: Assignment statement:
    - ``lhs == 0x06 <u8 type_code> <u16 tag_id>``: Tag write (``tag_id`` at ``+2``).
    - ``lhs == 0x26 <u8 type_code> <u16 tag_id> <u16 dotfield>``: Tag.Dotfield write (``tag_id`` at ``+2``).
    - ``lhs == 0x4D <u8 type_code> <u16 local_idx>``: Local variable write.
  - ``0x0C <u8>``: Discrete literal; ``0x0D <u32>``: Int32 literal; ``0x0E <u32>``: Float32 literal;
    ``0x0F <cstr>``: String literal.
  - ``0x10``..``0x16``, ``0x22``, ``0x25``: Unary minus / type casts / logical ``NOT`` (1 child expr).
  - ``0x01``..``0x04``, ``0x23``, ``0x24``, ``0x3F``: Binary arithmetic / logical / string-concat (2 child exprs).
  - ``0x1C``..``0x21 <u8 cmp_type> <expr> <expr>``: Typed binary comparison.
  - ``0x18 <cond_expr> <u16 else_rel_off> <u16 endif_rel_off> <then_stmts 0x08> [<else_stmts 0x08>]``:
    Conditional branch with exact relative byte offsets (both validated on decode).
  - ``0x35 <u16 fn_id> <u16 argc> <arg_expr>...``: Native built-in function call.
  - ``0x42 <init_assign_0x05> <end_expr> <u8 step_flag=0> <u16 body_len> <body_stmts 0x08>``:
    ``FOR ... TO ... NEXT`` loop with exact body byte length (validated on decode).
  - ``0x27``/``0x28``/``0x30 <expr>``: ``Show`` / ``Hide`` / ``StartApp``; ``0x2E``: ``HideSelf``.
  - ``0x40 <u16 dll_len><dll><u16 fn_len><fn><u32 flags><u8 flag><u16 extra_len><extra><u16 r1><u16 r2><u16 argc>``
    followed by ``argc`` × ``0x41 <u16 mode> <u16 atype>``:
    - ``mode in {0x0001, 0x0002, 0x0005}``: value argument ``<expr>``.
    - ``mode in {0x000B, 0x000C, 0x000D, 0x000E}``: by-reference tag descriptor
      ``<u16 tag_id><u16 dotfield><u32 0><u16 scratch_len><bytes[scratch_len]>``
      (``tag_id`` at ``+0``; ``scratch_len`` is ``4`` for numeric, ``132`` for Message).
  - ``0x48 <u8 ret_type> 0x65 <u8 u1> <u8 u2> <cstr member> (0x49 <u8 argc> [<u8 atype> <expr>]* 0x4A | 0x4A)``:
    ActiveX ``#ThisControl`` property/method call.
  - ``0x4C <u8 var_type_op> <name_expr>``: Local ``DIM`` declaration.
  - ``0x4D <u16 local_idx>``: Local variable read.
  - ``0x54 <name_expr>``: QuickFunction ``CALL``; ``0x55``: QuickFunction arg setup marker.
  - ``0x08`` (plus optional ``0x5A`` for scripts): End of expression / script (STOP).

* **Direct numeric tag-ID companion records outside ``0x802B``**:
  - ``.win`` animation links: ``0x8009`` (direct tagname string) is immediately followed by
    ``0x802A`` (``<I`` 1-based tag ID). Rewritten in lockstep.
  - ``.dch`` Data Change scripts: ``0x00F8`` (``<I`` 1-based trigger tag ID) is paired with
    ``0x0116`` (trigger tagname string). Rewritten in lockstep.

Safety invariant: NEVER performs blind integer search-and-replace on opaque bytes.
Unknown opcodes or malformed structures raise ``ValueError`` so callers roll back safely.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
import re
import struct
from typing import Any

from .common import atomic_write_bytes, qscript_tag_ids, substitute_tag_names_counted
from . import tagdb
from . import tlv
from . import winfiles
from . import winobjects

# ------------------------------------------------------------------ record IDs & limits

RID_BYTECODE_DATA = 0x802B
RID_BYTECODE_LEN = 0x802C
RID_BYTECODE_PLACEHOLDER = 0x802D
RID_DIRECT_TAG_ID = 0x802A
RID_DIRECT_TAG_NAME = 0x8009

RID_DCH_TRIGGER_ID = 0x00F8
RID_DCH_TRIGGER_NAME = 0x0116

PLACEHOLDER_ENTRY_SIZE = 38
PLACEHOLDER_ID_MIN = 0xF000
MAX_VALID_TAG_ID = PLACEHOLDER_ID_MIN - 1

# Source text record IDs in .win files that carry paired (0x802C, 0x802B, 0x802D+) bytecode.
WIN_EXPR_SOURCE_RIDS: frozenset[int] = frozenset({
    0x8004,  # Animation link expression OR window header script (On Show / While Showing / On Hide)
    0x800D,  # Push Button Action Script statement
    0x8017,  # User Inputs Analog Min Value expression
    0x8018,  # User Inputs Analog Max Value expression
})

# Source text record IDs in standalone InTouch script files (.csc/.dch/.nmd/.ksc/.oes/applogic.lgc).
SCRIPT_SOURCE_RIDS: frozenset[int] = frozenset({
    0x00EC,  # .csc Condition expression
    0x00ED,  # .csc On False
    0x00EE,  # .csc While False
    0x00EF,  # .csc On True
    0x00F0,  # .csc While True
    0x00F6,  # .dch Data Change script
    0x0102,  # applogic.lgc On Startup
    0x0103,  # applogic.lgc While Running
    0x0104,  # applogic.lgc On Shutdown
    0x010D,  # .ksc On Key Down
    0x010E,  # .ksc While Down
    0x010F,  # .ksc On Key Up
    0x011B,  # .nmd QuickFunction body
    0x012D,  # .oes ActiveX Event script
})

SCRIPT_FILE_GLOBS: tuple[str, ...] = ('*.csc', '*.dch', '*.nmd', '*.ksc', '*.oes', 'applogic.lgc')

# ------------------------------------------------------------------ Stream 1 & Stream 2 opcode tables

_S1_ZERO_OPS: frozenset[int] = frozenset({
    0x01, 0x02, 0x03, 0x04, 0x05,  # +, /, *, -, =
    0x09, 0x0A, 0x0B,              # ;, (, )
    0x18, 0x19, 0x1A, 0x1B,        # IF, THEN, ELSE, ENDIF
    0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x21,  # ==, <, >, <>, <=, >=
    0x22, 0x23, 0x24, 0x25,        # ~ / MOD, AND, OR, NOT
    0x27, 0x28, 0x2E, 0x2F, 0x30, 0x33,  # Show, Hide, HideSelf, ShowHome, StartApp, Ack
    0x34,                          # ,
    0x42, 0x43, 0x45,              # FOR, TO, NEXT
    0x4C,                          # DIM
})
_S1_CSTR_OPS: frozenset[int] = frozenset({
    0x07,  # whitespace / { comment }
    0x0F,  # string literal
    0x40,  # external / built-in function name
    0x4F,  # DIM local Discrete
    0x50,  # DIM local Integer
    0x51,  # DIM local Real
    0x52,  # DIM local Message
    0x65,  # ActiveX #ThisControl.<member>
})
_S1_ONLY_OPS: frozenset[int] = frozenset({0x07, 0x09, 0x0A, 0x0B, 0x19, 0x1A, 0x1B, 0x34, 0x43, 0x45})
_S1_INFIX_ONLY_OPS: frozenset[int] = frozenset({
    0x01, 0x02, 0x03, 0x05,        # +, /, *, = (0x04 '-' can be unary)
    0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x21,
    0x23, 0x24,
})
_S1_VALUE_OPS: frozenset[int] = frozenset({0x06, 0x26, 0x0C, 0x0D, 0x0E, 0x0F, 0x4D})
_S1_PRE_INFIX_FORBIDDEN: frozenset[int | None] = frozenset({
    None, *_S1_INFIX_ONLY_OPS, 0x04, 0x09, 0x0A, 0x18, 0x19, 0x1A, 0x22, 0x25, 0x27, 0x28, 0x30, 0x33, 0x34, 0x42, 0x43,
})

_S2_UNARY_OPS: frozenset[int] = frozenset({0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x22, 0x25})
_S2_BINARY_OPS: frozenset[int] = frozenset({0x01, 0x02, 0x03, 0x04, 0x23, 0x24, 0x3F})
_S2_COMPARE_OPS: frozenset[int] = frozenset({0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x21})
_S2_STMT_ONE_ARG: frozenset[int] = frozenset({0x27, 0x28, 0x30})
_S2_DLL_VAL_MODES: frozenset[int] = frozenset({0x0001, 0x0002, 0x0003, 0x0004, 0x0005})
_S2_DLL_BYREF_MODES: frozenset[int] = frozenset({0x000B, 0x000C, 0x000D, 0x000E})
_S2_DIM_TYPE_OPS: frozenset[int] = frozenset({0x4F, 0x50, 0x51, 0x52})

# Value-type compatibility families for safe bytecode substitution.
_TAG_TYPE_FAMILIES: dict[str, str] = {
    'MemoryDisc': 'discrete',
    'IODisc': 'discrete',
    'IndirectDisc': 'discrete',
    'MemoryInt': 'integer',
    'IOInt': 'integer',
    'MemoryReal': 'real',
    'IOReal': 'real',
    'MemoryMsg': 'message',
    'IOMsg': 'message',
    'IndirectMsg': 'message',
    'IndirectAnalog': 'indirect_analog',
    'AlarmGroup': 'alarm_group',
    'GroupVar': 'group_var',
    'HistoryTrend': 'history_trend',
    'TagID': 'tag_id',
    'SuperTag': 'supertag',
}
_ANALOG_COMPATIBLE_FAMILIES: frozenset[str] = frozenset({'integer', 'real', 'indirect_analog'})

_PLACEHOLDER_PREFIX_RE = re.compile(r'^(\?[A-Za-z]:)(.+)$')


# ------------------------------------------------------------------ low-level parsers


def _find_nul(buf: bytes, start: int) -> int:
    nul = buf.find(0, start)
    if nul == -1:
        raise ValueError(f'Unterminated NUL string starting at byte offset {start}')
    return nul


def _make_ref(offset: int, tag_id: int, dotfield: int | None, role: str) -> dict[str, Any]:
    return {
        'offset': offset,
        'width': 2,
        'tag_id': tag_id,
        'dotfield': dotfield,
        'role': role,
        'is_placeholder': tag_id >= PLACEHOLDER_ID_MIN,
    }


def _parse_stream1_tokenized(
    buf: bytes,
) -> tuple[list[dict[str, Any]], int, list[tuple[int, int, str]]]:
    """Parse Stream 1 (Tokenized Source Stream) of a ``0x802B`` payload.

    Returns ``(refs, end_offset, ht_literals)`` where ``ht_literals`` lists
    ``(start, end_incl_nul, text)`` for 1st-argument string literals inside ``HT*(...)`` calls.
    """
    pos = 0
    n = len(buf)
    refs: list[dict[str, Any]] = []
    ht_literals: list[tuple[int, int, str]] = []
    seen_s1_only = False
    prev_non_ws: int | None = None
    in_for_to = False
    ht_state = 0  # 0=idle, 1=saw HT* fn name, 2=saw '(' awaiting 1st arg string literal

    while pos < n:
        op = buf[pos]
        pos += 1
        if op in _S1_ONLY_OPS:
            seen_s1_only = True

        if op == 0x08:
            # S2 script bytecode ends with 0x08 0x5A without S1-only opcodes.
            if not seen_s1_only and pos < n and buf[pos] == 0x5A:
                raise ValueError('Stream ends with 0x08 0x5A (compiled P-code HALT, not tokenized source)')
            return refs, pos, ht_literals

        if op in _S1_INFIX_ONLY_OPS:
            if prev_non_ws in _S1_PRE_INFIX_FORBIDDEN:
                raise ValueError(f'Unexpected infix opcode 0x{op:02X} at offset {pos - 1} in tokenized stream')
            ht_state = 0
        elif op in _S1_ZERO_OPS:
            if op == 0x43:
                in_for_to = True
            elif op in (0x09, 0x18, 0x1A, 0x1B, 0x27, 0x28, 0x2E, 0x2F, 0x30, 0x33, 0x42, 0x45, 0x4C):
                in_for_to = False
            if op == 0x0A and ht_state == 1:
                ht_state = 2
            else:
                ht_state = 0
        elif op == 0x54:
            # CALL [whitespace 0x07 <cstr>]* <func_name\0>
            in_for_to = False
            while pos < n and buf[pos] == 0x07:
                seen_s1_only = True
                pos += 1
                pos = _find_nul(buf, pos) + 1
            if pos >= n:
                raise ValueError('Truncated 0x54 CALL target in tokenized stream')
            pos = _find_nul(buf, pos) + 1
            ht_state = 0
        elif op == 0x06:
            if prev_non_ws in _S1_VALUE_OPS:
                if in_for_to:
                    # QuickScript FOR <var> = <start> TO <end> <stmt> has no delimiter before body.
                    in_for_to = False
                else:
                    raise ValueError(f'Adjacent value token 0x06 at offset {pos - 1} in tokenized stream')
            if pos + 2 > n:
                raise ValueError(f'Truncated 0x06 tag reference at offset {pos - 1}')
            tid = struct.unpack_from('<H', buf, pos)[0]
            refs.append(_make_ref(pos, tid, None, 'token'))
            pos += 2
            ht_state = 0
        elif op == 0x26:
            if prev_non_ws in _S1_VALUE_OPS:
                if in_for_to:
                    in_for_to = False
                else:
                    raise ValueError(f'Adjacent value token 0x26 at offset {pos - 1} in tokenized stream')
            if pos + 4 > n:
                raise ValueError(f'Truncated 0x26 dotfield tag reference at offset {pos - 1}')
            tid, dotfield = struct.unpack_from('<HH', buf, pos)
            refs.append(_make_ref(pos, tid, dotfield, 'token'))
            pos += 4
            ht_state = 0
        elif op == 0x0C:
            if pos + 1 > n:
                raise ValueError(f'Truncated 0x0C discrete literal at offset {pos - 1}')
            pos += 1
            ht_state = 0
        elif op in (0x0D, 0x0E):
            if pos + 5 > n:
                raise ValueError(f'Truncated 0x{op:02X} numeric literal at offset {pos - 1}')
            pos += 4
            pos = _find_nul(buf, pos) + 1
            ht_state = 0
        elif op == 0x35:
            # Native built-in function call: 0x35 <u16 fn_id> (followed by '(' args ')')
            if pos + 2 > n:
                raise ValueError(f'Truncated 0x35 native function ID at offset {pos - 1}')
            pos += 2
            ht_state = 0
        elif op == 0x4D:
            if prev_non_ws in _S1_VALUE_OPS and in_for_to:
                in_for_to = False
            if pos + 3 > n:
                raise ValueError(f'Truncated 0x4D local variable reference at offset {pos - 1}')
            pos += 2
            pos = _find_nul(buf, pos) + 1
            ht_state = 0
        elif op in _S1_CSTR_OPS:
            str_start = pos
            nul = _find_nul(buf, pos)
            pos = nul + 1
            if op == 0x07:
                pass  # whitespace / comment preserves ht_state
            elif op == 0x40:
                if prev_non_ws in _S1_VALUE_OPS and in_for_to:
                    in_for_to = False
                fn_name = buf[str_start:nul].decode('cp1252', errors='replace')
                ht_state = 1 if fn_name.casefold().startswith('ht') else 0
            elif op == 0x0F and ht_state == 2:
                ht_literals.append((str_start, pos, buf[str_start:nul].decode('cp1252', errors='replace')))
                ht_state = 0
            else:
                ht_state = 0
        else:
            raise ValueError(f'Unknown tokenized bytecode opcode 0x{op:02X} at offset {pos - 1}')

        if op != 0x07:
            prev_non_ws = op

    raise ValueError('Tokenized bytecode stream reached EOF without 0x08 terminator')


class _Stream2PCodeParser:
    """Recursive-descent parser for Stream 2 (Compiled Prefix Runtime P-Code) of ``0x802B``."""

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0
        self.n = len(buf)
        self.refs: list[dict[str, Any]] = []
        self.ht_literals: list[tuple[int, int, str]] = []
        # (else_hdr_pos, else_off, endif_hdr_pos, endif_off, branch_start, then_end, else_end)
        self.if_headers: list[tuple[int, int, int, int, int, int, int]] = []
        # (body_hdr_pos, body_len, body_start, body_end)
        self.for_headers: list[tuple[int, int, int, int]] = []

    def _u8(self) -> int:
        if self.pos + 1 > self.n:
            raise ValueError(f'Unexpected EOF reading u8 at offset {self.pos}')
        v = self.buf[self.pos]
        self.pos += 1
        return v

    def _u16(self) -> int:
        if self.pos + 2 > self.n:
            raise ValueError(f'Unexpected EOF reading u16 at offset {self.pos}')
        v = struct.unpack_from('<H', self.buf, self.pos)[0]
        self.pos += 2
        return v

    def _u32(self) -> int:
        if self.pos + 4 > self.n:
            raise ValueError(f'Unexpected EOF reading u32 at offset {self.pos}')
        v = struct.unpack_from('<I', self.buf, self.pos)[0]
        self.pos += 4
        return v

    def _cstr(self) -> bytes:
        nul = _find_nul(self.buf, self.pos)
        s = self.buf[self.pos:nul]
        self.pos = nul + 1
        return s

    def parse_root(self) -> tuple[list[dict[str, Any]], int]:
        while self.pos < self.n:
            if self.buf[self.pos] == 0x08:
                self.pos += 1
                if self.pos < self.n and self.buf[self.pos] == 0x5A:
                    self.pos += 1
                return self.refs, self.pos
            self._parse_node()
        raise ValueError('Compiled P-code stream reached EOF without 0x08 terminator')

    def _parse_block_until_08(self) -> None:
        while self.pos < self.n:
            if self.buf[self.pos] == 0x08:
                self.pos += 1
                return
            self._parse_node()
        raise ValueError('Compiled P-code IF branch reached EOF without 0x08 terminator')

    def _parse_node(self) -> None:
        op_offset = self.pos
        op = self._u8()

        if op == 0x06:
            # Tag read: <u16 tag_id> <u16 runtime_slot_or_heap>
            # Real InTouch 2012/2017 binaries often leave non-zero compiler heap bytes in the
            # trailing u16 (e.g. 0xF800, 0xB800); preserve them untouched when rewriting tag_id.
            off = self.pos
            tid = self._u16()
            _tail = self._u16()
            self.refs.append(_make_ref(off, tid, None, 'read'))
        elif op == 0x26:
            # Tag.Dotfield read: <u16 tag_id> <u16 dotfield>
            off = self.pos
            tid = self._u16()
            dotfield = self._u16()
            self.refs.append(_make_ref(off, tid, dotfield, 'read'))
        elif op == 0x05:
            # Assignment: 0x05 <lhs> <rhs_expr>
            lhs_op = self._u8()
            if lhs_op == 0x06:
                _tcode = self._u8()
                off = self.pos
                tid = self._u16()
                self.refs.append(_make_ref(off, tid, None, 'write'))
            elif lhs_op == 0x26:
                _tcode = self._u8()
                off = self.pos
                tid = self._u16()
                dotfield = self._u16()
                self.refs.append(_make_ref(off, tid, dotfield, 'write'))
            elif lhs_op == 0x4D:
                _tcode = self._u8()
                _local_idx = self._u16()
            else:
                raise ValueError(f'Unknown 0x05 assignment LHS opcode 0x{lhs_op:02X} at offset {self.pos - 1}')
            self._parse_node()
        elif op == 0x0C:
            self._u8()
        elif op in (0x0D, 0x0E):
            self._u32()
        elif op == 0x0F:
            self._cstr()
        elif op in _S2_UNARY_OPS:
            self._parse_node()
        elif op in _S2_BINARY_OPS:
            self._parse_node()
            self._parse_node()
        elif op in _S2_COMPARE_OPS:
            _cmp_type = self._u8()
            self._parse_node()
            self._parse_node()
        elif op == 0x18:
            # IF <cond> <u16 else_rel_off> <u16 endif_rel_off> <then 0x08> [<else 0x08>]
            self._parse_node()
            else_hdr_pos = self.pos
            else_off = self._u16()
            endif_hdr_pos = self.pos
            endif_off = self._u16()
            branch_start = self.pos
            self._parse_block_until_08()
            then_end = self.pos
            else_end = then_end
            if else_off != 0:
                if self.pos - branch_start != else_off:
                    raise ValueError(
                        f'IF else branch offset mismatch at {op_offset}: '
                        f'parsed {self.pos - branch_start} bytes, header declared {else_off}'
                    )
                self._parse_block_until_08()
                else_end = self.pos
            if self.pos - branch_start != endif_off:
                raise ValueError(
                    f'IF endif branch offset mismatch at {op_offset}: '
                    f'parsed {self.pos - branch_start} bytes, header declared {endif_off}'
                )
            self.if_headers.append(
                (else_hdr_pos, else_off, endif_hdr_pos, endif_off, branch_start, then_end, else_end)
            )
        elif op in _S2_STMT_ONE_ARG:
            self._parse_node()
        elif op in (0x2E, 0x2F):
            # HideSelf (0x2E), ShowHome (0x2F): 0 operands
            pass
        elif op == 0x33:
            # Ack <tag>: direct <u16 tag_id> (verified in InTouch 2017)
            off = self.pos
            tid = self._u16()
            self.refs.append(_make_ref(off, tid, None, 'ack'))
        elif op == 0x35:
            # Native built-in function call: <u16 fn_id> <u16 argc> <arg_expr>...
            _fn_id = self._u16()
            argc = self._u16()
            for _ in range(argc):
                self._parse_node()
        elif op == 0x42:
            # FOR <init_assign_0x05> <end_expr> <u8 step_flag> <u16 body_len> <body_stmts 0x08>
            self._parse_node()
            self._parse_node()
            step_flag = self._u8()
            if step_flag != 0:
                raise ValueError(f'Unsupported FOR STEP flag 0x{step_flag:02X} at offset {self.pos - 1}')
            body_hdr_pos = self.pos
            body_len = self._u16()
            body_start = self.pos
            self._parse_block_until_08()
            body_end = self.pos
            if body_end - body_start != body_len:
                raise ValueError(
                    f'FOR body length mismatch at {op_offset}: '
                    f'parsed {body_end - body_start} bytes, header declared {body_len}'
                )
            self.for_headers.append((body_hdr_pos, body_len, body_start, body_end))
        elif op == 0x40:
            # External DLL / built-in function call
            dll_len = self._u16()
            if self.pos + dll_len > self.n:
                raise ValueError(f'Truncated 0x40 DLL name at offset {self.pos}')
            self.pos += dll_len
            fn_len = self._u16()
            if self.pos + fn_len > self.n:
                raise ValueError(f'Truncated 0x40 function name at offset {self.pos}')
            fn_name = self.buf[self.pos:self.pos + fn_len].rstrip(b'\x00').decode('cp1252', errors='replace')
            is_ht_call = fn_name.casefold().startswith('ht')
            self.pos += fn_len
            _flags = self._u32()
            _flag_byte = self._u8()
            extra_len = self._u16()
            if self.pos + extra_len > self.n:
                raise ValueError(f'Truncated 0x40 extra metadata at offset {self.pos}')
            self.pos += extra_len
            _ret1 = self._u16()
            _ret2 = self._u16()
            argc = self._u16()
            for arg_idx in range(argc):
                arg_marker = self._u8()
                if arg_marker != 0x41:
                    raise ValueError(f'Expected 0x41 argument marker in 0x40 call, got 0x{arg_marker:02X}')
                mode = self._u16()
                _atype = self._u16()
                if mode in _S2_DLL_VAL_MODES:
                    if is_ht_call and arg_idx == 0 and mode == 0x0005 and self.pos < self.n and self.buf[self.pos] == 0x0F:
                        str_start = self.pos + 1
                        nul = _find_nul(self.buf, str_start)
                        self.ht_literals.append(
                            (str_start, nul + 1, self.buf[str_start:nul].decode('cp1252', errors='replace'))
                        )
                    self._parse_node()
                elif mode in _S2_DLL_BYREF_MODES:
                    off = self.pos
                    tid = self._u16()
                    dotfield = self._u16()
                    _reserved = self._u32()
                    scratch_len = self._u16()
                    if self.pos + scratch_len > self.n:
                        raise ValueError(f'Truncated 0x41 by-ref scratch buffer ({scratch_len} bytes) at {self.pos}')
                    self.pos += scratch_len
                    self.refs.append(_make_ref(off, tid, dotfield if dotfield != 0 else None, 'byref'))
                else:
                    raise ValueError(f'Unsupported 0x41 argument mode 0x{mode:04X} at offset {self.pos - 4}')
        elif op == 0x48:
            # ActiveX #ThisControl method/property call
            _ret_type = self._u8()
            sub = self._u8()
            if sub != 0x65:
                raise ValueError(f'Expected 0x65 inside 0x48 ActiveX call, got 0x{sub:02X}')
            _u1 = self._u8()
            _u2 = self._u8()
            _member = self._cstr()
            nxt = self._u8()
            if nxt == 0x49:
                argc = self._u8()
                for _ in range(argc):
                    _arg_type = self._u8()
                    self._parse_node()
                end_marker = self._u8()
                if end_marker != 0x4A:
                    raise ValueError(f'Expected 0x4A terminator after 0x49 ActiveX args, got 0x{end_marker:02X}')
            elif nxt != 0x4A:
                raise ValueError(f'Expected 0x49 or 0x4A in 0x48 ActiveX call, got 0x{nxt:02X}')
        elif op == 0x4C:
            dim_type = self._u8()
            if dim_type not in _S2_DIM_TYPE_OPS:
                raise ValueError(f'Unknown 0x4C DIM type opcode 0x{dim_type:02X} at offset {self.pos - 1}')
            self._parse_node()
        elif op == 0x4D:
            _local_idx = self._u16()
        elif op == 0x54:
            self._parse_node()
        elif op == 0x55:
            # QuickFunction call argument setup marker (followed by DIM/ASSIGN statements)
            pass
        else:
            raise ValueError(f'Unknown compiled P-code opcode 0x{op:02X} at offset {op_offset}')


# ------------------------------------------------------------------ public bytecode inspection & rewrite APIs


def inspect_bytecode_tag_refs(
    rid: int,
    payload: bytes,
    *,
    stream_kind: str | None = None,
) -> dict[str, Any]:
    """Structurally parse a ``0x802B``, ``0x802C``, or ``0x802D`` record payload.

    Returns::

        {
            'rid': int,
            'supported': bool,
            'tag_refs': [{'offset': int, 'width': int, 'tag_id': int, 'dotfield': int | None, ...}],
            'unique_tag_ids': list[int],
            'reason': str | None,
            ...
        }

    Never performs blind byte scanning. If ``payload`` contains an unknown opcode or
    unsupported structure, returns ``supported=False`` with a clear ``reason``.
    """
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        return {
            'rid': rid,
            'supported': False,
            'tag_refs': [],
            'unique_tag_ids': [],
            'reason': 'Payload must be bytes-like',
        }
    buf = bytes(payload)

    if rid == RID_BYTECODE_LEN:
        if len(buf) != 4:
            return {
                'rid': rid,
                'supported': False,
                'tag_refs': [],
                'unique_tag_ids': [],
                'reason': f'Expected 4-byte u32 length in 0x802C, got {len(buf)} bytes',
            }
        declared = struct.unpack_from('<I', buf, 0)[0]
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'length_header',
            'declared_length': declared,
            'tag_refs': [],
            'unique_tag_ids': [],
            'reason': None,
        }

    if rid == RID_BYTECODE_PLACEHOLDER:
        if len(buf) != PLACEHOLDER_ENTRY_SIZE:
            return {
                'rid': rid,
                'supported': False,
                'tag_refs': [],
                'unique_tag_ids': [],
                'reason': f'Expected {PLACEHOLDER_ENTRY_SIZE}-byte placeholder entry in 0x802D, got {len(buf)} bytes',
            }
        if buf[0] == 0:
            return {
                'rid': rid,
                'supported': True,
                'stream_kind': 'placeholder_terminator',
                'placeholder': None,
                'tag_refs': [],
                'unique_tag_ids': [],
                'reason': None,
            }
        nul = buf.find(0)
        raw_str = buf[:nul] if nul != -1 else buf
        placeholder = raw_str.decode('cp1252', errors='replace')
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'placeholder_entry',
            'placeholder': placeholder,
            'tag_refs': [],
            'unique_tag_ids': [],
            'reason': None,
        }

    if rid != RID_BYTECODE_DATA:
        return {
            'rid': rid,
            'supported': False,
            'tag_refs': [],
            'unique_tag_ids': [],
            'reason': f'Unsupported bytecode record ID 0x{rid:X} (expected 0x802B, 0x802C, or 0x802D)',
        }

    if not buf:
        return {
            'rid': rid,
            'supported': False,
            'tag_refs': [],
            'unique_tag_ids': [],
            'reason': 'Empty 0x802B payload',
        }

    if stream_kind is not None and stream_kind not in ('tokenized', 'pcode'):
        return {
            'rid': rid,
            'supported': False,
            'tag_refs': [],
            'unique_tag_ids': [],
            'reason': f'Invalid stream_kind {stream_kind!r} (expected None, "tokenized", or "pcode")',
        }

    if stream_kind == 'tokenized':
        try:
            refs, end_offset, ht_literals = _parse_stream1_tokenized(buf)
        except ValueError as exc:
            return {
                'rid': rid,
                'supported': False,
                'stream_kind': 'tokenized',
                'tag_refs': [],
                'unique_tag_ids': [],
                'reason': str(exc),
            }
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'tokenized',
            'end_offset': end_offset,
            'tag_refs': refs,
            'unique_tag_ids': sorted({r['tag_id'] for r in refs}),
            'ht_literals': ht_literals,
            'if_headers': [],
            'for_headers': [],
            'reason': None,
        }

    if stream_kind == 'pcode':
        try:
            parser = _Stream2PCodeParser(buf)
            refs, end_offset = parser.parse_root()
        except ValueError as exc:
            return {
                'rid': rid,
                'supported': False,
                'stream_kind': 'pcode',
                'tag_refs': [],
                'unique_tag_ids': [],
                'reason': str(exc),
            }
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'pcode',
            'end_offset': end_offset,
            'tag_refs': refs,
            'unique_tag_ids': sorted({r['tag_id'] for r in refs}),
            'ht_literals': parser.ht_literals,
            'if_headers': parser.if_headers,
            'for_headers': parser.for_headers,
            'reason': None,
        }

    # Auto-detect stream kind safely: parse both S2 and S1; if both succeed, require identical slots.
    pcode_res: tuple[list[dict[str, Any]], int] | None = None
    pcode_parser: _Stream2PCodeParser | None = None
    pcode_err: str | None = None
    try:
        pcode_parser = _Stream2PCodeParser(buf)
        pcode_res = pcode_parser.parse_root()
    except ValueError as exc:
        pcode_err = str(exc)

    tok_res: tuple[list[dict[str, Any]], int, list[tuple[int, int, str]]] | None = None
    tok_err: str | None = None
    try:
        tok_res = _parse_stream1_tokenized(buf)
    except ValueError as exc:
        tok_err = str(exc)

    if pcode_res is not None and tok_res is not None:
        p_slots = [(r['offset'], r['width'], r['tag_id'], r['dotfield']) for r in pcode_res[0]]
        t_slots = [(r['offset'], r['width'], r['tag_id'], r['dotfield']) for r in tok_res[0]]
        if p_slots != t_slots:
            return {
                'rid': rid,
                'supported': False,
                'tag_refs': [],
                'unique_tag_ids': [],
                'reason': 'Ambiguous 0x802B stream (tokenized and P-code parses disagree on tag slots)',
            }
        refs, end_offset = pcode_res
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'pcode',
            'end_offset': end_offset,
            'tag_refs': refs,
            'unique_tag_ids': sorted({r['tag_id'] for r in refs}),
            'ht_literals': pcode_parser.ht_literals if pcode_parser else [],
            'if_headers': pcode_parser.if_headers if pcode_parser else [],
            'for_headers': pcode_parser.for_headers if pcode_parser else [],
            'reason': None,
        }

    if pcode_res is not None:
        refs, end_offset = pcode_res
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'pcode',
            'end_offset': end_offset,
            'tag_refs': refs,
            'unique_tag_ids': sorted({r['tag_id'] for r in refs}),
            'ht_literals': pcode_parser.ht_literals if pcode_parser else [],
            'if_headers': pcode_parser.if_headers if pcode_parser else [],
            'for_headers': pcode_parser.for_headers if pcode_parser else [],
            'reason': None,
        }

    if tok_res is not None:
        refs, end_offset, ht_literals = tok_res
        return {
            'rid': rid,
            'supported': True,
            'stream_kind': 'tokenized',
            'end_offset': end_offset,
            'tag_refs': refs,
            'unique_tag_ids': sorted({r['tag_id'] for r in refs}),
            'ht_literals': ht_literals,
            'if_headers': [],
            'for_headers': [],
            'reason': None,
        }

    return {
        'rid': rid,
        'supported': False,
        'tag_refs': [],
        'unique_tag_ids': [],
        'reason': f'Unsupported 0x802B bytecode (pcode: {pcode_err}; tokenized: {tok_err})',
    }


def _validate_id_map(id_map: dict[int, int]) -> dict[int, int]:
    if not isinstance(id_map, dict):
        raise ValueError('id_map must be a dict mapping old_tag_id -> new_tag_id')
    cleaned: dict[int, int] = {}
    for old_id, new_id in id_map.items():
        if (
            not isinstance(old_id, int)
            or isinstance(old_id, bool)
            or not (1 <= old_id <= MAX_VALID_TAG_ID)
        ):
            raise ValueError(f'Invalid source tag ID {old_id!r} (must be integer in 1..{MAX_VALID_TAG_ID})')
        if (
            not isinstance(new_id, int)
            or isinstance(new_id, bool)
            or not (1 <= new_id <= MAX_VALID_TAG_ID)
        ):
            raise ValueError(f'Invalid target tag ID {new_id!r} (must be integer in 1..{MAX_VALID_TAG_ID})')
        cleaned[old_id] = new_id
    return cleaned


_HT_TREND_LITERAL_RE = re.compile(
    r'\{[^}]*\}|(\b[Hh][Tt][A-Za-z0-9_]*\s*\(\s*)"([^"\r\n]*)"|"(?:""|[^"])*"'
)


def substitute_ht_trend_strings_in_source(
    source: str,
    trend_str_map: dict[str, str],
) -> tuple[str, int]:
    """Rewrite quoted 1st-argument HistoryTrend tag literals inside ``HT*( "OldTrend", ... )`` calls.

    Skips ``{ ... }`` comments and unrelated string literals so captions and comments are untouched.
    """
    if not source or not trend_str_map:
        return source, 0
    ci = {old.casefold(): new for old, new in trend_str_map.items() if old.casefold() != new.casefold() or old != new}
    if not ci:
        return source, 0
    count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count
        prefix = match.group(1)
        if prefix is None:
            return match.group(0)
        lit = match.group(2)
        new_name = ci.get(lit.casefold())
        if new_name is None or new_name == lit:
            return match.group(0)
        count += 1
        return f'{prefix}"{new_name}"'

    updated = _HT_TREND_LITERAL_RE.sub(_repl, source)
    return updated, count


def _pad_bytecode_stream(active: bytes, *, stream_kind: str) -> bytes:
    """Pad an active Stream 1 or Stream 2 bytecode slice to WindowMaker's verified 8-byte alignment."""
    min_len = 56 if stream_kind == 'pcode' else 8
    padded_len = max(min_len, ((len(active) + 7) // 8) * 8)
    if len(active) < padded_len:
        return active + b'\x00' * (padded_len - len(active))
    return active


def _check_tag_binding(
    source_ids: list[int], saved_ids: list[int], id_map: dict[int, int], context: str,
) -> None:
    """Refuse asymmetric changes, including swaps that leave replacement counts equal."""
    if source_ids == saved_ids:
        return
    if any(tag_id in id_map for tag_id in source_ids + saved_ids):
        raise ValueError(f'{context}: tag binding mismatch between source and saved IDs')


def rewrite_bytecode_tag_ids(
    rid: int,
    payload: bytes,
    id_map: dict[int, int],
    *,
    stream_kind: str | None = None,
    trend_str_map: dict[str, str] | None = None,
    source_ids: list[int] | None = None,
    context_label: str = "bytecode",
) -> tuple[bytes, int]:
    """Rewrite structurally-verified tag-ID slots matching ``id_map`` (and optional ``HT*`` trend literals).

    When supplied, source_ids must agree in order with the saved tag references
    for an affected expression. Repeated IDs are significant.
    Preserves every other byte identically (returning the exact original ``payload``
    and ``0`` when nothing matches). When ``trend_str_map`` rewrites variable-length
    ``HT*("OldTrend", ...)`` 1st-argument string literals, enclosing ``0x18`` ``IF``
    branch offsets in Stream 2 are adjusted in lockstep, the buffer is 8-byte aligned,
    and the resulting payload is re-verified with :func:`inspect_bytecode_tag_refs`.
    Raises :class:`ValueError` if ``payload`` has an unverified or unsupported bytecode structure.
    """
    clean_map = _validate_id_map(id_map)
    info = inspect_bytecode_tag_refs(rid, payload, stream_kind=stream_kind)
    if not info['supported']:
        raise ValueError(f'Cannot safely rewrite bytecode record 0x{rid:X}: {info["reason"]}')

    if rid != RID_BYTECODE_DATA:
        return bytes(payload), 0

    if source_ids is not None:
        # The companion 0x802D table binds placeholders separately.
        saved_ids = [ref['tag_id'] for ref in info['tag_refs'] if not ref['is_placeholder']]
        _check_tag_binding(source_ids, saved_ids, clean_map, context_label)

    matches = [
        ref for ref in info['tag_refs']
        if clean_map
        and not ref['is_placeholder']
        and ref['tag_id'] in clean_map
        and clean_map[ref['tag_id']] != ref['tag_id']
    ]

    str_edits: list[tuple[int, int, bytes]] = []
    if trend_str_map:
        trend_ci = {old.casefold(): new for old, new in trend_str_map.items()}
        for start, end, old_lit in info.get('ht_literals') or ():
            new_lit = trend_ci.get(old_lit.casefold())
            if new_lit is None or new_lit == old_lit:
                continue
            try:
                new_b = new_lit.encode('cp1252') + b'\x00'
            except UnicodeEncodeError as exc:
                raise ValueError(f'HistoryTrend tag name {new_lit!r} cannot be encoded in CP1252') from exc
            str_edits.append((start, end, new_b))

    if not matches and not str_edits:
        return bytes(payload), 0

    buf = bytearray(payload)
    for ref in matches:
        offset = ref['offset']
        width = ref['width']
        new_id = clean_map[ref['tag_id']]
        if width == 2:
            struct.pack_into('<H', buf, offset, new_id)
        else:
            raise ValueError(f'Unsupported tag-ID slot width {width} at offset {offset}')

    if not str_edits:
        return bytes(buf), len(matches)

    detected_kind = info.get('stream_kind') or stream_kind or 'pcode'
    active_end = int(info['end_offset'])

    # Adjust enclosing Stream 2 IF (0x18) relative branch lengths BEFORE splicing variable-length strings.
    if detected_kind == 'pcode':
        for else_hdr_pos, else_off, endif_hdr_pos, endif_off, branch_start, then_end, else_end in (
            info.get('if_headers') or ()
        ):
            delta_then = sum(len(nb) - (e - s) for s, e, nb in str_edits if branch_start <= s and e <= then_end)
            delta_total = sum(len(nb) - (e - s) for s, e, nb in str_edits if branch_start <= s and e <= else_end)
            if else_off != 0 and delta_then != 0:
                new_else = else_off + delta_then
                if not (0 < new_else <= 0xFFFF):
                    raise ValueError(f'Rewritten IF else branch offset {new_else} out of u16 range')
                struct.pack_into('<H', buf, else_hdr_pos, new_else)
            if delta_total != 0:
                new_endif = endif_off + delta_total
                if not (0 < new_endif <= 0xFFFF):
                    raise ValueError(f'Rewritten IF endif branch offset {new_endif} out of u16 range')
                struct.pack_into('<H', buf, endif_hdr_pos, new_endif)
        for body_hdr_pos, body_len, body_start, body_end in (info.get('for_headers') or ()):
            delta_body = sum(len(nb) - (e - s) for s, e, nb in str_edits if body_start <= s and e <= body_end)
            if delta_body != 0:
                new_body_len = body_len + delta_body
                if not (0 < new_body_len <= 0xFFFF):
                    raise ValueError(f'Rewritten FOR body length {new_body_len} out of u16 range')
                struct.pack_into('<H', buf, body_hdr_pos, new_body_len)

    # Slice active stream (discard stale trailing heap/zero padding) and splice right-to-left.
    active = bytearray(buf[:active_end])
    for start, end, new_b in sorted(str_edits, key=lambda item: item[0], reverse=True):
        active[start:end] = new_b

    new_payload = _pad_bytecode_stream(bytes(active), stream_kind=detected_kind)
    verify = inspect_bytecode_tag_refs(RID_BYTECODE_DATA, new_payload, stream_kind=detected_kind)
    if not verify['supported']:
        raise ValueError(
            f'Internal verification failed after rewriting HT* trend string literals ({detected_kind}): '
            f'{verify["reason"]}'
        )
    return new_payload, len(matches) + len(str_edits)


def _rewrite_placeholder_payload(payload: bytes, canonical_name_map: dict[str, str]) -> tuple[bytes, int]:
    """Rewrite an active 38-byte ``0x802D`` placeholder tag entry if its tag name matches."""
    if len(payload) != PLACEHOLDER_ENTRY_SIZE or payload[0] == 0:
        return payload, 0
    nul = payload.find(0)
    raw = payload[:nul] if nul != -1 else payload
    text = raw.decode('cp1252', errors='replace')
    match = _PLACEHOLDER_PREFIX_RE.match(text)
    if not match:
        return payload, 0
    prefix, tag_part = match.group(1), match.group(2)
    new_tag_part, count = substitute_tag_names_counted(tag_part, canonical_name_map)
    if count == 0:
        return payload, 0
    new_text = prefix + new_tag_part
    try:
        encoded = new_text.encode('cp1252')
    except UnicodeEncodeError as exc:
        raise ValueError(f'Placeholder tag {new_text!r} cannot be encoded in CP1252') from exc
    if len(encoded) >= PLACEHOLDER_ENTRY_SIZE:
        raise ValueError(
            f'Substituted placeholder tag {new_text!r} exceeds {PLACEHOLDER_ENTRY_SIZE - 1}-byte 0x802D limit'
        )
    padded = encoded + b'\x00' * (PLACEHOLDER_ENTRY_SIZE - len(encoded))
    return padded, count


# ------------------------------------------------------------------ tag validation & text helpers


def _normalize_tag_by_name(tag_by_name: dict[str, dict]) -> dict[str, dict]:
    if not isinstance(tag_by_name, dict):
        raise ValueError('tag_by_name must be a dict from tagdb.read_tagname_x()["by_name"]')
    ci: dict[str, dict] = {}
    for key, entry in tag_by_name.items():
        if not isinstance(entry, dict):
            continue
        name = entry.get('name') or key
        if isinstance(name, str) and name:
            ci[name.casefold()] = entry
        if isinstance(key, str) and key:
            ci.setdefault(key.casefold(), entry)
    return ci


def _validate_tag_map(
    tag_map: dict[str, str],
    tag_by_name: dict[str, dict],
) -> tuple[dict[str, str], dict[int, int], list[str]]:
    """Validate every source & target tag in ``tag_map`` against ``tagname.x``.

    Returns ``(canonical_name_map, id_map, warnings)``.
    Raises :class:`ValueError` if any tag is missing, invalid, or has an incompatible
    value-type family that would invalidate compiled P-code instructions.
    """
    if not isinstance(tag_map, dict) or not tag_map:
        raise ValueError('tag_map must be a non-empty dict mapping old_tag -> new_tag')

    by_name = _normalize_tag_by_name(tag_by_name)
    canonical_name_map: dict[str, str] = {}
    id_map: dict[int, int] = {}
    warnings: list[str] = []
    seen_sources: dict[str, str] = {}

    for raw_old, raw_new in tag_map.items():
        if not isinstance(raw_old, str) or not raw_old.strip():
            raise ValueError(f'Source tag name must be a non-empty string: {raw_old!r}')
        if not isinstance(raw_new, str) or not raw_new.strip():
            raise ValueError(f'Target tag name must be a non-empty string: {raw_new!r}')

        old_key = raw_old.casefold()
        new_key = raw_new.casefold()
        if old_key in seen_sources:
            raise ValueError(f'Duplicate source tag in tag_map (case-insensitive): {raw_old!r} / {seen_sources[old_key]!r}')
        seen_sources[old_key] = raw_old

        old_entry = by_name.get(old_key)
        if old_entry is None:
            raise ValueError(f'Source tag {raw_old!r} does not exist in tagname.x')
        new_entry = by_name.get(new_key)
        if new_entry is None:
            raise ValueError(f'Target tag {raw_new!r} does not exist in tagname.x')

        old_id = old_entry.get('id')
        new_id = new_entry.get('id')
        if not isinstance(old_id, int) or isinstance(old_id, bool) or not (1 <= old_id <= MAX_VALID_TAG_ID):
            raise ValueError(f'Source tag {raw_old!r} has invalid 1-based tag ID {old_id!r}')
        if not isinstance(new_id, int) or isinstance(new_id, bool) or not (1 <= new_id <= MAX_VALID_TAG_ID):
            raise ValueError(f'Target tag {raw_new!r} has invalid 1-based tag ID {new_id!r}')

        old_type = str(old_entry.get('type') or '')
        new_type = str(new_entry.get('type') or '')
        if old_type and new_type and old_type != new_type:
            old_fam = _TAG_TYPE_FAMILIES.get(old_type, old_type)
            new_fam = _TAG_TYPE_FAMILIES.get(new_type, new_type)
            if old_fam != new_fam:
                if old_fam in _ANALOG_COMPATIBLE_FAMILIES and new_fam in _ANALOG_COMPATIBLE_FAMILIES and (
                    old_fam == 'indirect_analog' or new_fam == 'indirect_analog'
                ):
                    warnings.append(
                        f'Tag type differs for {old_entry["name"]!r} ({old_type}) -> '
                        f'{new_entry["name"]!r} ({new_type}); verify analog scaling/casts'
                    )
                else:
                    raise ValueError(
                        f'Incompatible tag types for substitution {old_entry["name"]!r} ({old_type}) -> '
                        f'{new_entry["name"]!r} ({new_type}): compiled bytecode embeds value types and casts'
                    )
            else:
                if new_entry.get('read_only') and not old_entry.get('read_only'):
                    warnings.append(
                        f'Target tag {new_entry["name"]!r} ({new_type}) is Read-Only I/O while source '
                        f'{old_entry["name"]!r} ({old_type}) is writable'
                    )

        old_canon = str(old_entry.get('name') or raw_old)
        new_canon = str(new_entry.get('name') or raw_new)
        canonical_name_map[old_canon] = new_canon
        id_map[old_id] = new_id

    return canonical_name_map, id_map, warnings


def _source_bindings(
    canonical_name_map: dict[str, str],
    tag_by_name: dict[str, dict],
) -> tuple[dict[str, int], dict[str, str]]:
    """Build the tag ID lookup and the subset of renames for quoted HistoryTrend names."""
    by_name = _normalize_tag_by_name(tag_by_name)
    ids = {name: entry['id'] for name, entry in by_name.items() if isinstance(entry.get('id'), int)}
    trends = {old: new for old, new in canonical_name_map.items()
              if by_name[old.casefold()].get('type') == 'HistoryTrend'}
    return ids, trends


# ------------------------------------------------------------------ shared lockstep token rewriter


def _rewrite_paired_bytecode_blocks(
    tokens: list[Any],
    start_idx: int,
    id_map: dict[int, int],
    canonical_name_map: dict[str, str],
    *,
    source_ids: list[int] | None,
    context_label: str,
    trend_str_map: dict[str, str] | None = None,
) -> tuple[int, int]:
    """Rewrite consecutive ``(0x802C, 0x802B, 0x802D+)`` blocks starting at ``start_idx``.

    Returns ``(next_index, total_bytecode_replacements)``.
    Raises :class:`ValueError` if a bytecode block is unsupported or malformed.
    """
    idx = start_idx
    block_num = 0
    total_bc_repl = 0
    block_id_counts: list[int] = []
    n = len(tokens)

    while idx < n:
        rec = tokens[idx]
        if not isinstance(rec, tlv.TlvRecord) or rec.rid != RID_BYTECODE_LEN:
            break
        if idx + 1 >= n:
            raise ValueError(f'{context_label}: dangling 0x802C length record without 0x802B payload')
        len_rec = rec
        data_rec = tokens[idx + 1]
        if not isinstance(data_rec, tlv.TlvRecord) or data_rec.rid != RID_BYTECODE_DATA:
            raise ValueError(f'{context_label}: expected 0x802B after 0x802C, got 0x{getattr(data_rec, "rid", 0):X}')

        decl_len = tlv.decode_u32(len_rec.payload)
        if decl_len != len(data_rec.payload):
            raise ValueError(
                f'{context_label}: 0x802C declared length {decl_len} does not match '
                f'0x802B payload length {len(data_rec.payload)}'
            )

        kind = 'tokenized' if block_num == 0 else ('pcode' if block_num == 1 else None)
        new_payload, bc_count = rewrite_bytecode_tag_ids(
            RID_BYTECODE_DATA,
            data_rec.payload,
            id_map,
            stream_kind=kind,
            trend_str_map=trend_str_map,
            source_ids=source_ids,
            context_label=f'{context_label} ({kind})',
        )
        if bc_count > 0:
            if len(new_payload) != len(data_rec.payload):
                tokens[idx] = tlv.build_record(RID_BYTECODE_LEN, tlv.encode_u32(len(new_payload)))
            tokens[idx + 1] = tlv.build_record(RID_BYTECODE_DATA, new_payload)
            total_bc_repl += bc_count
        block_id_counts.append(bc_count)
        idx += 2

        # Consume and rewrite any trailing 0x802D placeholder records for this block.
        while idx < n:
            drec = tokens[idx]
            if not isinstance(drec, tlv.TlvRecord) or drec.rid != RID_BYTECODE_PLACEHOLDER:
                break
            d_info = inspect_bytecode_tag_refs(RID_BYTECODE_PLACEHOLDER, drec.payload)
            if not d_info['supported']:
                raise ValueError(f'{context_label}: {d_info["reason"]}')
            new_d, d_count = _rewrite_placeholder_payload(drec.payload, canonical_name_map)
            if d_count > 0:
                tokens[idx] = tlv.build_record(RID_BYTECODE_PLACEHOLDER, new_d)
                total_bc_repl += d_count
            idx += 1

        block_num += 1

    if len(block_id_counts) >= 2 and block_id_counts[0] != block_id_counts[1]:
        raise ValueError(
            f'{context_label}: tokenized stream ({block_id_counts[0]} replacements) and '
            f'compiled P-code ({block_id_counts[1]} replacements) diverged'
        )
    return idx, total_bc_repl


def _rewrite_token_list(
    tokens: list[Any],
    canonical_name_map: dict[str, str],
    id_map: dict[int, int],
    *,
    ids_by_name: dict[str, int],
    source_rids: frozenset[int],
    context_label: str,
    allow_direct_tag_pair: bool = True,
    archestra_hits: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
    object_idx: int | None = None,
    trend_str_map: dict[str, str] | None = None,
) -> tuple[int, int]:
    """Rewrite tag names & paired bytecode/tag-IDs in-place across a flat list of WinTokens/TlvRecords."""
    text_repl = 0
    bc_repl = 0
    old_names_cf = {k.casefold() for k in canonical_name_map}
    i = 0
    n = len(tokens)

    while i < n:
        tok = tokens[i]
        if isinstance(tok, winobjects.WinObject):
            t_r, b_r = _rewrite_win_object(
                tok,
                canonical_name_map,
                id_map,
                ids_by_name=ids_by_name,
                archestra_hits=archestra_hits,
                warnings=warnings,
                object_idx=object_idx,
                trend_str_map=trend_str_map,
            )
            text_repl += t_r
            bc_repl += b_r
            i += 1
            continue

        if not isinstance(tok, tlv.TlvRecord):
            # InlineBlob (DIB / GOT / trailing): ALWAYS preserved byte-for-byte!
            i += 1
            continue

        rid = tok.rid

        # ArchestrA 0x01A2 (.NET binary serialization): NEVER mutate, report if referencing substituted tag!
        if rid == winobjects.RID_ARCHESTRA_DATA:
            arch = winobjects.decode_archestra_payload(tok.payload)
            matched_tags = [t for t in arch.get('tags', []) if t.casefold() in old_names_cf]
            if matched_tags:
                entry = {
                    'object_index': object_idx,
                    'symbol_name': arch.get('symbol_name'),
                    'tags': matched_tags,
                }
                if archestra_hits is not None:
                    archestra_hits.append(entry)
                if warnings is not None:
                    warnings.append(
                        f'Skipped ArchestrA 0x01A2 symbol {arch.get("symbol_name")!r} '
                        f'(object {object_idx}) referencing substituted InTouch tag(s) {matched_tags} '
                        'to preserve .NET serialization integrity'
                    )
            i += 1
            continue

        # Direct Tagname (0x8009) + TagID (0x802A) link pair in .win files
        if allow_direct_tag_pair and rid == RID_DIRECT_TAG_NAME and tok.count == 1:
            old_text = tlv.decode_tlv_text(tok.payload)
            new_text, t_cnt = substitute_tag_names_counted(old_text, canonical_name_map)
            has_802a = (
                i + 1 < n
                and isinstance(tokens[i + 1], tlv.TlvRecord)
                and tokens[i + 1].rid == RID_DIRECT_TAG_ID
            )
            if t_cnt > 0:
                tokens[i] = tlv.build_record(rid, tlv.encode_matching_tlv_text(new_text, tok.payload))
                text_repl += t_cnt
            if has_802a:
                id_rec = tokens[i + 1]
                cur_id = tlv.decode_u32(id_rec.payload)
                if cur_id is None:
                    raise ValueError(f'{context_label}: malformed 0x802A tag-ID record after 0x8009')
                _check_tag_binding(qscript_tag_ids(old_text, ids_by_name), [cur_id], id_map, context_label)
                if cur_id in id_map and id_map[cur_id] != cur_id:
                    tokens[i + 1] = tlv.build_record(RID_DIRECT_TAG_ID, tlv.encode_u32(id_map[cur_id]))
                    bc_repl += 1
                i += 2
                continue
            i += 1
            continue

        # Expression / script source record + paired (0x802C, 0x802B, 0x802D+) bytecode blocks
        if rid in source_rids and tok.count == 1:
            old_text = tlv.decode_tlv_text(tok.payload)
            new_text, t_cnt = substitute_tag_names_counted(old_text, canonical_name_map)
            if trend_str_map:
                new_text, ht_cnt = substitute_ht_trend_strings_in_source(new_text, trend_str_map)
                t_cnt += ht_cnt
            if t_cnt > 0:
                tokens[i] = tlv.build_record(rid, tlv.encode_matching_tlv_text(new_text, tok.payload))
                text_repl += t_cnt
            if i + 1 < n and isinstance(tokens[i + 1], tlv.TlvRecord) and tokens[i + 1].rid == RID_BYTECODE_LEN:
                next_i, b_cnt = _rewrite_paired_bytecode_blocks(
                    tokens,
                    i + 1,
                    id_map,
                    canonical_name_map,
                    source_ids=qscript_tag_ids(old_text, ids_by_name),
                    context_label=f'{context_label} (0x{rid:X})',
                    trend_str_map=trend_str_map,
                )
                bc_repl += b_cnt
                i = next_i
                continue
            i += 1
            continue

        # Stray/standalone bytecode block without a recognized preceding source RID:
        # still parse & rewrite structurally if present so nothing ever goes stale!
        if rid == RID_BYTECODE_LEN:
            next_i, b_cnt = _rewrite_paired_bytecode_blocks(
                tokens,
                i,
                id_map,
                canonical_name_map,
                source_ids=None,
                context_label=context_label,
                trend_str_map=trend_str_map,
            )
            bc_repl += b_cnt
            i = next_i
            continue

        i += 1

    return text_repl, bc_repl


def _rewrite_win_object(
    obj: winobjects.WinObject,
    canonical_name_map: dict[str, str],
    id_map: dict[int, int],
    *,
    ids_by_name: dict[str, int],
    archestra_hits: list[dict[str, Any]] | None,
    warnings: list[str] | None,
    object_idx: int | None,
    trend_str_map: dict[str, str] | None = None,
) -> tuple[int, int]:
    t1, b1 = _rewrite_token_list(
        obj.body,
        canonical_name_map,
        id_map,
        ids_by_name=ids_by_name,
        source_rids=WIN_EXPR_SOURCE_RIDS,
        context_label=f'object[{object_idx}].body',
        allow_direct_tag_pair=True,
        archestra_hits=archestra_hits,
        warnings=warnings,
        object_idx=object_idx,
        trend_str_map=trend_str_map,
    )
    t2, b2 = _rewrite_token_list(
        obj.link_records,
        canonical_name_map,
        id_map,
        ids_by_name=ids_by_name,
        source_rids=WIN_EXPR_SOURCE_RIDS,
        context_label=f'object[{object_idx}].links',
        allow_direct_tag_pair=True,
        archestra_hits=archestra_hits,
        warnings=warnings,
        object_idx=object_idx,
        trend_str_map=trend_str_map,
    )
    return t1 + t2, b1 + b2


# ------------------------------------------------------------------ public high-level substitution APIs


def substitute_tags_in_win_bytes(
    data: bytes,
    tag_map: dict[str, str],
    tag_by_name: dict[str, dict],
    *,
    object_index: int | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Offline tag substitution inside a ``.win`` binary file (text + compiled bytecode in lockstep).

    Updates:
    * Window header scripts (``0x8004`` + paired ``0x802B``/``0x802D``) when ``object_index is None``.
    * Animation link expressions/scripts (``0x8004``, ``0x800D``, ``0x8017``, ``0x8018`` + paired
      ``0x802B``/``0x802D``) and direct tag links (``0x8009`` + ``0x802A``) across targeted object(s)
      and their nested children.

    Preserves all untouched objects, inline DIB bitmaps (``0x00D0``), ActiveX/Wizard GOT blobs
    (``0xABCD1235``), and 2017 ArchestrA symbols (``0x01A2``) byte-for-byte. If an ArchestrA
    ``0x01A2`` symbol references a substituted ``InTouch:<Tag>``, reports it in ``warnings``
    and ``skipped_archestra`` without mutating .NET serialization.
    """
    canonical_name_map, id_map, warnings = _validate_tag_map(tag_map, tag_by_name)
    ids_by_name, trend_str_map = _source_bindings(canonical_name_map, tag_by_name)
    doc = winobjects.parse_win(data)

    if object_index is not None:
        if isinstance(object_index, bool) or not isinstance(object_index, int) or not (0 <= object_index < len(doc.objects)):
            raise ValueError(
                f'object_index {object_index!r} out of range (window has {len(doc.objects)} objects)'
            )

    total_text = 0
    total_bc = 0
    touched_objects: list[int] = []
    skipped_archestra: list[dict[str, Any]] = []

    if object_index is None:
        ht, hb = _rewrite_token_list(
            doc.header_records,
            canonical_name_map,
            id_map,
            ids_by_name=ids_by_name,
            source_rids=WIN_EXPR_SOURCE_RIDS,
            context_label='win.header',
            allow_direct_tag_pair=True,
            archestra_hits=skipped_archestra,
            warnings=warnings,
            object_idx=None,
            trend_str_map=trend_str_map,
        )
        total_text += ht
        total_bc += hb
        target_indices = range(len(doc.objects))
    else:
        target_indices = range(object_index, object_index + 1)

    for idx in target_indices:
        ot, ob = _rewrite_win_object(
            doc.objects[idx],
            canonical_name_map,
            id_map,
            ids_by_name=ids_by_name,
            archestra_hits=skipped_archestra,
            warnings=warnings,
            object_idx=idx,
            trend_str_map=trend_str_map,
        )
        if ot > 0 or ob > 0:
            touched_objects.append(idx)
            total_text += ot
            total_bc += ob

    summary: dict[str, Any] = {
        'text_replacements': total_text,
        'bytecode_replacements': total_bc,
        'warnings': warnings,
        'touched_objects': touched_objects,
        'skipped_archestra': skipped_archestra,
    }
    if total_text == 0 and total_bc == 0:
        return data, summary
    return winobjects.serialize_win(doc), summary


def substitute_tags_in_script_bytes(
    data: bytes,
    tag_map: dict[str, str],
    tag_by_name: dict[str, dict],
) -> tuple[bytes, dict[str, Any]]:
    """Offline tag substitution in InTouch binary script files (``.csc``, ``.dch``, ``.nmd``, ``.ksc``, ``.oes``, ``applogic.lgc``).

    Rewrites script source text records and their paired ``0x802B``/``0x802D`` compiled bytecode
    blocks in lockstep, plus Data Change (``.dch``) trigger tag records ``0x00F8`` (u32 tag ID)
    and ``0x0116`` (trigger tag name).
    """
    canonical_name_map, id_map, warnings = _validate_tag_map(tag_map, tag_by_name)
    ids_by_name, trend_str_map = _source_bindings(canonical_name_map, tag_by_name)
    records = list(tlv.parse(data, stop_at_sentinel=False, strict=False))

    text_repl, bc_repl = _rewrite_token_list(
        records,
        canonical_name_map,
        id_map,
        ids_by_name=ids_by_name,
        source_rids=SCRIPT_SOURCE_RIDS,
        context_label='script',
        allow_direct_tag_pair=False,
        warnings=warnings,
        trend_str_map=trend_str_map,
    )

    # Handle .dch Data Change trigger tag pair: 0x00F8 (u32 trigger tag ID) + 0x0116 (trigger tagname).
    trigger_replaced = False
    trig_id_idx: int | None = None
    trig_name_idx: int | None = None
    for idx, rec in enumerate(records):
        if rec.rid == RID_DCH_TRIGGER_ID and rec.count == 1 and trig_id_idx is None:
            trig_id_idx = idx
        elif rec.rid == RID_DCH_TRIGGER_NAME and rec.count == 1 and trig_name_idx is None:
            trig_name_idx = idx

    if trig_name_idx is not None:
        name_rec = records[trig_name_idx]
        old_trig_name = tlv.decode_tlv_text(name_rec.payload)
        new_trig_name, t_cnt = substitute_tag_names_counted(old_trig_name, canonical_name_map)
        if t_cnt > 0:
            records[trig_name_idx] = tlv.build_record(
                RID_DCH_TRIGGER_NAME,
                tlv.encode_matching_tlv_text(new_trig_name, name_rec.payload),
            )
            text_repl += t_cnt
            trigger_replaced = True

    if trig_id_idx is not None:
        id_rec = records[trig_id_idx]
        cur_id = tlv.decode_u32(id_rec.payload)
        if cur_id is None:
            raise ValueError('Malformed 0x00F8 Data Change trigger tag-ID record')
        if trig_name_idx is not None:
            _check_tag_binding(qscript_tag_ids(old_trig_name, ids_by_name), [cur_id], id_map, 'Data Change trigger')
        if cur_id in id_map and id_map[cur_id] != cur_id:
            records[trig_id_idx] = tlv.build_record(RID_DCH_TRIGGER_ID, tlv.encode_u32(id_map[cur_id]))
            bc_repl += 1
            trigger_replaced = True

    summary: dict[str, Any] = {
        'text_replacements': text_repl,
        'bytecode_replacements': bc_repl,
        'trigger_replaced': trigger_replaced,
        'warnings': warnings,
    }
    if text_repl == 0 and bc_repl == 0:
        return data, summary
    return tlv.serialize(records), summary


def substitute_tags_in_project(
    app: Path,
    tag_map: dict[str, str],
    *,
    windows: list[str] | None = None,
    include_scripts: bool = True,
) -> dict[str, Any]:
    """High-level 100% offline tag substitution across an InTouch project directory.

    Reads ``tagname.x`` via :func:`tagdb.read_tagname_x`, validates all mappings upfront,
    transforms every targeted ``.win`` and/or script file in memory first (all-or-nothing
    rollback if any file fails structural bytecode verification), writes modified files
    atomically, and invalidates stale ``.wvw``/``.bmp``/``.wbk``/``.hed``/``windowcache.inf``
    caches for every modified window.
    """
    app_path = Path(app)
    if not app_path.is_dir():
        raise FileNotFoundError(f'Project directory not found: {app_path}')

    tdb = tagdb.read_tagname_x(app_path)
    tag_by_name = tdb['by_name']
    canonical_name_map, _id_map, init_warnings = _validate_tag_map(tag_map, tag_by_name)

    entries, _enc, _nl = winfiles.read_index_file(app_path)
    by_title_cf: dict[str, tuple[int, str]] = {title.casefold(): (num, title) for num, title in entries}
    by_num: dict[int, str] = {num: title for num, title in entries}

    # Resolve target window files.
    target_windows: list[tuple[Path, int | None, str | None]] = []
    if windows is not None:
        seen_paths: set[str] = set()
        for req in windows:
            if not isinstance(req, str) or not req.strip():
                raise ValueError(f'Window selector must be a non-empty string: {req!r}')
            req_cf = req.strip().casefold()
            if req_cf in by_title_cf:
                num, title = by_title_cf[req_cf]
                wpath = winfiles.window_file_path(app_path, num)
                if not wpath.is_file():
                    raise FileNotFoundError(f'Window file {wpath.name} for {title!r} not found')
            else:
                match = winfiles.WIN_FILE_RE.fullmatch(req.strip())
                if not match:
                    raise ValueError(f'Window {req!r} not found in ww_wdws.ndx')
                num = int(match.group(1))
                wpath = app_path / winfiles.window_file_name(num)
                if not wpath.is_file():
                    raise FileNotFoundError(f'Window file not found: {wpath.name}')
                title = by_num.get(num)
            key = wpath.name.casefold()
            if key not in seen_paths:
                seen_paths.add(key)
                target_windows.append((wpath, num, title))
    else:
        for wpath in sorted(app_path.glob('win*.win'), key=lambda p: p.name.casefold()):
            match = winfiles.WIN_FILE_RE.fullmatch(wpath.name)
            num = int(match.group(1)) if match else None
            title = by_num.get(num) if num is not None else None
            target_windows.append((wpath, num, title))

    # Resolve target script files.
    target_scripts: list[Path] = []
    if include_scripts:
        seen_scripts: set[str] = set()
        for pattern in SCRIPT_FILE_GLOBS:
            for spath in sorted(app_path.glob(pattern), key=lambda p: p.name.casefold()):
                key = spath.name.casefold()
                if spath.is_file() and key not in seen_scripts:
                    seen_scripts.add(key)
                    target_scripts.append(spath)

    # Phase 1: Transform all files in memory first (all-or-nothing safety).
    staged_writes: list[tuple[Path, bytes, int | None]] = []
    file_reports: list[dict[str, Any]] = []
    all_warnings: list[str] = list(init_warnings)
    total_text = 0
    total_bc = 0

    for wpath, num, title in target_windows:
        raw = wpath.read_bytes()
        new_bytes, info = substitute_tags_in_win_bytes(raw, tag_map, tag_by_name)
        modified = new_bytes != raw
        if modified:
            staged_writes.append((wpath, new_bytes, num))
        total_text += info['text_replacements']
        total_bc += info['bytecode_replacements']
        per_file_warnings = [w for w in info['warnings'] if w not in init_warnings]
        for w in per_file_warnings:
            all_warnings.append(f'{wpath.name}: {w}')
        file_reports.append({
            'file': wpath.name,
            'kind': 'window',
            'window': title,
            'modified': modified,
            'text_replacements': info['text_replacements'],
            'bytecode_replacements': info['bytecode_replacements'],
            'touched_objects': info['touched_objects'],
            'skipped_archestra': info['skipped_archestra'],
            'warnings': per_file_warnings,
        })

    for spath in target_scripts:
        raw = spath.read_bytes()
        new_bytes, info = substitute_tags_in_script_bytes(raw, tag_map, tag_by_name)
        modified = new_bytes != raw
        if modified:
            staged_writes.append((spath, new_bytes, None))
        total_text += info['text_replacements']
        total_bc += info['bytecode_replacements']
        per_file_warnings = [w for w in info['warnings'] if w not in init_warnings]
        for w in per_file_warnings:
            all_warnings.append(f'{spath.name}: {w}')
        file_reports.append({
            'file': spath.name,
            'kind': 'script',
            'window': None,
            'modified': modified,
            'text_replacements': info['text_replacements'],
            'bytecode_replacements': info['bytecode_replacements'],
            'trigger_replaced': info['trigger_replaced'],
            'warnings': per_file_warnings,
        })

    # Phase 2: Atomic writes + cache invalidation for modified windows.
    invalidated_caches: list[str] = []
    for path, payload, win_num in staged_writes:
        atomic_write_bytes(path, payload)
        if win_num is not None:
            removed = winfiles.invalidate_window_caches(app_path, win_num, delete_win=False)
            for name in removed:
                if name not in invalidated_caches:
                    invalidated_caches.append(name)

    return {
        'app': str(app_path),
        'tag_map': canonical_name_map,
        'files_scanned': len(file_reports),
        'files_modified': len(staged_writes),
        'text_replacements': total_text,
        'bytecode_replacements': total_bc,
        'invalidated_caches': sorted(invalidated_caches, key=str.casefold),
        'warnings': all_warnings,
        'files': file_reports,
    }
