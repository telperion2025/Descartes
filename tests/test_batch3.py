# Copyright (c) 2026 Andrew Christison. MIT licence, see LICENSE.
"""Regression tests for Batch 3: persistence and formatting fidelity."""

import datetime
import struct

import pytest

from descartes import fmt, persist
from descartes.grid import Cell, Worksheet
from descartes.functions import Error


def _rec(opcode, payload=b""):
    return struct.pack("<HH", opcode, len(payload)) + payload


class TestFormattingFidelity:
    def test_wk1_special_date_styles_render(self):
        serial = fmt.date_to_lotus(datetime.date(2024, 1, 5))
        assert fmt.format_date(serial, "dd/mm") == "05/01"
        assert fmt.format_date(serial, "mm/yy") == "01/24"
        assert fmt.format_date(serial, "dd-mm-yy") == "05-01-24"

    def test_lotus_serial_60_is_not_serial_61(self):
        assert fmt.format_date(60) == "29-Feb-00"
        assert fmt.format_date(61) == "01-Mar-00"

    @pytest.mark.parametrize("code", [
        {"type": "general"},
        {"type": "fixed", "decimals": 3},
        {"type": "sci", "decimals": 1},
        {"type": "currency", "decimals": 2},
        {"type": "percent", "decimals": 0},
        {"type": "comma", "decimals": 2},
        {"type": "date", "style": "dd/mm"},
        {"type": "time", "style": "hh:mm"},
        {"type": "text"},
        {"type": "hidden"},
    ])
    def test_protection_survives_every_wk1_format_family(self, code):
        byte = fmt.fmt_to_wk1_byte(dict(code, protected=True))
        assert byte & 0x80
        back = fmt.wk1_byte_to_fmt(byte)
        assert back["type"] == code["type"]
        assert back["protected"] is True

    def test_special_general_and_default_bytes(self):
        assert fmt.wk1_byte_to_fmt(0x71) == {"type": "general"}
        assert fmt.wk1_byte_to_fmt(0x7F) is None

    def test_storage_numbers_are_lossless(self):
        value = 0.1 + 0.2
        assert fmt.general_number(value) == "0.3"  # display stays 1-2-3-like
        assert float(fmt.storage_number(value)) == value


class TestWk1Fidelity:
    def test_calc_mode_and_sheet_settings_roundtrip(self, tmp_path):
        path = tmp_path / "settings.wk1"
        ws = Worksheet("A")
        ws.set_entry(0, 0, "1")
        ws.recalc_mode = "manual"
        ws.protection = True
        ws.iterations = 7
        names = {"TOTAL": {"sheet": "A", "range": ((2, 3), (0, 1))}}

        persist.write_wk1(str(path), ws, None, names)
        records = dict(persist._wk1_records(path.read_bytes()))
        assert records[persist.WK1_CALCMODE] == b"\x00"  # Lotus: 0 = manual
        assert records[persist.WK1_PROTEC] == b"\x01"
        assert records[persist.WK1_CALCCOUNT] == b"\x07"
        assert b"TOTAL" in records[persist.WK1_NAME]

        data = persist.read_wk1(str(path))
        ws2 = data["sheets"]["A"]
        assert data["recalc_mode"] == "manual"
        assert data["iterations"] == 7
        assert ws2.recalc_mode == "manual"
        assert ws2.iterations == 7
        assert ws2.protection is True
        assert data["names"]["TOTAL"]["range"] == ((0, 1), (2, 3))

        ws.recalc_mode = "auto"
        persist.write_wk1(str(path), ws, None)
        records = dict(persist._wk1_records(path.read_bytes()))
        assert records[persist.WK1_CALCMODE] == b"\xff"  # Lotus: FF = automatic
        assert persist.read_wk1(str(path))["recalc_mode"] == "auto"

    def test_cell_protection_and_blank_records_roundtrip(self, tmp_path):
        path = tmp_path / "protected.wk1"
        ws = Worksheet("A")
        ws.protection = True
        cell = ws.set_entry(0, 0, "5")
        cell.fmt = {"type": "date", "style": "mm/yy"}
        cell.protected = True
        blank = ws.get_or_make(1, 1)
        blank.fmt = {"type": "fixed", "decimals": 2}
        blank.protected = True

        persist.write_wk1(str(path), ws)
        data = persist.read_wk1(str(path))
        ws2 = data["sheets"]["A"]

        cell2 = ws2.cell(0, 0)
        assert cell2.protected is True
        assert cell2.fmt == {"type": "date", "style": "mm/yy"}
        assert ws2.can_write(0, 0) is False

        blank2 = ws2.cell(1, 1)
        assert blank2 is not None and blank2.is_empty
        assert blank2.protected is True
        assert blank2.fmt == {"type": "fixed", "decimals": 2}

    def test_label_alignment_is_exported_from_align(self, tmp_path):
        path = tmp_path / "align.wk1"
        ws = Worksheet("A")
        cell = ws.set_entry(0, 0, "'hello")
        cell.align = "right"

        persist.write_wk1(str(path), ws)
        records = dict(persist._wk1_records(path.read_bytes()))
        assert records[persist.WK1_LABEL][5:6] == b'"'
        ws2 = persist.read_wk1(str(path))["sheets"]["A"]
        assert ws2.value_at(0, 0) == "hello"
        assert ws2.cell(0, 0).align == "right"

    def test_error_cached_doubles_roundtrip(self, tmp_path):
        path = tmp_path / "errors.wk1"
        ws = Worksheet("A")
        ws.cells[(0, 0)] = Cell(raw="@ERR()", kind="FORMULA", value=Error("ERR"))
        ws.cells[(1, 0)] = Cell(raw="@NA()", kind="FORMULA", value=Error("NA"))

        persist.write_wk1(str(path), ws)
        data = persist.read_wk1(str(path))
        ws2 = data["sheets"]["A"]
        assert ws2.raw_at(0, 0) == "+@ERR()"
        assert ws2.raw_at(1, 0) == "+@NA()"
        persist.attach_engine(ws2)
        assert isinstance(ws2.value_at(0, 0), Error)
        assert ws2.value_at(0, 0).code == "ERR"
        assert isinstance(ws2.value_at(1, 0), Error)
        assert ws2.value_at(1, 0).code == "NA"

    def test_unary_plus_token_is_a_no_op(self, tmp_path):
        path = tmp_path / "unary.wk1"
        tokens = b"\x05" + struct.pack("<h", 5) + b"\x17\x03"
        payload = struct.pack("<BHHdH", 0xFF, 0, 0, 5.0, len(tokens)) + tokens
        path.write_bytes(_rec(0x0000, b"\x06\x04") + _rec(0x0010, payload)
                         + _rec(0x0001))

        ws = persist.read_wk1(str(path))["sheets"]["A"]
        assert ws.raw_at(0, 0) == "+5"

    def test_malformed_string_token_falls_back_to_cached_value(self, tmp_path):
        path = tmp_path / "malformed.wk1"
        tokens = b"\x06abc"  # no terminating NUL
        payload = struct.pack("<BHHdH", 0xFF, 0, 0, 7.0, len(tokens)) + tokens
        path.write_bytes(_rec(0x0000, b"\x06\x04") + _rec(0x0010, payload)
                         + _rec(0x0001))

        ws = persist.read_wk1(str(path))["sheets"]["A"]
        assert ws.value_at(0, 0) == 7.0
        assert ws.cell(0, 0).kind == "NUMBER"


class TestDifAndTextFidelity:
    def test_dif_quotes_and_float_precision(self, tmp_path):
        path = tmp_path / "quotes.dif"
        ws = Worksheet("A")
        ws.set_entry(0, 0, '\'a"b')
        value = 0.1 + 0.2
        ws.set_entry(1, 0, repr(value))

        persist.write_dif(str(path), ws)
        ws2 = persist.read_dif(str(path))
        assert ws2.value_at(0, 0) == 'a"b'
        assert ws2.value_at(1, 0) == value

    @pytest.mark.parametrize("numbers_only", [False, True])
    def test_text_import_percent_and_precision(self, tmp_path, numbers_only):
        path = tmp_path / "numbers.txt"
        path.write_text("50%,0.30000000000000004,x\n")
        ws = persist.read_text_import(str(path), numbers_only=numbers_only)
        assert ws.value_at(0, 0) == 0.5
        assert ws.value_at(1, 0) == 0.30000000000000004
        if numbers_only:
            assert ws.cell(2, 0) is None
        else:
            assert ws.value_at(2, 0) == "x"


class TestVg1Fidelity:
    def test_library_load_restores_sheet_settings(self, tmp_path):
        path = tmp_path / "state.vg1"
        ws = Worksheet("A")
        ws.recalc_mode = "manual"
        ws.iterations = 5
        ws.protection = True
        ws.col_prefix = "'"

        persist.save_vg1(str(path), {"A": ws})
        data = persist.load_vg1(str(path))
        ws2 = data["sheets"]["A"]
        assert ws2.recalc_mode == "manual"
        assert ws2.iterations == 5
        assert ws2.protection is True
        assert ws2.col_prefix == "'"
        persist.attach_engine(ws2)
        assert ws2.recalc_mode == "manual"

    def test_nested_json_keys_are_deterministic(self, tmp_path):
        p1 = tmp_path / "one.vg1"
        p2 = tmp_path / "two.vg1"
        ws = Worksheet("A")
        persist.save_vg1(str(p1), {"A": ws},
                         graphs=[{"b": 1, "a": 2}],
                         print_settings={"z": 1, "a": 2})
        persist.save_vg1(str(p2), {"A": ws},
                         graphs=[{"a": 2, "b": 1}],
                         print_settings={"a": 2, "z": 1})
        assert p1.read_bytes() == p2.read_bytes()

    def test_save_without_sheets_uses_defaults(self, tmp_path):
        path = tmp_path / "empty.vg1"
        persist.save_vg1(str(path), {})
        data = persist.load_vg1(str(path))
        assert data["recalc_mode"] == "auto"
        assert data["iterations"] == 0


class TestAppPersistenceFidelity:
    def test_load_clears_stale_print_settings(self, make_app, tmp_path):
        from descartes import persist as app_persist
        from descartes.grid import Worksheet as AppWorksheet

        app, _ = make_app()
        app.print_settings["header"] = "STALE"
        path = tmp_path / "empty.vg1"
        app_persist.save_vg1(str(path), {"A": AppWorksheet("A")},
                             print_settings={"lines_page": 55})

        app.load_file(str(path))
        assert "header" not in app.print_settings
        assert app.print_settings["lines_page"] == 55

    def test_wk1_xtract_includes_range_names(self, make_app, tmp_path):
        from descartes import persist as app_persist

        app, _ = make_app()
        app.names["TOTAL"] = {"sheet": app.sheet.name,
                              "range": ((0, 0), (1, 0))}
        path = tmp_path / "named.wk1"
        app.cmd_xtract(str(path), ((0, 0), (1, 0)), "WK1")

        data = app_persist.read_wk1(str(path))
        assert data["names"]["TOTAL"]["range"] == ((0, 0), (1, 0))
