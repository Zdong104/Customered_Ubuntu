/**
 * Calendar click-through for the top-bar clock menu (js/ui/dateMenu.js and
 * js/ui/calendar.js, GNOME Shell 50). The menu becomes a launcher into the
 * Calendar app (reminders-plus, app id io.github.zdong104.RemindersPlus):
 *
 * 1. Event rows. Stock EventsSection._reloadEvents builds one plain
 *    St.BoxLayout ('event-box') per event, in the order returned by
 *    eventSource.getEvents(start, end), and keeps no link to the event.
 *    After every rebuild (observed via 'child-added' on _eventsList, handled
 *    in a BEFORE_REDRAW later so the list is complete) each box is wrapped in
 *    an St.Button (hover highlight, pointer cursor, keyboard focus) and paired
 *    with the event at the same index -- only if the counts match and every
 *    row's summary label equals event.summary, otherwise the rows stay stock.
 *    Clicking a row closes the menu and calls the app action 'open-event' with
 *    '<source-uid>\n<event-uid>\n<recurrence-id>\n<YYYY-MM-DD>': event.id from
 *    gnome-shell-calendar-server is already '<source-uid>\n<uid>\n<rid>' (rid
 *    empty for non-recurring events), the date is the day selected in the
 *    menu.
 *
 * 2. The events card itself (EventsSection is an St.Button whose stock
 *    vfunc_clicked launches the default text/calendar app with no date, and
 *    which is non-reactive when there is no such app). Its 'clicked' signal is
 *    RUN_LAST, so a handler connected here runs first, stops the emission (the
 *    stock vfunc never runs) and calls 'open-date' with the selected day.
 *    'notify::reactive' keeps the card clickable even without a text/calendar
 *    handler.
 *
 * 3. Month grid. Single click keeps stock behaviour (selects the day, shows
 *    its events). Two clicks on the same day within the Clutter double-click
 *    time call 'open-date' for that day. Calendar.prototype._rebuildCalendar
 *    is wrapped (InjectionManager) to hook the freshly built day buttons.
 *
 * Launch: org.freedesktop.Application.ActivateAction on the session bus
 * (auto-starts the app), with an xdg-activation token from the shell's launch
 * context in platform-data so the window takes focus on Wayland. If the call
 * fails (name not activatable, unknown action, ...) the shell spawns
 * reminders-plus --date D / --event S (~/.local/bin, else PATH) in its own systemd scope.
 *
 * No vfuncs are overridden (GJS binds vfuncs at class registration, so
 * prototype patches would not take effect); disable() disconnects every
 * handler, unwraps the event rows and restores the prototype.
 *
 * Journal lines are tagged [calendar-click] (action + date only).
 */
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GioUnix from 'gi://GioUnix';
import GLib from 'gi://GLib';
import GnomeDesktop from 'gi://GnomeDesktop';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as Calendar from 'resource:///org/gnome/shell/ui/calendar.js';
import {Extension, InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';

const APP_ID = 'io.github.zdong104.RemindersPlus';
const APP_PATH = `/${APP_ID.replaceAll('.', '/')}`;
const APP_DESKTOP = `${APP_ID}.desktop`;
const CLI = 'reminders-plus';
const DBUS_TIMEOUT_MS = 30000;
const ROW_CLASS = 'calendar-click-event';
const TAG = '[calendar-click]';

// Per-click and per-menu lines are only written with DEBUG = true.
const DEBUG = false;
const log = (...args) => console.log(TAG, ...args);
const dbg = (...args) => { if (DEBUG) console.log(TAG, ...args); };
const warn = (...args) => console.warn(TAG, ...args);

function ymd(date) {
    const pad = n => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function closeMenu() {
    try {
        Main.overview.hide();
        Main.panel.closeCalendar();
    } catch (e) {
        warn('closing the menu failed:', e);
    }
}

/** A fresh launch context + xdg-activation token (null token on failure). */
function launchContext() {
    const ctx = global.create_app_launch_context(global.get_current_time(), -1);
    let token = null;
    try {
        let info = null;
        try {
            info = GioUnix.DesktopAppInfo.new(APP_DESKTOP);
        } catch {}
        token = ctx.get_startup_notify_id(info, []);
    } catch (e) {
        warn('no activation token:', e.message);
    }
    return {ctx, token};
}

function spawnCli(cliArgs) {
    let exe = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', CLI]);
    if (!GLib.file_test(exe, GLib.FileTest.IS_EXECUTABLE))
        exe = GLib.find_program_in_path(CLI);
    if (!exe) {
        warn('fallback failed: reminders-plus not found');
        return;
    }
    const {ctx, token} = launchContext();
    if (token) {
        ctx.setenv('XDG_ACTIVATION_TOKEN', token);
        ctx.setenv('DESKTOP_STARTUP_ID', token);
    }
    const argv = [exe, ...cliArgs];
    const pid = Shell.util_spawn_async(null, argv, ctx.get_environment(),
        GLib.SpawnFlags.DO_NOT_REAP_CHILD);
    try {
        GnomeDesktop.start_systemd_scope(exe, pid, null, null, null, () => {});
    } catch (e) {
        warn('systemd scope failed:', e.message);
    }
    GLib.child_watch_add(GLib.PRIORITY_DEFAULT, pid, () => {});
    dbg(`fallback spawned ${CLI} ${cliArgs[0]} (pid ${pid})`);
}

/** Call app action `action`(arg); on failure run the CLI with cliArgs. */
function activateApp(action, arg, cliArgs, what) {
    const {token} = launchContext();
    const platformData = {};
    if (token) {
        platformData['activation-token'] = GLib.Variant.new_string(token);
        platformData['desktop-startup-id'] = GLib.Variant.new_string(token);
    }
    const params = new GLib.Variant('(sava{sv})',
        [action, [GLib.Variant.new_string(arg)], platformData]);
    dbg(`${action} ${what} via D-Bus${token ? ' (token)' : ''}`);
    Gio.DBus.session.call(APP_ID, APP_PATH, 'org.freedesktop.Application',
        'ActivateAction', params, null, Gio.DBusCallFlags.NONE,
        DBUS_TIMEOUT_MS, null, (conn, res) => {
            try {
                conn.call_finish(res);
                dbg(`${action} ${what} ok`);
            } catch (e) {
                // A slow first start may time out although the app came up;
                // spawning a second copy then would only race it.
                if (e.matches?.(Gio.DBusError, Gio.DBusError.NO_REPLY) ||
                    e.matches?.(Gio.DBusError, Gio.DBusError.TIMEOUT) ||
                    e.matches?.(Gio.DBusError, Gio.DBusError.TIMED_OUT) ||
                    e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.TIMED_OUT)) {
                    warn(`${action} ${what} timed out: ${e.message}`);
                    return;
                }
                warn(`${action} ${what} failed (${e.message}); falling back to CLI`);
                try {
                    spawnCli(cliArgs);
                } catch (e2) {
                    warn('fallback failed:', e2.message);
                }
            }
        });
}

function openDate(date) {
    const d = ymd(date);
    activateApp('open-date', d, ['--date', d], d);
}

function openEvent(eventId, date) {
    const parts = eventId.split('\n');
    if (parts.length < 3 || !parts[0] || !parts[1]) {
        warn('event id is not <source>\\n<uid>\\n<rid>; opening its day');
        openDate(date);
        return;
    }
    const d = ymd(date);
    const arg = `${eventId}\n${d}`;
    activateApp('open-event', arg, ['--event', arg],
        `${d}${parts[parts.length - 1] ? ' (occurrence)' : ''}`);
}

export default class CalendarClickExtension extends Extension {
    enable() {
        this._injections = new InjectionManager();
        this._laterId = 0;
        this._decorating = false;
        this._lastDay = null;

        const dateMenu = Main.panel.statusArea.dateMenu;
        if (!dateMenu?._eventsItem || !dateMenu?._calendar) {
            warn('dateMenu not found; nothing hooked');
            return;
        }
        this._dateMenu = dateMenu;

        try {
            this._hookCalendar(dateMenu._calendar);
        } catch (e) {
            warn('hooking the month grid failed:', e);
        }
        try {
            this._hookSection(dateMenu._eventsItem);
        } catch (e) {
            warn('hooking the events card failed:', e);
        }
        log('enabled');
    }

    disable() {
        if (this._laterId) {
            global.compositor.get_laters().remove(this._laterId);
            this._laterId = 0;
        }
        this._injections?.clear();
        this._injections = null;

        const dateMenu = this._dateMenu;
        this._dateMenu = null;
        if (dateMenu) {
            try {
                this._unhookCalendar(dateMenu._calendar);
            } catch (e) {
                warn('unhooking the month grid failed:', e);
            }
            try {
                this._unhookSection(dateMenu._eventsItem);
            } catch (e) {
                warn('unhooking the events card failed:', e);
            }
        }
        this._lastDay = null;
        log('disabled');
    }

    // ---- month grid -------------------------------------------------------

    _hookCalendar(calendar) {
        const ext = this;
        this._injections.overrideMethod(Calendar.Calendar.prototype,
            '_rebuildCalendar', original => function (...args) {
                const ret = original.apply(this, args);
                try {
                    ext._hookDayButtons(this);
                } catch (e) {
                    warn('hooking day buttons failed:', e);
                }
                return ret;
            });
        this._hookDayButtons(calendar);
    }

    _hookDayButtons(calendar) {
        for (const button of calendar._buttons ?? []) {
            if (button._calendarClickHooked)
                continue;
            button._calendarClickHooked = true;
            button.connectObject('clicked', () => this._onDayClicked(button), this);
        }
    }

    _unhookCalendar(calendar) {
        for (const button of calendar?._buttons ?? []) {
            if (!button._calendarClickHooked)
                continue;
            button.disconnectObject(this);
            delete button._calendarClickHooked;
        }
    }

    _onDayClicked(button) {
        try {
            if (!(button._date instanceof Date))
                return;
            const key = ymd(button._date);
            const now = GLib.get_monotonic_time();
            const limitMs = Clutter.Settings.get_default().double_click_time || 400;
            if (this._lastDay?.key === key && now - this._lastDay.time <= limitMs * 1000) {
                this._lastDay = null;
                closeMenu();
                openDate(button._date);
            } else {
                this._lastDay = {key, time: now};
            }
        } catch (e) {
            warn('day click failed:', e);
        }
    }

    // ---- events card ------------------------------------------------------

    _hookSection(section) {
        this._section = section;
        section._eventsList.connectObject('child-added',
            () => this._queueDecorate(), this);
        section.connectObject(
            'clicked', () => {
                // RUN_LAST signal: stop it so the stock vfunc_clicked
                // (launch the default calendar app, no date) never runs.
                GObject.signal_stop_emission_by_name(section, 'clicked');
                try {
                    closeMenu();
                    openDate(section._startDate ?? new Date());
                } catch (e) {
                    warn('events card click failed:', e);
                }
            },
            'notify::reactive', () => {
                if (!section.reactive)
                    section.reactive = true;
            }, this);
        section.reactive = true;
        this._decorate();
    }

    _unhookSection(section) {
        this._section = null;
        if (!section)
            return;
        section.disconnectObject(this);
        section._eventsList.disconnectObject(this);
        const list = section._eventsList;
        for (const child of list.get_children()) {
            if (!child.has_style_class_name?.(ROW_CLASS))
                continue;
            const box = child.get_child();
            if (box) {
                child.set_child(null);
                list.replace_child(child, box);
            }
            child.destroy();
        }
        section._sync();
    }

    _queueDecorate() {
        if (this._decorating || this._laterId)
            return;
        this._laterId = global.compositor.get_laters().add(
            Meta.LaterType.BEFORE_REDRAW, () => {
                this._laterId = 0;
                this._decorate();
                return GLib.SOURCE_REMOVE;
            });
    }

    _decorate() {
        const section = this._section;
        if (!section?._eventSource || !section._startDate)
            return;
        this._decorating = true;
        try {
            this._wrapRows(section);
        } catch (e) {
            warn('decorating event rows failed:', e);
        } finally {
            this._decorating = false;
        }
    }

    _wrapRows(section) {
        const list = section._eventsList;
        const rows = list.get_children().filter(c =>
            c.has_style_class_name?.('event-box') || c.has_style_class_name?.(ROW_CLASS));
        if (rows.length === 0)
            return;
        const events = section._eventSource.getEvents(section._startDate, section._endDate);
        if (events.length !== rows.length) {
            warn(`${rows.length} rows but ${events.length} events; rows left stock`);
            return;
        }
        const boxOf = row => (row.has_style_class_name(ROW_CLASS) ? row.get_child() : row);
        for (let i = 0; i < rows.length; i++) {
            if (boxOf(rows[i])?.get_first_child()?.text !== events[i].summary) {
                warn(`row ${i} does not match its event; rows left stock`);
                return;
            }
        }

        const date = new Date(section._startDate);
        let wrapped = 0;
        rows.forEach((row, i) => {
            const event = {id: events[i].id, summary: events[i].summary};
            if (row.has_style_class_name(ROW_CLASS)) {
                row._calendarClick = {event, date};
                return;
            }
            const button = new St.Button({
                style_class: ROW_CLASS,
                can_focus: true,
                track_hover: true,
                reactive: true,
                x_expand: true,
                accessible_name: event.summary,
            });
            button.set_cursor_type?.(Clutter.CursorType.POINTER);
            list.replace_child(row, button);
            button.set_child(row);
            button._calendarClick = {event, date};
            button.connect('clicked', () => this._onEventClicked(button));
            wrapped++;
        });
        if (wrapped)
            dbg(`wrapped ${wrapped} event row(s) for ${ymd(date)}`);
    }

    _onEventClicked(button) {
        try {
            const info = button._calendarClick;
            if (!info)
                return;
            closeMenu();
            openEvent(info.event.id, info.date);
        } catch (e) {
            warn('event click failed:', e);
        }
    }
}
