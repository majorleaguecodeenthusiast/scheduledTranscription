import os
import re
import sys
import json
import queue
import shutil
import socket
import threading
from datetime import datetime
import tkinter as tk
from tkinter import messagebox, ttk, filedialog
import geocoder

# Setup Directory and Subfolder Paths
# When packaged as an .exe, __file__ points into a temp folder that is deleted on exit, so data must live
# next to the .exe instead.
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CALENDARS_DIR = os.path.join(BASE_DIR, "Calendars")
TRANSCRIPTIONS_DIR = os.path.join(BASE_DIR, "Transcriptions")
PROMPTS_PATH = os.path.join(BASE_DIR, "Class_Prompts.json")          # read by listener.pyw
GUI_STATE_PATH = os.path.join(BASE_DIR, "schedule_gui_state.json")   # remembers the last opened calendar
os.makedirs(CALENDARS_DIR, exist_ok=True)

# Colours shared by the dialogs
BG = "#2b2b2b"
FIELD_BG = "#3c3f41"
FG = "#ffffff"
ACCENT = "#007acc"
MUTED = "#aaaaaa"
ENTRY_KWARGS = {
    "bg": FIELD_BG, "fg": FG,
    "disabledbackground": FIELD_BG, "disabledforeground": "#777777",
    "insertbackground": "white", "relief": "solid", "bd": 1,
}

SUMMARY_TASK = ("Summarize this text, adding nothing, but making the information clearer, "
                "more organized, and brief.")


# ---------------------------------------------------------------- small JSON helpers
def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------- calendar file helpers
def calendar_name(path):
    return os.path.splitext(os.path.basename(path))[0]


def list_calendar_files():
    try:
        return sorted(
            os.path.join(CALENDARS_DIR, f) for f in os.listdir(CALENDARS_DIR)
            if f.lower().endswith(".json") and not f.startswith(".")
        )
    except OSError:
        return []


def create_calendar_file(name):
    path = os.path.join(CALENDARS_DIR, name + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump([], f, indent=4)
    return path


def next_calendar_name():
    """Calendar<n>, one higher than any existing Calendar<n> (case-insensitive)."""
    max_num = 0
    for p in list_calendar_files():
        m = re.fullmatch(r"calendar(\d+)", calendar_name(p), flags=re.IGNORECASE)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"Calendar{max_num + 1}"


_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def sanitize_calendar_name(name):
    """Make a user-typed name safe as a file AND folder name. Returns '' if nothing usable is left."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "")
    name = re.sub(r"\s+", " ", name).strip()
    if name.lower().endswith(".json"):
        name = name[:-5]
    name = name.strip(" .")[:60].strip(" .")
    if name.upper() in _RESERVED:
        return ""
    return name


def pick_startup_calendar():
    """Last calendar that was open, else the most recently edited one, else a fresh Calendar1."""
    state = read_json(GUI_STATE_PATH, {})
    last = state.get("last_calendar") if isinstance(state, dict) else None
    if last and os.path.exists(last):
        return last
    files = list_calendar_files()
    if files:
        return max(files, key=os.path.getmtime)
    return create_calendar_file("Calendar1")


def remember_calendar(path):
    try:
        write_json_atomic(GUI_STATE_PATH, {"last_calendar": path})
    except Exception:
        pass


def _merge_move(src, dst):
    """Move src into dst, merging folders. Existing files in dst are never overwritten."""
    if not os.path.exists(dst):
        os.rename(src, dst)
        return
    for entry in os.listdir(src):
        s, d = os.path.join(src, entry), os.path.join(dst, entry)
        if os.path.isdir(s) and os.path.isdir(d):
            _merge_move(s, d)
        elif not os.path.exists(d):
            os.rename(s, d)
    try:
        os.rmdir(src)
    except OSError:
        pass


def move_transcriptions(old_name, new_name):
    """Keep recordings with their calendar: Transcriptions/<old> -> Transcriptions/<new>.
    Returns an error string, or None on success / nothing to do."""
    old_dir = os.path.join(TRANSCRIPTIONS_DIR, old_name)
    new_dir = os.path.join(TRANSCRIPTIONS_DIR, new_name)
    if not os.path.isdir(old_dir):
        return None
    try:
        if os.path.normcase(old_dir) == os.path.normcase(new_dir):
            tmp = old_dir + "__renaming"
            os.rename(old_dir, tmp)
            os.rename(tmp, new_dir)
        else:
            _merge_move(old_dir, new_dir)
        return None
    except Exception as e:
        return str(e)


# ---------------------------------------------------------------- class prompt helpers
def _norm_key(s):
    return re.sub(r"\s+", " ", str(s)).strip().casefold()


def load_class_prompts():
    data = read_json(PROMPTS_PATH, {})
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def save_class_prompts(prompts):
    write_json_atomic(PROMPTS_PATH, prompts)


def unique_class_names(blocks):
    """Each distinct class name once (case-insensitive), alphabetical. Unnamed blocks are skipped."""
    seen = {}
    for b in blocks:
        if not isinstance(b, dict):
            continue
        name = re.sub(r"\s+", " ", str(b.get("name", ""))).strip()
        if name and _norm_key(name) not in seen:
            seen[_norm_key(name)] = name
    return sorted(seen.values(), key=str.casefold)


def prompt_for(prompts, class_name):
    key = _norm_key(class_name)
    for k, v in prompts.items():
        if _norm_key(k) == key:
            return v
    return ""


def set_prompt(prompts, class_name, text):
    """Returns a copy of prompts with class_name set to text (blank text removes it)."""
    key = _norm_key(class_name)
    out = {k: v for k, v in prompts.items() if _norm_key(k) != key}
    text = text.strip()
    if text:
        out[class_name] = text
    return out


def prompt_preview(text):
    text = text.strip()
    if not text:
        return "No prompt set: this class's transcripts are simply summarized as they are."
    return f'The AI is told:  {SUMMARY_TASK} This is your persona, "{text}"'


# ---------------------------------------------------------------- dialogs
def center_on(win, parent, w, h):
    parent.update_idletasks()
    x = parent.winfo_rootx() + max(0, (parent.winfo_width() - w) // 2)
    y = parent.winfo_rooty() + max(0, (parent.winfo_height() - h) // 3)
    win.geometry(f"{w}x{h}+{x}+{y}")


def ask_text(parent, title, prompt, initial=""):
    """Small dark modal asking for one line of text. Returns the text, or None if cancelled."""
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.configure(bg=BG)
    dlg.transient(parent)
    dlg.resizable(False, False)
    result = {"value": None}

    ttk.Label(dlg, text=prompt).pack(anchor="w", padx=16, pady=(16, 4))
    var = tk.StringVar(value=initial)
    entry = tk.Entry(dlg, textvariable=var, width=42, **ENTRY_KWARGS)
    entry.pack(fill=tk.X, padx=16, pady=(0, 12), ipady=3)

    def ok(event=None):
        result["value"] = var.get()
        dlg.destroy()

    def cancel(event=None):
        dlg.destroy()

    btns = ttk.Frame(dlg)
    btns.pack(fill=tk.X, padx=16, pady=(0, 16))
    ttk.Button(btns, text="OK", command=ok).pack(side=tk.RIGHT)
    ttk.Button(btns, text="Cancel", command=cancel).pack(side=tk.RIGHT, padx=(0, 6))
    entry.bind("<Return>", ok)
    dlg.bind("<Escape>", cancel)
    dlg.protocol("WM_DELETE_WINDOW", cancel)

    center_on(dlg, parent, 420, 130)
    dlg.update_idletasks()
    dlg.grab_set()
    entry.focus_set()
    entry.select_range(0, tk.END)
    parent.wait_window(dlg)
    return result["value"]


class PromptDialog:
    """Click through each unique class and give it an (optional) summary persona. Saves as you type."""

    def __init__(self, parent, class_names, start_name=None):
        self.parent = parent
        self.names = list(class_names)
        self.index = 0
        if start_name:
            for i, n in enumerate(self.names):
                if _norm_key(n) == _norm_key(start_name):
                    self.index = i
        self.prompts = load_class_prompts()
        self.save_job = None
        self.loading = False

        win = self.win = tk.Toplevel(parent)
        win.title("Class Summary Prompts")
        win.configure(bg=BG)
        win.transient(parent)
        win.minsize(560, 480)
        win.option_add("*TCombobox*Listbox.background", FIELD_BG)
        win.option_add("*TCombobox*Listbox.foreground", FG)
        win.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        win.option_add("*TCombobox*Listbox.selectForeground", FG)
        style = ttk.Style()
        style.map("TCombobox", fieldbackground=[("readonly", FIELD_BG)], foreground=[("readonly", FG)],
                  background=[("readonly", "#444444")])

        outer = ttk.Frame(win, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        top = ttk.Frame(outer)
        top.pack(fill=tk.X)
        self.counter = ttk.Label(top, text="", font=("Arial", 9, "italic"))
        self.counter.pack(side=tk.LEFT)
        self.combo = ttk.Combobox(top, state="readonly", width=38)
        self.combo.pack(side=tk.RIGHT)
        self.combo.bind("<<ComboboxSelected>>", lambda e: self.show(self.combo.current()))

        self.name_lbl = ttk.Label(outer, text="", font=("Arial", 15, "bold"), wraplength=520)
        self.name_lbl.pack(anchor="w", pady=(12, 2))
        ttk.Label(outer, justify="left", wraplength=520, foreground=MUTED,
                  text="Optional. Describe who the summary should be written as (a persona). It only changes how the "
                       "summary is written and organized, nothing is added to it. Leave blank to summarize as is."
                  ).pack(anchor="w", pady=(0, 8))

        text_box = ttk.Frame(outer)
        text_box.pack(fill=tk.BOTH, expand=True)
        self.text = tk.Text(text_box, height=9, wrap="word", undo=True, bg=FIELD_BG, fg=FG,
                            insertbackground="white", relief="solid", bd=1, font=("Arial", 10), padx=6, pady=6)
        sb = ttk.Scrollbar(text_box, orient="vertical", command=self.text.yview)
        self.text.config(yscrollcommand=sb.set)
        self.text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.text.bind("<KeyRelease>", self.on_edit)
        self.text.bind("<<Paste>>", lambda e: win.after(50, self.on_edit))
        self.text.bind("<<Cut>>", lambda e: win.after(50, self.on_edit))

        self.preview = ttk.Label(outer, text="", wraplength=520, justify="left", foreground=MUTED,
                                 font=("Arial", 9, "italic"))
        self.preview.pack(anchor="w", pady=(8, 0))
        self.status = ttk.Label(outer, text="", foreground="#4e9a37")
        self.status.pack(anchor="w", pady=(4, 8))

        btns = ttk.Frame(outer)
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="\u25c0  Previous", command=lambda: self.step(-1)).pack(side=tk.LEFT)
        ttk.Button(btns, text="Next  \u25b6", command=lambda: self.step(1)).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(btns, text="Close", command=self.close).pack(side=tk.RIGHT)
        ttk.Button(btns, text="Clear this prompt", command=self.clear).pack(side=tk.RIGHT, padx=(0, 6))

        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda e: self.close())
        center_on(win, parent, 640, 540)
        self.show(self.index, save_first=False)
        win.grab_set()
        self.text.focus_set()

    # ---- state ----
    def labels(self):
        return [("\u2713  " if prompt_for(self.prompts, n).strip() else "      ") + n for n in self.names]

    def current_text(self):
        return self.text.get("1.0", "end-1c")

    def show(self, index, save_first=True):
        if save_first:
            self.commit()
        self.index = index % len(self.names)
        name = self.names[self.index]
        self.loading = True
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", prompt_for(self.prompts, name))
        self.text.edit_reset()
        self.loading = False
        self.name_lbl.config(text=name)
        self.counter.config(text=f"Class {self.index + 1} of {len(self.names)}")
        self.combo["values"] = self.labels()
        self.combo.current(self.index)
        self.refresh_status()

    def step(self, delta):
        self.show(self.index + delta)

    def refresh_status(self, saved=False):
        text = self.current_text()
        self.preview.config(text=prompt_preview(text))
        if saved:
            self.status.config(text="Saved \u2713")
        else:
            self.status.config(text="" if not text.strip() else "Prompt set \u2713")

    def on_edit(self, event=None):
        if self.loading:
            return
        self.refresh_status()
        if self.save_job is not None:
            self.win.after_cancel(self.save_job)
        self.save_job = self.win.after(500, self.commit)

    def commit(self):
        if self.save_job is not None:
            try:
                self.win.after_cancel(self.save_job)
            except Exception:
                pass
            self.save_job = None
        if not self.names:
            return
        name = self.names[self.index]
        text = self.current_text()
        fresh = load_class_prompts()                       # merge with anything saved meanwhile
        if prompt_for(fresh, name).strip() == text.strip():
            self.prompts = fresh
            return
        self.prompts = set_prompt(fresh, name, text)
        try:
            save_class_prompts(self.prompts)
            self.combo["values"] = self.labels()
            self.combo.current(self.index)
            self.refresh_status(saved=True)
        except Exception as e:
            messagebox.showerror("Could not save", f"Could not save {PROMPTS_PATH}:\n{e}", parent=self.win)

    def clear(self):
        self.text.delete("1.0", tk.END)
        self.commit()
        self.refresh_status()

    def close(self):
        self.commit()
        self.win.grab_release()
        self.win.destroy()

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]
HOURS = [
    "8:00 AM", "9:00 AM", "10:00 AM", "11:00 AM",
    "12:00 PM", "1:00 PM", "2:00 PM", "3:00 PM", 
    "4:00 PM", "5:00 PM", "6:00 PM", "7:00 PM", "8:00 PM"
]

class VisualScheduleApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Context-Aware Schedule Monitor")
        
        # Track current active calendar file (last one you had open, so renamed calendars still load)
        self.current_file_path = pick_startup_calendar()
        self.known_files = set(list_calendar_files())

        # Maximize window by default to fit monitor resolution while keeping title bar & control buttons
        try:
            self.root.state('zoomed')
        except tk.TclError:
            try:
                self.root.attributes('-zoomed', True)
            except tk.TclError:
                self.root.geometry("1150x800")

        # Dark Theme Styling Configuration
        style = ttk.Style()
        style.theme_use("clam")
        
        style.configure(".", background="#2b2b2b", foreground="#ffffff", fieldbackground="#3c3f41")
        style.configure("TLabel", background="#2b2b2b", foreground="#ffffff")
        style.configure("TLabelframe", background="#2b2b2b", foreground="#ffffff", bordercolor="#444444")
        style.configure("TLabelframe.Label", background="#2b2b2b", foreground="#ffffff", font=("Arial", 10, "bold"))
        style.configure("TButton", background="#444444", foreground="#ffffff", bordercolor="#555555")
        style.map("TButton", background=[('active', '#555555')])

        self.root.config(bg="#2b2b2b")

        # Clipboard & Hover Tracking State
        self.copied_block_data = None
        self.last_mouse_x = 0
        self.last_mouse_y = 0
        self.address_search_timer = None

        # Global Keyboard Shortcuts
        self.root.bind("<Control-c>", self.copy_block_shortcut)
        self.root.bind("<Control-v>", self.paste_block_shortcut)
        self.root.bind("<Control-x>", self.cut_block_shortcut)
        self.root.bind("<Delete>", self.delete_block_shortcut)
        self.root.bind("<BackSpace>", self.delete_block_shortcut)

        main_pane = ttk.PanedWindow(root, orient=tk.HORIZONTAL)
        main_pane.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # --- LEFT PANEL: File Management, Inline Editor & List ---
        left_frame = ttk.Frame(main_pane, padding=10)
        main_pane.add(left_frame, weight=1)

        # File Management Section
        file_mgmt_group = ttk.LabelFrame(left_frame, text=" Calendar Files ", padding=10)
        file_mgmt_group.pack(fill=tk.X, pady=(0, 10))

        self.cal_label = ttk.Label(file_mgmt_group, text=f"Active: {calendar_name(self.current_file_path)}", font=("Arial", 9, "italic"))
        self.cal_label.pack(anchor="w", pady=(0, 6))
        self.cal_label.bind("<Double-Button-1>", self.rename_calendar)

        file_btn_box = ttk.Frame(file_mgmt_group)
        file_btn_box.pack(fill=tk.X)

        new_cal_btn = ttk.Button(file_btn_box, text="New Calendar", command=self.create_new_calendar)
        new_cal_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 3))

        open_cal_btn = ttk.Button(file_btn_box, text="Open Calendar", command=self.open_calendar_dialog)
        open_cal_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=3)

        rename_cal_btn = ttk.Button(file_btn_box, text="Rename", command=self.rename_calendar)
        rename_cal_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(3, 0))

        prompts_btn = ttk.Button(file_mgmt_group, text="Class Summary Prompts...", command=self.open_prompts_dialog)
        prompts_btn.pack(fill=tk.X, pady=(8, 0))

        # Editor Section
        self.editor_group = ttk.LabelFrame(left_frame, text=" Edit Selected Block ", padding=10)
        self.editor_group.pack(fill=tk.X, pady=(0, 10))

        entry_kwargs = {
            "bg": "#3c3f41", "fg": "#ffffff", 
            "disabledbackground": "#3c3f41", "disabledforeground": "#777777",
            "insertbackground": "white", "relief": "solid", "bd": 1
        }

        ttk.Label(self.editor_group, text="Name:").pack(anchor="w", pady=(2, 0))
        self.name_e = tk.Entry(self.editor_group, **entry_kwargs)
        self.name_e.pack(fill=tk.X, pady=(2, 8), ipady=3)
        self.name_e.bind("<KeyRelease>", self.auto_save_edit)
        self.name_e.bind("<Control-BackSpace>", self.ctrl_backspace_handler)
        self.name_e.bind("<Return>", lambda e: self.root.focus_set())

        ttk.Label(self.editor_group, text="Address:").pack(anchor="w", pady=(2, 0))
        self.addr_e = tk.Entry(self.editor_group, **entry_kwargs)
        self.addr_e.pack(fill=tk.X, pady=(2, 8), ipady=3)
        self.addr_e.bind("<KeyRelease>", self.on_address_key_release)
        self.addr_e.bind("<FocusOut>", self.validate_address_on_focus_out)
        self.addr_e.bind("<Control-BackSpace>", self.ctrl_backspace_handler)
        self.addr_e.bind("<Return>", lambda e: self.root.focus_set())

        self.valid_address_suggestions = []
        self.suggestion_window = None
        self.sugg_listbox = None

        time_frame = ttk.Frame(self.editor_group)
        time_frame.pack(fill=tk.X, pady=2)

        sub_f1 = ttk.Frame(time_frame)
        sub_f1.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
        ttk.Label(sub_f1, text="Start:").pack(anchor="w")
        self.start_e = tk.Entry(sub_f1, **entry_kwargs)
        self.start_e.pack(fill=tk.X, pady=2, ipady=3)
        self.start_e.bind("<KeyRelease>", self.auto_save_edit)
        self.start_e.bind("<Control-BackSpace>", self.ctrl_backspace_handler)
        self.start_e.bind("<Return>", lambda e: self.root.focus_set())

        sub_f2 = ttk.Frame(time_frame)
        sub_f2.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(5, 0))
        ttk.Label(sub_f2, text="End:").pack(anchor="w")
        self.end_e = tk.Entry(sub_f2, **entry_kwargs)
        self.end_e.pack(fill=tk.X, pady=2, ipady=3)
        self.end_e.bind("<KeyRelease>", self.auto_save_edit)
        self.end_e.bind("<Control-BackSpace>", self.ctrl_backspace_handler)
        self.end_e.bind("<Return>", lambda e: self.root.focus_set())

        btn_box = ttk.Frame(self.editor_group)
        btn_box.pack(fill=tk.X, pady=(10, 0))
        
        self.del_btn = ttk.Button(btn_box, text="Delete Block", command=self.delete_current_edit)
        self.del_btn.pack(side=tk.LEFT, expand=True, fill=tk.X)

        self.set_editor_state(False)

        manage_group = ttk.LabelFrame(left_frame, text=" Scheduled Blocks ", padding=10)
        manage_group.pack(fill=tk.BOTH, expand=True, pady=5)

        self.listbox = tk.Listbox(manage_group, font=("Consolas", 9), bg="#1e1e1e", fg="#ffffff", selectbackground="#007acc", selectforeground="#ffffff", relief="flat", highlightthickness=0)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        
        scrollbar = ttk.Scrollbar(manage_group, orient="vertical", command=self.listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.config(yscrollcommand=scrollbar.set)
        self.listbox.bind("<<ListboxSelect>>", self.on_listbox_select)

        # --- RIGHT PANEL: Scrollable Calendar Grid ---
        right_frame = ttk.LabelFrame(main_pane, text="", padding=10)
        main_pane.add(right_frame, weight=4)

        canvas_container = ttk.Frame(right_frame)
        canvas_container.pack(fill=tk.BOTH, expand=True)

        self.canvas = tk.Canvas(canvas_container, bg="#1e1e1e", highlightthickness=0)
        
        self.canvas.bind("<Configure>", lambda e: self.draw_grid())
        self.canvas.bind("<Double-Button-1>", self.on_canvas_double_click)
        self.canvas.bind("<Button-1>", self.on_canvas_click)
        self.canvas.bind("<B1-Motion>", self.on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_canvas_release)
        self.canvas.bind("<Motion>", self.on_canvas_motion)

        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.block_rects = []
        self.resizing_index = None
        self.resizing_edge = None
        self.dragging_index = None
        self.drag_grab_offset = 0.0
        self.active_edit_index = None
        self.updating_ui = False

        self.refresh_ui()
        remember_calendar(self.current_file_path)
        self.root.after(2000, self.watch_calendar_file)

    def set_active_calendar(self, path):
        self.close_suggestions()
        self.current_file_path = path
        self.cal_label.config(text=f"Active: {calendar_name(path)}")
        remember_calendar(path)
        self.active_edit_index = None
        self.set_editor_state(False)
        self.refresh_ui()
        self.known_files = set(list_calendar_files())

    def watch_calendar_file(self):
        """If the open calendar file is renamed/removed outside the app (e.g. in File Explorer), follow it
        instead of silently recreating the old name."""
        try:
            listing = set(list_calendar_files())
            if not os.path.exists(self.current_file_path):
                new = sorted(listing - self.known_files)
                if len(new) == 1:
                    target = new[0]
                elif listing:
                    target = max(listing, key=os.path.getmtime)
                else:
                    target = create_calendar_file("Calendar1")
                self.set_active_calendar(target)
            else:
                self.known_files = listing
        except Exception:
            pass
        finally:
            self.root.after(2000, self.watch_calendar_file)

    def open_prompts_dialog(self):
        self.close_suggestions()
        self.root.focus_set()
        schedules = self.load_data()
        names = unique_class_names(schedules)
        if not names:
            messagebox.showinfo(
                "Class Summary Prompts",
                "There are no named classes in this calendar yet.\n\nAdd blocks and give them names first, "
                "then come back to set a prompt for each class.")
            return
        start = None
        if self.active_edit_index is not None and self.active_edit_index < len(schedules):
            start = schedules[self.active_edit_index].get("name")
        PromptDialog(self.root, names, start)

    def rename_calendar(self, event=None):
        self.close_suggestions()
        old_path = self.current_file_path
        old_name = calendar_name(old_path)
        answer = ask_text(self.root, "Rename Calendar", "New calendar name:", old_name)
        if answer is None:
            return
        new_name = sanitize_calendar_name(answer)
        if not new_name:
            messagebox.showwarning("Rename Calendar", "That name can't be used. Please type a different name.")
            return
        if new_name == old_name:
            return

        new_path = os.path.join(os.path.dirname(old_path), new_name + ".json")
        for other in list_calendar_files():
            if calendar_name(other).lower() == new_name.lower() and \
                    os.path.normcase(other) != os.path.normcase(old_path):
                messagebox.showwarning("Rename Calendar", f"A calendar named '{new_name}' already exists.")
                return
        try:
            if os.path.normcase(old_path) == os.path.normcase(new_path):      # only the letter case changes
                tmp = old_path + ".renaming"
                os.rename(old_path, tmp)
                os.rename(tmp, new_path)
            else:
                os.rename(old_path, new_path)
        except Exception as e:
            messagebox.showerror("Rename Calendar", f"Could not rename the calendar file:\n{e}")
            return

        problem = move_transcriptions(old_name, new_name)
        self.set_active_calendar(new_path)
        if problem:
            messagebox.showwarning(
                "Rename Calendar",
                f"The calendar was renamed, but its recordings folder could not be moved:\n{problem}\n\n"
                f"Your old recordings are still in Transcriptions\\{old_name}. Close the listener and move "
                f"them into Transcriptions\\{new_name} yourself if you want them together.")

    def create_new_calendar(self):
        self.close_suggestions()
        new_path = create_calendar_file(next_calendar_name())
        self.set_active_calendar(new_path)

    def open_calendar_dialog(self):
        self.close_suggestions()
        path = filedialog.askopenfilename(
            initialdir=CALENDARS_DIR,
            title="Open Calendar File",
            filetypes=[("JSON Files", "*.json")]
        )
        if path:
            self.set_active_calendar(os.path.normpath(path))

    def ctrl_backspace_handler(self, event):
        widget = event.widget
        try:
            cursor = widget.index(tk.INSERT)
            text = widget.get()
            if cursor > 0:
                sub = text[:cursor]
                words = sub.split()
                if words and sub.endswith(" "):
                    new_cursor = len(sub.rstrip())
                elif words:
                    last_word = words[-1]
                    new_cursor = sub.rfind(last_word)
                else:
                    new_cursor = 0
                widget.delete(new_cursor, cursor)
                self.auto_save_edit()
        except Exception:
            pass
        return "break"

    def copy_block_shortcut(self, event=None):
        if isinstance(self.root.focus_get(), tk.Entry):
            return
        if self.active_edit_index is not None:
            schedules = self.load_data()
            if 0 <= self.active_edit_index < len(schedules):
                self.copied_block_data = schedules[self.active_edit_index].copy()

    def cut_block_shortcut(self, event=None):
        if isinstance(self.root.focus_get(), tk.Entry):
            return
        if self.active_edit_index is not None:
            schedules = self.load_data()
            if 0 <= self.active_edit_index < len(schedules):
                self.copied_block_data = schedules[self.active_edit_index].copy()
                schedules.pop(self.active_edit_index)
                self.save_data(schedules)
                self.active_edit_index = None
                self.set_editor_state(False)
                self.refresh_ui()

    def delete_block_shortcut(self, event=None):
        if isinstance(self.root.focus_get(), tk.Entry):
            return
        self.delete_current_edit()

    def paste_block_shortcut(self, event=None):
        if isinstance(self.root.focus_get(), tk.Entry):
            return
        if not self.copied_block_data:
            return

        canvas_y = self.canvas.canvasy(self.last_mouse_y)
        width = self.canvas.winfo_width()
        left_margin = 75
        top_margin = 30

        if self.last_mouse_x < left_margin or canvas_y < top_margin:
            return

        col_width = (width - left_margin) / len(DAYS)
        col_idx = int((self.last_mouse_x - left_margin) / col_width)

        if 0 <= col_idx < len(DAYS):
            target_day = DAYS[col_idx]
            
            if target_day == self.copied_block_data.get('day'):
                return

            schedules = self.load_data()
            new_idx = len(schedules)

            new_item = self.copied_block_data.copy()
            new_item['day'] = target_day

            schedules.append(new_item)
            self.save_data(schedules)
            self.active_edit_index = new_idx
            self.refresh_ui()
            self.listbox.selection_set(new_idx)
            self.load_into_editor(new_idx)

    def set_editor_state(self, enabled=True):
        state = "normal" if enabled else "disabled"
        self.name_e.config(state=state)
        self.addr_e.config(state=state)
        self.start_e.config(state=state)
        self.end_e.config(state=state)
        self.del_btn.config(state=state)
        if not enabled:
            self.updating_ui = True
            self.name_e.delete(0, tk.END)
            self.addr_e.delete(0, tk.END)
            self.start_e.delete(0, tk.END)
            self.end_e.delete(0, tk.END)
            self.updating_ui = False
            self.close_suggestions()

    def load_data(self):
        if os.path.exists(self.current_file_path):
            try:
                with open(self.current_file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, list) else []
            except Exception:
                return []
        return []

    def save_data(self, data):
        os.makedirs(os.path.dirname(self.current_file_path), exist_ok=True)
        write_json_atomic(self.current_file_path, data)

    def refresh_ui(self):
        selected_idx = self.active_edit_index
        self.listbox.delete(0, tk.END)
        schedules = self.load_data()
        for idx, s in enumerate(schedules):
            name_disp = s['name'] if s['name'] else "Untitled"
            self.listbox.insert(tk.END, f"{s['day']} {s['start']} - {s['end']} : {name_disp}")
        
        self.draw_grid()

        if selected_idx is not None and selected_idx < len(schedules):
            self.listbox.selection_set(selected_idx)
        else:
            self.active_edit_index = None
            self.set_editor_state(False)

    def load_into_editor(self, index):
        schedules = self.load_data()
        if 0 <= index < len(schedules):
            self.active_edit_index = index
            item = schedules[index]
            
            self.updating_ui = True
            self.set_editor_state(True)
            self.name_e.delete(0, tk.END)
            self.name_e.insert(0, item['name'])
            self.addr_e.delete(0, tk.END)
            self.addr_e.insert(0, item['address'])
            self.start_e.delete(0, tk.END)
            self.start_e.insert(0, item['start'])
            self.end_e.delete(0, tk.END)
            self.end_e.insert(0, item['end'])
            self.updating_ui = False

    def on_address_key_release(self, event):
        if self.updating_ui:
            return
        
        self.auto_save_edit(event)

        if self.address_search_timer is not None:
            self.root.after_cancel(self.address_search_timer)
            self.address_search_timer = None

        query = self.addr_e.get().strip()
        if len(query) >= 3:
            self.address_search_timer = self.root.after(2000, lambda: self.fetch_address_suggestions(query))
        else:
            self.close_suggestions()

    def fetch_address_suggestions(self, query):
        try:
            results = geocoder.arcgis(query, maxRows=5)
            suggestions = []
            if results and results.ok:
                for r in results:
                    if r.address and r.address not in suggestions:
                        suggestions.append(r.address)
            
            self.valid_address_suggestions = suggestions
            self.root.after(0, lambda: self.show_suggestions(suggestions))
        except Exception:
            pass

    def show_suggestions(self, suggestions):
        if not suggestions or self.active_edit_index is None:
            self.close_suggestions()
            return

        if self.suggestion_window is None:
            self.suggestion_window = tk.Toplevel(self.root)
            self.suggestion_window.wm_overrideredirect(True)
            self.suggestion_window.attributes("-topmost", True)
            
            self.sugg_listbox = tk.Listbox(
                self.suggestion_window, 
                font=("Arial", 10), 
                bg="#3c3f41", 
                fg="#ffffff", 
                selectbackground="#007acc", 
                selectforeground="#ffffff",
                relief="solid", 
                bd=1,
                highlightthickness=0
            )
            self.sugg_listbox.pack(fill=tk.BOTH, expand=True)
            self.sugg_listbox.bind("<<ListboxSelect>>", self.on_suggestion_select)

        try:
            x = self.addr_e.winfo_rootx()
            y = self.addr_e.winfo_rooty() + self.addr_e.winfo_height()
            width = self.addr_e.winfo_width()
            height = min(len(suggestions) * 30, 150)
            
            self.suggestion_window.geometry(f"{width}x{height}+{x}+{y}")
            self.sugg_listbox.delete(0, tk.END)
            for item in suggestions:
                self.sugg_listbox.insert(tk.END, item)
            self.suggestion_window.deiconify()
        except Exception:
            pass

    def close_suggestions(self):
        if self.suggestion_window is not None:
            try:
                self.suggestion_window.destroy()
            except Exception:
                pass
            self.suggestion_window = None
            self.sugg_listbox = None

    def on_suggestion_select(self, event):
        if self.sugg_listbox is not None:
            selection = self.sugg_listbox.curselection()
            if selection:
                idx = selection[0]
                val = self.sugg_listbox.get(idx)
                self.updating_ui = True
                self.addr_e.delete(0, tk.END)
                self.addr_e.insert(0, val)
                self.updating_ui = False
                self.close_suggestions()
                self.auto_save_edit()
                self.root.focus_set()

    def validate_address_on_focus_out(self, event):
        def check_focus():
            try:
                current_focus = self.root.focus_get()
                if self.suggestion_window and current_focus in self.suggestion_window.winfo_children():
                    return
                if current_focus == self.addr_e:
                    return
            except Exception:
                pass

            self.close_suggestions()
            if self.updating_ui or self.active_edit_index is None:
                return
            current_val = self.addr_e.get().strip()
            if not current_val:
                return
            if current_val not in self.valid_address_suggestions:
                self.updating_ui = True
                self.addr_e.delete(0, tk.END)
                self.updating_ui = False
                self.auto_save_edit()

        self.root.after(250, check_focus)

    def auto_save_edit(self, event=None):
        if self.updating_ui or self.active_edit_index is None:
            return
        schedules = self.load_data()
        if self.active_edit_index >= len(schedules):
            return

        schedules[self.active_edit_index] = {
            "name": self.name_e.get(),
            "address": self.addr_e.get(),
            "day": schedules[self.active_edit_index]['day'],
            "start": self.start_e.get().strip().upper(),
            "end": self.end_e.get().strip().upper()
        }
        self.save_data(schedules)
        
        selected_idx = self.active_edit_index
        self.listbox.delete(0, tk.END)
        for idx, s in enumerate(schedules):
            name_disp = s['name'] if s['name'] else "Untitled"
            self.listbox.insert(tk.END, f"{s['day']} {s['start']} - {s['end']} : {name_disp}")
        if 0 <= selected_idx < len(schedules):
            self.listbox.selection_set(selected_idx)
        self.draw_grid()

    def delete_current_edit(self):
        self.close_suggestions()
        if self.active_edit_index is None:
            return
        schedules = self.load_data()
        if self.active_edit_index < len(schedules):
            schedules.pop(self.active_edit_index)
            self.save_data(schedules)
            self.active_edit_index = None
            self.set_editor_state(False)
            self.refresh_ui()

    def on_canvas_double_click(self, event):
        self.root.focus_set()
        self.close_suggestions()
        canvas_y = self.canvas.canvasy(event.y)
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        left_margin = 75
        top_margin = 30
        bottom_margin = 30

        if event.x < left_margin or canvas_y < top_margin:
            return

        col_width = (width - left_margin) / len(DAYS)
        available_height = max(550, height - top_margin - bottom_margin)
        row_height = available_height / 12

        col_idx = int((event.x - left_margin) / col_width)
        row_idx = int((canvas_y - top_margin) / row_height)

        if 0 <= col_idx < len(DAYS) and 0 <= row_idx < 12:
            day = DAYS[col_idx]
            start_hour = row_idx + 8
            end_hour = start_hour + 1

            def format_time(h):
                if h == 0 or h == 24: return "12:00 AM"
                elif h < 12: return f"{h}:00 AM"
                elif h == 12: return "12:00 PM"
                else: return f"{h-12}:00 PM"

            s_str = format_time(start_hour)
            e_str = format_time(end_hour)

            schedules = self.load_data()
            
            # Prevent creating a duplicate block in the exact same spot
            for item in schedules:
                if item.get('day') == day and item.get('start') == s_str and item.get('end') == e_str:
                    return

            new_idx = len(schedules)
            schedules.append({
                "name": "",
                "address": "",
                "day": day,
                "start": s_str,
                "end": e_str
            })
            self.save_data(schedules)
            self.active_edit_index = new_idx
            self.refresh_ui()
            self.listbox.selection_set(new_idx)
            self.load_into_editor(new_idx)

    def on_canvas_click(self, event):
        self.root.focus_set()
        canvas_y = self.canvas.canvasy(event.y)
        height = self.canvas.winfo_height()
        top_margin = 30
        bottom_margin = 30
        available_height = max(550, height - top_margin - bottom_margin)
        row_height = available_height / 12

        self.resizing_index = None
        self.resizing_edge = None
        self.dragging_index = None

        for x1, y1, x2, y2, idx in self.block_rects:
            if x1 <= event.x <= x2 and y1 <= canvas_y <= y1 + 8:
                self.resizing_index = idx
                self.resizing_edge = "top"
                break
            elif x1 <= event.x <= x2 and y2 - 8 <= canvas_y <= y2 + 4:
                self.resizing_index = idx
                self.resizing_edge = "bottom"
                break
            elif x1 <= event.x <= x2 and y1 <= canvas_y <= y2:
                self.close_suggestions()
                self.active_edit_index = idx
                self.load_into_editor(idx)
                self.listbox.selection_clear(0, tk.END)
                self.listbox.selection_set(idx)
                
                self.dragging_index = idx
                block_top_hour = (y1 - top_margin) / row_height + 8.0
                total_hours_from_top = (canvas_y - top_margin) / row_height + 8.0
                self.drag_grab_offset = total_hours_from_top - block_top_hour
                break
        self.draw_grid()

    def on_canvas_motion(self, event):
        self.last_mouse_x = event.x
        self.last_mouse_y = event.y

        canvas_y = self.canvas.canvasy(event.y)
        over_edge = False
        for x1, y1, x2, y2, idx in self.block_rects:
            if x1 <= event.x <= x2 and (y1 <= canvas_y <= y1 + 8 or y2 - 8 <= canvas_y <= y2 + 4):
                over_edge = True
                break
        if over_edge:
            self.canvas.config(cursor="sb_v_double_arrow")
        else:
            self.canvas.config(cursor="")

    def on_canvas_drag(self, event):
        self.last_mouse_x = event.x
        self.last_mouse_y = event.y
        canvas_y = self.canvas.canvasy(event.y)
        height = self.canvas.winfo_height()
        top_margin = 30
        bottom_margin = 30
        width = self.canvas.winfo_width()
        left_margin = 75
        available_height = max(550, height - top_margin - bottom_margin)
        row_height = available_height / 12

        if self.resizing_index is not None:
            schedules = self.load_data()
            if self.resizing_index < len(schedules):
                item = schedules[self.resizing_index]
                try:
                    start_dt = datetime.strptime(item['start'], "%I:%M %p")
                    end_dt = datetime.strptime(item['end'], "%I:%M %p")
                    start_hour_float = start_dt.hour + start_dt.minute / 60.0
                    end_hour_float = end_dt.hour + end_dt.minute / 60.0
                    if end_hour_float <= start_hour_float: end_hour_float = 20.0

                    total_hours_from_top = (canvas_y - top_margin) / row_height
                    snapped_hours = round(total_hours_from_top * 12) / 12.0 + 8.0

                    if self.resizing_edge == "bottom":
                        duration = max(0.0833, snapped_hours - start_hour_float)
                        end_hour_float = start_hour_float + duration
                        if end_hour_float > 20.0: end_hour_float = 20.0

                        end_hour = int(end_hour_float)
                        end_min = int(round((end_hour_float - end_hour) * 60))
                        if end_min == 60:
                            end_hour += 1
                            end_min = 0

                        e_h_12 = end_hour % 12
                        if e_h_12 == 0: e_h_12 = 12
                        am_pm = "AM" if end_hour < 12 else "PM"
                        item['end'] = f"{e_h_12}:{end_min:02d} {am_pm}"

                    elif self.resizing_edge == "top":
                        new_start_float = min(snapped_hours, end_hour_float - 0.0833)
                        if new_start_float < 8.0: new_start_float = 8.0

                        start_hour = int(new_start_float)
                        start_min = int(round((new_start_float - start_hour) * 60))
                        if start_min == 60:
                            start_hour += 1
                            start_min = 0

                        s_h_12 = start_hour % 12
                        if s_h_12 == 0: s_h_12 = 12
                        am_pm = "AM" if start_hour < 12 else "PM"
                        item['start'] = f"{s_h_12}:{start_min:02d} {am_pm}"

                    schedules[self.resizing_index] = item
                    self.save_data(schedules)
                    self.refresh_ui()
                    if self.active_edit_index == self.resizing_index:
                        self.load_into_editor(self.resizing_index)
                except Exception:
                    pass

        elif self.dragging_index is not None:
            col_width = (width - left_margin) / len(DAYS)
            col_idx = int((event.x - left_margin) / col_width)
            new_day = DAYS[col_idx] if 0 <= col_idx < len(DAYS) else None

            schedules = self.load_data()
            if self.dragging_index < len(schedules):
                item = schedules[self.dragging_index]
                try:
                    start_dt = datetime.strptime(item['start'], "%I:%M %p")
                    end_dt = datetime.strptime(item['end'], "%I:%M %p")
                    start_f = start_dt.hour + start_dt.minute / 60.0
                    end_f = end_dt.hour + end_dt.minute / 60.0
                    if end_f <= start_f: end_f = 20.0
                    duration = end_f - start_f

                    total_hours_from_top = (canvas_y - top_margin) / row_height
                    new_start_f = (total_hours_from_top + 8.0) - self.drag_grab_offset
                    
                    new_start_f = round(new_start_f * 12) / 12.0

                    if new_start_f < 8.0:
                        new_start_f = 8.0
                    if new_start_f + duration > 20.0:
                        new_start_f = 20.0 - duration

                    new_end_f = new_start_f + duration

                    def float_to_time_str(f_hour):
                        h = int(f_hour)
                        m = int(round((f_hour - h) * 60))
                        if m == 60:
                            h += 1
                            m = 0
                        h_12 = h % 12
                        if h_12 == 0: h_12 = 12
                        am_pm = "AM" if h < 12 else "PM"
                        return f"{h_12}:{m:02d} {am_pm}"

                    item['start'] = float_to_time_str(new_start_f)
                    item['end'] = float_to_time_str(new_end_f)
                    if new_day:
                        item['day'] = new_day

                    schedules[self.dragging_index] = item
                    self.save_data(schedules)
                    self.refresh_ui()
                    if self.active_edit_index == self.dragging_index:
                        self.load_into_editor(self.dragging_index)
                except Exception:
                    pass

    def on_canvas_release(self, event):
        self.resizing_index = None
        self.resizing_edge = None
        self.dragging_index = None

    def on_listbox_select(self, event):
        self.root.focus_set()
        self.close_suggestions()
        selection = self.listbox.curselection()
        if selection:
            idx = selection[0]
            self.load_into_editor(idx)
            self.draw_grid()

    def draw_grid(self):
        self.canvas.delete("all")
        self.block_rects.clear()

        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        left_margin = 75
        top_margin = 30
        bottom_margin = 30
        
        available_height = max(550, height - top_margin - bottom_margin)
        row_height = available_height / 12
        total_height = top_margin + available_height

        col_width = (width - left_margin) / len(DAYS)

        for i, hour in enumerate(HOURS):
            y = top_margin + i * row_height
            self.canvas.create_text(left_margin - 8, y, text=hour, anchor="e", font=("Arial", 8), fill="#aaaaaa")
            if i < 12:
                self.canvas.create_line(left_margin, y, width, y, fill="#2c2c2c")

        for j, day in enumerate(DAYS):
            x = left_margin + j * col_width
            self.canvas.create_text(x + col_width / 2, top_margin / 2, text=day, font=("Arial", 10, "bold"), fill="#ffffff")
            self.canvas.create_line(x, top_margin, x, total_height, fill="#2c2c2c")

        self.canvas.create_line(width, top_margin, width, total_height, fill="#2c2c2c")

        schedules = self.load_data()
        
        day_blocks = {d: [] for d in DAYS}
        for idx, s in enumerate(schedules):
            if s['day'] in DAYS:
                try:
                    start_dt = datetime.strptime(s['start'], "%I:%M %p")
                    end_dt = datetime.strptime(s['end'], "%I:%M %p")
                    start_f = start_dt.hour + start_dt.minute / 60.0
                    end_f = end_dt.hour + end_dt.minute / 60.0
                    if end_f <= start_f: end_f = 20.0
                    day_blocks[s['day']].append((start_f, end_f, idx, s))
                except Exception:
                    pass

        for idx, s in enumerate(schedules):
            if s['day'] in DAYS:
                col_idx = DAYS.index(s['day'])
                try:
                    start_dt = datetime.strptime(s['start'], "%I:%M %p")
                    end_dt = datetime.strptime(s['end'], "%I:%M %p")
                    start_hour_float = start_dt.hour + start_dt.minute / 60.0
                    end_hour_float = end_dt.hour + end_dt.minute / 60.0
                    if end_hour_float <= start_hour_float: end_hour_float = 20.0

                    start_offset = max(0.0, start_hour_float - 8.0)
                    duration = max(0.0833, end_hour_float - start_hour_float)

                    x1 = left_margin + col_idx * col_width + 4
                    x2 = x1 + col_width - 8
                    y1 = top_margin + start_offset * row_height
                    y2 = y1 + duration * row_height

                    has_address = bool(s['address'].strip())
                    fill_color = "#2d4d2e" if has_address else "#5a2d2d"
                    
                    if idx == self.active_edit_index:
                        outline_color = "#00ffff"
                        line_width = 4
                    else:
                        outline_color = "#4e9a37" if has_address else "#c0392b"
                        line_width = 1

                    self.canvas.create_rectangle(x1, y1, x2, y2, fill=fill_color, outline=outline_color, width=line_width)
                    
                    display_label = s['name'] if s['name'] else ""
                    cx = (x1 + x2) / 2
                    cy = (y1 + y2) / 2
                    
                    self.canvas.create_text(
                        cx, cy, 
                        text=display_label, 
                        width=max(10, (x2 - x1) - 10), 
                        anchor="center", 
                        justify="center",
                        font=("Arial", 9, "bold"), 
                        fill="#ffffff"
                    )
                    
                    self.block_rects.append((x1, y1, x2, y2, idx))
                except Exception:
                    pass

        for day, blocks in day_blocks.items():
            col_idx = DAYS.index(day)
            x1 = left_margin + col_idx * col_width + 4
            x2 = x1 + col_width - 8
            
            for i in range(len(blocks)):
                for j in range(i + 1, len(blocks)):
                    b1_start, b1_end, _, _ = blocks[i]
                    b2_start, b2_end, _, _ = blocks[j]
                    
                    overlap_start = max(b1_start, b2_start)
                    overlap_end = min(b1_end, b2_end)
                    
                    if overlap_start < overlap_end:
                        oy1 = top_margin + (overlap_start - 8.0) * row_height
                        oy2 = top_margin + (overlap_end - 8.0) * row_height
                        self.canvas.create_rectangle(x1 + 2, oy1, x2 - 2, oy2, fill="#d35400", stipple="gray50", outline="#f39c12", width=2)

GUI_PORT = 47654   # single-instance lock AND the channel run.pyw uses to say "show yourself" / "quit"


def _claim_gui_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", GUI_PORT))
        s.listen(5)
        return s
    except OSError:
        s.close()
        return None


def _send_gui_command(cmd):
    try:
        with socket.create_connection(("127.0.0.1", GUI_PORT), timeout=3) as c:
            c.sendall(cmd.encode("ascii"))
        return True
    except OSError:
        return False


def _command_server(sock, cmds):
    while True:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.settimeout(2)
                data = conn.recv(16).decode("ascii", "ignore").strip().upper()
            if data in ("SHOW", "QUIT"):
                cmds.put(data)
        except Exception:
            pass


if __name__ == "__main__":
    sock = _claim_gui_port()
    if sock is None:                    # already open: just bring that window forward
        _send_gui_command("SHOW")
        sys.exit(0)

    root = tk.Tk()
    app = VisualScheduleApp(root)

    cmds = queue.Queue()
    threading.Thread(target=_command_server, args=(sock, cmds), daemon=True).start()

    def _poll_commands():
        try:
            while True:
                cmd = cmds.get_nowait()
                if cmd == "SHOW":
                    root.deiconify()
                    root.lift()
                    root.focus_force()
                elif cmd == "QUIT":     # everything is saved the moment you change it, so this is safe
                    root.destroy()
                    return
        except queue.Empty:
            pass
        root.after(300, _poll_commands)

    root.after(300, _poll_commands)
    if "--minimized" in sys.argv:       # run.pyw starts it this way: sits in the taskbar, not in your face
        root.iconify()
    root.mainloop()
