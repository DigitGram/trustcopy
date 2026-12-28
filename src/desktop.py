# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DigitGram
"""The desktop side of TrustCopy, without GTK windows: the settings, the Files (Nautilus, Nemo, Caja) right-click
entries, the keyboard shortcuts and restarting the file managers. The copy engine is in core.py."""
import contextlib
import functools
import glob
import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path

try:
    from gi.repository import Gio, GLib  # only restarting Files needs them: everything else here runs without PyGObject
except ImportError:
    Gio = GLib = None

import i18n
from core import ALGOS, SUM_ALGOS, __version__
from i18n import N_, _

# --------------------------------------------------------------------------- settings

CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "trustcopy" / "settings.json"
CONFLICTS = ("ask", "skip", "keep_both", "newer", "overwrite")
AFTER = ("keep", "clean", "always")  # what the window does when the job is over
DEFAULTS = {"verify": True, "algo": "crc32", "conflict": "ask", "after": "keep", "sums": False, "sums_algo": "sha256",
            "notify": True, "sound": False, "menu": "scripts", "extension": False, "menu_name": "", "shortcuts": False, "keys": {}, "language": "auto",
            "recent": [],  # the folders copied to last, for the start window
            "update_check": False, "update_last": 0,  # weekly check at start: off until the user switches it on
            "entries_created": False}  # the .deb creates the right-click entries at the first start (see first_run_entries)


def shown(text):
    """Text for a label: file names need not be valid UTF-8, but GTK only takes text that is."""
    return os.fsencode(text).decode("utf-8", "replace")


def write_atomic(path, text):
    """Replace `path` with `text` all at once, so a crash never leaves half a file. A link stays a link
    and an existing file keeps its mode."""
    path = os.path.realpath(path)  # the rename would replace a link itself
    part = f"{path}.part"
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)  # a stale part or a planted link: never write through it
        with open(part, "x", encoding="utf-8", errors="surrogateescape") as f:  # a name that is no UTF-8 goes in byte for byte
            f.write(text)
            f.flush()
            os.fsync(f.fileno())  # on the disk before it gets the name: a power cut must not leave an empty file (XFS does not flush on a rename)
        with contextlib.suppress(FileNotFoundError):  # a new file keeps the default mode; an old one its own
            shutil.copymode(path, part)
        os.replace(part, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(part)
        raise


def allowed():
    """Settings with a fixed set of values: {key: tuple of values}."""
    return {"algo": tuple(ALGOS), "sums_algo": tuple(SUM_ALGOS), "conflict": CONFLICTS, "after": AFTER, "menu": ("scripts", "folder"),
            "language": ("auto", *i18n.languages())}


def load_config():
    """Saved settings merged over DEFAULTS, so a new setting never needs a migration. A value of the wrong
    type or outside allowed() counts as not saved, so a hand-edited file cannot crash a window.
    shortcut: the items of a list setting are not checked, the code that reads them filters."""
    config = dict(DEFAULTS)
    try:
        saved = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):  # missing or corrupt file: use defaults
        return config
    if isinstance(saved, dict):
        choices = allowed()
        config.update({k: v for k, v in saved.items()
                       if k in DEFAULTS and type(v) is type(DEFAULTS[k]) and v in choices.get(k, (v,))})
        if saved.get("algo") == "blake2b":  # offered up to 1.2, no longer: SHA-256 is the next one up
            config["algo"] = "sha256"
    config["menu_name"] = " ".join(config["menu_name"].split())[:40]  # a hand-edited name is tidied like a typed one
    return config


def set_option(key, value):
    """Persist one setting. Only values that differ from DEFAULTS are written, so a better default later
    reaches everyone who never chose otherwise.

    The right-click entries and their shortcuts depend on the language, the menu style and the shortcut
    settings, so changing any of them rebuilds them; returns an error text (file not writable,
    install_scripts()'s), else None.
    """
    if key == "menu_name":
        value = " ".join(str(value).split())[:40]  # one line, no padding, nothing a menu would choke on
    saved = {**load_config(), key: value}
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(CONFIG_FILE, json.dumps({k: v for k, v in saved.items() if v != DEFAULTS.get(k)}, indent=2))
    except OSError as e:
        return str(e)
    if key == "language":
        i18n.set_language(value)
    error = install_scripts() if key in ("language", "menu", "extension", "menu_name", "shortcuts", "keys") else None
    if error and key == "extension" and value:  # it could not be put in place: the setting must not claim it is
        set_option("extension", False)
    return error


RECENT = 3  # how many target folders are remembered


def recent_targets():
    def usable(folder):  # the file may have been edited by hand
        try:
            return os.path.isabs(folder) and b"\0" not in os.fsencode(folder)
        except (TypeError, UnicodeEncodeError):
            return False
    return [f for f in load_config()["recent"] if usable(f)][:RECENT]


def remember_target(folder):
    """Puts `folder` first in the list of the start window."""
    folder, before = os.path.abspath(folder), recent_targets()
    if before[:1] != [folder]:
        set_option("recent", [folder, *(f for f in before if f != folder)][:RECENT])


def target_room(folder):
    """(free bytes, device) of a folder that can be written to, else None. The bytes are None where the file system does not tell (phones, some shares)."""
    if not os.path.isdir(folder) or not os.access(folder, os.W_OK):
        return None
    usage = shutil.disk_usage(folder)
    return usage.free if usage.total else None, os.stat(folder).st_dev


def reset_config():
    """Back to the defaults: forget every saved setting. Like set_option, returns an error text, else None."""
    try:
        if CONFIG_FILE.exists():  # emptied, not deleted: a link into a dotfiles folder stays a link
            write_atomic(CONFIG_FILE, "{}")
    except OSError as e:
        return str(e)
    i18n.set_language("auto")
    return install_scripts()  # the entries follow the language


# --------------------------------------------------------------------------- update check
# Opt-in and never automatic beyond a notice: one GET to GitHub's "latest release", no data sent, nothing downloaded or installed.
# Updating stays "run the signed install.sh again". Not offered in a Flatpak: its store brings the updates.
RELEASES_API = "https://api.github.com/repos/DigitGram/trustcopy/releases/latest"
UPDATE_INTERVAL = 7 * 24 * 3600
update_found = None  # (version, page) of a newer release, once one was found: the settings show it at once


PACKAGED = Path(__file__).resolve().is_relative_to("/usr")  # the .deb: the program sits below /usr, not in the user's home


def update_check_offered():
    return not os.path.exists("/.flatpak-info")


def version_tuple(text):
    """"v1.2.1" -> (1, 2, 1); None if it does not look like a version."""
    parts = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip())
    return tuple(int(n) for n in parts[1].split(".")) if parts else None


def latest_release(timeout=5):
    """(version, page) of the newest release, or raises OSError/ValueError (offline, rate limit, odd answer)."""
    import urllib.request
    request = urllib.request.Request(RELEASES_API, headers={"Accept": "application/vnd.github+json", "User-Agent": f"TrustCopy/{__version__}"})
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        data = json.load(answer)
    tag, page = data["tag_name"], data["html_url"]
    if not isinstance(tag, str) or version_tuple(tag) is None or not str(page).startswith("https://github.com/DigitGram/"):
        raise ValueError("unexpected answer")
    return tag.lstrip("v"), page


def newer_release():
    """(version, page) if a newer release exists, else None; raises like latest_release()."""
    version, page = latest_release()
    return (version, page) if version_tuple(version) > version_tuple(__version__) else None


def update_due(now=None):
    """True when the weekly check is switched on and the last one is over a week ago."""
    config = load_config()
    return update_check_offered() and config["update_check"] and (now or time.time()) - config["update_last"] >= UPDATE_INTERVAL


# --------------------------------------------------------------------------- Files (Nautilus) integration
# By default Nautilus scripts, so there is no extra dependency; the price is that the entries live under "Scripts", flat or in a
# "TrustCopy" submenu (setting "menu"), and that Files passes individually selected files in one environment variable (Linux caps it
# at 128 KiB: about 1,500 files of typical path length): beyond that the script silently does not start. A selected folder is not
# affected. Opt-in (setting "extension", needs python3-nautilus): a nautilus-python extension instead, see nautilus_ext.py.

DATA = Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser()
SCRIPTS_DIR = DATA / "nautilus/scripts"
# Nemo and Caja are forks of Files with its script mechanism: only the folder and the variables' prefix differ,
# so one text serves all three (it also keeps working when a user links their folders to one).
# Their shortcuts are left out: they save their key files themselves on quit and would overwrite ours.
FORKS = {"nemo": DATA / "nemo/scripts",
         "caja": Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "caja/scripts"}
SCRIPT_PREFIX = "TrustCopy: "  # keeps our entries together and recognisable in a crowded Scripts menu
MENU_DIR = "TrustCopy"  # the same entries as a submenu: Nautilus shows script folders as submenus
SCRIPT_ACTIONS = {"copy": N_("Copy to…"), "move": N_("Move to…"), "paste": N_("Paste from clipboard")}
# xargs keeps odd file names intact (no word splitting, no globbing)
_SELECTION = "printf '%s' \"{uris}\" | xargs -r -d '\\n' {bin} {op} --"
SCRIPT_BODIES = {
    "copy": _SELECTION,
    "move": _SELECTION,
    "paste": 'exec {bin} paste --to "{here}"',
}
_VARS = dict(uris="${NAUTILUS_SCRIPT_SELECTED_URIS:-${NEMO_SCRIPT_SELECTED_URIS:-$CAJA_SCRIPT_SELECTED_URIS}}",
             here="${NAUTILUS_SCRIPT_CURRENT_URI:-${NEMO_SCRIPT_CURRENT_URI:-$CAJA_SCRIPT_CURRENT_URI}}")


# Never change this text: older entries are recognised only by this line, so a new wording would orphan them all.
MARKER = "# Written by TrustCopy from its settings, replaced or deleted whenever they change"
LAUNCHER = Path("/usr/bin/trustcopy") if PACKAGED else Path("~/.local/bin/trustcopy").expanduser()  # where the .deb or install.sh puts it: a run from a checkout must not bind the menu to itself


def script_text(op):
    """The content of the entry for `op`."""
    return "#!/bin/sh\n" + MARKER + "\n" + SCRIPT_BODIES[op].format(bin=shlex.quote(str(LAUNCHER)), op=op, **_VARS) + "\n"


def script_path(title, folder, base=None):
    """Where the Scripts entry for `title` lives (in `base`, Files' folder by default); its file name is the menu label."""
    base = base or SCRIPTS_DIR
    return base / MENU_DIR / _(title) if folder else base / (SCRIPT_PREFIX + _(title))


def menu_entries(base=None):
    """Paths of the right-click entries for the current language and menu style (what Files will list)."""
    folder = load_config()["menu"] == "folder"
    return [script_path(title, folder, base) for title in SCRIPT_ACTIONS.values()]


def files_setup():
    """What each file manager reads when it starts, by program: the entries it lists (the forks the same names in their
    own folders) and, for Files only, the shortcuts file and whether the extension is in use. A change shows after a restart
    (the extension's texts and name are read each time the menu opens, so those need none)."""
    try:
        shortcuts = ACCELS_FILE.read_bytes()
    except OSError:
        shortcuts = b""
    entries, via_extension = menu_entries(), extension_in_use()
    return {"nautilus": ([] if via_extension else entries, b"" if via_extension else shortcuts, via_extension), **dict.fromkeys(FORKS, entries)}


def _ours(path):
    """True for an entry we wrote (its second line is MARKER): only those are ever removed."""
    try:
        if not path.is_file():  # a folder, or a FIFO, which would block open()
            return False
        with path.open() as f:
            f.readline(200)  # the shebang
            return f.readline(200).rstrip("\n") == MARKER
    except (OSError, ValueError):  # unreadable, or not text
        return False


EXTENSION_FILE = DATA / "nautilus-python/extensions/trustcopy.py"
EXTENSION_SOURCE = Path(__file__).resolve().parent / "nautilus_ext.py"
MENU_FILE = DATA / "trustcopy/menu.json"  # what the extension reads each time the menu opens (the same path is in nautilus_ext.py)


def extension_available():
    """True when Files can load Python extensions (python3-nautilus, for Files 43 and newer)."""
    patterns = ("/usr/lib/*/nautilus/extensions-4", "/usr/lib64/nautilus/extensions-4", "/usr/lib/nautilus/extensions-4")
    return any(Path(d, "libnautilus-python.so").exists() for pattern in patterns for d in glob.glob(pattern))


def extension_in_use():
    """True when the setting is on and Files can use it: then the Scripts entries and their shortcuts are gone."""
    return load_config()["extension"] and extension_available()


def _extension_text():
    return "#!/usr/bin/python3\n" + MARKER + "\n" + EXTENSION_SOURCE.read_text()


def _apply_extension(on):
    """Puts the extension and its menu texts in place when `on`, else takes them away (the file only if it is ours).
    Returns an error text, or None. A file of that name that is not ours is never replaced."""
    if on:
        if (EXTENSION_FILE.exists() or EXTENSION_FILE.is_symlink()) and not _ours(EXTENSION_FILE):
            return _("Not changed: {path} is not a file of TrustCopy.").format(path=EXTENSION_FILE)
        menu = {"launcher": str(LAUNCHER), "name": load_config()["menu_name"] or MENU_DIR, "labels": {op: _(title) for op, title in SCRIPT_ACTIONS.items()}}
        MENU_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(MENU_FILE, json.dumps(menu, ensure_ascii=False))  # the extension reads it each time the menu opens: never half written
        EXTENSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(EXTENSION_FILE, _extension_text())
    else:
        MENU_FILE.unlink(missing_ok=True)
        with contextlib.suppress(OSError):  # install.sh keeps the program there; with the .deb nothing else is in it
            MENU_FILE.parent.rmdir()
        if _ours(EXTENSION_FILE):
            EXTENSION_FILE.unlink()
    return None


def _our_entries(base):
    """The entries we wrote to the Scripts folder `base`: any language, any style, even from an older translation."""
    return [p for p in (*base.glob(SCRIPT_PREFIX + "*"), *(base / MENU_DIR).glob("*")) if _ours(p)]


def sync_entries():
    """At every start, for the setting "separate entry". An update of the .deb cannot write to the users' homes: a copy of the extension that
    is not this version's is replaced. And if Files cannot load extensions any more (python3-nautilus was removed), the Scripts entries come back."""
    if not load_config()["extension"]:
        return
    if not extension_available():
        if _ours(EXTENSION_FILE) or MENU_FILE.exists() or not _our_entries(SCRIPTS_DIR):
            install_scripts()
    elif PACKAGED and _ours(EXTENSION_FILE):  # install.sh replaces it itself
        with contextlib.suppress(OSError):
            if EXTENSION_FILE.read_bytes() != _extension_text().encode():
                write_atomic(EXTENSION_FILE, _extension_text())  # not the menu texts: this start may have another language, from cron for example


def install_scripts(remove_only=False):
    """(Re)create the right-click entries in the current language and menu style, dropping stale ones,
    for Files and for each fork that is installed.
    Returns an error text, or None on success."""
    problem = None
    try:
        via_extension = not remove_only and extension_in_use()  # then Files gets no scripts (no double entries) and no shortcuts
        if via_extension and (problem := _apply_extension(True)):
            via_extension = False  # not ours to replace: the Scripts entries stay
        elif not via_extension:
            _apply_extension(False)
        seen = set()
        for fm, base in (("nautilus", SCRIPTS_DIR), *FORKS.items()):
            if base.resolve() in seen:  # linked to another one: a second pass would delete what the first wrote
                continue
            if not (via_extension and fm == "nautilus"):  # that pass writes nothing: a fork linked to its folder still needs its turn
                seen.add(base.resolve())
            for old in _our_entries(base):
                old.unlink()
            with contextlib.suppress(OSError):  # not there, or holds files that are not ours
                (base / MENU_DIR).rmdir()
            if remove_only or (via_extension and fm == "nautilus") or not (fm == "nautilus" or shutil.which(fm)):
                continue  # a fork that is not installed gets no folder; its old entries are gone anyway
            for key, script in zip(SCRIPT_ACTIONS, menu_entries(base)):
                if os.path.lexists(script):  # ours are gone by now: this is the user's own script, or a link to it
                    continue
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text(script_text(key))
                script.chmod(0o755)
    except (OSError, RuntimeError) as e:  # RuntimeError: resolve() on a symlink loop
        return str(e)
    return problem or install_accels(remove_only or via_extension)


def first_run_entries():
    """The .deb cannot write into the users' homes, so its first start creates the right-click entries, once.
    True if there were none before (the file managers then need a restart to show them). Up to 1.7 the setting was called "integrated" and stayed
    when the package was removed, so it says nothing about the entries."""
    if not PACKAGED or load_config()["entries_created"]:
        return False
    new = not _our_entries(SCRIPTS_DIR) and not _ours(EXTENSION_FILE)
    error = install_scripts()
    if error and not isinstance(error, Note):  # a key that is taken does not matter here
        return False
    return set_option("entries_created", True) is None and new


# --------------------------------------------------------------------------- shortcuts
# Files reads ~/.config/nautilus/scripts-accels when it starts: one "<accelerator> <script file name>" line per
# shortcut, and it skips "#" lines. Our lines sit between two such lines, so they are found again whatever
# language their names were written in. Files lets its own shortcuts win over a script's, and of two scripts
# on one key only one runs: hence the check before a key is written.
# shortcut: a key is checked against GNOME's shortcuts, the user's other script keys and a list of Files' own
# keys (version 46), so a global shortcut of another program, or a key a later Files adds, stays unseen.

ACCELS_FILE = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "nautilus/scripts-accels"
ACCEL_DEFAULTS = {"copy": "<Primary><Alt>c", "move": "<Primary><Alt>x", "paste": "<Primary><Alt>v"}  # next to Ctrl+C, X, V of Files
# Never change these two lines: older blocks are recognised by them.
ACCELS_BEGIN = "# TrustCopy shortcuts, written from its settings, replaced or deleted whenever they change"
ACCELS_END = "# end of TrustCopy shortcuts"
CUSTOM_SHORTCUT = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"  # Settings > Keyboard > custom shortcuts


def accel_key(accel):
    """A key in one spelling, so "<Control><Alt>X" and "<alt><Primary>x" compare equal; None if it is no key."""
    found = re.fullmatch(r"((?:<\w+>)+)(\w+)", accel.strip().lower())
    if not found:
        return None
    names = {"primary": "ctrl", "control": "ctrl", "mod1": "alt", "mod4": "super"}
    return frozenset(names.get(m, m) for m in re.findall(r"\w+", found[1])), found[2]


def accel_label(accel):
    """"<Primary><Alt>c" as "Ctrl+Alt+C"."""
    if not accel_key(accel):  # a bare key
        return accel
    mods, key = accel_key(accel)
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "super": "Super"}
    return "+".join([*(names.get(m, m) for m in names if m in mods), key.title()])


# What Files binds itself (46.4; it wins over a script's key). Keys must carry Ctrl, Alt or Super, so only those are listed.
FILES_KEYS = {accel_key(k) for k in (
    *(f"<Primary>{c}" for c in "acdfhilmnoqrstvwxz0123"), *(f"<Primary><Shift>{c}" for c in "fimntz"), "<Primary><Alt>o",
    "<Primary>plus", "<Primary>minus", "<Primary>equal", "<Primary>Page_Up", "<Primary>Page_Down", "<Primary>Return",
    *(f"<Alt>{k}" for k in ("Left", "Right", "Up", "Down", "Home", "Return", *"012345678")))}


def gnome_shortcuts():
    """The keys GNOME itself uses, as accel_key()s: every setting of a "keybindings" schema, the media keys
    and the custom shortcuts. shortcut: found by schema name, so a shortcut kept elsewhere is missed."""
    taken = set()
    if Gio is None:
        return taken
    source = Gio.SettingsSchemaSource.get_default()
    for name in source.list_schemas(True)[0]:
        if "keybindings" not in name and not name.endswith(".media-keys"):
            continue
        settings = Gio.Settings.new(name)
        keys = settings.props.settings_schema.list_keys()
        for key in keys:
            value = settings.get_value(key).unpack()
            taken.update(accel_key(a) for a in (value if isinstance(value, list) else [value]) if isinstance(a, str))
        if "custom-keybindings" in keys and source.lookup(CUSTOM_SHORTCUT, True):
            for path in settings.get_strv("custom-keybindings"):
                if not (path.startswith("/") and path.endswith("/") and "//" not in path):
                    continue  # GSettings answers any other path with NULL, and PyGObject raises on that
                taken.add(accel_key(Gio.Settings.new_with_path(CUSTOM_SHORTCUT, path).get_string("binding")))
    taken.discard(None)
    return taken


def without_ours(text):
    """The shortcuts file without our block."""
    return re.sub(rf"^{re.escape(ACCELS_BEGIN)}\n.*?^{re.escape(ACCELS_END)}\n?", "", text, flags=re.S | re.M)


def shortcut_keys():
    """{action: key}: what the user chose (setting "keys") over the defaults; a value that is no key counts as not chosen."""
    chosen = load_config()["keys"]
    return {op: chosen[op] if isinstance(chosen.get(op), str) and accel_key(chosen[op]) else default for op, default in ACCEL_DEFAULTS.items()}


def taken_keys(foreign=None):
    """The keys of others, as accel_key()s: GNOME, Files and the other script lines (`foreign`: the shortcuts file
    without our block; read when not given)."""
    if foreign is None:
        try:
            foreign = without_ours(ACCELS_FILE.read_text(encoding="utf-8", errors="surrogateescape"))
        except OSError:
            foreign = ""
    lines = (line.partition(" ")[0] for line in foreign.splitlines() if not line.startswith("#"))
    return gnome_shortcuts() | FILES_KEYS | {accel_key(line) for line in lines}


def key_problem(accel, op, taken=None):
    """Why `accel` cannot be the key of action `op`: a short text, or None when it is fine."""
    key = accel_key(accel)
    if not key or not key[0] & {"ctrl", "alt", "super"}:  # a bare or shifted letter would break typing in Files
        return _("Use Ctrl, Alt or Super with the key.")
    mine = {accel_key(a) for other, a in shortcut_keys().items() if other != op}
    if key in mine | (taken_keys() if taken is None else taken):
        return _("Already in use.")
    return None


class Note(str):
    """A message that is no error, e.g. keys left out."""


def install_accels(remove_only=False):
    """Writes our shortcuts into the file Files reads, or takes them out (switch off, or remove_only). A key that is
    in use already is left out. Returns an error text, or a note naming the keys left out, else None."""
    try:
        old = ACCELS_FILE.read_text(encoding="utf-8", errors="surrogateescape")
    except FileNotFoundError:
        old = ""
    except OSError as e:
        return str(e)
    kept = without_ours(old)
    kept += "" if kept.endswith("\n") or not kept else "\n"
    lines, busy = [], []
    if load_config()["shortcuts"] and not remove_only:
        taken = taken_keys(kept)
        keys = shortcut_keys()
        for op, entry in zip(SCRIPT_ACTIONS, menu_entries()):
            if key_problem(keys[op], op, taken):
                busy.append(accel_label(keys[op]))
            else:
                lines.append(f"{keys[op]} {entry.name}")
    new = kept + ("\n".join([ACCELS_BEGIN, *lines, ACCELS_END]) + "\n" if lines else "")
    try:
        if new != old and new.strip():
            ACCELS_FILE.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(ACCELS_FILE, new)
        elif new != old:
            write_atomic(ACCELS_FILE, new) if ACCELS_FILE.is_symlink() else ACCELS_FILE.unlink()  # nothing but our block was in it; a dotfiles link stays a link
    except OSError as e:
        return str(e)
    return Note(_("Already in use, so not set: {keys}").format(keys=", ".join(busy))) if busy else None


# --------------------------------------------------------------------------- staying awake

def keep_awake():
    """Ask systemd-logind not to put the computer to sleep until let_sleep() (or this process) ends. Used by the terminal
    mode; the windows use the session's own inhibit (Gtk.Application.inhibit). Returns a handle, or None where this is not
    possible (no PyGObject, no logind, a refusal): the copy then just runs without it."""
    if Gio is None:
        return None
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        reply, fds = bus.call_with_unix_fd_list_sync(
            "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "Inhibit",
            GLib.Variant("(ssss)", ("sleep", "TrustCopy", "Copying files", "block")), GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE, 2000, None, None)
        return fds.get(reply.unpack()[0])  # the lock lasts as long as this descriptor is open
    except Exception:  # GLib.Error and anything odd: staying awake is a courtesy, never a reason to stop a copy
        return None


def let_sleep(handle):
    if handle is not None:
        with contextlib.suppress(OSError):
            os.close(handle)


# --------------------------------------------------------------------------- power

def power(action):
    """Suspend or power off the computer ("suspend" or "poweroff") through systemd-logind. Returns an error text, or None when the request
    was accepted. interactive: logind may ask for a password where the user has no right to do it."""
    if Gio is None:
        return "PyGObject is missing"
    try:
        Gio.bus_get_sync(Gio.BusType.SYSTEM, None).call_sync(
            "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "Suspend" if action == "suspend" else "PowerOff",
            GLib.Variant("(b)", (True,)), None, Gio.DBusCallFlags.NONE, 10000, None)
    except Exception as e:  # a refusal, no bus, a timeout
        return getattr(e, "message", None) or str(e)
    return None


# --------------------------------------------------------------------------- restarting the file managers

FILE_MANAGERS = {"nautilus": "org.gnome.Nautilus", "nemo": "org.Nemo", "caja": "org.mate.Caja"}  # program: its bus name
# shortcut: nemo-desktop (its own process) is not restarted, so the desktop's right-click menu changes only at the next login;
# and in MATE the session restarts Caja too, so the one we start may win and run outside the session till then. Upgrade if users report it.
waits = []  # the waits for a file manager to quit: at most one per program, whichever window asked for it


def files_running(programs):
    """Those of `programs` that own their bus name, so a restart has something to restart.
    If the bus cannot say, ask for Files anyway, as before; a fork only when the bus says it runs."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return [fm for fm in programs if bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
            GLib.Variant("(s)", (FILE_MANAGERS[fm],)), GLib.VariantType("(b)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]]
    except GLib.Error:
        return [fm for fm in programs if fm == "nautilus"]


def restart_files(app, toast, programs):
    """Quits each of `programs` and opens it again once it has left the bus (a fixed pause races with it). The app is held
    meanwhile: closing the last window now must not end the program before they are back."""
    for fm in programs:
        if any(watch[2] == fm for watch in waits):  # a restart is under way already
            continue
        try:
            Gio.Subprocess.new([fm, "-q"], Gio.SubprocessFlags.NONE)
        except GLib.Error as e:
            toast(e.message)
            continue
        app.hold()
        watch = (Gio.bus_watch_name(Gio.BusType.SESSION, FILE_MANAGERS[fm], Gio.BusNameWatcherFlags.NONE, None,
                                    functools.partial(files_gone, toast, fm)), app, fm)
        waits.append(watch)
        GLib.timeout_add_seconds(30, stop_waiting, watch)  # a file manager that refuses to quit stays as it is


def stop_waiting(watch):
    """Ends the wait for a file manager, unless it is over already."""
    if watch in waits:
        waits.remove(watch)
        Gio.bus_unwatch_name(watch[0])
        watch[1].release()
    return GLib.SOURCE_REMOVE


def files_gone(toast, fm, connection, name):
    """`fm` has left the bus: open it again. The bus watch passes `connection` and `name`; neither is needed."""
    watch = next((w for w in waits if w[2] == fm), None)
    if not watch:  # we gave up waiting already
        return
    stop_waiting(watch)
    try:
        # the program itself, not the default folder handler: that may be another one, and Caja's starts with --no-desktop
        Gio.Subprocess.new([fm, os.path.expanduser("~")], Gio.SubprocessFlags.NONE)
    except GLib.Error as e:
        toast(e.message)
