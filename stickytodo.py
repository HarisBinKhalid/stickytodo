#!/usr/bin/env python3
"""StickyToDo - sticky notes and to-do lists for the Linux desktop (xpad-style).

Each note is a small borderless window that is either a free-text notepad or a
to-do checklist. Everything is saved to ~/.local/share/stickytodo/notes.json
(atomic writes + rolling backups) within half a second of any change.
"""
import contextlib
import copy
import datetime
import glob
import json
import os
import shutil
import signal
import sys
import time
import uuid
import warnings

# Under Wayland, apps can't place their own windows. Running through XWayland
# lets notes reopen exactly where you left them.
# (Forced, because some launchers export GDK_BACKEND=wayland.)
os.environ["GDK_BACKEND"] = os.environ.get("STICKYTODO_GDK_BACKEND", "x11")

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11  # noqa: F401  (adds get_xid() to Gdk windows)
except (ValueError, ImportError):
    pass


def active_window_xid(screen):
    """X id of the window the window manager says is active; 0 when a native
    Wayland window, the desktop or nothing is focused; None if unknown."""
    try:
        with warnings.catch_warnings():  # deprecated in GTK, but the only API for this
            warnings.simplefilter("ignore", DeprecationWarning)
            win = screen.get_active_window()
        return win.get_xid() if win is not None else 0
    except Exception:
        return None

AppIndicator = None
for _ns in ("AyatanaAppIndicator3", "AppIndicator3"):
    try:
        gi.require_version(_ns, "0.1")
        AppIndicator = __import__("gi.repository", fromlist=[_ns]).__dict__[_ns]
        break
    except (ValueError, ImportError, KeyError):
        continue

APP_ID = "io.github.stickytodo"
APP_NAME = "StickyToDo"
DATA_DIR = os.path.join(GLib.get_user_data_dir(), "stickytodo")
DATA_FILE = os.path.join(DATA_DIR, "notes.json")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
KEEP_DAILY_BACKUPS = 14
SAVE_DELAY_MS = 400

# name: (body colour, header colour)
COLORS = {
    "yellow": ("#fff8b8", "#ffec80"),
    "green": ("#dcf5cf", "#bfe8a8"),
    "blue": ("#d6eaff", "#b3d5fb"),
    "pink": ("#ffdcea", "#ffbcd5"),
    "purple": ("#ebe0ff", "#d4c0fc"),
    "orange": ("#ffe4c2", "#ffcd8f"),
    "white": ("#fbfbfb", "#e9e9e9"),
    "gray": ("#e2e2e2", "#cdcdcd"),
}
DEFAULT_COLOR = {"text": "yellow", "todo": "green"}

INK = "#262626"
BASE_CSS = f"""
window.note {{ border: 1px solid rgba(0,0,0,0.20); color: {INK}; }}
/* Every rule below is scoped to widgets inside the note, never bare "label",
   "check" or "button": popup menus inherit the note's style context and would
   otherwise get dark text on the dark menu background of dark themes. */
.note-header label, .note textview text, .note .add-entry, .note .title-entry {{ color: {INK}; }}
.note-header {{ padding: 2px 2px 2px 8px; }}
.note .note-title {{ font-weight: bold; }}
.note textview, .note textview text, .note scrolledwindow, .note viewport {{
    background-color: transparent; background-image: none;
}}
.note textview, .note textview:focus {{ outline: none; box-shadow: none; border: none; }}
.note .add-entry, .note .title-entry {{
    background-color: transparent; background-image: none; border: none;
    box-shadow: none; min-height: 24px; caret-color: {INK}; border-radius: 3px;
}}
.note .add-entry:focus, .note .title-entry:focus,
.note textview.item-text:focus text {{ background-color: rgba(255,255,255,0.45); }}
.note textview text {{ caret-color: {INK}; }}
.note .task-row {{
    padding: 0 2px; border-top: 2px solid transparent; border-bottom: 2px solid transparent;
}}
.note .task-row.drop-before {{ border-top-color: rgba(0,0,0,0.65); }}
.note .task-row.drop-after {{ border-bottom-color: rgba(0,0,0,0.65); }}
.note .done-header {{
    color: rgba(38,38,38,0.70); font-weight: bold; padding: 6px 6px 4px 6px;
    border-top: 1px solid rgba(0,0,0,0.15); margin-top: 4px;
}}
.note .done-header label {{ color: rgba(38,38,38,0.70); }}
.note .drag-handle {{ color: rgba(0,0,0,0.35); font-weight: bold; padding: 0 2px; }}
.note .drag-handle:hover {{ color: rgba(0,0,0,0.75); }}
.note-header button, .note .task-row button {{
    color: {INK}; background-color: transparent; background-image: none;
    border: none; box-shadow: none; padding: 2px 4px; min-height: 20px; min-width: 20px;
}}
.note-header button:hover, .note .task-row button:hover {{ background-color: rgba(0,0,0,0.09); }}
.note .task-row check {{
    background-image: none; background-color: rgba(255,255,255,0.75);
    border: 1px solid rgba(0,0,0,0.40); border-radius: 3px; color: {INK};
    -gtk-icon-source: none; min-width: 14px; min-height: 14px;
}}
.note .task-row check:checked {{
    background-color: rgba(38,38,38,0.80); color: white;
    -gtk-icon-source: -gtk-icontheme("object-select-symbolic");
}}
.note .add-entry {{ border-top: 1px dashed rgba(0,0,0,0.18); border-radius: 0; }}
.note .item-delete {{ opacity: 0.30; }}
.note .item-delete:hover {{ opacity: 1; }}
.note .grip {{ color: rgba(0,0,0,0.35); padding: 0 3px; }}
.note .count {{ color: rgba(38,38,38,0.65); font-size: smaller; margin-right: 4px; }}
.note scrollbar {{ background-color: transparent; border: none; }}
"""
for _name, (_body, _head) in COLORS.items():
    BASE_CSS += (
        f"window.note.c-{_name} {{ background-color: {_body}; }}\n"
        f"window.note.c-{_name} .note-header {{ background-color: {_head}; }}\n"
    )


def new_note(kind, **extra):
    note = {
        "id": uuid.uuid4().hex[:12],
        "type": kind,
        "title": "To-Do" if kind == "todo" else "Note",
        "text": "",
        "items": [],
        "color": DEFAULT_COLOR[kind],
        "x": None,
        "y": None,
        "width": 260,
        "height": 280,
        "on_top": False,
        "sticky": False,
        "hidden": False,
        "font": "",
        "sort_done": False,      # to-do: move ticked tasks to the bottom
        "done_expanded": True,   # to-do: "Completed" section expanded
    }
    note.update(extra)
    return note


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
class Store:
    def __init__(self):
        self.notes = []
        self.first_run = False
        self._pending = None

    def load(self):
        candidates = [DATA_FILE, DATA_FILE + ".bak"]
        candidates += sorted(glob.glob(os.path.join(BACKUP_DIR, "notes-*.json")), reverse=True)
        if not any(os.path.exists(p) for p in candidates):
            self.first_run = True
            return
        for path in candidates:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                notes = data["notes"] if isinstance(data, dict) else data
                if not isinstance(notes, list):
                    raise ValueError("bad format")
                self.notes = [self._normalize(n) for n in notes if isinstance(n, dict)]
                if path != DATA_FILE:
                    print(f"[stickytodo] restored notes from {path}", file=sys.stderr)
                return
            except FileNotFoundError:
                continue
            except (ValueError, KeyError, OSError) as e:
                print(f"[stickytodo] could not read {path}: {e}", file=sys.stderr)
                if path == DATA_FILE:  # keep the damaged file for inspection
                    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                    try:
                        shutil.copy2(path, f"{path}.corrupt-{stamp}")
                    except OSError:
                        pass

    @staticmethod
    def _normalize(n):
        base = new_note(n.get("type") if n.get("type") in ("text", "todo") else "text")
        base.update(n)
        base["items"] = [
            {"text": str(i.get("text", "")), "done": bool(i.get("done", False)),
             "level": max(0, int(i.get("level", 0) or 0))}
            for i in base.get("items") or []
            if isinstance(i, dict)
        ]
        if base["color"] not in COLORS:
            base["color"] = DEFAULT_COLOR[base["type"]]
        return base

    def schedule_save(self):
        if self._pending is None:
            self._pending = GLib.timeout_add(SAVE_DELAY_MS, self._on_timeout)

    def _on_timeout(self):
        self._pending = None
        self.save_now()
        return False

    def save_now(self):
        if self._pending is not None:
            GLib.source_remove(self._pending)
            self._pending = None
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            payload = json.dumps({"version": 1, "notes": self.notes}, indent=2, ensure_ascii=False)
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(DATA_FILE):
                shutil.copy2(DATA_FILE, DATA_FILE + ".bak")
            os.replace(tmp, DATA_FILE)
            dir_fd = os.open(DATA_DIR, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            self._daily_backup()
        except OSError as e:
            print(f"[stickytodo] SAVE FAILED: {e}", file=sys.stderr)

    def _daily_backup(self):
        os.makedirs(BACKUP_DIR, exist_ok=True)
        today = os.path.join(BACKUP_DIR, f"notes-{datetime.date.today().isoformat()}.json")
        shutil.copy2(DATA_FILE, today)  # keep latest state of each day
        backups = sorted(glob.glob(os.path.join(BACKUP_DIR, "notes-*.json")))
        for old in backups[:-KEEP_DAILY_BACKUPS]:
            try:
                os.remove(old)
            except OSError:
                pass


# --------------------------------------------------------------------------
# To-do list widget
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Undo / redo
# --------------------------------------------------------------------------
class UndoStack:
    """Snapshot-based undo history for one note.

    checkpoint() is called *before* every change and stores the note's state.
    Consecutive typing in the same place within MERGE_SECS becomes one step.
    """
    LIMIT = 300
    MERGE_SECS = 1.5

    def __init__(self, snapshot, restore):
        self._snapshot = snapshot  # () -> {"data": ..., "focus": ...}
        self._restore = restore    # (snapshot) -> None
        self.undo_list, self.redo_list = [], []
        self._busy = 0             # >0 while inside a group or a restore
        self._last = None          # (merge key, time) of the latest typing checkpoint

    def checkpoint(self, key=None):
        if self._busy:
            return
        now = time.monotonic()
        if (key is not None and self._last and self._last[0] == key
                and now - self._last[1] < self.MERGE_SECS):
            self._last = (key, now)
            return
        self.undo_list.append(self._snapshot())
        del self.undo_list[:-self.LIMIT]
        self.redo_list.clear()
        self._last = (key, now) if key is not None else None

    @contextlib.contextmanager
    def group(self):
        """Everything done inside is undone as one step."""
        self.checkpoint()
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1

    def _step(self, source, target):
        current = self._snapshot()
        while source and source[-1]["data"] == current["data"]:
            source.pop()  # skip no-op steps (e.g. indent that couldn't indent)
        if not source:
            return False
        target.append(current)
        self._busy += 1
        try:
            self._restore(source.pop())
        finally:
            self._busy -= 1
        self._last = None
        return True

    def undo(self):
        return self._step(self.undo_list, self.redo_list)

    def redo(self):
        return self._step(self.redo_list, self.undo_list)


def undoable(method):
    def wrapper(self, *args, **kwargs):
        with self.undo.group():
            return method(self, *args, **kwargs)
    wrapper.__name__ = method.__name__
    return wrapper


def _cursor_offset(buf):
    return buf.get_iter_at_mark(buf.get_insert()).get_offset()


def _place_cursor(view, offset):
    buf = view.get_buffer()
    view.grab_focus()
    buf.place_cursor(buf.get_iter_at_offset(min(offset, buf.get_char_count())))
    view.scroll_mark_onscreen(buf.get_insert())


def _buf_text(buf):
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)


def _strike(view, done):
    buf = view.get_buffer()
    start, end = buf.get_bounds()
    buf.remove_tag_by_name("done", start, end)
    if done:
        buf.apply_tag_by_name("done", start, end)


class WrapView(Gtk.TextView):
    """TextView that doesn't demand its unwrapped text width, so notes can shrink."""

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_get_preferred_width(self):
        return 40, 40

    def do_get_preferred_height_for_width(self, width):
        buf = self.get_buffer()
        layout = self.create_pango_layout(_buf_text(buf) or " ")
        inner = max(1, width - self.get_left_margin() - self.get_right_margin())
        layout.set_width(inner * Pango.SCALE)
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        h = layout.get_pixel_size()[1] + self.get_top_margin() + self.get_bottom_margin() + 1
        return h, h

    def do_get_preferred_height(self):
        return self.do_get_preferred_height_for_width(max(40, self.get_allocated_width()))


MAX_LEVEL = 4
INDENT_PX = 22
DND_TARGETS = [Gtk.TargetEntry.new("application/x-stickytodo-task", Gtk.TargetFlags.SAME_APP, 0)]
_DRAG = {}  # state of the drag in progress (source list, rows, drop target)


class TaskRow(Gtk.Box):
    def __init__(self, item):
        super().__init__(spacing=2)
        self.item = item
        self.get_style_context().add_class("task-row")

        self.handle = Gtk.EventBox()
        grip = Gtk.Label(label="⋮⋮")
        grip.get_style_context().add_class("drag-handle")
        self.handle.add(grip)
        self.handle.set_valign(Gtk.Align.START)
        self.handle.set_margin_top(4)
        self.handle.set_tooltip_text("Drag to reorder (Alt+↑/↓)")
        self.handle.connect("realize", lambda w: w.get_window().set_cursor(
            Gdk.Cursor.new_from_name(w.get_display(), "grab")))

        self.check = Gtk.CheckButton()
        self.check.set_active(item["done"])
        self.check.set_valign(Gtk.Align.START)
        self.check.set_margin_top(5)
        self.check.set_can_focus(False)

        # A wrapping TextView instead of an Entry so long tasks are fully visible.
        self.entry = WrapView()
        self.entry.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.entry.set_accepts_tab(False)
        self.entry.set_top_margin(4)
        self.entry.set_bottom_margin(4)
        self.entry.set_left_margin(3)
        self.entry.set_right_margin(3)
        self.entry.set_hexpand(True)
        self.entry.get_style_context().add_class("item-text")
        buf = self.entry.get_buffer()
        buf.set_text(item["text"])
        buf.create_tag("done", strikethrough=True,
                       foreground_rgba=Gdk.RGBA(0.15, 0.15, 0.15, 0.45))
        _strike(self.entry, item["done"])

        self.delete = Gtk.Button.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        self.delete.set_relief(Gtk.ReliefStyle.NONE)
        self.delete.set_can_focus(False)
        self.delete.set_valign(Gtk.Align.START)
        self.delete.set_tooltip_text("Delete task")
        self.delete.get_style_context().add_class("item-delete")

        self.pack_start(self.handle, False, False, 0)
        self.pack_start(self.check, False, False, 0)
        self.pack_start(self.entry, True, True, 0)
        self.pack_start(self.delete, False, False, 0)
        self.update_indent()
        self.show_all()

    @property
    def level(self):
        return self.item.get("level", 0)

    @level.setter
    def level(self, value):
        self.item["level"] = max(0, min(MAX_LEVEL, value))
        self.update_indent()

    def update_indent(self):
        self.set_margin_start(self.level * INDENT_PX)
        ctx = self.get_style_context()
        (ctx.add_class if self.level else ctx.remove_class)("subtask")


class TodoList(Gtk.Box):
    def __init__(self, note, on_change):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.note = note
        self.on_change = on_change
        self.rows = []  # TaskRow objects, same order as note["items"]
        self._cascading = False
        self.undo = UndoStack(self._snapshot, self._restore)

        # A plain Box (not a ListBox): ListBox steals focus from the task
        # text when clicked, which made existing tasks impossible to edit.
        self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_vexpand(True)
        self.scroller.add(self.rows_box)
        self.rows_box.set_focus_vadjustment(self.scroller.get_vadjustment())
        self.pack_start(self.scroller, True, True, 0)

        self.rows_box.drag_dest_set(0, DND_TARGETS, Gdk.DragAction.MOVE)
        self.rows_box.connect("drag-motion", self._on_drag_motion)
        self.rows_box.connect("drag-leave", lambda *_: self._clear_drop_marks())
        self.rows_box.connect("drag-drop", self._on_drag_drop)

        # "Completed (n)" header, shown when ticked tasks are moved to the bottom
        self.done_header = Gtk.EventBox()
        self.done_header.get_style_context().add_class("done-header")
        self.done_label = Gtk.Label(xalign=0)
        self.done_header.add(self.done_label)
        self.done_header.set_tooltip_text("Show / hide completed tasks")
        self.done_header.connect("button-press-event", self._on_done_header_press)
        self.done_header.connect("realize", lambda w: w.get_window().set_cursor(
            Gdk.Cursor.new_from_name(w.get_display(), "pointer")))
        self.done_label.show()
        self.done_header.set_no_show_all(True)
        self.rows_box.pack_start(self.done_header, False, False, 0)
        self._resort_pending = False

        self.add_entry = Gtk.Entry()
        self.add_entry.set_width_chars(4)
        self.add_entry.set_placeholder_text("＋ Add a task, press Enter")
        self.add_entry.get_style_context().add_class("add-entry")
        self.add_entry.connect("activate", self._on_add)
        self.add_entry.connect("key-press-event", self._on_add_key)

        for item in note["items"]:
            item.setdefault("level", 0)
            self.rows.append(self._make_row(item))
        self._sync(notify=False)

    # model <-> widgets ------------------------------------------------------
    def _make_row(self, item):
        row = TaskRow(item)
        row.check.connect("toggled", self._on_toggle, row)
        buf = row.entry.get_buffer()
        typing = lambda *_: self.undo.checkpoint(key=("type", id(row)))  # noqa: E731
        buf.connect("insert-text", typing)
        buf.connect("delete-range", typing)
        buf.connect("changed", self._on_text, row)
        row.entry.connect("key-press-event", self._on_item_key, row)
        row.entry.connect("populate-popup", self._on_populate_popup, row)
        row.delete.connect("clicked", lambda *_: self._remove(row))
        row.handle.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, DND_TARGETS, Gdk.DragAction.MOVE)
        row.handle.connect("drag-begin", self._on_drag_begin, row)
        row.handle.connect("drag-data-get",
                           lambda w, ctx, data, info, t: data.set(data.get_target(), 8, b"task"))
        row.handle.connect("drag-end", self._on_drag_end)
        self.rows_box.pack_start(row, False, False, 0)
        return row

    def _sync(self, notify=True):
        """Make widget order, levels and note["items"] follow self.rows."""
        prev_level = -1
        for row in self.rows:
            if row.level > prev_level + 1:  # a subtask needs a parent right above it
                row.level = prev_level + 1
            prev_level = row.level
        sort = self.note.get("sort_done")
        if sort:
            self.rows = self._done_last(self.rows, 0)
        # index of the first ticked top-level task = start of the "Completed" section
        split = next((i for i, r in enumerate(self.rows)
                      if sort and r.level == 0 and r.item["done"]), None)
        expanded = self.note.get("done_expanded", True)
        pos = 0
        for i, row in enumerate(self.rows):
            if i == split:
                self.rows_box.reorder_child(self.done_header, pos)
                pos += 1
            if row.get_parent() is not self.rows_box:
                self.rows_box.pack_start(row, False, False, 0)
            self.rows_box.reorder_child(row, pos)
            pos += 1
            row.set_visible(split is None or i < split or expanded)
        if split is None:
            self.done_header.hide()
        else:
            arrow = "▾" if expanded else "▸"
            self.done_label.set_text(f"{arrow}  Completed ({len(self.rows) - split})")
            self.done_header.show()
        self.note["items"][:] = [r.item for r in self.rows]
        if notify:
            self.on_change()

    def _done_last(self, rows, level):
        """Stable re-order: within every group of sibling tasks, unticked ones
        come first and ticked ones last (each task keeps its subtasks)."""
        blocks = []
        for r in rows:
            if r.level <= level or not blocks:
                blocks.append([r])
            else:
                blocks[-1].append(r)
        blocks = [[b[0]] + self._done_last(b[1:], level + 1) if len(b) > 1 else b
                  for b in blocks]
        ordered = [b for b in blocks if not b[0].item["done"]] + \
                  [b for b in blocks if b[0].item["done"]]
        return [r for b in ordered for r in b]

    def set_sort_done(self, enabled):
        self.note["sort_done"] = enabled
        self._sync()

    def _on_done_header_press(self, widget, event):
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self.note["done_expanded"] = not self.note.get("done_expanded", True)
            self._sync()
        return True

    def _resort(self):
        self._resort_pending = False
        self._sync()
        return False

    def _block(self, row):
        """The row plus all of its subtasks (the rows below it with a deeper level)."""
        i = self.rows.index(row)
        j = i + 1
        while j < len(self.rows) and self.rows[j].level > row.level:
            j += 1
        return self.rows[i:j]

    def _focus(self, widget, at_end=True):
        widget.grab_focus()
        if not at_end:
            return
        if isinstance(widget, Gtk.TextView):
            buf = widget.get_buffer()
            buf.place_cursor(buf.get_end_iter())
        else:
            widget.set_position(-1)

    # undo snapshots -------------------------------------------------------------
    def _snapshot(self):
        focus = None
        win = self.get_toplevel()
        widget = win.get_focus() if isinstance(win, Gtk.Window) else None
        if widget is self.add_entry:
            focus = (-1, 0)
        else:
            for i, r in enumerate(self.rows):
                if r.entry is widget:
                    focus = (i, _cursor_offset(r.entry.get_buffer()))
                    break
        return {"data": copy.deepcopy(self.note["items"]), "focus": focus}

    def _restore(self, snap):
        for r in self.rows:
            r.destroy()
        self.rows = [self._make_row(item) for item in copy.deepcopy(snap["data"])]
        self._sync()
        focus = snap["focus"]
        if focus and 0 <= focus[0] < len(self.rows):
            _place_cursor(self.rows[focus[0]].entry, focus[1])
        elif focus and focus[0] == -1:
            self.add_entry.grab_focus()

    # operations -------------------------------------------------------------
    @undoable
    def _insert(self, index, text="", level=0, focus=True):
        row = self._make_row({"text": text, "done": False, "level": level})
        self.rows.insert(index, row)
        self._sync()
        if focus:
            self._focus(row.entry)
        return row

    @undoable
    def _remove(self, row, focus_prev=False):
        i = self.rows.index(row)
        for child in self._block(row)[1:]:  # keep subtasks, move them up a level
            child.level -= 1
        self.rows.remove(row)
        row.destroy()
        self._sync()
        if focus_prev:
            self._focus(self.rows[i - 1].entry if i > 0 else self.add_entry)

    @undoable
    def add_subtask(self, row):
        block = self._block(row)
        index = self.rows.index(block[-1]) + 1
        self._insert(index, level=row.level + 1)

    @undoable
    def indent(self, row, delta):
        i = self.rows.index(row)
        max_level = self.rows[i - 1].level + 1 if i > 0 else 0
        new = max(0, min(max_level, MAX_LEVEL, row.level + delta))
        shift = new - row.level
        if shift:
            for r in self._block(row):
                r.level += shift
            self._sync()
        self._focus(row.entry, at_end=False)

    @undoable
    def _move_block(self, row, delta):
        """Alt+Up/Down: swap the task (with its subtasks) with its neighbour."""
        block = self._block(row)
        i, j = self.rows.index(block[0]), self.rows.index(block[-1])
        if delta < 0 and i > 0:
            target = i - 1
            while target > 0 and self.rows[target].level > row.level:
                target -= 1
            self.move_rows(block, target)
        elif delta > 0 and j + 1 < len(self.rows):
            nxt = self._block(self.rows[j + 1])
            self.move_rows(block, self.rows.index(nxt[-1]) + 1)
        self._focus(row.entry, at_end=False)

    @undoable
    def move_rows(self, block, index):
        """Move a block of rows of this list so it starts at `index` (pre-removal index)."""
        start = self.rows.index(block[0])
        if start <= index <= start + len(block):
            return
        for r in block:
            self.rows.remove(r)
        if index > start:
            index -= len(block)
        self.rows[index:index] = block
        self._fit_levels(block, index)
        self._sync()

    def _fit_levels(self, block, index):
        prev_level = self.rows[index - 1].level if index > 0 else -1
        target = min(block[0].level, prev_level + 1)
        shift = target - block[0].level
        for r in block:
            r.level += shift

    @undoable
    def receive_items(self, items, index):
        """Drop of tasks dragged from another to-do note."""
        new_rows = [self._make_row(dict(it)) for it in items]
        self.rows[index:index] = new_rows
        self._fit_levels(new_rows, index)
        self._sync()

    @undoable
    def remove_rows(self, block):
        for r in block:
            self.rows.remove(r)
            r.destroy()
        self._sync()

    # handlers -----------------------------------------------------------------
    def _on_toggle(self, check, row):
        self.undo.checkpoint()  # ignored for cascaded toggles (they run inside a group)
        self.undo._busy += 1
        try:
            self._toggle(check, row)
        finally:
            self.undo._busy -= 1
        if self.note.get("sort_done") and not self._resort_pending:
            self._resort_pending = True  # move ticked tasks once all cascaded toggles are done
            GLib.idle_add(self._resort)

    def _toggle(self, check, row):
        row.item["done"] = check.get_active()
        _strike(row.entry, row.item["done"])
        if not self._cascading:
            self._cascading = True
            # ticking a task ticks its subtasks; unticking a subtask unticks its parents
            for child in self._block(row)[1:]:
                child.check.set_active(row.item["done"])
            if not row.item["done"]:
                level = row.level
                for r in reversed(self.rows[:self.rows.index(row)]):
                    if r.level < level:
                        r.check.set_active(False)
                        level = r.level
            self._cascading = False
        self.on_change()

    def _on_text(self, buf, row):
        text = _buf_text(buf)
        if "\n" in text:  # pasted multi-line text: keep a task on one logical line
            GLib.idle_add(lambda: buf.set_text(text.replace("\r", "").replace("\n", " ")) and False)
            return
        row.item["text"] = text
        _strike(row.entry, row.item["done"])  # keep strike-through on newly typed text
        row.entry.queue_resize()
        self.on_change()

    @staticmethod
    def _cursor_on_edge_line(view, last):
        buf = view.get_buffer()
        cursor = buf.get_iter_at_mark(buf.get_insert())
        edge = buf.get_end_iter() if last else buf.get_start_iter()
        return view.get_iter_location(cursor).y == view.get_iter_location(edge).y

    def _on_item_key(self, entry, event, row):
        key = event.keyval
        alt = event.state & Gdk.ModifierType.MOD1_MASK
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK
        shift = event.state & Gdk.ModifierType.SHIFT_MASK
        i = self.rows.index(row)
        if key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not shift:
            buf = entry.get_buffer()
            if (_cursor_offset(buf) == 0 and _buf_text(buf)
                    and not buf.get_has_selection()):
                # Cursor at the start: push this task down, new empty task above it
                self._insert(i, level=row.level, focus=False)
                _place_cursor(row.entry, 0)
            else:
                self._insert(i + 1, level=row.level)
            return True
        if key == Gdk.KEY_Tab and not ctrl:
            self.indent(row, +1)
            return True
        if key == Gdk.KEY_ISO_Left_Tab:
            self.indent(row, -1)
            return True
        if key == Gdk.KEY_BackSpace and not _buf_text(entry.get_buffer()):
            self._remove(row, focus_prev=True)
            return True
        if alt and key == Gdk.KEY_Up:
            self._move_block(row, -1)
            return True
        if alt and key == Gdk.KEY_Down:
            self._move_block(row, +1)
            return True
        if ctrl and key in (Gdk.KEY_space, Gdk.KEY_d):
            row.check.set_active(not row.check.get_active())
            return True
        if key == Gdk.KEY_Up and self._cursor_on_edge_line(entry, last=False):
            above = [r for r in self.rows[:i] if r.get_visible()]
            if above:
                self._focus(above[-1].entry)
            return True
        if key == Gdk.KEY_Down and self._cursor_on_edge_line(entry, last=True):
            below = [r for r in self.rows[i + 1:] if r.get_visible()]
            self._focus(below[0].entry if below else self.add_entry)
            return True
        return False

    def _on_populate_popup(self, view, menu, row):
        if not isinstance(menu, Gtk.Menu):
            return
        top = self.get_toplevel()
        if hasattr(top, "track_menu"):
            top.track_menu(menu)
        menu.append(Gtk.SeparatorMenuItem())
        _item(menu, "Add Subtask", lambda *_: self.add_subtask(row))
        _item(menu, "Indent  (Tab)", lambda *_: self.indent(row, +1))
        _item(menu, "Outdent  (Shift+Tab)", lambda *_: self.indent(row, -1))
        _item(menu, "Move Up  (Alt+↑)", lambda *_: self._move_block(row, -1))
        _item(menu, "Move Down  (Alt+↓)", lambda *_: self._move_block(row, +1))
        _item(menu, "Delete Task", lambda *_: self._remove(row))
        menu.show_all()

    def _on_add(self, entry):
        text = entry.get_text().strip()
        if not text:
            return
        self._insert(len(self.rows), text, focus=False)
        entry.set_text("")
        GLib.idle_add(self._scroll_bottom)

    def _on_add_key(self, entry, event):
        visible = [r for r in self.rows if r.get_visible()]
        if event.keyval == Gdk.KEY_Up and visible:
            self._focus(visible[-1].entry)
            return True
        return False

    def _scroll_bottom(self):
        adj = self.scroller.get_vadjustment()
        adj.set_value(adj.get_upper())
        return False

    # drag and drop ------------------------------------------------------------
    def _on_drag_begin(self, handle, ctx, row):
        block = self._block(row)
        _DRAG.clear()
        _DRAG.update(src=self, block=block, dest=None)
        try:
            import cairo
            alloc = row.get_allocation()
            height = sum(r.get_allocated_height() for r in block)
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, alloc.width, height)
            cr = cairo.Context(surf)
            bg = Gdk.RGBA()
            bg.parse(COLORS[self.note["color"]][1])
            cr.set_source_rgba(bg.red, bg.green, bg.blue, 0.92)
            cr.paint()
            y = 0
            for r in block:
                cr.save()
                cr.translate(0, y)
                r.draw(cr)
                cr.restore()
                y += r.get_allocated_height()
            hx, hy = handle.translate_coordinates(row, 6, 8)
            surf.set_device_offset(-hx, -hy)
            Gtk.drag_set_icon_surface(ctx, surf)
        except Exception:
            Gtk.drag_set_icon_default(ctx)
        for r in block:
            r.set_opacity(0.35)

    def _drop_index(self, y):
        for i, r in enumerate(self.rows):
            if not r.get_visible():
                continue
            a = r.get_allocation()
            if y < a.y + a.height / 2:
                return i
        return len(self.rows)

    def _clear_drop_marks(self):
        for r in self.rows:
            ctx = r.get_style_context()
            ctx.remove_class("drop-before")
            ctx.remove_class("drop-after")

    def _on_drag_motion(self, widget, ctx, x, y, time):
        if not _DRAG.get("block"):
            return False
        # y is in rows_box coordinates; rows' allocations share that space.
        y += self.rows_box.get_allocation().y
        index = self._drop_index(y)
        self._clear_drop_marks()
        if self.rows:
            if index < len(self.rows):
                self.rows[index].get_style_context().add_class("drop-before")
            else:
                self.rows[-1].get_style_context().add_class("drop-after")
        adj = self.scroller.get_vadjustment()  # auto-scroll near the edges
        if y - adj.get_value() < 24:
            adj.set_value(adj.get_value() - 12)
        elif adj.get_value() + adj.get_page_size() - y < 24:
            adj.set_value(adj.get_value() + 12)
        Gdk.drag_status(ctx, Gdk.DragAction.MOVE, time)
        return True

    def _on_drag_drop(self, widget, ctx, x, y, time):
        if not _DRAG.get("block"):
            return False
        _DRAG["dest"] = (self, self._drop_index(y + self.rows_box.get_allocation().y))
        self._clear_drop_marks()
        Gtk.drag_finish(ctx, True, False, time)
        return True

    def _on_drag_end(self, handle, ctx):
        state = dict(_DRAG)
        _DRAG.clear()
        for r in state.get("block", []):
            r.set_opacity(1.0)
        for win in Gtk.Window.list_toplevels():
            if isinstance(win, NoteWindow) and win.note["type"] == "todo":
                win.body._clear_drop_marks()
        if state.get("dest"):
            GLib.idle_add(self._finish_drop, state)

    def _finish_drop(self, state):
        dest, index = state["dest"]
        block = [r for r in state["block"] if r in self.rows]
        if not block:
            return False
        if dest is self:
            self.move_rows(block, index)
        else:
            dest.receive_items([r.item for r in block], index)
            self.remove_rows(block)
        return False

    # bulk actions ---------------------------------------------------------
    @undoable
    def delete_all(self):
        for r in self.rows:
            r.destroy()
        self.rows = []
        self._sync()
        self.add_entry.grab_focus()

    @undoable
    def clear_completed(self):
        for row in [r for r in self.rows if r.item["done"]]:
            if row in self.rows:
                self._remove(row)

    @undoable
    def set_all(self, done):
        for row in self.rows:
            row.check.set_active(done)

    def counts(self):
        items = self.note["items"]
        return sum(1 for i in items if i["done"]), len(items)


# --------------------------------------------------------------------------
# Note window
# --------------------------------------------------------------------------
class NoteWindow(Gtk.Window):
    def __init__(self, app, note):
        super().__init__(application=app, title=note["title"] or APP_NAME)
        self.app = app
        self.note = note
        self.font_provider = None
        self._geom_pending = None

        self.set_decorated(False)
        self.set_skip_pager_hint(True)
        self.set_icon_name("stickytodo")
        self.set_name(f"note-{note['id']}")
        self.set_size_request(170, 110)
        self.set_default_size(note["width"], note["height"])
        self._restore_position()
        ctx = self.get_style_context()
        ctx.add_class("note")
        ctx.add_class(f"c-{note['color']}")

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(outer)
        outer.pack_start(self._build_header(), False, False, 0)

        if note["type"] == "todo":
            self.body = TodoList(note, self._changed)
            self.undo = self.body.undo
            outer.pack_start(self.body, True, True, 0)
            footer_main = self.body.add_entry
        else:
            self.textview = Gtk.TextView()
            self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self.textview.connect("populate-popup", lambda v, m: isinstance(m, Gtk.Menu)
                                  and self.track_menu(m))
            for side in ("left", "right", "top", "bottom"):
                getattr(self.textview, f"set_{side}_margin")(8 if side in ("left", "right") else 6)
            buf = self.textview.get_buffer()
            buf.set_text(note["text"])
            self.undo = UndoStack(self._text_snapshot, self._text_restore)
            typing = lambda *_: self.undo.checkpoint(key="type")  # noqa: E731
            buf.connect("insert-text", typing)
            buf.connect("delete-range", typing)
            buf.connect("changed", self._on_text_changed)
            self.body = Gtk.ScrolledWindow()
            self.body.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.body.add(self.textview)
            outer.pack_start(self.body, True, True, 0)
            footer_main = Gtk.Box()

        footer = Gtk.Box()
        footer.pack_start(footer_main, True, True, 0)
        footer.pack_end(self._build_grip(), False, False, 0)
        outer.pack_end(footer, False, False, 0)

        self._apply_font()
        self._update_count()
        self.connect("delete-event", self._on_delete_event)
        self.connect("configure-event", self._on_configure)
        self.connect("key-press-event", self._on_key)
        # Any click inside the note clears text selections in other fields,
        # and leaving the note (clicking another window/desktop) clears all.
        self._press_gesture = Gtk.GestureMultiPress.new(self)
        self._press_gesture.set_button(0)
        self._press_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self._press_gesture.connect("pressed", self._on_any_press)
        self.connect("focus-out-event", self._on_focus_out)
        outer.show_all()

    # construction ---------------------------------------------------------
    def _build_header(self):
        header = Gtk.EventBox()
        header.get_style_context().add_class("note-header")
        header.connect("button-press-event", self._on_header_press)
        hbox = Gtk.Box(spacing=2)
        header.add(hbox)

        self.title_stack = Gtk.Stack()
        self.title_stack.set_hhomogeneous(False)
        self.title_label = Gtk.Label(label=self.note["title"], xalign=0)
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_label.get_style_context().add_class("note-title")
        self.title_entry = Gtk.Entry()
        self.title_entry.set_width_chars(4)
        self.title_entry.get_style_context().add_class("title-entry")
        self.title_entry.connect("activate", lambda *_: self._finish_rename())
        self.title_entry.connect("focus-out-event", lambda *_: self._finish_rename())
        self.title_entry.connect("key-press-event", self._on_title_key)
        self.title_stack.add_named(self.title_label, "label")
        self.title_stack.add_named(self.title_entry, "entry")
        hbox.pack_start(self.title_stack, True, True, 0)

        self.count_label = Gtk.Label()
        self.count_label.get_style_context().add_class("count")
        hbox.pack_start(self.count_label, False, False, 0)

        for icon, tip, cb in (
            ("list-add-symbolic", "New note", self._popup_new_menu),
            ("open-menu-symbolic", "Note options", self._popup_menu),
            ("window-close-symbolic", "Hide note (it stays saved)", lambda b: self.hide_note()),
        ):
            btn = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.MENU)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_can_focus(False)
            btn.set_tooltip_text(tip)
            btn.connect("clicked", cb)
            hbox.pack_start(btn, False, False, 0)
        return header

    def _build_grip(self):
        grip = Gtk.EventBox()
        lbl = Gtk.Label(label="◢")
        lbl.get_style_context().add_class("grip")
        lbl.set_valign(Gtk.Align.END)
        grip.add(lbl)
        grip.set_tooltip_text("Drag to resize")
        grip.connect("realize", lambda w: w.get_window().set_cursor(
            Gdk.Cursor.new_from_name(w.get_display(), "se-resize")))
        grip.connect("button-press-event", lambda w, e: (
            self.begin_resize_drag(Gdk.WindowEdge.SOUTH_EAST, e.button,
                                   int(e.x_root), int(e.y_root), e.time), True)[1])
        return grip

    def _restore_position(self):
        x, y = self.note.get("x"), self.note.get("y")
        display = Gdk.Display.get_default()
        if x is not None and y is not None:
            for i in range(display.get_n_monitors()):
                g = display.get_monitor(i).get_workarea()
                if g.x <= x + 40 < g.x + g.width and g.y <= y + 10 < g.y + g.height:
                    self.move(x, y)
                    return
        # New note, or saved spot is off-screen (e.g. a monitor was unplugged):
        # place it explicitly on the monitor under the mouse pointer, cascaded.
        try:
            _, px, py = display.get_default_seat().get_pointer().get_position()
            monitor = display.get_monitor_at_point(px, py)
        except Exception:
            monitor = display.get_primary_monitor() or display.get_monitor(0)
        wa = monitor.get_workarea()
        step = (len(self.app.windows) % 8) * 30
        x = wa.x + max(0, (wa.width - self.note["width"]) // 2) + step
        y = wa.y + max(0, (wa.height - self.note["height"]) // 3) + step
        self.note.update(x=x, y=y)
        self.move(x, y)

    def apply_window_state(self):
        self.set_keep_above(self.note["on_top"])
        if self.note["sticky"]:
            self.stick()
        else:
            self.unstick()

    # state & saving -------------------------------------------------------
    def _changed(self):
        self._update_count()
        self.app.store.schedule_save()

    def _on_text_changed(self, buf):
        self.note["text"] = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        self.app.store.schedule_save()

    def _editables(self):
        found = []

        def walk(w):
            if isinstance(w, (Gtk.TextView, Gtk.Entry)):
                found.append(w)
            elif isinstance(w, Gtk.Container):
                for c in w.get_children():
                    walk(c)
        walk(self)
        return found

    def clear_selections(self, keep=None):
        for w in self._editables():
            if w is keep:
                continue
            if isinstance(w, Gtk.TextView):
                buf = w.get_buffer()
                if buf.get_has_selection():
                    it = buf.get_iter_at_mark(buf.get_insert())
                    buf.select_range(it, it)
            elif w.get_selection_bounds():
                pos = w.get_position()
                w.select_region(pos, pos)

    def _on_any_press(self, gesture, n_press, x, y):
        event = Gtk.get_current_event()
        target = Gtk.get_event_widget(event) if event is not None else None
        self.clear_selections(keep=target)

    def _on_focus_out(self, *_):
        # Focus also "leaves" while one of our own menus (e.g. right-click →
        # Copy) is open; only clear once another window really is active.
        def check():
            xid = active_window_xid(self.get_screen())
            gdk_win = self.get_window()
            if xid is not None and gdk_win is not None and xid != gdk_win.get_xid():
                self.clear_selections()
            return False
        GLib.timeout_add(200, check)
        return False

    def _text_snapshot(self):
        return {"data": self.note["text"], "focus": _cursor_offset(self.textview.get_buffer())}

    def _text_restore(self, snap):
        self.textview.get_buffer().set_text(snap["data"])
        _place_cursor(self.textview, snap["focus"])

    def do_undo(self):
        if self.title_stack.get_visible_child_name() == "entry":
            self._finish_rename()
        if not self.undo.undo():
            self.error_bell()

    def do_redo(self):
        if self.title_stack.get_visible_child_name() == "entry":
            self._finish_rename()
        if not self.undo.redo():
            self.error_bell()

    def _update_count(self):
        if self.note["type"] == "todo":
            done, total = self.body.counts()
            self.count_label.set_text(f"{done}/{total}" if total else "")

    def _on_configure(self, *_):
        if self._geom_pending is None:
            self._geom_pending = GLib.timeout_add(250, self._record_geometry)
        return False

    def _record_geometry(self):
        self._geom_pending = None
        if not self.get_visible():
            return False
        x, y = self.get_position()
        w, h = self.get_size()
        n = self.note
        if (n["x"], n["y"], n["width"], n["height"]) != (x, y, w, h):
            n.update(x=x, y=y, width=w, height=h)
            self.app.store.schedule_save()
        return False

    # visibility -----------------------------------------------------------
    def show_note(self):
        if self.note["hidden"]:
            self.note["hidden"] = False
            self.app.store.schedule_save()
        self.show()
        self.apply_window_state()
        self.present()

    def hide_note(self):
        self._record_geometry()
        self.note["hidden"] = True
        self.hide()
        self.app.store.schedule_save()
        self.app.refresh_tray()

    def _on_delete_event(self, *_):
        self.hide_note()
        return True

    # header interactions ----------------------------------------------------
    def _on_header_press(self, widget, event):
        # Presses on the header's buttons bubble up here too. Starting a window
        # move for those made the window manager hold the pointer, so the menu
        # opened by the button couldn't grab it and wouldn't close on outside clicks.
        # (Check the widget, not the GdkWindow: the title's Gtk.Stack has its
        # own internal window, so a window check also blocked dragging the title.)
        target = Gtk.get_event_widget(event)
        while target is not None and target is not widget:
            if isinstance(target, Gtk.Button):
                return False
            target = target.get_parent()
        if event.type == Gdk.EventType._2BUTTON_PRESS and event.button == 1:
            self.start_rename()
        elif event.type == Gdk.EventType.BUTTON_PRESS and event.button == 1:
            self.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
        elif event.type == Gdk.EventType.BUTTON_PRESS and event.button == 3:
            self._popup_menu(None, event)
        return True

    def start_rename(self):
        self.title_entry.set_text(self.note["title"])
        self.title_stack.set_visible_child_name("entry")
        self.title_entry.grab_focus()

    def _finish_rename(self, cancel=False):
        if self.title_stack.get_visible_child_name() != "entry":
            return False
        if not cancel:
            title = self.title_entry.get_text().strip() or self.note["title"]
            self.note["title"] = title
            self.title_label.set_text(title)
            self.set_title(title)
            self.app.store.schedule_save()
            self.app.refresh_tray()
        self.title_stack.set_visible_child_name("label")
        return False

    def _on_title_key(self, entry, event):
        if event.keyval == Gdk.KEY_Escape:
            self._finish_rename(cancel=True)
            return True
        return False

    def _on_key(self, widget, event):
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK
        if not ctrl:
            return False
        k = Gdk.keyval_to_lower(event.keyval)
        shift = event.state & Gdk.ModifierType.SHIFT_MASK
        if k == Gdk.KEY_z and not shift:
            self.do_undo()
        elif k == Gdk.KEY_y or (k == Gdk.KEY_z and shift):
            self.do_redo()
        elif k == Gdk.KEY_n:
            self.app.create_note("text", near=self)
        elif k == Gdk.KEY_t:
            self.app.create_note("todo", near=self)
        elif k == Gdk.KEY_w:
            self.hide_note()
        else:
            return False
        return True

    # menus ------------------------------------------------------------------
    def _show_menu(self, menu, widget, event=None):
        self._menu = menu  # keep a reference so it isn't garbage collected
        menu.show_all()
        if widget is not None:
            menu.popup_at_widget(widget, Gdk.Gravity.SOUTH_WEST, Gdk.Gravity.NORTH_WEST,
                                 event or Gtk.get_current_event())
        else:
            menu.popup_at_pointer(event)
        self.track_menu(menu)

    def track_menu(self, menu):
        """Close `menu` when the user clicks outside the app.

        The app runs through XWayland, which never receives clicks on native
        Wayland windows or the desktop, so the menu's pointer grab can't see
        them. Such a click does change which window the window manager
        reports as active (_NET_ACTIVE_WINDOW), so watch that while open.
        """
        screen = self.get_screen()
        start = active_window_xid(screen)

        def poll():
            if not menu.get_visible():
                return False
            now = active_window_xid(screen)
            if start is not None and now is not None and now != start:
                menu.popdown()
                return False
            return True

        GLib.timeout_add(150, poll)

    def _popup_new_menu(self, button):
        menu = Gtk.Menu()
        _item(menu, "New Text Note", lambda *_: self.app.create_note("text", near=self))
        _item(menu, "New To-Do List", lambda *_: self.app.create_note("todo", near=self))
        self._show_menu(menu, button)

    def _popup_menu(self, button, event=None):
        n = self.note
        menu = Gtk.Menu()
        _item(menu, "Undo  (Ctrl+Z)", lambda *_: self.do_undo()).set_sensitive(bool(self.undo.undo_list))
        _item(menu, "Redo  (Ctrl+Y)", lambda *_: self.do_redo()).set_sensitive(bool(self.undo.redo_list))
        menu.append(Gtk.SeparatorMenuItem())

        color_menu = Gtk.Menu()
        group = []
        for name in COLORS:
            mi = Gtk.RadioMenuItem.new_with_label(group, name.capitalize())
            group = mi.get_group()
            mi.set_active(name == n["color"])
            mi.connect("toggled", lambda m, c=name: m.get_active() and self.set_color(c))
            color_menu.append(mi)
        color_item = Gtk.MenuItem(label="Colour")
        color_item.set_submenu(color_menu)
        menu.append(color_item)
        _item(menu, "Font…", lambda *_: self.choose_font())
        _item(menu, "Rename…", lambda *_: self.start_rename())
        _check(menu, "Always on Top", n["on_top"], lambda v: self._set_flag("on_top", v))
        _check(menu, "Show on All Workspaces", n["sticky"], lambda v: self._set_flag("sticky", v))

        if n["type"] == "todo":
            menu.append(Gtk.SeparatorMenuItem())
            _check(menu, "Move Ticked Tasks to Bottom", n.get("sort_done", False),
                   lambda v: self.body.set_sort_done(v))
            _item(menu, "Check All", lambda *_: self.body.set_all(True))
            _item(menu, "Uncheck All", lambda *_: self.body.set_all(False))
            _item(menu, "Clear Completed Tasks", lambda *_: self.body.clear_completed())
            _item(menu, "Delete All Tasks…", lambda *_: self.confirm_delete_all())

        menu.append(Gtk.SeparatorMenuItem())
        _item(menu, "New Text Note", lambda *_: self.app.create_note("text", near=self))
        _item(menu, "New To-Do List", lambda *_: self.app.create_note("todo", near=self))
        _item(menu, "Show All Notes", lambda *_: self.app.show_all_notes())
        menu.append(Gtk.SeparatorMenuItem())
        _item(menu, "Hide Note", lambda *_: self.hide_note())
        _item(menu, "Delete Note…", lambda *_: self.confirm_delete())
        _item(menu, f"Quit {APP_NAME}", lambda *_: self.app.quit_app())
        self._show_menu(menu, button, event)

    def _set_flag(self, key, value):
        self.note[key] = value
        self.apply_window_state()
        self.app.store.schedule_save()

    def set_color(self, name):
        ctx = self.get_style_context()
        ctx.remove_class(f"c-{self.note['color']}")
        ctx.add_class(f"c-{name}")
        self.note["color"] = name
        self.app.store.schedule_save()

    def choose_font(self):
        dlg = Gtk.FontChooserDialog(title="Note Font", transient_for=self)
        if self.note["font"]:
            dlg.set_font(self.note["font"])
        reset = dlg.add_button("Default", Gtk.ResponseType.REJECT)
        reset.set_tooltip_text("Use the system font")
        resp = dlg.run()
        if resp == Gtk.ResponseType.OK:
            self.note["font"] = dlg.get_font() or ""
        elif resp == Gtk.ResponseType.REJECT:
            self.note["font"] = ""
        dlg.destroy()
        self._apply_font()
        self.app.store.schedule_save()

    def _apply_font(self):
        screen = Gdk.Screen.get_default()
        if self.font_provider is not None:
            Gtk.StyleContext.remove_provider_for_screen(screen, self.font_provider)
            self.font_provider = None
        if not self.note["font"]:
            return
        fd = Pango.FontDescription.from_string(self.note["font"])
        rules = []
        if fd.get_family():
            rules.append(f'font-family: "{fd.get_family()}";')
        if fd.get_size():
            rules.append(f"font-size: {fd.get_size() / Pango.SCALE:g}pt;")
        rules.append(f"font-weight: {int(fd.get_weight())};")
        if fd.get_style() == Pango.Style.ITALIC:
            rules.append("font-style: italic;")
        sel = f"#{self.get_name()}"
        css = f"{sel} textview, {sel} textview text, {sel} entry.add-entry {{ {' '.join(rules)} }}"
        self.font_provider = Gtk.CssProvider()
        self.font_provider.load_from_data(css.encode())
        Gtk.StyleContext.add_provider_for_screen(
            screen, self.font_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)

    def confirm_delete_all(self):
        if not self.note["items"]:
            return
        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.NONE,
            text=f"Delete all {len(self.note['items'])} tasks in “{self.note['title']}”?")
        dlg.format_secondary_text("You can bring them back with Ctrl+Z.")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Delete All", Gtk.ResponseType.ACCEPT).get_style_context().add_class(
            "destructive-action")
        resp = dlg.run()
        dlg.destroy()
        if resp == Gtk.ResponseType.ACCEPT:
            self.body.delete_all()

    def confirm_delete(self):
        empty = not (self.note["text"].strip() or self.note["items"])
        if not empty:
            dlg = Gtk.MessageDialog(
                transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.NONE,
                text=f"Delete “{self.note['title']}”?")
            dlg.format_secondary_text("This note will be removed permanently.")
            dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dlg.add_button("Delete", Gtk.ResponseType.ACCEPT).get_style_context().add_class(
                "destructive-action")
            resp = dlg.run()
            dlg.destroy()
            if resp != Gtk.ResponseType.ACCEPT:
                return
        self.app.delete_note(self)


def _item(menu, label, cb):
    mi = Gtk.MenuItem(label=label)
    mi.connect("activate", cb)
    menu.append(mi)
    return mi


def _check(menu, label, active, cb):
    mi = Gtk.CheckMenuItem(label=label)
    mi.set_active(active)
    mi.connect("toggled", lambda m: cb(m.get_active()))
    menu.append(mi)
    return mi


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------
class StickyApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, register_session=True)
        self.store = Store()
        self.windows = []
        self.indicator = None
        self.started = False

    def do_startup(self):
        Gtk.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(BASE_CSS.encode())
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_USER)
        self.store.load()
        self.hold()  # keep running while all notes are hidden
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self._on_signal)
        self.connect("query-end", lambda *_: self.store.save_now())
        self._setup_tray()

    def do_activate(self):
        if self.started:  # launched again (dock icon / menu) -> bring notes back
            self.show_all_notes()
            return
        self.started = True
        if self.store.first_run:
            self.store.notes.append(new_note("todo", title="Welcome to StickyToDo", items=[
                {"text": "Type in the box below and press Enter to add a task", "done": False},
                {"text": "Click the box to tick a task off", "done": True},
                {"text": "Drag the title bar to move, ◢ corner to resize", "done": False},
                {"text": "Double-click the title to rename", "done": False},
                {"text": "＋ makes a text note or a to-do list", "done": False},
                {"text": "☰ menu: colour, font, always on top, delete", "done": False},
                {"text": "Drag ⋮⋮ to reorder (even into another list)", "done": False},
                {"text": "Press Tab to make a subtask", "done": False, "level": 1},
                {"text": "Shift+Tab moves it back out", "done": False, "level": 1},
                {"text": "Right-click a task for more options", "done": False},
                {"text": "Ctrl+Z undoes anything, Ctrl+Y redoes it", "done": False},
            ], width=330, height=360))
            self.store.save_now()
        any_visible = any(not n["hidden"] for n in self.store.notes)
        for note in self.store.notes:
            if not any_visible and self.indicator is None:
                note["hidden"] = False  # no tray: never start fully invisible
            self._open_window(note)
        if not self.store.notes:
            self.create_note("text")
        self.refresh_tray()

    def _open_window(self, note):
        win = NoteWindow(self, note)
        self.windows.append(win)
        if not note["hidden"]:
            win.show()
            win.apply_window_state()
        return win

    def create_note(self, kind, near=None):
        note = new_note(kind)
        if near is not None:
            x, y = near.get_position()
            note.update(x=x + 30, y=y + 30)
        self.store.notes.append(note)
        win = self._open_window(note)
        win.present()
        if kind == "todo":
            win.body.add_entry.grab_focus()
        else:
            win.textview.grab_focus()
        self.store.save_now()
        self.refresh_tray()
        return win

    def delete_note(self, win):
        self.store.notes = [n for n in self.store.notes if n["id"] != win.note["id"]]
        self.windows.remove(win)
        if win.font_provider is not None:
            Gtk.StyleContext.remove_provider_for_screen(Gdk.Screen.get_default(), win.font_provider)
        win.destroy()
        self.store.save_now()
        self.refresh_tray()

    def show_all_notes(self):
        if not self.windows:
            self.create_note("text")
            return
        for win in self.windows:
            win.show_note()
        self.refresh_tray()

    def hide_all_notes(self):
        for win in self.windows:
            win.hide_note()

    def quit_app(self):
        for win in self.windows:
            win._record_geometry()
        self.store.save_now()
        self.quit()

    def do_shutdown(self):
        self.store.save_now()
        Gtk.Application.do_shutdown(self)

    def _on_signal(self, *_):
        self.quit_app()
        return False

    # tray -------------------------------------------------------------------
    def _setup_tray(self):
        if AppIndicator is None:
            return
        theme = Gtk.IconTheme.get_default()
        icon = "stickytodo" if theme.has_icon("stickytodo") else "accessories-text-editor"
        self.indicator = AppIndicator.Indicator.new(
            "stickytodo", icon, AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.indicator.set_title(APP_NAME)

    def refresh_tray(self):
        if self.indicator is None:
            return
        menu = Gtk.Menu()
        _item(menu, "New Text Note", lambda *_: self.create_note("text"))
        _item(menu, "New To-Do List", lambda *_: self.create_note("todo"))
        menu.append(Gtk.SeparatorMenuItem())
        _item(menu, "Show All Notes", lambda *_: self.show_all_notes())
        _item(menu, "Hide All Notes", lambda *_: self.hide_all_notes())
        if self.windows:
            menu.append(Gtk.SeparatorMenuItem())
            for win in self.windows:
                mark = "☐" if win.note["hidden"] else "▣"
                icon = "✓" if win.note["type"] == "todo" else "✎"
                _item(menu, f"{mark} {icon} {win.note['title']}", lambda *_, w=win: (
                    w.show_note(), GLib.idle_add(self.refresh_tray)))
        menu.append(Gtk.SeparatorMenuItem())
        _item(menu, f"Quit {APP_NAME}", lambda *_: self.quit_app())
        menu.show_all()
        self._tray_menu = menu
        self.indicator.set_menu(menu)


def main():
    GLib.set_prgname("stickytodo")
    GLib.set_application_name(APP_NAME)
    return StickyApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
