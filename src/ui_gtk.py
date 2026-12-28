# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DigitGram
"""TrustCopy GTK 4 / libadwaita front end: the application and its command line. One window per job (jobs run one at a time), one start and one settings window."""
import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

import core
import desktop
from cli import parser  # the command line is shared with the terminal mode
from i18n import _
from ui_common import APP_ID, CSS, show_folder, to_paths
from ui_dialogs import offer_restart, weekly_update_check
from ui_panel import Panel
from ui_settings import Settings
from ui_start import StartWindow


class App(Adw.Application):
    """Opens one Panel per job and runs them one after the other; also owns the start and the settings window."""

    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.running, self.waiting = None, []  # one job at a time: parallel jobs on one disk only slow each other down
        self.start = self.settings = None
        self.fresh = False  # the right-click entries were created by this start (.deb): its first window offers the restart
        self.awake = 0  # the cookie of the "no sleep" request while a job runs; 0 = none

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.fresh = desktop.first_run_entries()
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        for name, handler in (("preferences", self.show_settings), ("about", self.about)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)
        self.set_accels_for_action("app.preferences", ["<primary>comma"])
        open_folder = Gio.SimpleAction.new("open-folder", GLib.VariantType.new("s"))  # the button of the "job done" notification
        open_folder.connect("activate", lambda action, uri: show_folder(Gio.File.new_for_uri(uri.get_string()), self.get_active_window()))
        self.add_action(open_folder)

    def show_start(self):
        if self.start is None:
            self.start = StartWindow(self, self.begin)
            self.start.connect("close-request", self.start_closed)
        self.start.present()
        self.offer_restart(self.start)

    def start_closed(self, *a):
        self.start = None
        return False

    def begin(self, op, paths, folder):
        """A job from the start window."""
        panel = Panel(self)
        panel.present()
        weekly_update_check(panel)
        panel.begin(op, paths, folder)

    def show_settings(self, *a):
        if self.settings is None:
            self.settings = Settings(self)
            self.settings.connect("close-request", self.settings_closed)
        self.settings.present()
        self.offer_restart(self.settings)

    def offer_restart(self, window):
        """Once, after this start created the right-click entries."""
        if self.fresh:
            self.fresh = False
            if running := desktop.files_running(list(desktop.files_setup())):
                offer_restart(window, running, new=True)

    def settings_closed(self, *a):
        self.settings = None  # a closed window is gone; the next request builds a new one
        return False

    def about(self, *a):
        dialog = Adw.AboutDialog(
            application_name="TrustCopy", application_icon=APP_ID, version=core.__version__, developer_name=core.AUTHOR,
            developers=[core.AUTHOR], copyright=core.COPYRIGHT, license_type=Gtk.License.GPL_3_0, website="https://digitgram.github.io/trustcopy/",
            issue_url="https://github.com/DigitGram/trustcopy/issues", support_url="https://github.com/DigitGram/trustcopy/discussions",
            comments=_("Copy and move with a checksum check, a live speed graph and clear answers when a file already exists or fails. "
                       "Pause, cancel or retry only the files that went wrong."),
        )
        import about_info
        cfg = desktop.load_config()
        bindings = desktop.extension_available()
        if cfg["extension"] and not bindings:
            menu = f"{cfg['menu']} (extension on, but nautilus-python is missing)"
        else:
            menu = f"{'Files extension' if cfg['extension'] else cfg['menu']}, nautilus-python (python3-nautilus) {'installed' if bindings else 'missing'}"
        about_info.fill(dialog, "TrustCopy", core.__version__, __file__, core.RELEASE_NOTES.get(core.__version__), [
            f"Context menu: {menu}, shortcuts {'on' if cfg['shortcuts'] else 'off'}"])
        dialog.present(self.get_active_window())
        import ui_about  # imported late: nothing of it runs unless the About dialog is opened
        import ui_about_art
        ui_about.attach(dialog, ui_about_art.SCENES)

    def do_command_line(self, cmd):
        try:
            args = parser.parse_intermixed_args(cmd.get_arguments()[1:])  # options may sit between the files
        except SystemExit as e:
            return e.code if isinstance(e.code, int) else 2
        if args.op is None:  # started from the app grid
            self.show_start()
            return 0
        if args.op == "settings":
            self.show_settings()
            return 0
        cwd = cmd.get_cwd() or os.getcwd()
        dest = next(iter(to_paths([args.to], cwd)), None) if args.to else None
        panel = Panel(self)
        panel.present()
        weekly_update_check(panel)
        if args.to and dest is None:  # trash, recent, a place without a local path: never fall back to the current folder
            panel.fail(_("The destination is not a folder on this computer."))
        elif args.op == "paste":
            panel.paste(dest or cwd)
        elif (paths := panel.local_paths(args.files, cwd)) is not None:
            panel.begin(args.op, paths, dest)
        return 0

    def enqueue(self, panel):
        if self.running:
            self.waiting.append(panel)
            self.refresh_waiting()
        else:
            self.running = panel
            self.stay_awake(True)
            panel.run()

    def next_job(self):
        self.running = self.waiting.pop(0) if self.waiting else None
        self.stay_awake(bool(self.running))  # kept across queued jobs, released after the last one
        if self.running:
            self.running.run()
        self.refresh_waiting()

    def refresh_waiting(self):
        """Tells each waiting window its place: the running job is the first."""
        for place, panel in enumerate(self.waiting, 2):
            panel.show_waiting(place, len(self.waiting) + 1)

    def stay_awake(self, on):
        """No automatic suspend while jobs run (the screen may still turn off). Nothing to undo when the session offers no inhibit."""
        if on and not self.awake:
            self.awake = self.inhibit(None, Gtk.ApplicationInhibitFlags.SUSPEND, "Copying files")
        elif not on and self.awake:
            self.uninhibit(self.awake)
            self.awake = 0

    def forget(self, panel):
        if panel in self.waiting:
            self.waiting.remove(panel)
            self.refresh_waiting()
