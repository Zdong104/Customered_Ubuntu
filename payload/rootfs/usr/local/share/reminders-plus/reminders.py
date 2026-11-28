#!/usr/bin/python3
"""Calendar (app id io.github.zdong104.RemindersPlus) -- libadwaita calendar on evolution-data-server that also
replaces evolution-alarm-notify (reminder notifications).

Forwarded to the running instance:
  reminders-plus [--date YYYY-MM-DD] [--event '<source-uid>\\n<uid>\\n<rid>\\n<YYYY-MM-DD>'] [FILE.ics ...]
  reminders-plus --background            start without a window (autostart / D-Bus activation)
Local-only:
  --list                                 print active reminders (read-only) and exit
  --demo                                 fake data, nothing touches EDS
  --screenshot PATH [--dark|--light] [--width W --height H] [--view day|week|month|schedule]
               [--date D] [--editor] [--popover TITLE] [--quick] [--real]
App actions (org.freedesktop.Application.ActivateAction on the app's object path):
  open-date (s 'YYYY-MM-DD'), open-event (s contract string above), show-reminder (s reminder key),
  dismiss (s reminder key), join (s reminder key), new-event, quit
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import datetime as dt  # noqa: E402

import gi  # noqa: E402
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('Gdk', '4.0')
gi.require_version('Gsk', '4.0')
gi.require_version('Graphene', '1.0')
from gi.repository import GLib, Gio, Gdk, Gtk, Gsk, Graphene, Adw  # noqa: E402

import rp_util  # noqa: E402
from rp_util import log, fmt_clock, APP_ID  # noqa: E402
import rp_model  # noqa: E402

APP_DIR = os.path.dirname(os.path.abspath(__file__))
EDS_SCHEMA = 'org.gnome.evolution-data-server.calendar'


def notif_id(key):
    return 'reminder-' + GLib.compute_checksum_for_string(GLib.ChecksumType.SHA1, key, -1)[:16]


def play_sound(path=None):
    exe = GLib.find_program_in_path('canberra-gtk-play')
    if not exe:
        return
    args = [exe, '-f', path] if path and os.path.exists(path) else [exe, '-i', 'alarm-clock-elapsed']
    try:
        Gio.Subprocess.new(args + ['-d', 'Reminder'],
                           Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE)
    except GLib.Error:
        pass


def parse_forwarded(args):
    p = argparse.ArgumentParser(prog='reminders-plus', add_help=False)
    p.add_argument('--date')
    p.add_argument('--event')
    p.add_argument('--background', action='store_true')
    p.add_argument('files', nargs='*')
    o, _rest = p.parse_known_args(args)
    return o


class CalendarApp(Adw.Application):
    def __init__(self, opts):
        self.opts = opts
        flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE | Gio.ApplicationFlags.HANDLES_OPEN
        if opts.demo or opts.screenshot:
            flags |= Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=APP_ID, flags=flags)
        self.window = None
        self.store = None
        self.reminders = None
        self.notified = set()
        self.dismissing = set()
        self.settings = None
        self.pending_open = None

    def setting(self, key, default=True):
        try:
            return self.settings.get_boolean(key)
        except Exception:
            return default

    # ------------------------------------------------------------------ lifecycle
    def do_startup(self):
        Adw.Application.do_startup(self)
        GLib.set_application_name('Calendar')
        prov = Gtk.CssProvider()
        prov.load_from_path(os.path.join(APP_DIR, 'style.css'))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        try:
            self.settings = Gio.Settings.new(EDS_SCHEMA)
        except Exception:
            self.settings = None
        if self.opts.demo or (self.opts.screenshot and not self.opts.real):
            self.store = rp_model.DemoStore(empty=self.opts.empty)
            self.reminders = rp_model.DemoReminderBackend(self.store)
        else:
            self.store = rp_model.EdsStore()
            timers = not self.opts.screenshot and os.environ.get('REMINDERS_PLUS_NO_TIMERS') != '1'
            self.reminders = rp_model.ReminderBackend(self.store.registry, self.store.zone, timers=timers)
        self.reminders.connect('changed', self._on_reminders_changed)
        self.reminders.connect('triggered', self._on_triggered)

        for name, cb in (('show-reminder', self._act_show), ('dismiss', self._act_dismiss),
                         ('join', self._act_join), ('open-date', self._act_open_date),
                         ('open-event', self._act_open_event)):
            a = Gio.SimpleAction.new(name, GLib.VariantType('s'))
            a.connect('activate', cb)
            self.add_action(a)
        for name, cb in (('new-event', lambda *_: self.present_window().open_editor(None)),
                         ('quit', lambda *_: self.quit())):
            a = Gio.SimpleAction.new(name, None)
            a.connect('activate', cb)
            self.add_action(a)
        self.set_accels_for_action('app.quit', ['<Control>q'])

        if not (self.opts.demo or self.opts.screenshot):
            self.hold()
            self._own_legacy_name()
            GLib.timeout_add_seconds(3, lambda: (self.sweep('startup'), False)[1])
            GLib.timeout_add_seconds(60, lambda: (self.sweep('tick'), True)[1])

    # --- Legacy shim -------------------------------------------------------
    # Notifications posted earlier by the stock evolution-alarm-notify stay in GNOME's notification list.
    # Clicking one makes gnome-shell call org.freedesktop.Application on the bus name below; we own that
    # name too and open our window for any call.
    LEGACY_NAME = 'org.gnome.Evolution-alarm-notify'
    LEGACY_PATH = '/org/gnome/Evolution_alarm_notify'
    LEGACY_XML = '''<node><interface name="org.freedesktop.Application">
      <method name="Activate"><arg type="a{sv}" direction="in"/></method>
      <method name="Open"><arg type="as" direction="in"/><arg type="a{sv}" direction="in"/></method>
      <method name="ActivateAction"><arg type="s" direction="in"/><arg type="av" direction="in"/>
        <arg type="a{sv}" direction="in"/></method>
    </interface></node>'''

    def _own_legacy_name(self):
        info = Gio.DBusNodeInfo.new_for_xml(self.LEGACY_XML).interfaces[0]

        def on_bus(conn, _name):
            try:
                conn.register_object(self.LEGACY_PATH, info, self._legacy_call, None, None)
            except Exception as e:
                log(f'legacy shim register failed: {e}')

        Gio.bus_own_name(Gio.BusType.SESSION, self.LEGACY_NAME,
                         Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT | Gio.BusNameOwnerFlags.REPLACE,
                         on_bus, lambda *_: log('legacy shim: name acquired'),
                         lambda *_: log('legacy shim: name lost'))

    def _legacy_call(self, conn, sender, path, iface, method, params, invocation):
        log(f'legacy shim: {method} {params.unpack()[:2] if method != "Activate" else ""}')
        platform = params.unpack()[-1] or {}
        token = platform.get('activation-token') or platform.get('desktop-startup-id')
        invocation.return_value(None)
        GLib.idle_add(lambda: (self.open_plain(token), False)[1])

    def do_activate(self):
        if self.opts.screenshot:
            self.present_window()
        else:
            self.open_plain()

    def open_plain(self, token=None):
        """A plain launch shows today (in the last used view)."""
        w = self.present_window(token)
        w.go_today()
        return w

    def do_command_line(self, cl):
        if self.opts.screenshot or self.opts.demo:
            self.activate()
            return 0
        args = [a for a in cl.get_arguments()[1:]]
        o = parse_forwarded(args)
        platform = cl.get_platform_data().unpack() if cl.get_platform_data() else {}
        token = platform.get('activation-token') or platform.get('desktop-startup-id')
        log(f'command line: {args}')
        if o.background and not (o.date or o.event or o.files):
            return 0
        if o.event:
            self.open_event(o.event, token)
        elif o.date:
            self.open_date(o.date, token)
        elif o.files:
            for f in o.files:
                self.import_ics(cl.create_file_for_arg(f), token)
        else:
            self.open_plain(token)
        return 0

    def do_open(self, files, n_files, hint):
        for f in files:
            self.import_ics(f)

    def present_window(self, token=None, view=None):
        if self.window is None:
            from rp_window import CalendarWindow
            self.window = CalendarWindow(self)
        if token:
            self.window.set_startup_id(token)
        self.window.present()
        w = self.window
        log(f'window presented token={"yes" if token else "no"}')
        GLib.timeout_add(800, lambda: (log(f'window state mapped={w.get_mapped()} active={w.is_active()} '
                                           f'view={w.view} date={w.date}'), False)[1])
        return self.window

    # ------------------------------------------------------------------ open contract
    def open_date(self, s, token=None):
        try:
            d = dt.date.fromisoformat(s.strip())
        except ValueError:
            log(f'open-date: bad date {s!r}')
            d = dt.date.today()
        w = self.present_window(token)
        w.go_to(d, 'day' if w.view not in ('day', 'week') else w.view)
        log(f'open-date {d}')

    def open_event(self, s, token=None, start_ts=None, retry=False):
        parts = (s.split('\n') + ['', '', '', ''])[:4]
        src, uid, rid, date_s = parts
        try:
            d = dt.date.fromisoformat(date_s) if date_s else None
        except ValueError:
            d = None
        w = self.window if retry and self.window else self.present_window(token)
        if retry and self.window is None:
            return
        if d:
            day = rp_util.day_start(d)
            self.store.ensure_range(day, day + dt.timedelta(days=1))
        ev = self.store.find(src, uid, rid or None, d, start_ts)
        if ev is None:
            # the calendar may still be connecting: retry briefly before falling back to the date
            tries = getattr(self, '_open_tries', 0)
            if tries < 6 and not self.store.is_demo:
                self._open_tries = tries + 1
                GLib.timeout_add(500, lambda: (self.open_event(s, None, start_ts, retry=True), False)[1])
                return
            self._open_tries = 0
            log(f'open-event: not found {parts!r}, falling back to date')
            w.go_to(d or dt.date.today(), 'day')
            return
        self._open_tries = 0
        log(f'open-event: {ev.summary!r} {ev.start}')
        w.reveal_event(ev)

    def open_reminder(self, r):
        self.open_event(r.contract_string(), start_ts=int(r.start.timestamp()))

    def import_ics(self, gfile, token=None):
        gi.require_version('ICalGLib', '3.0')
        from gi.repository import ICalGLib as I
        try:
            ok, data, _etag = gfile.load_contents(None)
            ic = I.Component.new_from_string(data.decode('utf-8', 'replace'))
            if ic is None:
                raise ValueError('not an iCalendar file')
            ev = ic if ic.isa() == I.ComponentKind.VEVENT_COMPONENT else \
                ic.get_first_component(I.ComponentKind.VEVENT_COMPONENT)
            if ev is None:
                raise ValueError('no event in file')
            zone = I.Timezone.get_builtin_timezone(rp_util.local_tz_name() or 'UTC')

            def conv(t, prop_kind):
                p = ev.get_first_property(prop_kind)
                if t is None or t.is_null_time():
                    return None, False
                if not t.is_date() and t.get_timezone() is None and not t.is_utc() and p is not None:
                    tzid = p.get_parameter_as_string('TZID')
                    if tzid:
                        z = I.Timezone.get_builtin_timezone('/'.join(tzid.split('/')[-2:])) or \
                            I.Timezone.get_builtin_timezone(tzid)
                        if z:
                            return dt.datetime.fromtimestamp(t.as_timet_with_zone(z)), False
                return rp_model.itime_to_dt(t, zone) if rp_model.I else (None, False)
            rp_model.require_eds()
            s, ad = conv(ev.get_dtstart(), I.PropertyKind.DTSTART_PROPERTY)
            e, _ = conv(ev.get_dtend(), I.PropertyKind.DTEND_PROPERTY)
            if s is None:
                raise ValueError('event has no start time')
            if e is None or e <= s:
                e = s + (dt.timedelta(days=1) if ad else dt.timedelta(hours=1))
            pre = dict(summary=ev.get_summary() or '', start=s, end=e, all_day=ad,
                       location=ev.get_location() or '', notes=ev.get_description() or '', reminder=None)
            w = self.present_window(token)
            w.go_to(s.date())
            w.open_editor(None, prefill=pre, title='Import Event')
        except Exception as e:
            log(f'import failed: {e}')
            w = self.present_window(token)
            w.toast(f'Could not open {gfile.get_basename()}: {e}', 8)

    # ------------------------------------------------------------------ reminders
    def active_reminders(self):
        now = dt.datetime.now()
        out = [r for r in self.reminders.list() if not r.snoozed_until and not r.event_ended(now)]
        out.sort(key=lambda r: r.start)
        return out

    def reminder_for(self, ev):
        now = dt.datetime.now()
        for r in self.reminders.list():
            if r.snoozed_until or r.event_ended(now):
                continue
            if r.source_uid == ev.cal.uid and r.uid == ev.uid and \
                    int(r.start.timestamp()) == int(ev.start.timestamp()):
                return r
        return None

    def sweep(self, why):
        """Events are not tasks: a reminder whose event has ended is acknowledged automatically."""
        now = dt.datetime.now()
        for r in self.reminders.list():
            if r.event_ended(now) and r.key not in self.dismissing:
                self.dismissing.add(r.key)
                log(f'auto-dismiss ({why}): {r.summary!r} {r.start:%Y-%m-%d %H:%M}-{r.end:%H:%M} '
                    f'{"snoozed" if r.snoozed_until else "past"}')
                self._withdraw(r.key)
                self.reminders.dismiss(r)
        return False

    def _withdraw(self, key):
        if key in self.notified:
            self.withdraw_notification(notif_id(key))
            self.notified.discard(key)

    def dismiss_reminder(self, r):
        self._withdraw(r.key)
        self.reminders.dismiss(r)

    def _on_reminders_changed(self, *_):
        live = {r.key for r in self.active_reminders()}
        for key in list(self.notified):
            if key not in live:
                self._withdraw(key)
        GLib.idle_add(lambda: (self.sweep('changed'), False)[1])
        if self.window:
            self.window._schedule_refresh()

    def _on_triggered(self, _b, reminders, snoozed):
        try:
            now = dt.datetime.now()
            for r in reminders:
                if r.event_ended(now):
                    log(f'triggered after the event ended, auto-dismiss: {r.summary!r}')
                    self.dismissing.add(r.key)
                    self.reminders.dismiss(r)
                    continue
                if r.action == 'audio':
                    if self.setting('notify-enable-audio'):
                        play_sound(r.sound_file)
                    continue
                if r.action in ('email', 'procedure'):
                    log(f'skip {r.action} reminder {r.summary!r}')
                    continue
                if self.setting('notify-enable-display'):
                    self.notify_reminder(r, now)
            if self.window:
                self.window._schedule_refresh()
        except Exception:
            import traceback
            log('triggered handler failed:\n' + traceback.format_exc())

    def notify_reminder(self, r, now=None):
        now = now or dt.datetime.now()
        n = Gio.Notification.new(r.summary)
        parts = [r.status(now)[1]]
        if not r.all_day:
            parts.append(f'{fmt_clock(r.start)} – {fmt_clock(r.end)}' if r.end > r.start else fmt_clock(r.start))
        if r.location and r.location != r.meeting_url:
            parts.append(r.location)
        n.set_body(' · '.join(parts))
        n.set_priority(Gio.NotificationPriority.HIGH)
        try:
            n.set_category('x-gnome.calendar')
        except Exception:
            pass
        target = GLib.Variant('s', r.key)
        n.set_default_action_and_target('app.show-reminder', target)
        if r.meeting_url:
            n.add_button_with_target('Join', 'app.join', target)
        n.add_button_with_target('Dismiss', 'app.dismiss', target)
        self.send_notification(notif_id(r.key), n)
        self.notified.add(r.key)
        log(f'notification sent {notif_id(r.key)} {r.summary!r}')

    def _find_reminder(self, key):
        for r in self.reminders.list():
            if r.key == key:
                return r
        return None

    def _act_show(self, _a, v):
        log(f'action show-reminder {v.get_string()}')
        r = self._find_reminder(v.get_string())
        if r:
            self.open_reminder(r)
        else:
            parts = v.get_string().split('|')
            if len(parts) >= 5:
                d = dt.datetime.fromtimestamp(int(parts[4])).date().isoformat()
                self.open_event(f'{parts[0]}\n{parts[1]}\n{parts[2]}\n{d}', start_ts=int(parts[4]))
            else:
                self.present_window()

    def _act_dismiss(self, _a, v):
        log(f'action dismiss {v.get_string()}')
        r = self._find_reminder(v.get_string())
        if r:
            self.dismiss_reminder(r)
        else:
            self.withdraw_notification(notif_id(v.get_string()))

    def _act_join(self, _a, v):
        r = self._find_reminder(v.get_string())
        if r and r.meeting_url:
            self.open_uri(r.meeting_url)

    def _act_open_date(self, _a, v):
        log(f'action open-date {v.get_string()!r}')
        self.open_date(v.get_string())

    def _act_open_event(self, _a, v):
        log(f'action open-event {v.get_string()!r}')
        self.open_event(v.get_string())

    def open_uri(self, uri):
        Gtk.UriLauncher.new(uri).launch(self.window, None, None)


# --------------------------------------------------------------------------- screenshot / list

def take_screenshot(app, opts):
    sm = Adw.StyleManager.get_default()
    if opts.dark:
        sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    elif opts.light:
        sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    try:
        Gtk.Settings.get_default().set_property('gtk-font-name',
                                                Gio.Settings.new('org.gnome.desktop.interface')
                                                .get_string('font-name'))
    except Exception:
        pass
    win = app.present_window()
    if opts.width and opts.height:
        win.unmaximize()
        win.set_default_size(opts.width, opts.height)
    if opts.view:
        win.set_view(opts.view)
    if opts.no_sidebar:
        win.sidebar_btn.set_active(False)
    if opts.date:
        win.go_to(dt.date.fromisoformat(opts.date))
    if opts.view in ('day', 'week'):
        GLib.timeout_add(300, lambda: (win.current_view_widget().scroll_to_minutes(
            int(opts.scroll_hour * 60) if opts.scroll_hour is not None else
            max(0, dt.datetime.now().hour * 60 - 60)), False)[1])
    if opts.zoom or opts.zoom_test:
        def zoom():
            from rp_views import ZOOM, PAD
            v = win.current_view_widget()
            adj = v.scroller.get_vadjustment()
            if opts.zoom:
                target = {'min': 1.0, 'max': ZOOM.MAX, 'default': ZOOM.DEFAULT}.get(opts.zoom)
                v.zoom_to(float(opts.zoom) if target is None else target, None)
                if opts.scroll_hour is not None:
                    GLib.timeout_add(200, lambda: (v.scroll_to_minutes(int(opts.scroll_hour * 60)), False)[1])
            if opts.zoom_test:
                g = v.grid
                anchor_vy = 300.0
                y0 = adj.get_value() + anchor_vy
                t0 = g.min_of(y0)
                print(f'zoom-test before: hh={ZOOM.hh:.1f} scroll={adj.get_value():.1f} anchor_vy={anchor_vy} '
                      f'time={int(t0 // 60):02d}:{t0 % 60:05.2f}')
                # simulate GestureZoom: begin + a stream of scale-changed values (pinch out, then in)
                g._zoom_base, g._zoom_anchor_vy = ZOOM.hh, anchor_vy
                for sc in (1.05, 1.2, 1.5, 2.0, 2.8, 3.6, 3.1, 2.4):
                    g._zoom_scale(None, sc)
                    y1 = adj.get_value() + anchor_vy
                    t1 = g.min_of(y1)
                    err_px = (t1 - t0) / 60 * ZOOM.hh
                    print(f'  scale {sc:4.2f}: hh={ZOOM.hh:6.1f} scroll={adj.get_value():7.1f} '
                          f'time={int(t1 // 60):02d}:{t1 % 60:05.2f} error={err_px:+.3f}px')
                def after():
                    y1 = adj.get_value() + anchor_vy
                    t1 = g.min_of(y1)
                    print(f'zoom-test after layout: hh={ZOOM.hh:.1f} scroll={adj.get_value():.1f} '
                          f'time={int(t1 // 60):02d}:{t1 % 60:05.2f} error={(t1 - t0) / 60 * ZOOM.hh:+.3f}px')
                    return False
                GLib.timeout_add(400, after)
            return False
        GLib.timeout_add(900, zoom)
    if opts.popover:
        def pop():
            for ev in app.store.events_between(rp_util.day_start(win.current_range()[0]),
                                               rp_util.day_start(win.current_range()[-1]) + dt.timedelta(days=1)):
                if opts.popover.lower() in ev.summary.lower():
                    v = win.current_view_widget()
                    w, rect = v.find_rect(ev)
                    if w is not None:
                        v.select(ev.key)
                        win.show_event_popover(ev, w, rect)
                    break
            return False
        GLib.timeout_add(700, pop)
    if opts.editor:
        def ed():
            evs = [e for e in app.store.events_between(rp_util.day_start(dt.date.today()),
                                                       rp_util.day_start(dt.date.today()) + dt.timedelta(days=14))
                   if 'project review' in e.summary.lower() and e.writable]
            win.open_editor(evs[0] if evs and opts.editor_edit else None)
            return False
        GLib.timeout_add(500, ed)
    if opts.quick:
        def qc():
            v = win.current_view_widget()
            if hasattr(v, 'grid'):
                g = v.grid
                di = min(len(g.days) - 1, 3 if len(g.days) > 3 else 0)
                g.ghost = (di, 15 * 60, 16 * 60)
                g.queue_draw()
                a = rp_util.day_start(g.days[di])
                win.quick_create(a + dt.timedelta(hours=15), a + dt.timedelta(hours=16), False, g, g._ghost_rect())
            return False
        GLib.timeout_add(700, qc)

    def shoot():
        w, h = win.get_width(), win.get_height()
        snap = Gtk.Snapshot()
        Gtk.WidgetPaintable.new(win).snapshot(snap, w, h)
        # composite popovers (separate surfaces) at their on-screen position
        for pop in (win.popover, win.quick):
            if pop is not None and pop.get_visible() and pop.get_surface() is not None:
                surf = pop.get_surface()
                px, py = surf.get_position_x(), surf.get_position_y()
                wx, wy = win.get_surface_transform()
                ptx, pty = pop.get_surface_transform()
                snap.save()
                snap.translate(Graphene.Point().init(px + ptx - wx, py + pty - wy))
                Gtk.WidgetPaintable.new(pop).snapshot(snap, pop.get_width(), pop.get_height())
                snap.restore()
        node = snap.to_node()
        k = opts.scale
        if k != 1:
            node = Gsk.TransformNode.new(node, Gsk.Transform.new().scale(k, k))
        renderer = Gsk.CairoRenderer()
        renderer.realize_for_display(Gdk.Display.get_default())
        tex = renderer.render_texture(node, Graphene.Rect().init(0, 0, w * k, h * k))
        renderer.unrealize()
        tex.save_to_png(opts.screenshot)
        print(f'saved {opts.screenshot} ({w}x{h})')
        app.quit()
        return False
    GLib.timeout_add(opts.delay, shoot)


def run_list():
    rp_model.require_eds()
    store = rp_model.EdsStore()
    rb = rp_model.ReminderBackend(store.registry, store.zone, timers=False)
    loop = GLib.MainLoop()
    GLib.timeout_add(2500, loop.quit)
    loop.run()
    now = dt.datetime.now()
    items = sorted(rb.list(), key=lambda r: r.start)
    act = [r for r in items if not r.event_ended(now)]
    ended = [r for r in items if r.event_ended(now)]
    print(f'{len(items)} reminder(s) in the watcher store (read-only):')
    for r in act:
        cls, text = r.status(now)
        print(f'  [active ] {r.summary[:56]:56}  {r.start:%a %d %b %H:%M}  {text}'
              f'{"  (snoozed)" if r.snoozed_until else ""}')
    for r in ended:
        print(f'  [ended  ] {r.summary[:56]:56}  {r.start:%a %d %b %H:%M}  -> auto-dismissed by the running app')
    evs = store.events_between(now, now + dt.timedelta(days=7))
    print(f'{len(evs)} event(s) in the next 7 days across {len(store.clients)} connected calendar(s); '
          f'{len(store.tasks())} open task(s)')
    return 0


def fake_clock(when):
    import datetime as _d
    real_dt, real_date = _d.datetime, _d.date
    offset = when - real_dt.now()

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt.now(tz) + offset

    class FakeDate(real_date):
        @classmethod
        def today(cls):
            return (real_dt.now() + offset).date()
    _d.datetime, _d.date = FakeDT, FakeDate


def main(argv):
    p = argparse.ArgumentParser(prog='reminders-plus', add_help=True)
    p.add_argument('--demo', action='store_true')
    p.add_argument('--list', action='store_true')
    p.add_argument('--screenshot', metavar='PATH')
    p.add_argument('--dark', action='store_true')
    p.add_argument('--light', action='store_true')
    p.add_argument('--width', type=int)
    p.add_argument('--height', type=int)
    p.add_argument('--view', choices=['day', 'week', 'month', 'schedule'])
    p.add_argument('--editor', action='store_true')
    p.add_argument('--editor-edit', action='store_true')
    p.add_argument('--popover', metavar='TITLE')
    p.add_argument('--quick', action='store_true')
    p.add_argument('--empty', action='store_true')
    p.add_argument('--real', action='store_true')
    p.add_argument('--scroll-hour', type=float)
    p.add_argument('--delay', type=int, default=1500)
    p.add_argument('--date')
    p.add_argument('--event')
    p.add_argument('--background', action='store_true')
    p.add_argument('--no-sidebar', action='store_true')
    p.add_argument('--zoom', help='screenshots: min | max | default | <px per hour>')
    p.add_argument('--zoom-test', action='store_true', help='log anchor time before/after a pinch sequence')
    p.add_argument('--scale', type=int, default=1)
    p.add_argument('--now', help='screenshots: pretend the clock shows this ISO time')
    opts, _rest = p.parse_known_args(argv[1:])
    if opts.screenshot or opts.demo:
        rp_util.STATE_READONLY = True   # never let test renders change the user's saved view/size
    if opts.now and opts.screenshot:
        fake_clock(dt.datetime.fromisoformat(opts.now))
    if opts.list:
        return run_list()
    if opts.background or '--gapplication-service' in argv:
        rp_util.LOG_FILE = os.path.join(GLib.get_user_cache_dir(), 'reminders-plus', 'reminders-plus.log')
        os.makedirs(os.path.dirname(rp_util.LOG_FILE), exist_ok=True)
        try:
            if os.path.getsize(rp_util.LOG_FILE) > 512 * 1024:
                os.replace(rp_util.LOG_FILE, rp_util.LOG_FILE + '.1')
        except OSError:
            pass
        log(f'started pid {os.getpid()}')
    if opts.screenshot:
        local = [argv[0]]
    else:
        local = [a for a in argv if a not in ('--demo',)]
        if opts.background and '--gapplication-service' not in local:
            # only become a service if no instance is running yet; otherwise forward as a no-op command line
            local = [argv[0], '--gapplication-service']
    app = CalendarApp(opts)
    if opts.screenshot:
        app.connect('activate', lambda a: GLib.idle_add(lambda: (take_screenshot(a, opts), False)[1]))
    return app.run(local)


if __name__ == '__main__':
    sys.exit(main(sys.argv))
