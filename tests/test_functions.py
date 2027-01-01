# Copyright (c) 2026 Andrew Christison. MIT licence, see LICENSE.
import math

import pytest

from descartes.engine import Engine
from descartes.functions import ERR, NA, Error, FUNCS
from descartes.grid import Worksheet, parse_address


def ev(formula):
    ws = Worksheet()
    ws.set_entry(0, 0, formula)
    eng = Engine(ws)
    eng.register_all()
    eng.recalc(force=True)
    return ws.value_at(0, 0)


def setup(entries):
    ws = Worksheet()
    for addr, raw in entries.items():
        c, r = parse_address(addr)
        ws.set_entry(c, r, raw)
    eng = Engine(ws)
    eng.register_all()
    eng.recalc(force=True)
    return ws


def val(ws, addr):
    c, r = parse_address(addr)
    return ws.value_at(c, r)


def test_registry_complete():
    expected = """SUM AVG COUNT MAX MIN STD VAR SQRT ROUND INT ABS EXP LN LOG PI SIN COS TAN
    ASIN ACOS ATAN MOD RAND IF HLOOKUP VLOOKUP INDEX CHOOSE ISERR ISNA ISNUMBER ISSTRING
    ERR NA LENGTH STRING VALUE LEFT RIGHT MID UPPER LOWER TRIM REPEAT CHAR CODE DATE
    DATEVALUE NOW TIME YEAR MONTH DAY TODAY FV PV NPV IRR TERM RATE PAYMENT""".split()
    missing = [n for n in expected if n not in FUNCS]
    assert not missing, f"missing @functions: {missing}"


class TestNumeric:
    def test_stats(self):
        ws = setup({"A1": "1", "A2": "2", "A3": "3", "B1": "@SUM(A1..A3)",
                    "B2": "@AVG(A1..A3)", "B3": "@COUNT(A1..A3)", "B4": "@MAX(A1..A3)",
                    "B5": "@MIN(A1..A3)", "B6": "@STD(A1..A3)", "B7": "@VAR(A1..A3)"})
        assert val(ws, "B1") == 6.0
        assert val(ws, "B2") == 2.0
        assert val(ws, "B3") == 3.0
        assert val(ws, "B4") == 3.0
        assert val(ws, "B5") == 1.0
        assert val(ws, "B6") == pytest.approx(1.0)
        assert val(ws, "B7") == pytest.approx(1.0)

    def test_scalar_args_use_range_implicit_intersection(self):
        ws = setup({"A1": "4", "A2": "9", "A3": "16",
                    "C1": "100", "C2": "0.09", "C3": "4",
                    "B1": "@SQRT(A1..A3)", "B2": "@ABS(A1..A3)",
                    "B3": "@ROUND(A1..A3,2)", "B4": "@PV(C1,C2,C3)"})
        assert val(ws, "B1") == 2.0   # row 1 intersects A1
        assert val(ws, "B2") == 9.0   # row 2 intersects A2
        assert val(ws, "B3") == 16.0  # row 3 intersects A3
        assert val(ws, "B4") == pytest.approx(100 * (1 - 1.09 ** -4) / 0.09)

    def test_statistics_propagate_errors(self):
        ws = setup({"A1": "1", "A2": "2", "A3": "+@ERR",
                    "B1": "@VAR(A1..A3)", "B2": "@STD(A1..A3)"})
        assert isinstance(val(ws, "B1"), Error)
        assert isinstance(val(ws, "B2"), Error)

    def test_scalar_text_arguments_are_strict(self):
        assert isinstance(ev('@SUM("12")'), Error)
        assert isinstance(ev('@AVG("12%")'), Error)
        assert isinstance(ev('@MAX("3")'), Error)

    def test_count_counts_nonblank_entries(self):
        ws = setup({"A1": "", "A2": "label", "A3": "+@ERR", "A4": "7",
                    "B1": "@COUNT(A1)", "B2": "@COUNT(A1..A4)"})
        assert val(ws, "B1") == 1.0
        assert val(ws, "B2") == 3.0

    def test_math(self):
        assert ev("@SQRT(16)") == 4.0
        assert ev("@ROUND(3.567,2)") == 3.57
        assert ev("@INT(-2.5)") == -3.0
        assert ev("@ABS(-3)") == 3.0
        assert ev("@EXP(0)") == 1.0
        assert ev("@LN(1)") == 0.0
        assert ev("@LOG(100)") == 2.0
        assert ev("@LOG(8,2)") == 3.0
        assert ev("@PI()") == pytest.approx(math.pi)
        assert ev("@SIN(0)") == 0.0
        assert ev("@COS(0)") == 1.0
        assert ev("@TAN(0)") == 0.0
        assert ev("@ASIN(1)") == pytest.approx(math.pi / 2)
        assert ev("@ACOS(1)") == 0.0
        assert ev("@ATAN(1)") == pytest.approx(math.pi / 4)
        assert ev("@MOD(7,3)") == 1.0
        assert 0 <= ev("@RAND") < 1
        assert isinstance(ev("@SQRT(-1)"), Error)
        assert isinstance(ev("@LN(0)"), Error)


class TestBlankComparison:
    def test_blank_compares_as_zero_or_empty_string(self):
        ws = setup({"B1": "+A1=0", "B2": '+A1=""', "B3": "+A1>0", "B4": "+A1<0"})
        assert val(ws, "B1") == 1.0
        assert val(ws, "B2") == 1.0
        assert val(ws, "B3") == 0.0
        assert val(ws, "B4") == 0.0


class TestLogic:
    def test_if(self):
        assert ev("@IF(1,10,20)") == 10.0
        assert ev("@IF(0,10,20)") == 20.0
        assert ev("@IF(2>1,\"yes\",\"no\")") == "yes"

    def test_is_functions(self):
        assert ev("@ISERR(1/0)") == 1.0
        assert ev("@ISERR(1)") == 0.0
        assert ev("@ISNA(@NA)") == 1.0
        assert ev("@ISNUMBER(5)") == 1.0
        assert ev("@ISSTRING(\"x\")") == 1.0
        assert isinstance(ev("@ERR"), Error)
        assert ev("@NA").code == "NA"

    def test_choose(self):
        assert ev("@CHOOSE(0,\"a\",\"b\",\"c\")") == "a"
        assert ev("@CHOOSE(2,\"a\",\"b\",\"c\")") == "c"
        assert isinstance(ev("@CHOOSE(3,\"a\",\"b\",\"c\")"), Error)
        assert isinstance(ev("@CHOOSE(-1,\"a\",\"b\",\"c\")"), Error)

    def test_lookup(self):
        ws = setup({"A1": "1", "B1": "10", "C1": "100",
                    "A2": "2", "B2": "20", "C2": "200",
                    "E1": "@VLOOKUP(2,A1..C2,0)", "E2": "@VLOOKUP(2,A1..C2,2)",
                    "E3": "@HLOOKUP(10,A1..C2,1)", "E4": "@INDEX(A1..C2,2,1)",
                    "E5": "@INDEX(A1..C2,3,0)", "E6": "@HLOOKUP(10,A1..C2,2)"})
        assert val(ws, "E1") == 2.0
        assert val(ws, "E2") == 200.0
        assert val(ws, "E3") == 20.0
        assert val(ws, "E4") == 200.0
        assert isinstance(val(ws, "E5"), Error)
        assert isinstance(val(ws, "E6"), Error)

    def test_lookup_key_errors_and_label_matching(self):
        ws = setup({"A1": "alpha", "B1": "1", "A2": "beta", "B2": "2",
                    "D1": "@VLOOKUP(@NA,A1..B2,1)",
                    "D2": '@VLOOKUP("zzz",A1..B2,1)'})
        assert val(ws, "D1").code == "NA"
        assert isinstance(val(ws, "D2"), Error)

    def test_if_condition_coercion(self):
        assert ev("@IF(@ERR,10,20)") == 20.0
        assert ev("@IF(@NA,10,20)") == 20.0
        assert ev('@IF("x",10,20)') == 20.0
        assert ev("@IF(2,10,20)") == 10.0


class TestString:
    def test_string_funcs(self):
        assert ev('@LENGTH("hello")') == 5.0
        assert ev('@STRING(3.14159,2)') == "3.14"
        assert ev('@VALUE("42")') == 42.0
        assert ev('@LEFT("hello",2)') == "he"
        assert ev('@RIGHT("hello",2)') == "lo"
        assert ev('@MID("hello",0,3)') == "hel"
        assert ev('@MID("hello",1,3)') == "ell"
        assert isinstance(ev('@MID("hello",-1,3)'), Error)
        assert ev('@UPPER("abc")') == "ABC"
        assert ev('@LOWER("ABC")') == "abc"
        assert ev('@TRIM("  a   b ")') == "a b"
        assert ev('@REPEAT("ab",3)') == "ababab"
        assert ev("@CHAR(65)") == "A"
        assert ev('@CODE("A")') == 65.0

    def test_value_parses_lotus_numeric_strings(self):
        assert ev('@VALUE("45 7/8")') == pytest.approx(45.875)
        assert ev('@VALUE("$32.85")') == pytest.approx(32.85)
        assert ev('@VALUE("85%")') == pytest.approx(0.85)
        assert ev('@VALUE("")') == 0.0

    def test_text_functions_propagate_errors(self):
        assert isinstance(ev("@LENGTH(@ERR)"), Error)
        assert isinstance(ev('@LENGTH(@NA)'), Error)
        assert isinstance(ev("@UPPER(@ERR)"), Error)
        assert isinstance(ev('@LEFT(@ERR,1)'), Error)


class TestDate:
    def test_date_serial(self):
        # 1900-01-01 = serial 1 (Lotus epoch)
        assert ev("@DATE(1900,1,1)") == 1.0
        # 1900-03-01 = serial 61 (includes fictitious 1900-02-29)
        assert ev("@DATE(1900,3,1)") == 61.0
        assert ev("@DATE(1900,2,29)") == 60.0
        assert ev('@DATEVALUE("02/29/1900")') == 60.0
        assert ev("@DATE(2024,1,1)") == ev("@DATEVALUE(\"01/01/2024\")")
        assert ev("@YEAR(@DATE(2024,6,15))") == 2024.0
        assert ev("@MONTH(@DATE(2024,6,15))") == 6.0
        assert ev("@DAY(@DATE(2024,6,15))") == 15.0
        assert ev("@YEAR(60)") == 1900.0
        assert ev("@MONTH(60)") == 2.0
        assert ev("@DAY(60)") == 29.0
        assert ev("@TIME(12,0,0)") == 0.5
        assert isinstance(ev("@TIME(24,0,0)"), Error)
        assert isinstance(ev("@TIME(12,60,0)"), Error)
        assert ev("@TODAY()") > 40000
        assert ev("@NOW()") > 40000


class TestFinancial:
    def test_pv_fv_payment(self):
        # 1-2-3 takes (payments/principal, interest, term) and returns a
        # positive value for positive cash flows.
        assert ev("@PV(50000,0.08,20)") == pytest.approx(490907.37, rel=1e-6)
        assert ev("@FV(2000,0.075,20)") == pytest.approx(86609.36, rel=1e-6)
        assert ev("@PAYMENT(8000,0.14/12,36)") == pytest.approx(273.421, rel=1e-3)

    def test_npv(self):
        ws = setup({"A1": "100", "A2": "200", "A3": "300", "B1": "@NPV(0.1,A1..A3)"})
        assert val(ws, "B1") == pytest.approx(100 / 1.1 + 200 / 1.21 + 300 / 1.331, rel=1e-6)

    def test_npv_propagates_errors(self):
        ws = setup({"A1": "100", "A2": "+@ERR", "A3": "300", "B1": "@NPV(0.1,A1..A3)"})
        assert isinstance(val(ws, "B1"), Error)

    def test_irr(self):
        ws = setup({"A1": "-1000", "A2": "400", "A3": "400", "A4": "400",
                    "B1": "@IRR(0.1,A1..A4)"})
        assert val(ws, "B1") == pytest.approx(0.0975, rel=1e-2)

    def test_irr_propagates_errors(self):
        ws = setup({"A1": "-1000", "A2": "+@NA", "A3": "400",
                    "B1": "@IRR(0.1,A1..A3)"})
        assert val(ws, "B1").code == "NA"

    def test_rate_term(self):
        assert ev("@RATE(18000,10000,60)") == pytest.approx(0.00984459, rel=1e-5)
        assert ev("@TERM(2000,0.075,100000)") == pytest.approx(21.54494, rel=1e-5)
