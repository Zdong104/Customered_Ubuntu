"""Main calendar window: sidebar rail, header, views, event card, quick-create and full editor."""
import datetime as dt

from gi.repository import GLib, Gio, Gtk, Gdk, Adw, Pango

from rp_util import (fmt_clock, fmt_duration, linkify, short_url, load_state, save_state, ellip, day_start,
                     week_start, first_weekday, split_description, parse_rgba, log)
from rp_views import WeekView, MonthView, theme, ev_colors

VIEWS = ('day', 'week', 'month', 'schedule')
VIEW_LABELS = {'day': 'Day', 'week': 'Week', 'month': 'Month', 'schedule': 'Schedule'}
REMINDER_CHOICES = [(None, 'None'), (0, 'At start time'), (5, '5 minutes before'), (10, '10 minutes before'),
                    (15, '15 minutes before'), (30, '30 minutes before'), (60, '1 hour before'),
                    (1440, '1 day before')]


def fmt_long_date(d):
    return f'{d:%A}, {d.day} {d:%B}' + ('' if d.year == dt.date.today().year else f' {d.year}')


def when_text(ev):
    s, e = ev.start, ev.end
    if ev.kind == 'task':
        if ev.due is None:
            return 'No due date'
        return 'Due ' + fmt_long_date(ev.due) + ('' if ev.all_day else f' · {fmt_clock(ev.due)}')
    if ev.all_day:
        last = (ev.effective_end - dt.timedelta(seconds=1)).date()
        if last <= s.date():
            return fmt_long_date(s)
        return f'{fmt_long_date(s)} – {fmt_long_date(last)}'
    if e.date() != s.date():
        return f'{fmt_long_date(s)}, {fmt_clock(s)} – {fmt_long_date(e)}, {fmt_clock(e)}'
    return f'{fmt_long_date(s)} · {fmt_clock(s)} – {fmt_clock(e)}'


def alarm_text(m):
    for v, label in REMINDER_CHOICES:
        if v == m:
            return label
    return f'{fmt_duration(m * 60)} before' if m > 0 else 'At start time'


_COLOR_CLASSES = {}
_COLOR_PROVIDER = None


def cal_color_class(color):
    """A CSS class that paints a check button in the calendar colour (one display-wide provider)."""
    global _COLOR_PROVIDER
    r, g, b = parse_rgba(color)
    hexc = '%02x%02x%02x' % (int(r * 255), int(g * 255), int(b * 255))
    cls = 'calcolor-' + hexc
    if cls not in _COLOR_CLASSES:
        fgc = '#1b1b1d' if (0.2126 * r + 0.7152 * g + 0.0722 * b) > 0.6 else '#ffffff'
        _COLOR_CLASSES[cls] = (f'checkbutton.{cls} check:checked {{ background-color: #{hexc}; color: {fgc}; }}\n'
                               f'checkbutton.{cls} check {{ border-color: #{hexc}; }}\n')
        if _COLOR_PROVIDER is None:
            _COLOR_PROVIDER = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), _COLOR_PROVIDER,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
        _COLOR_PROVIDER.load_from_string(''.join(_COLOR_CLASSES.values()))
    return cls


class ColorSwatch(Gtk.DrawingArea):
    def __init__(self, color, size=12, radius=3, circle=False):
        super().__init__(content_width=size, content_height=size, valign=Gtk.Align.CENTER)
        self.rgb = parse_rgba(color)
        self.radius = size / 2 if circle else radius
        self.set_draw_func(self._draw)

    def _draw(self, _a, cr, w, h):
        from rp_views import rrect
        cr.set_source_rgb(*self.rgb)
        rrect(cr, 0, 0, w, h, self.radius)
        cr.fill()


# --------------------------------------------------------------------------- schedule (agenda) view

class ScheduleView(Gtk.ScrolledWindow):
    def __init__(self, owner):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, css_classes=['schedule', 'view'])
        self.owner = owner
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(Adw.Clamp(maximum_size=860, tightening_threshold=600, child=self.box))
        self.rows = {}

    def set_data(self, start, events, tasks, reminders):
        child = self.box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.box.remove(child)
            child = nxt
        self.rows = {}
        now = dt.datetime.now()
        if reminders:
            self.box.append(self._section_title('Starting soon'))
            for r in reminders:
                self.box.append(self._reminder_card(r, now))
        if tasks:
            self.box.append(self._section_title('Tasks'))
            lb = Gtk.ListBox(css_classes=['boxed-list', 'task-list'], selection_mode=Gtk.SelectionMode.NONE)
            for t in tasks[:12]:
                lb.append(self._task_row(t, now))
            self.box.append(lb)
        # group events by day
        days = {}
        for ev in events:
            if ev.effective_end <= now:
                continue  # what already happened is not on the schedule
            d = max(ev.start, day_start(start)).date()
            if ev.start.date() < now.date() <= ev.effective_end.date():
                d = now.date()
            days.setdefault(d, []).append(ev)
        if not days:
            sp = Adw.StatusPage(icon_name='x-office-calendar-symbolic', title='Nothing Scheduled',
                                description='No upcoming events in the next weeks.', vexpand=True)
            self.box.append(sp)
            return
        self.box.append(self._section_title('Upcoming'))
        for d in sorted(days):
            self.box.append(self._day_block(d, sorted(days[d], key=lambda e: (not e.all_day, e.start)), now))

    def _section_title(self, text):
        return Gtk.Label(label=text, xalign=0, css_classes=['schedule-section'])

    def _reminder_card(self, r, now):
        card = Gtk.Box(spacing=12, css_classes=['card', 'reminder-card'])
        card.append(Gtk.Image(icon_name='alarm-symbolic', css_classes=['reminder-icon'], valign=Gtk.Align.CENTER))
        v = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        v.append(Gtk.Label(label=r.summary, xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=['heading']))
        cls, text = r.status(now)
        sub = Gtk.Box(spacing=8)
        pill = Gtk.Label(label=text, css_classes=['status-pill', cls])
        sub.append(pill)
        if not r.all_day:
            sub.append(Gtk.Label(label=f'{fmt_clock(r.start)} – {fmt_clock(r.end)}', css_classes=['dim-label',
                                                                                                    'caption']))
        v.append(sub)
        card.append(v)
        if r.meeting_url:
            j = Gtk.Button(label='Join', css_classes=['pill', 'suggested-action', 'small-pill'],
                           valign=Gtk.Align.CENTER, tooltip_text=r.meeting_url)
            j.connect('clicked', lambda *_: self.owner.app.open_uri(r.meeting_url))
            card.append(j)
        x = Gtk.Button(icon_name='window-close-symbolic', css_classes=['flat', 'circular'], valign=Gtk.Align.CENTER,
                       tooltip_text='Dismiss reminder')
        x.connect('clicked', lambda *_: self.owner.app.dismiss_reminder(r))
        card.append(x)
        click = Gtk.GestureClick()
        click.connect('released', lambda *_: self.owner.app.open_reminder(r))
        card.add_controller(click)
        return card

    def _task_row(self, t, now):
        row = Adw.ActionRow(title=GLib.markup_escape_text(t.summary), activatable=False)
        chk = Gtk.CheckButton(valign=Gtk.Align.CENTER, css_classes=['task-check'])
        chk.set_sensitive(t.writable)
        chk.connect('toggled', lambda b: self.owner.toggle_task(t, b.get_active()))
        row.add_prefix(chk)
        if t.due:
            overdue = (t.due.date() < now.date()) if t.all_day else t.due < now
            txt = ('Overdue · ' if overdue else 'Due ') + \
                (fmt_long_date(t.due) if t.due.date() != now.date() else 'today') + \
                ('' if t.all_day else f' {fmt_clock(t.due)}')
            row.set_subtitle(txt)
            if overdue:
                row.add_css_class('overdue-task')
        else:
            row.set_subtitle('No due date')
        row.add_suffix(Gtk.Label(label=t.cal.name, css_classes=['dim-label', 'caption']))
        return row

    def _day_block(self, d, evs, now):
        grid = Gtk.Box(spacing=16, css_classes=['schedule-day'])
        is_today = d == now.date()
        datecol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, valign=Gtk.Align.START,
                          css_classes=['schedule-date'] + (['today'] if is_today else []))
        datecol.set_size_request(64, -1)
        num = Gtk.Label(label=str(d.day), css_classes=['schedule-daynum'], halign=Gtk.Align.CENTER)
        datecol.append(num)
        datecol.append(Gtk.Label(label=f'{d:%b}, {d:%a}'.upper(), css_classes=['schedule-dayname'], halign=Gtk.Align.CENTER))
        click = Gtk.GestureClick()
        click.connect('released', lambda *_: self.owner.go_to(d, 'day'))
        datecol.add_controller(click)
        grid.append(datecol)
        lb = Gtk.ListBox(css_classes=['schedule-list'], selection_mode=Gtk.SelectionMode.NONE, hexpand=True)
        for ev in evs:
            row = Gtk.ListBoxRow(activatable=True, css_classes=['schedule-row'])
            b = Gtk.Box(spacing=12)
            b.append(ColorSwatch(ev.color, 11, circle=True))
            tl = 'All day' if ev.all_day else f'{fmt_clock(ev.start)} – {fmt_clock(ev.end)}'
            if not ev.all_day and ev.ongoing(now):
                tl = f'Now · until {fmt_clock(ev.end)}'
            t = Gtk.Label(label=tl, xalign=0, css_classes=['schedule-time'] + (['now'] if ev.ongoing(now) else []))
            t.set_size_request(104, -1)
            b.append(t)
            title = Gtk.Label(label=ev.summary, xalign=0, ellipsize=Pango.EllipsizeMode.END, hexpand=True,
                              css_classes=['schedule-title'])
            b.append(title)
            if ev.meeting_url:
                b.append(Gtk.Image(icon_name='camera-web-symbolic', css_classes=['dim-label'],
                                   tooltip_text=ev.meeting_name))
            if ev.location and not ev.meeting_url:
                b.append(Gtk.Label(label=ev.location, css_classes=['dim-label', 'caption', 'schedule-loc'],
                                   ellipsize=Pango.EllipsizeMode.END, max_width_chars=26, width_chars=4))
            row.set_child(b)
            row.event = ev
            self.rows[ev.key] = row
            lb.append(row)
        lb.connect('row-activated', lambda _lb, row: self.owner.show_event_popover(row.event, row, None))
        grid.append(lb)
        return grid

    def find_rect(self, ev):
        row = self.rows.get(ev.key)
        return (row, None) if row else (None, None)

    def select(self, key):
        pass


# --------------------------------------------------------------------------- event card popover

class EventCard(Gtk.Popover):
    def __init__(self, win, ev, reminder=None):
        super().__init__(css_classes=['event-card'], has_arrow=False, autohide=True)
        self.win, self.ev = win, ev
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, width_request=380)
        tools = Gtk.Box(spacing=2, halign=Gtk.Align.END, css_classes=['card-tools'])
        if ev.writable and ev.kind == 'event':
            ed = Gtk.Button(icon_name='document-edit-symbolic', css_classes=['flat', 'circular'],
                            tooltip_text='Edit event')
            ed.connect('clicked', lambda *_: (self.popdown(), win.edit_event(ev)))
            tools.append(ed)
            dl = Gtk.Button(icon_name='user-trash-symbolic', css_classes=['flat', 'circular'],
                            tooltip_text='Delete event')
            dl.connect('clicked', lambda *_: (self.popdown(), win.delete_event(ev)))
            tools.append(dl)
        cl = Gtk.Button(icon_name='window-close-symbolic', css_classes=['flat', 'circular'], tooltip_text='Close')
        cl.connect('clicked', lambda *_: self.popdown())
        tools.append(cl)
        box.append(tools)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, css_classes=['card-body'])
        head = Gtk.Box(spacing=14)
        sw = ColorSwatch(ev.color, 16, 4)
        sw.set_valign(Gtk.Align.START)
        sw.set_margin_top(7)
        head.append(sw)
        hv = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        hv.append(Gtk.Label(label=ev.summary, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                            selectable=True, css_classes=['card-title'], max_width_chars=30))
        hv.append(Gtk.Label(label=when_text(ev), xalign=0, wrap=True, css_classes=['card-when']))
        if ev.rrule_text:
            hv.append(Gtk.Label(label=ev.rrule_text, xalign=0, css_classes=['dim-label', 'caption']))
        head.append(hv)
        body.append(head)

        if reminder is not None:
            cls, text = reminder.status(dt.datetime.now())
            rb = Gtk.Box(spacing=10, css_classes=['card-reminder'])
            rb.append(Gtk.Image(icon_name='alarm-symbolic'))
            rb.append(Gtk.Label(label=text, xalign=0, hexpand=True, css_classes=['status-text', cls]))
            dbtn = Gtk.Button(label='Dismiss', css_classes=['flat', 'small-pill'])
            dbtn.connect('clicked', lambda *_: (win.app.dismiss_reminder(reminder), self.popdown()))
            rb.append(dbtn)
            body.append(rb)

        if ev.meeting_url:
            jr = Gtk.Box(spacing=12)
            jr.append(self._icon('camera-web-symbolic'))
            jb = Gtk.Button(label=f'Join with {ev.meeting_name}', css_classes=['pill', 'suggested-action',
                                                                              'join-button'],
                            tooltip_text=ev.meeting_url)
            jb.connect('clicked', lambda *_: win.app.open_uri(ev.meeting_url))
            jv = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            jv.append(jb)
            jl = Gtk.Box(spacing=2)
            jl.append(Gtk.Label(label=short_url(ev.meeting_url, 34), xalign=0, selectable=True,
                                css_classes=['dim-label', 'caption']))
            cp = Gtk.Button(icon_name='edit-copy-symbolic', css_classes=['flat', 'circular', 'mini-btn'],
                            tooltip_text='Copy link')
            cp.connect('clicked', lambda *_: (win.get_clipboard().set(ev.meeting_url), win.toast('Link copied')))
            jl.append(cp)
            jv.append(jl)
            jr.append(jv)
            body.append(jr)
        if ev.location and ev.location != ev.meeting_url:
            body.append(self._line('mark-location-symbolic', linkify(ev.location), markup=True))
        if ev.dial:
            num, pin, cc = ev.dial
            body.append(self._line('call-start-symbolic', (f'({cc}) ' if cc else '') + num +
                                   (f' · PIN {pin}' if pin else '')))
        if ev.attendees or ev.organizer:
            parts = []
            if ev.attendees:
                parts.append(f'{ev.attendees} guest' + ('s' if ev.attendees != 1 else ''))
            if ev.organizer:
                parts.append(f'Organizer: {ev.organizer}')
            body.append(self._line('system-users-symbolic', ' · '.join(parts)))
        if ev.notes:
            body.append(self._line('format-justify-left-symbolic', linkify(ev.notes), markup=True, notes=True))
        if ev.alarms:
            body.append(self._line('alarm-symbolic', ', '.join(alarm_text(m) for m in sorted(set(ev.alarms))[:3])))
        cal_line = ev.cal.name + ('' if ev.writable else ' · read-only')
        body.append(self._line('x-office-calendar-symbolic', cal_line))
        if ev.kind == 'task' and ev.writable:
            done = Gtk.Button(label='Mark as Completed', css_classes=['pill'], halign=Gtk.Align.START)
            done.connect('clicked', lambda *_: (self.popdown(), win.toggle_task(ev, True)))
            body.append(done)
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                max_content_height=460, child=body)
        box.append(sc)
        self.set_child(box)

    def _icon(self, name):
        img = Gtk.Image(icon_name=name, css_classes=['card-icon'], valign=Gtk.Align.START)
        return img

    def _line(self, icon, text, markup=False, notes=False):
        b = Gtk.Box(spacing=14)
        img = self._icon(icon)
        b.append(img)
        lbl = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True, hexpand=True,
                        max_width_chars=36, css_classes=['card-line'] + (['card-notes'] if notes else []))
        if notes:
            lbl.set_lines(10)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
        if markup:
            lbl.set_markup(text)
            lbl.connect('activate-link', lambda _l, uri: (self.win.app.open_uri(uri), True)[1])
        else:
            lbl.set_label(text)
        b.append(lbl)
        return b


# --------------------------------------------------------------------------- quick create

class QuickCreate(Gtk.Popover):
    def __init__(self, win, start, end, all_day):
        super().__init__(css_classes=['quick-create'], autohide=True)
        self.win, self.start, self.end, self.all_day = win, start, end, all_day
        self.saved = False
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, width_request=340, css_classes=['qc-body'])
        self.entry = Gtk.Entry(placeholder_text='Add title', css_classes=['qc-title'], activates_default=True)
        box.append(self.entry)
        if all_day:
            wt = fmt_long_date(start) + ' · All day'
        else:
            wt = f'{fmt_long_date(start)} · {fmt_clock(start)} – {fmt_clock(end)}'
        tl = Gtk.Box(spacing=10)
        tl.append(Gtk.Image(icon_name='alarm-symbolic', css_classes=['dim-label']))
        tl.append(Gtk.Label(label=wt, xalign=0, wrap=True))
        box.append(tl)
        self.cals = win.store.writable_calendars()
        cl = Gtk.Box(spacing=10)
        cl.append(Gtk.Image(icon_name='x-office-calendar-symbolic', css_classes=['dim-label']))
        self.cal_dd = Gtk.DropDown.new_from_strings([c.name for c in self.cals])
        self.cal_dd.set_selected(win.default_calendar_index(self.cals))
        cl.append(self.cal_dd)
        box.append(cl)
        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        more = Gtk.Button(label='More options', css_classes=['flat'])
        more.connect('clicked', self._more)
        save = Gtk.Button(label='Save', css_classes=['suggested-action', 'pill', 'small-pill'])
        save.connect('clicked', self._save)
        self.entry.connect('activate', self._save)
        btns.append(more)
        btns.append(save)
        box.append(btns)
        self.set_child(box)
        self.connect('closed', lambda *_: win.on_quick_closed())

    def _fields(self):
        cal = self.cals[self.cal_dd.get_selected()] if self.cals else None
        return dict(summary=self.entry.get_text().strip() or 'Untitled event', start=self.start, end=self.end,
                    all_day=self.all_day, location='', notes='', reminder=None if self.all_day else 10,
                    calendar=cal.uid if cal else None)

    def _save(self, *_):
        f = self._fields()
        self.saved = True
        self.popdown()
        self.win.create_event(f)

    def _more(self, *_):
        f = self._fields()
        self.saved = True
        self.popdown()
        self.win.open_editor(None, prefill=f)


# --------------------------------------------------------------------------- full editor

class TimeSpin(Gtk.Box):
    def __init__(self, hour, minute):
        super().__init__(spacing=2, css_classes=['time-spin'])
        self.h = Gtk.SpinButton.new_with_range(0, 23, 1)
        self.m = Gtk.SpinButton.new_with_range(0, 59, 5)
        for sp in (self.h, self.m):
            sp.set_wrap(True)
            sp.set_numeric(True)
            sp.set_width_chars(2)
            sp.set_orientation(Gtk.Orientation.VERTICAL)
            sp.connect('output', self._out)
            sp.set_valign(Gtk.Align.CENTER)
        self.h.set_value(hour)
        self.m.set_value(minute)
        self.append(self.h)
        self.append(Gtk.Label(label=':', css_classes=['heading']))
        self.append(self.m)

    @staticmethod
    def _out(sp):
        sp.set_text(f'{int(sp.get_value()):02d}')
        return True

    def get(self):
        return int(self.h.get_value()), int(self.m.get_value())

    def set(self, h, m):
        self.h.set_value(h)
        self.m.set_value(m)


class DateButton(Gtk.MenuButton):
    def __init__(self, date, on_change):
        super().__init__(css_classes=['date-button'], valign=Gtk.Align.CENTER)
        self.date = date
        self.on_change = on_change
        self.cal = Gtk.Calendar()
        self.cal.connect('day-selected', self._picked)
        pop = Gtk.Popover(child=self.cal)
        self.set_popover(pop)
        self.set_date(date)

    def set_date(self, d, notify=False):
        self.date = d
        self.set_label(f'{d:%a} {d.day} {d:%b} {d.year}')
        self.cal.select_day(GLib.DateTime.new_local(d.year, d.month, d.day, 0, 0, 0))
        if notify:
            self.on_change(d)

    def _picked(self, cal):
        g = cal.get_date()
        d = dt.date(g.get_year(), g.get_month(), g.get_day_of_month())
        if d != self.date:
            self.set_date(d, notify=True)
        self.get_popover().popdown()


class EventEditor(Adw.Dialog):
    def __init__(self, win, ev=None, prefill=None, title=None):
        super().__init__(content_width=560, content_height=700, css_classes=['event-editor'])
        self.win, self.ev = win, ev
        self.set_title(title or ('Edit Event' if ev else 'New Event'))
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        cancel = Gtk.Button(label='Cancel')
        cancel.connect('clicked', lambda *_: self.close())
        hb.pack_start(cancel)
        self.save_btn = Gtk.Button(label='Save', css_classes=['suggested-action'])
        self.save_btn.connect('clicked', self._save)
        hb.pack_end(self.save_btn)
        tv.add_top_bar(hb)
        self.toasts = Adw.ToastOverlay()
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, css_classes=['editor-page'])

        f = prefill or {}
        if ev is not None:
            user_notes, _block = split_description(ev.description)
            f = dict(summary=ev.summary, start=ev.start, end=ev.end, all_day=ev.all_day, location=ev.location,
                     notes=user_notes, reminder=(min(ev.alarms) if ev.alarms else None), calendar=ev.cal.uid)
        now = dt.datetime.now()
        start = f.get('start') or (now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1))
        end = f.get('end') or start + dt.timedelta(hours=1)
        all_day = f.get('all_day', False)
        if all_day and end > start:
            end_incl = (end - dt.timedelta(days=1))
        else:
            end_incl = end

        g1 = Adw.PreferencesGroup()
        self.title = Adw.EntryRow(title='Title', text=f.get('summary', ''))
        self.title.connect('changed', lambda *_: self._validate())
        self.title.connect('entry-activated', self._save)
        g1.add(self.title)
        self.location = Adw.EntryRow(title='Location', text=f.get('location', ''))
        g1.add(self.location)
        page.append(g1)

        g2 = Adw.PreferencesGroup()
        self.all_day = Adw.SwitchRow(title='All Day', active=all_day)
        self.all_day.connect('notify::active', lambda *_: self._toggle_all_day())
        g2.add(self.all_day)
        self.start_date = DateButton(start.date(), self._start_date_changed)
        self.start_time = TimeSpin(start.hour, start.minute)
        self.end_date = DateButton(end_incl.date(), lambda d: self._validate())
        self.end_time = TimeSpin(end.hour, end.minute)
        for sp in (self.start_time.h, self.start_time.m):
            sp.connect('value-changed', self._start_time_changed)
        for sp in (self.end_time.h, self.end_time.m):
            sp.connect('value-changed', lambda *_: self._validate())
        self._last_start = start
        r1 = Adw.ActionRow(title='Starts')
        r1.add_suffix(self.start_date)
        r1.add_suffix(self.start_time)
        r2 = Adw.ActionRow(title='Ends')
        r2.add_suffix(self.end_date)
        r2.add_suffix(self.end_time)
        g2.add(r1)
        g2.add(r2)
        if ev is not None and ev.recurring:
            rr = Adw.ActionRow(title='Repeats', subtitle=ev.rrule_text or 'Repeating event')
            rr.add_prefix(Gtk.Image(icon_name='media-playlist-repeat-symbolic'))
            g2.add(rr)
        page.append(g2)

        g3 = Adw.PreferencesGroup()
        self.cals = win.store.writable_calendars()
        self.cal_row = Adw.ComboRow(title='Calendar', model=Gtk.StringList.new([c.name for c in self.cals]))
        idx = 0
        for i, c in enumerate(self.cals):
            if c.uid == f.get('calendar'):
                idx = i
        if f.get('calendar') is None:
            idx = win.default_calendar_index(self.cals)
        self.cal_row.set_selected(idx)
        if ev is not None and ev.recurring:
            self.cal_row.set_sensitive(False)
            self.cal_row.set_subtitle('Moving a repeating event is not supported')
        g3.add(self.cal_row)
        self.rem_row = Adw.ComboRow(title='Reminder', model=Gtk.StringList.new([l for _v, l in REMINDER_CHOICES]))
        rv = f.get('reminder', 10 if ev is None and not all_day else None)
        choices = [v for v, _l in REMINDER_CHOICES]
        if rv not in choices:
            REMINDER_CHOICES.append((rv, alarm_text(rv)))
            self.rem_row.set_model(Gtk.StringList.new([l for _v, l in REMINDER_CHOICES]))
            choices = [v for v, _l in REMINDER_CHOICES]
        self.rem_row.set_selected(choices.index(rv))
        g3.add(self.rem_row)
        page.append(g3)

        g4 = Adw.PreferencesGroup(title='Description')
        self.notes = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=12, bottom_margin=12,
                                  left_margin=12, right_margin=12, css_classes=['notes-view'])
        self.notes.get_buffer().set_text(f.get('notes', ''))
        fr = Gtk.Frame(child=self.notes, css_classes=['notes-frame'])
        fr.set_size_request(-1, 140)
        g4.add(fr)
        page.append(g4)

        if ev is not None and ev.writable:
            g5 = Adw.PreferencesGroup()
            delete = Adw.ButtonRow(title='Delete Event', css_classes=['destructive-action'])
            delete.connect('activated', lambda *_: (self.close(), win.delete_event(ev)))
            g5.add(delete)
            page.append(g5)

        clamp = Adw.Clamp(maximum_size=520, child=page)
        self.toasts.set_child(Gtk.ScrolledWindow(child=clamp, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                 propagate_natural_height=True))
        tv.set_content(self.toasts)
        self.set_child(tv)
        self._toggle_all_day()
        self._validate()
        self.set_focus(self.title)

    def _toggle_all_day(self):
        ad = self.all_day.get_active()
        self.start_time.set_visible(not ad)
        self.end_time.set_visible(not ad)
        self._validate()

    def _start_date_changed(self, d):
        # keep the duration when the start moves
        dur_days = (self.end_date.date - self._last_start.date()).days
        self.end_date.set_date(d + dt.timedelta(days=max(0, dur_days)))
        self._last_start = dt.datetime.combine(d, self._last_start.time())
        self._validate()

    def _start_time_changed(self, *_):
        h, m = self.start_time.get()
        ns = dt.datetime.combine(self.start_date.date, dt.time(h, m))
        old_end = dt.datetime.combine(self.end_date.date, dt.time(*self.end_time.get()))
        dur = old_end - self._last_start
        self._last_start = ns
        if dur > dt.timedelta(0):
            ne = ns + dur
            self.end_date.set_date(ne.date())
            self.end_time.set(ne.hour, ne.minute)
        self._validate()

    def times(self):
        ad = self.all_day.get_active()
        if ad:
            s = day_start(self.start_date.date)
            e = day_start(self.end_date.date) + dt.timedelta(days=1)
        else:
            s = dt.datetime.combine(self.start_date.date, dt.time(*self.start_time.get()))
            e = dt.datetime.combine(self.end_date.date, dt.time(*self.end_time.get()))
        return s, e, ad

    def _validate(self):
        s, e, ad = self.times()
        ok = bool(self.title.get_text().strip()) and (e > s if not ad else e >= s) and bool(self.cals)
        self.save_btn.set_sensitive(ok)
        return ok

    def fields(self):
        s, e, ad = self.times()
        buf = self.notes.get_buffer()
        notes = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        cal = self.cals[self.cal_row.get_selected()] if self.cals else None
        return dict(summary=self.title.get_text().strip(), start=s, end=e, all_day=ad,
                    location=self.location.get_text().strip(), notes=notes,
                    reminder=REMINDER_CHOICES[self.rem_row.get_selected()][0], calendar=cal.uid if cal else None)

    def _save(self, *_):
        if not self._validate():
            return
        f = self.fields()
        self.save_btn.set_sensitive(False)

        def done(ok, err):
            if ok:
                self.close()
            else:
                self.save_btn.set_sensitive(True)
                self.toasts.add_toast(Adw.Toast(title=f'Could not save: {err}', timeout=6))
        if self.ev is None:
            self.win.create_event(f, done)
        else:
            self.win.save_event(self.ev, f, done, parent=self)


# --------------------------------------------------------------------------- window

class CalendarWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Calendar', icon_name='x-office-calendar')
        self.app = app
        self.store = app.store
        st = load_state()
        self.set_default_size(st.get('width', 1180), st.get('height', 780))
        if st.get('maximized'):
            self.maximize()
        self.set_size_request(360, 480)
        self.view = st.get('view', 'week') if st.get('view') in VIEWS else 'week'
        self.date = dt.date.today()
        self.hidden = set(st.get('hidden_sources', []))
        self.first_wd = first_weekday()
        self.popover = None
        self.quick = None
        self._qc_target = None
        self.selected_key = None

        self.toasts = Adw.ToastOverlay()
        self.split = Adw.OverlaySplitView(min_sidebar_width=272, max_sidebar_width=300, sidebar_width_fraction=0.24)
        self.toasts.set_child(self.split)
        self.set_content(self.toasts)
        self._short_title = False
        self._build_sidebar()
        self._build_content()

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse('max-width: 760sp'))
        bp.add_setter(self.split, 'collapsed', True)
        self.add_breakpoint(bp)

        self._actions()
        self.connect('close-request', self._on_close)
        self.store_handlers = [self.store.connect('changed', lambda *_: self._schedule_refresh()),
                               self.store.connect('sources-changed', lambda *_: self._sources_changed())]
        self._refresh_pending = 0
        self._tick = GLib.timeout_add_seconds(60, self._on_tick)
        self._sources_changed()
        self.set_view(self.view, scroll=True)

    # ------------------------------------------------------------------ layout
    def _build_sidebar(self):
        tv = Adw.ToolbarView(css_classes=['rail'], top_bar_style=Adw.ToolbarStyle.FLAT)
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_title=False)
        tv.add_top_bar(hb)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, css_classes=['rail-box'])
        create = Gtk.Button(css_classes=['create-button'], halign=Gtk.Align.START, tooltip_text='New event (Ctrl+N)')
        cb = Gtk.Box(spacing=10)
        cb.append(Gtk.Image(icon_name='list-add-symbolic', css_classes=['create-plus']))
        cb.append(Gtk.Label(label='Create'))
        create.set_child(cb)
        create.connect('clicked', lambda *_: self.open_editor(None))
        box.append(create)
        # mini month with a compact own heading (the stock heading is too wide for the rail)
        mh = Gtk.Box(spacing=0, css_classes=['mini-head'])
        self.mini_title = Gtk.Label(xalign=0, hexpand=True, css_classes=['mini-title'])
        mh.append(self.mini_title)
        for icon, delta in (('go-previous-symbolic', -1), ('go-next-symbolic', 1)):
            b = Gtk.Button(icon_name=icon, css_classes=['flat', 'circular', 'mini-nav'])
            b.connect('clicked', lambda _b, d=delta: self._mini_step(d))
            mh.append(b)
        box.append(mh)
        self.mini = Gtk.Calendar(css_classes=['mini-month'], show_heading=False)
        self.mini.connect('day-selected', self._mini_picked)
        self._mini_month = dt.date.today().replace(day=1)
        box.append(self.mini)
        self.cal_lists = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(self.cal_lists)
        tv.set_content(Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.split.set_sidebar(tv)

    def _mini_show(self, first):
        self._mini_month = first
        self.mini_title.set_label(f'{first:%B} {first.year}')
        self._mini_lock = True
        try:
            if hasattr(self.mini, 'set_year'):
                self.mini.set_year(first.year)
                self.mini.set_month(first.month - 1)
            sel = self.date if (self.date.year, self.date.month) == (first.year, first.month) else first
            self.mini.select_day(GLib.DateTime.new_local(sel.year, sel.month, sel.day, 0, 0, 0))
        finally:
            self._mini_lock = False
        self._mark_mini()

    def _mini_step(self, d):
        m = self._mini_month.month - 1 + d
        self._mini_show(dt.date(self._mini_month.year + m // 12, m % 12 + 1, 1))

    def _build_content(self):
        tv = Adw.ToolbarView(top_bar_style=Adw.ToolbarStyle.FLAT)
        # own header row: a stock HeaderBar centres its title widget, which left a gap after the start buttons
        hb = Gtk.Box(spacing=6, css_classes=['main-headerbar'])
        hb.pack_start = hb.append
        bar = Gtk.Box(spacing=6, hexpand=True, css_classes=['main-bar'])
        hb.append(Gtk.WindowControls(side=Gtk.PackType.START))
        self.sidebar_btn = Gtk.ToggleButton(icon_name='sidebar-show-symbolic', tooltip_text='Toggle sidebar',
                                            css_classes=['flat'], valign=Gtk.Align.CENTER)
        self.sidebar_btn.bind_property('active', self.split, 'show-sidebar', GObject_BIDIR())
        self.sidebar_btn.set_active(load_state().get('sidebar', True))
        self.sidebar_btn.connect('toggled', lambda b: save_state({'sidebar': b.get_active()}))
        hb.pack_start(self.sidebar_btn)
        self.plus_btn = Gtk.Button(icon_name='list-add-symbolic', tooltip_text='New event', css_classes=['flat'],
                                   valign=Gtk.Align.CENTER)
        self.plus_btn.connect('clicked', lambda *_: self.open_editor(None))
        self.split.bind_property('show-sidebar', self.plus_btn, 'visible', GObject_INVERT())
        hb.pack_start(self.plus_btn)
        today = Gtk.Button(label='Today', css_classes=['today-button'], tooltip_text='Go to today (T)',
                           valign=Gtk.Align.CENTER)
        today.connect('clicked', lambda *_: self.go_today())
        bar.append(today)
        prev = Gtk.Button(icon_name='go-previous-symbolic', css_classes=['flat', 'circular'],
                          tooltip_text='Previous', valign=Gtk.Align.CENTER)
        prev.connect('clicked', lambda *_: self.step(-1))
        nxt = Gtk.Button(icon_name='go-next-symbolic', css_classes=['flat', 'circular'], tooltip_text='Next',
                         valign=Gtk.Align.CENTER)
        nxt.connect('clicked', lambda *_: self.step(1))
        bar.append(prev)
        bar.append(nxt)
        # the title takes whatever room is left and ellipsizes; nothing else ever shrinks
        self.title_label = Gtk.Label(css_classes=['range-title'], ellipsize=Pango.EllipsizeMode.END, xalign=0,
                                     hexpand=True, width_chars=3)
        bar.append(self.title_label)
        self.view_toggle = self._make_toggle()
        bar.append(self.view_toggle)
        vm = Gio.Menu()
        for v in VIEWS:
            it = Gio.MenuItem.new(VIEW_LABELS[v], None)
            it.set_action_and_target_value('win.view', GLib.Variant('s', v))
            vm.append_item(it)
        self.view_menu = Gtk.MenuButton(label=VIEW_LABELS[self.view], menu_model=vm, always_show_arrow=True,
                                        css_classes=['view-menu'], valign=Gtk.Align.CENTER, visible=False,
                                        tooltip_text='Change view')
        bar.append(self.view_menu)
        hb.append(bar)
        menu = Gio.Menu()
        menu.append('Import Event File\u2026', 'win.import')
        menu.append('Keyboard Shortcuts', 'win.shortcuts')
        menu.append('Quit', 'app.quit')
        self.menu_btn = Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=menu, tooltip_text='Main menu',
                                       valign=Gtk.Align.CENTER, css_classes=['flat'])
        hb.append(self.menu_btn)
        hb.append(Gtk.WindowControls(side=Gtk.PackType.END))
        tv.add_top_bar(Gtk.WindowHandle(child=hb))
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.day_view = WeekView(self, 1)
        self.week_view = WeekView(self, 7)
        self.month_view = MonthView(self)
        self.schedule_view = ScheduleView(self)
        for name, w in (('day', self.day_view), ('week', self.week_view), ('month', self.month_view),
                        ('schedule', self.schedule_view)):
            self.stack.add_named(w, name)
        tv.set_content(self.stack)
        # breakpoints on the content pane itself (its width depends on whether the sidebar is shown)
        bin_ = Adw.BreakpointBin(width_request=340, height_request=300, child=tv)
        b1 = Adw.Breakpoint.new(Adw.BreakpointCondition.parse('max-width: 860sp'))
        b1.add_setter(self.view_toggle, 'visible', False)
        b1.add_setter(self.view_menu, 'visible', True)
        b1.connect('apply', lambda *_: self._set_short_title(True))
        b1.connect('unapply', lambda *_: self._set_short_title(False))
        bin_.add_breakpoint(b1)
        b2 = Adw.Breakpoint.new(Adw.BreakpointCondition.parse('max-width: 470sp'))
        b2.add_setter(self.view_toggle, 'visible', False)
        b2.add_setter(self.view_menu, 'visible', True)
        b2.add_setter(self.menu_btn, 'visible', False)
        b2.connect('apply', lambda *_: self._set_short_title(True))
        b2.connect('unapply', lambda *_: self._set_short_title(False))
        bin_.add_breakpoint(b2)
        self.split.set_content(bin_)

    def _set_short_title(self, short):
        self._short_title = short
        if short:
            self.title_label.add_css_class('narrow')
        else:
            self.title_label.remove_css_class('narrow')
        self.title_label.set_label(self._title())

    def _make_toggle(self):
        tg = Adw.ToggleGroup(css_classes=['view-toggle', 'round'], valign=Gtk.Align.CENTER)
        for v in VIEWS:
            tg.add(Adw.Toggle(name=v, label=VIEW_LABELS[v]))
        tg.set_active_name(self.view)
        tg.connect('notify::active-name', lambda g, *_: self.set_view(g.get_active_name()))
        return tg

    def _actions(self):
        def add(name, cb, ptype=None):
            a = Gio.SimpleAction.new(name, ptype)
            a.connect('activate', cb)
            self.add_action(a)
        add('view', lambda a, v: self.set_view(v.get_string()), GLib.VariantType('s'))
        add('today', lambda *_: self.go_today())
        add('prev', lambda *_: self.step(-1))
        add('next', lambda *_: self.step(1))
        add('new', lambda *_: self.open_editor(None))
        add('import', lambda *_: self._import_dialog())
        add('shortcuts', lambda *_: self._shortcuts())
        add('zoom-in', lambda *_: self.zoom_by(1.25))
        add('zoom-out', lambda *_: self.zoom_by(1 / 1.25))
        add('zoom-reset', lambda *_: self.zoom_by(None))
        sc = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        for trig, act, arg in (('d', 'win.view', 'day'), ('w', 'win.view', 'week'), ('m', 'win.view', 'month'),
                               ('a', 'win.view', 'schedule'), ('s', 'win.view', 'schedule'),
                               ('t', 'win.today', None), ('Left', 'win.prev', None), ('Right', 'win.next', None),
                               ('Page_Up', 'win.prev', None), ('Page_Down', 'win.next', None),
                               ('<Control>n', 'win.new', None), ('<Control>w', 'window.close', None),
                               ('<Control>equal', 'win.zoom-in', None), ('<Control>plus', 'win.zoom-in', None),
                               ('<Control>KP_Add', 'win.zoom-in', None), ('<Control>minus', 'win.zoom-out', None),
                               ('<Control>KP_Subtract', 'win.zoom-out', None),
                               ('<Control>0', 'win.zoom-reset', None), ('<Control>KP_0', 'win.zoom-reset', None)):
            act_obj = Gtk.NamedAction.new(act)
            s = Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(trig), action=act_obj)
            if arg:
                s.set_arguments(GLib.Variant('s', arg))
            sc.add_shortcut(s)
        self.add_controller(sc)

    # ------------------------------------------------------------------ sidebar content
    def _sources_changed(self):
        child = self.cal_lists.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.cal_lists.remove(child)
            child = nxt
        cals = self.store.sorted_calendars()
        groups = [('My calendars', [c for c in cals if c.writable]),
                  ('Other calendars', [c for c in cals if not c.writable])]
        for title, items in groups:
            if not items:
                continue
            self.cal_lists.append(Gtk.Label(label=title, xalign=0, css_classes=['rail-heading']))
            lb = Gtk.ListBox(css_classes=['navigation-sidebar', 'cal-list'], selection_mode=Gtk.SelectionMode.NONE)
            for c in items:
                lb.append(self._cal_row(c))
            self.cal_lists.append(lb)
        self._schedule_refresh()

    def _cal_row(self, c):
        row = Gtk.ListBoxRow(activatable=True)
        b = Gtk.Box(spacing=10)
        chk = Gtk.CheckButton(active=c.uid not in self.hidden, css_classes=['cal-check', cal_color_class(c.color)])
        chk.connect('toggled', lambda bt: self._toggle_cal(c, bt.get_active()))
        b.append(chk)
        name = c.name + (' · Tasks' if c.kind == 'tasks' and 'task' not in c.name.lower() and
                         not any('一' <= ch <= '鿿' for ch in c.name) else '')
        lbl = Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.END, hexpand=True,
                        tooltip_text=f'{c.name} — {c.group}' + ('' if c.writable else ' (read-only)'))
        b.append(lbl)
        if c.error:
            b.append(Gtk.Image(icon_name='dialog-warning-symbolic', tooltip_text=c.error))
        row.set_child(b)
        row.connect('activate', lambda *_: chk.set_active(not chk.get_active()))
        return row

    def _toggle_cal(self, c, visible):
        if visible:
            self.hidden.discard(c.uid)
        else:
            self.hidden.add(c.uid)
        save_state({'hidden_sources': sorted(self.hidden)})
        self.refresh()

    def _mini_picked(self, cal):
        if getattr(self, '_mini_lock', False):
            return
        g = cal.get_date()
        self.go_to(dt.date(g.get_year(), g.get_month(), g.get_day_of_month()))

    def _mark_mini(self):
        self.mini.clear_marks()
        a = day_start(self._mini_month)
        b = (a + dt.timedelta(days=32)).replace(day=1)
        for ev in self.store.events_between(a, b, self.hidden):
            d = max(ev.start, a)
            while d < min(ev.effective_end, b):
                self.mini.mark_day(d.day)
                d = day_start(d) + dt.timedelta(days=1)

    # ------------------------------------------------------------------ navigation
    def set_view(self, view, scroll=False):
        if view not in VIEWS:
            return
        changed = view != self.view
        self.view = view
        if self.view_toggle.get_active_name() != view:
            self.view_toggle.set_active_name(view)
        self.view_menu.set_label(VIEW_LABELS[view])
        self.stack.set_visible_child_name(view)
        save_state({'view': view})
        self.refresh()
        if (changed or scroll) and view in ('day', 'week'):
            self._scroll_default()

    def _scroll_default(self):
        v = self.day_view if self.view == 'day' else self.week_view
        now = dt.datetime.now()
        if self.date == now.date() or (self.view == 'week' and self._week_days()[0] <= now.date() <=
                                       self._week_days()[-1]):
            v.scroll_to_minutes(max(0, now.hour * 60 + now.minute - 60))
        else:
            v.scroll_to_minutes(8 * 60)

    def go_to(self, date, view=None):
        if isinstance(date, dt.datetime):
            date = date.date()
        self.date = date
        if view and view != self.view:
            self.set_view(view)
        else:
            self.refresh()
        if self.view in ('day', 'week'):
            self._scroll_default()

    def go_today(self):
        self.go_to(dt.date.today())

    def step(self, n):
        d = self.date
        if self.view == 'day':
            d += dt.timedelta(days=n)
        elif self.view == 'week' or self.view == 'schedule':
            d += dt.timedelta(days=7 * n)
        else:
            m = d.month - 1 + n
            y = d.year + m // 12
            d = dt.date(y, m % 12 + 1, 1)
        self.go_to(d)

    def zoom_by(self, factor):
        from rp_views import ZOOM
        if self.view not in ('day', 'week'):
            return
        v = self.day_view if self.view == 'day' else self.week_view
        v.zoom_to(ZOOM.DEFAULT if factor is None else ZOOM.hh * factor, None)

    def _week_days(self):
        ws = week_start(self.date, self.first_wd)
        return [ws + dt.timedelta(days=i) for i in range(7)]

    def _month_days(self):
        first = self.date.replace(day=1)
        ws = week_start(first, self.first_wd)
        nxt = (first + dt.timedelta(days=32)).replace(day=1)
        days = []
        d = ws
        while d < nxt or len(days) % 7:
            days.append(d)
            d += dt.timedelta(days=1)
        return days

    def current_range(self):
        if self.view == 'day':
            return [self.date]
        if self.view == 'week':
            return self._week_days()
        if self.view == 'month':
            return self._month_days()
        return [self.date + dt.timedelta(days=i) for i in range(35)]

    def _title(self):
        if getattr(self, '_short_title', False):
            if self.view == 'day':
                return f'{self.date:%a} {self.date.day} {self.date:%b}'
            d = self._week_days()[0] if self.view == 'week' else self.date
            return f'{d:%b} {d.year}'
        if self.view == 'day':
            d = self.date
            return f'{d:%a}, {d.day} {d:%B} {d.year}'
        if self.view == 'week':
            days = self._week_days()
            a, b = days[0], days[-1]
            if a.month == b.month:
                return f'{a:%B} {a.year}'
            if a.year == b.year:
                return f'{a:%b} – {b:%b} {b.year}'
            return f'{a:%b} {a.year} – {b:%b} {b.year}'
        return f'{self.date:%B} {self.date.year}'

    # ------------------------------------------------------------------ data -> views
    def _schedule_refresh(self):
        if self._refresh_pending:
            return
        self._refresh_pending = GLib.timeout_add(60, self._refresh_idle)

    def _refresh_idle(self):
        self._refresh_pending = 0
        self.refresh()
        return False

    def refresh(self):
        days = self.current_range()
        a, b = day_start(days[0]), day_start(days[-1]) + dt.timedelta(days=1)
        self.store.ensure_range(a, b)
        evs = self.store.events_between(a, b, self.hidden)
        self.title_label.set_label(self._title())
        if self.view == 'day':
            self.day_view.set_data(days, evs)
        elif self.view == 'week':
            self.week_view.set_data(days, evs)
        elif self.view == 'month':
            self.month_view.set_data(self.date.replace(day=1), days, evs, self.first_wd)
        else:
            self.schedule_view.set_data(day_start(min(self.date, dt.date.today()) if self.date <= dt.date.today()
                                                  else self.date), evs, self.store.tasks(self.hidden),
                                        self.app.active_reminders() if self.date <= dt.date.today() else [])
        self._mini_show(self.date.replace(day=1))

    def _on_tick(self):
        if self.view in ('day', 'week'):
            (self.day_view if self.view == 'day' else self.week_view).tick()
        elif self.view == 'schedule':
            self.refresh()
        return True

    def current_view_widget(self):
        return {'day': self.day_view, 'week': self.week_view, 'month': self.month_view,
                'schedule': self.schedule_view}[self.view]

    # ------------------------------------------------------------------ owner API used by views
    def can_create(self):
        return bool(self.store.writable_calendars())

    def default_calendar_index(self, cals):
        st = load_state().get('default_calendar')
        for i, c in enumerate(cals):
            if c.uid == st:
                return i
        for i, c in enumerate(cals):
            if c.group_order == 0:
                return i
        return 0

    def quick_popover_open(self):
        return self.quick is not None and self.quick.get_visible()

    def _close_popovers(self):
        if self.popover is not None:
            self.popover.popdown()
            self.popover = None

    def show_event_popover(self, ev, widget, rect):
        self._close_popovers()
        self.selected_key = ev.key
        reminder = self.app.reminder_for(ev)
        pop = EventCard(self, ev, reminder)
        pop.set_parent(widget)
        if rect is not None:
            r = Gdk.Rectangle()
            r.x, r.y, r.width, r.height = int(rect[0]), int(rect[1]), max(1, int(rect[2])), max(1, int(rect[3]))
            pop.set_pointing_to(r)
        pop.set_position(self._side_for(widget, rect) if self.view in ('day', 'week', 'month')
                         else Gtk.PositionType.BOTTOM)
        pop.connect('closed', lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
        self.popover = pop
        pop.popup()

    def _side_for(self, widget, rect):
        """Open cards towards the side with more room (Google-style), so they stay inside the window."""
        from gi.repository import Graphene
        try:
            ok, pt = widget.compute_point(self, Graphene.Point().init(rect[0], rect[1]))
            x0 = pt.x if ok else 0
        except Exception:
            x0 = 0
        W = self.get_width()
        right_room = W - (x0 + rect[2])
        if right_room >= 400:
            return Gtk.PositionType.RIGHT
        if x0 >= 400:
            return Gtk.PositionType.LEFT
        return Gtk.PositionType.BOTTOM

    def quick_create(self, start, end, all_day, widget, rect):
        if not self.can_create():
            self.toast('No writable calendar available')
            return
        self._close_popovers()
        self._qc_target = widget
        qc = QuickCreate(self, start, end, all_day)
        qc.set_parent(widget)
        r = Gdk.Rectangle()
        r.x, r.y, r.width, r.height = int(rect[0]), int(rect[1]), max(1, int(rect[2])), max(1, int(rect[3]))
        qc.set_pointing_to(r)
        qc.set_position(self._side_for(widget, rect))
        self.quick = qc
        qc.popup()
        qc.entry.grab_focus()

    def on_quick_closed(self):
        qc = self.quick
        if qc is not None:
            GLib.idle_add(lambda: (qc.unparent(), False)[1])
        self.quick = None
        for v in (self.day_view, self.week_view):
            v.grid.clear_ghost()

    def move_event(self, ev, start, end):
        f = dict(start=start, end=end, all_day=ev.all_day)
        self.save_event(ev, f, lambda ok, err: None)

    def edit_event(self, ev):
        self._close_popovers()
        if ev.kind != 'event':
            return
        if not ev.writable:
            self.toast(f'“{ellip(ev.cal.name, 30)}” is read-only')
            return
        self.open_editor(ev)

    def open_editor(self, ev, prefill=None, title=None):
        self._close_popovers()
        if ev is None and not self.can_create():
            self.toast('No writable calendar available')
            return
        ed = EventEditor(self, ev, prefill, title)
        ed.present(self)
        self.editor = ed
        return ed

    # ------------------------------------------------------------------ writes
    def _report(self, what, cb=None):
        def done(ok, err):
            if ok:
                self.toast(what)
            else:
                self.toast(f'Could not save: {err}', 8)
            self.store.emit('changed')
            if cb:
                cb(ok, err)
        return done

    def create_event(self, f, cb=None):
        cal = f.get('calendar')
        if not cal:
            return self.toast('No writable calendar available')
        save_state({'default_calendar': cal})
        self.store.create_event(cal, f, self._report('Event created', cb))

    def ask_scope(self, verb, parent, cb):
        dlg = Adw.AlertDialog(heading=f'{verb} Repeating Event?',
                              body='This event is part of a series.')
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('all', 'All Events')
        dlg.add_response('this', 'Only This Event')
        dlg.set_response_appearance('this', Adw.ResponseAppearance.SUGGESTED)
        if verb == 'Delete':
            dlg.set_response_appearance('all', Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.set_response_appearance('this', Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response('this')
        dlg.set_close_response('cancel')
        dlg.connect('response', lambda _d, r: cb(r if r != 'cancel' else None))
        dlg.present(parent or self)

    def save_event(self, ev, f, cb, parent=None):
        def go(scope):
            if scope is None:
                if cb:
                    cb(False, 'Cancelled') if parent is None else None
                    if parent is not None:
                        parent.save_btn.set_sensitive(True)
                self.refresh()
                return
            self.store.modify_event(ev, f, scope, self._report('Event saved', cb))
        if ev.recurring:
            self.ask_scope('Save', parent, go)
        else:
            go('all')

    def delete_event(self, ev):
        def go(scope):
            if scope:
                self.store.delete_event(ev, scope, self._report('Event deleted'))
        if ev.recurring:
            self.ask_scope('Delete', None, go)
        else:
            dlg = Adw.AlertDialog(heading='Delete Event?', body=f'“{ellip(ev.summary, 60)}” will be '
                                  f'removed from {ev.cal.name}.')
            dlg.add_response('cancel', 'Cancel')
            dlg.add_response('delete', 'Delete')
            dlg.set_response_appearance('delete', Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.set_close_response('cancel')
            dlg.connect('response', lambda _d, r: go('all' if r == 'delete' else None))
            dlg.present(self)

    def toggle_task(self, t, done):
        def after(ok, err):
            if ok and done:
                toast = Adw.Toast(title=f'Completed “{ellip(t.summary, 40)}”', timeout=5,
                                  button_label='Undo')
                toast.connect('button-clicked', lambda *_: self.store.set_task_done(t, False, lambda *_: None))
                self.toasts.add_toast(toast)
            elif not ok:
                self.toast(f'Could not update task: {err}', 8)
        self.store.set_task_done(t, done, after)

    # ------------------------------------------------------------------ open helpers (actions/contract)
    def reveal_event(self, ev, popover=True):
        if ev.kind == 'task':
            self.go_to(dt.date.today(), 'schedule')
            return
        self.go_to(ev.start.date(), 'day' if self.view not in ('day', 'week') else self.view)
        v = self.current_view_widget()
        if hasattr(v, 'scroll_to_minutes') and not ev.all_day:
            v.scroll_to_minutes(ev.start.hour * 60 + ev.start.minute, center=True)
        v.select(ev.key)

        def pop():
            w, rect = v.find_rect(ev)
            if w is not None and popover:
                self.show_event_popover(ev, w, rect)
            return False
        GLib.timeout_add(350, pop)

    def toast(self, text, timeout=3):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=timeout))

    def _import_dialog(self):
        fd = Gtk.FileDialog(title='Import Event')
        flt = Gtk.FileFilter(name='Calendar files')
        flt.add_mime_type('text/calendar')
        flt.add_suffix('ics')
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(flt)
        fd.set_filters(store)
        fd.open(self, None, lambda d, res: self._import_done(d, res))

    def _import_done(self, d, res):
        try:
            f = d.open_finish(res)
        except GLib.Error:
            return
        self.app.import_ics(f)

    def _shortcuts(self):
        dlg = Adw.ShortcutsDialog()
        sec = Adw.ShortcutsSection(title='Calendar')
        for acc, title in (('d', 'Day view'), ('w', 'Week view'), ('m', 'Month view'), ('a', 'Schedule view'),
                           ('t', 'Go to today'), ('Left', 'Previous'), ('Right', 'Next'),
                           ('<Control>n', 'New event'), ('<Control>equal', 'Zoom in (time axis)'),
                           ('<Control>minus', 'Zoom out (time axis)'), ('<Control>0', 'Reset zoom'),
                           ('<Control>w', 'Close window')):
            sec.add(Adw.ShortcutsItem(title=title, accelerator=acc))
        dlg.add(sec)
        dlg.present(self)

    def _on_close(self, *_):
        w, h = self.get_default_size()
        save_state({'width': w, 'height': h, 'maximized': self.is_maximized(), 'view': self.view})
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        for hid in self.store_handlers:
            self.store.disconnect(hid)
        self.store_handlers = []
        self.app.window = None
        return False


def GObject_BIDIR():
    from gi.repository import GObject
    return GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE


def GObject_INVERT():
    from gi.repository import GObject
    return GObject.BindingFlags.INVERT_BOOLEAN | GObject.BindingFlags.SYNC_CREATE
