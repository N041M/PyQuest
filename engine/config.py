"""Constants, paths, and the settings file. Depends on nothing in the package."""

import os
import sys
import json
import shutil
import tempfile
import datetime

# The released version, shown by `doctor` so a learner (or a bug report) can
# say which build they run. Bump alongside the release tag (tag v1.0.3 <->
# VERSION "1.0.3"); the release workflow's zip carries whatever this says.
VERSION = "1.0.3"

# Project root is the folder that contains this package (and start.py, chapters/).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAPTERS_DIR = os.path.join(ROOT, "chapters")
USERS_DIR = os.path.join(ROOT, "users")            # per-user progress/answers
THEMES_DIR = os.path.join(ROOT, "themes")          # user-made JSON theme presets
SETTINGS_PATH = os.path.join(USERS_DIR, "settings.json")  # current user + theme
_LEGACY_SETTINGS = os.path.join(ROOT, "settings.json")    # pre-move location
WORK_FILENAME = "work.py"
TEXTBOOK_FILENAME = "textbook.md"        # the summonable syntax/tips reference
PY = sys.executable
TIMEOUT = 10
MODES = ("easy", "normal", "hard")

DEFAULT_SETTINGS = {"user": "default", "theme": "neon"}


def load_settings():
    # one-time move from the old root location into users/
    if os.path.exists(_LEGACY_SETTINGS) and not os.path.exists(SETTINGS_PATH):
        try:
            os.makedirs(USERS_DIR, exist_ok=True)
            os.replace(_LEGACY_SETTINGS, SETTINGS_PATH)
        except OSError:
            pass
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    out = dict(DEFAULT_SETTINGS)
    if isinstance(data, dict):
        out.update(data)
    return out


def write_json(path, data):
    """Write JSON atomically: a crash mid-write can never leave a corrupt or
    half-written file (the temp file is renamed into place in one step)."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                               prefix=os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_settings(settings):
    os.makedirs(USERS_DIR, exist_ok=True)
    write_json(SETTINGS_PATH, settings)


def set_setting(key, value):
    s = load_settings()
    s[key] = value
    save_settings(s)
    return s


def _term_width():
    # Frames follow the terminal down to 40 columns: a hard floor above the
    # real width (the old 56) drew every box wider than a narrow panel, so each
    # frame line wrapped mid-border. Below 40 the content itself can't breathe,
    # so that stays the floor and clipping/wrap is accepted there.
    try:
        cols = shutil.get_terminal_size((80, 24)).columns
    except Exception:
        cols = 80
    return max(40, min(cols, 120))


WIDTH = _term_width()       # frames span the terminal (capped for readability)


def term_size():
    """The terminal's live (columns, lines) from the real ioctl size, with a
    plain fallback off a TTY. The single source for in-place-repaint fit checks
    -- distinct from WIDTH, the capped frame width fixed once at import."""
    try:
        s = os.get_terminal_size(sys.stdout.fileno())
        return s.columns, s.lines
    except OSError:
        return 80, 24


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def rel(path):
    return os.path.relpath(path, ROOT)
