"""Data layer: calendar sources, events, tasks and active reminders (evolution-data-server or demo)."""
import ctypes
import datetime as dt
import re
import sys
import time
import uuid

import gi
from gi.repository import GLib, GObject, Gio

from rp_util import (log, local_tz_name, find_meeting, clean_description, unfold_ics, DIAL_RE, split_description,
                     join_description, day_start)

ECal = EDataServer = I = None


def require_eds():
    global ECal, EDataServer, I
    if ECal is None:
        gi.require_version('ECal', '2.0')
        gi.require_version('EDataServer', '1.2')
        gi.require_version('ICalGLib', '3.0')
        from gi.repository import ECal as _E, EDataServer as _D, ICalGLib as _I
        ECal, EDataServer, I = _E, _D, _I


ENDED_GRACE = dt.timedelta(minutes=15)   # an event without duration counts as "ended" 15 min after start


# --------------------------------------------------------------------------- plain data

class CalendarInfo:
    __slots__ = ('uid', 'name', 'color', 'writable', 'kind', 'group', 'group_order', 'connected', 'error')

    def __init__(self, uid, name, color, kind='events', group='Other', group_order=2, writable=False):
        self.uid, self.name, self.color, self.kind = uid, name, color, kind
        self.group, self.group_order, self.writable = group, group_order, writable
        self.connected = False
        self.error = None


class Event:
    """One occurrence of an event (or one task)."""
    __slots__ = ('cal', 'uid', 'rid', 'rid_ts', 'summary', 'start', 'end', 'all_day', 'location', 'description',
                 'organizer', 'attendees', 'recurring', 'alarms', 'kind', 'due', 'completed', 'rrule_text',
                 'meeting_name', 'meeting_url', 'notes', 'dial', 'detached', 'demo_id')

    def __init__(self, cal, uid, summary, start, end, all_day=False, rid=None, location='', description='',
                 organizer='', attendees=0, recurring=False, alarms=None, kind='event', due=None, completed=False,
                 rrule_text='', conference=None, rid_ts=None, detached=False):
        self.cal, self.uid, self.rid, self.rid_ts = cal, uid, rid or None, rid_ts
        self.summary = (summary or '').strip() or ('Untitled task' if kind == 'task' else 'Untitled event')
        self.start = start
        self.end = end if end and start and end > start else start
        self.all_day = all_day
        self.location = (location or '').strip()
        self.description = description or ''
        self.organizer, self.attendees = organizer or '', attendees
        self.recurring, self.alarms, self.kind = recurring, alarms or [], kind
        self.due, self.completed, self.rrule_text = due, completed, rrule_text
        self.detached = detached
        self.demo_id = None
        self.meeting_name, self.meeting_url = find_meeting(conference, self.location, self.description)
        self.notes = clean_description(self.description, self.meeting_url)
        m = DIAL_RE.search(self.description)
        self.dial = None
        if m:
            self.dial = (re.sub(r'\s+', ' ', m.group('num')).strip(), m.group('pin'), m.group('cc'))

    # identity
    @property
    def source_uid(self):
        return self.cal.uid

    @property
    def key(self):
        return f'{self.cal.uid}|{self.uid}|{self.rid or ""}|{int(self.start.timestamp()) if self.start else 0}'

    @property
    def color(self):
        return self.cal.color

    @property
    def writable(self):
        return self.cal.writable

    @property
    def effective_end(self):
        if self.all_day:
            return self.end if self.end > self.start else self.start + dt.timedelta(days=1)
        return self.end if self.end > self.start else self.start + ENDED_GRACE

    def ended(self, now):
        return self.effective_end <= now

    def ongoing(self, now):
        return self.start <= now < self.effective_end

    def occurs_on(self, day):
        a = day_start(day)
        b = a + dt.timedelta(days=1)
        return self.start < b and self.effective_end > a if self.end > self.start else a <= self.start < b

    def contract_string(self):
        """'<source-uid>\\n<event-uid>\\n<rid>\\n<YYYY-MM-DD>' -- the open-event action argument."""
        return f'{self.cal.uid}\n{self.uid}\n{self.rid or ""}\n{self.start:%Y-%m-%d}'


class Reminder:
    """An active (past or snoozed) reminder from ECalReminderWatcher."""
    __slots__ = ('key', 'source_uid', 'uid', 'rid', 'summary', 'start', 'end', 'all_day', 'is_task', 'rd',
                 'snoozed_until', 'trigger', 'action', 'sound_file', 'meeting_name', 'meeting_url', 'location')

    def effective_end(self):
        if self.all_day:
            return self.end if self.end > self.start else self.start + dt.timedelta(days=1)
        return self.end if self.end > self.start else self.start + ENDED_GRACE

    def event_ended(self, now):
        return (not self.is_task) and self.effective_end() <= now

    def status(self, now):
        """(css_class, text)"""
        if self.is_task:
            if now >= self.start + dt.timedelta(minutes=1):
                return 'overdue', 'Overdue ' + rel_amount(now - self.start) if now - self.start > dt.timedelta(minutes=59) else 'Due now'
            return 'soon', 'Due in ' + rel_amount(self.start - now)
        if self.all_day:
            return 'now', 'Today'
        if now < self.start:
            return 'soon', 'Starting in ' + rel_amount(self.start - now)
        return 'now', 'Now · until ' + fmt_hm(self.end)

    def contract_string(self):
        return f'{self.source_uid}\n{self.uid}\n{self.rid or ""}\n{self.start:%Y-%m-%d}'


def fmt_hm(d):
    from rp_util import fmt_clock
    return fmt_clock(d)


def rel_amount(td):
    s = abs(td.total_seconds())
    if s < 90:
        return '1 min'
    if s < 3600:
        return f'{int(round(s / 60))} min'
    if s < 86400:
        h = int(round(s / 3600))
        return f'{h} hour' + ('s' if h > 1 else '')
    d = int(s // 86400)
    return f'{d} day' + ('s' if d > 1 else '')


# --------------------------------------------------------------------------- component helpers

def comp_text(ct):
    return ct.get_value() if ct else ''


def rrule_text(comp, start):
    try:
        rules = comp.get_rrules() or []
    except Exception:
        return ''
    if not rules:
        return 'Repeats' if comp.has_recurrences() else ''
    r = rules[0]
    F = I.RecurrenceFrequency
    f, n = r.get_freq(), max(1, r.get_interval())
    unit = {F.DAILY_RECURRENCE: ('day', 'Daily'), F.WEEKLY_RECURRENCE: ('week', 'Weekly'),
            F.MONTHLY_RECURRENCE: ('month', 'Monthly'), F.YEARLY_RECURRENCE: ('year', 'Yearly')}.get(f)
    if not unit:
        return 'Repeats'
    txt = unit[1] if n == 1 else f'Every {n} {unit[0]}s'
    if f == F.WEEKLY_RECURRENCE and start:
        s = r.to_string() if hasattr(r, 'to_string') else ''
        m = re.search(r'BYDAY=([A-Z,]+)', s)
        names = {'MO': 'Mon', 'TU': 'Tue', 'WE': 'Wed', 'TH': 'Thu', 'FR': 'Fri', 'SA': 'Sat', 'SU': 'Sun'}
        if m and len(m.group(1).split(',')) > 1:
            txt += ' on ' + ', '.join(names.get(d, d) for d in m.group(1).split(','))
        else:
            txt += f' on {start:%A}'
    return txt


def comp_alarms(comp):
    out = []
    try:
        for a in comp.get_all_alarms() or []:
            trg = a.get_trigger()
            if trg and trg.get_kind() == ECal.ComponentAlarmTriggerKind.RELATIVE_START:
                out.append(int(round(-trg.get_duration().as_int() / 60)))
    except Exception:
        pass
    return sorted(out)


def common_fields(comp):
    descs = comp.get_descriptions() or []
    description = '\n\n'.join(d.get_value() for d in descs if d and d.get_value())
    organizer = ''
    org = comp.get_organizer()
    if org:
        organizer = re.sub(r'^mailto:', '', org.get_cn() or org.get_value() or '', flags=re.I)
    try:
        attendees = len(comp.get_attendees() or [])
    except Exception:
        attendees = 0
    conference = None
    try:
        m = re.search(r'^X-(?:GOOGLE-CONFERENCE|MICROSOFT-SKYPETEAMSMEETINGURL|MICROSOFT-ONLINEMEETINGCONFLINK)'
                      r'[^:]*:(\S+)', unfold_ics(comp.get_as_string() or ''), re.M)
        if m:
            conference = m.group(1)
    except Exception:
        pass
    return dict(summary=comp_text(comp.get_summary()), location=comp.get_location() or '', description=description,
                organizer=organizer, attendees=attendees, conference=conference)


def itime_to_dt(t, zone):
    """ICalTime -> (naive local datetime, is_date)."""
    if t is None or t.is_null_time():
        return None, False
    if t.is_date():
        return dt.datetime(t.get_year(), t.get_month(), t.get_day()), True
    z = t.get_timezone()
    if z is None:
        z = I.Timezone.get_utc_timezone() if t.is_utc() else zone
    return dt.datetime.fromtimestamp(t.as_timet_with_zone(z)), False


def cdt_to_dt(client, cdt, zone):
    """ECalComponentDateTime (value + tzid) -> (datetime, is_date)."""
    if cdt is None or cdt.get_value() is None:
        return None, False
    t = cdt.get_value()
    if not t.is_date() and t.get_timezone() is None and not t.is_utc() and cdt.get_tzid():
        z = None
        try:
            ok, z = client.get_timezone_sync(cdt.get_tzid(), None)
        except Exception:
            z = None
        if z is None:
            tzid = cdt.get_tzid()
            z = I.Timezone.get_builtin_timezone(tzid.split('/')[-2] + '/' + tzid.split('/')[-1]) \
                if tzid.count('/') >= 2 else I.Timezone.get_builtin_timezone(tzid)
        if z is not None:
            return dt.datetime.fromtimestamp(t.as_timet_with_zone(z)), False
    return itime_to_dt(t, zone)


# --------------------------------------------------------------------------- reminder watcher

def reminder_key(src_uid, uid, rid, alarm_uid, occur_start):
    return '|'.join([src_uid or '', uid or '', rid or '', alarm_uid or '', str(int(occur_start))])


def reminder_from_rd(rd, snoozed=False):
    comp = rd.get_component()
    inst = rd.get_instance()
    r = Reminder()
    r.rd = rd
    r.source_uid = rd.get_source_uid() or ''
    r.uid = comp.get_uid()
    r.rid = inst.get_rid() or ''
    r.summary = comp_text(comp.get_summary()) or 'Untitled'
    r.is_task = comp.get_vtype() == ECal.ComponentVType.TODO
    r.start = dt.datetime.fromtimestamp(inst.get_occur_start())
    r.end = dt.datetime.fromtimestamp(inst.get_occur_end())
    r.all_day = False
    try:
        dts = comp.get_dtstart() if not r.is_task else (comp.get_due() or comp.get_dtstart())
        r.all_day = bool(dts and dts.get_value() and dts.get_value().is_date())
    except Exception:
        pass
    if r.all_day:
        def day(ts):
            u = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
            d = u.date() if (u.hour, u.minute) == (0, 0) else dt.datetime.fromtimestamp(ts).date()
            return dt.datetime(d.year, d.month, d.day)
        r.start = day(inst.get_occur_start())
        r.end = day(inst.get_occur_end()) if inst.get_occur_end() > inst.get_occur_start() else \
            r.start + dt.timedelta(days=1)
    f = common_fields(comp)
    r.location = f['location']
    r.meeting_name, r.meeting_url = find_meeting(f['conference'], f['location'], f['description'])
    r.trigger = dt.datetime.fromtimestamp(inst.get_time())
    r.snoozed_until = r.trigger if snoozed else None
    r.action, r.sound_file = 'display', None
    try:
        alarm = comp.get_alarm(inst.get_uid())
        if alarm:
            a = alarm.get_action()
            if a == ECal.ComponentAlarmAction.AUDIO:
                r.action = 'audio'
                for att in alarm.get_attachments() or []:
                    if att.get_is_url() and att.get_url():
                        url = att.get_url()
                        r.sound_file = Gio.File.new_for_uri(url).get_path() if '://' in url else url
                        break
            elif a == ECal.ComponentAlarmAction.PROCEDURE:
                r.action = 'procedure'
            elif a == ECal.ComponentAlarmAction.EMAIL:
                r.action = 'email'
    except Exception:
        pass
    r.key = reminder_key(r.source_uid, r.uid, r.rid, inst.get_uid(), inst.get_occur_start())
    return r


class _GSList(ctypes.Structure):
    _fields_ = [('data', ctypes.c_void_p), ('next', ctypes.c_void_p)]


class ReminderBackend(GObject.Object):
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'triggered': (GObject.SignalFlags.RUN_FIRST, None, (object, bool)),
    }

    def __init__(self, registry, zone, timers=True):
        super().__init__()
        require_eds()
        self.watcher = ECal.ReminderWatcher.new(registry)
        if zone:
            self.watcher.set_default_zone(zone)
        self.watcher.set_timers_enabled(timers)
        self.watcher.connect('changed', lambda *_: self.emit('changed'))
        self.watcher.connect('triggered', self._on_triggered)
        self._seen = set(r.key for r in self.list())

    def list(self):
        out, seen = [], set()
        for snoozed, lst in ((False, self.watcher.dup_past()), (True, self.watcher.dup_snoozed())):
            for rd in lst or []:
                try:
                    r = reminder_from_rd(rd, snoozed)
                except Exception as e:
                    log(f'bad reminder: {e}')
                    continue
                if r.key not in seen:
                    seen.add(r.key)
                    out.append(r)
        return out

    def _on_triggered(self, _w, ptr, snoozed):
        try:
            if isinstance(ptr, (list, tuple)):
                keys = [reminder_from_rd(rd).key for rd in ptr]
            else:
                keys = None
        except Exception as e:
            log(f'cannot read triggered list ({type(ptr).__name__}): {e}')
            keys = None
        log(f'triggered snoozed={snoozed} keys={keys}')
        GLib.idle_add(self._deliver, keys, snoozed, 0)

    def _deliver(self, keys, snoozed, attempt):
        items = {r.key: r for r in self.list() if not r.snoozed_until}
        if keys is None:
            found = [r for k, r in items.items() if k not in self._seen]
            missing = None if not found else []
        else:
            found = [items[k] for k in keys if k in items]
            missing = [k for k in keys if k not in items]
        self._seen |= set(items)
        if found:
            log('deliver: ' + ', '.join(repr(r.summary) for r in found))
            self.emit('triggered', found, snoozed)
        if (missing is None or missing) and attempt < 5:
            GLib.timeout_add(500, self._deliver, missing, snoozed, attempt + 1)
        return False

    def dismiss(self, r, cb=None):
        def done(src, res, *_):
            ok, err = True, None
            try:
                src.dismiss_finish(res)
            except GLib.Error as e:
                ok, err = False, e.message
                log(f'dismiss failed: {e.message}')
            if cb:
                cb(ok, err)
        self.watcher.dismiss(r.rd, None, done)


class DemoReminderBackend(GObject.Object):
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
                    'triggered': (GObject.SignalFlags.RUN_FIRST, None, (object, bool))}

    def __init__(self, store):
        super().__init__()
        self.items = []
        now = dt.datetime.now()
        for ev in store.all_events():
            if ev.kind == 'event' and not ev.all_day and dt.timedelta(0) < ev.start - now <= dt.timedelta(minutes=15):
                r = Reminder()
                r.rd = None
                r.source_uid, r.uid, r.rid = ev.cal.uid, ev.uid, ev.rid or ''
                r.summary, r.is_task, r.start, r.end, r.all_day = ev.summary, False, ev.start, ev.end, False
                r.location, r.meeting_name, r.meeting_url = ev.location, ev.meeting_name, ev.meeting_url
                r.trigger, r.snoozed_until, r.action, r.sound_file = ev.start - dt.timedelta(minutes=10), None, \
                    'display', None
                r.key = f'demo|{ev.key}'
                self.items.append(r)

    def list(self):
        return list(self.items)

    def dismiss(self, r, cb=None):
        self.items = [x for x in self.items if x.key != r.key]
        self.emit('changed')
        if cb:
            cb(True, None)


# --------------------------------------------------------------------------- calendar store (EDS)

class StoreBase(GObject.Object):
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'sources-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }
    is_demo = False

    def __init__(self):
        super().__init__()
        self.calendars = {}
        today = day_start(dt.datetime.now())
        self.range = (today - dt.timedelta(days=14), today + dt.timedelta(days=62))

    def ensure_range(self, a, b):
        ra, rb = self.range
        if a >= ra and b <= rb:
            return
        self.range = (min(a, ra) - dt.timedelta(days=7), max(b, rb) + dt.timedelta(days=21))
        self.reload_all()

    def reload_all(self):
        pass

    def events_between(self, a, b, hidden=()):
        out = []
        for ev in self.all_events():
            if ev.kind != 'event' or ev.cal.uid in hidden:
                continue
            if ev.start < b and ev.effective_end > a:
                out.append(ev)
        out.sort(key=lambda e: (not e.all_day, e.start, -(e.end - e.start).total_seconds(), e.summary))
        return out

    def tasks(self, hidden=()):
        out = [t for t in self.all_events() if t.kind == 'task' and t.cal.uid not in hidden]
        far = dt.datetime(9999, 1, 1)
        out.sort(key=lambda t: (t.due or far, t.summary))
        return out

    def writable_calendars(self):
        return [c for c in self.sorted_calendars() if c.writable and c.kind == 'events']

    def sorted_calendars(self):
        return sorted(self.calendars.values(), key=lambda c: (c.group_order, c.group, c.kind != 'events',
                                                             c.name.lower()))

    def find(self, source_uid, uid, rid=None, date=None, start_ts=None):
        best = None
        for ev in self.all_events():
            if ev.cal.uid != source_uid or ev.uid != uid:
                continue
            if start_ts is not None and int(ev.start.timestamp()) == int(start_ts):
                return ev
            if rid and ev.rid and ev.rid == rid:
                return ev
            if date and ev.start.date() == date:
                best = best or ev
            elif best is None and not date and not rid:
                best = ev
        return best


class EdsStore(StoreBase):
    def __init__(self):
        super().__init__()
        require_eds()
        self.registry = EDataServer.SourceRegistry.new_sync(None)
        tzname = local_tz_name() or 'UTC'
        self.zone = I.Timezone.get_builtin_timezone(tzname) or I.Timezone.get_utc_timezone()
        self.clients, self.views, self.items = {}, {}, {}
        self._pending = {}
        for sig in ('source-added', 'source-removed', 'source-changed', 'source-enabled', 'source-disabled'):
            self.registry.connect(sig, lambda *_: GLib.idle_add(self._sync_sources_idle))
        self._sync_sources()

    def all_events(self):
        for lst in self.items.values():
            yield from lst

    # -- sources
    def _sync_sources_idle(self):
        self._sync_sources()
        return False

    def _group_for(self, src):
        p = src.get_parent() or ''
        if p == 'local-stub':
            return 'On This Computer', 1
        ps = self.registry.ref_source(p) if p else None
        if ps and not p.endswith('-stub'):
            return ps.get_display_name(), 0
        return 'Other', 2

    def _sync_sources(self):
        want = {}
        for kind, ext in (('events', EDataServer.SOURCE_EXTENSION_CALENDAR),
                          ('tasks', EDataServer.SOURCE_EXTENSION_TASK_LIST)):
            for src in self.registry.list_enabled(ext):
                want[src.get_uid()] = (kind, ext, src)
        for uid in list(self.calendars):
            if uid not in want:
                self._drop(uid)
        for uid, (kind, ext, src) in want.items():
            color = src.get_extension(ext).get_color()
            group, order = self._group_for(src)
            if uid in self.calendars:
                c = self.calendars[uid]
                c.name, c.color, c.group, c.group_order = src.get_display_name(), color, group, order
                continue
            self.calendars[uid] = CalendarInfo(uid, src.get_display_name(), color, kind, group, order)
            self._connect(src, kind)
        self.emit('sources-changed')

    def _drop(self, uid):
        v = self.views.pop(uid, None)
        if v:
            try:
                v.stop()
            except GLib.Error:
                pass
        self.clients.pop(uid, None)
        self.items.pop(uid, None)
        self.calendars.pop(uid, None)

    def _connect(self, src, kind):
        stype = ECal.ClientSourceType.EVENTS if kind == 'events' else ECal.ClientSourceType.TASKS
        uid = src.get_uid()

        def done(_o, res, *_):
            try:
                client = ECal.Client.connect_finish(res)
            except GLib.Error as e:
                log(f'connect {src.get_display_name()} failed: {e.message}')
                if uid in self.calendars:
                    self.calendars[uid].error = e.message
                    self.emit('sources-changed')
                return
            if uid not in self.calendars:
                return
            client.set_default_timezone(self.zone)
            self.clients[uid] = client
            cal = self.calendars[uid]
            cal.connected = True
            cal.writable = not client.is_readonly()
            GObject.Object.connect(client, 'notify::readonly', lambda c, *_: self._readonly_changed(uid, c))
            self._start_view(uid)
            self._regen(uid)
            self.emit('sources-changed')
        ECal.Client.connect(src, stype, 30, None, done)

    def _readonly_changed(self, uid, client):
        if uid in self.calendars:
            self.calendars[uid].writable = not client.is_readonly()
            self.emit('sources-changed')

    def _sexp(self, uid):
        if self.calendars[uid].kind == 'tasks':
            return '#t'
        a, b = self.range
        fmt = lambda d: time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(d.timestamp()))  # noqa: E731
        return f'(occur-in-time-range? (make-time "{fmt(a)}") (make-time "{fmt(b)}"))'

    def _start_view(self, uid):
        client = self.clients.get(uid)
        if not client:
            return
        old = self.views.pop(uid, None)
        if old:
            try:
                old.stop()
            except GLib.Error:
                pass

        def got(c, res, *_):
            try:
                ok, view = c.get_view_finish(res)
            except GLib.Error as e:
                log(f'view for {uid} failed: {e.message}')
                return
            view.set_flags(ECal.ClientViewFlags.NONE)
            for sig in ('objects-added', 'objects-modified', 'objects-removed'):
                view.connect(sig, lambda *_: self._schedule_regen(uid))
            view.start()
            self.views[uid] = view
        client.get_view(self._sexp(uid), None, got)

    def reload_all(self):
        for uid in list(self.clients):
            self._start_view(uid)
            self._regen(uid)

    def _schedule_regen(self, uid):
        if uid in self._pending:
            return
        self._pending[uid] = GLib.timeout_add(250, self._regen_idle, uid)

    def _regen_idle(self, uid):
        self._pending.pop(uid, None)
        self._regen(uid)
        return False

    def _regen(self, uid):
        client = self.clients.get(uid)
        cal = self.calendars.get(uid)
        if not client or not cal:
            return
        t0 = time.monotonic()
        try:
            if cal.kind == 'tasks':
                self.items[uid] = self._load_tasks(client, cal)
            else:
                self.items[uid] = self._load_events(client, cal)
        except GLib.Error as e:
            log(f'loading {cal.name} failed: {e.message}')
            cal.error = e.message
        log(f'loaded {cal.name}: {len(self.items.get(uid, []))} items in {time.monotonic() - t0:.2f}s')
        self.emit('changed')

    def _load_events(self, client, cal):
        a, b = self.range
        ta, tb = int(a.timestamp()), int(b.timestamp())
        out, gen = [], []

        def cb(icomp, istart, iend, *rest):
            gen.append((icomp.clone(), istart, iend))
            return True
        client.generate_instances_sync(ta, tb, None, cb)
        # ECalClient.generate_instances() does not apply detached (modified) instances, and the time-range
        # query does not return them either: fetch them per recurring UID and merge them here.
        rec_uids = set()
        for icomp, _s, _e in gen:
            if icomp.get_first_property(I.PropertyKind.RRULE_PROPERTY) is not None or \
                    icomp.get_first_property(I.PropertyKind.RDATE_PROPERTY) is not None:
                rec_uids.add(icomp.get_uid())
        objs = []
        if rec_uids:
            q = '(or ' + ' '.join('(uid? "%s")' % u.replace('"', '\\"') for u in sorted(rec_uids)) + ')' \
                if len(rec_uids) > 1 else '(uid? "%s")' % next(iter(rec_uids)).replace('"', '\\"')
            ok, objs = client.get_object_list_as_comps_sync(q, None)
        detached = {}
        for comp in objs or []:
            if comp.is_instance() and not comp.has_recurrences():
                rng = comp.get_recurid()
                rdt = rng.get_datetime() if rng else None
                rts, _ = cdt_to_dt(client, rdt, self.zone)
                if rts is not None:
                    detached[(comp.get_uid(), int(rts.timestamp()))] = comp
        masters_rrule = {}
        for icomp, istart, iend in gen:
            comp = ECal.Component.new_from_icalcomponent(icomp)
            if comp is None:
                continue
            start, is_date = itime_to_dt(istart, self.zone)
            end, _ = itime_to_dt(iend, self.zone)
            from_master = comp.has_recurrences()          # generated occurrence of a series
            is_detached = comp.is_instance() and not from_master
            recurring = from_master or is_detached
            rid, rid_ts = None, None
            if recurring:
                rid = ECal.util_component_get_recurid_as_string(icomp) or None
                if is_detached:
                    rng = comp.get_recurid()
                    rdt0, _ = cdt_to_dt(client, rng.get_datetime() if rng else None, self.zone)
                    rid_ts = int(rdt0.timestamp()) if rdt0 else int(start.timestamp())
                else:
                    rid_ts = int(start.timestamp())
                if from_master and (comp.get_uid(), rid_ts) in detached:
                    continue  # replaced by its detached instance below
            uid = comp.get_uid()
            if recurring and uid not in masters_rrule:
                masters_rrule[uid] = rrule_text(comp, start)
            f = common_fields(comp)
            out.append(Event(cal, uid, f['summary'], start, end, is_date, rid=rid, rid_ts=rid_ts,
                             location=f['location'], description=f['description'], organizer=f['organizer'],
                             attendees=f['attendees'], recurring=recurring, alarms=comp_alarms(comp),
                             rrule_text=masters_rrule.get(uid, ''), conference=f['conference'],
                             detached=is_detached))
        have = {(e.uid, e.rid_ts) for e in out if e.detached}
        for (uid, rts), comp in detached.items():
            if (uid, rts) in have:
                continue
            start, is_date = cdt_to_dt(client, comp.get_dtstart(), self.zone)
            end, _ = cdt_to_dt(client, comp.get_dtend(), self.zone)
            if start is None:
                continue
            if end is None:
                end = start + (dt.timedelta(days=1) if is_date else dt.timedelta(0))
            if not (start < b and end >= a):
                continue
            f = common_fields(comp)
            out.append(Event(cal, uid, f['summary'], start, end, is_date,
                             rid=ECal.util_component_get_recurid_as_string(comp.get_icalcomponent()),
                             rid_ts=rts, location=f['location'], description=f['description'],
                             organizer=f['organizer'], attendees=f['attendees'], recurring=True,
                             alarms=comp_alarms(comp), rrule_text=masters_rrule.get(uid, 'Repeats'),
                             conference=f['conference'], detached=True))
        return out

    def _load_tasks(self, client, cal):
        ok, comps = client.get_object_list_as_comps_sync('(not (is-completed?))', None)
        out = []
        for comp in comps or []:
            if comp.get_vtype() != ECal.ComponentVType.TODO:
                continue
            due, due_date = cdt_to_dt(client, comp.get_due(), self.zone)
            f = common_fields(comp)
            st = due or dt.datetime.now()
            ev = Event(cal, comp.get_uid(), f['summary'], st, st, bool(due_date), location=f['location'],
                       description=f['description'], kind='task', due=due)
            out.append(ev)
        return out

    # -- writes ---------------------------------------------------------------------------------
    def _client(self, uid):
        c = self.clients.get(uid)
        if c is None:
            raise RuntimeError('Calendar is not connected')
        return c

    def _mkdt(self, d, all_day):
        if all_day:
            t = I.Time.new_null_time()
            t.set_date(d.year, d.month, d.day)
            t.set_is_date(True)
            return ECal.ComponentDateTime.new(t, None)
        t = I.Time.new_from_timet_with_zone(int(d.timestamp()), 0, self.zone)
        return ECal.ComponentDateTime.new(t, self.zone.get_tzid())

    def _apply(self, comp, f, times=True):
        if 'summary' in f:
            comp.set_summary(ECal.ComponentText.new(f['summary'], None))
        if times and 'start' in f:
            comp.set_dtstart(self._mkdt(f['start'], f.get('all_day', False)))
            comp.set_dtend(self._mkdt(f['end'], f.get('all_day', False)))
        if 'location' in f:
            comp.set_location(f['location'] or None)
        if 'notes' in f:
            _old_user, block = split_description(
                '\n\n'.join(d.get_value() for d in (comp.get_descriptions() or []) if d and d.get_value()))
            desc = join_description(f['notes'], block)
            comp.set_descriptions([ECal.ComponentText.new(desc, None)] if desc else [])
        if 'reminder' in f:
            comp.remove_all_alarms()
            if f['reminder'] is not None:
                alarm = ECal.ComponentAlarm.new()
                alarm.set_action(ECal.ComponentAlarmAction.DISPLAY)
                alarm.set_description(ECal.ComponentText.new(f.get('summary') or 'Reminder', None))
                alarm.set_trigger(ECal.ComponentAlarmTrigger.new_relative(
                    ECal.ComponentAlarmTriggerKind.RELATIVE_START, I.Duration.new_from_int(-60 * f['reminder'])))
                comp.add_alarm(alarm)

    def _finish(self, cb, what):
        def done(client, res, finish_name):
            try:
                getattr(client, finish_name)(res)
                log(f'{what}: ok')
                GLib.idle_add(lambda: (cb(True, None), False)[1])
            except GLib.Error as e:
                log(f'{what}: failed: {e.message}')
                GLib.idle_add(lambda: (cb(False, e.message), False)[1])
        return done

    def create_event(self, cal_uid, f, cb):
        try:
            client = self._client(cal_uid)
            client.add_timezone_sync(self.zone, None)
            comp = ECal.Component.new()
            comp.set_new_vtype(ECal.ComponentVType.EVENT)
            comp.set_uid(f.get('uid') or (uuid.uuid4().hex + '@reminders-plus'))
            self._apply(comp, dict(f, notes=f.get('notes', '')))
            if f.get('raw_description'):
                comp.set_descriptions([ECal.ComponentText.new(f['raw_description'], None)])
            client.create_object(comp.get_icalcomponent(), ECal.OperationFlags.NONE, None,
                                 self._finish(cb, f'create {f.get("summary")!r}'), 'create_object_finish')
        except Exception as e:
            cb(False, str(e))

    def _instance_comp(self, client, ev):
        """Component for a single occurrence (detached instance if present, else built from the master)."""
        if ev.detached:
            ok, ic = client.get_object_sync(ev.uid, ev.rid, None)
            return ECal.Component.new_from_icalcomponent(ic)
        ok, master = client.get_object_sync(ev.uid, None, None)
        one = master.clone()
        for kind in (I.PropertyKind.RRULE_PROPERTY, I.PropertyKind.RDATE_PROPERTY,
                     I.PropertyKind.EXRULE_PROPERTY, I.PropertyKind.EXDATE_PROPERTY,
                     I.PropertyKind.RECURRENCEID_PROPERTY):
            p = one.get_first_property(kind)
            while p is not None:
                one.remove_property(p)
                p = one.get_first_property(kind)
        mcomp = ECal.Component.new_from_icalcomponent(master.clone())
        mstart = mcomp.get_dtstart()
        orig = dt.datetime.fromtimestamp(ev.rid_ts) if ev.rid_ts else ev.start
        if ev.all_day or (mstart and mstart.get_value() and mstart.get_value().is_date()):
            prop = f'RECURRENCE-ID;VALUE=DATE:{orig:%Y%m%d}'
        elif mstart and mstart.get_tzid() and mstart.get_tzid() != 'UTC':
            ok, z = True, None
            try:
                ok, z = client.get_timezone_sync(mstart.get_tzid(), None)
            except GLib.Error:
                z = None
            z = z or self.zone
            t = I.Time.new_from_timet_with_zone(int(orig.timestamp()), 0, z)
            prop = f'RECURRENCE-ID;TZID={mstart.get_tzid()}:{t.get_year():04d}{t.get_month():02d}{t.get_day():02d}' \
                   f'T{t.get_hour():02d}{t.get_minute():02d}{t.get_second():02d}'
        else:
            prop = 'RECURRENCE-ID:' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(orig.timestamp()))
        one.add_property(I.Property.new_from_string(prop))
        comp = ECal.Component.new_from_icalcomponent(one)
        comp.set_dtstart(self._mkdt(ev.start, ev.all_day))
        comp.set_dtend(self._mkdt(ev.effective_end if ev.all_day else ev.end, ev.all_day))
        return comp

    def modify_event(self, ev, f, scope, cb):
        """scope: 'this' (single occurrence) or 'all' (whole series / non-recurring event)."""
        try:
            client = self._client(ev.cal.uid)
            client.add_timezone_sync(self.zone, None)
            target_cal = f.get('calendar')
            if target_cal and target_cal != ev.cal.uid:
                return self._move_calendar(ev, f, cb)
            if ev.recurring and scope == 'this':
                comp = self._instance_comp(client, ev)
                self._apply(comp, f)
                mod = ECal.ObjModType.THIS
            else:
                ok, ic = client.get_object_sync(ev.uid, None, None)
                comp = ECal.Component.new_from_icalcomponent(ic)
                if ev.recurring and 'start' in f:
                    # shift the series by the same delta the user applied to this occurrence
                    mstart, mdate = cdt_to_dt(client, comp.get_dtstart(), self.zone)
                    delta = f['start'] - ev.start
                    dur = f['end'] - f['start']
                    ns = mstart + delta
                    if f.get('all_day'):
                        ns = day_start(ns)
                    self._apply(comp, dict(f, start=ns, end=ns + dur))
                else:
                    self._apply(comp, f)
                mod = ECal.ObjModType.ALL
            comp.commit_sequence()
            client.modify_object(comp.get_icalcomponent(), mod, ECal.OperationFlags.NONE, None,
                                 self._finish(cb, f'modify {ev.summary!r} ({scope})'), 'modify_object_finish')
        except Exception as e:
            log(f'modify failed: {e}')
            cb(False, str(e))

    def _move_calendar(self, ev, f, cb):
        src = self._client(ev.cal.uid)
        ok, ic = src.get_object_sync(ev.uid, None, None)
        desc = '\n\n'.join(d.get_value() for d in (ECal.Component.new_from_icalcomponent(ic.clone())
                                                    .get_descriptions() or []) if d and d.get_value())
        _u, block = split_description(desc)
        nf = dict(f, raw_description=join_description(f.get('notes', ''), block))

        def created(ok, err):
            if not ok:
                return cb(False, err)
            self.delete_event(ev, 'all', cb)
        self.create_event(f['calendar'], nf, created)

    def delete_event(self, ev, scope, cb):
        try:
            client = self._client(ev.cal.uid)
            if ev.recurring and scope == 'this':
                rid, mod = ev.rid, ECal.ObjModType.THIS
            else:
                rid, mod = None, ECal.ObjModType.ALL
            client.remove_object(ev.uid, rid, mod, ECal.OperationFlags.NONE, None,
                                 self._finish(cb, f'delete {ev.summary!r} ({scope})'), 'remove_object_finish')
        except Exception as e:
            cb(False, str(e))

    def set_task_done(self, task, done, cb):
        try:
            client = self._client(task.cal.uid)
            ok, ic = client.get_object_sync(task.uid, None, None)
            comp = ECal.Component.new_from_icalcomponent(ic)
            if done:
                comp.set_status(I.PropertyStatus.COMPLETED)
                comp.set_percent_complete(100)
                comp.set_completed(I.Time.new_from_timet_with_zone(int(time.time()), 0,
                                                                   I.Timezone.get_utc_timezone()))
            else:
                comp.set_status(I.PropertyStatus.NEEDSACTION)
                comp.set_percent_complete(0)
                comp.set_completed(None)
            comp.commit_sequence()
            client.modify_object(comp.get_icalcomponent(), ECal.ObjModType.THIS, ECal.OperationFlags.NONE, None,
                                 self._finish(cb, f'task {task.summary!r} done={done}'), 'modify_object_finish')
        except Exception as e:
            cb(False, str(e))


# --------------------------------------------------------------------------- demo store

class DemoStore(StoreBase):
    is_demo = True

    def __init__(self, empty=False):
        super().__init__()
        cals = [
            CalendarInfo('demo-google', 'you@example.invalid', '#3584e4', 'events', 'you@example.invalid', 0, True),
            CalendarInfo('demo-holidays', 'US Holiday', '#2ec27e', 'events', 'you@example.invalid', 0, False),
            CalendarInfo('demo-tasks', '我的任务', '#9141ac', 'tasks', 'you@example.invalid', 0, True),
            CalendarInfo('demo-personal', 'Personal', '#e66100', 'events', 'On This Computer', 1, True),
            CalendarInfo('demo-birthdays', 'Birthdays & Anniversaries', '#f66151', 'events', 'Other', 2, False),
        ]
        for c in cals:
            c.connected = True
            self.calendars[c.uid] = c
        self._events = [] if empty else self._make()
        self._n = 0

    def _make(self):
        G, H, T, P, B = (self.calendars[k] for k in ('demo-google', 'demo-holidays', 'demo-tasks',
                                                     'demo-personal', 'demo-birthdays'))
        now = dt.datetime.now().replace(second=0, microsecond=0)
        today = day_start(now)
        ws = today - dt.timedelta(days=(today.weekday() + 1) % 7)  # Sunday of this week
        at = lambda d, h, m=0: ws + dt.timedelta(days=d, hours=h, minutes=m)  # noqa: E731
        from rp_util import MEET_BOILERPLATE as MEET  # noqa
        ev = []

        def add(cal, title, s, e, **kw):
            x = Event(cal, kw.pop('uid', 'demo-' + uuid.uuid4().hex[:8]), title, s, e, **kw)
            ev.append(x)
            return x
        # weekly recurring meeting (Wed 10:00) and weekly budget (Thu 10:45) for 6 weeks
        for wk in range(-1, 6):
            add(G, 'Status Meeting Weekly', at(3 + 7 * wk, 10), at(3 + 7 * wk, 11), uid='demo-status',
                rid=f'r{wk}', recurring=True, rrule_text='Weekly on Wednesday', alarms=[10],
                description='Join with Google Meet: https://meet.google.com/abc-defg-hij', organizer='alex@example.invalid',
                attendees=6)
            add(G, 'Weekly Budget meeting', at(4 + 7 * wk, 10, 45), at(4 + 7 * wk, 11, 30), uid='demo-budget',
                rid=f'b{wk}', recurring=True, rrule_text='Weekly on Thursday', alarms=[15], location='Room 2.14')
        soon = (now + dt.timedelta(minutes=10)).replace(minute=((now.minute + 10) // 5 * 5) % 60)
        if soon < now:
            soon += dt.timedelta(hours=1)
        add(G, 'Project review', soon, soon + dt.timedelta(minutes=45),
            description='Walk through the open items before the release. '
                        'Slides: https://docs.example.com/slides/1AbC\n\n' + MEET,
            organizer='sam@example.invalid', attendees=4, alarms=[15],
            conference='https://meet.google.com/abc-defg-hij')
        add(P, 'Focus time', today + dt.timedelta(hours=8, minutes=30), today + dt.timedelta(hours=11),
            alarms=[0])
        add(G, 'Lunch with Chris', today + dt.timedelta(hours=12), today + dt.timedelta(hours=13),
            location='Corner Café')
        add(G, 'Reading group', today + dt.timedelta(hours=12, minutes=30),
            today + dt.timedelta(hours=13, minutes=30), location='https://zoom.us/j/1234567890', alarms=[10])
        add(G, '整理周报', today + dt.timedelta(days=1, hours=9, minutes=15),
            today + dt.timedelta(days=1, hours=9, minutes=45), alarms=[30], recurring=True, uid='demo-mail',
            rrule_text='Every 3 days', description='汇总本周进展，发给团队。')
        add(G, 'Quarterly planning sync with the whole product working group', today + dt.timedelta(days=1, hours=14),
            today + dt.timedelta(days=1, hours=15, minutes=30),
            location='https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc', attendees=12,
            organizer='Planning office')
        add(P, 'Gym', today + dt.timedelta(days=1, hours=18), today + dt.timedelta(days=1, hours=19))
        add(G, 'Report deadline (23:59)', today + dt.timedelta(days=2),
            today + dt.timedelta(days=3), all_day=True)
        add(G, 'Volleyball', today + dt.timedelta(days=2, hours=17, minutes=30),
            today + dt.timedelta(days=2, hours=21, minutes=30), location='Sports hall, court 3')
        add(H, 'Thanksgiving Day', dt.datetime(2026, 11, 26), dt.datetime(2026, 11, 27), all_day=True)
        add(B, 'Birthday', today + dt.timedelta(days=5), today + dt.timedelta(days=6), all_day=True)
        add(P, 'Conference trip', today + dt.timedelta(days=9), today + dt.timedelta(days=13), all_day=True)
        add(G, 'Dentist', today + dt.timedelta(days=3, hours=8), today + dt.timedelta(days=3, hours=9),
            location='Dental clinic')
        add(G, 'Office hours', today - dt.timedelta(days=1, hours=-15), today - dt.timedelta(days=1, hours=-16))
        add(G, 'Overlap A: design review', today + dt.timedelta(days=1, hours=10),
            today + dt.timedelta(days=1, hours=11, minutes=30))
        add(P, 'Overlap B: phone call', today + dt.timedelta(days=1, hours=10, minutes=30),
            today + dt.timedelta(days=1, hours=11))
        add(T, 'Fill up submissions and payments', today + dt.timedelta(hours=17), today + dt.timedelta(hours=17),
            kind='task', due=today + dt.timedelta(hours=17))
        add(T, 'Send the meeting notes', today - dt.timedelta(days=2), today - dt.timedelta(days=2),
            kind='task', due=today - dt.timedelta(days=2), all_day=True)
        add(T, 'Book flights for the conference', today + dt.timedelta(days=4), today + dt.timedelta(days=4),
            kind='task', due=today + dt.timedelta(days=4), all_day=True)
        return ev

    def all_events(self):
        return iter(self._events)

    def _later(self, cb, ok=True, err=None):
        GLib.idle_add(lambda: (self.emit('changed'), cb(ok, err), False)[2])

    def create_event(self, cal_uid, f, cb):
        cal = self.calendars[cal_uid]
        e = Event(cal, 'demo-' + uuid.uuid4().hex[:8], f['summary'], f['start'], f['end'], f.get('all_day', False),
                  location=f.get('location', ''), description=f.get('notes', ''),
                  alarms=[f['reminder']] if f.get('reminder') is not None else [])
        self._events.append(e)
        self._later(cb)

    def modify_event(self, ev, f, scope, cb):
        targets = [ev] if (scope == 'this' or not ev.recurring) else [e for e in self._events if e.uid == ev.uid]
        delta = (f['start'] - ev.start) if 'start' in f else dt.timedelta(0)
        dur = (f['end'] - f['start']) if 'start' in f else None
        new = []
        for t in self._events:
            if t not in targets:
                new.append(t)
                continue
            s = t.start + delta if t is not ev else f.get('start', t.start)
            e = s + dur if dur is not None else t.end
            cal = self.calendars.get(f.get('calendar') or t.cal.uid, t.cal)
            _u, block = split_description(t.description)
            n = Event(cal, t.uid, f.get('summary', t.summary), s, e, f.get('all_day', t.all_day), rid=t.rid,
                      location=f.get('location', t.location),
                      description=join_description(f['notes'], block) if 'notes' in f else t.description,
                      organizer=t.organizer, attendees=t.attendees, recurring=t.recurring,
                      alarms=([f['reminder']] if f['reminder'] is not None else []) if 'reminder' in f else t.alarms,
                      rrule_text=t.rrule_text)
            new.append(n)
        self._events = new
        self._later(cb)

    def delete_event(self, ev, scope, cb):
        if scope == 'this' or not ev.recurring:
            self._events = [e for e in self._events if e is not ev]
        else:
            self._events = [e for e in self._events if e.uid != ev.uid]
        self._later(cb)

    def set_task_done(self, task, done, cb):
        if done:
            self._events = [e for e in self._events if e is not task]
        self._later(cb)
