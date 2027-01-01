# Copyright (c) 2026 Andrew Christison. MIT licence, see LICENSE.
"""Main loop and mode state machine.

Modes: READY -> VALUE/LABEL (typing) -> EDIT (F2) -> POINT -> MENU -> DIALOG
-> ERROR (plus GRAPH / SYSTEM / HELP overlays). Transitions follow the table
in spec section 7.
"""

from __future__ import annotations

import os
import subprocess
import time

from . import data_cmd
from . import fmt as _fmt
from . import graph as _graph
from . import macro as _macro
from . import persist
from .engine import (Engine, FormulaSyntaxError, adjust_refs, narrow_sheets,
                     parse, serialize, span_names, shift_raw)
from .grid import (EMPTY, FORMULA, LABEL, MAX_COLS, MAX_ROWS, NUMBER, Worksheet,
                   classify_entry, col_letters, format_address, format_range,
                   is_valid_name, normalize_corners, parse_address, range_cells,
                   split_range, split_range_any, VALUE_START)
from .graph import GraphDef
from .keys import MouseParser, RawReader, read_event
from .menus import MENU_TREE, TOP_LABELS, MenuState
from .screen import (GUTTER_W, MIN_H, MIN_W, ROW_CONTENT, ROW_CONTROL,
                     ROW_ERROR, ROW_GRID0, ROW_GRID1, ROW_HEADERS,
                     ROW_INDICATOR, ROW_MENUBAR, ROW_MESSAGE, Screen,
                     TerminalTooSmall)

HELP_TEXT = [
    "Descartes 1-2-3 - function keys",
    "",
    "  F1  this help screen",
    "  F2  edit the current cell",
    "  F9  recalculate (force)",
    "  F10 open the menu tree (same as /)",
    "",
    "  Arrows / PgUp / PgDn / Home / End  move the cell cursor",
    "  Enter                              commit entry / move down",
    "  Esc                                cancel entry or command",
    "  Backspace                          back out of a prompt / delete char",
    "  ~                                  jump to A1",
    "  /                                  open the slash menu",
    "",
    "  In POINT mode: . anchors/extends a range, Enter submits, Esc cancels.",
    "",
    "  Mouse: click cell = move cursor, double-click = edit (F2),",
    "  click menu bar = open dropdown, wheel = scroll.",
]

READY, VALUE, LABEL, EDIT, POINT, MENU, DIALOG, ERROR = (
    "READY", "VALUE", "LABEL", "EDIT", "POINT", "MENU", "DIALOG", "ERROR")
GRAPH, SYSTEM, HELP = "GRAPH", "SYSTEM", "HELP"

# Safety cap for per-cell commands (/COPY /PRINT /TRANSPOSE /RANGE VALUE):
# refuse ranges whose area exceeds this many cells instead of hanging.
MAX_CMD_RANGE_CELLS = 1_000_000

_FORMAT_KINDS = {
    "FIXED": {"type": "fixed", "decimals": 2},
    "SCIENTIFIC": {"type": "sci", "decimals": 2},
    "CURRENCY": {"type": "currency", "decimals": 2},
    "PERCENT": {"type": "percent", "decimals": 0},
    "COMMA": {"type": "comma", "decimals": 2},
    "GENERAL": None,
    "TEXT": {"type": "text"},
    "DATE": {"type": "date", "style": "dd-mmm-yy"},
    "TIME": {"type": "time", "style": "hh:mm:ss"},
    "HIDDEN": {"type": "hidden"},
}
_FORMAT_CHOICES = ["FIXED", "SCIENTIFIC", "CURRENCY", "PERCENT", "COMMA", "GENERAL",
                   "TEXT", "DATE", "TIME", "HIDDEN"]


class Prompt:
    """A prompt chain: list of prompt specs; on Enter each answer is validated
    and the chain advances; Esc cancels the whole chain; Backspace goes back."""

    def __init__(self, specs, on_done):
        self.specs = specs
        self.on_done = on_done
        self.idx = 0
        self.answers: list[str] = []

    @property
    def current(self):
        return self.specs[self.idx] if self.idx < len(self.specs) else None

    def validate(self, text):
        spec = self.current
        kind = spec.get("kind", "text")
        if kind == "range":
            try:
                split_range_any(text)
                return True, ""
            except ValueError as e:
                return False, str(e)
        if kind == "cell":
            try:
                parse_address(text)
                return True, ""
            except ValueError as e:
                return False, str(e)
        if kind == "number":
            try:
                float(text.replace("%", ""))
                return True, ""
            except ValueError:
                return False, "not a number"
        if kind == "choice":
            return (text.upper() in spec.get("choices", []),
                    "choose one of " + "/".join(spec.get("choices", [])))
        return True, ""


class App:
    def __init__(self, stdscr, filepath: str | None = None):
        self.stdscr = stdscr
        self.screen = Screen(stdscr)
        self.sheets: dict[str, Worksheet] = {}
        self.sheet_order: list[str] = []
        self.active = "A"
        self.engines: dict[str, Engine] = {}
        self.xdeps: dict = {}
        self._add_sheet("A", active=True)
        self.mode = READY
        self.cur = (0, 0)
        self.top = (0, 0)
        self.entry = ""
        self.entry_pos = 0
        self.point_anchor = None
        self.point_range = None
        self.point_for_prompt = None
        self.menu = MenuState()
        self.prompt: Prompt | None = None
        self.prompt_text = ""
        self.message = ""
        self.error = ""
        self.names: dict = {}
        self.graph = GraphDef()
        self.graph_lines: list[str] = []
        self.filepath = filepath
        self.split = None            # None | 'H' | 'V'
        self.top2 = (0, 0)
        self.sync_windows = True
        self.active_pane = 0
        self.titles = (0, 0)         # (ncols, nrows) frozen
        self.print_settings = {"lines_page": 66, "margins": (4, 4, 2, 2),
                               "borders": False, "header": ""}
        self.system_lines: list[str] = []
        self.system_scroll = 0
        self.caps = False
        self.numlock = False
        self.scroll_lock = False
        self.overwrite = False
        self.running = True
        self.last_click = (0.0, -1, -1, 0)   # time, x, y, count
        self.mouse_parser = MouseParser()
        self.sel_range = None
        self._drag_anchor = None
        self._resize_col = None
        self.input_range = None
        self.macro_wait = None
        self.sort_state = {"range": None, "keys": []}
        self.query_state = {"input": None, "criterion": None, "output": None,
                            "unique": False}
        self._actions = {}
        self._build_actions()
        if filepath:
            self.load_file(filepath)

    # ------------------------------------------------------------------
    # multi-sheet workbook model
    # ------------------------------------------------------------------

    @property
    def sheet(self) -> Worksheet:
        return self.sheets[self.active]

    @property
    def engine(self) -> Engine:
        return self.engines[self.active]

    def _add_sheet(self, name, ws=None, active=False):
        if ws is None:
            ws = Worksheet(name)
        self.sheets[name] = ws
        self.sheet_order.append(name)
        eng = Engine(ws)
        eng.wb = self
        self.engines[name] = eng
        if active:
            self.active = name
        return ws

    def span(self, s1, s2):
        s1, s2 = s1.upper(), s2.upper()
        if s1 not in self.sheets:
            return [s1]
        if s2 not in self.sheets:
            return [s1]
        i, j = self.sheet_order.index(s1), self.sheet_order.index(s2)
        if i > j:
            i, j = j, i
        return self.sheet_order[i:j + 1]

    def switch_sheet(self, delta):
        i = self.sheet_order.index(self.active)
        self.active = self.sheet_order[(i + delta) % len(self.sheet_order)]
        self.message_msg(f"Sheet {self.active}")

    def cmd_insert_sheet(self):
        i = 0
        while col_letters(i) in self.sheets:
            i += 1
        name = col_letters(i)
        ws = Worksheet(name)
        self.sheets[name] = ws
        eng = Engine(ws)
        eng.wb = self
        self.engines[name] = eng
        pos = self.sheet_order.index(self.active)
        self.sheet_order.insert(pos + 1, name)
        self.active = name
        self._rebuild_xdeps()
        self.message_msg(f"Inserted sheet {name}")

    def cmd_delete_sheet(self, name):
        name = name.upper()
        if name not in self.sheets:
            self.error_msg(f"No sheet {name}")
            return
        if len(self.sheets) == 1:
            self.error_msg("Cannot delete the last sheet")
            return
        order = list(self.sheet_order)
        for sn, ws in self.sheets.items():
            for key, cell in list(ws.cells.items()):
                if cell.kind == FORMULA and cell.raw and "!" in cell.raw:
                    try:
                        ast = parse(cell.raw)
                    except FormulaSyntaxError:
                        continue
                    new = narrow_sheets(ast, name, order, sn)
                    cell.raw = "+" + serialize(new)
        for n, entry in list(self.names.items()):
            sheets = entry.get("sheets")
            if sheets:
                rest = [s for s in span_names(sheets[0], sheets[1], order) if s != name]
                if not rest:
                    del self.names[n]
                elif len(rest) == 1:
                    entry["sheet"] = rest[0]
                    del entry["sheets"]
                else:
                    entry["sheets"] = [rest[0], rest[-1]]
        del self.sheets[name]
        del self.engines[name]
        self.sheet_order.remove(name)
        self.names = {n: v for n, v in self.names.items() if v.get("sheet") != name}
        if self.active == name:
            self.active = self.sheet_order[0]
        self._register_all()
        self._rebuild_xdeps()
        self._recalc(force=True)
        self.message_msg(f"Deleted sheet {name}")

    def _rebuild_xdeps(self):
        xd: dict = {}
        fkeys = [(sn, k) for sn, eng in self.engines.items() for k in eng.formulas]
        for sname, eng in self.engines.items():
            for key, comp in eng.formulas.items():
                for (s1, s2, c, r) in comp.xrefs:
                    for sn in self.span(s1, s2):
                        xd.setdefault((sn, c, r), set()).add((sname, key))
                for (s1, s2, c1, c2) in comp.xranges:
                    area = (c2[0] - c1[0] + 1) * (c2[1] - c1[1] + 1)
                    for sn in self.span(s1, s2):
                        if area <= 65536:
                            for c, r in range_cells(c1, c2):
                                xd.setdefault((sn, c, r), set()).add((sname, key))
                        else:
                            for (fs, fk) in fkeys:
                                if fs == sn and c1[0] <= fk[0] <= c2[0] and c1[1] <= fk[1] <= c2[1]:
                                    xd.setdefault((sn, fk[0], fk[1]), set()).add((sname, key))
        self.xdeps = xd

    def _touch(self, sheet, key):
        eng = self.engines.get(sheet)
        if eng is not None:
            eng.mark_dirty(key)
        for (fs, fk) in self.xdeps.get((sheet, key[0], key[1]), ()):
            feng = self.engines.get(fs)
            if feng is not None and fk in feng.formulas:
                feng.mark_dirty(fk)

    def _register_all(self):
        for eng in self.engines.values():
            eng.register_all()
        self._rebuild_xdeps()

    def _recalc(self, force=False):
        if any(eng._graph_stale for eng in self.engines.values()):
            self._rebuild_xdeps()
        for _ in range(max(1, len(self.engines))):
            for eng in self.engines.values():
                if force or eng.mode == "auto":
                    eng.recalc(force=True)
                else:
                    eng.recalc(force=False)

    # ------------------------------------------------------------------
    # action table
    # ------------------------------------------------------------------

    def _build_actions(self):
        A = self._actions
        A.update({
            "copy": lambda a: self.cmd_copy(a, move=False),
            "move": lambda a: self.cmd_copy(a, move=True),
            "w_erase": lambda a: self.cmd_range_erase(split_range(a[0])),
            "w_insert_sheet": lambda a: self.cmd_insert_sheet(),
            "w_delete_sheet": lambda a: self.cmd_delete_sheet(a[0]),
            "w_insert_col": lambda a: self.cmd_insert_col(parse_address(a[0])[0]),
            "w_insert_row": lambda a: self.cmd_insert_row(parse_address(a[0])[1]),
            "w_delete_col": lambda a: self.cmd_delete_col(parse_address(a[0])[0]),
            "w_delete_row": lambda a: self.cmd_delete_row(parse_address(a[0])[1]),
            "w_colwidth_set": lambda a: self.sheet.set_col_width(parse_address(a[1])[0], int(float(a[0]))),
            "w_colwidth_reset": lambda a: self.sheet.set_col_width(parse_address(a[0])[0], 9),
            "w_hide": lambda a: self.sheet.set_col_width(parse_address(a[0])[0], 0),
            "w_unhide": lambda a: self.sheet.set_col_width(parse_address(a[0])[0], 9),
            "w_window_h": lambda a: self.set_split("H"),
            "w_window_v": lambda a: self.set_split("V"),
            "w_window_clear": lambda a: self.set_split(None),
            "w_window_sync": lambda a: setattr(self, "sync_windows", True),
            "w_window_unsync": lambda a: setattr(self, "sync_windows", False),
            "w_window_change": lambda a: setattr(self, "active_pane", 1 - self.active_pane),
            "w_titles_both": lambda a: self.set_titles(split_range(a[0])),
            "w_titles_h": lambda a: self.set_titles((0, split_range(a[0])[1][1] + 1)),
            "w_titles_v": lambda a: self.set_titles((split_range(a[0])[1][0] + 1, 0)),
            "w_titles_clear": lambda a: self.set_titles(None),
            "w_status": lambda a: self.cmd_status(),
            "w_page": lambda a: self.message_msg(f"Page: {self.print_settings['lines_page']} lines"),
            "wg_label_prefix": lambda a: (setattr(self.sheet, "label_prefix", a[0]),
                                          self.message_msg("Label prefix: " + a[0])),
            "wg_col_prefix": lambda a: (setattr(self.sheet, "col_prefix", a[0]),
                                        self.message_msg("Column prefix: " + a[0])),
            "wg_zero_suppress": lambda a: setattr(self.sheet, "zero_suppress", not self.sheet.zero_suppress),
            "wg_format": lambda a: self.cmd_global_format(a[0]),
            "wg_recalc_auto": lambda a: self.set_recalc("auto", 0),
            "wg_recalc_manual": lambda a: self.set_recalc("manual", 0),
            "wg_recalc_iteration": lambda a: self.prompt_chain(
                [{"text": "Iteration count:", "kind": "number"}],
                lambda ans: self.set_recalc(self.sheet.recalc_mode, int(float(ans[0])))),
            "wg_protect_on": lambda a: setattr(self.sheet, "protection", True),
            "wg_protect_off": lambda a: setattr(self.sheet, "protection", False),
            "r_format": lambda a: self.cmd_range_format(split_range(a[0]), a[1]),
            "r_erase": lambda a: self.cmd_range_erase(split_range(a[0])),
            "r_name_create": lambda a: self.cmd_name_create(a[0], a[1]),
            "r_name_delete": lambda a: self.cmd_name_delete(a[0]),
            "r_name_reset": lambda a: self.names.clear() or self.message_msg("Names reset"),
            "r_name_table": lambda a: self.message_msg(f"{len(self.names)} names"),
            "r_name_labels": lambda a: self.cmd_name_labels(split_range(a[0]), a[1].upper()),
            "r_justify": lambda a: self.cmd_range_justify(split_range(a[0])),
            "r_label": lambda a: self.cmd_range_label(split_range(a[0]), a[1].upper()),
            "r_protect": lambda a: self.cmd_range_protect(split_range(a[0]), True),
            "r_unprotect": lambda a: self.cmd_range_protect(split_range(a[0]), False),
            "r_input": lambda a: self.cmd_range_input(split_range(a[0])),
            "r_transpose": lambda a: self.cmd_transpose(split_range(a[0]), parse_address(a[1])),
            "r_value": lambda a: self.cmd_range_value(split_range(a[0]), parse_address(a[1])),
            "r_search": lambda a: self.cmd_search(split_range(a[0]), a[1]),
            "r_backsolve": lambda a: self.cmd_backsolve(a[0], a[1], a[2]),
            "f_save": lambda a: self.cmd_save(a[0]),
            "f_load": lambda a: self.load_file(a[0]),
            "f_combine_copy": lambda a: self.cmd_combine(a[0], split_range(a[1]), parse_address(a[2]), "copy"),
            "f_combine_add": lambda a: self.cmd_combine(a[0], split_range(a[1]), parse_address(a[2]), "add"),
            "f_combine_sub": lambda a: self.cmd_combine(a[0], split_range(a[1]), parse_address(a[2]), "sub"),
            "f_xtract": lambda a: self.cmd_xtract(a[0], split_range(a[1]), a[2].upper()),
            "f_erase": lambda a: self.cmd_erase_file(a[0], a[1]),
            "f_list": lambda a: self.cmd_list(a[0]),
            "f_import": lambda a: self.cmd_import(a[0], parse_address(a[1]), "dif"),
            "f_import_text": lambda a: self.cmd_import(a[0], parse_address(a[1]), "text"),
            "f_import_numbers": lambda a: self.cmd_import(a[0], parse_address(a[1]), "numbers"),
            "f_directory": lambda a: self.cmd_directory(a[0]),
            "f_quit": lambda a: self.quit(),
            "p_printer": lambda a: self.cmd_print(a[1], dest=a[0]),
            "p_file": lambda a: self.cmd_print(a[1], dest="file:" + a[0]),
            "p_range": lambda a: self.cmd_print_range(a[0], a[1]),
            "p_linespage": lambda a: self.print_settings.update(lines_page=int(float(a[0]))),
            "p_margins": lambda a: self.print_settings.update(margins=(int(float(a[0])), int(float(a[1])), int(float(a[2])), int(float(a[3])))),
            "p_borders": lambda a: self.print_settings.update(borders=a[0].upper().startswith("Y")),
            "p_header": lambda a: self.print_settings.update(header=a[0]),
            "g_type_line": lambda a: self.set_graph_type("LINE"),
            "g_type_bar": lambda a: self.set_graph_type("BAR"),
            "g_type_xy": lambda a: self.set_graph_type("XY"),
            "g_type_stacked": lambda a: self.set_graph_type("STACKED-BAR"),
            "g_type_pie": lambda a: self.set_graph_type("PIE"),
            "g_xrange": lambda a: setattr(self.graph, "x_range", split_range(a[0])),
            "g_series": lambda a: self.cmd_graph_series(a[0], a[1]),
            "g_reset": lambda a: setattr(self, "graph", GraphDef()),
            "g_view": lambda a: self.cmd_graph_view(),
            "g_save": lambda a: self.message_msg("Graph saved as " + a[0]),
            "g_opt_legend": lambda a: self.message_msg("Legend: " + a[0]),
            "g_opt_format": lambda a: (self.graph.options.update(format=a[0]),
                                       self.message_msg("Graph format: " + a[0])),
            "g_opt_titles": lambda a: setattr(self.graph, "title", a[0]),
            "g_opt_grid": lambda a: self.cmd_graph_grid(),
            "g_opt_scale": lambda a: (self.graph.options.update(scale="auto"),
                                       self.message_msg("Graph scale: auto")),
            "d_fill": lambda a: self.cmd_fill(a),
            "d_table1": lambda a: self.cmd_table1(split_range(a[0]), parse_address(a[1])),
            "d_table2": lambda a: self.cmd_table2(split_range(a[0]), parse_address(a[1]), parse_address(a[2])),
            "d_sort_range": lambda a: self.sort_state.update(range=split_range(a[0])) or self.message_msg("Data range set"),
            "d_sort_primary": lambda a: self._set_sort_key(0, a),
            "d_sort_secondary": lambda a: self._set_sort_key(1, a),
            "d_sort_reset": lambda a: self.sort_state.update(range=None, keys=[]) or self.message_msg("Sort reset"),
            "d_sort_go": lambda a: self.cmd_sort_go(),
            "d_query_input": lambda a: self.query_state.update(input=split_range(a[0])) or self.message_msg("Input set"),
            "d_query_criterion": lambda a: self.query_state.update(criterion=split_range(a[0])) or self.message_msg("Criterion set"),
            "d_query_output": lambda a: self.query_state.update(output=split_range(a[0])) or self.message_msg("Output set"),
            "d_query_unique": lambda a: self.query_state.update(unique=not self.query_state["unique"]) or self.message_msg("Unique toggled"),
            "d_query_find": lambda a: self.cmd_query("find"),
            "d_query_delete": lambda a: self.cmd_query("delete"),
            "d_query_extract": lambda a: self.cmd_query("extract"),
            "d_frequency": lambda a: self.cmd_frequency(a),
            "d_regression": lambda a: self.cmd_regression(split_range(a[0]), split_range(a[1]), parse_address(a[2])),
            "system": lambda a: self.cmd_system(a[0]),
            "addin": lambda a: self.error_msg("Add-ins (.add) are not supported"),
        })

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------

    def run(self):
        self.screen.init()
        self.screen.draw(self)
        reader = None
        if os.environ.get("DESCARTES_RAW_INPUT", "1") != "0" and hasattr(self.stdscr, "fileno"):
            try:
                reader = RawReader(self.stdscr.fileno())
            except (OSError, ValueError):
                reader = None
        while self.running:
            ev = reader.read_event() if reader is not None else read_event(self.stdscr)
            if ev is None:
                if reader is not None and reader.eof:
                    break
                continue
            try:
                self.handle(ev)
            except KeyboardInterrupt:
                self.unwind("CANCELED")
            self.screen.draw(self)

    def quit(self):
        self.running = False

    # ------------------------------------------------------------------
    # event dispatch
    # ------------------------------------------------------------------

    def handle(self, ev):
        if ev.kind == "mouse":
            self.handle_mouse(ev.mouse)
            return
        if ev.kind == "key":
            self.handle_key(ev.name)
        elif ev.kind == "char":
            self.handle_char(ev.ch, getattr(ev, "name", None))

    def handle_char(self, ch, name=None):
        if ch == "\x03":
            self.unwind("CANCELED")
            return
        if ch == "\x11" or (name or "").upper() == "ALT+Q":  # Ctrl+Q / Alt+Q quits
            self.quit()
            return
        if name and name.startswith("ALT+") and self.mode == READY:
            letter = name[4:]
            if len(letter) == 1 and letter.isalpha() and self.run_macro_letter(letter):
                return
        mode = self.mode
        if mode in (VALUE, LABEL, EDIT, DIALOG):
            if ch in ("\r", "\n"):
                self.submit_entry()
            else:
                self.entry = self.entry[:self.entry_pos] + ch + self.entry[self.entry_pos:]
                self.entry_pos += 1
        elif mode == READY and ch and ch >= " " and ch != "\x7f":
            if ch == "/":
                self.open_menu()
            elif ch == "~":
                self.move(0, 0)
            elif ch in VALUE_START:
                self.mode = VALUE
                self.entry = ch
                self.entry_pos = 1
            else:
                self.mode = LABEL
                self.entry = ch
                self.entry_pos = 1
        elif mode == MENU:
            if ch == "/":
                self.menu.close()
                self.mode = READY
            else:
                r = self.menu.select_letter(ch)
                self._menu_result(r)
        elif mode == POINT:
            if ch == ".":
                self.point_dot()
        elif mode in (GRAPH, SYSTEM, HELP):
            self.mode = READY
        elif mode == ERROR:
            self.mode = READY
            self.error = ""

    def handle_key(self, name):
        if name == "RESIZE":
            h, w = self.screen.size()
            if w < MIN_W or h < MIN_H:
                self.error_msg(f"Terminal must be at least 80x25, current {w}x{h}")
            return
        mode = self.mode
        if mode == READY:
            self.ready_key(name)
        elif mode in (VALUE, LABEL, EDIT):
            self.entry_key(name)
        elif mode == POINT:
            self.point_key(name)
        elif mode == MENU:
            self.menu_key(name)
        elif mode == DIALOG:
            self.dialog_key(name)
        elif mode in (GRAPH, SYSTEM, HELP):
            self.mode = READY
        elif mode == ERROR:
            self.mode = READY
            self.error = ""

    # ------------------------------------------------------------------
    # READY mode
    # ------------------------------------------------------------------

    def ready_key(self, name):
        c, r = self.cur
        if name == "UP":
            self.move(c, max(0, r - 1))
        elif name in ("DOWN", "ENTER"):
            self.move(c, min(MAX_ROWS - 1, r + 1))
        elif name == "LEFT":
            self.move(max(0, c - 1), r)
        elif name in ("RIGHT", "TAB"):
            self.move(min(MAX_COLS - 1, c + 1), r)
        elif name == "CTRL_LEFT":
            self.jump_edge(-1)
        elif name == "CTRL_RIGHT":
            self.jump_edge(1)
        elif name == "HOME":
            self.move(c, 0)
        elif name == "END":
            self.move(c, MAX_ROWS - 1)
        elif name == "PGUP":
            self.move(c, max(0, r - 18))
        elif name == "PGDN":
            self.move(c, min(MAX_ROWS - 1, r + 18))
        elif name == "CTRL_PGUP":
            self.switch_sheet(-1)
        elif name == "CTRL_PGDN":
            self.switch_sheet(1)
        elif name == "F1":
            self.mode = HELP
        elif name == "F2":
            self.start_edit()
        elif name == "F9":
            self._recalc(force=True)
            self.message_msg("Recalculated")
        elif name == "F10":
            self.open_menu()
        elif name == "ESC":
            self.error = ""
            self.message = ""
        elif name in ("BACKSPACE", "DEL"):
            self.clear_current_cell()

    def move(self, c, r):
        self.cur = (c, r)
        pane = self.pane_layout()[min(self.active_pane, len(self.pane_layout()) - 1)]
        h_rows = pane["y1"] - pane["y0"] + 1
        pane_w = pane["x1"] - pane["x0"]
        top = pane["top"]
        if r < top[1]:
            new_top = (top[0], r)
        elif r >= top[1] + h_rows - min(self.titles[1], h_rows):
            new_top = (top[0], r - h_rows + 1 + min(self.titles[1], h_rows))
        else:
            new_top = top
        # horizontal scroll: keep the cursor column inside the pane.
        # `x` is relative to the pane's left edge, so this works for the
        # right pane of a vertical split too.
        x = GUTTER_W
        tc = new_top[0]
        while tc < c and x + self.sheet.col_width(tc) <= pane_w:
            x += self.sheet.col_width(tc)
            tc += 1
        if tc < c:
            new_top = (c, new_top[1])
        self._set_pane_top(self.active_pane, new_top)
        self._update_point_range()

    def _set_pane_top(self, idx, top):
        """Set one pane's scroll origin, honouring window sync."""
        if idx == 0:
            self.top = top
            if self.sync_windows and self.split:
                self.top2 = top
        else:
            self.top2 = top
            if self.sync_windows and self.split:
                self.top = top

    def jump_edge(self, direction):
        """Ctrl+Left/Right: jump to the edge of the data region."""
        c, r = self.cur
        (c1, _), (c2, _) = self.sheet.used_bounds()
        if not self.sheet.cells:
            target = 0 if direction < 0 else MAX_COLS - 1
        elif direction < 0:
            target = c1 if c > c1 else 0
        else:
            target = min(MAX_COLS - 1, c2 + 1) if c < c2 else MAX_COLS - 1
        self.move(target, r)

    def start_edit(self):
        cell = self.sheet.cell(*self.cur)
        if self.sheet.protection and cell is not None and cell.protected:
            self.error_msg("Protected cell")
            return
        raw = cell.raw if cell is not None and cell.raw is not None else ""
        self.mode = EDIT
        self.entry = raw
        self.entry_pos = len(raw)

    def clear_current_cell(self):
        key = self.cur
        cell = self.sheet.cell(*key)
        if self.sheet.protection and cell is not None and cell.protected:
            self.error_msg("Protected cell")
            return
        if cell is not None and cell.kind == FORMULA:
            self.engine.unregister(key)
        self.sheet.clear_cell(*key)
        self._touch(self.active, key)
        self._recalc()

    def submit_entry(self):
        raw = self.entry
        key = self.cur
        cell = self.sheet.cell(*key)
        if self.sheet.protection and cell is not None and cell.protected:
            self.error_msg("Protected cell")
            self.mode = READY
            self.entry = ""
            return
        if classify_entry(raw)[0] == FORMULA:
            try:
                parse(raw)
            except FormulaSyntaxError as e:
                self.error = f"ERROR: {e}"
                return
        if cell is not None and cell.kind == FORMULA:
            self.engine.unregister(key)
        try:
            new = self.sheet.set_entry(key[0], key[1], raw)
        except ValueError as e:
            self.error_msg(str(e))
            return
        self.engine.note_edit(key)
        self._touch(self.active, key)
        self._recalc()
        self.mode = READY
        self.entry = ""
        self.entry_pos = 0
        c, r = self.cur
        self.move(c, min(MAX_ROWS - 1, r + 1))
        if self.macro_wait is not None and self.macro_wait["kind"] == "input":
            self._resume_macro()

    def entry_key(self, name):
        if name == "ENTER":
            self.submit_entry()
        elif name == "ESC":
            self.mode = READY
            self.entry = ""
            self.entry_pos = 0
        elif name == "BACKSPACE":
            if self.entry_pos > 0:
                self.entry = self.entry[:self.entry_pos - 1] + self.entry[self.entry_pos:]
                self.entry_pos -= 1
        elif name == "LEFT":
            self.entry_pos = max(0, self.entry_pos - 1)
        elif name == "RIGHT":
            self.entry_pos = min(len(self.entry), self.entry_pos + 1)
        elif name == "HOME":
            self.entry_pos = 0
        elif name == "END":
            self.entry_pos = len(self.entry)
        elif name == "DEL":
            if self.entry_pos < len(self.entry):
                self.entry = self.entry[:self.entry_pos] + self.entry[self.entry_pos + 1:]

    # ------------------------------------------------------------------
    # POINT mode
    # ------------------------------------------------------------------

    def enter_point(self, for_prompt=None):
        self.mode = POINT
        self.point_anchor = None
        self.point_range = None
        self.point_for_prompt = for_prompt

    def point_dot(self):
        if self.point_anchor is None:
            self.point_anchor = self.cur
        else:
            self.point_anchor = None
        self._update_point_range()

    def _update_point_range(self):
        if self.point_anchor is None:
            self.point_range = None
        else:
            self.point_range = normalize_corners(self.point_anchor, self.cur)

    def point_key(self, name):
        c, r = self.cur
        if name == ".":
            self.point_dot()
            return
        if name == "UP":
            self.move(c, max(0, r - 1))
        elif name == "DOWN":
            self.move(c, min(MAX_ROWS - 1, r + 1))
        elif name == "LEFT":
            self.move(max(0, c - 1), r)
        elif name == "RIGHT":
            self.move(min(MAX_COLS - 1, c + 1), r)
        elif name == "PGUP":
            self.move(c, max(0, r - 18))
        elif name == "PGDN":
            self.move(c, min(MAX_ROWS - 1, r + 18))
        elif name == "HOME":
            self.move(0, 0)
        elif name == "ENTER":
            self.submit_point()
            return
        elif name == "ESC":
            if self.point_for_prompt is not None:
                self.mode = DIALOG
            else:
                self.mode = READY
            self.point_anchor = None
            self.point_range = None
        self._update_point_range()

    def submit_point(self):
        rng = self.point_range or (self.cur, self.cur)
        text = format_range(*rng)
        if self.point_for_prompt is not None:
            self.entry = text
            self.entry_pos = len(text)
            self.mode = DIALOG
            self.prompt_text = self.prompt.current.get("text", "") if self.prompt else ""
        else:
            self.mode = READY
        self.point_anchor = None
        self.point_range = None
        self.point_for_prompt = None
        return text

    # ------------------------------------------------------------------
    # MENU mode
    # ------------------------------------------------------------------

    def open_menu(self):
        self.mode = MENU
        self.menu.open()

    def run_macro_letter(self, letter):
        """Alt+letter runs the macro named by a single-letter range name
        (1-2-3 macro-key assignment) whose target cell starts with '{'."""
        entry = self.names.get(letter.upper())
        if not entry:
            return False
        (c1, r1), (c2, r2) = entry["range"]
        if (c1, r1) != (c2, r2):
            return False
        if entry.get("sheet") and entry["sheet"] != self.active:
            return False
        if self.macro_wait is not None:
            return False
        runner = _macro.MacroRunner(self)
        try:
            runner.run_cell((c1, r1))
        except _macro.MacroError as e:
            self.error_msg(f"Macro: {e}")
        except Exception as e:
            self.error_msg(f"Macro: {e}")
        self._recalc(force=True)
        return True

    def begin_macro_wait(self, kind, prompt, cell, runner):
        """A macro hit {INPUT}/{GETNUMBER}/{GETLABEL}: suspend it and collect
        the user's input through the normal entry machinery."""
        self.macro_wait = {"kind": kind, "prompt": prompt, "cell": cell,
                           "runner": runner}
        if kind == "input":
            self.message_msg(prompt)
            self.start_edit()
        else:
            self.prompt_chain([{"text": prompt or "...", "kind": kind}],
                              lambda ans: self._finish_macro_wait(ans))

    def _finish_macro_wait(self, answers):
        mw = self.macro_wait
        if mw is None:
            return
        text = answers[0] if answers else ""
        if mw["kind"] == "number":
            try:
                raw = _fmt.general_number(float(text.replace("%", "")))
            except ValueError:
                raw = "+@ERR()"
        elif text[:1] in VALUE_START:
            raw = text
        else:
            raw = "'" + text
        c, r = mw["cell"]
        self.sheet.set_entry(c, r, raw)
        self.engine.note_edit((c, r))
        self._touch(self.active, (c, r))
        self._resume_macro()

    def _resume_macro(self):
        mw = self.macro_wait
        if mw is None:
            return
        self.macro_wait = None
        try:
            mw["runner"].resume()
        except _macro.MacroError as e:
            self.error_msg(f"Macro: {e}")
        except Exception as e:
            self.error_msg(f"Macro: {e}")
        self._recalc(force=True)

    def menu_key(self, name):
        if name == "LEFT":
            self.menu.left()
        elif name == "RIGHT":
            self.menu.right()
        elif name == "UP":
            self.menu.up()
        elif name == "DOWN":
            self.menu.down()
        elif name == "ENTER":
            self._menu_result(self.menu.enter())
        elif name in ("ESC", "BACKSPACE"):
            r = self.menu.back()
            if r[0] == "close":
                self.mode = READY
        elif name == "F10":
            self.menu.close()
            self.mode = READY

    def _menu_result(self, r):
        if r is None:
            return
        kind, item = r
        if kind == "close":
            self.mode = READY
            return
        if kind == "submenu":
            return
        if kind == "action" and item is not None:
            self.menu.close()
            self.mode = READY
            self.run_action(item)

    def run_action(self, item):
        if item.prompt:
            self.prompt_chain(item.prompt, lambda ans, it=item: self.dispatch(it, ans))
        elif item.action in self._actions:
            try:
                self._actions[item.action]([])
            except Exception as e:
                self.error_msg(str(e))
            self._recalc()

    def dispatch(self, item, answers):
        handler = self._actions.get(item.action)
        if handler is None:
            self.error_msg(f"Not implemented: {item.action}")
            return
        try:
            handler(answers)
        except Exception as e:
            self.error_msg(str(e))
        self._recalc()

    # ------------------------------------------------------------------
    # DIALOG / prompt chain
    # ------------------------------------------------------------------

    def prompt_chain(self, specs, on_done):
        self.prompt = Prompt(specs, on_done)
        self.mode = DIALOG
        self.entry = ""
        self.entry_pos = 0
        self.prompt_text = specs[0].get("text", "")

    def dialog_key(self, name):
        if name == "ENTER":
            spec = self.prompt.current
            kind = spec.get("kind", "text")
            if kind in ("range", "cell") and not self.entry.strip():
                self.enter_point(for_prompt=self.prompt.idx)
                self.prompt_text = spec.get("text", "")
                return
            ok, err = self.prompt.validate(self.entry)
            if not ok:
                self.error_msg(err)
                return
            self.prompt.answers.append(self.entry)
            self.prompt.idx += 1
            self.entry = ""
            self.entry_pos = 0
            if self.prompt.idx >= len(self.prompt.specs):
                p, self.prompt = self.prompt, None
                self.mode = READY
                self.prompt_text = ""
                p.on_done(p.answers)
            else:
                self.prompt_text = self.prompt.current.get("text", "")
        elif name == "ESC":
            self.prompt = None
            self.mode = READY
            self.prompt_text = ""
            self.entry = ""
            self.message_msg("Canceled")
        elif name == "BACKSPACE":
            if self.entry_pos > 0:
                self.entry = self.entry[:self.entry_pos - 1] + self.entry[self.entry_pos:]
                self.entry_pos -= 1
            elif self.prompt.idx > 0:
                self.prompt.idx -= 1
                if self.prompt.answers:
                    self.prompt.answers.pop()
                self.prompt_text = self.prompt.current.get("text", "")
                self.entry = ""
                self.entry_pos = 0
        elif name == "LEFT":
            self.entry_pos = max(0, self.entry_pos - 1)
        elif name == "RIGHT":
            self.entry_pos = min(len(self.entry), self.entry_pos + 1)
        elif name == "HOME":
            self.entry_pos = 0
        elif name == "END":
            self.entry_pos = len(self.entry)

    # ------------------------------------------------------------------
    # mouse
    # ------------------------------------------------------------------

    def handle_mouse(self, m):
        now = time.time()
        t0, lx, ly, lcount = self.last_click
        if abs(now - t0) <= 0.4 and (m.x, m.y) == (lx, ly):
            count = min(3, lcount + 1)
        else:
            count = 1
        self.last_click = (now, m.x, m.y, count)
        m.click_count = count
        if m.wheel_up or m.wheel_down:
            if m.release:
                return  # SGR sends a second report when the wheel is released
            delta = -1 if m.wheel_up else 1
            if "ctrl" in m.modifiers:
                pane = self.pane_layout()[min(self.active_pane, len(self.pane_layout()) - 1)]
                c, r = pane["top"]
                self._set_pane_top(self.active_pane,
                                   (max(0, min(MAX_COLS - 1, c + delta)), r))
                self._update_point_range()
            else:
                self.scroll(delta)
            return
        if m.release or m.button == 3:
            if m.release and self._resize_col is not None:
                self._resize_col = None
            return
        if self._resize_col is not None and m.drag:
            c, x0 = self._resize_col
            self.sheet.set_col_width(c, max(1, min(240, m.x - x0 + 1)))
            return
        if self.mode in (DIALOG, GRAPH, SYSTEM, HELP, ERROR):
            return  # mouse clicks must not orphan a prompt or overlay
        x, y = m.x, m.y
        if self.mode == MENU:
            self.mouse_menu(x, y)
            return
        if y == ROW_MENUBAR:
            if self.mode == POINT:
                return
            self.open_menu_at(x)
            return
        pane = self.pane_layout()[min(self.active_pane, len(self.pane_layout()) - 1)]
        if y == pane["header_y"] and pane["x0"] <= x < pane["x1"]:
            c = self.col_at_x(x, pane)
            if c is not None:
                if count >= 2:
                    self.autofit_col(c)
                elif self.col_x(c, pane) + self.sheet.col_width(c) - 1 == x:
                    self._resize_col = (c, self.col_x(c, pane))
                else:
                    self.move(c, self.cur[1])
            return
        if pane["x0"] <= x < pane["x0"] + GUTTER_W and pane["y0"] <= y <= pane["y1"]:
            r = self.row_at_y(y, pane)
            if r is not None:
                self.move(self.cur[0], r)
            return
        if y in (ROW_CONTROL, ROW_CONTENT):
            if self.mode == POINT:
                return
            self.start_edit()
            return
        if pane["y0"] <= y <= pane["y1"] and pane["x0"] <= x < pane["x1"]:
            cell = self.cell_at(x, y, pane)
            if cell is None:
                return
            if self.mode == POINT:
                self.cur = cell
                self._update_point_range()
                self.submit_point()
                return
            if m.drag and self._drag_anchor is not None:
                self.cur = cell
                self.sel_range = normalize_corners(self._drag_anchor, cell)
                return
            self.sel_range = None
            self._drag_anchor = cell
            self.move(*cell)
            if count >= 2:
                self.start_edit()

    def mouse_menu(self, x, y):
        if y == ROW_MENUBAR:
            i = self.top_item_at_x(x)
            if i is not None:
                self.menu.frames[0] = (self.menu.frames[0][0], i)
                if self.menu.depth > 1:
                    self.menu.frames = [self.menu.frames[0]]
            return
        mx = 1 + sum(len(it.label) + 2 for it in MENU_TREE[:self.menu.frames[0][1]])
        my = ROW_MENUBAR + 1
        for depth in range(1, self.menu.depth):
            items, idx = self.menu.frames[depth]
            wbox = max(len(it.label) for it in items) + 2
            if mx <= x < mx + wbox and my <= y < my + len(items) + 2:
                i = y - my - 1
                if 0 <= i < len(items):
                    # Clicking an ancestor level discards any deeper menus.
                    self.menu.frames = self.menu.frames[:depth + 1]
                    self.menu.frames[depth] = (items, i)
                    if items[i].children:
                        self.menu.frames.append((items[i].children, 0))
                    else:
                        self._menu_result(("action", items[i]))
                    return
            mx += wbox - 1
            my += 1

    def open_menu_at(self, x):
        i = self.top_item_at_x(x)
        self.open_menu()
        if i is not None:
            self.menu.frames[0] = (self.menu.frames[0][0], i)

    def top_item_at_x(self, x):
        xx = 1
        for i, label in enumerate(TOP_LABELS):
            if xx <= x < xx + len(label) + 2:
                return i
            xx += len(label) + 2
        return None

    def col_at_x(self, x, pane=None):
        pane = pane or self.pane_layout()[0]
        c = pane["top"][0]
        xx = pane["x0"] + GUTTER_W
        while c < MAX_COLS:
            cw = self.sheet.col_width(c)
            if xx <= x < xx + cw:
                return c
            xx += cw
            c += 1
        return None

    def col_x(self, c, pane=None):
        pane = pane or self.pane_layout()[0]
        xx = pane["x0"] + GUTTER_W
        cc = pane["top"][0]
        while cc < c:
            xx += self.sheet.col_width(cc)
            cc += 1
        return xx

    def row_at_y(self, y, pane=None):
        pane = pane or self.pane_layout()[0]
        if pane["y0"] <= y <= pane["y1"]:
            rows = self.visible_rows(pane["idx"])
            i = y - pane["y0"]
            return rows[i] if 0 <= i < len(rows) else None
        return None

    def cell_at(self, x, y, pane=None):
        pane = pane or self.pane_layout()[0]
        c = self.col_at_x(x, pane)
        r = self.row_at_y(y, pane)
        if c is None or r is None:
            return None
        return (c, r)

    def scroll(self, delta):
        if self.scroll_lock and delta > 0:
            return
        pane = self.pane_layout()[min(self.active_pane, len(self.pane_layout()) - 1)]
        c, r = pane["top"]
        r = max(0, min(MAX_ROWS - 1, r + delta))
        self._set_pane_top(self.active_pane, (c, r))
        self._update_point_range()

    def autofit_col(self, c):
        w = 3
        for r in range(0, min(MAX_ROWS, 500)):
            cell = self.sheet.cell(c, r)
            if cell is None:
                continue
            text = _fmt.display(cell.value, cell.fmt or self.sheet.global_fmt)
            w = max(w, len(text) + 1)
        self.sheet.set_col_width(c, min(w, 240))

    # ------------------------------------------------------------------
    # window split / titles
    # ------------------------------------------------------------------

    def set_split(self, kind):
        self.split = kind
        self.active_pane = 0
        self.message_msg("Window cleared" if kind is None else f"Window split {kind}")

    def set_titles(self, spec):
        if spec is None:
            self.titles = (0, 0)
        elif isinstance(spec, tuple) and len(spec) == 2 and isinstance(spec[0], int):
            self.titles = spec
        else:
            (c1, r1), (c2, r2) = spec
            self.titles = (c2 + 1, r2 + 1)
        self.message_msg(f"Titles: {self.titles[0]} cols, {self.titles[1]} rows")

    def pane_layout(self):
        """Pane rects for screen drawing: top (scroll origin), x0/y0/x1/y1 and
        header_y (the row holding that pane's column headers)."""
        h, w = self.screen.size()
        if self.split is None:
            return [{"top": self.top, "x0": 0, "y0": ROW_GRID0, "x1": w, "y1": ROW_GRID1,
                     "header_y": ROW_HEADERS, "idx": 0}]
        if self.split == "H":
            mid = (ROW_GRID0 + ROW_GRID1) // 2
            return [{"top": self.top, "x0": 0, "y0": ROW_GRID0, "x1": w, "y1": mid - 1,
                     "header_y": ROW_HEADERS, "idx": 0},
                    {"top": self.top2, "x0": 0, "y0": mid + 1, "x1": w, "y1": ROW_GRID1,
                     "header_y": mid, "idx": 1}]
        half = w // 2
        return [{"top": self.top, "x0": 0, "y0": ROW_GRID0, "x1": half, "y1": ROW_GRID1,
                 "header_y": ROW_HEADERS, "idx": 0},
                {"top": self.top2, "x0": half, "y0": ROW_GRID0, "x1": w, "y1": ROW_GRID1,
                 "header_y": ROW_HEADERS, "idx": 1}]

    def pane_top(self, idx):
        panes = self.pane_layout()
        if idx < len(panes):
            return panes[idx]["top"]
        return self.top

    def visible_rows(self, pane_idx=0):
        """Sheet rows shown in a pane: frozen title rows pinned on top, then
        the scrolled window."""
        pane = self.pane_layout()[pane_idx] if self.pane_layout() else None
        n = (pane["y1"] - pane["y0"] + 1) if pane else ROW_GRID1 - ROW_GRID0 + 1
        tr = self.pane_top(pane_idx)[1]
        trows = min(self.titles[1], n)
        # When the scrolled origin is still inside the frozen title band,
        # start the scrolling portion after those rows instead of drawing
        # them twice.
        start = max(tr, trows)
        rows = list(range(start, min(MAX_ROWS, start + max(0, n - trows))))
        return list(range(0, trows)) + rows

    # ------------------------------------------------------------------
    # messages
    # ------------------------------------------------------------------

    def message_msg(self, msg):
        self.message = msg
        self.error = ""

    def error_msg(self, msg):
        self.error = msg
        self.mode = ERROR

    def _writable(self, c, r):
        return self.sheet.can_write(c, r)

    def _writable_cells(self, keys):
        """Yield only cells that global protection allows changing."""
        for c, r in keys:
            if self._writable(c, r):
                yield c, r

    def unwind(self, msg):
        self.menu.close()
        self.prompt = None
        self.point_anchor = None
        self.point_range = None
        self.mode = READY
        self.entry = ""
        self.message_msg(msg)
        if self.macro_wait is not None:
            self._resume_macro()

    def set_recalc(self, mode, iterations):
        self.sheet.recalc_mode = mode
        self.sheet.iterations = iterations
        self.engine.sync_settings()
        self._recalc(force=True)
        self.message_msg(f"Recalculation: {mode}" + (f" ({iterations} iterations)" if iterations else ""))

    def cmd_status(self):
        c, r = self.cur
        self.message_msg(
            f"{self.sheet.name}!{format_address(c, r)}  mode={self.sheet.recalc_mode}  "
            f"sheets={len(self.sheets)}  cells={len(self.sheet.cells)}  "
            f"recalc={'CALC' if self.engine.needs_calc() else 'ok'}")

    # ------------------------------------------------------------------
    # worksheet structural edits (adjust formula references like 1-2-3)
    # ------------------------------------------------------------------

    def _adjust_formula_refs(self, axis, pos, delta, delete=False):
        for key, cell in list(self.sheet.cells.items()):
            if cell.kind != FORMULA or cell.raw is None:
                continue
            try:
                new = serialize(adjust_refs(parse(cell.raw), axis, pos, delta, delete))
            except FormulaSyntaxError:
                continue
            if cell.raw.startswith("+"):
                new = "+" + new
            cell.raw = new

    def cmd_insert_col(self, col):
        self.sheet.insert_cols(col)
        self._adjust_formula_refs("col", col, 1)
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Inserted column at {col_letters(col)}")

    def cmd_insert_row(self, row):
        self.sheet.insert_rows(row)
        self._adjust_formula_refs("row", row, 1)
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Inserted row at {row + 1}")

    def cmd_delete_col(self, col):
        self.sheet.delete_cols(col)
        self._adjust_formula_refs("col", col, -1, delete=True)
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Deleted column at {col_letters(col)}")

    def cmd_delete_row(self, row):
        self.sheet.delete_rows(row)
        self._adjust_formula_refs("row", row, -1, delete=True)
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Deleted row at {row + 1}")

    # ------------------------------------------------------------------
    # range commands
    # ------------------------------------------------------------------

    def cmd_range_erase(self, rng):
        keys = list(range_cells(*rng))
        writable = list(self._writable_cells(keys))
        if len(writable) != len(keys):
            self.error_msg("Protected cell(s) not erased")
        for c, r in writable:
            cell = self.sheet.cell(c, r)
            if cell is not None and cell.kind == FORMULA:
                self.engine.unregister((c, r))
            self.sheet.clear_cell(c, r)
        self.engine.rebuild()
        self._recalc(force=True)
        self.message_msg(f"Erased {format_range(*rng)}")

    def cmd_range_format(self, rng, choice):
        fmt = _FORMAT_KINDS.get(choice.upper())
        for c, r in range_cells(*rng):
            cell = self.sheet.get_or_make(c, r)
            cell.fmt = fmt
            if cell.is_empty:
                self.sheet.clear_cell(c, r)
        self.message_msg(f"Format {choice} applied to {format_range(*rng)}")

    def cmd_range_label(self, rng, align):
        amap = {"LEFT": "left", "CENTER": "center", "RIGHT": "right"}
        a = amap.get(align, "left")
        for c, r in range_cells(*rng):
            cell = self.sheet.cell(c, r)
            if cell is not None and cell.kind == LABEL:
                cell.align = a

    def cmd_range_protect(self, rng, prot):
        for c, r in range_cells(*rng):
            cell = self.sheet.get_or_make(c, r)
            cell.protected = prot
            # Empty protected cells must stay in the grid or protection
            # information is lost; only drop empty unprotected placeholders.
            if cell.is_empty and not cell.protected:
                self.sheet.clear_cell(c, r)

    def cmd_name_create(self, name, range_text):
        nm = name.strip().upper()
        if not is_valid_name(nm):
            self.error_msg(f"Bad range name: {name}")
            return
        try:
            sheets, (c1, r1), (c2, r2) = split_range_any(range_text)
        except ValueError as e:
            self.error_msg(str(e))
            return
        entry = {"sheet": self.active, "range": ((c1, r1), (c2, r2))}
        if sheets:
            if sheets[0] == sheets[1]:
                entry["sheet"] = sheets[0]
            else:
                entry["sheets"] = [sheets[0], sheets[1]]
        self.names[nm] = entry
        self._rebuild_xdeps()
        self._recalc(force=True)
        self.message_msg(f"Name {nm} = {range_text.strip().upper()}")

    def cmd_name_delete(self, name):
        if name.upper() in self.names:
            del self.names[name.upper()]
            self.message_msg("Name deleted")
        else:
            self.error_msg(f"No such name: {name}")

    def cmd_name_labels(self, rng, pos):
        (c1, r1), (c2, r2) = rng
        if pos == "RIGHT":
            for r in range(r1, r2 + 1):
                lab = self.sheet.value_at(c1, r)
                if isinstance(lab, str) and lab:
                    self.names[lab.upper()] = {"sheet": self.sheet.name,
                                                "range": ((c1 + 1, r), (c2, r))}
        elif pos == "LEFT":
            for r in range(r1, r2 + 1):
                lab = self.sheet.value_at(c2, r)
                if isinstance(lab, str) and lab:
                    self.names[lab.upper()] = {"sheet": self.sheet.name,
                                                "range": ((c1, r), (c2 - 1, r))}
        elif pos == "TOP":
            for c in range(c1, c2 + 1):
                lab = self.sheet.value_at(c, r1)
                if isinstance(lab, str) and lab:
                    self.names[lab.upper()] = {"sheet": self.sheet.name,
                                                "range": ((c, r1 + 1), (c, r2))}
        elif pos == "BOTTOM":
            for c in range(c1, c2 + 1):
                lab = self.sheet.value_at(c, r2)
                if isinstance(lab, str) and lab:
                    self.names[lab.upper()] = {"sheet": self.sheet.name,
                                                "range": ((c, r1), (c, r2 - 1))}
        self.message_msg(f"Names created ({pos})")

    def cmd_transpose(self, src, dst):
        (c1, r1), (c2, r2) = src
        dc, dr = dst
        if (c2 - c1 + 1) * (r2 - r1 + 1) > MAX_CMD_RANGE_CELLS:
            self.error_msg("Range too large to transpose")
            return
        snapshot = {k: self.sheet.cell(*k) for k in range_cells((c1, r1), (c2, r2))}
        blocked = False
        for c, r in snapshot:
            cell = snapshot[(c, r)]
            if cell is None:
                continue
            nc, nr = dc + (r - r1), dr + (c - c1)
            if not (0 <= nc < MAX_COLS and 0 <= nr < MAX_ROWS):
                continue
            if not self._writable(nc, nr):
                blocked = True
                continue
            new = cell.copy()
            if new.kind == FORMULA:
                new.raw = shift_raw(new.raw, (dc - c1) + (r - r1), (dr - r1) + (c - c1))
            self.sheet.cells[(nc, nr)] = new
        if blocked:
            self.error_msg("Protected cell(s) not changed")
        self._register_all()
        self._recalc(force=True)

    def cmd_range_value(self, src, dst):
        from .functions import Error
        (c1, r1), (c2, r2) = src
        dc, dr = dst
        if (c2 - c1 + 1) * (r2 - r1 + 1) > MAX_CMD_RANGE_CELLS:
            self.error_msg("Range too large")
            return
        snapshot = {k: self.sheet.cell(*k) for k in range_cells((c1, r1), (c2, r2))}
        blocked = False
        for c, r in snapshot:
            cell = snapshot[(c, r)]
            v = cell.value if cell is not None else None
            nc, nr = dc + (c - c1), dr + (r - r1)
            if not (0 <= nc < MAX_COLS and 0 <= nr < MAX_ROWS):
                continue
            if not self._writable(nc, nr):
                blocked = True
                continue
            if v is None:
                self.sheet.clear_cell(nc, nr)
            elif isinstance(v, str):
                self.sheet.set_entry(nc, nr, "'" + v)
            elif isinstance(v, Error):
                self.sheet.set_entry(nc, nr, "@ERR" if v.code == "ERR" else "@NA")
            else:
                self.sheet.set_entry(nc, nr, _fmt.general_number(float(v)))
        if blocked:
            self.error_msg("Protected cell(s) not changed")
        self._register_all()
        self._recalc(force=True)

    def cmd_backsolve(self, target_text, value_text, var_text):
        """Backsolver (1-2-3 3.1): set the variable cell so the target formula
        cell reaches the desired value. Secant iteration with a bisection
        fallback; active sheet only."""
        t = parse_address(target_text)
        v = parse_address(var_text)
        try:
            goal = float(str(value_text).replace("%", ""))
        except ValueError:
            self.error_msg("not a number")
            return
        tol = 1e-9 * max(1.0, abs(goal))

        def f(x):
            self.sheet.set_entry(v[0], v[1], _fmt.general_number(x))
            self._touch(self.active, v)
            self._recalc(force=True)
            val = self.sheet.value_at(*t)
            return val if isinstance(val, (int, float)) and not isinstance(val, bool) else None

        orig = self.sheet.raw_at(*v)
        cur = self.sheet.value_at(*v)
        x0 = float(cur) if isinstance(cur, (int, float)) and not isinstance(cur, bool) else 0.0
        f0 = f(x0)
        if f0 is None:
            self.error_msg("Target cell is not numeric")
            return
        if abs(f0 - goal) <= tol:
            self.message_msg(f"Backsolved: {format_address(*v)} = {_fmt.general_number(x0)}")
            return
        x1 = x0 + 1.0 if x0 == 0.0 else x0 * 2.0
        f1 = f(x1)
        if f1 is None:
            self.error_msg("Target cell is not numeric")
            return
        solved = None
        for _ in range(100):
            if abs(f1 - goal) <= tol:
                solved = x1
                break
            if f1 == f0:
                x1 += 1.0
                f1 = f(x1)
                if f1 is None:
                    break
                continue
            x2 = x1 - (f1 - goal) * (x1 - x0) / (f1 - f0)
            if not (-1e300 < x2 < 1e300):
                break
            x0, f0 = x1, f1
            x1, f1 = x2, f(x2)
            if f1 is None:
                break
        if solved is None and abs(f1 - goal) <= tol * 1000:
            solved = x1
        if solved is None:
            if orig is not None:
                self.sheet.set_entry(v[0], v[1], orig)
            else:
                self.sheet.clear_cell(*v)
            self._touch(self.active, v)
            self._recalc(force=True)
            self.error_msg("Backsolver: no solution found")
            return
        f(solved)
        self.message_msg(f"Backsolved: {format_address(*v)} = {_fmt.general_number(solved)} "
                         f"({format_address(*t)} = {_fmt.general_number(goal)})")

    def cmd_search(self, rng, what):
        (c1, r1), (c2, r2) = rng
        found = []
        for c, r in range_cells((c1, r1), (c2, r2)):
            v = self.sheet.value_at(c, r)
            if isinstance(v, str) and what.upper() in v.upper():
                found.append((c, r))
        if found:
            self.move(*found[0])
            self.message_msg(f"Found {len(found)} match(es); first at {format_address(*found[0])}")
        else:
            self.message_msg("Not found")

    # ------------------------------------------------------------------
    # copy / move
    # ------------------------------------------------------------------

    def cmd_copy(self, answers, move):
        sheets_s, sc1, sc2 = split_range_any(answers[0])
        src = (sc1, sc2)
        if len(answers) > 1:
            sheets_d, dc1, dc2 = split_range_any(answers[1])
            dst = (dc1, dc2)
        else:
            sheets_d = None
            dst = (self.cur, self.cur)
        src_sheets = self.span(*sheets_s) if sheets_s else [self.active]
        if sheets_d:
            dst_sheets = self.span(*sheets_d)
            if len(src_sheets) > 1 and len(dst_sheets) != len(src_sheets):
                self.error_msg("3-D source needs a 3-D destination of the same size")
                return
        else:
            if len(src_sheets) > 1:
                self.error_msg("Cannot copy a 3-D range to a 2-D destination")
                return
            dst_sheets = [self.active] * len(src_sheets)
        (c1, r1), (c2, r2) = src
        (dc1, dr1), (dc2, dr2) = dst
        sw, sh = c2 - c1 + 1, r2 - r1 + 1
        dw, dh = dc2 - dc1 + 1, dr2 - dr1 + 1
        if sw * sh > MAX_CMD_RANGE_CELLS:
            self.error_msg("Source range too large")
            return
        if dw * dh > MAX_CMD_RANGE_CELLS:
            self.error_msg("Destination range too large")
            return
        tiles_x = max(1, dw // sw)
        tiles_y = max(1, dh // sh)
        blocked = False
        for si, sname in enumerate(src_sheets):
            dname = dst_sheets[min(si, len(dst_sheets) - 1)]
            sheet = self.sheets[sname]
            dsheet = self.sheets[dname]
            src_keys = list(range_cells(*src))
            snapshot = {k: sheet.cell(*k) for k in src_keys}
            if move:
                if any(not sheet.can_write(c, r) for c, r in src_keys):
                    self.error_msg("Protected cell(s) cannot be moved")
                    return
                for c, r in src_keys:
                    old = sheet.cell(c, r)
                    if old is not None and old.kind == FORMULA:
                        self.engines[sname].unregister((c, r))
                    sheet.clear_cell(c, r)
            for ty in range(tiles_y):
                for tx in range(tiles_x):
                    ox = dc1 + tx * sw - c1
                    oy = dr1 + ty * sh - r1
                    for c, r in src_keys:
                        cell = snapshot.get((c, r))
                        nc, nr = c + ox, r + oy
                        if not (0 <= nc < MAX_COLS and 0 <= nr < MAX_ROWS):
                            continue
                        if not dsheet.can_write(nc, nr):
                            blocked = True
                            continue
                        old = dsheet.cell(nc, nr)
                        if old is not None and old.kind == FORMULA:
                            self.engines[dname].unregister((nc, nr))
                        if cell is not None:
                            new = cell.copy()
                            if new.kind == FORMULA:
                                try:
                                    new.raw = shift_raw(new.raw, ox, oy)
                                except FormulaSyntaxError:
                                    pass
                            dsheet.cells[(nc, nr)] = new
                            self.engines[dname].note_edit((nc, nr))
                        else:
                            # copying a blank erases the destination (as in 1-2-3)
                            dsheet.clear_cell(nc, nr)
        if blocked:
            self.error_msg("Protected cell(s) not changed")
        self._register_all()
        self._recalc(force=True)
        label = answers[0].strip().upper()
        if len(answers) > 1:
            label += " to " + answers[1].strip().upper()
        self.message_msg(("Moved " if move else "Copied ") + label)

    def cmd_range_input(self, rng):
        self.input_range = rng
        self.message_msg(f"Input range: {format_range(*rng)}")

    def mem_bytes(self):
        total = 0
        for ws in self.sheets.values():
            for cell in ws.cells.values():
                total += 64 + len(cell.raw or "")
        return total

    def cmd_range_justify(self, rng):
        """/RANGE JUSTIFY: rotate each row of the range one cell to the right
        (the rightmost cell wraps to the leftmost), as in 1-2-3."""
        (c1, r1), (c2, r2) = normalize_corners(*rng)
        for r in range(r1, r2 + 1):
            row = [self.sheet.cells.get((c, r)) for c in range(c1, c2 + 1)]
            if not any(row):
                continue
            rotated = [row[-1]] + row[:-1]
            for i, c in enumerate(range(c1, c2 + 1)):
                cell = rotated[i]
                old = self.sheet.cell(c, r)
                if old is not None and old.kind == FORMULA:
                    self.engine.unregister((c, r))
                if cell is None:
                    self.sheet.clear_cell(c, r)
                    continue
                new = cell.copy()
                if new.kind == FORMULA:
                    try:
                        new.raw = shift_raw(new.raw, 1, 0)
                    except FormulaSyntaxError:
                        pass
                self.sheet.cells[(c, r)] = new
                self.engine.note_edit((c, r))
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Justified {format_range(*rng)}")

    def cmd_global_format(self, choice):
        self.sheet.global_fmt = _FORMAT_KINDS.get(choice.upper())
        self._recalc(force=True)
        self.message_msg(f"Global format: {choice.upper()}")

    # ------------------------------------------------------------------
    # file commands
    # ------------------------------------------------------------------

    def cmd_save(self, path):
        if not path.lower().endswith(".vg1"):
            path += ".vg1"
        persist.save_vg1(path, self.sheets, self.names, active=self.active,
                         cursor=self.cur, recalc_mode=self.sheet.recalc_mode,
                         iterations=self.sheet.iterations,
                         graphs=[self.graph.to_dict()] if (self.graph.series or self.graph.x_range) else [],
                         print_settings=self.print_settings,
                         window={"split": self.split, "titles": list(self.titles),
                                  "top": list(self.top), "top2": list(self.top2),
                                  "sync": self.sync_windows})
        self.filepath = path
        self.message_msg(f"Saved {path}")

    def load_file(self, path):
        try:
            data = persist.import_file(path)
        except Exception as e:
            self.error_msg(f"Cannot load: {e}")
            return
        sheets = data["sheets"]
        self.sheets = {}
        self.sheet_order = []
        self.engines = {}
        for name, ws in sheets.items():
            self._add_sheet(name, ws=ws)
        active = data.get("active") or next(iter(sheets))
        self.active = active if active in self.sheets else self.sheet_order[0]
        for ws in self.sheets.values():
            ws.recalc_mode = data.get("recalc_mode", "auto")
            ws.iterations = data.get("iterations", 0)
        self._register_all()
        self._recalc(force=True)
        self.names = data.get("names", {})
        c, r = data.get("cursor", (0, 0))
        self.cur = (max(0, min(MAX_COLS - 1, int(c))), max(0, min(MAX_ROWS - 1, int(r))))
        graphs = data.get("graphs") or []
        if graphs:
            self.graph = GraphDef.from_dict(graphs[0])
        self.print_settings.clear()
        self.print_settings.update(data.get("print") or {})
        win = data.get("window") or {}
        self.split = win.get("split")
        titles = win.get("titles") or (0, 0)
        self.titles = (int(titles[0]), int(titles[1]))
        self.sync_windows = bool(win.get("sync", True))
        self.active_pane = 0

        def clamp_top(top):
            try:
                tc, tr = top
                return (max(0, min(MAX_COLS - 1, int(tc))),
                        max(0, min(MAX_ROWS - 1, int(tr))))
            except (TypeError, ValueError):
                return (0, 0)

        if "top" in win:
            self.top = clamp_top(win["top"])
            self.top2 = clamp_top(win.get("top2", self.top))
        else:
            # Older files only saved the cursor; scroll it into view.
            self.top = (0, 0)
            self.top2 = (0, 0)
            self.move(*self.cur)
        self.filepath = path
        self.message_msg(f"Loaded {path}")

    def cmd_combine(self, path, src_rng, dst, op):
        data = persist.import_file(path)
        other = data["sheets"].get("A") or next(iter(data["sheets"].values()))
        (c1, r1), (c2, r2) = src_rng
        dc, dr = dst
        for c, r in range_cells((c1, r1), (c2, r2)):
            v = other.value_at(c, r)
            nc, nr = dc + (c - c1), dr + (r - r1)
            if v is None or not (0 <= nc < MAX_COLS and 0 <= nr < MAX_ROWS):
                continue
            if op == "copy":
                if isinstance(v, str):
                    self.sheet.set_entry(nc, nr, "'" + v)
                elif isinstance(v, (int, float)):
                    self.sheet.set_entry(nc, nr, _fmt.general_number(float(v)))
            else:
                cur = self.sheet.value_at(nc, nr)
                base = float(cur) if isinstance(cur, (int, float)) else 0.0
                nv = float(v) if isinstance(v, (int, float)) else 0.0
                self.sheet.set_entry(nc, nr, _fmt.general_number(base + nv if op == "add" else base - nv))
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Combined {path} ({op})")

    def cmd_xtract(self, path, rng, fmt_kind):
        if fmt_kind == "DIF":
            persist.write_dif(path, self.sheet, rng[0], rng[1])
        elif fmt_kind == "WK1":
            persist.write_wk1(path, self.sheet, self.engine, self.names)
        else:
            self._write_text_print(path, rng)
        self.message_msg(f"Extracted to {path} ({fmt_kind})")

    def cmd_erase_file(self, path, confirm):
        if confirm.upper().startswith("Y"):
            try:
                os.remove(path)
                self.message_msg(f"Erased {path}")
            except OSError as e:
                self.error_msg(str(e))
        else:
            self.message_msg("Not erased")

    def cmd_list(self, pattern):
        import glob
        files = sorted(glob.glob(pattern or "*"))
        self.message_msg("; ".join(files[:8]) + (" ..." if len(files) > 8 else ""))

    def cmd_directory(self, path):
        try:
            os.chdir(path or os.path.expanduser("~"))
            self.message_msg("Directory: " + os.getcwd())
        except OSError as e:
            self.error_msg(str(e))

    def cmd_import(self, path, dst, kind):
        try:
            if kind == "dif":
                ws = persist.read_dif(path)
            elif kind == "text":
                ws = persist.read_text_import(path)
            else:
                ws = persist.read_text_import(path, numbers_only=True)
        except Exception as e:
            self.error_msg(f"Import failed: {e}")
            return
        dc, dr = dst
        for (c, r), cell in ws.cells.items():
            nc, nr = dc + c, dr + r
            if 0 <= nc < MAX_COLS and 0 <= nr < MAX_ROWS and self._writable(nc, nr):
                self.sheet.cells[(nc, nr)] = cell.copy()
        self._register_all()
        self._recalc(force=True)
        self.message_msg(f"Imported {path} at {format_address(dc, dr)}")

    # ------------------------------------------------------------------
    # print
    # ------------------------------------------------------------------

    def render_print(self, rng, sheet=None):
        sheet = sheet or self.sheet
        (c1, r1), (c2, r2) = normalize_corners(*rng)
        widths = [max(3, sheet.col_width(c)) for c in range(c1, c2 + 1)]
        lines = []
        if self.print_settings.get("header"):
            lines.append(self.print_settings["header"])
            lines.append("")
        borders = self.print_settings.get("borders")
        if borders:
            lines.append("+" + "+".join("-" * w for w in widths) + "+")
        for r in range(r1, r2 + 1):
            row = []
            for i, c in enumerate(range(c1, c2 + 1)):
                cell = sheet.cell(c, r)
                text = ""
                if cell is not None:
                    f = cell.fmt or sheet.global_fmt
                    text = _fmt.display(cell.value, f)
                    if isinstance(cell.value, str) or cell.kind == LABEL:
                        text = text.ljust(widths[i])
                    else:
                        text = text.rjust(widths[i])
                row.append(text[:widths[i]])
            lines.append(("|".join(row)) if borders else " ".join(row))
            if borders:
                lines.append("+" + "+".join("-" * w for w in widths) + "+")
        return lines

    def cmd_print(self, range_text, dest):
        sheets, c1, c2 = split_range_any(range_text)
        if (c2[0] - c1[0] + 1) * (c2[1] - c1[1] + 1) > MAX_CMD_RANGE_CELLS:
            self.error_msg("Print range too large")
            return
        if sheets is None:
            lines = self.render_print((c1, c2))
        else:
            lines = []
            for sn in self.span(*sheets):
                ws = self.sheets.get(sn)
                if ws is None:
                    continue
                if len(lines):
                    lines.append("")
                lines.append(f"Sheet {sn}")
                lines.append("")
                lines.extend(self.render_print((c1, c2), sheet=ws))
        payload = "\n".join(lines) + "\n"
        if dest.startswith("file:"):
            path = dest[5:]
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(payload)
                self.message_msg(f"Printed to file {path}")
            except OSError as e:
                self.error_msg(str(e))
        elif dest.startswith("|"):
            try:
                subprocess.run(dest[1:], shell=True, input=payload, text=True,
                               capture_output=True, timeout=30)
                self.message_msg(f"Piped to {dest[1:]}")
            except Exception as e:
                self.error_msg(str(e))
        else:
            target = dest or os.environ.get("PAGER") or os.environ.get("DESCARTES_PRINTER") or "cat"
            try:
                subprocess.run(target, shell=True, input=payload, text=True,
                               capture_output=True, timeout=30)
                self.message_msg(f"Sent to printer ({target})")
            except Exception as e:
                self.error_msg(str(e))

    def _write_text_print(self, path, rng):
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.render_print(rng)) + "\n")

    # ------------------------------------------------------------------
    # graph
    # ------------------------------------------------------------------

    def cmd_graph_grid(self):
        on = not self.graph.options.get("grid", True)
        self.graph.options["grid"] = on
        self.message_msg("Graph grid: " + ("on" if on else "off"))

    def cmd_print_range(self, range_text, dest):
        d = (dest or "").strip()
        if not d or d.upper() == "PRINTER":
            self.cmd_print(range_text, dest="printer")
        elif d.startswith("|"):
            self.cmd_print(range_text, dest=d)
        else:
            self.cmd_print(range_text, dest="file:" + d)

    def set_graph_type(self, t):
        self.graph.type = t
        self.message_msg(f"Graph type: {t}")

    def cmd_graph_series(self, range_text, name):
        rng = split_range(range_text)
        if len(self.graph.series) >= 6:
            self.graph.series.pop(0)
        self.graph.series.append({"name": name or f"Series {len(self.graph.series) + 1}",
                                  "range": rng})
        self.message_msg(f"Series set: {name} = {range_text}")

    def cmd_graph_view(self):
        h, w = self.screen.size()
        self.graph_lines = _graph.render(self.graph, self.sheet, w,
                                         ROW_GRID1 - ROW_GRID0 + 1,
                                         utf8=self.screen.utf8)
        self.mode = GRAPH

    # ------------------------------------------------------------------
    # data commands
    # ------------------------------------------------------------------

    def cmd_fill(self, a):
        rng = split_range(a[0])
        start = float(a[1])
        step = float(a[2])
        stop = float(a[3]) if len(a) > 3 and a[3] not in ("", None) else None
        data_cmd.fill(self.sheet, self.engine, rng, start, step, stop)
        self.message_msg(f"Filled {format_range(*rng)} from {start} step {step}")

    def _set_sort_key(self, slot, a):
        c, r = parse_address(a[0])
        asc = a[1].upper().startswith("Y")
        keys = self.sort_state["keys"]
        while len(keys) <= slot:
            keys.append((0, 0, True))
        keys[slot] = (c, r, asc)
        self.sort_state["keys"] = keys
        self.message_msg(f"Sort key {slot + 1}: {a[0]} {'asc' if asc else 'desc'}")

    def cmd_sort_go(self):
        rng = self.sort_state.get("range")
        if rng is None:
            self.error_msg("Set DATA-RANGE first")
            return
        keys = self.sort_state.get("keys") or []
        if not keys:
            self.error_msg("Set a key first")
            return
        c1 = rng[0][0]
        keycols = [(c - c1, asc) for (c, _r, asc) in keys]
        data_cmd.sort_range(self.sheet, self.engine, rng, keycols)
        desc = ", ".join(f"{format_address(c, r)} {'asc' if asc else 'desc'}"
                         for (c, r, asc) in keys)
        self.message_msg(f"Sorted {format_range(*rng)} by {desc}")

    def cmd_query(self, action):
        st = self.query_state
        if st.get("input") is None or st.get("criterion") is None:
            self.error_msg("Set INPUT and CRITERION first")
            return
        matches = data_cmd.query(self.sheet, self.engine, st["input"], st["criterion"],
                                 output_rng=st.get("output"), unique=st.get("unique", False),
                                 action=action)
        self.message_msg(f"Query {action}: {len(matches)} record(s)")

    def cmd_table1(self, rng, input_cell):
        (c1, r1), (c2, r2) = rng
        values = [self.sheet.value_at(c1, r) for r in range(r1 + 1, r2 + 1)]
        data_cmd.data_table_1var(self.sheet, self.engine, input_cell, (c1, r1), rng, values)
        self.message_msg("1-variable table done")

    def cmd_table2(self, rng, row_input, col_input):
        (c1, r1), _, _ = rng
        data_cmd.data_table_2var(self.sheet, self.engine, row_input, col_input, (c1, r1), rng)
        self.message_msg("2-variable table done")

    def cmd_frequency(self, a):
        counts = data_cmd.frequency(self.sheet, self.engine, split_range(a[0]), split_range(a[1]))
        self.message_msg(f"Frequency: {counts}")

    def cmd_regression(self, x_rng, y_rng, out_cell):
        try:
            res = data_cmd.regression(self.sheet, self.engine, x_rng, y_rng, out_cell)
            self.message_msg(f"Regression: slope={res['slope']:.4g} r2={res['r2']:.4g}")
        except ValueError as e:
            self.error_msg(str(e))

    # ------------------------------------------------------------------
    # system
    # ------------------------------------------------------------------

    def cmd_system(self, cmd):
        if not cmd.strip():
            return
        try:
            proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
            out = (proc.stdout or "") + (proc.stderr or "")
            self.system_lines = out.splitlines() or ["(no output)"]
        except Exception as e:
            self.system_lines = [str(e)]
        self.system_scroll = 0
        self.mode = SYSTEM
