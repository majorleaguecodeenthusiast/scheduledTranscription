"""
run.pyw  (or run.exe)
Starts listener + Schedule_GUI (GUI minimized to the taskbar), keeps the listener alive, and installs updates.

Always start things through this file. Double-click it again at any time to bring the schedule window up.

Update flow (the listener decides WHEN, this file does the swap):
  1. listener finds a newer GitHub Release, waits until nothing is recording/transcribing/summarizing,
     writes update_pending.json and exits with code 42.
  2. we ask the GUI to close (it saves on every change, so nothing is lost) and remember whether it was open.
  3. we download the new files to a staging folder, verify them, back up the old ones, swap them in.
  4. we reopen the listener (always) and the GUI (only if it was open).
If anything goes wrong in 3, the old files are restored and the old version keeps running.

Log: run.log next to this file.
"""
import os
import sys
import json
import time
import queue
import socket
import hashlib
import shutil
import threading
import subprocess
import urllib.request
from datetime import datetime

FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
EXT = ".exe" if FROZEN else ".pyw"
LISTENER_PATH = os.path.join(APP_DIR, "listener" + EXT)
GUI_PATH = os.path.join(APP_DIR, "Schedule_GUI" + EXT)
VERSION_PATH = os.path.join(APP_DIR, "version.txt")
PENDING_PATH = os.path.join(APP_DIR, "update_pending.json")
STAGING_DIR = os.path.join(APP_DIR, "_update_staging")
BACKUP_DIR = os.path.join(APP_DIR, "_backup")
LOG_PATH = os.path.join(APP_DIR, "run.log")

GUI_PORT = 47654          # must match Schedule_GUI.pyw
LAUNCHER_PORT = 47655     # single-instance lock for this launcher
UPDATE_EXIT_CODE = 42     # must match listener.pyw
MAX_UPDATE_FAILS = 3

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


def popup(title, msg):
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, title, 0x30 | 0x40000)
    except Exception:
        pass


# ---------------------------------------------------------------- talking to the GUI
def send_gui(cmd):
    try:
        with socket.create_connection(("127.0.0.1", GUI_PORT), timeout=3) as c:
            c.sendall(cmd.encode("ascii"))
        return True
    except OSError:
        return False


def gui_running():
    return send_gui("PING")


# ---------------------------------------------------------------- starting programs
def _python_gui_exe():
    exe = sys.executable
    if os.path.basename(exe).lower() == "python.exe":
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(w):
            return w
    return exe


def _spawn(path, args=(), env_extra=None):
    cmd = ([path] if FROZEN else [_python_gui_exe(), path]) + list(args)
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.Popen(cmd, cwd=APP_DIR, env=env, creationflags=NO_WINDOW)


def start_listener(skip_version=""):
    log("Starting listener.")
    return _spawn(LISTENER_PATH, env_extra={"LECTURE_LAUNCHER": "1", "LECTURE_SKIP_VERSION": skip_version})


def start_gui(minimized=True):
    if gui_running():
        return None
    log(f"Starting schedule GUI ({'minimized' if minimized else 'visible'}).")
    return _spawn(GUI_PATH, ["--minimized"] if minimized else [])


# ---------------------------------------------------------------- the update itself
def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "lecture-listener-updater"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)


def _verify(path, entry):
    if os.path.getsize(path) == 0:
        raise RuntimeError(f"{entry['name']} downloaded empty")
    if entry.get("size") and os.path.getsize(path) != entry["size"]:
        raise RuntimeError(f"{entry['name']} has the wrong size")
    if entry.get("sha256") and _sha256(path).lower() != entry["sha256"].lower():
        raise RuntimeError(f"{entry['name']} failed its SHA-256 check")
    if entry["name"].lower().endswith(".exe"):
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                raise RuntimeError(f"{entry['name']} is not a Windows executable")
    else:
        with open(path, "r", encoding="utf-8") as f:                # must at least be valid Python
            compile(f.read(), entry["name"], "exec")


def _replace_with_retry(src, dst, tries=20):
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:          # antivirus / the old process still letting go
            if i == tries - 1:
                raise
            time.sleep(1)


def install_update(info):
    """Download, verify, back up, swap. Raises on failure after restoring the old files."""
    shutil.rmtree(STAGING_DIR, ignore_errors=True)
    os.makedirs(STAGING_DIR)
    for entry in info["files"]:
        staged = os.path.join(STAGING_DIR, entry["name"])
        log(f"Downloading {entry['name']} ...")
        _download(entry["url"], staged)
        _verify(staged, entry)

    old_version = "unknown"
    try:
        old_version = open(VERSION_PATH, encoding="utf-8").read().strip() or "unknown"
    except Exception:
        pass
    backup = os.path.join(BACKUP_DIR, old_version)
    shutil.rmtree(backup, ignore_errors=True)
    os.makedirs(backup)

    done = []
    try:
        for entry in info["files"]:
            live = os.path.join(APP_DIR, entry["name"])
            if os.path.exists(live):
                shutil.copy2(live, os.path.join(backup, entry["name"]))
            _replace_with_retry(os.path.join(STAGING_DIR, entry["name"]), live)
            done.append(entry["name"])
        tmp = VERSION_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(info["version"])
        os.replace(tmp, VERSION_PATH)
    except Exception:
        log("Install failed; restoring the previous files.")
        for name in done:
            b = os.path.join(backup, name)
            if os.path.exists(b):
                try:
                    _replace_with_retry(b, os.path.join(APP_DIR, name))
                except Exception as e:
                    log(f"!! could not restore {name}: {e!r}")
        raise
    finally:
        shutil.rmtree(STAGING_DIR, ignore_errors=True)
    log(f"Updated {old_version} -> {info['version']}.")


def close_gui():
    """Ask the GUI to quit and wait for it. Returns True if it is gone."""
    send_gui("QUIT")
    for _ in range(30):
        if not gui_running():
            return True
        time.sleep(0.5)
    return False


def handle_update(gui_proc, fail_counts):
    """Returns (gui_was_open, skip_version_for_listener)."""
    gui_was_open = gui_running()
    try:
        with open(PENDING_PATH, "r", encoding="utf-8") as f:
            info = json.load(f)
    except Exception as e:
        log(f"Listener asked for an update but update_pending.json is unreadable: {e!r}")
        return gui_was_open, ""
    log(f"Update to {info['version']} requested (GUI open: {gui_was_open}).")

    if gui_was_open and not close_gui():
        if gui_proc is not None and gui_proc.poll() is None:
            gui_proc.terminate()
            time.sleep(2)
        if gui_running():
            log("The schedule window would not close; skipping this update attempt.")
            return gui_was_open, _count_fail(fail_counts, info["version"])
    try:
        install_update(info)
        fail_counts.pop(info["version"], None)
        return gui_was_open, ""
    except Exception as e:
        log(f"Update failed: {e!r}")
        return gui_was_open, _count_fail(fail_counts, info["version"])
    finally:
        try:
            os.remove(PENDING_PATH)
        except OSError:
            pass


def _count_fail(fail_counts, version):
    fail_counts[version] = fail_counts.get(version, 0) + 1
    if fail_counts[version] >= MAX_UPDATE_FAILS:
        log(f"Giving up on {version} for this session after {MAX_UPDATE_FAILS} failures.")
        popup("Update failed", f"Could not install version {version} after {MAX_UPDATE_FAILS} tries.\n"
              f"Your current version keeps working. Details: {LOG_PATH}")
        return version        # listener will ignore this version until run is restarted
    return ""


# ---------------------------------------------------------------- single instance + "open the GUI" requests
def claim_launcher_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LAUNCHER_PORT))
        s.listen(5)
        return s
    except OSError:
        s.close()
        return None


def serve_requests(sock, cmds):
    while True:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.settimeout(2)
                if conn.recv(16).decode("ascii", "ignore").strip().upper() == "SHOWGUI":
                    cmds.put("SHOWGUI")
        except Exception:
            pass


def main():
    sock = claim_launcher_port()
    if sock is None:                          # already running: ask it to open the schedule window
        try:
            with socket.create_connection(("127.0.0.1", LAUNCHER_PORT), timeout=3) as c:
                c.sendall(b"SHOWGUI")
        except OSError:
            pass
        return
    cmds = queue.Queue()
    threading.Thread(target=serve_requests, args=(sock, cmds), daemon=True).start()

    for p in (LISTENER_PATH, GUI_PATH):
        if not os.path.exists(p):
            popup("Cannot start", f"Missing file:\n{p}")
            return

    log(f"run started ({'exe' if FROZEN else 'pyw'} mode) in {APP_DIR}")
    skip_version, fail_counts, crashes = "", {}, []
    listener = start_listener(skip_version)
    gui_proc = start_gui(minimized=True)

    while True:
        try:
            while True:
                cmd = cmds.get_nowait()
                if cmd == "SHOWGUI":
                    if gui_running():
                        send_gui("SHOW")
                    else:
                        gui_proc = start_gui(minimized=False)
        except queue.Empty:
            pass

        rc = listener.poll()
        if rc is None:
            time.sleep(1)
            continue

        if rc == UPDATE_EXIT_CODE:
            gui_was_open, skip = handle_update(gui_proc, fail_counts)
            skip_version = skip or skip_version
            listener = start_listener(skip_version)
            if gui_was_open:
                gui_proc = start_gui(minimized=True)
        elif rc == 0:
            log("Listener exited normally (or another copy was already running); run is finishing.")
            return
        else:
            now = time.time()
            crashes = [t for t in crashes if now - t < 600] + [now]
            log(f"Listener crashed (exit code {rc}).")
            if len(crashes) > 5:
                popup("Listener keeps crashing", f"It stopped 5 times in 10 minutes. See listener.log and {LOG_PATH}.")
                return
            time.sleep(5)
            listener = start_listener(skip_version)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        log("run crashed:\n" + traceback.format_exc())
