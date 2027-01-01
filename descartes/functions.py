# Copyright (c) 2026 Andrew Christison. MIT licence, see LICENSE.
"""@function registry for the formula engine.

Every function receives ``(args, ctx)`` where ``args`` is a list of evaluated
arguments (scalars, or range objects exposing ``.values()`` / ``.cells()``) and
``ctx`` provides ``ctx.val(col, row)`` plus the formula cell key ``ctx.fkey``.
"""

from __future__ import annotations

import datetime as _dt
import math
import random
import re

from . import fmt as _fmt


# ---------------------------------------------------------------------------
# Value model helpers
# ---------------------------------------------------------------------------

class Error:
    """A 1-2-3 error value: ERR or NA."""

    __slots__ = ("code",)
    _is_lotus_error = True   # duck-typing marker (survives module re-import)

    def __init__(self, code: str = "ERR"):
        self.code = code

    def __repr__(self):
        return self.code

    def __eq__(self, other):
        return isinstance(other, Error) and other.code == self.code

    def __hash__(self):
        return hash(("Error", self.code))


ERR = Error("ERR")
NA = Error("NA")


def iserr(v) -> bool:
    return isinstance(v, Error) and v.code == "ERR"


def isna(v) -> bool:
    return isinstance(v, Error) and v.code == "NA"


def iserror(v) -> bool:
    return isinstance(v, Error)


def propagate(args):
    """Return the first error found in args, else None (1-2-3 propagation)."""
    for a in args:
        if isinstance(a, Error):
            return a
        values = getattr(a, "values", None)
        if callable(values):
            for v in values():
                if isinstance(v, Error):
                    return v
    return None


def to_num(v):
    """Arithmetic coercion: blank -> 0, number -> float, text -> ERR."""
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, Error):
        return v
    return ERR


def to_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, Error):
        return v.code
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return _fmt.general_number(v)
    return str(v)


def flatten(args):
    """Flatten args to scalars; range args expand via .values(), blanks -> None."""
    out = []
    for a in args:
        values = getattr(a, "values", None)
        if callable(values):
            out.extend(values())
        else:
            out.append(a)
    return out


def numeric_values(args):
    """Numbers for statistical functions: from ranges, only real numbers count;
    direct scalar arguments are coerced strictly (text -> ERR)."""
    nums = []
    for a in args:
        values = getattr(a, "values", None)
        if callable(values):
            for v in values():
                if isinstance(v, bool):
                    continue
                if isinstance(v, (int, float)):
                    nums.append(float(v))
                # labels / blanks / errors inside ranges are ignored by 1-2-3
        else:
            if isinstance(a, Error):
                return a
            if a is None:
                continue
            if isinstance(a, bool):
                nums.append(1.0 if a else 0.0)
            elif isinstance(a, (int, float)):
                nums.append(float(a))
            else:
                return ERR
    return nums


def lotus_compare(a, b):
    """1-2-3 comparison order: numbers < text; text compared case-insensitively.

    Returns -1 / 0 / 1. Blank compares as 0 against numbers, "" against text.
    """
    if isinstance(a, Error):
        raise _Propagate(a)
    if isinstance(b, Error):
        raise _Propagate(b)
    if a is None and b is None:
        return 0
    a_num = isinstance(a, (int, float)) and not isinstance(a, bool)
    b_num = isinstance(b, (int, float)) and not isinstance(b, bool)
    if a is None:
        a_num = b_num
        a = 0.0 if b_num else ""
    if b is None:
        b_num = a_num
        b = 0.0 if a_num else ""
    if a_num and b_num:
        return -1 if a < b else (0 if a == b else 1)
    if a_num != b_num:
        return -1 if a_num else 1
    sa, sb = str(a).upper(), str(b).upper()
    return -1 if sa < sb else (0 if sa == sb else 1)


class _Propagate(Exception):
    def __init__(self, err):
        self.err = err


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

FUNCS: dict[str, callable] = {}


def func(name: str):
    def deco(fn):
        FUNCS[name.upper()] = fn
        return fn
    return deco


def call(name: str, args, ctx):
    fn = FUNCS.get(name.upper())
    if fn is None:
        return ERR
    try:
        return fn(args, ctx)
    except _Propagate as p:
        return p.err
    except (ZeroDivisionError, ValueError, OverflowError, IndexError, TypeError):
        return ERR


# ---------------------------------------------------------------------------
# Numeric / statistical
# ---------------------------------------------------------------------------

@func("SUM")
def _sum(args, ctx):
    e = propagate(args)
    if e:
        return e
    nums = numeric_values(args)
    if isinstance(nums, Error):
        return nums
    return math.fsum(nums)


@func("AVG")
def _avg(args, ctx):
    e = propagate(args)
    if e:
        return e
    nums = numeric_values(args)
    if isinstance(nums, Error):
        return nums
    if not nums:
        return ERR
    return math.fsum(nums) / len(nums)


@func("COUNT")
def _count(args, ctx):
    """Count nonblank entries; a single cell reference counts even when blank."""
    n = 0
    for a in args:
        if getattr(a, "_is_ref", False):
            n += 1  # structural cell reference, including a blank one
            continue
        values = getattr(a, "values", None)
        if callable(values):
            n += sum(1 for v in values() if v is not None)
        elif a is not None:
            n += 1
    return float(n)


@func("MAX")
def _max(args, ctx):
    e = propagate(args)
    if e:
        return e
    nums = numeric_values(args)
    if isinstance(nums, Error):
        return nums
    return max(nums) if nums else 0.0


@func("MIN")
def _min(args, ctx):
    e = propagate(args)
    if e:
        return e
    nums = numeric_values(args)
    if isinstance(nums, Error):
        return nums
    return min(nums) if nums else 0.0


@func("VAR")
def _var(args, ctx):
    e = propagate(args)
    if e:
        return e
    nums = numeric_values(args)
    if isinstance(nums, Error):
        return nums
    if len(nums) < 2:
        return ERR
    m = math.fsum(nums) / len(nums)
    return math.fsum((x - m) ** 2 for x in nums) / (len(nums) - 1)


@func("STD")
def _std(args, ctx):
    v = _var(args, ctx)
    if isinstance(v, Error):
        return v
    return math.sqrt(v)


@func("SQRT")
def _sqrt(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    if x < 0:
        return ERR
    return math.sqrt(x)


@func("ROUND")
def _round(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    n = num_arg(args[1], ctx) if len(args) > 1 else 0.0
    if isinstance(x, Error):
        return x
    if isinstance(n, Error):
        return n
    factor = 10.0 ** int(n)
    return math.floor(abs(x) * factor + 0.5) / factor * (1 if x >= 0 else -1)


@func("INT")
def _int(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    return float(math.floor(x))


@func("ABS")
def _abs(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    return abs(x)


@func("EXP")
def _exp(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    try:
        return math.exp(x)
    except OverflowError:
        return ERR


@func("LN")
def _ln(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    if x <= 0:
        return ERR
    return math.log(x)


@func("LOG")
def _log(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    base = num_arg(args[1], ctx) if len(args) > 1 else 10.0
    if isinstance(x, Error):
        return x
    if isinstance(base, Error):
        return base
    if x <= 0 or base <= 0 or base == 1:
        return ERR
    return math.log(x, base)


@func("PI")
def _pi(args, ctx):
    return math.pi


@func("SIN")
def _sin(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    return x if isinstance(x, Error) else math.sin(x)


@func("COS")
def _cos(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    return x if isinstance(x, Error) else math.cos(x)


@func("TAN")
def _tan(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    try:
        return math.tan(x)
    except ValueError:
        return ERR


@func("ASIN")
def _asin(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    if not -1 <= x <= 1:
        return ERR
    return math.asin(x)


@func("ACOS")
def _acos(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    if isinstance(x, Error):
        return x
    if not -1 <= x <= 1:
        return ERR
    return math.acos(x)


@func("ATAN")
def _atan(args, ctx):
    x = num_arg(args[0], ctx) if args else ERR
    return x if isinstance(x, Error) else math.atan(x)


@func("ATAN2")
def _atan2(args, ctx):
    y = num_arg(args[0], ctx) if args else ERR
    x = num_arg(args[1], ctx) if len(args) > 1 else ERR
    if isinstance(y, Error):
        return y
    if isinstance(x, Error):
        return x
    return math.atan2(y, x)


@func("MOD")
def _mod(args, ctx):
    a = num_arg(args[0], ctx) if args else ERR
    b = num_arg(args[1], ctx) if len(args) > 1 else ERR
    if isinstance(a, Error):
        return a
    if isinstance(b, Error):
        return b
    if b == 0:
        return ERR
    return a - b * math.floor(a / b)


@func("RAND")
def _rand(args, ctx):
    return random.random()


# ---------------------------------------------------------------------------
# Logic / lookup
# ---------------------------------------------------------------------------

def _is_range(v):
    return callable(getattr(v, "values", None))


@func("IF")
def _if(args, ctx):
    if not args:
        return ERR
    if condition_true(args[0], ctx):
        return _scalar(args[1], ctx) if len(args) > 1 else 0.0
    return _scalar(args[2], ctx) if len(args) > 2 else 0.0


def _scalar(v, ctx):
    if _is_range(v):
        return v.scalar(ctx)
    return v


def num_arg(v, ctx):
    """Numeric scalar argument: apply documented range implicit intersection."""
    return to_num(_scalar(v, ctx))


def text_arg(v, ctx):
    """Text scalar argument; errors ripple instead of being stringified."""
    v = _scalar(v, ctx)
    if isinstance(v, Error):
        return v
    return to_text(v)


def condition_true(v, ctx):
    """1-2-3 @IF condition: only nonzero numbers are true."""
    x = num_arg(v, ctx)
    return not isinstance(x, Error) and x != 0


def offset_arg(v, ctx, size):
    """Validate a zero-based offset in 0..size-1; ERR for anything else."""
    x = num_arg(v, ctx)
    if isinstance(x, Error):
        return x
    if x < 0 or x >= size or x != int(x):
        return ERR
    return int(x)


@func("HLOOKUP")
def _hlookup(args, ctx):
    if len(args) < 3:
        return ERR
    key = _scalar(args[0], ctx)
    rng = args[1]
    if not _is_range(rng):
        return ERR
    c1, r1, c2, r2 = rng.corners
    if isinstance(key, Error):
        return key
    row_off = offset_arg(args[2], ctx, r2 - r1 + 1)
    if isinstance(row_off, Error):
        return row_off
    # Exact match wins; approximate matching applies to numeric keys only.
    best = None
    for c in range(c1, c2 + 1):
        kv = ctx.val(c, r1)
        if kv is None:
            continue
        try:
            cmp = lotus_compare(key, kv)
        except _Propagate as p:
            return p.err
        if isinstance(key, str) and cmp != 0:
            continue
        if cmp == 0:
            best = c
            break
        if cmp > 0:
            best = c
    if best is None:
        return ERR
    return ctx.val(best, r1 + row_off)


@func("VLOOKUP")
def _vlookup(args, ctx):
    if len(args) < 3:
        return ERR
    key = _scalar(args[0], ctx)
    rng = args[1]
    if not _is_range(rng):
        return ERR
    c1, r1, c2, r2 = rng.corners
    if isinstance(key, Error):
        return key
    col_off = offset_arg(args[2], ctx, c2 - c1 + 1)
    if isinstance(col_off, Error):
        return col_off
    best = None
    for r in range(r1, r2 + 1):
        kv = ctx.val(c1, r)
        if kv is None:
            continue
        try:
            cmp = lotus_compare(key, kv)
        except _Propagate as p:
            return p.err
        if isinstance(key, str) and cmp != 0:
            continue
        if cmp == 0:
            best = r
            break
        if cmp > 0:
            best = r
    if best is None:
        return ERR
    return ctx.val(c1 + col_off, best)


@func("INDEX")
def _index(args, ctx):
    """@INDEX(range, column-offset, row-offset); both offsets are zero-based."""
    if not args:
        return ERR
    rng = args[0]
    if not _is_range(rng):
        return rng
    c1, r1, c2, r2 = rng.corners
    col = offset_arg(args[1], ctx, c2 - c1 + 1) if len(args) > 1 else 0
    row = offset_arg(args[2], ctx, r2 - r1 + 1) if len(args) > 2 else 0
    if isinstance(col, Error):
        return col
    if isinstance(row, Error):
        return row
    return ctx.val(c1 + col, r1 + row)


@func("CHOOSE")
def _choose(args, ctx):
    if len(args) < 2:
        return ERR
    i = offset_arg(args[0], ctx, len(args) - 1)
    if isinstance(i, Error):
        return i
    return _scalar(args[i + 1], ctx)


@func("ISERR")
def _iserr(args, ctx):
    v = _scalar(args[0], ctx) if args else None
    return 1.0 if iserr(v) else 0.0


@func("ISNA")
def _isna(args, ctx):
    v = _scalar(args[0], ctx) if args else None
    return 1.0 if isna(v) else 0.0


@func("ISNUMBER")
def _isnumber(args, ctx):
    v = _scalar(args[0], ctx) if args else None
    return 1.0 if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


@func("ISSTRING")
def _isstring(args, ctx):
    v = _scalar(args[0], ctx) if args else None
    return 1.0 if isinstance(v, str) else 0.0


@func("ERR")
def _err(args, ctx):
    return ERR


@func("NA")
def _na(args, ctx):
    return NA


# ---------------------------------------------------------------------------
# String / date
# ---------------------------------------------------------------------------

@func("LENGTH")
def _length(args, ctx):
    v = text_arg(args[0], ctx) if args else ""
    return v if isinstance(v, Error) else float(len(v))


@func("STRING")
def _string(args, ctx):
    if not args:
        return ERR
    v = num_arg(args[0], ctx)
    dec = num_arg(args[1], ctx) if len(args) > 1 else 2.0
    if isinstance(v, Error):
        return v
    if isinstance(dec, Error):
        return dec
    return f"{v:.{max(0, int(dec))}f}"


@func("VALUE")
def _value(args, ctx):
    v = _scalar(args[0], ctx) if args else None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if v is None:
        return 0.0
    if isinstance(v, Error):
        return v
    s = str(v).strip()
    if not s:
        return 0.0
    pct = s.endswith("%")
    if pct:
        s = s[:-1].strip()
    s = s.lstrip("$")
    mixed = re.fullmatch(r"([+-]?\d+)\s+(\d+)/(\d+)", s)
    if mixed:
        whole, num, den = mixed.groups()
        if int(den) == 0:
            return ERR
        sign = -1 if whole.startswith("-") else 1
        x = sign * (abs(int(whole)) + int(num) / int(den))
    else:
        try:
            x = float(s)
        except ValueError:
            return ERR
    if not math.isfinite(x):
        return ERR
    return x / 100.0 if pct else x


@func("LEFT")
def _left(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    if isinstance(s, Error):
        return s
    n = num_arg(args[1], ctx) if len(args) > 1 else 1.0
    if isinstance(n, Error):
        return n
    if n < 0:
        return ERR
    return s[:int(n)]


@func("RIGHT")
def _right(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    if isinstance(s, Error):
        return s
    n = num_arg(args[1], ctx) if len(args) > 1 else 1.0
    if isinstance(n, Error):
        return n
    if n < 0:
        return ERR
    n = int(n)
    return s[-n:] if n else ""


@func("MID")
def _mid(args, ctx):
    """The start-number is a zero-based character offset in 1-2-3."""
    if len(args) < 3:
        return ERR
    s = text_arg(args[0], ctx)
    if isinstance(s, Error):
        return s
    start = num_arg(args[1], ctx)
    length = num_arg(args[2], ctx)
    if isinstance(start, Error):
        return start
    if isinstance(length, Error):
        return length
    start, length = int(start), int(length)
    if start < 0 or length < 0:
        return ERR
    return s[start:start + length]


@func("UPPER")
def _upper(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    return s if isinstance(s, Error) else s.upper()


@func("LOWER")
def _lower(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    return s if isinstance(s, Error) else s.lower()


@func("TRIM")
def _trim(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    return s if isinstance(s, Error) else " ".join(s.split())


@func("FIND")
def _find(args, ctx):
    """@FIND(search, string[, start]): 1-based position, ERR if absent."""
    if len(args) < 2:
        return ERR
    needle = to_text(_scalar(args[0], ctx))
    hay = to_text(_scalar(args[1], ctx))
    start = int(to_num(args[2])) if len(args) > 2 else 1
    if start < 1:
        return ERR
    i = hay.find(needle, start - 1)
    return float(i + 1) if i >= 0 else ERR


@func("EXACT")
def _exact(args, ctx):
    if len(args) < 2:
        return ERR
    a = to_text(_scalar(args[0], ctx))
    b = to_text(_scalar(args[1], ctx))
    return 1.0 if a == b else 0.0


@func("PROPER")
def _proper(args, ctx):
    s = to_text(_scalar(args[0], ctx)) if args else ""
    return re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), s)


@func("CLEAN")
def _clean(args, ctx):
    s = to_text(_scalar(args[0], ctx)) if args else ""
    return "".join(ch for ch in s if ord(ch) >= 32 or ch in "\t")


@func("REPLACE")
def _replace(args, ctx):
    """@REPLACE(original, start, n, new): replace n chars at 1-based start."""
    if len(args) < 4:
        return ERR
    s = to_text(_scalar(args[0], ctx))
    start = int(to_num(args[1]))
    n = int(to_num(args[2]))
    new = to_text(_scalar(args[3], ctx))
    if start < 1 or n < 0:
        return ERR
    return s[:start - 1] + new + s[start - 1 + n:]


@func("REPEAT")
def _repeat(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    if isinstance(s, Error):
        return s
    n = num_arg(args[1], ctx) if len(args) > 1 else 0.0
    if isinstance(n, Error):
        return n
    n = int(n)
    if n < 0 or n > 4096:
        return ERR
    return s * n


@func("CHAR")
def _char(args, ctx):
    n = num_arg(args[0], ctx) if args else ERR
    if isinstance(n, Error):
        return n
    n = int(n)
    if not 0 <= n <= 255:
        return ERR
    return chr(n)


@func("CODE")
def _code(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    if isinstance(s, Error):
        return s
    if not s:
        return ERR
    return float(ord(s[0]))


def _int_args(args, ctx):
    """Truncated integer scalar args with range implicit intersection applied."""
    vals = [num_arg(a, ctx) for a in args]
    for v in vals:
        if isinstance(v, Error):
            return v
    try:
        return [int(v) for v in vals]
    except (ValueError, OverflowError):
        return ERR


def _date_parts(serial):
    """Calendar parts for a Lotus date serial, including fictitious serial 60."""
    n = int(serial)
    if n == 60:
        return 1900, 2, 29
    d = _fmt.lotus_to_date(serial)
    return d.year, d.month, d.day


@func("DATE")
def _date(args, ctx):
    if len(args) < 3:
        return ERR
    parts = _int_args(args[:3], ctx)
    if isinstance(parts, Error):
        return parts
    y, m, d = parts
    if y < 100:
        y += 1900
    if (y, m, d) == (1900, 2, 29):
        return 60.0    # the historical fictitious leap day, serial 60
    try:
        return float(_fmt.date_to_lotus(_dt.date(y, m, d)))
    except ValueError:
        return ERR


@func("DATEVALUE")
def _datevalue(args, ctx):
    s = text_arg(args[0], ctx) if args else ""
    if isinstance(s, Error):
        return s
    s = s.strip()
    if re.fullmatch(r"(?i)(?:0?2/29/1900|29-?feb-?1900|1900-0?2-29)", s):
        return 60.0
    for fmtstr in ("%m/%d/%Y", "%m/%d/%y", "%d-%b-%Y", "%d-%b-%y",
                   "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%m-%d-%Y"):
        try:
            d = _dt.datetime.strptime(s.upper() if "-" in fmtstr and "b" in fmtstr else s, fmtstr)
            return float(_fmt.date_to_lotus(d.date()))
        except ValueError:
            continue
    return ERR


@func("NOW")
def _now(args, ctx):
    return _fmt.datetime_to_serial(_dt.datetime.now())


@func("TODAY")
def _today(args, ctx):
    return float(_fmt.date_to_lotus(_dt.date.today()))


@func("TIME")
def _time(args, ctx):
    if len(args) < 3:
        return ERR
    parts = _int_args(args[:3], ctx)
    if isinstance(parts, Error):
        return parts
    h, m, s = parts
    if not 0 <= h <= 23 or not 0 <= m <= 59 or not 0 <= s <= 59:
        return ERR
    return (h * 3600 + m * 60 + s) / 86400.0


def _date_extract(args, ctx, index):
    v = num_arg(args[0], ctx) if args else ERR
    if isinstance(v, Error):
        return v
    try:
        parts = _date_parts(v)
    except (ValueError, OverflowError):
        return ERR
    return float(parts[index])


@func("YEAR")
def _year(args, ctx):
    return _date_extract(args, ctx, 0)


@func("MONTH")
def _month(args, ctx):
    return _date_extract(args, ctx, 1)


@func("DAY")
def _day(args, ctx):
    return _date_extract(args, ctx, 2)


@func("HOUR")
def _hour(args, ctx):
    v = num_arg(args[0], ctx) if args else ERR
    if isinstance(v, Error):
        return v
    return float(_fmt.serial_to_datetime(v).hour)


@func("MINUTE")
def _minute(args, ctx):
    v = num_arg(args[0], ctx) if args else ERR
    if isinstance(v, Error):
        return v
    return float(_fmt.serial_to_datetime(v).minute)


@func("SECOND")
def _second(args, ctx):
    v = num_arg(args[0], ctx) if args else ERR
    if isinstance(v, Error):
        return v
    return float(_fmt.serial_to_datetime(v).second)


# ---------------------------------------------------------------------------
# Financial
# ---------------------------------------------------------------------------

def _money_args(args, ctx, count):
    """Numeric financial arguments with range implicit intersection applied."""
    vals = [num_arg(a, ctx) for a in args[:count]]
    for v in vals:
        if isinstance(v, Error):
            return v
    return vals


@func("PV")
def _pv(args, ctx):
    """@PV(payments, interest, term): present value of an annuity."""
    if len(args) < 3:
        return ERR
    vals = _money_args(args, ctx, 3)
    if isinstance(vals, Error):
        return vals
    pmt, rate, nper = vals
    if rate <= -1 or nper == 0:
        return ERR
    if rate == 0:
        return pmt * nper
    return pmt * (1 - (1 + rate) ** -nper) / rate


@func("FV")
def _fv(args, ctx):
    """@FV(payments, interest, term): future value of an annuity."""
    if len(args) < 3:
        return ERR
    vals = _money_args(args, ctx, 3)
    if isinstance(vals, Error):
        return vals
    pmt, rate, nper = vals
    if rate <= -1:
        return ERR
    if rate == 0:
        return pmt * nper
    return pmt * ((1 + rate) ** nper - 1) / rate


@func("PAYMENT")
def _payment(args, ctx):
    """@PAYMENT(principal, interest, term[, future-value])."""
    if len(args) < 3:
        return ERR
    vals = _money_args(args, ctx, 3)
    if isinstance(vals, Error):
        return vals
    pv, rate, nper = vals
    fv = num_arg(args[3], ctx) if len(args) > 3 else 0.0
    if isinstance(fv, Error):
        return fv
    if rate <= -1 or nper == 0:
        return ERR
    if rate == 0:
        return (pv + fv) / nper
    growth = (1 + rate) ** nper
    return (pv * growth + fv) * rate / (growth - 1)


@func("NPV")
def _npv(args, ctx):
    if not args:
        return ERR
    e = propagate(args)
    if e:
        return e
    rate = num_arg(args[0], ctx)
    if isinstance(rate, Error):
        return rate
    flows = numeric_values(args[1:])
    if isinstance(flows, Error):
        return flows
    if rate <= -1:
        return ERR
    return math.fsum(x / (1 + rate) ** n for n, x in enumerate(flows, 1))


@func("IRR")
def _irr(args, ctx):
    """@IRR(guess, cash-flows): Newton iteration seeded by the guess."""
    if len(args) < 2:
        return ERR
    guess = num_arg(args[0], ctx)
    if isinstance(guess, Error):
        return guess
    if guess <= -1:
        return ERR
    e = propagate(args[1:])
    if e:
        return e
    flows = numeric_values(args[1:])
    if isinstance(flows, Error) or len(flows) < 2:
        return ERR

    def npv(r):
        return math.fsum(cf / (1 + r) ** i for i, cf in enumerate(flows))

    r = guess
    for _ in range(100):
        f = npv(r)
        if abs(f) < 1e-10:
            return r
        df = math.fsum(-i * cf / (1 + r) ** (i + 1)
                       for i, cf in enumerate(flows) if i)
        if df == 0 or not math.isfinite(df):
            break
        nxt = r - f / df
        if nxt <= -1 or not math.isfinite(nxt):
            break
        if abs(nxt - r) < 1e-12:
            return nxt
        r = nxt

    lo, hi = -0.9999, 10.0
    flo, fhi = npv(lo), npv(hi)
    if flo * fhi > 0:
        return ERR
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = npv(mid)
        if abs(fm) < 1e-10:
            return mid
        if flo * fm < 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


@func("TERM")
def _term(args, ctx):
    """@TERM(payments, interest, future-value): annuity periods."""
    if len(args) < 3:
        return ERR
    vals = _money_args(args, ctx, 3)
    if isinstance(vals, Error):
        return vals
    pmt, rate, fv = vals
    if rate <= -1 or pmt == 0:
        return ERR
    if rate == 0:
        return fv / pmt
    base = 1 + fv * rate / pmt
    if base <= 0:
        return ERR
    return math.log(base) / math.log(1 + rate)


@func("RATE")
def _rate(args, ctx):
    """@RATE(future-value, present-value, term): compound growth rate."""
    if len(args) < 3:
        return ERR
    vals = _money_args(args, ctx, 3)
    if isinstance(vals, Error):
        return vals
    fv, pv, nper = vals
    if pv == 0 or nper == 0:
        return ERR
    ratio = fv / pv
    if ratio <= 0:
        return ERR
    return ratio ** (1 / nper) - 1


# ---------------------------------------------------------------------------
# Misc database helpers used by data_cmd (exposed for @functions parity)
# ---------------------------------------------------------------------------

@func("CELL")
def _cell_fn(args, ctx):
    from .grid import col_letters, format_address
    attr = to_text(_scalar(args[0], ctx)).upper() if args else ""
    ref = args[1] if len(args) > 1 else None
    if getattr(ref, "_is_ref", False):
        c, r = ref.c, ref.r
    else:
        c, r = ctx.fkey
    cell = ctx.engine.sheet.cell(c, r)
    kind = cell.kind if cell is not None else "EMPTY"
    if attr == "ADDRESS":
        return format_address(c, r)
    if attr == "ROW":
        return float(r + 1)
    if attr == "COL":
        return col_letters(c)
    if attr == "TYPE":
        return {"LABEL": "label", "NUMBER": "number", "FORMULA": "formula",
                "EMPTY": "empty"}.get(kind, "empty")
    if attr == "CONTENTS":
        return cell.raw if cell is not None and cell.raw is not None else ""
    if attr == "PREFIX":
        if cell is not None and cell.raw and cell.raw[0] in "'^\"":
            return cell.raw[0]
        return ctx.engine.sheet.label_prefix if kind == "LABEL" else ""
    if attr == "PROTECT":
        return "protected" if (cell is not None and cell.protected) else "unprotected"
    if attr == "WIDTH":
        return float(ctx.engine.sheet.col_width(c))
    if attr == "FORMAT":
        f = cell.fmt if cell is not None else None
        return (f or {}).get("type", "general")
    return ERR


@func("S")
def _s_fn(args, ctx):
    if not args:
        return ERR
    v = _scalar(args[0], ctx)
    if isinstance(v, Error):
        return v
    return v if isinstance(v, str) else ""


@func("N")
def _n_fn(args, ctx):
    if not args:
        return ERR
    v = _scalar(args[0], ctx)
    if isinstance(v, Error):
        return v
    if v is None or isinstance(v, str):
        return 0.0
    return float(v)


@func("CELLPOINTER")
def _cellpointer_fn(args, ctx):
    return _cell_fn(list(args), ctx)


@func("COLS")
def _cols(args, ctx):
    rng = args[0] if args else None
    if callable(getattr(rng, "values", None)):
        c1, r1, c2, r2 = rng.corners
        return float(c2 - c1 + 1)
    return 1.0


@func("ROWS")
def _rows(args, ctx):
    rng = args[0] if args else None
    if callable(getattr(rng, "values", None)):
        c1, r1, c2, r2 = rng.corners
        return float(r2 - r1 + 1)
    return 1.0
