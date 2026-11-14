#
# Copyright (C) Virtaal contributors.
#
# This file is part of Virtaal. It is distributed under the GPL2 or
# later license. See the LICENSE file for a copy of the license and
# the AUTHORS.md file for copyright and authorship information.


from gi.repository import Gdk, GLib, GObject, Gtk, Pango

from virtaal.support import inlinecodes
from virtaal.support.libi18n.numbers import format_percent
from virtaal.views import markup, placeablesguiinfo, rendering
from virtaal.views.theme import current_theme

# A long suggestion's source and target each show at most SHOWN_HEIGHT
# pixels, so the row fits in the TM window (MAX_HEIGHT) with its percentage
# and the cut-off mark in sight; only their start is laid out at all.
SHOWN_HEIGHT = 120
SHOWN_LINES = 6
SHOWN_CHARS = 1000


def _shown(text):
    """The start of text that fits in a row, and whether it's cut."""
    if not text:
        return text, False
    shown = '\n'.join(text[:SHOWN_CHARS].split('\n', SHOWN_LINES)[:SHOWN_LINES])
    return shown, shown != text


def _above_origin(widget, origin):
    """The origin of what the popup goes above: the source text, not
    just the target, which sits right below it."""
    # selector_textbox already references the target's source.
    source_textbox = getattr(widget, 'selector_textbox', None)
    if source_textbox is None or source_textbox is widget:
        return origin
    above_gdkwin = source_textbox.get_window(Gtk.TextWindowType.WIDGET)
    if above_gdkwin is None:
        return origin
    return above_gdkwin.get_origin()


def _below_y(widget, origin, widget_alloc):
    """The top of a popup below widget and its shown below_widgets."""
    below_y = origin.y + widget_alloc.height + 2
    for below_widget in getattr(widget, 'below_widgets', ()):
        if not below_widget.get_mapped():
            continue
        below_bottom = below_widget.translate_coordinates(
            widget, 0, below_widget.get_allocated_height()
        )
        if below_bottom is not None:
            below_y = max(below_y, origin.y + below_bottom[1] + 2)
    return below_y


def _bounds(widget, gdkwin):
    """The window's own frame, not the monitor - the window doesn't
    necessarily fill it - or else the monitor's workarea."""
    toplevel_window = widget.get_toplevel().get_window()
    if toplevel_window is not None:
        geom = toplevel_window.get_frame_extents()
        if geom is not None:
            return geom
    monitor = Gdk.Display.get_default().get_monitor_at_window(gdkwin)
    if monitor:
        return monitor.get_workarea()
    return None


def _above(geom, widget):
    """geom cut off at the top of widget, when it is shown."""
    if widget is None or not widget.get_mapped():
        return geom
    toplevel = widget.get_toplevel()
    position = widget.translate_coordinates(toplevel, 0, 0)
    window = toplevel.get_window()
    if position is None or window is None:
        return geom
    top = window.get_origin().y + position[1]
    if not geom.y < top < geom.y + geom.height:
        return geom
    bounds = Gdk.Rectangle()
    bounds.x, bounds.y, bounds.width, bounds.height = geom.x, geom.y, geom.width, top - geom.y
    return bounds


def _place_vertically(geom, height, min_height, below_y, above_bottom):
    """The popup's y and height: below by default, flipped above when
    below doesn't fit."""
    room_below = geom.y + geom.height - below_y
    room_above = above_bottom - geom.y
    if height <= room_below:
        return below_y, height
    if height <= room_above:
        return above_bottom - height, height
    if max(room_below, room_above) >= min(height, min_height):
        # Fits neither side: shrink into the roomier one (the
        # matches scroll) rather than clamp it over the unit.
        if room_above > room_below:
            return geom.y, room_above
        return below_y, room_below
    return max(geom.y, min(below_y, geom.y + geom.height - height)), height


class TMWindow(Gtk.Window):
    """Constructs the main TM window and all its children."""

    MAX_HEIGHT = 300
    MIN_HEIGHT = 60

    # INITIALIZERS #
    def __init__(self, view):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.view = view

        # set_has_frame is the method of Gtk.Enter, not found on Gtk.Window
        # self.set_has_frame(True)

        self._build_gui()

    def _build_gui(self):
        self.scrolled_window = Gtk.ScrolledWindow()
        self.scrolled_window.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled_window.set_shadow_type(Gtk.ShadowType.IN)

        self.treeview = self._create_treeview()

        self.scrolled_window.add(self.treeview)
        self.add(self.scrolled_window)

    def _create_treeview(self):
        self.liststore = Gtk.ListStore(GObject.TYPE_PYOBJECT, GObject.TYPE_STRING)
        treeview = Gtk.TreeView(model=self.liststore)
        treeview.set_headers_visible(False)

        self.perc_renderer = Gtk.CellRendererProgress()
        self.match_renderer = TMMatchRenderer(self.view)
        self.tm_source_renderer = TMSourceColRenderer(self.view)

        # l10n: match quality column label
        self.tvc_perc = Gtk.TreeViewColumn(_('%'), self.perc_renderer)
        self.tvc_perc.set_cell_data_func(self.perc_renderer, self._percent_data_func)
        self.tvc_match = Gtk.TreeViewColumn(_('Matches'), self.match_renderer, matchdata=0)
        self.tvc_match.set_sizing(Gtk.TreeViewColumnSizing.AUTOSIZE)
        # Otherwise the last column, TM Source, takes any spare width -
        # and update_geometry() sizes the window from that column, so
        # every update made the window wider.
        self.tvc_match.set_expand(True)
        self.tvc_tm_source = Gtk.TreeViewColumn(
            _('TM Source'), self.tm_source_renderer, matchdata=0
        )
        self.tvc_tm_source.set_sizing(Gtk.TreeViewColumnSizing.AUTOSIZE)

        treeview.append_column(self.tvc_perc)
        treeview.append_column(self.tvc_match)
        treeview.append_column(self.tvc_tm_source)
        treeview.set_tooltip_column(1)

        return treeview

    # METHODS #
    def rows_height(self):
        height = 0
        itr = self.liststore.get_iter_first()
        vert_sep = self.treeview.style_get_property('vertical-separator')
        while itr and self.liststore.iter_is_valid(itr):
            # Measured from the renderer, not get_cell_area(): rows have no
            # area until the window is shown, and it must be placed before.
            self.tvc_match.cell_set_cell_data(self.liststore, itr, False, False)
            height += self.tvc_match.cell_get_size().height + vert_sep
            itr = self.liststore.iter_next(itr)
        # This seems necessary on some themes, but on others (like wimp and the
        # large inverse theme of GNOME, it causes the scrollbar to appear.
        # if height:
        #    height -= vert_sep

        return height

    def update_geometry(self, widget, keep_above=None):
        """Move this window to right below the given widget so that C{widget}'s
        bottom left corner and this window's top left corner line up, and
        above C{keep_above} if it is shown."""
        if not self.get_realized():
            return

        widget_alloc = widget.get_parent().get_allocation()
        gdkwin = widget.get_window(Gtk.TextWindowType.WIDGET)
        if gdkwin is None:
            return
        # An AUTOSIZE column keeps its widest width until re-measured.
        self.tvc_match.queue_resize()
        vscrollbar = self.scrolled_window.get_vscrollbar()
        scrollbar_width = vscrollbar.props.visible and vscrollbar.get_allocation().width + 1 or 0

        origin = gdkwin.get_origin()
        x = origin.x

        if widget.get_direction() == Gtk.TextDirection.LTR:
            x -= self.tvc_perc.get_width()
        else:
            x -= self.tvc_tm_source.get_width() + scrollbar_width

        tm_source_width = self.tvc_tm_source.get_width()
        if tm_source_width > 100:
            # Sometimes this column is still way too wide after a reconfigure.
            # See bug 1809 for more detail.
            tm_source_width = self.tvc_perc.get_width()
        width = widget_alloc.width + self.tvc_perc.get_width() + tm_source_width + scrollbar_width
        shadow_border = self.scrolled_window.get_style_context().get_border(Gtk.StateFlags.NORMAL)
        rows_height = self.rows_height()
        if not rows_height:
            # Sized for no rows (2 pixels), the window was later shown with
            # rows at that size, and its scrollbar had less than no room (#4400).
            return
        height = min(rows_height, self.MAX_HEIGHT) + shadow_border.top + shadow_border.bottom

        below_y = _below_y(widget, origin, widget_alloc)
        above_bottom = _above_origin(widget, origin).y - 2
        y = below_y

        geom = _bounds(widget, gdkwin)
        if geom is not None:
            geom = _above(geom, keep_above)
            x = max(geom.x, min(x, geom.x + geom.width - width))
            y, height = _place_vertically(geom, height, self.MIN_HEIGHT, below_y, above_bottom)

        self.move(x, y)
        self.resize(width, height)
        self.scrolled_window.set_size_request(width, height)
        window = self.get_window()
        window.move_resize(0, 0, width, height)
        window.get_toplevel().move_resize(x, y, width, height)

    # EVENT HANDLERS #
    def _percent_data_func(self, column, cell_renderer, tree_model, iter, user_data):
        match_data = tree_model.get_value(iter, 0)
        if match_data.get('quality', None) is not None:
            quality = int(match_data['quality'])
            cell_renderer.set_property('value', quality)
            cell_renderer.set_property('text', format_percent(quality / 100, decimals=0))
            return
        cell_renderer.set_property('value', 0)
        # l10n: This indicates a suggestion from machine translation. It is displayed instead of the match percentage.
        cell_renderer.set_property('text', _("?"))


class TMSourceColRenderer(Gtk.CellRenderer):
    """
    Renders the TM source for the row.
    """

    __gtype_name__ = "TMSourceColRenderer"
    __gproperties__ = {
        "matchdata": (
            GObject.TYPE_PYOBJECT,
            "The match data.",
            "The match data that this renderer is currently handling",
            GObject.ParamFlags.READWRITE,
        ),
    }

    YPAD = 2

    # INITIALIZERS #
    def __init__(self, view):
        super().__init__()

        self.view = view
        self.matchdata = None

    # INTERFACE METHODS #
    def do_get_size(self, widget, cell_area):
        if 'tmsource' not in self.matchdata:
            return 0, 0, 0, 0

        label = Gtk.Label()
        label.set_markup('<small>%s</small>' % GLib.markup_escape_text(self.matchdata['tmsource']))
        label.get_pango_context().set_base_gravity(Pango.Gravity.AUTO)
        label.set_angle(270)
        size = label.get_layout().get_pixel_size()
        return 0, 0, size.height, size.width + self.YPAD * 2

    def do_get_property(self, pspec):
        return getattr(self, pspec.name)

    def do_set_property(self, pspec, value):
        setattr(self, pspec.name, value)

    def do_render(self, window, widget, _background_area, cell_area, _flags):
        if 'tmsource' not in self.matchdata:
            return
        x_offset = 0
        y_offset = 0

        x = cell_area.x + x_offset
        y = cell_area.y + y_offset + self.YPAD

        label = Gtk.Label()
        label.set_markup('<small>%s</small>' % GLib.markup_escape_text(self.matchdata['tmsource']))
        label.get_pango_context().set_base_dir(Pango.Direction.TTB_LTR)
        if widget.get_direction() == Gtk.TextDirection.RTL:
            label.set_angle(90)
        else:
            label.set_angle(270)
        label.set_xalign(0.5)
        label.set_yalign(0.5)
        layout = label.get_layout()
        size = layout.get_pixel_size()
        Gtk.render_layout(widget.get_style_context(), window, x + size.height, y, layout)


class TMMatchRenderer(Gtk.CellRenderer):
    """
    Renders translation memory matches.

    This class was adapted from C{virtaal.views.widgets.storecellrenderer.StoreCellRenderer}.
    """

    __gtype_name__ = 'TMMatchRenderer'
    __gproperties__ = {
        "matchdata": (
            GObject.TYPE_PYOBJECT,
            "The match data.",
            "The match data that this renderer is currently handling",
            GObject.ParamFlags.READWRITE,
        ),
    }

    BOX_MARGIN = 3
    """The number of pixels between where the source box is drawn and where the
        text layout begins."""
    LINE_SEPARATION = 10
    """The number of pixels between source and target in a single row."""
    ROW_PADDING = 6
    """The number of pixels between rows."""

    # INITIALIZERS #
    def __init__(self, view):
        super().__init__()

        self.view = view
        self.layout = None
        self.matchdata = None

    # INTERFACE METHODS #
    def do_get_size(self, widget, cell_area):
        width = self.view.get_target_width() - self.BOX_MARGIN
        height = self._compute_cell_height(widget, width)
        height = min(height, 600)
        # print 'do_get_size() (w, h):', width, height

        x_offset = 0
        y_offset = self.ROW_PADDING / 2
        return x_offset, y_offset, width, height

    def do_get_property(self, pspec):
        return getattr(self, pspec.name)

    def do_set_property(self, pspec, value):
        setattr(self, pspec.name, value)

    def do_render(self, window, widget, _background_area, cell_area, _flags):
        x_offset = 0
        y_offset = self.BOX_MARGIN
        width = cell_area.width
        # Builds self.source_layout and self.target_layout for this width.
        self._compute_cell_height(widget, width)
        style_context = widget.get_style_context()

        x = cell_area.x + x_offset
        if not self.source_layout:
            # We do less for MT results
            target_y = cell_area.y
            # x + source_dx?
            Gtk.render_layout(style_context, window, x, target_y, self.target_layout)
            return

        source_height = self.source_layout.get_pixel_size()[1]
        source_y = cell_area.y + y_offset
        target_y = cell_area.y + y_offset + source_height + self.LINE_SEPARATION

        source_dx = target_dx = self.BOX_MARGIN

        style_context.save()
        style_context.add_class(Gtk.STYLE_CLASS_TROUGH)
        Gtk.render_background(
            style_context,
            window,
            x,
            source_y - self.BOX_MARGIN,
            width,
            source_height + (self.LINE_SEPARATION / 2),
        )
        Gtk.render_layout(style_context, window, x + source_dx, source_y, self.source_layout)
        Gtk.render_layout(style_context, window, x + target_dx, target_y, self.target_layout)
        style_context.restore()

    # METHODS #
    def _compute_cell_height(self, widget, width):
        srclang = self.view.controller.main_controller.lang_controller.source_lang.code
        tgtlang = self.view.controller.main_controller.lang_controller.target_lang.code

        self.target_layout = self._get_pango_layout(
            widget,
            self.matchdata['target'],
            width - (2 * self.BOX_MARGIN),
            rendering.get_target_font_description(),
            self._existing_target(),
            codes=self._codes('target'),
        )
        self.target_layout.get_context().set_language(rendering.get_language(tgtlang))

        if (
            self.matchdata.get('quality', 0) == 0
            and self.matchdata['source'] == self.matchdata['query_str']
        ):
            # We do less for MT results
            self.source_layout = None
            height = self.target_layout.get_pixel_size()[1]
            return height + self.ROW_PADDING

        else:
            self.source_layout = self._get_pango_layout(
                widget,
                self.matchdata['source'],
                width - (2 * self.BOX_MARGIN),
                rendering.get_source_font_description(),
                self.matchdata['query_str'],
                codes=self._codes('source'),
            )
            self.source_layout.get_context().set_language(rendering.get_language(srclang))

            height = self.source_layout.get_pixel_size()[1] + self.target_layout.get_pixel_size()[1]
            return height + self.LINE_SEPARATION + self.ROW_PADDING

    def _existing_target(self):
        """The unit's existing translation, which a TM match's target is
        shown as a difference from (#1291); '' for none or for MT."""
        existing = getattr(self.view.controller, 'existing_target', None)
        if not self.matchdata.get('quality') or existing is None:
            return ''
        return existing()

    def _codes(self, side):
        """The match's inline codes on side, as the editor shows them."""
        # An adapted target's (see TMController._shown_codes).
        shown = self.matchdata.get(side + '_shown_markup')
        code_markup = shown or self.matchdata.get(side + '_markup')
        if not code_markup:
            return ()
        return placeablesguiinfo.code_marks(
            inlinecodes.code_spans(code_markup, self.matchdata[side])
        )

    def _get_pango_layout(self, widget, text, width, font_description, diff_text="", codes=()):
        '''Gets the Pango layout used in the cell in a TreeView widget.'''
        # We can't use widget.get_pango_context() because we'll end up
        # overwriting the language and font settings if we don't have a
        # new one
        layout = Pango.Layout(widget.create_pango_context())
        layout.set_font_description(font_description)
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        layout.set_width(width * Pango.SCALE)
        layout.set_height(SHOWN_HEIGHT * Pango.SCALE)
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        # Matches hold one plural form only (#1392).
        shown, cut = _shown(text)
        if cut:
            # Only the codes in the part shown.
            codes = [
                (start, min(end, len(shown)), *rest)
                for start, end, *rest in codes
                if start <= len(shown)
            ]
        text_markup = markup.markuptext(shown, diff_text=_shown(diff_text)[0], codes=codes)
        if cut:
            # Dimmed like a pilcrow: it isn't part of the text.
            text_markup += '<span foreground="%s">…</span>' % current_theme['subtle_fg']
        layout.set_markup(text_markup)
        # This makes no sense, but has the desired effect to align things correctly for
        # both LTR and RTL languages:
        if widget.get_direction() == Gtk.TextDirection.RTL:
            layout.set_alignment(Pango.Alignment.RIGHT)
        return layout
