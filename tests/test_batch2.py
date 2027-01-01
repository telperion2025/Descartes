# Copyright (c) 2026 Andrew Christison. MIT licence, see LICENSE.
"""Regression tests for Batch 2: input decoding, overlapping writes, mouse/POINT
state, split panes, frozen titles, viewport restore, and protection."""

import json

from conftest import FakeWindow

from descartes.grid import split_range


class TestAltKeys:
    def test_alt_q_quits(self, fake_curses, make_app):
        from descartes.keys import clear_pending_events, read_event

        clear_pending_events()
        app, win = make_app()
        win.keys = [27, ord("q")]
        ev = read_event(win)
        assert ev.kind == "char" and ev.ch == "q"
        assert ev.name == "ALT+Q"
        app.handle(ev)
        assert not app.running
        clear_pending_events()

    def test_unknown_escape_bytes_are_reinjected(self, fake_curses):
        from descartes.keys import clear_pending_events, read_event

        clear_pending_events()
        win = FakeWindow()
        win.keys = [27, ord("["), ord("Z")]
        assert read_event(win).name == "ESC"
        second = read_event(win)
        third = read_event(win)
        assert second.kind == "char" and second.ch == "["
        assert third.kind == "char" and third.ch == "Z"
        clear_pending_events()

    def test_alt_special_key(self, fake_curses):
        from descartes.keys import clear_pending_events, read_event

        clear_pending_events()
        win = FakeWindow()
        win.keys = [27, 27, ord("["), ord("A")]
        ev = read_event(win)
        assert ev.kind == "key" and ev.name == "ALT+UP"
        clear_pending_events()


class TestOverlappingWrites:
    def test_copy_uses_source_snapshot(self, make_app):
        app, _ = make_app()
        for r, v in enumerate(["1", "2", "3"]):
            app.sheet.set_entry(0, r, v)
        app.engine.register_all()
        app.engine.recalc(force=True)
        app.cmd_copy(["A1..A3", "A2"], move=False)
        assert [app.sheet.value_at(0, r) for r in range(4)] == [1.0, 1.0, 2.0, 3.0]

    def test_transpose_uses_source_snapshot_and_bounds(self, make_app):
        app, _ = make_app()
        app.sheet.set_entry(0, 0, "1")
        app.sheet.set_entry(1, 0, "2")
        app.engine.register_all()
        app.engine.recalc(force=True)
        app.cmd_transpose(split_range("A1..B1"), (1, 0))
        assert app.sheet.value_at(1, 0) == 1.0
        assert app.sheet.value_at(1, 1) == 2.0

        app.cmd_transpose(split_range("A1..B1"), (255, 8191))
        assert app.sheet.cell(255, 8191) is not None
        assert app.sheet.cell(255, 8192) is None

    def test_range_value_uses_source_snapshot(self, make_app):
        app, _ = make_app()
        app.sheet.set_entry(0, 0, "1")
        app.sheet.set_entry(0, 1, "2")
        app.engine.register_all()
        app.engine.recalc(force=True)
        app.cmd_range_value(split_range("A1..A2"), (0, 1))
        assert [app.sheet.value_at(0, r) for r in range(3)] == [1.0, 1.0, 2.0]


class TestMouseState:
    def test_point_range_follows_gutter_click(self, make_app):
        from descartes.keys import KeyEvent, MouseEvent
        from descartes.screen import ROW_GRID0

        app, _ = make_app()
        app.enter_point()
        app.point_dot()
        app.handle(KeyEvent("mouse", mouse=MouseEvent(3, ROW_GRID0 + 2,
                                                      button=0, press=True)))
        assert app.cur == (0, 2)
        assert app.point_range == ((0, 0), (0, 2))

    def test_point_cell_click_submits_updated_range(self, make_app):
        from descartes.keys import KeyEvent, MouseEvent
        from descartes.screen import GUTTER_W, ROW_GRID0

        app, _ = make_app()
        app.prompt_chain([{"text": "Range:", "kind": "range"}], lambda ans: None)
        app.enter_point(for_prompt=0)
        app.point_dot()
        app.handle(KeyEvent("mouse", mouse=MouseEvent(GUTTER_W + 9, ROW_GRID0 + 1,
                                                      button=0, press=True)))
        assert app.entry == "A1..B2"

    def test_menu_click_truncates_deeper_frames(self, make_app):
        from descartes.keys import KeyEvent, MouseEvent

        app, _ = make_app()
        app.open_menu()
        for ch in ("W", "G", "R"):
            app.handle(KeyEvent("char", ch=ch))
        assert app.menu.depth == 4
        app.handle(KeyEvent("mouse", mouse=MouseEvent(3, 9, button=0, press=True)))
        assert app.menu.depth == 3
        assert [f[1] for f in app.menu.frames] == [0, 7, 0]

    def test_dialog_ignores_mouse(self, make_app):
        from descartes.keys import KeyEvent, MouseEvent
        from descartes.screen import ROW_CONTENT

        app, _ = make_app()
        app.prompt_chain([{"text": "Value:", "kind": "text"}], lambda ans: None)
        app.handle(KeyEvent("mouse", mouse=MouseEvent(10, 0, button=0, press=True)))
        assert app.mode == "DIALOG" and not app.menu.active

        app.handle(KeyEvent("mouse", mouse=MouseEvent(10, ROW_CONTENT, button=0,
                                                      press=True)))
        assert app.mode == "DIALOG"

    def test_wheel_release_does_not_scroll_twice(self, make_app):
        from descartes.keys import KeyEvent, MouseEvent

        app, _ = make_app()
        app.top = (0, 5)
        app.handle(KeyEvent("mouse", mouse=MouseEvent(10, 10, wheel_down=True,
                                                      press=True)))
        app.handle(KeyEvent("mouse", mouse=MouseEvent(10, 10, wheel_down=True,
                                                      press=False, release=True)))
        assert app.top[1] == 6


class TestPanesAndTitles:
    def test_scroll_uses_active_pane(self, make_app):
        app, _ = make_app()
        app.set_split("V")
        app.sync_windows = False
        app.active_pane = 1
        app.top2 = (0, 5)
        app.scroll(1)
        assert app.top2 == (0, 6)
        assert app.top == (0, 0)

    def test_ctrl_wheel_uses_active_pane(self, make_app):
        from descartes.keys import KeyEvent, MouseEvent

        app, _ = make_app()
        app.set_split("V")
        app.sync_windows = False
        app.active_pane = 1
        app.top = (5, 0)
        app.top2 = (9, 0)
        app.handle(KeyEvent("mouse", mouse=MouseEvent(10, 10, wheel_up=True,
                                                      modifiers={"ctrl"})))
        assert app.top2 == (8, 0)
        assert app.top == (5, 0)

    def test_frozen_titles_are_not_duplicated(self, make_app):
        app, _ = make_app()
        app.set_titles(((0, 0), (0, 1)))
        rows = app.visible_rows()
        assert rows[:3] == [0, 1, 2]
        assert len(rows) == len(set(rows))


class TestViewportRestore:
    def test_save_load_preserves_scroll_origins(self, make_app, tmp_path):
        app, _ = make_app()
        app.top = (0, 5000)
        app.top2 = (2, 5001)
        app.cur = (0, 5001)
        path = str(tmp_path / "v.vg1")
        app.cmd_save(path)
        loaded, _ = make_app()
        loaded.load_file(path)
        assert loaded.top == (0, 5000)
        assert loaded.top2 == (2, 5001)

    def test_legacy_file_scrolls_cursor_into_view(self, make_app, tmp_path):
        doc = {
            "format": "descartes-vg1", "version": 1,
            "sheets": {"A": {"cells": [], "columns": {}}},
            "names": {}, "recalc": {"mode": "auto", "iterations": 0},
            "cursor": [0, 5001], "graphs": [], "print": {}, "window": {},
        }
        path = tmp_path / "legacy.vg1"
        path.write_text(json.dumps(doc))
        app, _ = make_app()
        app.load_file(str(path))
        assert app.cur == (0, 5001)
        assert app.cur[1] in app.visible_rows()


class TestProtection:
    def _protect(self, app, addr, raw=None):
        from descartes.grid import parse_address

        c, r = parse_address(addr)
        if raw is not None:
            app.sheet.set_entry(c, r, raw)
        app.sheet.get_or_make(c, r).protected = True
        app.sheet.protection = True

    def test_range_erase_skips_protected_cells(self, make_app):
        app, _ = make_app()
        app.sheet.set_entry(0, 0, "1")
        app.sheet.set_entry(0, 1, "2")
        self._protect(app, "A2", "2")
        app.cmd_range_erase(split_range("A1..A2"))
        assert app.sheet.value_at(0, 0) is None
        assert app.sheet.value_at(0, 1) == 2.0

    def test_copy_skips_protected_destination(self, make_app):
        app, _ = make_app()
        app.sheet.set_entry(0, 0, "10")
        app.sheet.set_entry(0, 1, "20")
        self._protect(app, "B2", "keep")
        app.cmd_copy(["A1..A2", "B1"], move=False)
        assert app.sheet.value_at(1, 0) == 10.0
        assert app.sheet.value_at(1, 1) == "keep"

    def test_fill_skips_protected_cells(self, make_app):
        app, _ = make_app()
        self._protect(app, "A2", "keep")
        app.cmd_fill(["A1..A3", "1", "1", ""])
        assert app.sheet.value_at(0, 0) == 1.0
        assert app.sheet.value_at(0, 1) == "keep"
        assert app.sheet.value_at(0, 2) == 3.0

    def test_protected_blank_cell_stays_protected(self, make_app):
        app, _ = make_app()
        app.cmd_range_protect(split_range("A2..A2"), True)
        app.sheet.protection = True
        app.cmd_fill(["A1..A3", "1", "1", ""])
        assert app.sheet.value_at(0, 0) == 1.0
        assert app.sheet.value_at(0, 1) is None
        assert app.sheet.value_at(0, 2) == 3.0
