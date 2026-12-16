"""Clean-room InTouch QuickScript expression & statement bytecode compiler.

Supports InTouch 2012 (10.5 / 10.6, format 2020) and InTouch 2017 (17.x, format 2160)
completely offline with zero WindowMaker, DBDump, DBLoad, or UAC invocations.

Every Stream 1 (tokenized infix source) opcode, Stream 2 (compiled prefix P-code)
opcode, type code, coercion cast, comparison type byte, dotfield ID, IF jump offset,
and external DLL function descriptor emitted by this module has been empirically
verified against real InTouch 2012 R2 and InTouch 2017 binary ``.win`` and script
files (``.csc``, ``.dch``, ``.nmd``, ``.ksc``, ``.oes``, ``applogic.lgc``).

Safety invariant:
    NEVER emit guessed or unverified opcodes, dotfield IDs, or function signatures.
    Any unknown tag, unverified dotfield, unverified built-in function, unsupported
    coercion, or unsupported statement construct raises
    :class:`UnsupportedQuickScriptError`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
from typing import Any, Literal

from . import bytecode, common, tlv

# ------------------------------------------------------------------ exceptions & constants


class UnsupportedQuickScriptError(ValueError):
    """Raised when QuickScript source uses an unknown tag or unverified/unsupported construct."""


# Canonical InTouch P-code value type codes (empirically verified in LHS, CMP, and 0x40 calls).
TYPE_VOID = 0
TYPE_DISC = 1
TYPE_INT = 2
TYPE_REAL = 3
TYPE_MSG = 4

# Local DIM variable type opcodes (S1 & S2).
DIM_TYPE_OP: dict[str, tuple[int, int]] = {
    'discrete': (0x4F, TYPE_DISC),
    'integer': (0x50, TYPE_INT),
    'real': (0x51, TYPE_REAL),
    'message': (0x52, TYPE_MSG),
}

_LOCAL_TYPE_OP_BY_VALTYPE: dict[int, int] = {
    TYPE_DISC: 0x4F,
    TYPE_INT: 0x50,
    TYPE_REAL: 0x51,
    TYPE_MSG: 0x52,
}

# Tag database type -> canonical InTouch P-code value type.
TAG_VALUE_TYPES: dict[str, int] = {
    'MemoryDisc': TYPE_DISC,
    'IODisc': TYPE_DISC,
    'IndirectDisc': TYPE_DISC,
    'MemoryInt': TYPE_INT,
    'IOInt': TYPE_INT,
    'MemoryReal': TYPE_REAL,
    'IOReal': TYPE_REAL,
    'IndirectAnalog': TYPE_REAL,
    'MemoryMsg': TYPE_MSG,
    'IOMsg': TYPE_MSG,
    'IndirectMsg': TYPE_MSG,
}

_EXPECTED_TYPE_MAP: dict[str, int] = {
    'discrete': TYPE_DISC,
    'integer': TYPE_INT,
    'real': TYPE_REAL,
    'message': TYPE_MSG,
}

# Empirically verified implicit unary type-coercion opcodes in Stream 2:
#   0x11: INT  -> DISC (verified ONLY in assignments: DemoFlag = ErrorCode; Ready = Logoff();
#         real InTouch 17.3 rejects Integer/Real/Message in IF/NOT/AND/OR/discrete link contexts)
#   0x12: INT  -> REAL (verified: analog display / percent fill / location / max value)
#   0x13: REAL -> INT  (verified in InTouch 17.3)
#   0x15: DISC -> REAL (verified: analog min value '0')
#   0x16: DISC -> INT  (verified: disc == 1, int = 0/1, int <> 0, dll int args)
# Note: 0x14 (REAL -> DISC) remains intentionally excluded until observed in a real binary.
_VERIFIED_CAST_OPS: dict[tuple[int, int], int] = {
    (TYPE_INT, TYPE_DISC): 0x11,
    (TYPE_INT, TYPE_REAL): 0x12,
    (TYPE_REAL, TYPE_INT): 0x13,
    (TYPE_DISC, TYPE_REAL): 0x15,
    (TYPE_DISC, TYPE_INT): 0x16,
}

# Empirically verified Stream 1 & Stream 2 arithmetic, logical, and comparison opcodes.
OP_ADD = 0x01   # '+' (S1: '+', S2: numeric '+'; string concat uses 0x3F in S2)
OP_DIV = 0x02   # '/'
OP_MUL = 0x03   # '*'
OP_SUB = 0x04   # '-' (also S1 unary '-')
OP_ASSIGN = 0x05
OP_TAG = 0x06
OP_WS = 0x07
OP_END = 0x08
OP_SEMI = 0x09
OP_LPAREN = 0x0A
OP_RPAREN = 0x0B
OP_DISC_LIT = 0x0C
OP_INT_LIT = 0x0D
OP_REAL_LIT = 0x0E
OP_STR_LIT = 0x0F
OP_NEG = 0x10   # S2 unary '-' on INT
OP_IF = 0x18
OP_THEN = 0x19
OP_ELSE = 0x1A
OP_ENDIF = 0x1B
OP_EQ = 0x1C    # '=='
OP_LT = 0x1D    # '<'
OP_GT = 0x1E    # '>'
OP_NE = 0x1F    # '<>'
OP_LE = 0x20    # '<='
OP_GE = 0x21    # '>='
OP_NOT = 0x25   # 'NOT' (verified in real InTouch 2017 binaries: NOT(OutputValve), (NOT Auto) AND ...)
OP_AND = 0x23
OP_OR = 0x24
OP_DOT = 0x26
OP_SHOW = 0x27
OP_HIDE = 0x28
OP_HIDESELF = 0x2E
OP_STARTAPP = 0x30
OP_COMMA = 0x34
OP_NATIVE_FN = 0x35  # Native built-in function: S1 0x35 <u16 id>, S2 0x35 <u16 id> <u16 argc> <args...>
OP_STR_CONCAT = 0x3F
OP_EXTFN = 0x40
OP_EXTFN_ARG = 0x41
OP_FOR = 0x42   # FOR
OP_TO = 0x43    # TO
OP_NEXT = 0x45  # NEXT
OP_DIM = 0x4C
OP_LOCAL = 0x4D
OP_CALL = 0x54
OP_SCRIPT_HALT = 0x5A

_CMP_OPCODES: dict[str, int] = {
    '==': OP_EQ,
    '<': OP_LT,
    '>': OP_GT,
    '<>': OP_NE,
    '<=': OP_LE,
    '>=': OP_GE,
}

_ARITH_OPCODES: dict[str, int] = {
    '+': OP_ADD,
    '-': OP_SUB,
    '*': OP_MUL,
    '/': OP_DIV,
}

# Empirically verified dotfield table: lowercase_name -> (dotfield_id, value_type, allowed_tag_types_or_None)
# - .00 .. .15: integer bitfields 0x0026..0x0035 (all 16 verified in real 2012 & 2017 binaries)
# - .Comment:   0x004D (verified in real 2012 binary: DemoFlag.Comment = SQLErrorMsg(ErrorCode))
# - HistoryTrend dotfields (all 8 verified byte-for-byte in real InTouch 2017):
#     .Name (0x001A), .MinRange (0x0020), .MaxRange (0x0021), .ChartStart (0x0022),
#     .ChartLength (0x0023), .ScooterPosRight (0x004E), .ScooterPosLeft (0x004F), .UpdateCount (0x0058)
_INT_TAG_TYPES: frozenset[str] = frozenset({'IOInt', 'MemoryInt'})
_HIST_TREND_TYPES: frozenset[str] = frozenset({'HistoryTrend'})

VERIFIED_DOTFIELDS: dict[str, tuple[int, int, frozenset[str] | None]] = {
    **{f'{bit:02d}': (0x0026 + bit, TYPE_DISC, _INT_TAG_TYPES) for bit in range(16)},
    'comment': (0x004D, TYPE_MSG, None),
    'name': (0x001A, TYPE_MSG, _HIST_TREND_TYPES),
    'minrange': (0x0020, TYPE_REAL, _HIST_TREND_TYPES),
    'maxrange': (0x0021, TYPE_REAL, _HIST_TREND_TYPES),
    'chartstart': (0x0022, TYPE_INT, _HIST_TREND_TYPES),
    'chartlength': (0x0023, TYPE_INT, _HIST_TREND_TYPES),
    'scooterposright': (0x004E, TYPE_REAL, _HIST_TREND_TYPES),
    'scooterposleft': (0x004F, TYPE_REAL, _HIST_TREND_TYPES),
    'updatecount': (0x0058, TYPE_INT, _HIST_TREND_TYPES),
}


@dataclass(frozen=True)
class _NativeFuncSpec:
    canonical_name: str
    fn_id: int
    ret_type: int
    args: tuple[int, ...]


# Empirically verified native built-in function table (opcode 0x35; 100% verified
# byte-for-byte against real InTouch 2017 binaries).
VERIFIED_NATIVE_FUNCTIONS: dict[str, _NativeFuncSpec] = {
    'text': _NativeFuncSpec(
        canonical_name='Text',
        fn_id=0x0004,
        ret_type=TYPE_MSG,
        args=(TYPE_REAL, TYPE_MSG),
    ),
    'stringtointg': _NativeFuncSpec(
        canonical_name='StringToIntg',
        fn_id=0x0005,
        ret_type=TYPE_INT,
        args=(TYPE_MSG,),
    ),
    'stringtoreal': _NativeFuncSpec(
        canonical_name='StringToReal',
        fn_id=0x0006,
        ret_type=TYPE_REAL,
        args=(TYPE_MSG,),
    ),
}


@dataclass(frozen=True)
class _ExtArgSpec:
    mode: int            # 0x0001/0x0002/0x0005 (value) or 0x000B/0x000E (by-ref)
    atype: int           # 2 (INT) or 4 (MSG)
    val_type: int        # TYPE_INT or TYPE_MSG
    byref: bool = False
    scratch_len: int = 0


@dataclass(frozen=True)
class _ExtFuncSpec:
    canonical_name: str
    dll_name: str
    export_name: str
    ret1: int
    ret2: int
    ret_type: int
    args: tuple[_ExtArgSpec, ...]
    flags: int = 0
    flag_byte: int = 1


# Empirically verified external / built-in function table (100% verified byte-for-byte
# against real InTouch 2012 R2 and InTouch 2017 binaries).
VERIFIED_FUNCTIONS: dict[str, _ExtFuncSpec] = {
    'showat': _ExtFuncSpec(
        canonical_name='ShowAt',
        dll_name='INTSPT',
        export_name='ShowCenterAt',
        ret1=1,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
        ),
    ),
    'logoff': _ExtFuncSpec(
        canonical_name='Logoff',
        dll_name='INTSPT',
        export_name='Logoff',
        ret1=1,
        ret2=2,
        ret_type=TYPE_INT,
        args=(),
    ),
    'messagebox': _ExtFuncSpec(
        canonical_name='MessageBox',
        dll_name='wwtechsp',
        export_name='wwMessageBox',
        ret1=1,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
        ),
    ),
    'infointouchappdir': _ExtFuncSpec(
        canonical_name='InfoInTouchAppDir',
        dll_name='wwscript',
        export_name='InfoInTouchAppDirectory',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(),
    ),
    'infofile': _ExtFuncSpec(
        canonical_name='InfoFile',
        dll_name='wwscript',
        export_name='InfoFile',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'filereadmessage': _ExtFuncSpec(
        canonical_name='FileReadMessage',
        dll_name='wwscript',
        export_name='FileReadMessage',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=14, atype=4, val_type=TYPE_MSG, byref=True, scratch_len=132),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
        ),
    ),
    # Canonical ret2=4 (note: WindowMaker only overrides ret2 -> 0x52 when a ret1=5
    # result feeds a DIM ... AS MESSAGE local directly or via a left-assoc '+' chain).
    'stringfromintg': _ExtFuncSpec(
        canonical_name='StringFromIntg',
        dll_name='wwscript',
        export_name='StringFromIntg',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'stringfromtimelocal': _ExtFuncSpec(
        canonical_name='StringFromTimeLocal',
        dll_name='wwscript',
        export_name='StringFromTimeLocal',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'stringmid': _ExtFuncSpec(
        canonical_name='StringMid',
        dll_name='wwscript',
        export_name='StringMid',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlconnect': _ExtFuncSpec(
        canonical_name='SQLConnect',
        dll_name='WWSQL',
        export_name='SQLConnect',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=11, atype=2, val_type=TYPE_INT, byref=True, scratch_len=4),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'sqldisconnect': _ExtFuncSpec(
        canonical_name='SQLDisconnect',
        dll_name='WWSQL',
        export_name='SQLDisconnect',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlerrormsg': _ExtFuncSpec(
        canonical_name='SQLErrorMsg',
        dll_name='WWSQL',
        export_name='SQLErrorMsg',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlsetstatement': _ExtFuncSpec(
        canonical_name='SQLSetStatement',
        dll_name='WWSQL',
        export_name='SQLSetStatement',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'sqlappendstatement': _ExtFuncSpec(
        canonical_name='SQLAppendStatement',
        dll_name='WWSQL',
        export_name='SQLAppendStatement',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'sqlexecute': _ExtFuncSpec(
        canonical_name='SQLExecute',
        dll_name='WWSQL',
        export_name='SQLExecute',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlfirst': _ExtFuncSpec(
        canonical_name='SQLFirst',
        dll_name='WWSQL',
        export_name='SQLFirst',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlnext': _ExtFuncSpec(
        canonical_name='SQLNext',
        dll_name='WWSQL',
        export_name='SQLNext',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlend': _ExtFuncSpec(
        canonical_name='SQLEnd',
        dll_name='WWSQL',
        export_name='SQLEnd',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlselect': _ExtFuncSpec(
        canonical_name='SQLSelect',
        dll_name='WWSQL',
        export_name='SQLSelect',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'sqlinsert': _ExtFuncSpec(
        canonical_name='SQLInsert',
        dll_name='WWSQL',
        export_name='SQLInsert',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'sqlupdate': _ExtFuncSpec(
        canonical_name='SQLUpdate',
        dll_name='WWSQL',
        export_name='SQLUpdate',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'sqlprev': _ExtFuncSpec(
        canonical_name='SQLPrev',
        dll_name='WWSQL',
        export_name='SQLPrev',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'sqlnumrows': _ExtFuncSpec(
        canonical_name='SQLNumRows',
        dll_name='WWSQL',
        export_name='SQLNumRows',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'logmessage': _ExtFuncSpec(
        canonical_name='LogMessage',
        dll_name='wwscript',
        export_name='DebugScript',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'itxcreatedirectory': _ExtFuncSpec(
        canonical_name='ITXCreateDirectory',
        dll_name='ITEXTRAS',
        export_name='ITXCreateDirectory',
        ret1=1,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    # Empirically verified Historical Trend & time helpers (100% verified byte-for-byte
    # against real InTouch 2017 binaries).
    'stringfromtime': _ExtFuncSpec(
        canonical_name='StringFromTime',
        dll_name='wwscript',
        export_name='StringFromTime',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'htupdatetocurrenttime': _ExtFuncSpec(
        canonical_name='HTUpdateToCurrentTime',
        dll_name='HTSPT',
        export_name='HTUpdateToCurrentTime',
        ret1=0x13,
        ret2=0,
        ret_type=TYPE_VOID,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'htscrollleft': _ExtFuncSpec(
        canonical_name='HTScrollLeft',
        dll_name='HTSPT',
        export_name='HTScrollLeft',
        ret1=0x13,
        ret2=0,
        ret_type=TYPE_VOID,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=3, atype=3, val_type=TYPE_REAL),
        ),
    ),
    'htscrollright': _ExtFuncSpec(
        canonical_name='HTScrollRight',
        dll_name='HTSPT',
        export_name='HTScrollRight',
        ret1=0x13,
        ret2=0,
        ret_type=TYPE_VOID,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=3, atype=3, val_type=TYPE_REAL),
        ),
    ),
    'htzoomin': _ExtFuncSpec(
        canonical_name='HTZoomIn',
        dll_name='HTSPT',
        export_name='HTZoomIn',
        ret1=0x13,
        ret2=0,
        ret_type=TYPE_VOID,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'htzoomout': _ExtFuncSpec(
        canonical_name='HTZoomOut',
        dll_name='HTSPT',
        export_name='HTZoomOut',
        ret1=0x13,
        ret2=0,
        ret_type=TYPE_VOID,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'htgetpenname': _ExtFuncSpec(
        canonical_name='HTGetPenName',
        dll_name='HTSPT',
        export_name='HTGetPenName',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
        ),
    ),
    'htgettimeatscooter': _ExtFuncSpec(
        canonical_name='HTGetTimeAtScooter',
        dll_name='HTSPT',
        export_name='HTGetTimeAtScooter',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=3, atype=3, val_type=TYPE_REAL),
        ),
    ),
    'htgetvalueatscooter': _ExtFuncSpec(
        canonical_name='HTGetValueAtScooter',
        dll_name='HTSPT',
        export_name='HTGetValueAtScooter',
        ret1=4,
        ret2=3,
        ret_type=TYPE_REAL,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=3, atype=3, val_type=TYPE_REAL),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'htgetvalueatzone': _ExtFuncSpec(
        canonical_name='HTGetValueAtZone',
        dll_name='HTSPT',
        export_name='HTGetValueAtZone',
        ret1=4,
        ret2=3,
        ret_type=TYPE_REAL,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=3, atype=3, val_type=TYPE_REAL),
            _ExtArgSpec(mode=3, atype=3, val_type=TYPE_REAL),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'htgetscalevalue': _ExtFuncSpec(
        canonical_name='HTGetScaleValue',
        dll_name='WZTREND',
        export_name='HTGetScaleValue',
        ret1=4,
        ret2=3,
        ret_type=TYPE_REAL,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=4, atype=3, val_type=TYPE_REAL),
            _ExtArgSpec(mode=4, atype=3, val_type=TYPE_REAL),
            _ExtArgSpec(mode=4, atype=3, val_type=TYPE_REAL),
        ),
    ),
    'htgetautoscalevalue': _ExtFuncSpec(
        canonical_name='HTGetAutoScaleValue',
        dll_name='WZTREND',
        export_name='HTGetAutoScaleValue',
        ret1=4,
        ret2=3,
        ret_type=TYPE_REAL,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    # Empirically verified file, string, and math helpers (100% verified byte-for-byte
    # against real InTouch 2017 binaries).
    'filedelete': _ExtFuncSpec(
        canonical_name='FileDelete',
        dll_name='wwscript',
        export_name='FileDelete',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'filewritemessage': _ExtFuncSpec(
        canonical_name='FileWriteMessage',
        dll_name='wwscript',
        export_name='FileWriteMessage',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=1, atype=2, val_type=TYPE_INT),
        ),
    ),
    'stringfromreal': _ExtFuncSpec(
        canonical_name='StringFromReal',
        dll_name='wwscript',
        export_name='StringFromReal',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=4, atype=3, val_type=TYPE_REAL),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'stringtrim': _ExtFuncSpec(
        canonical_name='StringTrim',
        dll_name='wwscript',
        export_name='StringTrim',
        ret1=5,
        ret2=4,
        ret_type=TYPE_MSG,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=2, atype=2, val_type=TYPE_INT),
        ),
    ),
    'stringcompare': _ExtFuncSpec(
        canonical_name='StringCompare',
        dll_name='wwscriptex',
        export_name='StringCompare',
        ret1=1,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
            _ExtArgSpec(mode=5, atype=4, val_type=TYPE_MSG),
        ),
    ),
    'int': _ExtFuncSpec(
        canonical_name='Int',
        dll_name='wwscript',
        export_name='wwint',
        ret1=2,
        ret2=2,
        ret_type=TYPE_INT,
        args=(
            _ExtArgSpec(mode=4, atype=3, val_type=TYPE_REAL),
        ),
    ),
}

# Reserved/unsupported QuickScript keywords that should never be mistaken for unknown tags.
_UNSUPPORTED_KEYWORDS: frozenset[str] = frozenset({
    'step', 'while', 'exit', 'return', 'mod', 'shl', 'shr', 'elseif',
})

_STMT_KEYWORDS: frozenset[str] = frozenset({
    'if', 'then', 'else', 'endif', 'not', 'and', 'or',
    'for', 'to', 'next',
    'show', 'hide', 'hideself', 'startapp', 'dim', 'call',
})

INT32_MIN = -2_147_483_648
INT32_MAX = 2_147_483_647

_EMPTY_PLACEHOLDER = b'\x00' * bytecode.PLACEHOLDER_ENTRY_SIZE


# ------------------------------------------------------------------ output dataclass


def _pad8(data: bytes) -> bytes:
    """Pad a ``0x802B`` payload with NUL bytes to an 8-byte boundary (minimum 8 bytes)."""
    if not data:
        return b'\x00' * 8
    rem = len(data) % 8
    return data if rem == 0 else data + (b'\x00' * (8 - rem))


@dataclass(frozen=True)
class CompiledBytecode:
    """Compiled InTouch QuickScript Stream 1 (tokenized) + Stream 2 (P-code) bundle."""

    source: str
    mode: Literal['expression', 'script']
    stream1: bytes
    stream2: bytes
    placeholders: list[bytes] = field(default_factory=lambda: [_EMPTY_PLACEHOLDER])
    tag_ids: list[int] = field(default_factory=list)

    def to_tlv_records(self) -> list[tlv.TlvRecord]:
        """Build the canonical paired ``(0x802C, 0x802B, 0x802D+)`` TLV record sequence.

        Ready to splice directly after a source record (``0x8004``/``0x800D``/``0x8017``/``0x8018``
        in ``.win`` files or script source records in ``.csc``/``.dch``/``.nmd``/``.ksc``/``.oes``/
        ``applogic.lgc``). Each ``0x802B`` payload is padded to an 8-byte boundary and followed
        by ``0x802D`` placeholder entries ending with the 38-byte NUL terminator, matching
        100% of real InTouch 2012 & 2017 binaries.
        """
        ph_entries: list[bytes] = []
        for entry in self.placeholders:
            raw = bytes(entry)
            if len(raw) != bytecode.PLACEHOLDER_ENTRY_SIZE:
                raise ValueError(
                    f'0x802D placeholder entry must be {bytecode.PLACEHOLDER_ENTRY_SIZE} bytes, got {len(raw)}'
                )
            ph_entries.append(raw)
        if not ph_entries or ph_entries[-1][0] != 0:
            ph_entries.append(_EMPTY_PLACEHOLDER)

        records: list[tlv.TlvRecord] = []
        for stream in (self.stream1, self.stream2):
            padded = _pad8(stream)
            records.append(tlv.build_record(bytecode.RID_BYTECODE_LEN, tlv.encode_u32(len(padded))))
            records.append(tlv.build_record(bytecode.RID_BYTECODE_DATA, padded))
            for ph in ph_entries:
                records.append(tlv.build_record(bytecode.RID_BYTECODE_PLACEHOLDER, ph))
        return records


# ------------------------------------------------------------------ tag table normalization


@dataclass(frozen=True)
class _TagInfo:
    tag_id: int
    name: str
    tag_type: str
    val_type: int | None


def _normalize_tags(tag_by_name: dict[str, dict[str, Any]]) -> dict[str, _TagInfo]:
    if not isinstance(tag_by_name, dict):
        raise UnsupportedQuickScriptError('tag_by_name must be a dict mapping tag name to tag metadata')
    result: dict[str, _TagInfo] = {}
    for raw_key, entry in tag_by_name.items():
        if not isinstance(entry, dict):
            continue
        tid = entry.get('id')
        if not isinstance(tid, int) or isinstance(tid, bool) or not (1 <= tid <= bytecode.MAX_VALID_TAG_ID):
            continue
        raw_type = str(entry.get('type') or '')
        val_type = TAG_VALUE_TYPES.get(raw_type)
        name = str(entry.get('name') or raw_key)
        info = _TagInfo(tag_id=tid, name=name, tag_type=raw_type, val_type=val_type)
        if name:
            result[name.casefold()] = info
        if isinstance(raw_key, str) and raw_key:
            result.setdefault(raw_key.casefold(), info)
    return result


# ------------------------------------------------------------------ lexer


@dataclass(frozen=True)
class _Token:
    kind: str       # WS, IDENT, INT, REAL, STR, OP, LPAREN, RPAREN, SEMI, COMMA, DOT, EOF
    text: str       # exact source slice (or unescaped string value for STR)
    pos: int        # 0-based character offset in source
    raw: str = ''   # original raw slice for STR/NUM


_IDENT_START_EXTRA = frozenset('_$#@')
_IDENT_CONT_EXTRA = frozenset('_$#@%\\')
_TWO_CHAR_OPS = frozenset({'==', '<>', '<=', '>='})
_ONE_CHAR_OPS = frozenset({'+', '-', '*', '/', '=', '<', '>'})


def _is_ident_start(ch: str) -> bool:
    return ch.isalpha() or ch in _IDENT_START_EXTRA


def _is_ident_cont(ch: str) -> bool:
    return ch.isalnum() or ch in _IDENT_CONT_EXTRA


def _tokenize(source: str, tags_ci: dict[str, _TagInfo]) -> list[_Token]:
    """Tokenize QuickScript source preserving contiguous whitespace + ``{ ... }`` comment runs."""
    if not isinstance(source, str):
        raise UnsupportedQuickScriptError('QuickScript source must be a string')
    if '\x00' in source:
        raise UnsupportedQuickScriptError('QuickScript source cannot contain NUL characters')
    try:
        common.check_cp1252(source, 'QuickScript source')
    except ValueError as exc:
        raise UnsupportedQuickScriptError(str(exc)) from exc

    tokens: list[_Token] = []
    n = len(source)
    i = 0

    while i < n:
        ch = source[i]

        # Contiguous whitespace and { ... } block comments coalesce into one 0x07 token.
        if ch in ' \t\r\n' or ch == '{':
            start = i
            while i < n:
                if source[i] in ' \t\r\n':
                    i += 1
                elif source[i] == '{':
                    close = source.find('}', i + 1)
                    if close == -1:
                        raise UnsupportedQuickScriptError(f'Unterminated block comment starting at offset {i}')
                    i = close + 1
                else:
                    break
            tokens.append(_Token('WS', source[start:i], start, source[start:i]))
            continue

        # Double-quoted string literal (Windows paths keep literal '\'; '\"' escapes a quote).
        if ch == '"':
            start = i
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                c = source[i]
                if c == '\\' and i + 1 < n and source[i + 1] in ('\\', '"'):
                    chars.append(source[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    closed = True
                    break
                chars.append(c)
                i += 1
            if not closed:
                raise UnsupportedQuickScriptError(f'Unterminated string literal starting at offset {start}')
            tokens.append(_Token('STR', ''.join(chars), start, source[start:i]))
            continue

        # SmartSymbol / remote placeholder (?i:Tag, etc.) -> explicitly unsupported.
        if ch == '?':
            raise UnsupportedQuickScriptError(
                f'SmartSymbol/placeholder tag reference at offset {i} is not supported by offline compiler'
            )

        # ActiveX #ThisControl reference -> explicitly unsupported.
        if ch == '#' and source[i:i + 12].casefold() == '#thiscontrol':
            raise UnsupportedQuickScriptError(
                f'ActiveX #ThisControl reference at offset {i} is not supported by offline compiler'
            )

        # Numeric literal (integer or real).
        if ch.isdigit() or (ch == '.' and i + 1 < n and source[i + 1].isdigit()):
            start = i
            is_real = False
            if ch == '.':
                is_real = True
                i += 1
                while i < n and source[i].isdigit():
                    i += 1
            else:
                while i < n and source[i].isdigit():
                    i += 1
                if i < n and source[i] == '.' and (i + 1 < n and source[i + 1].isdigit()):
                    is_real = True
                    i += 1
                    while i < n and source[i].isdigit():
                        i += 1
            if i < n and source[i] in 'eE':
                j = i + 1
                if j < n and source[j] in '+-':
                    j += 1
                if j < n and source[j].isdigit():
                    is_real = True
                    i = j
                    while i < n and source[i].isdigit():
                        i += 1
            raw = source[start:i]
            tokens.append(_Token('REAL' if is_real else 'INT', raw, start, raw))
            continue

        # Identifier / tag name / keyword (also supporting hyphenated tags present in tag_by_name).
        if _is_ident_start(ch):
            start = i
            i += 1
            while i < n and _is_ident_cont(source[i]):
                i += 1
            # Extend across '-' only if the longer hyphenated name actually exists in tag_by_name.
            if i < n and source[i] == '-':
                scan = i
                best_end = i
                while scan < n and (source[scan] == '-' or _is_ident_cont(source[scan])):
                    scan += 1
                    if source[start:scan].casefold() in tags_ci:
                        best_end = scan
                i = best_end
            ident = source[start:i]
            tokens.append(_Token('IDENT', ident, start, ident))

            # Immediately handle .DotField (including numeric bitfields like .00 .. .15)
            # so '.00' is not mis-lexed as a floating-point literal.
            if i < n and source[i] == '.':
                dot_pos = i
                i += 1
                df_start = i
                while i < n and (source[i].isalnum() or source[i] == '_'):
                    i += 1
                if i == df_start:
                    raise UnsupportedQuickScriptError(f'Missing dotfield name after "." at offset {dot_pos}')
                tokens.append(_Token('DOT', '.', dot_pos, '.'))
                tokens.append(_Token('IDENT', source[df_start:i], df_start, source[df_start:i]))
            continue

        # Two-character operators.
        two = source[i:i + 2]
        if two in _TWO_CHAR_OPS:
            tokens.append(_Token('OP', two, i, two))
            i += 2
            continue

        # Single-character operators and punctuation.
        if ch in _ONE_CHAR_OPS:
            tokens.append(_Token('OP', ch, i, ch))
            i += 1
            continue
        if ch == '(':
            tokens.append(_Token('LPAREN', ch, i, ch))
            i += 1
            continue
        if ch == ')':
            tokens.append(_Token('RPAREN', ch, i, ch))
            i += 1
            continue
        if ch == ';':
            tokens.append(_Token('SEMI', ch, i, ch))
            i += 1
            continue
        if ch == ',':
            tokens.append(_Token('COMMA', ch, i, ch))
            i += 1
            continue

        raise UnsupportedQuickScriptError(f'Unexpected character {ch!r} at offset {i}')

    tokens.append(_Token('EOF', '', n, ''))
    return tokens


# ------------------------------------------------------------------ compiler / parser


@dataclass(frozen=True)
class _LocalVar:
    index: int
    type_op: int    # 0x4F, 0x50, 0x51, 0x52
    val_type: int   # TYPE_DISC, TYPE_INT, TYPE_REAL, TYPE_MSG
    name: str


@dataclass(frozen=True)
class _CompiledExpr:
    s2: bytes
    val_type: int
    local_type_op: int | None = None    # set when expression is a direct local variable reference
    tag_ref: tuple[int, int, int] | None = None  # (tag_id, dotfield_id, val_type) for by-ref DLL args
    local_idx: int | None = None        # set when expression is a direct local variable reference


class _QuickScriptCompiler:
    """Single-pass recursive-descent QuickScript parser emitting Stream 1 & Stream 2 in lockstep."""

    def __init__(
        self,
        source: str,
        tags_ci: dict[str, _TagInfo],
        *,
        local_base_index: int = 0,
    ) -> None:
        self.source = source
        self.tags_ci = tags_ci
        self.tokens = _tokenize(source, tags_ci)
        self.idx = 0
        self.s1 = bytearray()
        self.tag_ids: set[int] = set()
        self.locals_by_name: dict[str, _LocalVar] = {}
        self.next_local_idx = local_base_index

    # ---- token cursor helpers ----

    def _emit_ws(self) -> None:
        """Consume any WS token at the cursor and emit ``0x07 <raw> 0x00`` into Stream 1."""
        while self.tokens[self.idx].kind == 'WS':
            ws_tok = self.tokens[self.idx]
            self.idx += 1
            self.s1.append(OP_WS)
            self.s1.extend(ws_tok.text.encode('cp1252'))
            self.s1.append(0)

    def _peek(self) -> _Token:
        """Return next non-WS token without advancing or emitting WS yet."""
        j = self.idx
        while self.tokens[j].kind == 'WS':
            j += 1
        return self.tokens[j]

    def _peek_after(self, skip: int = 1) -> _Token:
        """Return the ``skip``-th non-WS token after the current non-WS token."""
        j = self.idx
        seen = 0
        while True:
            while self.tokens[j].kind == 'WS':
                j += 1
            if seen == skip or self.tokens[j].kind == 'EOF':
                return self.tokens[j]
            seen += 1
            j += 1

    def _advance(self) -> _Token:
        """Emit any leading WS into Stream 1, then consume and return the next non-WS token."""
        self._emit_ws()
        tok = self.tokens[self.idx]
        if tok.kind != 'EOF':
            self.idx += 1
        return tok

    def _expect_semi(self, context: str) -> None:
        tok = self._advance()
        if tok.kind != 'SEMI':
            raise UnsupportedQuickScriptError(
                f'Expected ";" after {context} at offset {tok.pos}, got {tok.text!r}'
            )
        self.s1.append(OP_SEMI)

    def _expect_kw(self, kw: str, opcode: int | None, context: str) -> _Token:
        tok = self._advance()
        if tok.kind != 'IDENT' or tok.text.casefold() != kw:
            raise UnsupportedQuickScriptError(
                f'Expected {kw.upper()} {context} at offset {tok.pos}, got {tok.text!r}'
            )
        if opcode is not None:
            self.s1.append(opcode)
        return tok

    # ---- type coercion helpers ----

    def _coerce(self, expr: _CompiledExpr, target_type: int, context: str) -> _CompiledExpr:
        if expr.val_type == target_type:
            return expr
        cast_op = _VERIFIED_CAST_OPS.get((expr.val_type, target_type))
        if cast_op is None:
            raise UnsupportedQuickScriptError(
                f'Unsupported type coercion from {_type_name(expr.val_type)} to '
                f'{_type_name(target_type)} in {context}'
            )
        return _CompiledExpr(s2=bytes([cast_op]) + expr.s2, val_type=target_type)

    def _require_discrete(self, expr: _CompiledExpr, context: str) -> _CompiledExpr:
        if expr.val_type != TYPE_DISC:
            raise UnsupportedQuickScriptError(
                f'{context} requires a Discrete expression, got {_type_name(expr.val_type)} '
                '(use an explicit comparison such as "<> 0")'
            )
        return expr

    # ---- tag & dotfield resolution ----

    def _resolve_tag(self, name: str, pos: int) -> _TagInfo:
        info = self.tags_ci.get(name.casefold())
        if info is None:
            raise UnsupportedQuickScriptError(f'Unknown tag {name!r} at offset {pos}')
        self.tag_ids.add(info.tag_id)
        return info

    def _resolve_dotfield(self, tag: _TagInfo, df_name: str, pos: int) -> tuple[int, int]:
        spec = VERIFIED_DOTFIELDS.get(df_name.casefold())
        if spec is None:
            raise UnsupportedQuickScriptError(
                f'Unverified or unsupported dotfield ".{df_name}" on tag {tag.name!r} at offset {pos}'
            )
        df_id, df_val_type, allowed_types = spec
        if allowed_types is not None and tag.tag_type not in allowed_types:
            raise UnsupportedQuickScriptError(
                f'Dotfield ".{df_name}" is only valid on {sorted(allowed_types)}, '
                f'not {tag.tag_type!r} ({tag.name!r}) at offset {pos}'
            )
        return df_id, df_val_type

    # ---- expression entry & precedence ladder ----

    def compile_expression_root(self, expected_type: int | None) -> bytes:
        if self._peek().kind == 'EOF':
            raise UnsupportedQuickScriptError('Expression cannot be empty')
        expr = self._parse_or()
        self._emit_ws()
        nxt = self.tokens[self.idx]
        if nxt.kind != 'EOF':
            raise UnsupportedQuickScriptError(
                f'Unexpected token {nxt.text!r} at offset {nxt.pos} after expression'
            )
        if expr.val_type == TYPE_VOID:
            raise UnsupportedQuickScriptError(
                'Void function call cannot be used as a value expression'
            )
        if expected_type is not None:
            if expected_type == TYPE_DISC:
                expr = self._require_discrete(expr, 'Discrete expression')
            else:
                expr = self._coerce(expr, expected_type, 'expression result')
        self.s1.append(OP_END)
        return expr.s2 + bytes([OP_END])

    def _parse_or(self) -> _CompiledExpr:
        left = self._parse_and()
        while True:
            tok = self._peek()
            if tok.kind == 'IDENT' and tok.text.casefold() == 'or':
                self._advance()
                self.s1.append(OP_OR)
                right = self._parse_and()
                l_disc = self._require_discrete(left, 'OR operand')
                r_disc = self._require_discrete(right, 'OR operand')
                left = _CompiledExpr(s2=bytes([OP_OR]) + l_disc.s2 + r_disc.s2, val_type=TYPE_DISC)
            else:
                break
        return left

    def _parse_and(self) -> _CompiledExpr:
        left = self._parse_not()
        while True:
            tok = self._peek()
            if tok.kind == 'IDENT' and tok.text.casefold() == 'and':
                self._advance()
                self.s1.append(OP_AND)
                right = self._parse_not()
                l_disc = self._require_discrete(left, 'AND operand')
                r_disc = self._require_discrete(right, 'AND operand')
                left = _CompiledExpr(s2=bytes([OP_AND]) + l_disc.s2 + r_disc.s2, val_type=TYPE_DISC)
            else:
                break
        return left

    def _parse_not(self) -> _CompiledExpr:
        tok = self._peek()
        if tok.kind == 'IDENT' and tok.text.casefold() == 'not':
            self._advance()
            self.s1.append(OP_NOT)
            operand = self._parse_not()
            o_disc = self._require_discrete(operand, 'NOT operand')
            return _CompiledExpr(s2=bytes([OP_NOT]) + o_disc.s2, val_type=TYPE_DISC)
        return self._parse_comparison()

    def _parse_comparison(self) -> _CompiledExpr:
        left = self._parse_additive()
        tok = self._peek()
        if tok.kind == 'OP' and tok.text in _CMP_OPCODES:
            op_tok = self._advance()
            cmp_op = _CMP_OPCODES[op_tok.text]
            self.s1.append(cmp_op)
            right = self._parse_additive()

            if left.val_type == TYPE_MSG or right.val_type == TYPE_MSG:
                if left.val_type != TYPE_MSG or right.val_type != TYPE_MSG:
                    raise UnsupportedQuickScriptError(
                        f'Cannot compare {_type_name(left.val_type)} with {_type_name(right.val_type)} '
                        f'using {op_tok.text!r} at offset {op_tok.pos}'
                    )
                cmp_type = left.local_type_op if left.local_type_op is not None else TYPE_MSG
                return _CompiledExpr(
                    s2=bytes([cmp_op, cmp_type]) + left.s2 + right.s2,
                    val_type=TYPE_DISC,
                )

            # Numeric comparison: REAL if either is REAL, else promote DISC -> INT (0x16).
            if left.val_type == TYPE_REAL or right.val_type == TYPE_REAL:
                target = TYPE_REAL
            else:
                target = TYPE_INT
            l_coerced = self._coerce(left, target, f'{op_tok.text} comparison')
            r_coerced = self._coerce(right, target, f'{op_tok.text} comparison')
            cmp_type = (
                left.local_type_op
                if (left.local_type_op is not None and left.val_type == target)
                else target
            )
            return _CompiledExpr(
                s2=bytes([cmp_op, cmp_type]) + l_coerced.s2 + r_coerced.s2,
                val_type=TYPE_DISC,
            )
        return left

    def _parse_additive(self) -> _CompiledExpr:
        left = self._parse_multiplicative()
        while True:
            tok = self._peek()
            if tok.kind == 'OP' and tok.text in ('+', '-'):
                op_tok = self._advance()
                s1_op = _ARITH_OPCODES[op_tok.text]
                self.s1.append(s1_op)
                right = self._parse_multiplicative()
                if op_tok.text == '+' and (left.val_type == TYPE_MSG or right.val_type == TYPE_MSG):
                    if left.val_type != TYPE_MSG or right.val_type != TYPE_MSG:
                        raise UnsupportedQuickScriptError(
                            f'Cannot concatenate {_type_name(left.val_type)} and '
                            f'{_type_name(right.val_type)} with "+" at offset {op_tok.pos}'
                        )
                    left = _CompiledExpr(
                        s2=bytes([OP_STR_CONCAT]) + left.s2 + right.s2,
                        val_type=TYPE_MSG,
                    )
                else:
                    if left.val_type == TYPE_MSG or right.val_type == TYPE_MSG:
                        raise UnsupportedQuickScriptError(
                            f'Arithmetic operator {op_tok.text!r} does not accept Message operands '
                            f'at offset {op_tok.pos}'
                        )
                    target = TYPE_REAL if (left.val_type == TYPE_REAL or right.val_type == TYPE_REAL) else TYPE_INT
                    l_c = self._coerce(left, target, f'{op_tok.text} operand')
                    r_c = self._coerce(right, target, f'{op_tok.text} operand')
                    left = _CompiledExpr(s2=bytes([s1_op]) + l_c.s2 + r_c.s2, val_type=target)
            else:
                break
        return left

    def _parse_multiplicative(self) -> _CompiledExpr:
        left = self._parse_unary()
        while True:
            tok = self._peek()
            if tok.kind == 'OP' and tok.text in ('*', '/'):
                op_tok = self._advance()
                s1_op = _ARITH_OPCODES[op_tok.text]
                self.s1.append(s1_op)
                right = self._parse_unary()
                if left.val_type == TYPE_MSG or right.val_type == TYPE_MSG:
                    raise UnsupportedQuickScriptError(
                        f'Arithmetic operator {op_tok.text!r} does not accept Message operands '
                        f'at offset {op_tok.pos}'
                    )
                target = TYPE_REAL if (left.val_type == TYPE_REAL or right.val_type == TYPE_REAL) else TYPE_INT
                l_c = self._coerce(left, target, f'{op_tok.text} operand')
                r_c = self._coerce(right, target, f'{op_tok.text} operand')
                left = _CompiledExpr(s2=bytes([s1_op]) + l_c.s2 + r_c.s2, val_type=target)
            elif tok.kind == 'IDENT' and tok.text.casefold() == 'mod':
                raise UnsupportedQuickScriptError(
                    f'MOD operator at offset {tok.pos} has unverified Stream 2 P-code encoding'
                )
            else:
                break
        return left

    def _parse_unary(self) -> _CompiledExpr:
        tok = self._peek()
        if tok.kind == 'OP' and tok.text == '-':
            op_tok = self._advance()
            self.s1.append(OP_SUB)
            operand = self._parse_unary()
            if operand.val_type == TYPE_INT:
                return _CompiledExpr(s2=bytes([OP_NEG]) + operand.s2, val_type=TYPE_INT)
            if operand.val_type == TYPE_DISC:
                coerced = self._coerce(operand, TYPE_INT, 'unary "-" operand')
                return _CompiledExpr(s2=bytes([OP_NEG]) + coerced.s2, val_type=TYPE_INT)
            raise UnsupportedQuickScriptError(
                f'Unary "-" on {_type_name(operand.val_type)} operand at offset {op_tok.pos} '
                'has unverified Stream 2 P-code encoding'
            )
        if tok.kind == 'OP' and tok.text == '+':
            raise UnsupportedQuickScriptError(
                f'Unary {tok.text!r} operator at offset {tok.pos} has unverified Stream 2 P-code encoding'
            )
        return self._parse_primary()

    def _parse_primary(self) -> _CompiledExpr:
        tok = self._advance()

        if tok.kind == 'LPAREN':
            self.s1.append(OP_LPAREN)
            inner = self._parse_or()
            close = self._advance()
            if close.kind != 'RPAREN':
                raise UnsupportedQuickScriptError(
                    f'Expected ")" at offset {close.pos}, got {close.text!r}'
                )
            self.s1.append(OP_RPAREN)
            return _CompiledExpr(s2=inner.s2, val_type=inner.val_type)

        if tok.kind == 'STR':
            encoded = tok.text.encode('cp1252') + b'\x00'
            self.s1.append(OP_STR_LIT)
            self.s1.extend(encoded)
            return _CompiledExpr(s2=bytes([OP_STR_LIT]) + encoded, val_type=TYPE_MSG)

        if tok.kind == 'INT':
            val = int(tok.text)
            if tok.text in ('0', '1'):
                bval = int(tok.text)
                self.s1.extend(bytes([OP_DISC_LIT, bval]))
                return _CompiledExpr(s2=bytes([OP_DISC_LIT, bval]), val_type=TYPE_DISC)
            if not (INT32_MIN <= val <= INT32_MAX):
                raise UnsupportedQuickScriptError(
                    f'Integer literal {tok.text!r} at offset {tok.pos} exceeds signed 32-bit range'
                )
            packed = struct.pack('<i', val)
            raw_b = tok.text.encode('cp1252') + b'\x00'
            self.s1.append(OP_INT_LIT)
            self.s1.extend(packed)
            self.s1.extend(raw_b)
            return _CompiledExpr(s2=bytes([OP_INT_LIT]) + packed, val_type=TYPE_INT)

        if tok.kind == 'REAL':
            try:
                val = float(tok.text)
                packed = struct.pack('<f', val)
            except (ValueError, OverflowError) as exc:
                raise UnsupportedQuickScriptError(
                    f'Real literal {tok.text!r} at offset {tok.pos} is not a valid IEEE-754 float32'
                ) from exc
            if not math.isfinite(val):
                raise UnsupportedQuickScriptError(
                    f'Real literal {tok.text!r} at offset {tok.pos} must be finite'
                )
            raw_b = tok.text.encode('cp1252') + b'\x00'
            self.s1.append(OP_REAL_LIT)
            self.s1.extend(packed)
            self.s1.extend(raw_b)
            return _CompiledExpr(s2=bytes([OP_REAL_LIT]) + packed, val_type=TYPE_REAL)

        if tok.kind == 'IDENT':
            low = tok.text.casefold()
            if low in _UNSUPPORTED_KEYWORDS:
                raise UnsupportedQuickScriptError(
                    f'Unsupported QuickScript keyword {tok.text!r} at offset {tok.pos}'
                )
            if low in _STMT_KEYWORDS:
                raise UnsupportedQuickScriptError(
                    f'Unexpected keyword {tok.text!r} in expression at offset {tok.pos}'
                )

            # Function call: Ident(...)
            if self._peek().kind == 'LPAREN':
                call_expr = self._parse_func_call(tok)
                if call_expr.val_type == TYPE_VOID:
                    raise UnsupportedQuickScriptError(
                        f'Void function {tok.text}() cannot be used inside an expression at offset {tok.pos}'
                    )
                return call_expr

            # Local DIM variable reference?
            local = self.locals_by_name.get(low)
            if local is not None:
                if self._peek().kind == 'DOT':
                    raise UnsupportedQuickScriptError(
                        f'Dotfield access on local variable {tok.text!r} at offset {tok.pos} is not supported'
                    )
                self.s1.extend(struct.pack('<BH', OP_LOCAL, local.index))
                self.s1.extend(tok.text.encode('cp1252') + b'\x00')
                return _CompiledExpr(
                    s2=struct.pack('<BH', OP_LOCAL, local.index),
                    val_type=local.val_type,
                    local_type_op=local.type_op,
                    local_idx=local.index,
                )

            # Tag or Tag.DotField reference.
            tag = self._resolve_tag(tok.text, tok.pos)
            if self._peek().kind == 'DOT':
                self._advance()  # consume '.'
                df_tok = self._advance()
                if df_tok.kind != 'IDENT':
                    raise UnsupportedQuickScriptError(
                        f'Expected dotfield name after "." at offset {df_tok.pos}'
                    )
                df_id, df_val_type = self._resolve_dotfield(tag, df_tok.text, df_tok.pos)
                self.s1.extend(struct.pack('<BHH', OP_DOT, tag.tag_id, df_id))
                return _CompiledExpr(
                    s2=struct.pack('<BHH', OP_DOT, tag.tag_id, df_id),
                    val_type=df_val_type,
                    tag_ref=(tag.tag_id, df_id, df_val_type),
                )

            self.s1.extend(struct.pack('<BH', OP_TAG, tag.tag_id))
            if tag.val_type is None:
                raise UnsupportedQuickScriptError(
                    f'Tag {tag.name!r} has unsupported tag type {tag.tag_type!r} at offset {tok.pos}'
                )
            return _CompiledExpr(
                s2=struct.pack('<BHH', OP_TAG, tag.tag_id, 0),
                val_type=tag.val_type,
                tag_ref=(tag.tag_id, 0, tag.val_type),
            )

        raise UnsupportedQuickScriptError(
            f'Unexpected token {tok.text!r} ({tok.kind}) in expression at offset {tok.pos}'
        )

    # ---- built-in native (0x35) & external DLL (0x40) function calls ----

    def _parse_func_call(self, fn_tok: _Token) -> _CompiledExpr:
        native_spec = VERIFIED_NATIVE_FUNCTIONS.get(fn_tok.text.casefold())
        if native_spec is not None:
            return self._parse_native_func_call(fn_tok, native_spec)
        return self._parse_ext_func_call(fn_tok)

    def _parse_native_func_call(self, fn_tok: _Token, spec: _NativeFuncSpec) -> _CompiledExpr:
        # S1: 0x35 <u16 fn_id> [ws] 0x0A [args...] 0x0B
        # S2: 0x35 <u16 fn_id> <u16 argc> <arg_0> ...
        self.s1.extend(struct.pack('<BH', OP_NATIVE_FN, spec.fn_id))
        lp = self._advance()
        assert lp.kind == 'LPAREN'
        self.s1.append(OP_LPAREN)

        args: list[_CompiledExpr] = []
        if self._peek().kind != 'RPAREN':
            while True:
                args.append(self._parse_or())
                if self._peek().kind == 'COMMA':
                    self._advance()
                    self.s1.append(OP_COMMA)
                else:
                    break
        rp = self._advance()
        if rp.kind != 'RPAREN':
            raise UnsupportedQuickScriptError(
                f'Expected ")" closing call to {fn_tok.text!r} at offset {rp.pos}, got {rp.text!r}'
            )
        self.s1.append(OP_RPAREN)

        if len(args) != len(spec.args):
            raise UnsupportedQuickScriptError(
                f'Function {spec.canonical_name}() expects {len(spec.args)} argument(s), '
                f'got {len(args)} at offset {fn_tok.pos}'
            )

        s2 = bytearray(struct.pack('<BHH', OP_NATIVE_FN, spec.fn_id, len(spec.args)))
        for arg_idx, (arg_expr, expected_arg_type) in enumerate(zip(args, spec.args)):
            coerced = self._coerce(
                arg_expr,
                expected_arg_type,
                f'argument {arg_idx + 1} of {spec.canonical_name}()',
            )
            s2.extend(coerced.s2)

        return _CompiledExpr(s2=bytes(s2), val_type=spec.ret_type)

    def _parse_ext_func_call(self, fn_tok: _Token) -> _CompiledExpr:
        spec = VERIFIED_FUNCTIONS.get(fn_tok.text.casefold())
        if spec is None:
            raise UnsupportedQuickScriptError(
                f'Unverified or unsupported built-in function {fn_tok.text!r} at offset {fn_tok.pos}'
            )

        # S1: 0x40 <source_fn_name\0> [ws] 0x0A [args...] 0x0B
        self.s1.append(OP_EXTFN)
        self.s1.extend(fn_tok.text.encode('cp1252') + b'\x00')
        lp = self._advance()
        assert lp.kind == 'LPAREN'
        self.s1.append(OP_LPAREN)

        args: list[_CompiledExpr] = []
        if self._peek().kind != 'RPAREN':
            while True:
                args.append(self._parse_or())
                if self._peek().kind == 'COMMA':
                    self._advance()
                    self.s1.append(OP_COMMA)
                else:
                    break
        rp = self._advance()
        if rp.kind != 'RPAREN':
            raise UnsupportedQuickScriptError(
                f'Expected ")" closing call to {fn_tok.text!r} at offset {rp.pos}, got {rp.text!r}'
            )
        self.s1.append(OP_RPAREN)

        if len(args) != len(spec.args):
            raise UnsupportedQuickScriptError(
                f'Function {spec.canonical_name}() expects {len(spec.args)} argument(s), '
                f'got {len(args)} at offset {fn_tok.pos}'
            )

        dll_b = spec.dll_name.encode('cp1252') + b'\x00'
        exp_b = spec.export_name.encode('cp1252') + b'\x00'
        # Stack frame slot size: 8 bytes for double (mode=4), 4 bytes for all other arg modes.
        extra_b = b'\x00' * sum(8 if a.mode == 4 else 4 for a in spec.args)

        s2 = bytearray([OP_EXTFN])
        s2.extend(struct.pack('<H', len(dll_b)))
        s2.extend(dll_b)
        s2.extend(struct.pack('<H', len(exp_b)))
        s2.extend(exp_b)
        s2.extend(struct.pack('<IBH', spec.flags, spec.flag_byte, len(extra_b)))
        s2.extend(extra_b)
        s2.extend(struct.pack('<HHH', spec.ret1, spec.ret2, len(spec.args)))

        for arg_idx, (arg_expr, arg_spec) in enumerate(zip(args, spec.args)):
            if arg_spec.byref:
                if arg_expr.tag_ref is not None:
                    tid, df_id, ref_type = arg_expr.tag_ref
                    if ref_type != arg_spec.val_type:
                        raise UnsupportedQuickScriptError(
                            f'By-ref argument {arg_idx + 1} of {spec.canonical_name}() requires '
                            f'{_type_name(arg_spec.val_type)} tag, got {_type_name(ref_type)}'
                        )
                    s2.extend(struct.pack('<BHH', OP_EXTFN_ARG, arg_spec.mode, arg_spec.atype))
                    s2.extend(struct.pack('<HHIH', tid, df_id, 0, arg_spec.scratch_len))
                    s2.extend(b'\x00' * arg_spec.scratch_len)
                elif arg_expr.local_idx is not None and arg_spec.val_type == TYPE_MSG and arg_expr.val_type == TYPE_MSG:
                    # Empirically verified in an application script: local MESSAGE passed to
                    # FileReadMessage by-ref slot encodes as VAL mode=5, atype=4, 0x4D <idx>.
                    s2.extend(struct.pack('<BHH', OP_EXTFN_ARG, 5, 4))
                    s2.extend(arg_expr.s2)
                else:
                    raise UnsupportedQuickScriptError(
                        f'By-ref argument {arg_idx + 1} of {spec.canonical_name}() must be a '
                        f'{_type_name(arg_spec.val_type)} tag reference'
                    )
            else:
                if (
                    arg_spec.mode == 2
                    and arg_spec.val_type == TYPE_INT
                    and arg_expr.val_type == TYPE_REAL
                ):
                    # Empirically verified in InTouch 17.3:
                    # StringFromTime(HistTrend.ChartStart + HistTrend.ChartLength * 0.7500, 3)
                    # marshals a REAL expression into a mode=2 (long) slot with atype=3 (REAL).
                    coerced = arg_expr
                    atype = TYPE_REAL
                else:
                    coerced = self._coerce(
                        arg_expr,
                        arg_spec.val_type,
                        f'argument {arg_idx + 1} of {spec.canonical_name}()',
                    )
                    # Empirically verified in an application script: local INT passed by value
                    # carries atype=0x50 instead of 0x02.
                    if (
                        arg_expr.local_type_op is not None
                        and arg_expr.val_type == arg_spec.val_type
                        and arg_spec.val_type == TYPE_INT
                    ):
                        atype = arg_expr.local_type_op
                    else:
                        atype = arg_spec.atype
                s2.extend(struct.pack('<BHH', OP_EXTFN_ARG, arg_spec.mode, atype))
                s2.extend(coerced.s2)

        return _CompiledExpr(s2=bytes(s2), val_type=spec.ret_type)

    # ---- statement compilation ----

    def compile_script_root(self) -> bytes:
        s2_stmts = self._parse_stmt_list(stop_keywords=frozenset())
        self._emit_ws()
        nxt = self.tokens[self.idx]
        if nxt.kind != 'EOF':
            raise UnsupportedQuickScriptError(
                f'Unexpected token {nxt.text!r} at offset {nxt.pos}'
            )
        self.s1.append(OP_END)
        return s2_stmts + bytes([OP_END, OP_SCRIPT_HALT])

    def _parse_stmt_list(self, stop_keywords: frozenset[str]) -> bytes:
        out = bytearray()
        while True:
            tok = self._peek()
            if tok.kind == 'EOF':
                break
            if tok.kind == 'IDENT' and tok.text.casefold() in stop_keywords:
                break
            out.extend(self._parse_stmt())
        return bytes(out)

    def _parse_stmt(self) -> bytes:
        tok = self._peek()
        if tok.kind != 'IDENT':
            raise UnsupportedQuickScriptError(
                f'Expected statement at offset {tok.pos}, got {tok.text!r}'
            )
        low = tok.text.casefold()

        if low in _UNSUPPORTED_KEYWORDS:
            raise UnsupportedQuickScriptError(
                f'Unsupported QuickScript statement keyword {tok.text!r} at offset {tok.pos}'
            )
        if low == 'if':
            return self._parse_if_stmt()
        if low == 'for':
            return self._parse_for_stmt()
        if low == 'dim':
            return self._parse_dim_stmt()
        if low == 'call':
            return self._parse_call_stmt()
        if low == 'show':
            return self._parse_one_arg_stmt(OP_SHOW, 'Show')
        if low == 'hide':
            return self._parse_one_arg_stmt(OP_HIDE, 'Hide')
        if low == 'startapp':
            return self._parse_one_arg_stmt(OP_STARTAPP, 'StartApp')
        if low == 'hideself':
            self._advance()
            self.s1.append(OP_HIDESELF)
            self._expect_semi('HideSelf')
            return bytes([OP_HIDESELF])

        # Function call statement: FuncName(...);
        if self._peek_after(1).kind == 'LPAREN':
            fn_tok = self._advance()
            call_expr = self._parse_func_call(fn_tok)
            self._expect_semi(f'{fn_tok.text}() call')
            return call_expr.s2

        # Otherwise must be an assignment: (Local | Tag | Tag.DotField) = expr;
        return self._parse_assign_stmt()

    def _parse_one_arg_stmt(self, opcode: int, label: str) -> bytes:
        self._advance()
        self.s1.append(opcode)
        expr = self._parse_or()
        if expr.val_type != TYPE_MSG:
            raise UnsupportedQuickScriptError(
                f'{label} requires a Message/string expression, got {_type_name(expr.val_type)}'
            )
        self._expect_semi(label)
        return bytes([opcode]) + expr.s2

    def _parse_if_stmt(self) -> bytes:
        if_tok = self._advance()
        self.s1.append(OP_IF)
        cond = self._parse_or()
        cond_disc = self._require_discrete(cond, 'IF condition')
        self._expect_kw('then', OP_THEN, 'after IF condition')

        then_body = self._parse_stmt_list(stop_keywords=frozenset({'else', 'endif'})) + bytes([OP_END])
        else_body = b''

        nxt = self._peek()
        if nxt.kind == 'IDENT' and nxt.text.casefold() == 'else':
            self._advance()
            self.s1.append(OP_ELSE)
            else_body = self._parse_stmt_list(stop_keywords=frozenset({'endif'})) + bytes([OP_END])

        self._expect_kw('endif', OP_ENDIF, f'matching IF at offset {if_tok.pos}')
        self._expect_semi('ENDIF')

        else_off = len(then_body) if else_body else 0
        endif_off = len(then_body) + len(else_body)
        if endif_off > 0xFFFF:
            raise UnsupportedQuickScriptError(
                f'IF block at offset {if_tok.pos} exceeds 65535-byte P-code jump offset limit'
            )
        return bytes([OP_IF]) + cond_disc.s2 + struct.pack('<HH', else_off, endif_off) + then_body + else_body

    def _parse_for_stmt(self) -> bytes:
        # Verified S1 format: 0x42 <var> 0x05 <start_expr> 0x43 <end_expr> <body...> 0x45 0x09
        # Verified S2 format: 0x42 0x05 <lhs> <start_int> <end_int> 0x00 <u16 body_len> <body 0x08>
        for_tok = self._advance()  # FOR
        self.s1.append(OP_FOR)

        var_tok = self._advance()
        if var_tok.kind != 'IDENT':
            raise UnsupportedQuickScriptError(
                f'Expected loop counter variable after FOR at offset {var_tok.pos}, got {var_tok.text!r}'
            )
        low = var_tok.text.casefold()
        if low in _STMT_KEYWORDS or low in _UNSUPPORTED_KEYWORDS:
            raise UnsupportedQuickScriptError(
                f'Unexpected keyword {var_tok.text!r} as FOR loop counter at offset {var_tok.pos}'
            )
        if self._peek().kind == 'DOT':
            raise UnsupportedQuickScriptError(
                f'Dotfield loop counter on {var_tok.text!r} in FOR at offset {var_tok.pos} is not supported'
            )

        local = self.locals_by_name.get(low)
        if local is not None:
            if local.val_type != TYPE_INT:
                raise UnsupportedQuickScriptError(
                    f'FOR loop counter {var_tok.text!r} must be Integer, got {_type_name(local.val_type)} '
                    f'at offset {var_tok.pos}'
                )
            self.s1.extend(struct.pack('<BH', OP_LOCAL, local.index))
            self.s1.extend(var_tok.text.encode('cp1252') + b'\x00')
            lhs_s2 = struct.pack('<BBH', OP_LOCAL, local.type_op, local.index)
        else:
            tag = self._resolve_tag(var_tok.text, var_tok.pos)
            if tag.val_type != TYPE_INT:
                raise UnsupportedQuickScriptError(
                    f'FOR loop counter {tag.name!r} must be Integer, got '
                    f'{_type_name(tag.val_type) if tag.val_type is not None else tag.tag_type} at offset {var_tok.pos}'
                )
            self.s1.extend(struct.pack('<BH', OP_TAG, tag.tag_id))
            lhs_s2 = struct.pack('<BBH', OP_TAG, TYPE_INT, tag.tag_id)

        eq_tok = self._advance()
        if eq_tok.kind != 'OP' or eq_tok.text != '=':
            raise UnsupportedQuickScriptError(
                f'Expected "=" in FOR statement at offset {eq_tok.pos}, got {eq_tok.text!r}'
            )
        self.s1.append(OP_ASSIGN)

        start_expr = self._coerce(self._parse_or(), TYPE_INT, 'FOR start value')
        self._expect_kw('to', OP_TO, f'in FOR statement at offset {for_tok.pos}')
        end_expr = self._coerce(self._parse_or(), TYPE_INT, 'FOR end value')

        nxt = self._peek()
        if nxt.kind == 'IDENT' and nxt.text.casefold() == 'step':
            raise UnsupportedQuickScriptError(
                f'FOR ... STEP at offset {nxt.pos} has unverified Stream 2 P-code encoding'
            )

        body = self._parse_stmt_list(stop_keywords=frozenset({'next'})) + bytes([OP_END])
        self._expect_kw('next', OP_NEXT, f'matching FOR at offset {for_tok.pos}')
        self._expect_semi('NEXT')

        if len(body) > 0xFFFF:
            raise UnsupportedQuickScriptError(
                f'FOR loop body at offset {for_tok.pos} exceeds 65535-byte P-code length limit'
            )
        return (
            bytes([OP_FOR, OP_ASSIGN])
            + lhs_s2
            + start_expr.s2
            + end_expr.s2
            + bytes([0])
            + struct.pack('<H', len(body))
            + body
        )

    def _parse_dim_stmt(self) -> bytes:
        # Verified S1 format: 0x4C [ws_after_dim] [ws_after_var] [ws_after_as] <type_op> <name\0> [ws] 0x09
        # Verified S2 format: 0x4C <type_op> 0x0F <name\0>
        self._advance()  # DIM
        self.s1.append(OP_DIM)

        # Consume ws after DIM (emits first 0x07), then capture var name without emitting yet.
        self._emit_ws()
        var_tok = self.tokens[self.idx]
        if var_tok.kind != 'IDENT':
            raise UnsupportedQuickScriptError(
                f'Expected local variable name after DIM at offset {var_tok.pos}'
            )
        self.idx += 1
        var_low = var_tok.text.casefold()
        if var_low in _STMT_KEYWORDS or var_low in _UNSUPPORTED_KEYWORDS:
            raise UnsupportedQuickScriptError(
                f'Cannot declare local variable with reserved keyword name {var_tok.text!r}'
            )
        if var_low in self.locals_by_name:
            raise UnsupportedQuickScriptError(
                f'Duplicate DIM declaration for local variable {var_tok.text!r} at offset {var_tok.pos}'
            )
        if self._peek().kind == 'COMMA':
            raise UnsupportedQuickScriptError(
                f'Multi-variable DIM declaration at offset {var_tok.pos} is not supported'
            )

        # Consume ws after var name (emits second 0x07), then AS keyword (no S1 opcode).
        as_tok = self._advance()
        if as_tok.kind != 'IDENT' or as_tok.text.casefold() != 'as':
            raise UnsupportedQuickScriptError(
                f'Expected AS in DIM statement at offset {as_tok.pos}, got {as_tok.text!r}'
            )

        # Consume ws after AS (emits third 0x07), then type keyword.
        type_tok = self._advance()
        if type_tok.kind != 'IDENT' or type_tok.text.casefold() not in DIM_TYPE_OP:
            raise UnsupportedQuickScriptError(
                f'Unsupported DIM type {type_tok.text!r} at offset {type_tok.pos} '
                '(expected DISCRETE, INTEGER, REAL, or MESSAGE)'
            )
        type_op, val_type = DIM_TYPE_OP[type_tok.text.casefold()]

        local = _LocalVar(
            index=self.next_local_idx,
            type_op=type_op,
            val_type=val_type,
            name=var_tok.text,
        )
        self.locals_by_name[var_low] = local
        self.next_local_idx += 1

        name_b = var_tok.text.encode('cp1252') + b'\x00'
        self.s1.append(type_op)
        self.s1.extend(name_b)
        self._expect_semi('DIM declaration')

        return bytes([OP_DIM, type_op, OP_STR_LIT]) + name_b

    def _parse_call_stmt(self) -> bytes:
        # Verified 0-arg CALL:
        #   S1: 0x54 [0x07 ws]* <func_name\0> [0x07 ws] 0x0A [0x07 ws] 0x0B [0x07 ws] 0x09
        #   S2: 0x54 0x0F <func_name\0>
        call_tok = self._advance()  # CALL
        self.s1.append(OP_CALL)

        fn_tok = self._advance()  # emits ws_after_call into S1 before func name!
        if fn_tok.kind != 'IDENT':
            raise UnsupportedQuickScriptError(
                f'Expected QuickFunction name after CALL at offset {fn_tok.pos}'
            )
        fn_b = fn_tok.text.encode('cp1252') + b'\x00'
        self.s1.extend(fn_b)

        lp = self._advance()
        if lp.kind != 'LPAREN':
            raise UnsupportedQuickScriptError(
                f'Expected "(" after CALL {fn_tok.text} at offset {lp.pos}'
            )
        self.s1.append(OP_LPAREN)

        if self._peek().kind != 'RPAREN':
            raise UnsupportedQuickScriptError(
                f'CALL {fn_tok.text}(...) with arguments at offset {call_tok.pos} requires '
                'external QuickFunction parameter metadata and is not supported offline'
            )
        self._advance()  # ')'
        self.s1.append(OP_RPAREN)
        self._expect_semi(f'CALL {fn_tok.text}()')

        return bytes([OP_CALL, OP_STR_LIT]) + fn_b

    def _parse_assign_stmt(self) -> bytes:
        lhs_tok = self._advance()
        low = lhs_tok.text.casefold()
        if low in _STMT_KEYWORDS or low in _UNSUPPORTED_KEYWORDS:
            raise UnsupportedQuickScriptError(
                f'Unexpected keyword {lhs_tok.text!r} at start of statement (offset {lhs_tok.pos})'
            )

        local = self.locals_by_name.get(low)
        if local is not None:
            if self._peek().kind == 'DOT':
                raise UnsupportedQuickScriptError(
                    f'Dotfield assignment on local variable {lhs_tok.text!r} at offset {lhs_tok.pos} is not supported'
                )
            self.s1.extend(struct.pack('<BH', OP_LOCAL, local.index))
            self.s1.extend(lhs_tok.text.encode('cp1252') + b'\x00')
            lhs_s2 = struct.pack('<BBH', OP_LOCAL, local.type_op, local.index)
            target_type = local.val_type
            lhs_label = f'local {lhs_tok.text!r}'
        else:
            tag = self._resolve_tag(lhs_tok.text, lhs_tok.pos)
            if self._peek().kind == 'DOT':
                self._advance()  # '.'
                df_tok = self._advance()
                if df_tok.kind != 'IDENT':
                    raise UnsupportedQuickScriptError(
                        f'Expected dotfield name after "." at offset {df_tok.pos}'
                    )
                df_id, df_val_type = self._resolve_dotfield(tag, df_tok.text, df_tok.pos)
                self.s1.extend(struct.pack('<BHH', OP_DOT, tag.tag_id, df_id))
                lhs_s2 = struct.pack('<BBHH', OP_DOT, df_val_type, tag.tag_id, df_id)
                target_type = df_val_type
                lhs_label = f'{tag.name}.{df_tok.text}'
            else:
                if tag.val_type is None:
                    raise UnsupportedQuickScriptError(
                        f'Tag {tag.name!r} has unsupported tag type {tag.tag_type!r} at offset {lhs_tok.pos}'
                    )
                self.s1.extend(struct.pack('<BH', OP_TAG, tag.tag_id))
                lhs_s2 = struct.pack('<BBH', OP_TAG, tag.val_type, tag.tag_id)
                target_type = tag.val_type
                lhs_label = tag.name

        eq_tok = self._advance()
        if eq_tok.kind != 'OP' or eq_tok.text != '=':
            raise UnsupportedQuickScriptError(
                f'Expected "=" in assignment to {lhs_label} at offset {eq_tok.pos}, got {eq_tok.text!r}'
            )
        self.s1.append(OP_ASSIGN)

        rhs = self._parse_or()
        rhs_coerced = self._coerce(rhs, target_type, f'assignment to {lhs_label}')
        self._expect_semi(f'assignment to {lhs_label}')

        return bytes([OP_ASSIGN]) + lhs_s2 + rhs_coerced.s2


def _type_name(val_type: int) -> str:
    return {
        TYPE_VOID: 'Void',
        TYPE_DISC: 'Discrete',
        TYPE_INT: 'Integer',
        TYPE_REAL: 'Real',
        TYPE_MSG: 'Message',
    }.get(val_type, f'Type({val_type})')


# ------------------------------------------------------------------ public API


def compile_expression(
    source: str,
    tag_by_name: dict[str, dict[str, Any]],
    *,
    expected_type: Literal['discrete', 'integer', 'real', 'message'] | None = None,
) -> CompiledBytecode:
    """Compile an InTouch QuickScript expression into verified Stream 1 + Stream 2 bytecode.

    Args:
        source: QuickScript expression text (CP1252-encodable).
        tag_by_name: Tag dictionary from ``tagdb.read_tagname_x()['by_name']`` (or any
            ``{name: {'id': int, 'type': str, ...}}`` mapping).
        expected_type: Optional target type required by the enclosing animation link
            (e.g., ``'real'`` for Value Display Analog / Percent Fill / Analog Min-Max,
            which inserts WindowMaker's exact ``0x12`` Int->Real or ``0x15`` Disc->Real
            root cast). When ``None`` (default), emits the expression's natural type.

    Raises:
        UnsupportedQuickScriptError: If ``source`` contains an unknown tag, unverified
            dotfield, unverified function, unsupported operator/coercion, or syntax error.
    """
    exp_val_type: int | None = None
    if expected_type is not None:
        exp_val_type = _EXPECTED_TYPE_MAP.get(str(expected_type).casefold())
        if exp_val_type is None:
            raise UnsupportedQuickScriptError(
                f'Invalid expected_type {expected_type!r} '
                '(expected None, "discrete", "integer", "real", or "message")'
            )

    tags_ci = _normalize_tags(tag_by_name)
    compiler = _QuickScriptCompiler(source, tags_ci)
    s2 = compiler.compile_expression_root(exp_val_type)
    return CompiledBytecode(
        source=source,
        mode='expression',
        stream1=bytes(compiler.s1),
        stream2=s2,
        placeholders=[_EMPTY_PLACEHOLDER],
        tag_ids=sorted(compiler.tag_ids),
    )


def compile_script(
    source: str,
    tag_by_name: dict[str, dict[str, Any]],
    *,
    local_base_index: int = 0,
) -> CompiledBytecode:
    """Compile an InTouch QuickScript statement list into verified Stream 1 + Stream 2 bytecode.

    Supports empty / comment-only scripts, tag & verified dotfield assignments, local
    ``DIM`` variables (0-based in standalone/window scripts; pass ``local_base_index=1``
    for ``.nmd`` QuickFunctions where slot 0 is reserved by InTouch), nested
    ``IF ... THEN ... [ELSE ...] ENDIF;``, ``FOR ... TO ... NEXT;``, ``Show`` / ``Hide`` /
    ``HideSelf`` / ``StartApp``, 0-argument ``CALL``, and empirically verified native
    (``0x35``) & external DLL (``0x40``) built-in function calls.

    Raises:
        UnsupportedQuickScriptError: If ``source`` contains an unknown tag, unverified
            dotfield/function, unsupported construct, or syntax error.
    """
    if isinstance(local_base_index, bool) or not isinstance(local_base_index, int) or local_base_index < 0:
        raise UnsupportedQuickScriptError(f'local_base_index must be a non-negative integer, got {local_base_index!r}')
    tags_ci = _normalize_tags(tag_by_name)
    compiler = _QuickScriptCompiler(source, tags_ci, local_base_index=local_base_index)
    s2 = compiler.compile_script_root()
    return CompiledBytecode(
        source=source,
        mode='script',
        stream1=bytes(compiler.s1),
        stream2=s2,
        placeholders=[_EMPTY_PLACEHOLDER],
        tag_ids=sorted(compiler.tag_ids),
    )


def can_compile_expression(
    source: str,
    tag_by_name: dict[str, dict[str, Any]],
    *,
    expected_type: Literal['discrete', 'integer', 'real', 'message'] | None = None,
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` if ``source`` compiles as an expression, else ``(False, reason)``."""
    try:
        compile_expression(source, tag_by_name, expected_type=expected_type)
    except UnsupportedQuickScriptError as exc:
        return False, str(exc)
    return True, None


def can_compile_script(
    source: str,
    tag_by_name: dict[str, dict[str, Any]],
    *,
    local_base_index: int = 0,
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` if ``source`` compiles as a script, else ``(False, reason)``."""
    try:
        compile_script(source, tag_by_name, local_base_index=local_base_index)
    except UnsupportedQuickScriptError as exc:
        return False, str(exc)
    return True, None
