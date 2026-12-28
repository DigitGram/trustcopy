# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DigitGram
"""StartWindow: what TrustCopy opens without files. Takes dropped, chosen or copied files, asks where they go, and hands over to a job window."""
import os
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

import core
import desktop
from i18n import _, _n
from ui_common import close_on_ctrl_w, main_menu, pretty, read_files, to_paths

WIDTH = 460


def later(work, done):
    """Runs `work()` in a thread and hands its result to `done` on the main thread: a slow network folder must not hold the window.
    What the file system refuses arrives as None."""
    def run():
        try:
            result = work()
        except OSError:
            result = None
        GLib.idle_add(lambda: done(result) and False, priority=GLib.PRIORITY_DEFAULT)  # a spinner on a slow computer leaves no idle time
    threading.Thread(target=run, daemon=True).start()


def arrow():
    return Gtk.Image(icon_name="go-next-symbolic")


class StartWindow(Adw.ApplicationWindow):
    """Two pages in one: which files, then where to. `start(op, paths, folder)` opens the job window; this one then closes."""

    def __init__(self, app, start):
        super().__init__(application=app, title="TrustCopy", default_width=WIDTH)
        self.start, self.paths, self.copied = start, [], ("copy", [])
        self.room = {}  # device -> how much room the files on it need
        self.targets = {}  # row -> (free bytes, device) of a drive, once known
        self.asked = 0  # counts the file selections: only the last one's answers matter
        self.picked = None  # [the spinner] of the last click on a target, until its folder answers
        self.fits = 0  # how often _resize looks again
        self.settling = {}  # widget -> the timer that makes it clickable again once it stands still
        self.back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text=_("Back"), visible=False)
        self.back.connect("clicked", lambda b: self._show([]))
        header = Adw.HeaderBar()
        header.pack_start(self.back)
        header.pack_end(main_menu())

        self.icon = Gtk.Image(pixel_size=38, css_classes=["dim-label"])
        ring = Gtk.CenterBox(center_widget=self.icon, halign=Gtk.Align.CENTER, css_classes=["k-ring"])
        self.icon.set_hexpand(True)
        self.title = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, justify=Gtk.Justification.CENTER, margin_top=12, css_classes=["title-2"])
        self.detail = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, css_classes=["dim-label"])
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=12)
        for widget in (ring, self.title, self.detail):
            hero.append(widget)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, margin_bottom=24)
        self.sources, self.where = self._build_sources(), self._build_targets()
        for part in (hero, self.sources, self.where):
            column.append(part)
        page = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, vexpand=True,
                                  child=Adw.Clamp(maximum_size=600, margin_start=12, margin_end=12, child=column))
        self.toasts = Adw.ToastOverlay(child=page, css_classes=["k-drop"])
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)
        self._show([])

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", lambda t, files, x, y: self._take(files.get_files()))
        self.toasts.add_controller(drop)
        monitor = Gio.VolumeMonitor.get()
        self.watched = [(monitor, monitor.connect(event, lambda *a: self.paths and self._list_targets())) for event in ("mount-added", "mount-removed")]
        self.watched.append((self.get_clipboard(), self.get_clipboard().connect("changed", self._look_at_clipboard)))
        self.connect("notify::is-active", self._look_at_clipboard)  # Wayland shows the clipboard only to the window in front
        self.connect("close-request", self.closed)
        close_on_ctrl_w(self)

    def closed(self, *a):
        self.asked, self.picked = self.asked + 1, None  # whatever still runs is of no use
        for source, handler in self.watched:
            source.disconnect(handler)

    # --- which files -----------------------------------------------------------
    def _build_sources(self):
        files = Adw.ActionRow(title=_("Choose files"), subtitle=_("Or a whole folder on the right"), activatable=True)
        files.add_prefix(Gtk.Image(icon_name="text-x-generic-symbolic"))
        files.connect("activated", lambda r: self._choose())
        folder = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text=_("Choose folder"), valign=Gtk.Align.CENTER, css_classes=["flat"])
        folder.connect("clicked", lambda b: self._choose(folder=True))  # one dialog cannot offer files and folders
        files.add_suffix(folder)
        files.add_suffix(arrow())
        self.paste = Adw.ActionRow(title=_("Paste from clipboard"), activatable=True, visible=False)
        self.paste.add_prefix(Gtk.Image(icon_name="edit-paste-symbolic"))
        self.paste.add_suffix(arrow())
        self.paste.connect("activated", lambda r: self._show(self.copied[1], move=self.copied[0] == "move"))
        group = Adw.PreferencesGroup()
        group.add(files)
        group.add(self.paste)
        return group

    def _look_at_clipboard(self, *a):
        formats = self.get_clipboard().get_formats()
        if any(formats.contain_mime_type(mime) for mime in core.CLIPBOARD_FILES):
            read_files(self.get_clipboard(), self._offer_paste)
        elif self.is_active():  # in the background it may only be out of sight
            self._offer_paste("copy", [])

    def _offer_paste(self, op, uris):
        """The row is there while the clipboard holds files that can be copied: no web links, nothing from the trash."""
        paths = to_paths(uris, "/")
        self.copied = op, paths if len(paths) == len(uris) else []
        n = len(self.copied[1])
        self.paste.set_subtitle(_n("{n} item", "{n} items", n).format(n=n))
        if self.paste.get_visible() != bool(n):
            self.paste.set_visible(bool(n))
            if not self.paths:  # the row is on the first page
                self._fit()

    def _choose(self, folder=False):
        dialog = Gtk.FileDialog(title=_("Choose folder") if folder else _("Choose files"))
        ask, finish = (dialog.select_folder, dialog.select_folder_finish) if folder else (dialog.open_multiple, dialog.open_multiple_finish)

        def chosen(_dialog, result):
            try:
                found = finish(result)
            except GLib.Error:  # dismissed
                return
            self._take([found] if folder else list(found))
        ask(self, None, chosen)

    def _take(self, files):
        """These Gio.Files are to be copied. Returns False when one has no local path (trash, a phone): nothing is taken then."""
        paths = [f.get_path() for f in files]
        if not paths or not all(paths):
            self.toast(_("Some selected items are not files on this computer. Nothing was started."))
            return False
        self._show(paths)
        return True

    # --- where to --------------------------------------------------------------
    def _build_targets(self):
        self.copy, self.move = Gtk.ToggleButton(label=_("Copy")), Gtk.ToggleButton(label=_("Move"))
        self.move.set_group(self.copy)
        self.move.connect("toggled", self._switched)
        switch = Gtk.Box(css_classes=["linked"], homogeneous=True)
        switch.append(self.copy)
        switch.append(self.move)
        self.drives, self.folders = Adw.PreferencesGroup(title=_("Drives")), Adw.PreferencesGroup()
        self.other = Adw.ActionRow(title=_("Choose another folder…"), activatable=True)
        self.other.add_prefix(Gtk.Image(icon_name="folder-open-symbolic"))
        self.other.add_suffix(arrow())
        self.other.connect("activated", lambda r: self._is_steady() and self._choose_target())
        self.folders.add(self.other)
        self.rows = []  # (group, row) of the drives and the recent folders
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.lists = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.lists.append(self.drives)
        self.lists.append(self.folders)
        box.append(switch)
        box.append(self.lists)
        return box

    def _list_targets(self):
        """The drives and the folders used last. Each shows up once it has answered: one that hangs or cannot be written to stays out."""
        self._wait_for(None)  # its row goes, and the spinner with it
        for group, row in self.rows:
            group.remove(row)
        self.rows, self.targets = [], {}
        self.drives.set_visible(False)
        self.folders.set_title("")
        self.folders.remove(self.other)
        drives = [(mount.get_root().get_path(), mount.get_name(), mount.get_symbolic_icon())
                  for mount in Gio.VolumeMonitor.get().get_mounts() if not mount.is_shadowed() and mount.get_root().get_path()]
        roots = {path for path, _name, _icon in drives}
        for path, name, icon in drives:
            self._add_target(self.drives, path, name, icon)
        for path in desktop.recent_targets():
            if path not in roots:
                row = self._add_target(self.folders, path, desktop.shown(os.path.basename(path) or path), Gio.ThemedIcon.new("folder-symbolic"))
                row.set_subtitle(desktop.shown(pretty(os.path.dirname(path))))
        self.folders.add(self.other)  # last
        self._fit(self.lists)

    def _add_target(self, group, path, name, icon):
        row = Adw.ActionRow(use_markup=False, activatable=True, visible=False, tooltip_text=desktop.shown(pretty(path)))
        row.set_title(name)  # only after use_markup: a name with "&" would warn
        row.add_prefix(Gtk.Image(gicon=icon))
        waiting = Gtk.Spinner(spinning=True, visible=False)
        row.add_suffix(waiting)
        row.add_suffix(arrow())
        device = None
        row.connect("activated", lambda r: self._pick(path, device, waiting))
        group.add(row)
        self.rows.append((group, row))

        def answered(room):
            nonlocal device
            if room is None or (group, row) not in self.rows:  # not usable, or the list is another one by now
                return
            device = room[1]
            row.set_visible(True)
            if group is self.drives:
                group.set_visible(True)
                self.targets[row] = room
                self._show_room()
            else:
                group.set_title(_("Recently used"))
            self._fit(self.lists)
        later(lambda: desktop.target_room(path), answered)
        return row

    def _show_room(self):
        """What each drive has free. Too little is only a hint: files that exist there already may be replaced or skipped."""
        stays = self.move.get_active() or not desktop.load_config()["verify"]  # as the job sees it: a rename, or a copy that may share its blocks
        for row, (free, device) in self.targets.items():
            short = free is not None and free < sum(room for source, room in self.room.items() if not (stays and source == device))
            text = "" if free is None else (_("Not enough space, {size} free") if short else _("{size} free")).format(size=GLib.format_size(free))
            row.set_subtitle(text)
            (row.add_css_class if short else row.remove_css_class)("k-short")

    def _switched(self, _button):
        self._wait_for(None)  # that click was meant for the other choice
        self._show_room()  # a move within a drive needs no room

    def _choose_target(self):
        self._wait_for(None)

        def chosen(dialog, result):
            try:
                folder = dialog.select_folder_finish(result).get_path()
            except GLib.Error:  # dismissed
                return
            if not self.get_application():  # closed meanwhile
                return
            if folder:
                self._go(folder)
            else:
                self.toast(_("The destination is not a folder on this computer."))
        Gtk.FileDialog(title=_("Move to…") if self.move.get_active() else _("Copy to…")).select_folder(self, None, chosen)

    def _is_steady(self):
        """Not for the second click of a double click on the page before, nor for one that was aimed at the row that stood here a moment ago."""
        return self.where.get_can_target() and self.lists.get_can_target()

    def _wait_for(self, spinner):
        """The target clicked last shows that it has not answered yet. With None that click no longer counts. Returns what `picked` is while it does."""
        if self.picked:
            self.picked[0].set_visible(False)
        self.picked = [spinner] if spinner else None  # a new one for every click
        if spinner:
            spinner.set_visible(True)
        return self.picked

    def _pick(self, folder, device, spinner):
        """A click on a target. It may have gone since it was listed: the job would create the folder again, on the wrong drive if it was a mount."""
        if not self._is_steady():
            return
        click = self._wait_for(spinner)

        def looked(room):
            if self.picked is not click:
                return
            self._wait_for(None)
            if room and room[1] == device:
                self._go(folder)
            else:
                self.toast(_("This folder is no longer available."))
                self._list_targets()
        later(lambda: desktop.target_room(folder), looked)

    def _go(self, folder):
        self.start("move" if self.move.get_active() else "copy", self.paths, folder)
        self.close()

    # --- the page --------------------------------------------------------------
    def _show(self, paths, move=False):
        """The first page, or with `paths` the second. Copying is always the choice at first, unless the files were cut."""
        self._wait_for(None)
        self.paths, self.room = paths, {}
        self.asked = asked = self.asked + 1
        self.back.set_visible(bool(paths))
        self.sources.set_visible(not paths)
        self.where.set_visible(bool(paths))
        if not paths:
            self.icon.set_from_icon_name("folder-download-symbolic")
            self._say(_("Drop files here"), _("or choose what to copy"))
            return self._fit()
        self.icon.set_from_icon_name("text-x-generic-symbolic")
        (self.move if move else self.copy).set_active(True)
        self._say(self._name(), _("Scanning…"))
        self._list_targets()
        self._fit(self.where)
        later(lambda: (*core.tally(paths, lambda: asked != self.asked), len(paths) == 1 and os.path.isdir(paths[0])),
              lambda found: asked == self.asked and self._counted(found))

    def _name(self):
        n = len(self.paths)
        return desktop.shown(os.path.basename(self.paths[0]) or self.paths[0]) if n == 1 else _n("{n} item", "{n} items", n).format(n=n)

    def _counted(self, found):
        n, size, self.room, is_folder = found or (0, 0, {}, False)
        height = self._height()
        if is_folder:
            self.icon.set_from_icon_name("folder-symbolic")
        figures = _n("{n} file, {size}", "{n} files, {size}", n).format(n=n, size=GLib.format_size(size))
        if not found:  # gone meanwhile: the job says what is wrong
            self._say(self._name(), _("Where to?"))
        elif len(self.paths) == 1:
            self._say(self._name(), figures)
        else:
            self._say(figures, _("Where to?"))
        self._show_room()
        self._fit(self.where if self._height() != height else None)

    def _say(self, title, detail):
        self.title.set_label(title)
        self.detail.set_label(detail)

    def _height(self):
        """What the page needs at this width."""
        return self.get_content().measure(Gtk.Orientation.VERTICAL, self.get_default_size()[0])[1]

    def _fit(self, moved=None):
        """As tall as the page. The part of it that has just `moved` or appeared takes no clicks for a moment: they were aimed at what stood there."""
        if moved:
            if moved in self.settling:
                GLib.source_remove(self.settling[moved])
            moved.set_can_target(False)
            self.settling[moved] = GLib.timeout_add(max(500, self.get_settings().get_property("gtk-double-click-time") + 100), self._settled, moved)
        if not self.get_mapped():
            self._resize()
            self.fits = 0
            return
        if not self.fits:
            GLib.timeout_add(50, self._resize)  # once for all targets that answer together
        self.fits = 5

    def _settled(self, part):
        del self.settling[part]
        part.set_can_target(True)

    def _resize(self):
        """At most 85 % of the screen. Looks again a few times: X11 may report an earlier size late, and GTK then goes back to it."""
        if self.is_maximized() or not self.get_content():
            self.fits = 0
            return GLib.SOURCE_REMOVE
        surface = self.get_surface()
        monitor = surface and self.get_display().get_monitor_at_surface(surface)
        limit = int(monitor.get_geometry().height * 0.85) if monitor else 900
        self.fits -= 1
        self.set_default_size(self.get_default_size()[0], min(self._height(), limit))
        return self.fits > 0

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, use_markup=False))
