"""
listener.pyw
Calendar + location aware lecture recorder with local Whisper transcription
and local Ollama summaries (with optional per-class "persona" prompts).

Folder layout (unchanged):
  Transcriptions/<calendar>/<class>/<YYYY-MM-DD>/raw/      recording_*.wav, transcript_*.txt, omissions_*.txt, session_*.json
  Transcriptions/<calendar>/<class>/<YYYY-MM-DD>/summary/  summary_*.txt

What session_*.json is: bookkeeping so nothing is lost. It lists exactly which stretches of wall-clock time
made it into the .wav. If the program is closed, crashes or the laptop sleeps, the next run reads it, resumes
the same recording (or finishes it and writes the omissions file) and splices everything together.

Log file: listener.log (next to this script). Check it first if anything looks wrong.

Microphone / audio
  * Probes the Windows default input first, then the other inputs; every channel count (mic arrays) and a
    fallback sample rate are tried. The first device that really delivers signal wins.
  * If the mic delivers pure digital silence (almost always the Windows privacy setting), a pop-up appears,
    the log explains how to fix it, the omissions file says so, and the app re-probes by itself.
  * Silence detection looks only at the speech band (100-4000 Hz) and ignores DC offset, so a mic with an
    offset/rumble can no longer look "loud" forever.
  * Silence of SILENCE_OMIT_SEC (30 s) or more is NOT written to the .wav; it is listed in the omissions file.
    A session that is silent the whole time produces no .wav, no transcript and no summary.
  * A stream that stalls (sleep/wake, device unplugged) is restarted; the time lost is listed as an omission.

Transcription
  * Whisper only sees 30-second windows that really contain speech AND that Whisper is confident are English.
  * Segments with low confidence, "no speech" probability, repetition loops, non-English text or the usual
    silent-audio hallucinations ("Thank you.", "Thanks for watching") are thrown away.

Summaries
  * Class_Prompts.json (edited from the Schedule GUI) can hold a persona per class. With no persona the
    transcript is simply summarized; with one, the persona only changes HOW it is written.
"""
import os
import sys
import re
import json
import time
import queue
import socket
import atexit
import signal
import threading
import traceback
from collections import deque
from datetime import datetime, timedelta
from math import radians, sin, cos, sqrt, atan2, log10, ceil

# ==========================================
# LOGGING (works under pythonw, where stdout/stderr are None)
# ==========================================
FROZEN = getattr(sys, "frozen", False)     # True when packaged as an .exe
# In an .exe, __file__ points into a temp folder that vanishes on exit; keep all data next to the .exe instead.
BASE_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "listener.log")
HAS_CONSOLE = sys.__stdout__ is not None  # False when launched via pythonw / double-click on .pyw

_log_fh = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
if sys.stdout is None:
    sys.stdout = _log_fh
if sys.stderr is None:
    sys.stderr = _log_fh   # tqdm / warnings / tracebacks no longer crash under pythonw

_log_lock = threading.Lock()
_progress_open = False
_throttle = {}


def log(msg, console=True):
    global _progress_open
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _log_lock:
        try:
            _log_fh.write(f"[{stamp}] {msg}\n")
        except Exception:
            pass
        if console and HAS_CONSOLE:
            try:
                if _progress_open:
                    print()
                    _progress_open = False
                print(msg, flush=True)
            except Exception:
                pass


def log_throttled(key, msg, every=60):
    now = time.time()
    if now - _throttle.get(key, 0) >= every:
        _throttle[key] = now
        log(msg)


def show_progress(label, pct):
    """Console-only progress bar (no-op under pythonw)."""
    global _progress_open
    if not HAS_CONSOLE:
        return
    bar_len = 40
    filled = min(bar_len, int(bar_len * pct / 100))
    bar = "█" * filled + "░" * (bar_len - filled)
    with _log_lock:
        try:
            sys.__stdout__.write(f"\r✍️ {label}: [{bar}] {pct}%   ")
            sys.__stdout__.flush()
            _progress_open = True
        except Exception:
            pass


# ---- pop-up warnings (a .pyw has no console, so important problems must be visible) ----
_notified = {}


def _message_box(title, message, blocking):
    def _show():
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x00000030 | 0x00040000)  # warning + topmost
        except Exception:
            pass
    if os.name != "nt":
        return
    if blocking:
        _show()
    else:
        threading.Thread(target=_show, daemon=True).start()


def notify(key, title, message, every=1800):
    """Log + (Windows) pop-up, at most once per `every` seconds per key."""
    now = time.time()
    if now - _notified.get(key, 0) < every:
        return
    _notified[key] = now
    log(f"🔔 {title}: {message}")
    _message_box(title, message, blocking=False)


def fatal(message):
    log(f"❌ {message}")
    _message_box("Lecture listener cannot start", message, blocking=True)
    sys.exit(1)


# ==========================================
# ONLY ONE LISTENER AT A TIME (two would fight over the same .wav files)
# ==========================================
SINGLE_INSTANCE_PORT = 47653
_instance_sock = None


def ensure_single_instance():
    global _instance_sock
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        s.listen(1)
        _instance_sock = s
    except OSError:
        log("ℹ️ Another listener is already running; this copy will exit.")
        sys.exit(0)


MIC_TEST = "--mic-test" in sys.argv     # python listener.pyw --mic-test   (records 6 s and reports; see bottom)
if not MIC_TEST:
    ensure_single_instance()

# ==========================================
# THIRD-PARTY IMPORTS
# ==========================================
try:
    import requests
    import geocoder
    import numpy as np
    import sounddevice as sd
    import soundfile as sf
except Exception as _imp_err:
    fatal(f"A required package is missing or broken: {_imp_err!r}\n\n"
          "Open a terminal and run:\n"
          "  pip install requests geocoder numpy sounddevice soundfile openai-whisper\n"
          "(scipy is optional but recommended: pip install scipy)")

try:
    from scipy.signal import resample_poly
except Exception:
    resample_poly = None

CALENDARS_DIR = os.path.join(BASE_DIR, "Calendars")
TRANSCRIPTIONS_DIR = os.path.join(BASE_DIR, "Transcriptions")
PROMPTS_PATH = os.path.join(BASE_DIR, "Class_Prompts.json")
ADDRESS_CACHE_PATH = os.path.join(BASE_DIR, "address_cache.json")
LAST_LOCATION_PATH = os.path.join(BASE_DIR, "last_location.json")
os.makedirs(CALENDARS_DIR, exist_ok=True)
os.makedirs(TRANSCRIPTIONS_DIR, exist_ok=True)

# ==========================================
# CONFIG
# ==========================================
FS = 16000                    # recording sample rate (speech only needs 16 kHz; ~115 MB/hour)
CHANNELS = 1                  # channels written to the .wav (the mic may capture more; we keep the best one)
GRACE_MINUTES = 5             # start this early / stop this late around each block
PROXIMITY_KM = 5.0
LOCATION_STALE_SEC = 3 * 3600 # if offline, a remembered location this young may still be used

WHISPER_MODEL_NAME = "base"   # "small" is noticeably more accurate (slower, ~460 MB download on first use)
TRANSCRIBE_CHUNK_SEC = 300
WHISPER_SR = 16000
BACKFILL_DAYS = 1             # transcribe leftovers from today and this many days back

OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3.2"
OLLAMA_NUM_CTX = 16384        # Ollama's default context (2-4k tokens) silently truncates a lecture
OLLAMA_NUM_PREDICT = 2048
SUMMARY_CHUNK_WORDS = 6000    # longer transcripts are summarized in parts, then merged
MIN_SUMMARY_WORDS = 25        # transcripts shorter than this are not worth summarizing

SYNC_INTERVAL_SEC = 30        # close/reopen the wav this often so the header is always valid (limits crash loss)
GAP_TOLERANCE_SEC = 2.0       # audio-vs-wall-clock drift that counts as lost audio
MIN_REPORT_GAP_SEC = 3.0      # omissions shorter than this are not reported

MAX_ATTEMPTS = 5              # per recording, per program run
RETRY_COOLDOWN_SEC = 600

# ---- auto-update (see run.pyw; the listener only DECIDES when it is safe, run.pyw does the swap) ----
GITHUB_REPO = "YOUR_GITHUB_USERNAME/YOUR_REPO_NAME"   # e.g. "jane/lecture-listener" (must be a public repo)
UPDATE_CHECK_SEC = 1800       # look for a new GitHub Release this often
UPDATE_EXIT_CODE = 42         # tells run.pyw "I'm idle, please update me"
VERSION_PATH = os.path.join(BASE_DIR, "version.txt")
UPDATE_PENDING_PATH = os.path.join(BASE_DIR, "update_pending.json")
UPDATE_FILES = ["listener.exe", "Schedule_GUI.exe"] if FROZEN else ["listener.pyw", "Schedule_GUI.pyw"]

# ---- microphone selection ----
# None = auto (Windows default input first, then probe the others).
# Or force one: an int device index (see the device list printed in listener.log) or a name fragment,
# e.g. MIC_DEVICE = "Microphone Array"
MIC_DEVICE = None
MAX_CAPTURE_CHANNELS = 4      # mic arrays: capture up to this many channels and keep the loudest
PROBE_SEC = 0.8               # how long each candidate device is test-recorded
MAX_PROBE_DEVICES = 8
DEAD_RANGE = 1e-4             # a block whose sample range is below this is digital silence (~ -95 dBFS)
DEAD_MIC_SEC = 20             # this long of pure digital silence = mic blocked/muted -> warn + re-probe
STALL_SEC = 6                 # no audio callbacks at all for this long = stream stalled -> restart it
REPROBE_INTERVAL_SEC = 120
HOSTAPI_PREF = ["MME", "Windows DirectSound", "Windows WASAPI"]
BAD_DEVICE_WORDS = ("stereo mix", "what u hear", "loopback")

# ---- silence omission (all levels are measured in the 100-4000 Hz speech band, DC removed) ----
BAND_LO_HZ, BAND_HI_HZ = 100.0, 4000.0
SILENCE_OMIT_SEC = 30.0       # this much (near-)silence in a row is dropped from the .wav
SILENCE_MARGIN_DB = 6.0       # "sound" = this many dB above the measured background noise floor...
SILENCE_FLOOR_DBFS = -65.0    # ...but never lower than this threshold
SILENCE_CEIL_DBFS = -45.0     # ...and never higher than this threshold
PREROLL_SEC = 1.5             # keep this much audio from just before sound resumes (don't clip first words)

# ---- transcription gating ----
WINDOW_SEC = 30               # Whisper's native window; speech + language are judged per window
FRAME_SEC = 0.05
ACTIVE_MARGIN_DB = 10.0       # a frame is "active" if this far above the window's noise floor...
ACTIVE_ABS_DBFS = -65.0       # ...and above this absolute level
MIN_ACTIVE_FRAC = 0.06        # at least this share of a window's frames must be active to contain speech
TRANSCRIBE_MIN_DBFS = -60.0   # the loudest frame of a window must reach this
EN_MIN_PROB = 0.60            # Whisper's language-ID must give English at least this probability
MIN_SEG_ACTIVE_FRAC = 0.15    # a transcribed segment must overlap this much real sound
SEG_MIN_AVG_LOGPROB = -1.0
SEG_MAX_NO_SPEECH = 0.6
SEG_MAX_COMPRESSION = 2.4
SEG_MAX_NON_LATIN = 0.2

HALLUCINATIONS = {
    "thank you", "thanks", "thank you very much", "thank you for watching", "thanks for watching",
    "thank you so much for watching", "please subscribe", "subscribe to my channel", "bye", "bye bye",
    "you", "the end", "okay", "ok", "so", "uh", "um", "hmm", "mm", "oh",
    "subtitles by the amaraorg community", "transcription by castingwordscom",
    "i m sorry", "i ll see you in the next video", "see you in the next video",
}

# ==========================================
# WHISPER
# ==========================================
whisper_model = None
whisper_mod = None
FP16 = False
try:
    if MIC_TEST:
        raise RuntimeError("mic test only; Whisper not needed")
    import whisper as whisper_mod
    try:
        import torch
        FP16 = bool(torch.cuda.is_available())
    except Exception:
        FP16 = False
    log("📥 Loading local Whisper transcription model...")
    whisper_model = whisper_mod.load_model(WHISPER_MODEL_NAME)
    log("✅ Whisper model loaded.")
except Exception as e:
    if not MIC_TEST:
        log(f"⚠️ Could not load Whisper ({e!r}). Recordings will be saved but NOT transcribed.\n"
            f"{traceback.format_exc()}")
    whisper_model = None

processing_queue = queue.Queue()
state_lock = threading.Lock()
queued_wavs = set()
attempts = {}   # wav_path -> (count, last_time)


# ==========================================
# HELPERS
# ==========================================
def load_all_calendars():
    calendars = {}
    if not os.path.exists(CALENDARS_DIR):
        return calendars
    for filename in os.listdir(CALENDARS_DIR):
        if filename.endswith(".json"):
            cal_name = os.path.splitext(filename)[0]
            try:
                with open(os.path.join(CALENDARS_DIR, filename), "r", encoding="utf-8") as f:
                    calendars[cal_name] = json.load(f)
            except Exception as e:
                log_throttled(("cal", filename), f"⚠️ Could not read calendar {filename}: {e}")
    return calendars


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        log_throttled(("wj", path), f"⚠️ Could not write {path}: {e!r}")


def get_coordinates(address):
    try:
        g = geocoder.arcgis(address)
        return g.latlng if g.latlng else None
    except Exception:
        return None


def get_current_location():
    try:
        g = geocoder.ip("me")
        return g.latlng if g.latlng else None
    except Exception:
        return None


def calculate_distance(coord1, coord2):
    lat1, lon1 = radians(coord1[0]), radians(coord1[1])
    lat2, lon2 = radians(coord2[0]), radians(coord2[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 6371 * (2 * atan2(sqrt(a), sqrt(1 - a)))


def get_block_timestamps(start_str, end_str, day_str):
    now = datetime.now()
    if now.strftime("%a") != day_str:
        return None, None, None, None
    try:
        s_time = datetime.strptime(start_str, "%I:%M %p").time()
        e_time = datetime.strptime(end_str, "%I:%M %p").time()
        base_start = datetime.combine(now.date(), s_time)
        base_end = datetime.combine(now.date(), e_time)
        if base_end <= base_start:
            base_end += timedelta(days=1)
        return (base_start, base_end,
                base_start - timedelta(minutes=GRACE_MINUTES),
                base_end + timedelta(minutes=GRACE_MINUTES))
    except ValueError:
        return None, None, None, None


def mmss(seconds):
    total = max(0, int(round(seconds)))
    return f"{total // 60:02d}:{total % 60:02d}"


def clock(dt):
    return dt.strftime("%I:%M:%S %p")


def safe_name(block_name):
    return "".join(c for c in block_name if c.isalnum() or c in (" ", "_", "-")).strip() or "Untitled"


def session_folders(cal_name, block_name, date_str):
    base = os.path.join(TRANSCRIPTIONS_DIR, cal_name, safe_name(block_name), date_str)
    return os.path.join(base, "raw"), os.path.join(base, "summary")


# ---- audio level measurement -------------------------------------------------
_hann_cache = {}


def _hann(n):
    h = _hann_cache.get(n)
    if h is None:
        if len(_hann_cache) > 64:
            _hann_cache.clear()
        w = np.hanning(n).astype(np.float32)
        h = (w, float(np.mean(w * w)))
        _hann_cache[n] = h
    return h


def band_db(x, fs, lo=BAND_LO_HZ, hi=BAND_HI_HZ):
    """Level of the speech band (lo-hi Hz) of a mono array, in dBFS (a full-scale sine = -3 dB).
    DC offset, rumble and ultrasonic hiss are ignored. Digital silence is about -120."""
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    n = len(x)
    if n < 32:
        return -120.0
    x = x - float(x.mean())
    w, msw = _hann(n)
    spec = np.fft.rfft(x * w)
    k_lo = max(1, int(lo * n / fs))
    k_hi = min(len(spec) - 1, int(hi * n / fs))
    if k_hi <= k_lo:
        return -120.0
    p = float(np.sum(np.abs(spec[k_lo:k_hi + 1]) ** 2))
    ms = 2.0 * p / (n * n * msw)
    return 10.0 * log10(max(ms, 1e-12))


def frame_band_db(x, fs, frame_sec=FRAME_SEC, lo=BAND_LO_HZ, hi=BAND_HI_HZ):
    """band_db for consecutive frames of a mono array (vectorised)."""
    fl = int(fs * frame_sec)
    nf = len(x) // fl
    if nf == 0:
        return np.full(0, -120.0)
    fr = np.asarray(x[:nf * fl], dtype=np.float32).reshape(nf, fl)
    fr = fr - fr.mean(axis=1, keepdims=True)
    w, msw = _hann(fl)
    spec = np.fft.rfft(fr * w, axis=1)
    k_lo = max(1, int(lo * fl / fs))
    k_hi = min(spec.shape[1] - 1, int(hi * fl / fs))
    p = np.sum(np.abs(spec[:, k_lo:k_hi + 1]) ** 2, axis=1)
    ms = 2.0 * p / (fl * fl * msw)
    return 10.0 * np.log10(np.maximum(ms, 1e-12))


def is_dead_block(x):
    """True if the block is digital silence / a constant value (nothing real came from the mic)."""
    if x is None or len(x) == 0:
        return True
    x = np.asarray(x)
    if x.ndim == 1:
        x = x[:, None]
    return float(np.max(np.max(x, axis=0) - np.min(x, axis=0))) < DEAD_RANGE


def to_whisper_audio(block, fs):
    """(n, ch) float32 at fs  ->  mono float32 at 16 kHz. No ffmpeg needed."""
    mono = block.mean(axis=1) if block.ndim == 2 else block
    mono = np.ascontiguousarray(mono, dtype=np.float32)
    if fs == WHISPER_SR:
        return mono
    return resample_to(mono, fs, WHISPER_SR)


def resample_to(mono, fs_in, fs_out):
    if fs_in == fs_out:
        return mono
    if resample_poly is not None:
        from math import gcd
        g = gcd(int(fs_in), int(fs_out))
        out = resample_poly(mono, int(fs_out) // g, int(fs_in) // g)
    else:
        k = max(1, int(round(fs_in / fs_out)))
        if k > 1:
            mono = np.convolve(mono, np.ones(k, dtype=np.float32) / k, mode="same")
        n_out = max(1, int(len(mono) * fs_out / fs_in))
        out = np.interp(np.linspace(0, len(mono) - 1, n_out), np.arange(len(mono)), mono)
    return np.ascontiguousarray(out, dtype=np.float32)


def compute_omissions(segments, grace_start, grace_end):
    """segments: [[start_dt, end_dt], ...] of audio that really made it to disk.
    Returns ([(gap_start, gap_end, wav_seconds_before_gap)], total_recorded_seconds)."""
    clipped = []
    for a, b in segments:
        a2, b2 = max(a, grace_start), min(b, grace_end)
        if b2 > a2:
            clipped.append([a2, b2])
    clipped.sort()
    merged = []
    for a, b in clipped:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    recorded = sum((b - a).total_seconds() for a, b in merged)

    gaps, cursor, rec_before = [], grace_start, 0.0
    for a, b in merged:
        if (a - cursor).total_seconds() > MIN_REPORT_GAP_SEC:
            gaps.append((cursor, a, rec_before))
        rec_before += (b - a).total_seconds()
        cursor = b
    if (grace_end - cursor).total_seconds() > MIN_REPORT_GAP_SEC:
        gaps.append((cursor, grace_end, rec_before))
    return gaps, recorded


# ==========================================
# SILENCE DETECTION (adaptive to the room's background noise)
# ==========================================
class SilenceDetector:
    def __init__(self):
        self.hist = deque(maxlen=4000)
        self.floor = -90.0
        self.next_calc = 0.0

    def classify(self, data):
        """Returns (is_sound, level_dbfs, threshold_dbfs)."""
        db = band_db(data, FS)
        self.hist.append(db)
        t = time.monotonic()
        if t >= self.next_calc:
            self.floor = float(np.percentile(list(self.hist), 10))
            self.next_calc = t + 5.0
        thr = min(max(self.floor + SILENCE_MARGIN_DB, SILENCE_FLOOR_DBFS), SILENCE_CEIL_DBFS)
        return db > thr, db, thr


# ==========================================
# SESSION: one class meeting -> one wav + one meta file
# ==========================================
class Session:
    def __init__(self, cal_name, block_name, date_str, block_start, grace_start, grace_end,
                 raw_folder, summary_folder, prefix):
        self.cal_name, self.block_name, self.date_str = cal_name, block_name, date_str
        self.block_start, self.grace_start, self.grace_end = block_start, grace_start, grace_end
        self.raw_folder, self.summary_folder, self.prefix = raw_folder, summary_folder, prefix
        self.wav_path = os.path.join(raw_folder, f"recording_{prefix}.wav")
        self.meta_path = os.path.join(raw_folder, f"session_{prefix}.json")
        self.omissions_path = os.path.join(raw_folder, f"omissions_{prefix}.txt")
        self.segments = []          # closed segments: [[start_dt, end_dt], ...]
        self.seg_start = None       # open segment
        self.seg_frames = 0
        self.sf = None
        self.attached = False
        self.finalized = False
        self.heard_sec = 0.0        # time the mic was attached to this session
        self.dead_sec = 0.0         # ...of which the mic delivered pure digital silence
        self.lock = threading.RLock()
        self.last_sync = time.monotonic()
        self.detector = SilenceDetector()
        self._reset_state()

    def _reset_state(self):
        self.pending = []           # quiet blocks held back until we know if the silence is long enough
        self.quiet_frames = 0
        self.omitting = False       # True once >= SILENCE_OMIT_SEC of silence has been dropped
        self.preroll = deque()
        self.preroll_frames = 0
        self.last_end = None

    # ---- persistence ----
    @classmethod
    def from_meta(cls, meta_path):
        with open(meta_path, "r", encoding="utf-8") as f:
            m = json.load(f)
        raw_folder = os.path.dirname(meta_path)
        s = cls(m["cal_name"], m["block_name"], m["date"],
                datetime.fromisoformat(m["block_start"]),
                datetime.fromisoformat(m["grace_start"]),
                datetime.fromisoformat(m["grace_end"]),
                raw_folder, os.path.join(os.path.dirname(raw_folder), "summary"), m["prefix"])
        s.segments = [[datetime.fromisoformat(a), datetime.fromisoformat(b)] for a, b in m.get("segments", [])]
        s.finalized = bool(m.get("finalized", False))
        s.heard_sec = float(m.get("heard_sec", 0.0))
        s.dead_sec = float(m.get("dead_sec", 0.0))
        return s

    def _save_meta_locked(self):
        segs = [list(x) for x in self.segments]
        if self.seg_start is not None and self.seg_frames > 0:
            segs.append([self.seg_start, self.seg_start + timedelta(seconds=self.seg_frames / FS)])
        meta = {
            "cal_name": self.cal_name, "block_name": self.block_name, "date": self.date_str,
            "block_start": self.block_start.isoformat(),
            "grace_start": self.grace_start.isoformat(), "grace_end": self.grace_end.isoformat(),
            "prefix": self.prefix, "finalized": self.finalized, "fs": FS,
            "heard_sec": round(self.heard_sec, 1), "dead_sec": round(self.dead_sec, 1),
            "segments": [[a.isoformat(), b.isoformat()] for a, b in segs],
        }
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=1)
        os.replace(tmp, self.meta_path)

    def save_meta(self):
        with self.lock:
            self._save_meta_locked()

    # ---- file handling ----
    def _open_file_locked(self):
        if os.path.exists(self.wav_path) and os.path.getsize(self.wav_path) > 44:
            try:
                f = sf.SoundFile(self.wav_path, mode="r+")
                if f.samplerate != FS or f.channels != CHANNELS:
                    # recorded by an older version with another format; never mix formats in one file
                    f.close()
                    old = self.wav_path[:-4] + f"_oldformat_{int(time.time())}.wav"
                    log(f"⚠️ {self.wav_path} has a different format; keeping it as {old} and starting a new file.")
                    os.replace(self.wav_path, old)
                else:
                    f.seek(0, sf.SEEK_END)
                    self.sf = f
                    return
            except PermissionError:
                raise
            except Exception as e:
                bad = self.wav_path + f".corrupt_{int(time.time())}"
                log(f"⚠️ Could not append to {self.wav_path} ({e!r}); keeping it as {bad} and starting a fresh file.")
                os.replace(self.wav_path, bad)
        self.sf = sf.SoundFile(self.wav_path, mode="w", samplerate=FS, channels=CHANNELS,
                               subtype="PCM_16", format="WAV")

    def _close_file_locked(self):
        if self.sf is not None:
            try:
                self.sf.close()
            except Exception:
                pass
            self.sf = None

    def _end_segment_locked(self):
        if self.seg_start is not None and self.seg_frames > 0:
            end = self.seg_start + timedelta(seconds=self.seg_frames / FS)
            self.segments.append([self.seg_start, end])
        self.seg_start, self.seg_frames = None, 0

    def _sync_locked(self):
        """Close + reopen the wav (O(1), updates the header) and persist the meta file."""
        if self.sf is not None:
            self.sf.close()
            self.sf = None
            self._open_file_locked()
        self._save_meta_locked()
        self.last_sync = time.monotonic()

    def _append_locked(self, block_start, data):
        if self.sf is None:
            self._open_file_locked()
        if self.seg_start is None:
            self.seg_start, self.seg_frames = block_start, 0
        self.sf.write(data)
        self.seg_frames += len(data)
        if time.monotonic() - self.last_sync >= SYNC_INTERVAL_SEC:
            self._sync_locked()

    def _flush_pending_locked(self, only_if_started=False):
        """Write held-back quiet audio to disk. With only_if_started, trailing quiet audio is thrown away
        when nothing but silence has ever been heard in this session."""
        pending, self.pending = self.pending, []
        self.quiet_frames = 0
        if only_if_started and self.seg_start is None and not self.segments:
            return
        for bs, d in pending:
            self._append_locked(bs, d)

    def _stop_current_locked(self):
        self._flush_pending_locked(only_if_started=True)
        self._end_segment_locked()
        self._close_file_locked()
        self._reset_state()
        self._save_meta_locked()

    def end_segment(self):
        """Stream restarted: never bridge the discontinuity."""
        with self.lock:
            self._stop_current_locked()

    # ---- called from the writer thread ----
    def write(self, block_end, data, dead=False):
        with self.lock:
            if not self.attached:
                return
            n = len(data)
            if n == 0:
                return
            block_start = block_end - timedelta(seconds=n / FS)
            self.heard_sec += n / FS
            if dead:
                self.dead_sec += n / FS

            # audio was dropped by the OS/driver -> start a new segment
            if self.last_end is not None and (block_start - self.last_end).total_seconds() > GAP_TOLERANCE_SEC:
                self._flush_pending_locked(only_if_started=True)
                self._end_segment_locked()
                self.preroll.clear()
                self.preroll_frames = 0
            self.last_end = block_end

            loud, db, thr = self.detector.classify(data)
            if dead:
                loud = False          # digital silence is never "sound"
            log_throttled(("lvl", self.prefix),
                          f"🎚️ '{self.block_name}': speech-band level {db:.0f} dBFS (sound threshold {thr:.0f} dBFS)"
                          + ("  [MIC DELIVERING DIGITAL SILENCE]" if dead else ""),
                          every=120)

            if self.omitting:
                if loud:
                    log_throttled(("snd", self.prefix), f"🔊 Sound detected again in '{self.block_name}'; recording.",
                                  every=10)
                    self.omitting = False
                    for pbs, pd in self.preroll:
                        self._append_locked(pbs, pd)
                    self.preroll.clear()
                    self.preroll_frames = 0
                    self._append_locked(block_start, data)
                else:
                    self.preroll.append((block_start, data))
                    self.preroll_frames += n
                    while self.preroll_frames > PREROLL_SEC * FS and len(self.preroll) > 1:
                        _, old = self.preroll.popleft()
                        self.preroll_frames -= len(old)
                return

            if loud:
                self._flush_pending_locked()
                self._append_locked(block_start, data)
                return

            # quiet block: hold it back until we know whether the silence lasts long enough
            self.pending.append((block_start, data))
            self.quiet_frames += n
            if self.quiet_frames / FS >= SILENCE_OMIT_SEC:
                self.pending = []
                self.quiet_frames = 0
                self._end_segment_locked()
                self._close_file_locked()      # header on disk is valid while we're omitting
                self._save_meta_locked()
                self.preroll.clear()
                self.preroll_frames = 0
                self.omitting = True
                log_throttled(("sil", self.prefix),
                              f"🔇 {SILENCE_OMIT_SEC:.0f}s+ of silence in '{self.block_name}'; omitting it from the .wav.",
                              every=10)

    def close(self):
        """Stop writing (detached / finished). Keeps the wav + meta on disk."""
        with self.lock:
            self.attached = False
            self._stop_current_locked()


# ==========================================
# RECORDER: one continuous mic stream -> writer thread -> all attached sessions
# ==========================================
PRIVACY_HINT = (
    "The microphone is delivering PURE DIGITAL SILENCE (not just a quiet room), so nothing can be recorded.\n\n"
    "This almost always means Windows is blocking desktop apps from the mic:\n"
    "Settings > Privacy & security > Microphone, then turn ON 'Microphone access', 'Let apps access your "
    "microphone' AND 'Let desktop apps access your microphone' (Python counts as a desktop app).\n\n"
    "Also check that the mic isn't muted (keyboard mic key / privacy shutter / Sound settings) and that no "
    "other app holds it exclusively.\n\nThe listener will keep re-trying automatically.")


class Recorder:
    def __init__(self):
        self.sessions = []
        self.lock = threading.Lock()
        self.q = queue.Queue()
        self.stream = None
        self.next_stream_try = 0
        self.choice = None              # (device_index, channels, samplerate)
        self.next_reprobe = 0
        self.stream_started = time.monotonic()
        self.last_signal = time.monotonic()
        self.last_cb_wall = time.time()
        self.mic_dead = False
        self._ch_energy = np.zeros(1)
        self._listed = False
        threading.Thread(target=self._writer_loop, daemon=True).start()

    # ---- audio callback (PortAudio thread): minimum work, never touch disk ----
    def _callback(self, indata, frames, time_info, status):
        try:
            self.last_cb_wall = time.time()
            if indata.shape[1] > 1:
                if len(self._ch_energy) != indata.shape[1]:
                    self._ch_energy = np.zeros(indata.shape[1])
                e = np.var(indata, axis=0)                      # variance ignores DC offset
                self._ch_energy = self._ch_energy * 0.95 + e * 0.05
                best = int(np.argmax(self._ch_energy))
                mono = indata[:, best].copy()
            else:
                mono = indata[:, 0].copy()
            dead = is_dead_block(indata)
            if not dead:
                self.last_signal = time.monotonic()
            self.q.put((datetime.now(), mono, str(status) if status else "", dead, self._rate))
        except Exception:
            pass

    _rate = FS

    def _writer_loop(self):
        while True:
            try:
                ts, data, status, dead, rate = self.q.get()
                if status:
                    log_throttled("audio_status", f"⚠️ Audio stream status: {status}", every=30)
                if rate != FS:
                    data = resample_to(data, rate, FS)
                with self.lock:
                    targets = list(self.sessions)
                for s in targets:
                    try:
                        s.write(ts, data, dead)
                    except Exception as e:
                        log_throttled(("write", s.wav_path), f"❌ Write error for {s.wav_path}: {e!r}", every=30)
            except Exception as e:
                log_throttled("writer", f"❌ Writer thread error: {e!r}\n{traceback.format_exc()}", every=30)

    def attach(self, s):
        with self.lock:
            if s in self.sessions:
                return False
            s.attached = True
            self.sessions.append(s)
        return True

    def detach(self, s):
        with self.lock:
            was = s in self.sessions
            if was:
                self.sessions.remove(s)
        s.close()
        return was

    # ---- device selection ----
    def _candidates(self):
        try:
            devs = sd.query_devices()
            apis = sd.query_hostapis()
        except Exception as e:
            log_throttled("qd", f"❌ Could not list audio devices: {e!r}", every=60)
            return [], []

        def api_of(i):
            return apis[devs[i]["hostapi"]]["name"]

        inputs = []
        for i, d in enumerate(devs):
            if d["max_input_channels"] <= 0:
                continue
            api = api_of(i).lower()
            name = d["name"].lower()
            if "wdm-ks" in api or "asio" in api:
                continue
            if any(w in name for w in BAD_DEVICE_WORDS):
                continue
            inputs.append(i)

        def rank(i):
            a = api_of(i)
            return (HOSTAPI_PREF.index(a) if a in HOSTAPI_PREF else len(HOSTAPI_PREF), i)

        ordered = sorted(inputs, key=rank)

        configured = []
        if MIC_DEVICE is not None:
            for i in ordered:
                if isinstance(MIC_DEVICE, int) and i == MIC_DEVICE:
                    configured.append(i)
                elif isinstance(MIC_DEVICE, str) and MIC_DEVICE.lower() in devs[i]["name"].lower():
                    configured.append(i)

        default_in = None
        try:
            default_in = int(sd.query_devices(kind="input")["index"])
        except Exception:
            try:
                di = sd.default.device[0]
                default_in = int(di) if di is not None and int(di) >= 0 else None
            except Exception:
                default_in = None

        order = []
        for i in configured + ([default_in] if default_in in inputs else []) + ordered:
            if i not in order:
                order.append(i)

        if not self._listed:
            self._listed = True
            lines = [f"   [{i}] {devs[i]['name']}  ({api_of(i)}, {devs[i]['max_input_channels']} ch)"
                     + ("  <- Windows default" if i == default_in else "") for i in ordered]
            log("🎛️ Input devices found:\n" + "\n".join(lines))
        return order[:MAX_PROBE_DEVICES], devs

    @staticmethod
    def _stream_kwargs(dev):
        kw = {}
        try:
            info = sd.query_devices(dev)
            api = sd.query_hostapis(info["hostapi"])["name"]
            if "WASAPI" in api and hasattr(sd, "WasapiSettings"):
                kw["extra_settings"] = sd.WasapiSettings(auto_convert=True)   # lets WASAPI accept 16 kHz
        except Exception:
            pass
        return kw

    def _pick_device(self):
        """Test-record each candidate (every channel count, fallback sample rate); return
        (device, channels, samplerate) of the first one that delivers real signal.
        If every device is digital silence, returns the first one that opens (and raises the alarm)."""
        order, devs = self._candidates()
        if not order:
            log_throttled("nodev", "❌ No input devices found.", every=60)
            notify("nodev", "No microphone found",
                   "The lecture listener cannot find any microphone. Plug one in or check Windows Sound settings.")
            return None
        fallback = None
        for i in order:
            d = devs[i]
            maxch = int(d["max_input_channels"])
            native = int(d.get("default_samplerate") or 0)
            rates = [FS] + ([native] if native and native != FS else [])
            for ch in dict.fromkeys([min(maxch, MAX_CAPTURE_CHANNELS), 2, 1]):
                if ch < 1 or ch > maxch:
                    continue
                for rate in rates:
                    try:
                        with sd.InputStream(device=i, samplerate=rate, channels=ch, dtype="float32",
                                            **self._stream_kwargs(i)) as st:
                            st.read(int(rate * 0.2))                 # let the device settle
                            data, _ = st.read(int(rate * PROBE_SEC))
                    except Exception as e:
                        log_throttled(("probe", i, ch, rate),
                                      f"   ⚠️ [{i}] {d['name']} ({ch} ch @ {rate} Hz) failed to open: {e!r}",
                                      every=300)
                        continue
                    rng = float(np.max(np.max(data, axis=0) - np.min(data, axis=0))) if len(data) else 0.0
                    if fallback is None:
                        fallback = (i, ch, rate)
                    if rng > DEAD_RANGE:
                        log(f"🎙️ Using microphone [{i}] {d['name']} ({ch} ch @ {rate} Hz) - signal detected "
                            f"(sample range {rng:.5f}).")
                        return (i, ch, rate)
                    log(f"🔇 [{i}] {d['name']} ({ch} ch @ {rate} Hz) opened but delivered only digital silence.")
                    break   # it opened at this rate; a different rate won't change a blocked mic, try next channel count
        if fallback is not None:
            self.mic_dead = True
            notify("privacy", "Microphone is silent", PRIVACY_HINT, every=1800)
        return fallback

    # ---- stream control (main thread only) ----
    def sync_stream(self):
        with self.lock:
            need = bool(self.sessions)
            current = list(self.sessions)
        running = self.stream is not None and getattr(self.stream, "active", False)

        if need and not running:
            if time.time() < self.next_stream_try:
                return
            self._stop_stream()
            try:
                if self.choice is None:
                    self.choice = self._pick_device()
                if self.choice is None:
                    raise RuntimeError("no usable input device")
                dev, ch, rate = self.choice
                for s in current:
                    s.end_segment()   # a restart means a discontinuity; never bridge it
                self._ch_energy = np.zeros(ch)
                self._rate = rate
                self.stream = sd.InputStream(device=dev, samplerate=rate, channels=ch, dtype="float32",
                                             latency="high", callback=self._callback,
                                             **self._stream_kwargs(dev))
                self.stream.start()
                self.stream_started = time.monotonic()
                self.last_signal = self.stream_started
                self.last_cb_wall = time.time()
                log("🎙️ Microphone stream started.")
            except Exception as e:
                self.stream = None
                self.choice = None
                self.next_stream_try = time.time() + 5
                log_throttled("stream", f"❌ Could not open microphone: {e!r}", every=30)

        elif need and running:
            if time.time() - self.last_cb_wall > STALL_SEC:
                # no audio callbacks at all: sleep/wake, unplugged device, driver hiccup -> just restart it
                log("⚠️ Microphone stream stalled (no audio arriving); restarting it. The lost time is listed "
                    "in the omissions file.")
                self._stop_stream()
                self.next_stream_try = 0
                return
            idle = time.monotonic() - max(self.last_signal, self.stream_started)
            if idle > DEAD_MIC_SEC:
                self.mic_dead = True
                notify("privacy", "Microphone is silent", PRIVACY_HINT, every=1800)
                if time.time() >= self.next_reprobe:
                    self.next_reprobe = time.time() + REPROBE_INTERVAL_SEC
                    log("🔁 Re-probing microphones...")
                    self._stop_stream()
                    self.choice = None
                    self.next_stream_try = 0
            elif self.mic_dead:
                self.mic_dead = False
                log("✅ Microphone signal is back.")

        elif not need and self.stream is not None:
            self._stop_stream()
            log("🎙️ Microphone stream stopped.")

    def _stop_stream(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def shutdown(self):
        self._stop_stream()
        for s in list(self.sessions):
            self.detach(s)


RECORDER = None


# ==========================================
# FINALIZATION (omissions file + queue transcription)
# ==========================================
def write_omissions_file(path, gaps, recorded, grace_start, grace_end, heard_sec=0.0, dead_sec=0.0):
    window_len = (grace_end - grace_start).total_seconds()
    lines = ["Omitted:"]
    if gaps:
        for gs, ge, wav_pos in gaps:
            ps = (gs - grace_start).total_seconds()
            pe = (ge - grace_start).total_seconds()
            line = f"{clock(gs)} to {clock(ge)} (window {mmss(ps)} to {mmss(pe)})"
            if 0 < wav_pos < recorded - 1:
                line += f" - cut falls at {mmss(wav_pos)} in the .wav"
            lines.append(line)
    else:
        lines.append("None. Session recorded completely without interruption.")
    lines.append("")
    lines.append(f"Recorded {mmss(recorded)} of a possible {mmss(window_len)} "
                 f"({clock(grace_start)} to {clock(grace_end)}).")
    lines.append(f"(Omissions are stretches of {SILENCE_OMIT_SEC:.0f}s or more of silence, time the app was "
                 f"out of range or not running, or audio lost by the microphone.)")
    if recorded <= 0:
        lines.append("")
        if dead_sec >= 5:
            lines.append("NOTHING WAS RECORDED: the microphone delivered pure digital silence "
                         f"for {mmss(dead_sec)} of the {mmss(heard_sec)} it was listening. "
                         "Check Windows Settings > Privacy & security > Microphone (allow desktop apps), "
                         "that the mic is not muted, and the input device in Sound settings.")
        elif heard_sec > 0:
            lines.append("The microphone worked, but no sound or speech was detected during this session, "
                         "so no .wav, transcript or summary was created.")
        else:
            lines.append("The listener never received any audio for this session "
                         "(not running, out of range of the location, or no microphone available).")
    elif dead_sec >= 5:
        lines.append("")
        lines.append(f"WARNING: the microphone delivered pure digital silence for {mmss(dead_sec)} of this session "
                     "(blocked by Windows privacy settings, muted, or disconnected). Nothing could be captured "
                     "during that time.")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def wav_has_audio(path, min_sec=1.0):
    try:
        info = sf.info(path)
        return info.samplerate > 0 and (info.frames / info.samplerate) >= min_sec
    except Exception:
        return False


def finalize_session(sess):
    sess.close()
    gaps, recorded = compute_omissions(sess.segments, sess.grace_start, sess.grace_end)
    write_omissions_file(sess.omissions_path, gaps, recorded, sess.grace_start, sess.grace_end,
                         sess.heard_sec, sess.dead_sec)
    sess.finalized = True
    sess.save_meta()
    log(f"🏁 Finalized '{sess.block_name}' ({sess.date_str}): recorded {mmss(recorded)}, "
        f"{len(gaps)} omission(s). Omissions: {sess.omissions_path}")
    if os.path.exists(sess.wav_path):
        if wav_has_audio(sess.wav_path):
            queue_transcription(sess.wav_path)
        else:
            log(f"🔇 No usable audio kept for '{sess.block_name}'; nothing to transcribe.")


def write_unrecorded_marker(raw_folder, grace_start, grace_end):
    path = os.path.join(raw_folder, "omissions_norecording.txt")
    if not os.path.exists(path):
        write_omissions_file(path, [(grace_start, grace_end, 0.0)], 0.0, grace_start, grace_end)


# ==========================================
# CLASS PROMPTS (persona for the summary)
# ==========================================
def _norm_key(s):
    return re.sub(r"\s+", " ", str(s)).strip().casefold()


def load_class_prompts():
    data = _read_json(PROMPTS_PATH, {})
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def find_class_prompt(block_name):
    """Persona text for a class, or '' when none was set. Matches the real class name or its folder name."""
    wanted = {_norm_key(block_name), _norm_key(safe_name(block_name))}
    for k, v in load_class_prompts().items():
        if wanted & {_norm_key(k), _norm_key(safe_name(k))}:
            return v.strip()
    return ""


# ==========================================
# TRANSCRIPTION + SUMMARY PIPELINE
# ==========================================
def paths_for_wav(wav_path):
    raw_folder = os.path.dirname(wav_path)
    date_folder = os.path.dirname(raw_folder)
    block_name = os.path.basename(os.path.dirname(date_folder))
    tp = re.sub(r"^recording_", "", os.path.splitext(os.path.basename(wav_path))[0])
    txt_path = os.path.join(raw_folder, f"transcript_{tp}.txt")
    summary_path = os.path.join(date_folder, "summary", f"summary_{tp}.txt")
    return txt_path, summary_path, block_name, raw_folder, tp


def real_block_name(raw_folder, tp, fallback):
    """The class name exactly as typed in the scheduler (the folder name has special characters stripped)."""
    m = _read_json(os.path.join(raw_folder, f"session_{tp}.json"), {})
    name = m.get("block_name") if isinstance(m, dict) else None
    return name if isinstance(name, str) and name.strip() else fallback


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def _has_text(path):
    return bool(_read_text(path).strip())


def _word_count(path):
    return len(_read_text(path).split())


def transcription_needed(txt_path):
    return (not os.path.exists(txt_path)) or os.path.exists(txt_path + ".progress.json")


def summary_needed(txt_path, summary_path):
    return ((not os.path.exists(summary_path)) and os.path.exists(txt_path)
            and _word_count(txt_path) >= MIN_SUMMARY_WORDS)


def recording_needs_work(wav_path):
    if not wav_has_audio(wav_path):
        return False
    txt_path, summary_path, *_ = paths_for_wav(wav_path)
    return transcription_needed(txt_path) or summary_needed(txt_path, summary_path)


def can_attempt(wav_path):
    count, last = attempts.get(wav_path, (0, 0))
    return count < MAX_ATTEMPTS and (time.time() - last) >= RETRY_COOLDOWN_SEC


def queue_transcription(wav_path):
    if whisper_model is None:
        return False
    with state_lock:
        if wav_path in queued_wavs or not can_attempt(wav_path):
            return False
        count, _ = attempts.get(wav_path, (0, 0))
        attempts[wav_path] = (count + 1, time.time())
        queued_wavs.add(wav_path)
    processing_queue.put(wav_path)
    log(f"🔄 Queued for transcription: {wav_path}")
    return True


# ---- segment filtering -------------------------------------------------------
def _norm_text(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower().replace("'", " ")).strip()


def _non_latin_share(t):
    letters = [c for c in t if c.isalpha()]
    if not letters:
        return 0.0
    bad = sum(1 for c in letters if ord(c) > 0x024F)   # beyond Latin Extended-B
    return bad / len(letters)


def keep_segment(seg, active, frame_offset):
    """Decide whether a Whisper segment is trustworthy English speech."""
    text = (seg.get("text") or "").strip()
    if not text or not re.search(r"[A-Za-z]", text):
        return False
    nsp = float(seg.get("no_speech_prob", 0.0))
    alp = float(seg.get("avg_logprob", 0.0))
    cr = float(seg.get("compression_ratio", 0.0))
    if nsp > SEG_MAX_NO_SPEECH:
        return False
    if nsp > 0.4 and alp < -0.7:
        return False
    if alp < SEG_MIN_AVG_LOGPROB:
        return False
    if cr > SEG_MAX_COMPRESSION:
        return False
    if _non_latin_share(text) > SEG_MAX_NON_LATIN:
        return False
    if _norm_text(text) in HALLUCINATIONS:
        return False
    # must overlap real sound in the audio itself
    a = max(0, int(float(seg.get("start", 0.0)) / FRAME_SEC) + frame_offset)
    b = max(a + 1, int(ceil(float(seg.get("end", 0.0)) / FRAME_SEC)) + frame_offset)
    part = active[a:b]
    if len(part) and float(np.mean(part)) < MIN_SEG_ACTIVE_FRAC:
        return False
    return True


def _dedupe_loops(texts):
    """Drop a sentence that Whisper repeats 3+ times in a row (a classic hallucination loop)."""
    out, last, run = [], None, 0
    for t in texts:
        n = _norm_text(t)
        if n == last:
            run += 1
        else:
            last, run = n, 1
        if run <= 2:
            out.append(t)
    return out


def frame_activity(audio):
    """Per 50 ms frame: speech-band level and whether it stands out from its 30 s window's noise floor."""
    db = frame_band_db(audio, WHISPER_SR)
    active = np.zeros(len(db), dtype=bool)
    fpw = int(round(WINDOW_SEC / FRAME_SEC))
    for i in range(0, len(db), fpw):
        seg = db[i:i + fpw]
        floor = float(np.percentile(seg, 10))
        thr = max(floor + ACTIVE_MARGIN_DB, ACTIVE_ABS_DBFS)
        active[i:i + fpw] = seg > thr
    return db, active


def english_probability(window_audio):
    """Whisper's own language-ID on a 30 s window. 1.0 for English-only models; None if detection fails."""
    if not getattr(whisper_model, "is_multilingual", True):
        return 1.0
    try:
        seg = whisper_mod.pad_or_trim(window_audio)
        try:
            mel = whisper_mod.log_mel_spectrogram(seg, n_mels=whisper_model.dims.n_mels)
        except TypeError:
            mel = whisper_mod.log_mel_spectrogram(seg)
        try:
            import torch
            dtype = torch.float16 if FP16 else torch.float32
            mel = mel.to(whisper_model.device).to(dtype)
        except Exception:
            mel = mel.to(whisper_model.device)
        _, probs = whisper_model.detect_language(mel)
        return float(probs.get("en", 0.0))
    except Exception as e:
        log_throttled("langid", f"⚠️ Language detection failed ({e!r}); relying on the other speech filters.", every=300)
        return None


def transcribe_run(run_audio, run_active):
    res = whisper_model.transcribe(
        run_audio,
        language="en",
        task="transcribe",
        temperature=(0.0, 0.2, 0.4),
        condition_on_previous_text=False,
        no_speech_threshold=SEG_MAX_NO_SPEECH,
        logprob_threshold=-1.0,
        compression_ratio_threshold=SEG_MAX_COMPRESSION,
        verbose=None,        # None = no printing and no tqdm (tqdm crashes under pythonw)
        fp16=FP16,
    )
    kept = [s["text"].strip() for s in (res.get("segments") or []) if keep_segment(s, run_active, 0)]
    return _dedupe_loops(kept)


def transcribe_chunk(block, fs):
    """One chunk of the wav -> text containing only confident English speech."""
    audio = to_whisper_audio(block, fs)
    if len(audio) < WHISPER_SR // 2:
        return ""
    db, active = frame_activity(audio)
    win = int(WINDOW_SEC * WHISPER_SR)
    fpw = int(round(WINDOW_SEC / FRAME_SEC))
    n_win = int(ceil(len(audio) / win))

    english = []
    for wi in range(n_win):
        d = db[wi * fpw:(wi + 1) * fpw]
        a = active[wi * fpw:(wi + 1) * fpw]
        if len(d) == 0 or float(np.mean(a)) < MIN_ACTIVE_FRAC or float(np.max(d)) < TRANSCRIBE_MIN_DBFS:
            english.append(False)           # silence / noise only: never shown to Whisper
            continue
        p = english_probability(audio[wi * win:(wi + 1) * win])
        if p is None:
            english.append(True)
        else:
            ok = p >= EN_MIN_PROB
            if not ok:
                log_throttled("noneng", f"   (skipping a window: English probability only {p:.2f})", every=60)
            english.append(ok)

    parts, wi = [], 0
    while wi < n_win:
        if not english[wi]:
            wi += 1
            continue
        wj = wi
        while wj < n_win and english[wj]:
            wj += 1
        run_audio = audio[wi * win:wj * win]
        run_active = active[wi * fpw:wj * fpw]
        parts.extend(transcribe_run(run_audio, run_active))
        wi = wj
    return " ".join(parts)


def transcribe_wav(wav_path, txt_path, label):
    """Chunked + resumable. Feeds Whisper numpy arrays directly (no ffmpeg dependency)."""
    progress_file = txt_path + ".progress.json"
    start_sec = 0.0
    if os.path.exists(progress_file) and os.path.exists(txt_path):
        try:
            with open(progress_file, "r") as f:
                start_sec = float(json.load(f).get("completed_seconds", 0))
        except Exception:
            start_sec = 0.0

    info = sf.info(wav_path)
    fs = info.samplerate
    total_sec = info.frames / fs
    if total_sec < 1:
        log(f"⚠️ {wav_path} is empty; nothing to transcribe.")
        return False

    log(f"✍️ Transcribing '{label}' ({mmss(total_sec)} of audio, starting at {mmss(start_sec)})...")
    while start_sec < total_sec:
        end_sec = min(start_sec + TRANSCRIBE_CHUNK_SEC, total_sec)
        start_frame = int(start_sec * fs)
        n_frames = int(end_sec * fs) - start_frame
        block, _ = sf.read(wav_path, start=start_frame, frames=n_frames, dtype="float32", always_2d=True)

        text = transcribe_chunk(block, fs)

        with open(txt_path, "a" if start_sec > 0 else "w", encoding="utf-8") as f:
            if text:
                f.write(text + "\n")
        start_sec = end_sec
        with open(progress_file, "w") as f:
            json.dump({"completed_seconds": start_sec}, f)

        pct = min(100, int(100 * start_sec / total_sec))
        log(f"   {label}: {pct}%", console=False)
        show_progress(label, pct)

    if os.path.exists(progress_file):
        os.remove(progress_file)
    if _has_text(txt_path):
        log(f"📄 Saved raw transcription: {txt_path}")
    else:
        log(f"🔇 No confident English speech found in '{label}'; transcript is empty and no summary will be made.")
    return True


# ---- summaries ---------------------------------------------------------------
SUMMARY_TASK = ("Summarize this text, adding nothing, but making the information clearer, more organized, "
                "and brief. Do not add facts, examples, explanations or opinions that are not in the text.")


def build_summary_prompt(text, persona="", part=None, parts=None):
    lines = [SUMMARY_TASK]
    if persona:
        lines.append(f'This is your persona, and it only changes how you write and organize the summary, '
                     f'never what it says: "{persona}"')
    if part is not None and parts and parts > 1:
        lines.append(f"This is part {part} of {parts} of a longer lecture; summarize only this part.")
    lines.append("")
    lines.append("TEXT:")
    lines.append('"""')
    lines.append(text.strip())
    lines.append('"""')
    lines.append("")
    lines.append("Write only the summary.")
    return "\n".join(lines)


def build_merge_prompt(partials, persona=""):
    lines = ["Below are summaries of consecutive parts of one lecture. Combine them into a single summary, "
             "adding nothing, but making the information clearer, more organized, and brief. "
             "Do not add anything that is not in the summaries."]
    if persona:
        lines.append(f'This is your persona, and it only changes how you write and organize the summary, '
                     f'never what it says: "{persona}"')
    lines.append("")
    lines.append("SUMMARIES:")
    lines.append('"""')
    lines.append("\n\n".join(p.strip() for p in partials))
    lines.append('"""')
    lines.append("")
    lines.append("Write only the combined summary.")
    return "\n".join(lines)


def ollama_generate(prompt):
    """Returns the model's text, or None if Ollama is unavailable / errored (already logged)."""
    try:
        r = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False,
                  "options": {"num_ctx": OLLAMA_NUM_CTX, "num_predict": OLLAMA_NUM_PREDICT, "temperature": 0.3}},
            timeout=1800,
        )
    except requests.exceptions.ConnectionError:
        log("⚠️ Ollama is not running; summary skipped (will retry later).")
        return None
    except requests.exceptions.RequestException as e:
        log(f"❌ Ollama request failed: {e!r}")
        return None
    if r.status_code != 200:
        hint = f" (try: ollama pull {OLLAMA_MODEL})" if r.status_code == 404 else ""
        log(f"❌ Ollama error (status {r.status_code}): {r.text[:300]}{hint}")
        return None
    try:
        return (r.json().get("response") or "").strip()
    except Exception:
        return None


def split_words(text, size):
    words = text.split()
    return [" ".join(words[i:i + size]) for i in range(0, len(words), size)] or [""]


def summarize_with_ollama(txt_path, summary_path, block_name, persona=""):
    raw_transcript = _read_text(txt_path)
    if len(raw_transcript.split()) < MIN_SUMMARY_WORDS:
        return
    log(f"🤖 Generating local AI summary for '{block_name}' via Ollama"
        + (" (with class persona)..." if persona else "..."))
    chunks = split_words(raw_transcript, SUMMARY_CHUNK_WORDS)
    if len(chunks) == 1:
        result = ollama_generate(build_summary_prompt(chunks[0], persona))
    else:
        partials = []
        for i, c in enumerate(chunks, 1):
            p = ollama_generate(build_summary_prompt(c, persona, i, len(chunks)))
            if not p:
                return
            partials.append(p)
        result = ollama_generate(build_merge_prompt(partials, persona))
    if not result:
        return
    os.makedirs(os.path.dirname(summary_path), exist_ok=True)
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(result)
    log(f"📄 Saved local AI summary: {summary_path}")


def process_recording(wav_path):
    txt_path, summary_path, folder_block_name, raw_folder, tp = paths_for_wav(wav_path)
    if transcription_needed(txt_path):
        if not transcribe_wav(wav_path, txt_path, folder_block_name):
            return
    if summary_needed(txt_path, summary_path):
        real_name = real_block_name(raw_folder, tp, folder_block_name)
        summarize_with_ollama(txt_path, summary_path, real_name, find_class_prompt(real_name))


def background_worker():
    while True:
        wav_path = processing_queue.get()
        try:
            process_recording(wav_path)
        except Exception as e:
            err_msg = f"Processing error for {wav_path}: {e!r}\n{traceback.format_exc()}"
            log(f"❌ {err_msg}")
            try:
                tp = paths_for_wav(wav_path)[4]
                with open(os.path.join(os.path.dirname(wav_path), f"transcription_error_{tp}.txt"),
                          "w", encoding="utf-8") as ef:
                    ef.write(err_msg)
            except Exception:
                pass
        finally:
            with state_lock:
                queued_wavs.discard(wav_path)
            processing_queue.task_done()


# ==========================================
# BACKFILL: finish anything left from today / yesterday
# ==========================================
def backfill_scan(known_wavs):
    if not os.path.isdir(TRANSCRIPTIONS_DIR):
        return
    now = datetime.now()
    dates = {(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(BACKFILL_DAYS + 1)}

    for cal in sorted(os.listdir(TRANSCRIPTIONS_DIR)):
        cal_dir = os.path.join(TRANSCRIPTIONS_DIR, cal)
        if not os.path.isdir(cal_dir):
            continue
        for block in sorted(os.listdir(cal_dir)):
            for d in dates:
                raw = os.path.join(cal_dir, block, d, "raw")
                if os.path.isdir(raw):
                    _scan_raw_folder(raw, known_wavs, now)


def _scan_raw_folder(raw, known_wavs, now):
    busy = set()
    for fn in sorted(os.listdir(raw)):
        if not (fn.startswith("session_") and fn.endswith(".json")):
            continue
        try:
            s = Session.from_meta(os.path.join(raw, fn))
        except Exception as e:
            log_throttled(("meta", fn), f"⚠️ Unreadable session file {fn}: {e!r}")
            continue
        if s.finalized or s.wav_path in known_wavs:
            continue
        if now >= s.grace_end:
            log(f"🛠️ Finishing session left over from an earlier run: {s.block_name} {s.date_str}")
            finalize_session(s)          # writes omissions + queues transcription
        else:
            busy.add(s.wav_path)         # window still open; the main loop will resume it

    for fn in sorted(os.listdir(raw)):
        if fn.lower().endswith(".wav"):
            wav = os.path.join(raw, fn)
            if wav in known_wavs or wav in busy:
                continue
            if recording_needs_work(wav):
                queue_transcription(wav)


# ==========================================
# MAIN LOOP
# ==========================================
def start_or_resume_session(cal_name, name, block_start, grace_start, grace_end):
    date_str = block_start.strftime("%Y-%m-%d")
    raw_folder, summary_folder = session_folders(cal_name, name, date_str)
    os.makedirs(raw_folder, exist_ok=True)
    os.makedirs(summary_folder, exist_ok=True)

    for fn in sorted(os.listdir(raw_folder)):
        if fn.startswith("session_") and fn.endswith(".json"):
            try:
                s = Session.from_meta(os.path.join(raw_folder, fn))
            except Exception:
                continue
            if not s.finalized and s.block_start == block_start:
                s.grace_start, s.grace_end = grace_start, grace_end
                log(f"🔄 Resuming session '{name}' (existing recording from earlier today).")
                return s

    prefix = datetime.now().strftime("%H%M%S")
    s = Session(cal_name, name, date_str, block_start, grace_start, grace_end,
                raw_folder, summary_folder, prefix)
    s.save_meta()
    log(f"🟢 Starting session: {name} (window {grace_start.strftime('%I:%M %p')} - {grace_end.strftime('%I:%M %p')})")
    return s



# ==========================================
# AUTO-UPDATE: watch the latest GitHub Release
# ==========================================
update_info = None      # set by the watcher thread when a newer release exists


def _version_key(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))) or (0,)


def installed_version():
    try:
        with open(VERSION_PATH, "r", encoding="utf-8") as f:
            return f.read().strip() or "0"
    except Exception:
        return "0"


def check_for_update():
    """Returns a dict describing the newer release, or None. Raises on network problems."""
    r = requests.get(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                     headers={"Accept": "application/vnd.github+json", "User-Agent": "lecture-listener-updater"},
                     timeout=20)
    if r.status_code == 404:
        log_throttled("upd404", f"ℹ️ Update check: no release found for {GITHUB_REPO} (or repo is private/misnamed).",
                      every=86400)
        return None
    r.raise_for_status()
    rel = r.json()
    tag = rel.get("tag_name", "")
    if _version_key(tag) <= _version_key(installed_version()):
        return None
    if tag == os.environ.get("LECTURE_SKIP_VERSION"):      # run.pyw gave up on this one after repeated failures
        return None
    assets = {a["name"]: a for a in rel.get("assets", [])}
    missing = [n for n in UPDATE_FILES if n not in assets]
    if missing:
        log_throttled("updmiss", f"⚠️ Release {tag} is missing {missing}; not updating yet.", every=3600)
        return None
    files = []
    for n in UPDATE_FILES:
        a = assets[n]
        digest = (a.get("digest") or "")
        files.append({"name": n, "url": a["browser_download_url"],
                      "sha256": digest.split(":", 1)[1] if digest.startswith("sha256:") else "",
                      "size": a.get("size", 0)})
    return {"version": tag, "files": files}


def update_watcher():
    global update_info
    time.sleep(20)
    while True:
        try:
            info = check_for_update()
            if info and (update_info is None or info["version"] != update_info["version"]):
                update_info = info
                log(f"⬆️ Update found: {installed_version()} -> {info['version']}. "
                    f"Will install as soon as nothing is recording or transcribing.")
        except Exception as e:
            log_throttled("upderr", f"ℹ️ Update check failed (probably offline): {e!r}", every=3600)
        time.sleep(UPDATE_CHECK_SEC)


def update_is_safe(recorder):
    """True only when no recording is being written AND no transcription/summary is queued or running."""
    with recorder.lock:
        recording = bool(recorder.sessions)
    return (not recording) and processing_queue.unfinished_tasks == 0


def apply_update_and_exit(recorder):
    if os.environ.get("LECTURE_LAUNCHER") != "1":
        log_throttled("upd_nolauncher", f"⬆️ Update {update_info['version']} is available, but this copy was not "
                      "started by run.pyw/run.exe, so it cannot restart itself. Start it through run.", every=3600)
        return
    _write_json(UPDATE_PENDING_PATH, update_info)
    log(f"⬆️ Idle. Closing so run can install {update_info['version']}...")
    recorder.shutdown()                      # closes any open .wav cleanly
    try:
        _log_fh.flush()
    except Exception:
        pass
    os._exit(UPDATE_EXIT_CODE)


def _emergency_shutdown():
    """Runs on normal exit / termination signals so in-progress audio is closed cleanly."""
    try:
        if RECORDER is not None:
            RECORDER.shutdown()
    except Exception:
        pass


def _signal_exit(signum, frame):
    log(f"👋 Received signal {signum}; saving in-progress audio and exiting.")
    _emergency_shutdown()
    os._exit(0)


def main_loop():
    global RECORDER
    log("🚀 Context-Aware Monitor Active (silence-skipping recording, background processing).")
    if whisper_model is not None:
        threading.Thread(target=background_worker, daemon=True).start()

    recorder = Recorder()
    RECORDER = recorder
    threading.Thread(target=update_watcher, daemon=True).start()
    atexit.register(_emergency_shutdown)
    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _signal_exit)
            except Exception:
                pass

    sessions = {}          # key -> Session (started this run, not yet finalized)
    done_keys = set()
    address_coords = {k: v for k, v in _read_json(ADDRESS_CACHE_PATH, {}).items()
                      if isinstance(v, list) and len(v) == 2}
    address_retry = {}
    calendars, last_cal_load = {}, 0.0
    cached_loc, next_loc_check = None, 0.0
    saved_loc = _read_json(LAST_LOCATION_PATH, {})
    if isinstance(saved_loc, dict) and "lat" in saved_loc and "lon" in saved_loc \
            and time.time() - float(saved_loc.get("time", 0)) < LOCATION_STALE_SEC:
        cached_loc = [saved_loc["lat"], saved_loc["lon"]]     # lets us start recording even if we start offline
    last_backfill = 0.0
    was_in_range = {}

    def lookup_address(address):
        if address in address_coords:
            return address_coords[address]
        if time.time() < address_retry.get(address, 0):
            return None
        coords = get_coordinates(address)
        if coords:
            address_coords[address] = coords
            _write_json(ADDRESS_CACHE_PATH, address_coords)
        else:
            address_retry[address] = time.time() + 60
            log_throttled(("geo", address), f"⚠️ Could not geocode address '{address}'; will retry.")
        return coords

    try:
        while True:
            try:
                now = datetime.now()

                if time.time() - last_cal_load > 60 or not calendars:
                    calendars = load_all_calendars()
                    last_cal_load = time.time()

                if time.time() >= next_loc_check:
                    loc = get_current_location()
                    if loc:
                        cached_loc = loc
                        _write_json(LAST_LOCATION_PATH, {"lat": loc[0], "lon": loc[1], "time": time.time()})
                        next_loc_check = time.time() + 300
                    else:
                        next_loc_check = time.time() + 30   # keep the last known location (works offline)

                # 1. close out sessions whose window has ended
                for key in [k for k, s in sessions.items() if now >= s.grace_end]:
                    s = sessions.pop(key)
                    recorder.detach(s)
                    finalize_session(s)
                    done_keys.add(key)
                    was_in_range.pop(key, None)

                # 2. start / resume / pause sessions
                for cal_name, blocks in calendars.items():
                    if not isinstance(blocks, list):
                        continue
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        name = block.get("name", "Untitled")
                        address = block.get("address", "")
                        day, start, end = block.get("day", ""), block.get("start", ""), block.get("end", "")
                        if not (address and day and start and end):
                            continue

                        base_start, base_end, grace_start, grace_end = get_block_timestamps(start, end, day)
                        if not grace_start:
                            continue
                        key = (cal_name, name, base_start.strftime("%Y-%m-%d"), start)
                        if key in done_keys:
                            continue

                        if now > grace_end:
                            # Window is over and we never created a session for it this run.
                            if key not in sessions:
                                raw_folder, _ = session_folders(cal_name, name, base_start.strftime("%Y-%m-%d"))
                                has_any = os.path.isdir(raw_folder) and any(
                                    f.lower().endswith(".wav") or (f.startswith("session_") and f.endswith(".json"))
                                    for f in os.listdir(raw_folder))
                                if not has_any:
                                    os.makedirs(raw_folder, exist_ok=True)
                                    write_unrecorded_marker(raw_folder, grace_start, grace_end)
                            done_keys.add(key)
                            continue
                        if now < grace_start:
                            continue

                        target = lookup_address(address)
                        in_range = bool(target and cached_loc and calculate_distance(cached_loc, target) <= PROXIMITY_KM)
                        sess = sessions.get(key)

                        if in_range:
                            if sess is None:
                                sess = start_or_resume_session(cal_name, name, base_start, grace_start, grace_end)
                                sessions[key] = sess
                            if recorder.attach(sess) and was_in_range.get(key) is False:
                                log(f"📍 Back in range of '{name}'; recording resumed.")
                            was_in_range[key] = True
                        elif sess is not None:
                            if recorder.detach(sess):
                                log(f"📍 Out of range of '{name}'; recording paused (session stays open until the window ends).")
                            was_in_range[key] = False

                recorder.sync_stream()

                # 3. backfill transcription (today + yesterday)
                if time.time() - last_backfill > 60:
                    last_backfill = time.time()
                    backfill_scan({s.wav_path for s in sessions.values()})

                # 4. a newer release exists and nothing is in progress -> hand over to run.pyw
                if update_info is not None and update_is_safe(recorder):
                    apply_update_and_exit(recorder)

                time.sleep(1)

            except KeyboardInterrupt:
                raise
            except Exception as e:
                log(f"❌ Main loop error: {e!r}\n{traceback.format_exc()}")
                time.sleep(5)

    except KeyboardInterrupt:
        log("👋 Stopping. Saving in-progress audio...")
        recorder.shutdown()
        # Sessions stay un-finalized on purpose: the next run resumes them or, if their
        # window has passed, writes the omissions file and transcribes them.


def mic_test(seconds=6):
    """python listener.pyw --mic-test : picks the microphone exactly like the listener does, records a few
    seconds, saves mic_test.wav next to this script and tells you whether the signal is usable."""
    def say(m):
        log(m)
        if not HAS_CONSOLE:
            _message_box("Microphone test", m, blocking=True)
    rec = Recorder()
    choice = rec._pick_device()
    if choice is None:
        say("MIC TEST: no microphone could be opened. See listener.log for the device list and errors.")
        return
    dev, ch, rate = choice
    name = sd.query_devices(dev)["name"]
    say(f"MIC TEST: recording {seconds} s from [{dev}] {name} ({ch} ch @ {rate} Hz). Please speak normally now...")
    with sd.InputStream(device=dev, samplerate=rate, channels=ch, dtype="float32",
                        **rec._stream_kwargs(dev)) as st:
        data, _ = st.read(int(rate * seconds))
    best = int(np.argmax(np.var(data, axis=0)))
    mono = resample_to(np.ascontiguousarray(data[:, best]), rate, FS)
    out = os.path.join(BASE_DIR, "mic_test.wav")
    try:
        sf.write(out, mono, FS, subtype="PCM_16")
    except Exception:
        pass
    if is_dead_block(data):
        verdict = ("FAIL - pure digital silence. Windows is almost certainly blocking the mic: Settings > Privacy & "
                   "security > Microphone > allow desktop apps; also check the mic isn't muted.")
    else:
        frames = frame_band_db(mono, FS)
        loud, floor = float(np.percentile(frames, 95)), float(np.percentile(frames, 10))
        if loud < -60:
            verdict = (f"WEAK - signal exists but is very quiet (speech peaks {loud:.0f} dBFS). Raise the mic level in "
                       "Windows Sound settings > Input, or speak closer.")
        elif loud - floor < 10:
            verdict = (f"OK, but no clear speech was heard (peaks {loud:.0f} dBFS vs background {floor:.0f} dBFS). "
                       "Try again while talking.")
        else:
            verdict = f"GOOD - speech peaks {loud:.0f} dBFS over background {floor:.0f} dBFS. Recording will work."
    say(f"MIC TEST RESULT: {verdict}\nA {seconds}-second sample was saved to {out} so you can listen to it.")


if __name__ == "__main__":
    if MIC_TEST:
        mic_test()
    else:
        main_loop()
