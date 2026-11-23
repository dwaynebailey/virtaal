#
# Copyright (C) Virtaal contributors.
#
# This file is part of Virtaal. It is distributed under the GPL2 or
# later license. See the LICENSE file for a copy of the license and
# the AUTHORS.md file for copyright and authorship information.

import pytest
from gi.repository import Gdk, GLib, Gtk

from virtaal.views.widgets.util import (
    disconnect_accel_path,
    entry_value,
    forall_widgets,
    get_children,
    keep_one_line,
    one_line,
    run_dialog,
    tell,
)


def test_get_children_default_is_empty():
    assert get_children(Gtk.Label(label='leaf')) == []


def test_get_children_container_returns_its_children():
    box = Gtk.Box()
    child = Gtk.Label(label='child')
    box.add(child)

    assert get_children(box) == [child]


def test_forall_widgets_visits_parent_then_children():
    box = Gtk.Box()
    child = Gtk.Label(label='child')
    box.add(child)

    visited = []
    forall_widgets(visited.append, box)

    assert visited == [box, child]


@pytest.mark.parametrize(
    'text, expected',
    [
        ('a\r\nb', 'a b'),
        ('a\rb', 'a b'),
        ('a\nb', 'a b'),
        ('a\tb', 'a b'),
        ('a\n\n\tb', 'a b'),
        ('a\u2028b', 'a b'),
        ('a  b', 'a  b'),
        ('# hash', '# hash'),
    ],
)
def test_one_line(text, expected):
    assert one_line(text) == expected


class _PastingEntry(Gtk.Entry):
    """Pastes 'one\ntwo' as GTK's paste does (insert, place the cursor, then
    one "changed"), without the real clipboard: tests on other xdist
    workers share the display's."""

    def __init__(self):
        super().__init__()
        self._pasting = False
        self.connect(
            'changed', lambda entry: self._pasting and entry.stop_emission_by_name('changed')
        )

    def do_paste_clipboard(self):
        self._pasting = True
        self.set_position(self.insert_text('one\ntwo', self.get_position()))
        self._pasting = False
        self.emit('changed')


def _one_line_entry(entry_class=Gtk.Entry):
    entry = entry_class()
    keep_one_line(entry)
    window = Gtk.Window()
    window.add(entry)
    window.show_all()
    return entry, window


def test_keep_one_line_turns_inserted_line_breaks_into_spaces():
    # #4346, #4396: a newline or CR saved to an ini file doesn't come back as it was.
    entry, window = _one_line_entry()
    try:
        entry.set_text('Ann ')
        entry.insert_text('Vertaler\r\n# Team\tAf', len('Ann '))

        assert entry.get_text() == 'Ann Vertaler # Team Af'
    finally:
        window.destroy()


def test_keep_one_line_applies_to_a_paste():
    entry, window = _one_line_entry(_PastingEntry)
    try:
        entry.set_text('pasted: ')
        entry.set_position(-1)
        entry.emit('paste-clipboard')
        # keep_one_line puts the cursor back from an idle callback.
        while Gtk.events_pending():
            Gtk.main_iteration()

        assert entry.get_text() == 'pasted: one two'
        assert entry.get_position() == len('pasted: one two')
    finally:
        window.destroy()


def test_keep_one_line_leaves_plain_text_alone():
    entry, window = _one_line_entry()
    try:
        entry.insert_text('  Ann ; Vertaler  ', 0)

        assert entry.get_text() == '  Ann ; Vertaler  '
    finally:
        window.destroy()


@pytest.mark.parametrize(
    'text, expected', [('  Ann  ', 'Ann'), ('\u00a0', ''), ('\t \n', ''), ('a\nb', 'a b')]
)
def test_entry_value_is_trimmed_and_on_one_line(text, expected):
    entry = Gtk.Entry()
    entry.set_text(text)

    assert entry_value(entry) == expected


class _FakeDialog:
    def __init__(self, transient_for=None):
        self.calls = []
        self.transient_for = transient_for

    def show(self):
        self.calls.append('show')

    def show_all(self):
        self.calls.append('show_all')

    def present(self):
        self.calls.append('present')

    def get_transient_for(self):
        return self.transient_for

    def run(self):
        self.calls.append('run')
        return Gtk.ResponseType.OK

    def hide(self):
        self.calls.append('hide')


class _FakeParent:
    def __init__(self, dialog):
        self.dialog = dialog

    def present(self):
        self.dialog.calls.append('parent')


def test_run_dialog_shows_presents_runs_then_hides(monkeypatch):
    monkeypatch.setattr(GLib, 'idle_add', lambda func, *args: func(*args))
    dialog = _FakeDialog()
    dialog.transient_for = _FakeParent(dialog)

    assert run_dialog(dialog) == Gtk.ResponseType.OK
    assert dialog.calls == ['show', 'present', 'run', 'hide', 'parent']


def test_run_dialog_can_show_all_and_needs_no_parent():
    dialog = _FakeDialog()

    run_dialog(dialog, show_all=True)

    assert dialog.calls == ['show_all', 'present', 'run', 'hide']


def test_run_dialog_presents_the_parent_from_idle(monkeypatch):
    # The parent only takes the focus back once the dialog is gone.
    queued = []
    monkeypatch.setattr(GLib, 'idle_add', lambda func, *args: queued.append(func))
    dialog = _FakeDialog()
    parent = _FakeParent(dialog)
    dialog.transient_for = parent

    run_dialog(dialog)

    assert dialog.calls[-1] == 'hide'
    assert queued == [parent.present]


def test_tell_shows_the_first_line_as_the_heading(monkeypatch):
    shown = []

    def run(dialog):
        shown.append((dialog.props.text, dialog.props.secondary_text, dialog.props.message_type))
        return Gtk.ResponseType.CLOSE

    monkeypatch.setattr(Gtk.Dialog, 'run', run)

    tell(None, 'Submitted 3 units.\nSubmit again to send the rest.', Gtk.MessageType.WARNING)
    tell(None, 'Nothing to submit.')

    assert shown == [
        ('Submitted 3 units.', 'Submit again to send the rest.', Gtk.MessageType.WARNING),
        ('Nothing to submit.', None, Gtk.MessageType.INFO),
    ]


def test_disconnect_accel_path_leaves_other_shortcuts_alone():
    path = '<Test>/Disconnect/Mine'
    window = Gtk.Window()
    group = Gtk.AccelGroup()
    window.add_accel_group(group)
    Gtk.AccelMap.add_entry(path, Gdk.KEY_k, Gdk.ModifierType.CONTROL_MASK)
    calls = []
    group.connect_by_path(path, lambda *args: calls.append('mine') or True)
    group.connect(
        Gdk.KEY_j, Gdk.ModifierType.CONTROL_MASK, 0, lambda *args: calls.append('other') or True
    )

    disconnect_accel_path(group, path)

    assert not Gtk.accel_groups_activate(window, Gdk.KEY_k, Gdk.ModifierType.CONTROL_MASK)
    assert Gtk.accel_groups_activate(window, Gdk.KEY_j, Gdk.ModifierType.CONTROL_MASK)
    assert calls == ['other']


def test_disconnect_accel_path_ignores_an_unknown_path():
    disconnect_accel_path(Gtk.AccelGroup(), '<Test>/Disconnect/Unknown')
