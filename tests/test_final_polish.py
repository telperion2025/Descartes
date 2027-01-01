# Copyright (c) 2026 Andrew Christison. MIT licence, see LICENSE.
"""Final polish: MENUBRANCH {KEY} tokens, FREQUENCY ascending-bin placement,
and range-area caps on expensive per-cell commands."""

import pytest

from conftest import make_app, press  # noqa: F401
from descartes.data_cmd import frequency
from descartes.engine import Engine
from descartes.grid import Worksheet, split_range
from descartes.macro import MacroError, MacroRunner


class TestMenuBranchKeys:
    def test_key_tokens_are_sent_as_keys(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "{GOTO C1}{MENUBRANCH B1}")
        app.sheet.set_entry(1, 0, "'{LEFT}{LEFT}")
        app.engine.register_all()
        MacroRunner(app).run_cell((0, 0))
        assert app.cur == (0, 0)          # C1 --LEFT--> B1 --LEFT--> A1

    def test_key_tokens_move_cursor(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "{GOTO C1}{MENUBRANCH B1}")
        app.sheet.set_entry(1, 0, "'{LEFT}")
        app.engine.register_all()
        MacroRunner(app).run_cell((0, 0))
        assert app.cur == (1, 0)          # C1 --LEFT--> B1

    def test_unknown_braces_sent_literally(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "{MENUBRANCH B1}")
        app.sheet.set_entry(1, 0, "'{FROB}x")
        app.engine.register_all()
        MacroRunner(app).run_cell((0, 0))
        # '{' is not a value/formula start -> LABEL entry with literal text
        assert app.mode == "LABEL"
        assert app.entry == "{FROB}x"

    def test_plain_text_still_works(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "{MENUBRANCH B1}")
        app.sheet.set_entry(1, 0, "'abc")
        app.engine.register_all()
        MacroRunner(app).run_cell((0, 0))
        assert app.mode == "LABEL" and app.entry == "abc"


class TestFrequencySortedBins:
    def test_duplicate_bins(self):
        ws = Worksheet("A")
        for i, v in enumerate([1, 2, 2, 3, 9]):
            ws.set_entry(0, i, str(v))
        ws.set_entry(3, 0, "2")
        ws.set_entry(3, 1, "2")           # duplicate bin value
        ws.set_entry(3, 2, "5")
        eng = Engine(ws)
        eng.register_all()
        eng.recalc(force=True)
        counts = frequency(ws, eng, split_range("A1..A5"), split_range("D1..D3"))
        # sorted bins [2,2,5]: (-inf,2]=3, (2,2]=0, (2,5]=1, overflow=1
        assert counts == [3, 0, 1, 1]


class TestRangeCaps:
    def test_copy_huge_range_rejected(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "1")
        app.cmd_copy(["A1..IV8192", "A1"], False)
        assert "too large" in app.error

    def test_copy_huge_destination_rejected(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "1")
        app.cmd_copy(["A1..A1", "A1..IV8192"], False)
        assert "too large" in app.error

    def test_print_huge_range_rejected(self, make_app, tmp_path):
        app, win = make_app()
        out = str(tmp_path / "big.txt")
        app.cmd_print("A1..IV8192", "file:" + out)
        assert "too large" in app.error
        import os
        assert not os.path.exists(out)

    def test_transpose_and_range_value_capped(self, make_app):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "1")
        app.cmd_transpose(split_range("A1..IV8192"), (0, 0))
        assert "too large" in app.error
        app.error = ""
        app.cmd_range_value(split_range("A1..IV8192"), (0, 0))
        assert "too large" in app.error

    def test_normal_sized_ops_still_work(self, make_app, tmp_path):
        app, win = make_app()
        app.sheet.set_entry(0, 0, "7")
        app.cmd_copy(["A1..B2", "D1"], False)
        assert app.sheet.value_at(3, 0) == 7.0
        app.error = ""
        out = str(tmp_path / "ok.txt")
        app.cmd_print("A1..B2", "file:" + out)
        assert "7" in open(out).read()
        assert "too large" not in app.error
