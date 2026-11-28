"""Calendar views: week/day time grid, month grid, agenda list. Custom-drawn with cairo + Pango."""
import datetime as dt
import math

import gi
gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import GLib, Gtk, Gdk, Adw, Pango, PangoCairo  # noqa: E402

from rp_util import fmt_clock, fmt_hour, parse_rgba, day_start, H24  # noqa: E402

HOUR_H = 48          # default zoom (px per hour)
GUTTER = 58
PAD = 10
SNAP = 15            # minutes
ALLDAY_ROW = 22
HEAD_H = 54
MIN_EV_H = 20


class _Zoom:
    """Shared time-axis zoom of the Day and Week grids (px per hour)."""
    DEFAULT = float(HOUR_H)
    MAX = 336.0          # 5-minute slot = 28 px

    def __init__(self):
        from rp_util import load_state
        try:
            self.hh = float(load_state().get('hour_h', self.DEFAULT))
        except (TypeError, ValueError):
            self.hh = self.DEFAULT
        self.hh = max(12.0, min(self.MAX, self.hh))
        self.grids = []
        self._save = 0

    def min_for(self, page):
        return max(8.0, (page - 2 * PAD) / 24) if page > 2 * PAD + 24 else 12.0

    def clamp(self, hh, page):
        return max(self.min_for(page), min(self.MAX, hh))

    def set(self, hh):
        self.hh = hh
        for g in self.grids:
            g.set_content_height(int(round(24 * hh + 2 * PAD)))
            g.queue_draw()
        if self._save:
            GLib.source_remove(self._save)
        self._save = GLib.timeout_add(700, self._persist)

    def _persist(self):
        from rp_util import save_state
        self._save = 0
        save_state({'hour_h': round(self.hh, 2)})
        return False

    def line_step(self):
        h = self.hh
        return 5 if h >= 144 else 15 if h >= 72 else 30 if h >= 36 else 60

    def label_step(self):
        h = self.hh
        return 5 if h >= 312 else 15 if h >= 104 else 30 if h >= 52 else 60

    def snap(self):
        h = self.hh
        return 5 if h >= 144 else 15 if h >= 36 else 30


ZOOM = _Zoom()


# --------------------------------------------------------------------------- drawing helpers

def theme():
    sm = Adw.StyleManager.get_default()
    dark = sm.get_dark()
    try:
        a = sm.get_accent_color_rgba()
        accent = (a.red, a.green, a.blue)
    except Exception:
        accent = (0.21, 0.52, 0.89)
    return dark, accent


RED = (0.88, 0.11, 0.14)


def mix(a, b, t):
    return tuple(a[i] * (1 - t) + b[i] * t for i in range(3))


def lum(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def ev_colors(color, dark, selected=False, past=False):
    """Google-style solid blocks: (fill rgba, text rgb, secondary text rgb, border rgb)."""
    rgb = parse_rgba(color)
    if dark:
        rgb = mix(rgb, (0.12, 0.12, 0.13), 0.12)
    light_bg = lum(rgb) > 0.6
    text = (0.10, 0.11, 0.13) if light_bg else (1, 1, 1)
    sub = mix(text, rgb, 0.22)
    if past:
        bg = (0.14, 0.14, 0.15) if dark else (1, 1, 1)
        rgb = mix(rgb, bg, 0.4)
        text = mix(text, rgb, 0.2)
        sub = mix(sub, rgb, 0.25)
    border = mix(rgb, (0, 0, 0), 0.35) if not dark else mix(rgb, (1, 1, 1), 0.5)
    return rgb + (1.0,), text, sub, border


def rrect(cr, x, y, w, h, r):
    r = max(0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class Text:
    """Small Pango helper bound to a widget's font."""

    def __init__(self, widget):
        self.w = widget
        self.base = widget.get_pango_context().get_font_description()
        self.base_size = (self.base.get_size() / Pango.SCALE) if self.base and self.base.get_size() else 11

    def layout(self, text, scale=1.0, bold=False, width=None, lines=1, align=None, weight=None):
        lay = self.w.create_pango_layout(text)
        fd = self.base.copy() if self.base else Pango.FontDescription.from_string('Sans 11')
        fd.set_size(int(self.base_size * scale * Pango.SCALE))
        if weight is not None:
            fd.set_weight(weight)
        elif bold:
            fd.set_weight(Pango.Weight.BOLD)
        lay.set_font_description(fd)
        if width is not None:
            lay.set_width(max(1, int(width * Pango.SCALE)))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
            if lines > 1:
                lay.set_wrap(Pango.WrapMode.WORD_CHAR)
                lay.set_height(-lines)
        if align is not None:
            lay.set_alignment(align)
        return lay

    @staticmethod
    def size(lay):
        _ink, log = lay.get_pixel_extents()
        return log.width, log.height

    @staticmethod
    def show(cr, lay, x, y, rgb, alpha=1.0):
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], alpha)
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, lay)


def fg_of(widget):
    c = widget.get_color()
    return (c.red, c.green, c.blue)


def time_label(ev, short=False):
    if ev.all_day:
        return 'All day'
    if short:
        return fmt_clock(ev.start)
    return f'{fmt_clock(ev.start)} – {fmt_clock(ev.end)}'


# --------------------------------------------------------------------------- week / day

def layout_columns(items):
    """items: list of (start_min, end_min, obj) -> list of (obj, col, ncols, start_min, end_min)."""
    items = sorted(items, key=lambda t: (t[0], -(t[1] - t[0])))
    out, cluster, cluster_end, cols = [], [], -1, []

    def flush():
        n = len(cols)
        for it in cluster:
            span = 1
            for c2 in range(it[3] + 1, n):
                if any(o[3] == c2 and o[0] < it[1] and o[1] > it[0] for o in cluster):
                    break
                span += 1
            out.append((it[2], it[3], n, it[0], it[1], span))

    for s, e, obj in items:
        e = max(e, s + 20)
        if cluster and s >= cluster_end:
            flush()
            cluster, cols, cluster_end = [], [], -1
        for ci, last in enumerate(cols):
            if last <= s:
                cols[ci] = e
                cluster.append((s, e, obj, ci))
                break
        else:
            cols.append(e)
            cluster.append((s, e, obj, len(cols) - 1))
        cluster_end = max(cluster_end, e)
    if cluster:
        flush()
    return out


class TimeGrid(Gtk.DrawingArea):
    def __init__(self, view):
        super().__init__(hexpand=True, css_classes=['time-grid'])
        self.view = view
        self.days = []
        self.events = []
        self.rects = []
        self.selected_key = None
        self.ghost = None          # (day_index, start_min, end_min)
        self.drag = None
        self.set_content_height(int(round(24 * ZOOM.hh + 2 * PAD)))
        ZOOM.grids.append(self)
        self.set_draw_func(self._draw)
        self.text = None
        self.pointer_y = None
        zoom = Gtk.GestureZoom()
        zoom.connect('begin', self._zoom_begin)
        zoom.connect('scale-changed', self._zoom_scale)
        self.add_controller(zoom)

        click = Gtk.GestureClick(button=1)
        click.connect('pressed', self._on_pressed)
        click.connect('released', self._on_released)
        self.add_controller(click)
        drag = Gtk.GestureDrag(button=1)
        drag.connect('drag-begin', self._drag_begin)
        drag.connect('drag-update', self._drag_update)
        drag.connect('drag-end', self._drag_end)
        self.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', self._on_motion)
        self.add_controller(motion)

    # geometry
    def col_w(self):
        return (self.get_width() - GUTTER) / max(1, len(self.days))

    def y_of(self, minutes):
        return PAD + minutes / 60 * ZOOM.hh

    def min_of(self, y):
        return max(0, min(24 * 60, (y - PAD) / ZOOM.hh * 60))

    # pinch zoom (touchpad pinch arrives as a zoom gesture)
    def _zoom_begin(self, g, _seq):
        self._zoom_base = ZOOM.hh
        ok, _x, y = g.get_bounding_box_center()
        y = y if ok else self.pointer_y
        adj = self.view.scroller.get_vadjustment()
        # remember the anchor relative to the viewport: the content moves under the fingers while zooming
        self._zoom_anchor_vy = (y - adj.get_value()) if y is not None else None

    def _zoom_scale(self, g, scale):
        adj = self.view.scroller.get_vadjustment()
        vy = self._zoom_anchor_vy
        self.view.zoom_to(self._zoom_base * scale, None if vy is None else adj.get_value() + vy)

    def day_of(self, x):
        i = int((x - GUTTER) // self.col_w()) if x >= GUTTER else -1
        return i if 0 <= i < len(self.days) else None

    def set_data(self, days, events):
        self.days = days
        self.events = [e for e in events if not e.all_day and (e.end - e.start) < dt.timedelta(hours=24)]
        self.queue_draw()

    # segments of an event per day column
    def _segments(self):
        per_day = {i: [] for i in range(len(self.days))}
        for ev in self.events:
            for i, d in enumerate(self.days):
                a = day_start(d)
                b = a + dt.timedelta(days=1)
                s, e = max(ev.start, a), min(ev.effective_end if ev.end <= ev.start else ev.end, b)
                if ev.start < b and (ev.end > a if ev.end > ev.start else ev.start >= a):
                    sm = (s - a).total_seconds() / 60
                    em = (e - a).total_seconds() / 60
                    if ev.end <= ev.start:
                        em = sm + 30
                    per_day[i].append((sm, em, ev))
        return per_day

    def _draw(self, _a, cr, W, H):
        dark, accent = theme()
        fg = fg_of(self)
        self.text = self.text or Text(self)
        T = self.text
        n = max(1, len(self.days))
        cw = (W - GUTTER) / n
        today = dt.date.today()
        # today column tint
        for i, d in enumerate(self.days):
            if d == today and n > 1:
                cr.set_source_rgba(*accent, 0.035 if not dark else 0.045)
                cr.rectangle(GUTTER + i * cw, 0, cw, H)
                cr.fill()
            elif d.weekday() >= 5 and n > 1:
                cr.set_source_rgba(*fg, 0.018)
                cr.rectangle(GUTTER + i * cw, 0, cw, H)
                cr.fill()
        # adaptive time grid: hour lines always, then 30/15/5-minute lines and labels as room allows
        now = dt.datetime.now()
        show_now = today in self.days
        now_y = self.y_of(now.hour * 60 + now.minute)
        adj = self.view.scroller.get_vadjustment()
        vis0, vis1 = (adj.get_value() - 30, adj.get_value() + adj.get_page_size() + 30) \
            if adj.get_page_size() > 0 else (0, H)
        self._vis = (vis0, vis1)
        lstep, tstep = ZOOM.line_step(), ZOOM.label_step()
        m0 = max(0, int(self.min_of(vis0) // lstep) * lstep)
        m1 = min(24 * 60, int(self.min_of(vis1)) + lstep)
        cr.set_line_width(1)
        for m in range(m0, m1 + 1, lstep):
            y = round(self.y_of(m)) + 0.5
            major = m % 60 == 0
            a_ = (0.09 if dark else 0.08) if major else (0.05 if m % 30 == 0 else 0.03)
            cr.set_source_rgba(*fg, a_)
            cr.move_to(GUTTER - (6 if major else 0), y)
            cr.line_to(W, y)
            cr.stroke()
            if 0 < m < 24 * 60 and m % tstep == 0 and not (show_now and abs(y - now_y) < 17):
                if major:
                    lay = T.layout(fmt_hour(m // 60), 0.72)
                    alpha = 0.5
                else:
                    lay = T.layout(f'{m // 60:02d}:{m % 60:02d}', 0.62)
                    alpha = 0.32
                tw, th = T.size(lay)
                T.show(cr, lay, GUTTER - 10 - tw, y - th / 2, fg, alpha)
        # vertical separators
        cr.set_source_rgba(*fg, 0.08)
        for i in range(n + 1):
            x = round(GUTTER + i * cw) + 0.5
            cr.move_to(x, 0)
            cr.line_to(x, H)
        cr.stroke()

        # events
        self.rects = []
        drag_ev = self.drag['ev'] if self.drag and self.drag.get('active') and self.drag['mode'] != 'create' else None
        for i, segs in self._segments().items():
            for ev, col, ncols, sm, em, span in layout_columns(segs):
                x0 = GUTTER + i * cw + 2 + col * (cw - 6) / ncols
                w = (cw - 6) * span / ncols - (2 if col + span < ncols else 0)
                y0 = self.y_of(sm) + 1
                h = max(MIN_EV_H, self.y_of(em) - self.y_of(sm) - 2)
                self.rects.append((x0, y0, w, h, ev))
                if y0 > self._vis[1] or y0 + h < self._vis[0]:
                    continue
                faded = ev is drag_ev
                self._draw_event(cr, T, ev, x0, y0, w, h, dark, faded=faded,
                                 selected=ev.key == self.selected_key and not faded)
        # drag preview
        if drag_ev is not None and 'preview' in self.drag:
            di, sm, em = self.drag['preview']
            x0 = GUTTER + di * cw + 2
            y0 = self.y_of(sm) + 1
            h = max(MIN_EV_H, self.y_of(em) - self.y_of(sm) - 2)
            cr.save()
            cr.set_source_rgba(0, 0, 0, 0.18)
            rrect(cr, x0 + 1, y0 + 3, cw - 6, h, 6)
            cr.fill()
            cr.restore()
            self._draw_event(cr, T, drag_ev, x0, y0, cw - 6, h, dark, selected=True,
                             override=(self.days[di], sm, em))
        if self.ghost:
            di, sm, em = self.ghost
            x0 = GUTTER + di * cw + 2
            y0 = self.y_of(sm) + 1
            h = max(MIN_EV_H, self.y_of(em) - self.y_of(sm) - 2)
            cr.set_source_rgba(*accent, 0.85)
            rrect(cr, x0, y0, cw - 6, h, 6)
            cr.fill()
            a = day_start(self.days[di])
            s = a + dt.timedelta(minutes=sm)
            e = a + dt.timedelta(minutes=em)
            lay = T.layout('New Event', 0.8, bold=True, width=cw - 16)
            T.show(cr, lay, x0 + 8, y0 + 3, (1, 1, 1))
            if h > 34:
                lay = T.layout(f'{fmt_clock(s)} – {fmt_clock(e)}', 0.74, width=cw - 16)
                T.show(cr, lay, x0 + 8, y0 + 20, (1, 1, 1), 0.9)

        # now line
        if show_now:
            i = self.days.index(today)
            cr.set_source_rgb(*RED)
            if n > 1:
                cr.set_source_rgba(*RED, 0.35)
                cr.set_line_width(1)
                cr.move_to(GUTTER, now_y)
                cr.line_to(W, now_y)
                cr.stroke()
                cr.set_source_rgb(*RED)
            cr.set_line_width(2)
            cr.move_to(GUTTER + i * cw, now_y)
            cr.line_to(GUTTER + (i + 1) * cw, now_y)
            cr.stroke()
            cr.arc(GUTTER + i * cw, now_y, 4.5, 0, 2 * math.pi)
            cr.fill()
            lay = T.layout(fmt_clock(now), 0.72, bold=True)
            tw, th = T.size(lay)
            T.show(cr, lay, GUTTER - 10 - tw, now_y - th / 2, RED)

    def _draw_event(self, cr, T, ev, x, y, w, h, dark, selected=False, faded=False, override=None):
        past = ev.effective_end <= dt.datetime.now() and not override
        fill, text, sub, border = ev_colors(ev.color, dark, selected, past)
        cr.save()
        if faded:
            cr.push_group()
        # thin outline in the view colour separates overlapping blocks
        bg = (0.14, 0.14, 0.15) if dark else (1, 1, 1)
        cr.set_source_rgb(*bg)
        rrect(cr, x - 1, y - 1, w + 2, h + 2, 6)
        cr.fill()
        cr.set_source_rgba(*fill)
        rrect(cr, x, y, w, h, 5)
        cr.fill()
        if selected:
            cr.set_source_rgb(*border)
            cr.set_line_width(1.5)
            rrect(cr, x + 0.75, y + 0.75, w - 1.5, h - 1.5, 4.5)
            cr.stroke()
        if override:
            d, sm, em = override
            a = day_start(d)
            s, e = a + dt.timedelta(minutes=sm), a + dt.timedelta(minutes=em)
            tl = f'{fmt_clock(s)} \u2013 {fmt_clock(e)}'
            ts = fmt_clock(s)
        else:
            tl = f'{fmt_clock(ev.start)} \u2013 {fmt_clock(ev.end)}'
            ts = fmt_clock(ev.start)
        tw = w - 10
        cr.rectangle(x, y, w, h)
        cr.clip()
        if h >= 36:
            lines = max(1, int((h - 20) // 15))
            lay = T.layout(ev.summary, 0.8, bold=True, width=tw, lines=min(lines, 4))
            T.show(cr, lay, x + 6, y + 3, text)
            _lw, lh = T.size(lay)
            if y + 3 + lh + 13 <= y + h:
                extra = f', {ev.location}' if ev.location and not ev.meeting_url and h > 62 else ''
                lay2 = T.layout(tl + extra, 0.72, width=tw, lines=2 if h > 62 else 1)
                T.show(cr, lay2, x + 6, y + 3 + lh, sub)
        else:
            lay = T.layout(f'{ev.summary}, {ts}', 0.74, bold=True, width=tw)
            _lw, lh = T.size(lay)
            T.show(cr, lay, x + 6, y + (h - lh) / 2, text)
        cr.restore()
        if faded:
            cr.pop_group_to_source()
            cr.paint_with_alpha(0.35)
            cr.restore()

    # hit testing
    def hit(self, x, y):
        for (rx, ry, rw, rh, ev) in reversed(self.rects):
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return ev, (rx, ry, rw, rh)
        return None, None

    def _snap(self, minutes):
        st = ZOOM.snap()
        return int(round(minutes / st) * st)

    def _on_motion(self, _c, x, y):
        self.pointer_y = y
        ev, r = self.hit(x, y)
        if ev and ev.writable and r and y > r[1] + r[3] - 6:
            self.set_cursor_from_name('ns-resize')
        elif ev:
            self.set_cursor_from_name('pointer')
        else:
            self.set_cursor_from_name(None)

    def _on_pressed(self, gesture, n, x, y):
        self.grab_focus()
        if n == 2:
            ev, _r = self.hit(x, y)
            if ev:
                self.view.owner.edit_event(ev)
            else:
                di = self.day_of(x)
                if di is not None:
                    sm = self._snap(self.min_of(y) - 30) if self.min_of(y) >= 30 else 0
                    sm = int(self.min_of(y) // 30 * 30)
                    a = day_start(self.days[di])
                    self.ghost = (di, sm, min(sm + 60, 24 * 60))
                    self.queue_draw()
                    self.view.owner.quick_create(a + dt.timedelta(minutes=sm),
                                                 a + dt.timedelta(minutes=min(sm + 60, 24 * 60)), False,
                                                 self, self._ghost_rect())

    def _on_released(self, gesture, n, x, y):
        if n != 1 or (self.drag and self.drag.get('active')):
            return
        ev, r = self.hit(x, y)
        if ev:
            self.selected_key = ev.key
            self.queue_draw()
            self.view.owner.show_event_popover(ev, self, r)
        else:
            self.selected_key = None
            self.queue_draw()

    def _ghost_rect(self):
        di, sm, em = self.ghost
        cw = self.col_w()
        return (GUTTER + di * cw + 2, self.y_of(sm), cw - 6, self.y_of(em) - self.y_of(sm))

    def _drag_begin(self, g, x, y):
        ev, r = self.hit(x, y)
        di = self.day_of(x)
        if ev is not None:
            if not ev.writable or ev.kind != 'event':
                self.drag = None
                return
            mode = 'resize' if y > r[1] + r[3] - 6 else 'move'
            self.drag = dict(mode=mode, ev=ev, x=x, y=y, active=False,
                             di=self.days.index(ev.start.date()) if ev.start.date() in self.days else di)
        elif di is not None and self.view.owner.can_create():
            self.drag = dict(mode='create', x=x, y=y, di=di, active=False, m0=self.min_of(y))
        else:
            self.drag = None

    def _drag_update(self, g, dx, dy):
        d = self.drag
        if not d:
            return
        if not d['active']:
            if math.hypot(dx, dy) < 6:
                return
            d['active'] = True
            g.set_state(Gtk.EventSequenceState.CLAIMED)
        x, y = d['x'] + dx, d['y'] + dy
        if d['mode'] == 'create':
            st = ZOOM.snap()
            half = st / 2 - 0.1
            m0, m1 = self._snap(d['m0'] - half), self._snap(self.min_of(y) + half)
            if m1 < m0:
                m0, m1 = self._snap(self.min_of(y) - half), self._snap(d['m0'] + half)
            m1 = max(m1, m0 + st)
            self.ghost = (d['di'], max(0, m0), min(24 * 60, m1))
        else:
            ev = d['ev']
            a = day_start(ev.start)
            sm = (ev.start - a).total_seconds() / 60
            SNAP = ZOOM.snap()
            em = sm + max(SNAP, (ev.end - ev.start).total_seconds() / 60)
            delta = self._snap(dy / ZOOM.hh * 60)
            if d['mode'] == 'move':
                di = self.day_of(x)
                di = d['di'] if di is None else di
                ns = max(0, min(24 * 60 - SNAP, sm + delta))
                d['preview'] = (di, ns, ns + (em - sm))
            else:
                ne = max(sm + SNAP, min(24 * 60, em + delta))
                d['preview'] = (d['di'], sm, ne)
        self.queue_draw()

    def _drag_end(self, g, dx, dy):
        d = self.drag
        self.drag = None
        if not d or not d['active']:
            return
        if d['mode'] == 'create':
            di, sm, em = self.ghost
            a = day_start(self.days[di])
            self.queue_draw()
            self.view.owner.quick_create(a + dt.timedelta(minutes=sm), a + dt.timedelta(minutes=em), False, self,
                                         self._ghost_rect())
            return
        if 'preview' not in d:
            self.queue_draw()
            return
        di, sm, em = d['preview']
        ev = d['ev']
        a = day_start(self.days[di])
        ns, ne = a + dt.timedelta(minutes=sm), a + dt.timedelta(minutes=em)
        self.queue_draw()
        if ns != ev.start or ne != ev.end:
            self.view.owner.move_event(ev, ns, ne)

    def clear_ghost(self):
        if self.ghost:
            self.ghost = None
            self.queue_draw()


class WeekHeader(Gtk.DrawingArea):
    """Day names + all-day strip, aligned with TimeGrid columns."""

    def __init__(self, view):
        super().__init__(hexpand=True, css_classes=['week-header'])
        self.view = view
        self.days = []
        self.events = []
        self.rows = []
        self.rects = []
        self.selected_key = None
        self.set_draw_func(self._draw)
        self.text = None
        click = Gtk.GestureClick(button=1)
        click.connect('pressed', self._on_pressed)
        click.connect('released', self._on_released)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', lambda c, x, y: self.set_cursor_from_name('pointer' if self._hit(x, y)[0] or
                                                                            y < HEAD_H else None))
        self.add_controller(motion)

    def set_data(self, days, events):
        self.days = days
        self.events = [e for e in events if e.all_day or (e.end - e.start) >= dt.timedelta(hours=24)]
        # assign rows
        spans = []
        for ev in sorted(self.events, key=lambda e: (e.start, -(e.end - e.start))):
            c0 = c1 = None
            for i, d in enumerate(days):
                a = day_start(d)
                if ev.start < a + dt.timedelta(days=1) and ev.effective_end > a:
                    c0 = i if c0 is None else c0
                    c1 = i
            if c0 is None:
                continue
            row = 0
            while any(r == row and not (c1 < s0 or c0 > s1) for (_e, s0, s1, r) in spans):
                row += 1
            spans.append((ev, c0, c1, row))
        self.rows = spans
        nrows = max([r for (_e, _a, _b, r) in spans], default=-1) + 1
        self.set_content_height(HEAD_H + max(1, nrows) * ALLDAY_ROW + 8)
        self.queue_draw()

    def _draw(self, _a, cr, W, H):
        dark, accent = theme()
        fg = fg_of(self)
        self.text = self.text or Text(self)
        T = self.text
        n = max(1, len(self.days))
        cw = (W - GUTTER) / n
        today = dt.date.today()
        for i, d in enumerate(self.days):
            cx = GUTTER + i * cw + cw / 2
            is_today = d == today
            if n == 1:
                cx = GUTTER + 34
            wd = T.layout(d.strftime('%a').upper(), 0.68, bold=True)
            tw, th = T.size(wd)
            T.show(cr, wd, cx - tw / 2, 6, accent if is_today else fg, 1 if is_today else 0.55)
            num = T.layout(str(d.day), 1.45, weight=Pango.Weight.SEMIBOLD if not is_today else Pango.Weight.BOLD)
            nw, nh = T.size(num)
            if is_today:
                cr.set_source_rgb(*accent)
                cr.arc(cx, 6 + th + 2 + nh / 2, max(nw, nh) / 2 + 3, 0, 2 * math.pi)
                cr.fill()
                T.show(cr, num, cx - nw / 2, 6 + th + 2, (1, 1, 1))
            else:
                T.show(cr, num, cx - nw / 2, 6 + th + 2, fg, 0.92 if d >= today else 0.5)
        # all-day label
        lay = T.layout('all-day', 0.68)
        tw, th = T.size(lay)
        T.show(cr, lay, GUTTER - 10 - tw, HEAD_H + 3, fg, 0.5)
        # separators
        cr.set_line_width(1)
        cr.set_source_rgba(*fg, 0.08)
        for i in range(n + 1):
            x = round(GUTTER + i * cw) + 0.5
            cr.move_to(x, HEAD_H - 2)
            cr.line_to(x, H)
        cr.stroke()
        self.rects = []
        for ev, c0, c1, row in self.rows:
            x = GUTTER + c0 * cw + 2
            w = (c1 - c0 + 1) * cw - 5
            y = HEAD_H + row * ALLDAY_ROW + 1
            h = ALLDAY_ROW - 3
            sel = ev.key == self.selected_key
            fill, text, _sub, border = ev_colors(ev.color, dark, sel, ev.effective_end <= dt.datetime.now())
            cr.set_source_rgba(*fill)
            rrect(cr, x, y, w, h, 4)
            cr.fill()
            if sel:
                cr.set_source_rgb(*border)
                cr.set_line_width(1.5)
                rrect(cr, x + 0.75, y + 0.75, w - 1.5, h - 1.5, 3.5)
                cr.stroke()
            lay = T.layout(ev.summary, 0.76, bold=True, width=w - 12)
            lw, lh = T.size(lay)
            T.show(cr, lay, x + 7, y + (h - lh) / 2, text)
            self.rects.append((x, y, w, h, ev))

    def _hit(self, x, y):
        for (rx, ry, rw, rh, ev) in self.rects:
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return ev, (rx, ry, rw, rh)
        return None, None

    def _day_at(self, x):
        n = max(1, len(self.days))
        cw = (self.get_width() - GUTTER) / n
        i = int((x - GUTTER) // cw) if x >= GUTTER else -1
        return self.days[i] if 0 <= i < n else None

    def _on_pressed(self, g, n, x, y):
        if n == 2 and y >= HEAD_H and not self._hit(x, y)[0]:
            d = self._day_at(x)
            if d and self.view.owner.can_create():
                a = day_start(d)
                cw = (self.get_width() - GUTTER) / max(1, len(self.days))
                rect = (GUTTER + self.days.index(d) * cw, HEAD_H, cw, ALLDAY_ROW)
                self.view.owner.quick_create(a, a + dt.timedelta(days=1), True, self, rect)

    def _on_released(self, g, n, x, y):
        if n != 1:
            return
        ev, r = self._hit(x, y)
        if ev:
            self.selected_key = ev.key
            self.queue_draw()
            self.view.owner.show_event_popover(ev, self, r)
        elif y < HEAD_H and len(self.days) > 1:
            d = self._day_at(x)
            if d:
                self.view.owner.go_to(d, 'day')


class WeekView(Gtk.Box):
    def __init__(self, owner, ndays=7):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=['week-view', 'view'])
        self.owner = owner
        self.ndays = ndays
        self.header = WeekHeader(self)
        self.grid = TimeGrid(self)
        self.append(self.header)
        self.append(Gtk.Separator())
        self.scroller = Gtk.ScrolledWindow(child=self.grid, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(self.scroller)
        sc = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        sc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        sc.connect('scroll', self._on_scroll)
        self.scroller.add_controller(sc)
        adj = self.scroller.get_vadjustment()
        adj.connect('notify::page-size', lambda a, *_: self._clamp_zoom())
        adj.connect('value-changed', lambda *_: self.grid.queue_draw())
        self._scrolled_once = False

    def set_data(self, days, events):
        self.header.set_data(days, events)
        self.grid.set_data(days, events)

    def _on_scroll(self, c, dx, dy):
        if not (c.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK):
            return False          # plain two-finger / wheel scroll keeps scrolling
        unit = c.get_unit() if hasattr(c, 'get_unit') else Gdk.ScrollUnit.WHEEL
        k = 0.15 if unit == Gdk.ScrollUnit.WHEEL else 0.012
        self.zoom_to(ZOOM.hh * math.exp(-dy * k), self.grid.pointer_y)
        return True

    def _clamp_zoom(self):
        page = self.scroller.get_vadjustment().get_page_size()
        if page > 0 and self.get_mapped():
            nh = ZOOM.clamp(ZOOM.hh, page)
            if abs(nh - ZOOM.hh) > 0.01:
                self.zoom_to(nh, None)

    def zoom_to(self, new_hh, anchor_y=None):
        """Zoom so that the time under anchor_y (grid coordinates) stays at the same place on screen."""
        adj = self.scroller.get_vadjustment()
        v, page = adj.get_value(), adj.get_page_size()
        if anchor_y is None or not (v <= anchor_y <= v + page):
            anchor_y = v + page / 2
        new = ZOOM.clamp(new_hh, page)
        if abs(new - ZOOM.hh) < 0.001:
            return False
        vy = anchor_y - v                                   # anchor position inside the viewport
        minutes = (anchor_y - PAD) / ZOOM.hh * 60            # time under the anchor
        ZOOM.set(new)
        upper = 24 * new + 2 * PAD
        nv = max(0.0, min(PAD + minutes / 60 * new - vy, upper - page))
        # set the new range immediately so the value is not clamped before the next allocation
        adj.configure(nv, 0, upper, adj.get_step_increment(), adj.get_page_increment(), page)
        return True

    def scroll_to_minutes(self, minutes, center=False):
        adj = self.scroller.get_vadjustment()

        def do():
            if adj.get_upper() <= adj.get_page_size() + 1:
                return True
            y = PAD + minutes / 60 * ZOOM.hh - 14   # keep the first hour label fully visible
            if center:
                y -= adj.get_page_size() / 3
            adj.set_value(max(0, min(y, adj.get_upper() - adj.get_page_size())))
            return False
        if do():
            GLib.timeout_add(50, lambda: do())

    def select(self, key):
        self.grid.selected_key = key
        self.header.selected_key = key
        self.grid.queue_draw()
        self.header.queue_draw()

    def find_rect(self, ev):
        for (x, y, w, h, e) in self.grid.rects:
            if e.key == ev.key:
                return self.grid, (x, y, w, h)
        for (x, y, w, h, e) in self.header.rects:
            if e.key == ev.key:
                return self.header, (x, y, w, h)
        return None, None

    def tick(self):
        self.grid.queue_draw()
        self.header.queue_draw()


# --------------------------------------------------------------------------- month

class MonthView(Gtk.DrawingArea):
    HEAD = 30

    def __init__(self, owner):
        super().__init__(hexpand=True, vexpand=True, css_classes=['month-view', 'view'])
        self.owner = owner
        self.month = dt.date.today().replace(day=1)
        self.days = []
        self.events = []
        self.rects = []
        self.more = []
        self.selected_key = None
        self.first_wd = 6
        self.text = None
        self.set_draw_func(self._draw)
        click = Gtk.GestureClick(button=1)
        click.connect('released', self._on_released)
        click.connect('pressed', self._on_pressed)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', lambda c, x, y: self.set_cursor_from_name('pointer'))
        self.add_controller(motion)

    def set_data(self, month, days, events, first_wd):
        self.month, self.days, self.events, self.first_wd = month, days, events, first_wd
        self.queue_draw()

    def _cell(self, W, H):
        weeks = len(self.days) // 7
        return W / 7, (H - self.HEAD) / weeks, weeks

    def _draw(self, _a, cr, W, H):
        dark, accent = theme()
        fg = fg_of(self)
        self.text = self.text or Text(self)
        T = self.text
        cw, ch, weeks = self._cell(W, H)
        today = dt.date.today()
        for c in range(7):
            d = self.days[c]
            lay = T.layout(d.strftime('%a').upper(), 0.68, bold=True)
            tw, th = T.size(lay)
            T.show(cr, lay, c * cw + (cw - tw) / 2, (self.HEAD - th) / 2, fg, 0.55)
        # cell backgrounds
        for idx, d in enumerate(self.days):
            r, c = divmod(idx, 7)
            x, y = c * cw, self.HEAD + r * ch
            if d.month != self.month.month:
                cr.set_source_rgba(*fg, 0.025)
                cr.rectangle(x, y, cw, ch)
                cr.fill()
        cr.set_line_width(1)
        cr.set_source_rgba(*fg, 0.09)
        for r in range(weeks + 1):
            y = round(self.HEAD + r * ch) + 0.5
            cr.move_to(0, y)
            cr.line_to(W, y)
        for c in range(1, 7):
            x = round(c * cw) + 0.5
            cr.move_to(x, self.HEAD)
            cr.line_to(x, H)
        cr.stroke()

        # per-week all-day spans + timed chips
        self.rects, self.more = [], []
        chip_h, gap, top = 19, 2, 30
        max_rows = max(0, int((ch - top - 4) // (chip_h + gap)))
        by_day = {d: [] for d in self.days}
        for ev in self.events:
            for d in self.days:
                a = day_start(d)
                if ev.start < a + dt.timedelta(days=1) and (ev.effective_end > a):
                    by_day[d].append(ev)
        for r in range(weeks):
            week = self.days[r * 7:(r + 1) * 7]
            # long (all-day / multi-day) events as spans
            spans, used = [], {}
            longs = []
            for ev in self.events:
                if not (ev.all_day or (ev.end - ev.start) >= dt.timedelta(hours=24)):
                    continue
                cols = [i for i, d in enumerate(week) if ev in by_day[d]]
                if cols:
                    longs.append((ev, cols[0], cols[-1]))
            longs.sort(key=lambda t: (t[1], -(t[2] - t[1]), t[0].start))
            for ev, c0, c1 in longs:
                row = 0
                while any(used.get((row, c)) for c in range(c0, c1 + 1)):
                    row += 1
                for c in range(c0, c1 + 1):
                    used[(row, c)] = ev
                spans.append((ev, c0, c1, row))
            for c, d in enumerate(week):
                x, y = c * cw, self.HEAD + r * ch
                # day number
                is_today = d == today
                in_month = d.month == self.month.month
                label = str(d.day) if d.day != 1 else d.strftime('%b ') + str(d.day)
                lay = T.layout(label, 0.82, weight=Pango.Weight.BOLD if is_today else Pango.Weight.SEMIBOLD)
                tw, th = T.size(lay)
                lx = x + (cw - tw) / 2
                if is_today:
                    cr.set_source_rgb(*accent)
                    bw = max(tw + 12, th + 6)
                    rrect(cr, x + (cw - bw) / 2, y + 4, bw, th + 6, (th + 6) / 2)
                    cr.fill()
                    T.show(cr, lay, lx, y + 7, (1, 1, 1))
                else:
                    T.show(cr, lay, lx, y + 7, fg, 0.85 if in_month else 0.35)
                # timed events in this cell after the span rows
                timed = [e for e in by_day[d] if not (e.all_day or (e.end - e.start) >= dt.timedelta(hours=24))]
                timed.sort(key=lambda e: e.start)
                span_rows = max([row + 1 for (_e, s0, s1, row) in spans if s0 <= c <= s1], default=0)
                avail = max_rows
                total = span_rows + len(timed)
                show_timed = timed
                overflow = 0
                if total > avail:
                    overflow = total - max(0, avail - 1)
                    keep = max(0, avail - 1 - span_rows)
                    show_timed = timed[:keep]
                    overflow = len(timed) - keep + max(0, span_rows - (avail - 1))
                for k, ev in enumerate(show_timed):
                    cy = y + top + (span_rows + k) * (chip_h + gap)
                    self._timed_chip(cr, T, ev, x + 4, cy, cw - 8, chip_h, dark, fg, in_month)
                if overflow > 0:
                    cy = y + top + (min(avail - 1, span_rows + len(show_timed))) * (chip_h + gap)
                    lay = T.layout(f'+{overflow} more', 0.72, bold=True, width=cw - 16)
                    _w, lh = T.size(lay)
                    T.show(cr, lay, x + 10, cy + (chip_h - lh) / 2, fg, 0.6)
                    self.more.append((x, cy, cw, chip_h, d))
            for ev, c0, c1, row in spans:
                if row >= max_rows - (1 if any(o[4] in week for o in self.more) else 0) and row >= max_rows:
                    continue
                if row > max_rows - 1:
                    continue
                x = c0 * cw + 4
                w = (c1 - c0 + 1) * cw - 8
                y = self.HEAD + r * ch + top + row * (chip_h + gap)
                sel = ev.key == self.selected_key
                fill, text, _s, border = ev_colors(ev.color, dark, sel, ev.effective_end <= dt.datetime.now())
                cr.set_source_rgba(*fill)
                rrect(cr, x, y, w, chip_h, 4)
                cr.fill()
                if sel:
                    cr.set_source_rgb(*border)
                    cr.set_line_width(1.5)
                    rrect(cr, x + 0.75, y + 0.75, w - 1.5, chip_h - 1.5, 3.5)
                    cr.stroke()
                lay = T.layout(ev.summary, 0.74, bold=True, width=w - 12)
                _lw, lh = T.size(lay)
                T.show(cr, lay, x + 7, y + (chip_h - lh) / 2, text)
                self.rects.append((x, y, w, chip_h, ev))

    def _timed_chip(self, cr, T, ev, x, y, w, h, dark, fg, in_month):
        sel = ev.key == self.selected_key
        rgb = parse_rgba(ev.color)
        past = ev.effective_end <= dt.datetime.now()
        if sel:
            fill, text, _sub, _b = ev_colors(ev.color, dark, True)
            cr.set_source_rgba(*fill)
            rrect(cr, x, y, w, h, 4)
            cr.fill()
            tcol, dim = text, text
        elif past:
            tcol, dim = mix(fg, (0.5, 0.5, 0.5), 0.5), fg
        else:
            tcol, dim = fg, fg
        cr.set_source_rgb(*(rgb if not sel else tcol))
        cr.arc(x + 7, y + h / 2, 3.5, 0, 2 * math.pi)
        cr.fill()
        tl = T.layout(fmt_clock(ev.start), 0.72)
        tw, th = T.size(tl)
        if w > 120:
            T.show(cr, tl, x + 15, y + (h - th) / 2, dim, 0.6 if not sel else 0.9)
            off = 15 + tw + 5
        else:
            off = 15
        lay = T.layout(ev.summary, 0.74, bold=False, weight=Pango.Weight.MEDIUM, width=w - off - 4)
        _lw, lh = T.size(lay)
        T.show(cr, lay, x + off, y + (h - lh) / 2, tcol, (0.92 if in_month else 0.5) if not sel else 1)
        self.rects.append((x, y, w, h, ev))

    def _hit(self, x, y):
        for (rx, ry, rw, rh, ev) in self.rects:
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return ev, (rx, ry, rw, rh)
        return None, None

    def _day_at(self, x, y):
        W, H = self.get_width(), self.get_height()
        cw, ch, weeks = self._cell(W, H)
        if y < self.HEAD:
            return None
        r, c = int((y - self.HEAD) // ch), int(x // cw)
        idx = r * 7 + c
        return self.days[idx] if 0 <= idx < len(self.days) else None

    def _on_pressed(self, g, n, x, y):
        if n == 2:
            d = self._day_at(x, y)
            if d and not self._hit(x, y)[0] and self.owner.can_create():
                a = day_start(d) + dt.timedelta(hours=9)
                W, H = self.get_width(), self.get_height()
                cw, ch, _w = self._cell(W, H)
                idx = self.days.index(d)
                rect = ((idx % 7) * cw, self.HEAD + (idx // 7) * ch, cw, ch)
                self.owner.quick_create(a, a + dt.timedelta(hours=1), False, self, rect)

    def _on_released(self, g, n, x, y):
        if n != 1:
            return
        ev, r = self._hit(x, y)
        if ev:
            self.selected_key = ev.key
            self.queue_draw()
            self.owner.show_event_popover(ev, self, r)
            return
        for (mx, my, mw, mh, d) in self.more:
            if mx <= x <= mx + mw and my <= y <= my + mh:
                self.owner.go_to(d, 'day')
                return
        d = self._day_at(x, y)
        if d:
            GLib.timeout_add(260, self._single_click_day, d, g)

    def _single_click_day(self, d, g):
        # a double-click (new event) cancels the navigation
        if self.owner.quick_popover_open():
            return False
        self.owner.go_to(d, 'day')
        return False

    def find_rect(self, ev):
        for (x, y, w, h, e) in self.rects:
            if e.key == ev.key:
                return self, (x, y, w, h)
        return None, None

    def select(self, key):
        self.selected_key = key
        self.queue_draw()
