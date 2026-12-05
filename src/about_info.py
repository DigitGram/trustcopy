# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DigitGram
"""The pages of the About dialog that every app here fills the same way: Troubleshooting (what a bug report needs),
What's New (the notes of this version) and the translators' names.

This file is the same in TrustCopy, HashTally and NfoGlow."""
import os
import platform
import xml.etree.ElementTree as ET
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

import i18n
from i18n import _

XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def how_installed(module, name):
    """How the program was installed, read from where `module` (a __file__ of it) lives."""
    path = Path(module).resolve()
    if os.path.exists("/.flatpak-info"):
        return "Flatpak"
    if path.is_relative_to("/usr/local"):
        return "/usr/local"
    if path.is_relative_to("/usr"):  # our .deb, or a package someone else built (AUR, rpm)
        return ".deb" if os.path.exists(f"/var/lib/dpkg/info/{name}.list") else "system package"
    if path.is_relative_to((Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser() / name).resolve()):  # resolved too: dotfiles link it
        return "install.sh"
    return "source checkout"


def locale_settings():
    """The variables gettext reads for the language, as far as they are set: LANGUAGE, LC_ALL, LC_MESSAGES, LANG."""
    found = [f"{v}={os.environ[v]}" for v in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(v)]
    return ", ".join(found) or "C"


def system_name():
    """The distribution and its version; in a Flatpak the host's, not the runtime's."""
    for release in ("/run/host/os-release", "/etc/os-release"):
        try:
            for line in Path(release).read_text().splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.partition("=")[2].strip().strip('"')
        except OSError:
            continue
    return platform.system()


def debug_info(name, version, module, extra=()):
    """The text of the Troubleshooting page: versions and surroundings, nothing personal (no paths, no file names).
    English on purpose: it is meant for a bug report."""
    gtk = f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}"
    adw = f"{Adw.get_major_version()}.{Adw.get_minor_version()}.{Adw.get_micro_version()}"
    lines = [f"{name} {version} ({how_installed(module, name.lower())})",
             f"System: {system_name()}",
             f"Desktop: {os.environ.get('XDG_CURRENT_DESKTOP') or 'unknown'} ({os.environ.get('XDG_SESSION_TYPE') or 'unknown'})",
             f"Language: {i18n._current} ({locale_settings()})",
             f"Python {platform.python_version()}, PyGObject {'.'.join(map(str, gi.version_info))}, GTK {gtk}, libadwaita {adw}",
             *extra]
    return "\n".join(lines) + "\n"


def metainfo_notes(path, version):
    """The notes of `version` in the AppStream file `path` (the markup the About dialog takes), or None.
    Translated paragraphs (xml:lang) are left out: the release notes are written in English only."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    description = root.find(f"releases/release[@version='{version}']/description")
    if description is None:
        return None
    for parent in description.iter():
        for child in [c for c in parent if c.get(XML_LANG)]:
            parent.remove(child)
    return "".join(ET.tostring(child, encoding="unicode") for child in description).strip() or None


def fill(dialog, name, version, module, notes=None, extra=()):
    """Gives `dialog` its Troubleshooting page, What's New when there are `notes` for this version, and the translators."""
    dialog.set_debug_info(debug_info(name, version, module, extra))
    dialog.set_debug_info_filename(f"{name.lower()}-debug-info.txt")
    if notes:
        dialog.set_release_notes_version(version)
        dialog.set_release_notes(notes)
    # TRANSLATORS: put your name here, one translator per line, for example "Jane Doe <jane@example.org>"; it shows under Credits
    translators = _("translator-credits")
    if translators != "translator-credits":  # nobody has put a name in for this language yet
        dialog.set_translator_credits(translators)
