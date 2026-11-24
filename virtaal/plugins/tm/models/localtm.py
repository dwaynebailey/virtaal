#
# Copyright (C) Virtaal contributors.
#
# This file is part of Virtaal. It is distributed under the GPL2 or
# later license. See the LICENSE file for a copy of the license and
# the AUTHORS.md file for copyright and authorship information.

import json
import logging
import os
import socket
import time

from gi.repository import GLib

from virtaal.common import pan_app
from virtaal.common.platform import platform
from virtaal.controllers.baseplugin import PluginUnsupported
from virtaal.support import inlinecodes, shareddb, tmdb

from . import remotetm
from .basetmmodel import BaseTMModel


class TMModel(remotetm.TMModel):
    """This is the translation memory model."""

    __gtype_name__ = 'LocalTMModel'
    display_name = _('Local Translation Memory')
    description = _('Previous translations you have made')
    # l10n: Try to keep this as short as possible.
    shortname = _('Local TM')
    # l10n: The button that opens the window listing what a source holds
    configure_label = _('Manage…')

    PREFETCH_MAX = 2
    BULK_MAX = 0
    default_config = {
        "prefetch": 2,
        "tmserver_bind": "localhost",
        "tmserver_port": "55555",
        "tmdb": os.path.join(pan_app.get_config_dir(), "tm.db"),
    }
    # Its own server picks a free port: nothing to set (#1647).
    settings = ()
    # How long to wait for the server to accept connections.
    SERVER_WAIT = 60
    # Requests wait in _waiting until the server is up; a model made
    # without __init__ has no server to wait for.
    _server_ready = True
    _wait_id = None
    # The plain source (inlinecodes.plain_source) of each query to send.
    _plains = {}
    # The concordance search on its way, and how many were started.
    _concordance_request = None
    _concordance_count = 0

    def sends_text_to(self):
        # Its server runs on this computer.
        return ()

    # INITIALIZERS #
    def __init__(self, internal_name, controller):
        self.internal_name = internal_name
        self.load_config()
        self._check_config()
        self._set_aside_damaged_tmdb(controller)

        port = self._pick_port()
        command = self._build_tmserver_command(port, controller)
        self._launch_tmserver(command, port)
        self._wait_for_server(port)

        # Do not use super() here, as remotetm.TMModel does a bit more than we
        # want in this case.
        BaseTMModel.__init__(self, controller)
        # Whether the local TM leaves each store out, as last heard from it.
        self._excluded = {}
        # Configure… in the sources dialog opens the Local Translation Memory dialog.
        self.configure_func = self.configure
        self._signal_tracker.connect(
            self.controller.main_controller.store_controller, "store-saved", self.push_store
        )

    def _check_config(self):
        """Replace config values the server can't use (#4340)."""
        self.config["tmserver_port"] = pan_app.config_int(
            self.config["tmserver_port"],
            int(self.default_config["tmserver_port"]),
            1,
            65535,
            "tmserver_port",
        )
        # One try here: finding a free port otherwise looks the host up
        # once per port tried, for minutes, and then fails. Resolving
        # isn't enough either: "1.5" is an address, but not this host's.
        host = self.config["tmserver_bind"]
        try:
            if not host.strip():
                raise ValueError("blank")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((host, 0))
        except (OSError, UnicodeError, ValueError, TypeError) as e:
            default = self.default_config["tmserver_bind"]
            logging.warning("Using %s for tmserver_bind: %r can't be used (%s)", default, host, e)
            self.config["tmserver_bind"] = default
        # Relative to the config folder, not wherever Virtaal was started.
        self.config["tmdb"] = os.path.join(
            pan_app.get_config_dir(), os.path.expanduser(self.config["tmdb"])
        )

    def _set_aside_damaged_tmdb(self, controller):
        """Start a new tm.db if it's damaged, keeping the old one (#4710):
        the server can't open it and would give no suggestions."""
        kept = shareddb.set_aside_if_damaged(self.config["tmdb"])
        if kept is not None:
            controller.main_controller.view.show_tm_recovery_notice(kept)

    def _pick_port(self):
        # test if port specified in config is free
        if test_port(self.config["tmserver_bind"], self.config["tmserver_port"]):
            return self.config["tmserver_port"]
        port = find_free_port(self.config["tmserver_bind"], 49152, 65535)
        if port is None:
            message = "No free port for the local TM server on %s" % self.config["tmserver_bind"]
            logging.warning(message)
            raise PluginUnsupported(message)
        return port

    def _build_tmserver_command(self, port, controller):
        # translate-toolkit's own "tmserver" console script was removed
        # upstream between releases 3.18.1 and 3.19.0 - see
        # virtaal/support/tmserver.py, which vendors it.
        from virtaal.support import helperprocess

        command = helperprocess.command("virtaal.support.tmserver")
        command += [
            "-b",
            self.config["tmserver_bind"],
            "-p",
            str(port),
            "-d",
            self.config["tmdb"],
            "--min-similarity=%d" % controller.min_quality,
            "--max-candidates=%d" % controller.max_matches,
        ]
        if not getattr(controller, "abstract_placeables", True):
            command.append("--raw-quality")

        if pan_app.DEBUG:
            command.append("--debug")
        return command

    def _launch_tmserver(self, command, port):
        logging.debug("launching tmserver with command {}".format(" ".join(command)))
        try:
            import subprocess

            from virtaal.support import helperprocess, tmauth, tmclient

            # In the environment: other users can see a command line.
            token = tmauth.new_token()
            env = helperprocess.env()
            env[tmauth.TOKEN_ENV] = token
            self.tmserver = subprocess.Popen(command, env=env)
            url = "http://%s:%d/tmserver" % (self.config["tmserver_bind"], port)

            self.tmclient = tmclient.TMClient(url, token)
        except OSError:
            logging.exception('Failed to start TM server')
            raise

    def _wait_for_server(self, port):
        """Hold back requests until the server just launched answers, so
        one made at start (a file opened with Virtaal) doesn't fail."""
        self._server_ready = False
        self._waiting = []
        deadline = time.monotonic() + self.SERVER_WAIT

        def check():
            try:
                with socket.create_connection((self.config["tmserver_bind"], port), timeout=0.1):
                    pass
            except OSError:
                if self.tmserver.poll() is None and time.monotonic() < deadline:
                    return True
                logging.warning("The local TM server didn't start on port %s", port)
            self._wait_id = None
            self._server_ready = True
            waiting, self._waiting = self._waiting, []
            for send in waiting:
                send()
            return False

        self._wait_id = GLib.timeout_add(100, check)

    def _when_ready(self, send):
        if self._server_ready:
            send()
        else:
            self._waiting.append(send)

    def query(self, tmcontroller, unit):
        self._note_plain(unit)
        super().query(tmcontroller, unit)

    def prefetch(self, unit):
        self._note_plain(unit)
        super().prefetch(unit)

    def lookup(self, unit, on_done):
        self._when_ready(lambda: super(TMModel, self).lookup(unit, on_done))

    def _lookup_params(self, unit):
        params = self._params()
        plain = inlinecodes.plain_source(unit)
        if plain is not None:
            params['plain'] = plain
        return params

    def _note_plain(self, unit):
        """Keep unit's source without its codes' native code for its query."""
        plain = inlinecodes.plain_source(unit)
        if plain is not None:
            self._plains = {**self._plains, unit.source: plain}

    def _send(self, query_str):
        params = self._params()
        plain = self._plains.get(query_str)
        if plain is not None:
            self._plains = {k: v for k, v in self._plains.items() if k != query_str}
            params['plain'] = plain
        return self.tmclient.translate_unit(
            query_str, self.source_lang, self.target_lang, self._handle_matches, params
        )

    def concordance(self, query, on_done, on_error):
        """Search the local TM for query's phrase (TMClient.concordance's
        options, and its text): C{on_done(matches, total, complete)}, or
        C{on_error()}. A new search drops the one before."""
        self.cancel_concordance()
        count = self._concordance_count

        def send():
            if count == self._concordance_count:
                self._send_concordance(query, on_done, on_error)

        self._when_ready(send)

    def _send_concordance(self, query, on_done, on_error):
        request = self.tmclient.concordance(
            query['text'], self.source_lang, self.target_lang, query
        )
        if request is None:
            on_error()
            return
        self._concordance_request = request

        def on_success(reply):
            self._concordance_request = None
            try:
                found = json.loads(reply)
                matches, total, complete = found['matches'], found['total'], found['complete']
            except (ValueError, KeyError, TypeError):
                on_error()
                return
            on_done(matches, total, complete)

        def on_failure():
            self._concordance_request = None
            on_error()

        _on_reply(request, on_success, on_failure, "search")

    def cancel_concordance(self):
        """Drop the concordance search on its way, if any."""
        self._concordance_count += 1
        if self._concordance_request is not None:
            self.tmclient.cancel(self._concordance_request)
            self._concordance_request = None

    def configure(self, parent):
        from ..localtmdialog import LocalTMDialog

        LocalTMDialog(self, parent).show()

    def push_store(self, store_controller):
        """Sync the saved file into the local TM: a changed unit replaces
        its earlier target and a unit no longer translated drops out. The
        server leaves a file excluded from the TM alone."""
        if store_controller.is_stream():
            for path, units in store_controller.store.file_parts():
                self._push_units(file_key(store_controller, path), units)
            return
        self._push_units(store_key(store_controller), store_controller.store.get_units())

    def _push_units(self, key, units):
        if self._excluded.get(key):
            return
        path, member = key
        units = [_unit_dict(unit) for unit in units if unit.istranslated()]
        source_lang, target_lang = self.source_lang, self.target_lang

        def send():
            if self._excluded.get(key):
                return
            self.tmclient.add_store(
                path,
                {'units': units, 'replace': True, 'member': member},
                source_lang,
                target_lang,
            )
            self._forget_cached()

        self._when_ready(send)

    def import_file(self, path, on_done, on_error):
        """Import the translation file at C{path} into the local TM, as a
        store of its own keyed by its real path, without opening it.

        The server reads the file, filing each unit under the file's own
        languages where the format has them, else under the current pair.
        C{on_done(path, added, skipped)} runs with the number of
        translations the TM didn't have yet and of rows it couldn't read,
        C{on_error(path)} if the file can't be read or imported."""
        path = os.path.realpath(path)
        try:
            with open(path, 'rb') as f:
                data = f.read()
        except OSError as e:
            logging.warning("Can't import %s into the local TM: %s", path, e)
            on_error(path)
            return
        # An empty body would make curl read the upload from stdin.
        if not data:
            on_error(path)
            return
        request = self.tmclient.import_file(path, data, self.source_lang, self.target_lang)
        if request is None:
            on_error(path)
            return

        def on_success(reply):
            try:
                counts = json.loads(reply)
            except ValueError:
                counts = None
            if not isinstance(counts, dict):
                on_error(path)
                return
            self._forget_cached()
            added = counts.get('added', 0) + counts.get('replaced', 0)
            on_done(path, added, counts.get('skipped', 0))

        _on_reply(request, on_success, lambda: on_error(path), "import %s" % path)

    def list_stores(self, on_done, on_error):
        """C{on_done(stores)} with every store in the local TM, each with
        its path, kind, whether its file still exists and its unit counts
        per language pair; C{on_error()} if the server doesn't say."""
        request = self.tmclient.list_stores()
        if request is None:
            on_error()
            return

        def on_success(reply):
            try:
                stores = json.loads(reply)
            except ValueError:
                stores = None
            if not isinstance(stores, list):
                on_error()
                return
            on_done(stores)

        _on_reply(request, on_success, on_error, "list its stores")

    def remove_store(self, path, member, source_lang, target_lang, on_done, on_error):
        """Remove what the store at C{path} (C{member} of a bundle) added
        for this language pair, keeping translations another store also
        holds. C{on_done(removed)} with how many it held, C{on_error()} if
        it can't be removed."""
        request = self.tmclient.remove_store(path, source_lang, target_lang, member)
        if request is None:
            on_error()
            return

        def on_success(reply):
            try:
                removed = json.loads(reply)['removed']
            except (ValueError, KeyError, TypeError):
                on_error()
                return
            self._forget_cached()
            on_done(removed)

        _on_reply(request, on_success, on_error, "remove %s" % path)

    def store_status(self, store_controller, on_done, on_error):
        """C{on_done(excluded, units)} for the open file: whether the local
        TM leaves it out, and how many translations it added, in every
        language pair, as excluding it removes them all; C{on_error()} if
        the server doesn't say."""
        self._when_ready(lambda: self._store_status(store_controller, on_done, on_error))

    def _store_status(self, store_controller, on_done, on_error):
        key = store_key(store_controller)
        path, member = key
        request = self.tmclient.store_info(path, self.source_lang, self.target_lang, member)
        if request is None:
            on_error()
            return

        def on_success(reply):
            try:
                stats = json.loads(reply)
                excluded, units = bool(stats['exclude']), int(stats['all_units'])
            except (ValueError, KeyError, TypeError):
                on_error()
                return
            self._excluded[key] = excluded
            on_done(excluded, units)

        def on_client_error(_request, status):
            # A file never saved or imported isn't in the TM yet.
            if status == 404:
                self._excluded[key] = False
                on_done(False, 0)

        request.connect('http-client-error', on_client_error)
        # Asked on its own, not by the user: a failure only matters to them
        # when they change the setting, which says so.
        _on_reply(
            request,
            on_success,
            on_error,
            "look up %s" % path,
            ignore_status=(404,),
            log=logging.debug,
        )

    def set_exclude(self, store_controller, exclude, on_done, on_error):
        """Keep the open file out of the local TM from now on, removing
        what it added, or let its next save add it again. C{on_done()}
        once the TM has it, C{on_error()} if it couldn't be changed."""
        self._when_ready(lambda: self._set_exclude(store_controller, exclude, on_done, on_error))

    def _set_exclude(self, store_controller, exclude, on_done, on_error):
        key = store_key(store_controller)
        path, member = key
        request = self.tmclient.set_exclude(
            path, exclude, self.source_lang, self.target_lang, member
        )
        if request is None:
            on_error()
            return

        def on_success(_reply):
            self._excluded[key] = bool(exclude)
            if exclude:
                self._forget_cached()
            on_done()

        _on_reply(request, on_success, on_error, "change %s" % path)

    def export_tmx(self, source_lang, target_lang, on_done, on_error, path=None, member=''):
        """C{on_done(data)} with the TMX bytes of this language pair's
        entries, only the store at C{path}'s if given; C{on_error()} if
        the server can't give them."""
        request = self.tmclient.export_tmx(source_lang, target_lang, path, member)
        if request is None:
            on_error()
            return
        _on_reply(request, on_done, on_error, "export")

    def _forget_cached(self):
        self.cache = {}
        self._generation += 1

    def destroy(self):
        self._signal_tracker.disconnect_all()
        if self._wait_id is not None:
            GLib.source_remove(self._wait_id)
            self._wait_id = None
        if platform.is_windows:
            import ctypes

            ctypes.windll.kernel32.TerminateProcess(int(self.tmserver._handle), -1)
            logging.debug("killing tmserver with handle %d" % int(self.tmserver._handle))
        else:
            import signal

            os.kill(self.tmserver.pid, signal.SIGTERM)
            logging.debug("killing tmserver with pid %d" % self.tmserver.pid)


def _on_reply(request, on_success, on_error, action, ignore_status=(), log=logging.warning):
    """Call C{on_success(reply)} when C{request} succeeds, else
    C{on_error()}, except for an HTTP status in C{ignore_status}."""

    def on_failure(_request, reason):
        if reason in ignore_status:
            return
        log("The local TM couldn't %s: %s", action, reason)
        on_error()

    request.connect('http-success', lambda _request, reply: on_success(reply))
    for signal in ('http-redirect', 'http-client-error', 'http-server-error', 'http-failed'):
        request.connect(signal, on_failure)


def _unit_dict(unit):
    """What the local TM keeps of unit: its text, every plural form (or
    a TMX unit's mark as one), and its inline codes."""
    unit_dict = {
        **remotetm.unit2dict(unit),
        'key': unit.getid(),
        **tmdb.plural_fields(unit.source, unit.target, unit),
        **tmdb.plural_marker(unit),
    }
    source_markup, target_markup = inlinecodes.unit_markup(unit)
    if source_markup is not None:
        unit_dict['source_markup'] = source_markup
        unit_dict['target_markup'] = target_markup
    return unit_dict


def store_key(store_controller):
    """The open file's store in the local TM: its real path, and for a
    bundle or package the bundle's or package's with the file's name
    inside it."""
    bundle = store_controller.get_bundle_filename()
    if bundle:
        # get_store_filename() gives "bundle.zip:inner.xlf".
        member = store_controller.get_store_filename()[len(bundle) + 1 :]
        return os.path.realpath(bundle), member
    return file_key(store_controller, store_controller.store.get_filename())


def file_key(store_controller, path):
    """The store in the local TM of the file at C{path}: a CAT tool
    package's file is kept under the package and its member name, not
    the working folder it was taken out to, which goes on closing."""
    real = os.path.realpath(path)
    package = getattr(store_controller, 'package', None)
    # A translation bundle not yet saved has no path to key it by.
    if package is not None and package.path:
        if real == os.path.realpath(package.work_dir):
            return os.path.realpath(package.path), ''
        for extracted, (inner, member, _digest) in package.members.items():
            if os.path.realpath(extracted) == real:
                # A TIPP 1.5 file is a member of the package's resources.zip.
                return os.path.realpath(package.path), '/'.join(filter(None, (inner, member)))
    return real, ''


def test_port(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False


def find_free_port(host, min_port, max_port):
    import random

    port_range = list(range(min_port, max_port))
    random.shuffle(port_range)
    for port in port_range:
        if test_port(host, port):
            return port
    return None
