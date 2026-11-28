/**
 * App Quit, implementation 4 (loaded by extension.js): phase 1 + "Mac style"
 * for usage apps. impl-3 = impl-2 + the menus of a BACKGROUND usage app drop
 * "New Window" and "Launch using ... Graphics Card" (both only relaunch a
 * stopped app; see menu-labels.js). Quit, Pin/Unpin and desktop actions stay.
 * impl-4 = impl-3 + overlay windows of support apps (support-apps.txt
 * `overlay-title="..."`, e.g. Vocalinux's always-mapped dictation orb) are kept
 * out of the overview, workspace thumbnails, Alt+Tab/Super+Tab, the window
 * switcher, app menus' window lists and dock previews: their `skip_taskbar`
 * reads true for JS readers only (a per-window shadow property, no notify).
 * Mutter itself, input, focus and painting are untouched; nothing is patched
 * on any prototype, so hide-minimized / workspace-islands filters (which call
 * the stock ones) chain naturally. Lists now parse with select-3.js.
 *
 * Phase 1 (unchanged): "Quit" in an app icon menu really ends the app. After
 * the graceful close: no windows within 10 s -> ABORT (save dialog); else
 * re-validate, SIGTERM, 4 s, SIGKILL (select-2.js, sigsafe.py).
 *
 * Phase 2, only for the apps in ~/.config/app-quit/usage-apps.txt:
 *  - an app that hid itself (no windows, its own processes alive; also one
 *    that started hidden at login) stays in the Ubuntu Dock as running: one
 *    dot when pinned, kept after the separator when not;
 *  - clicking it shows it again: the app's tray item (StatusNotifierItem
 *    Activate via ubuntu-appindicators, or a click on a legacy XEmbed icon);
 *    app.activate() (= relaunch) only as a fallback, never for `norelaunch`;
 *  - its dock menu shows "Quit" (the dock's own item, made visible): straight
 *    to SIGTERM -> SIGKILL with all phase-1 safety rules, no window wait;
 *  - its top-bar tray icon is hidden while this extension is enabled.
 * Apps in ~/.config/app-quit/support-apps.txt are never force-killed, not even
 * by Quit, their processes are protected inside every other app's kill set, and
 * they are left out of the dock's running section (pinned ones stay; the app
 * grid, folders, search, Alt+Tab and their tray icons are untouched).
 *
 * Hooking. Menus: signals only (see impl-1: each PopupMenu in Main.uiGroup,
 * its 'activate' relay and 'open-state-changed'). Dock: three methods wrapped
 * with SafeInjector, which never restores over another extension's wrapper
 * (it leaves an inert pass-through instead):
 *   DockDash._redisplay                   appSystem.get_running() for that call:
 *                                         + background usage apps, - support apps
 *   DockAbstractAppIcon._updateRunningState  running = true, windowsCount >= 1
 *   DockAbstractAppIcon.activate          background usage app -> restore
 * and stock AppIcon.activate (app grid) the same way. Nobody else wraps
 * _redisplay/_updateRunningState; dock-pull-window wraps activate (chained).
 *
 * D-Bus io.github.zdong104.AppQuit (object path from the name): DryRun(s), Pending(), Background()
 * (read-only state of usage/support apps and tray items); Quit(s) only if DEBUG.
 */
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {AppMenu} from 'resource:///org/gnome/shell/ui/appMenu.js';
import {AppIcon} from 'resource:///org/gnome/shell/ui/appDisplay.js';
import {ExtensionState} from 'resource:///org/gnome/shell/misc/extensionUtils.js';

import Gettext from 'gettext';

import * as Sel from './select-3.js';
import {relaunchLabels, relaunchItems} from './menu-labels.js';

Gio._promisify(Gio.Subprocess.prototype, 'communicate_utf8_async');
Gio._promisify(Gio.DBusConnection.prototype, 'call');

const TAG = '[app-quit]';
const DEBUG = false;
const WINDOW_TIMEOUT_MS = 10000;
const POLL_MS = 250;
const GRACE_MS = 1500;
const TERM_WAIT_MS = 4000;
const LIVENESS_MS = 1500;      // background roots still alive?
const RESCAN_MS = 60000;       // slow full rescan (apps hidden at login without a tray item)
const STARTUP_SCANS = [1500, 8000, 25000, 60000];
const RESTORE_WAIT_MS = 2500;
// The dock Ubuntu ships (and preload enables). The upstream Dash to Dock
// extension is not hooked in this copy.
const DOCK_UUIDS = ['ubuntu-dock@ubuntu.com'];
const BUS_NAME = 'io.github.zdong104.AppQuit';
const OBJECT_PATH = `/${BUS_NAME.replaceAll('.', '/')}`;
const IFACE = `<node>
  <interface name="io.github.zdong104.AppQuit">
    <method name="DryRun"><arg type="s" direction="in" name="appId"/><arg type="s" direction="out" name="report"/></method>
    <method name="Pending"><arg type="s" direction="out" name="report"/></method>
    <method name="Background"><arg type="s" direction="out" name="report"/></method>${DEBUG ? `
    <method name="Quit"><arg type="s" direction="in" name="appId"/><arg type="s" direction="out" name="report"/></method>` : ''}
  </interface>
</node>`;

const DEFAULT_USAGE = `# App Quit "usage apps" (Mac style): hiding to the tray keeps the app in the dock,
# a dock click shows it again (tray item Activate), dock "Quit" ends it, and its
# top-bar tray icon is hidden. One desktop id per line; optional hints when the
# Exec line is a script/interpreter: argv0=NAME comm=NAME exe=PATH; flag
# norelaunch = never relaunch to show it (a relaunch of Teams leaves stuck forwarders).
wechat.desktop
com.anthropic.Claude.desktop
`;
const DEFAULT_SUPPORT = `# App Quit "support apps": never force-killed, not even by "Quit" (graceful close
# only), their processes are protected inside every other app's kill set, and
# their tray icons are left alone. Same format as usage-apps.txt, plus
# overlay-title="TITLE": a window of the app with exactly that title is an
# overlay, kept out of the overview, workspace thumbnails and Alt+Tab.
vocalinux.desktop comm=vocalinux overlay-title="Vocalinux Dictation"
localsend_localsend.desktop comm=localsend_app
localsend.desktop comm=localsend_app
`;

const HERE = GLib.path_get_dirname(GLib.filename_from_uri(import.meta.url)[0]);
const log = msg => console.log(`${TAG} ${msg}`);
const brief = list => list.map(m => `${m.pid}:${m.comm}`).join(' ');
const nowMs = () => GLib.get_monotonic_time() / 1000;
const decoder = new TextDecoder();

function procStart(pid) {
    try {
        const s = decoder.decode(GLib.file_get_contents(`/proc/${pid}/stat`)[1]);
        return s.slice(s.lastIndexOf(')') + 2).split(' ')[19];
    } catch {
        return null;
    }
}

/** Wraps prototype methods; never restores over a wrapper someone added later. */
class SafeInjector {
    constructor() {
        this._list = [];
    }

    wrap(proto, name, make) {
        const prev = proto[name];
        if (typeof prev !== 'function')
            throw new Error(`${name} is not a method`);
        const hadOwn = Object.hasOwn(proto, name);
        const state = {active: true};
        const body = make(prev);
        const wrapper = function (...args) {
            return state.active ? body.apply(this, args) : prev.apply(this, args);
        };
        wrapper.__appQuitWrapper = true;
        proto[name] = wrapper;
        this._list.push({proto, name, prev, hadOwn, wrapper, state});
    }

    clear() {
        for (const e of this._list.reverse()) {
            e.state.active = false;
            if (e.proto[e.name] === e.wrapper) {
                if (e.hadOwn)
                    e.proto[e.name] = e.prev;
                else
                    delete e.proto[e.name];
            } else {
                log(`${e.name} was wrapped again on top of app-quit; left an inert pass-through`);
            }
        }
        this._list = [];
    }
}

export class Impl {
    constructor(extension) {
        this._extension = extension;
    }

    enable() {
        const cred = new Gio.Credentials();
        this._selfPid = cred.get_unix_pid();
        this._uid = cred.get_unix_user();
        this._flows = new Map();
        this._menus = new Set();
        this._extraItems = new Map();   // AppMenu -> our "Quit" item for background apps
        this._enabled = true;
        this._timers = new Set();
        this._inj = new SafeInjector();
        this._bg = new Map();           // appId -> {roots, members, since}
        this._lastWin = new Map();      // appId -> [{pid, start}] while it had windows
        this._sets = new Map();         // appId -> select() result (usage apps present)
        this._supportSets = new Map();
        this._tray = new Map();         // status icon -> {key, pid, appId, hidden, ...}
        this._busPid = new Map();
        this._appSignals = [];
        this._adopted = new Set();      // DockDash instances whose deferred redisplay we re-registered
        this._relaunch = relaunchLabels([s => Gettext.dgettext('dashtodock', s),
            s => Gettext.dgettext('gnome-shell', s)]);
        this._trimmedAppMenus = new Set();
        this._overlayWins = new Set();   // MetaWindows whose skip_taskbar we shadow
        this._overlayWatch = new Map();  // MetaWindow -> signal ids (windows of overlay-rule apps)

        Main.uiGroup.connectObject('child-added', (_g, actor) => this._hookActor(actor), this);
        for (const actor of Main.uiGroup.get_children())
            this._hookActor(actor);

        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);
        this._nameId = Gio.bus_own_name_on_connection(Gio.DBus.session, BUS_NAME,
            Gio.BusNameOwnerFlags.NONE, null, null);

        this._loadLists();
        this._watchConfig();

        // overlay windows of support apps
        global.display.connectObject('window-created', (_d, win) =>
            this._timeout(50, () => this._checkOverlay(win)), this);
        Shell.WindowTracker.get_default().connectObject('tracked-windows-changed',
            () => this._schedule('overlays', 100), this);
        this._syncOverlays();

        // stock app grid icons: background usage app -> restore instead of launch
        this._inj.wrap(AppIcon.prototype, 'activate', prev => {
            const self = this;
            return function (...args) {
                if (self._isBg(this.app)) {
                    self._restore(this.app, Clutter.get_current_event(), 'app grid');
                    Main.overview.hide();
                    return undefined;
                }
                return prev.apply(this, args);
            };
        });

        Shell.AppSystem.get_default().connectObject('app-state-changed', (_s, app) => this._onAppState(app), this);
        this._sniSub = Gio.DBus.session.signal_subscribe(null, 'org.kde.StatusNotifierWatcher', null,
            '/StatusNotifierWatcher', null, Gio.DBusSignalFlags.NONE, () => this._schedule('tray', 400));
        for (const box of [Main.panel._rightBox, Main.panel._centerBox, Main.panel._leftBox])
            box?.connectObject('child-added', () => this._schedule('tray', 400), this);

        Main.extensionManager.connectObject('extension-state-changed', (_m, ext) => {
            if (DOCK_UUIDS.includes(ext?.uuid) && ext.state === ExtensionState.ACTIVE) {
                if (this._dockMod)
                    this._timeout(200, () => this._refreshDock(null)); // new docks: adopt their dashes
                else
                    this._hookDock().catch(e => console.error(`${TAG} dock: ${e}`));
            }
            if (ext?.uuid === 'ubuntu-appindicators@ubuntu.com')
                this._schedule('tray', 800);
        }, this);
        this._hookDock().catch(e => console.error(`${TAG} dock: ${e}`));

        for (const ms of STARTUP_SCANS)
            this._timeout(ms, () => this._rescan('startup'));
        this._every(LIVENESS_MS, () => this._liveness());
        this._every(RESCAN_MS, () => this._rescan('periodic'));
    }

    disable() {
        this._enabled = false;
        for (const id of this._timers)
            GLib.source_remove(id);
        this._timers.clear();
        for (const flow of this._flows.values()) {
            if (flow.timer)
                GLib.source_remove(flow.timer);
            flow.timer = 0;
            flow.cancelled = true;
            log(`${flow.appId}: extension disabled, pending quit cancelled (nothing more is signalled)`);
        }
        this._flows.clear();
        if (this._sniSub)
            Gio.DBus.session.signal_unsubscribe(this._sniSub);
        this._sniSub = 0;
        this._configMonitor?.cancel();
        this._configMonitor = null;
        for (const [app, id] of this._appSignals)
            app.disconnect(id);
        this._appSignals = [];
        Shell.AppSystem.get_default().disconnectObject(this);
        for (const box of [Main.panel._rightBox, Main.panel._centerBox, Main.panel._leftBox])
            box?.disconnectObject(this);
        Main.extensionManager.disconnectObject(this);
        for (const rec of this._tray.values())
            this._unhideIcon(rec);
        this._tray.clear();
        for (const item of this._extraItems.values())
            item.destroy();
        this._extraItems.clear();
        for (const menu of this._trimmedAppMenus) {
            try {
                menu._updateNewWindowItem?.();
                menu._updateGpuItem?.();
            } catch {}
        }
        this._trimmedAppMenus.clear();
        global.display.disconnectObject(this);
        Shell.WindowTracker.get_default().disconnectObject(this);
        for (const win of [...this._overlayWins])
            this._showOverlayWin(win, true);
        for (const [win, ids] of this._overlayWatch) {
            for (const id of ids) {
                try {
                    win.disconnect(id);
                } catch {}
            }
        }
        this._overlayWatch.clear();
        for (const menu of this._menus)
            menu.disconnectObject(this);
        this._menus.clear();
        Main.uiGroup.disconnectObject(this);
        this._bg.clear();
        this._inj.clear();
        this._refreshDock(null); // background icons go, support apps come back
        for (const dash of this._adopted) {
            if (dash._workId === dash.__appQuitWork)
                dash._workId = dash.__appQuitOrigWork;
            delete dash.__appQuitWork;
            delete dash.__appQuitOrigWork;
            dash.disconnectObject(this);
        }
        this._adopted.clear();
        this._dockMod = null;
        if (this._nameId)
            Gio.bus_unown_name(this._nameId);
        this._nameId = 0;
        this._dbus?.unexport();
        this._dbus = null;
    }

    _timeout(ms, fn) {
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._timers.delete(id);
            try {
                fn();
            } catch (e) {
                console.error(`${TAG} ${e}\n${e.stack}`);
            }
            return GLib.SOURCE_REMOVE;
        });
        this._timers.add(id);
        return id;
    }

    _every(ms, fn) {
        const id = GLib.timeout_add(GLib.PRIORITY_LOW, ms, () => {
            try {
                fn();
            } catch (e) {
                console.error(`${TAG} ${e}\n${e.stack}`);
            }
            return GLib.SOURCE_CONTINUE;
        });
        this._timers.add(id);
    }

    _schedule(kind, ms) {
        if (this._pending?.has(kind))
            return;
        (this._pending ??= new Set()).add(kind);
        this._timeout(ms, () => {
            this._pending.delete(kind);
            if (kind === 'overlays')
                this._syncOverlays();
            else
                this._rescan(kind);
        });
    }

    // ---- overlay windows (support-apps.txt overlay-title=) -----------------------------

    _syncOverlays() {
        if (!this._enabled)
            return;
        for (const actor of global.get_window_actors()) {
            const win = actor.get_meta_window?.() ?? actor.meta_window;
            if (win)
                this._checkOverlay(win);
        }
        for (const win of [...this._overlayWins])
            this._checkOverlay(win);
    }

    _checkOverlay(win) {
        if (!this._enabled || !win || win.is_override_redirect?.())
            return;
        let titles = null, appId = null;
        try {
            const app = Shell.WindowTracker.get_default().get_window_app(win);
            appId = app?.get_id() ?? null;
            titles = appId ? this._overlayRules?.get(appId) ?? null : null;
        } catch {
            return; // unmanaged meanwhile
        }
        if (titles && !this._overlayWatch.has(win)) {
            this._overlayWatch.set(win, [
                win.connect('notify::title', () => this._checkOverlay(win)),
                win.connect('unmanaged', () => {
                    this._overlayWatch.delete(win);
                    this._overlayWins.delete(win);
                }),
            ]);
        }
        const want = !!titles && titles.has(win.get_title() ?? '');
        if (want && !this._overlayWins.has(win)) {
            for (const k of ['skip_taskbar', 'skipTaskbar'])
                Object.defineProperty(win, k, {get: () => true, configurable: true});
            // No notify::skip-taskbar: C listeners (ShellApp) would re-read the real,
            // unchanged value; JS readers see the shadow on their next pass (an
            // overview open at this exact moment updates when it is reopened).
            this._overlayWins.add(win);
            log(`${appId}: overlay window "${win.get_title()}" kept out of the overview, thumbnails and switchers`);
        } else if (!want && this._overlayWins.has(win)) {
            this._showOverlayWin(win, false);
        }
    }

    _showOverlayWin(win, quiet) {
        delete win.skip_taskbar;
        delete win.skipTaskbar;
        this._overlayWins.delete(win);
        if (!quiet)
            log(`overlay rule no longer matches "${win.get_title?.()}"; listed normally again`);
    }

    // ---- lists ------------------------------------------------------------------------

    _configDir() {
        return `${GLib.get_user_config_dir()}/app-quit`;
    }

    _loadLists() {
        const dir = this._configDir();
        GLib.mkdir_with_parents(dir, 0o755);
        const read = (name, seed) => {
            const path = `${dir}/${name}`;
            if (!GLib.file_test(path, GLib.FileTest.EXISTS)) {
                GLib.file_set_contents(path, seed);
                log(`created ${path}`);
            }
            try {
                return decoder.decode(GLib.file_get_contents(path)[1]);
            } catch {
                return seed;
            }
        };
        const oldSupport = new Set(this._support?.keys() ?? []);
        let supportText = read('support-apps.txt', DEFAULT_SUPPORT);
        // one-time: the line impl-2 seeded gets the overlay rule
        const seeded = /^vocalinux\.desktop comm=vocalinux[ \t]*$/m;
        if (seeded.test(supportText) && !/overlay-title=/.test(supportText)) {
            supportText = supportText.replace(seeded, 'vocalinux.desktop comm=vocalinux overlay-title="Vocalinux Dictation"');
            try {
                GLib.file_set_contents(`${dir}/support-apps.txt`, supportText);
                log('support-apps.txt: added overlay-title="Vocalinux Dictation" to the vocalinux line');
            } catch (e) {
                console.warn(`${TAG} cannot update support-apps.txt: ${e}`);
            }
        }
        const support = Sel.parseAppList(supportText);
        this._overlayRules = new Map(support.filter(e => e.overlayTitle?.length)
            .map(e => [e.id, new Set(e.overlayTitle)]));
        this._support = new Map(support.map(e => [e.id, e]));
        this._usage = new Map(Sel.parseAppList(read('usage-apps.txt', DEFAULT_USAGE))
            .filter(e => !this._support.has(e.id)).map(e => [e.id, e]));
        for (const [app, id] of this._appSignals)
            app.disconnect(id);
        this._appSignals = [];
        for (const id of this._usage.keys()) {
            const app = Shell.AppSystem.get_default().lookup_app(id);
            if (!app)
                continue;
            this._appSignals.push([app, app.connect('windows-changed', () => this._recordWindows(app))]);
            this._recordWindows(app);
        }
        log(`usage apps: ${[...this._usage.keys()].join(', ') || '-'}; support apps: ${[...this._support.keys()].join(', ') || '-'}`);
        if (this._dockMod && [...this._support.keys()].join() !== [...oldSupport].join())
            this._refreshDock(null);
    }

    _watchConfig() {
        try {
            this._configMonitor = Gio.File.new_for_path(this._configDir())
                .monitor_directory(Gio.FileMonitorFlags.NONE, null);
            this._configMonitor.connect('changed', (_m, file) => {
                if (!/-apps\.txt$/.test(file.get_basename()))
                    return;
                if (this._reloadId)
                    return;
                this._reloadId = this._timeout(500, () => {
                    this._reloadId = 0;
                    this._loadLists();
                    this._rescan('lists changed');
                    this._syncOverlays();
                });
            });
        } catch (e) {
            console.warn(`${TAG} cannot watch ${this._configDir()}: ${e}`);
        }
    }

    _recordWindows(app) {
        const wins = app.get_windows().map(w => w.get_pid()).filter(p => p > 0);
        if (wins.length) {
            this._lastWin.set(app.get_id(), [...new Set(wins)].map(pid => ({pid, start: procStart(pid)}))
                .filter(r => r.start));
        }
    }

    // ---- menus (signals only) ----------------------------------------------------------

    _hookActor(actor) {
        const menu = actor?._delegate;
        if (!(menu instanceof PopupMenu.PopupMenu) || this._menus.has(menu))
            return;
        this._menus.add(menu);
        menu.connectObject(
            'activate', (_m, item) => this._onItemActivated(menu, item),
            'open-state-changed', (_m, open) => {
                if (open && menu instanceof AppMenu)
                    this._syncAppMenu(menu);
                else if (open && menu._quitMenuItem !== undefined)
                    this._trimDockMenu(menu);
            },
            'destroy', () => {
                this._menus.delete(menu);
                this._extraItems.delete(menu);
                this._trimmedAppMenus.delete(menu);
            },
            this);
    }

    /** Dock menu (rebuilt on every popup) of a background usage app: no relaunch items. */
    _trimDockMenu(menu) {
        try {
            const app = menu.sourceActor?.app;
            if (!this._isBg(app))
                return;
            const hide = relaunchItems(menu._getMenuItems(), this._relaunch);
            for (const item of hide)
                item.visible = false;
            if (hide.length)
                log(`${app.get_id()}: dock menu of a background app without ${hide.map(i => `"${i.label.text}"`).join(', ')}`);
        } catch (e) {
            console.error(`${TAG} dock menu: ${e}`);
        }
    }

    /** Stock AppMenu hides "Quit" for a stopped app; show ours for a background usage app. */
    _syncAppMenu(menu) {
        try {
            const bg = this._isBg(menu._app);
            if (bg) {
                // same relaunch-only items in the app grid menu (persistent menu:
                // stock re-evaluates them on the next app state change, disable too)
                for (const item of [menu._newWindowItem, menu._onGpuMenuItem])
                    if (item)
                        item.visible = false;
                this._trimmedAppMenus.add(menu);
            } else if (this._trimmedAppMenus.delete(menu)) {
                menu._updateNewWindowItem?.();   // stock decides again
                menu._updateGpuItem?.();
            }
            let item = this._extraItems.get(menu);
            if (!item && bg) {
                item = new PopupMenu.PopupMenuItem('Quit');
                item.connect('activate', () => {
                    if (menu._app)
                        this.quitRequested(menu._app, 'app menu');
                });
                const items = menu._getMenuItems();
                const at = items.indexOf(menu._quitItem);
                menu.addMenuItem(item, at >= 0 ? at : items.length);
                this._extraItems.set(menu, item);
            }
            if (item)
                item.visible = bg;
        } catch (e) {
            console.error(`${TAG} app menu: ${e}`);
        }
    }

    _onItemActivated(menu, item) {
        try {
            let app = null, via = null;
            if (menu instanceof AppMenu && item && item === menu._quitItem) {
                app = menu._app;
                via = 'app menu';
            } else if (item && item === menu._quitMenuItem && menu.sourceActor?.app instanceof Shell.App) {
                app = menu.sourceActor.app;
                via = 'dock menu';
            }
            if (app)
                this.quitRequested(app, via);
        } catch (e) {
            console.error(`${TAG} ${e}\n${e.stack}`);
        }
    }

    // ---- dock ---------------------------------------------------------------------------

    async _hookDock() {
        if (this._dockMod || this._dockHooking)
            return;
        const ext = DOCK_UUIDS.map(u => Main.extensionManager.lookup(u))
            .find(e => e?.state === ExtensionState.ACTIVE && e.dir);
        if (!ext)
            return;
        this._dockHooking = true;
        try {
            const url = n => ext.dir.get_child(n).get_uri();
            const [appIcons, dash, docking] = await Promise.all([import(url('appIcons.js')),
                import(url('dash.js')), import(url('docking.js'))]);
            if (!this._enabled)
                return;
            const Icon = appIcons.DockAbstractAppIcon?.prototype;
            const Dash = dash.DockDash?.prototype;
            for (const [proto, m] of [[Icon, '_updateRunningState'], [Icon, 'activate'], [Dash, '_redisplay']]) {
                if (typeof proto?.[m] !== 'function') {
                    console.warn(`${TAG} ${ext.uuid}: ${m} not found; background apps stay stock in the dock`);
                    return;
                }
            }
            const self = this;
            // Only this dock's list of running apps changes, for this one call: background
            // usage apps are added, support apps removed (a pinned support app still
            // comes from the favorites). Shell.App state, the app grid, folders,
            // search and Alt+Tab never see this.
            this._inj.wrap(Dash, '_redisplay', prev => function (...args) {
                const extra = self._bgApps();
                const drop = self._support ?? new Map();
                const sys = this._appSystem;
                if ((!extra.length && !drop.size) || !sys)
                    return prev.apply(this, args);
                const hadOwn = Object.hasOwn(sys, 'get_running');
                const own = sys.get_running;
                sys.get_running = function () {
                    const r = own.call(sys).filter(a => !drop.has(a.get_id()));
                    for (const a of extra) {
                        if (!r.includes(a))
                            r.push(a);
                    }
                    return r;
                };
                try {
                    return prev.apply(this, args);
                } finally {
                    if (hadOwn)
                        sys.get_running = own;
                    else
                        delete sys.get_running;
                }
            });
            this._inj.wrap(Icon, '_updateRunningState', prev => function (...args) {
                const r = prev.apply(this, args);
                try {
                    if (self._isBg(this.app)) {
                        if (!this.windowsCount)
                            this.windowsCount = 1; // one dot, and the dock's own "Quit" item shows
                        this.running = true;
                    }
                } catch (e) {
                    console.error(`${TAG} running state: ${e}`);
                }
                return r;
            });
            this._inj.wrap(Icon, 'activate', prev => function (...args) {
                if (self._isBg(this.app)) {
                    const ev = Clutter.get_current_event();
                    const mods = ev ? ev.get_state() : 0;
                    if (!(mods & Clutter.ModifierType.CONTROL_MASK)) {
                        self._restore(this.app, ev, 'dock');
                        Main.overview.hide();
                        return undefined;
                    }
                }
                return prev.apply(this, args);
            });
            this._dockMod = {docking};
            log(`hooked ${ext.uuid}`);
            this._refreshDock(null);
        } finally {
            this._dockHooking = false;
        }
    }

    _docks() {
        try {
            return this._dockMod?.docking?.DockManager?.getDefault?.()?._allDocks ?? [];
        } catch {
            return [];
        }
    }

    /**
     * The dash registers `this._redisplay.bind(this)` as deferred work when it is
     * built, so its queued redisplays never look at the prototype. Re-register it
     * as `() => dash._redisplay()` (the prototype chain, i.e. our wrapper and
     * anyone else's); disable() puts the original work id back.
     */
    _adoptDash(dash) {
        if (!dash?._box || dash.__appQuitWork || !this._enabled)
            return;
        dash.__appQuitOrigWork = dash._workId;
        dash.__appQuitWork = dash._workId = Main.initializeDeferredWork(dash._box, () => dash._redisplay());
        this._adopted.add(dash);
        dash.connectObject('destroy', () => this._adopted.delete(dash), this);
    }

    _refreshDock(ids) {
        for (const dock of this._docks()) {
            try {
                this._adoptDash(dock.dash);
                dock.dash?._queueRedisplay?.();
                for (const icon of dock.dash?.getAppIcons?.() ?? []) {
                    if (!ids || ids.has(icon.app?.get_id()))
                        icon._updateState?.();
                }
            } catch (e) {
                console.error(`${TAG} dock refresh: ${e}`);
            }
        }
    }

    _bgApps() {
        const sys = Shell.AppSystem.get_default();
        return [...this._bg.keys()].map(id => sys.lookup_app(id)).filter(a => a && this._isBg(a));
    }

    _isBg(app) {
        if (!app || !this._enabled)
            return false;
        const id = app.get_id();
        return this._bg.has(id) && !this._flows.has(id) && app.get_windows().length === 0;
    }

    // ---- background detection --------------------------------------------------------------

    _onAppState(app) {
        const id = app.get_id();
        if (!this._usage?.has(id))
            return;
        if (app.get_windows().length === 0 && !this._flows.has(id))
            this._rescan(`${id} has no windows`); // now, before the dock's queued redisplay runs
        else if (this._bg.has(id))
            this._rescan(`${id} shows windows`);
    }

    /** Start points for the climb: signature, last window owners, tray owners. */
    _starts(table, app, entry, opts) {
        const id = app.get_id();
        const exec = this._exec(app);
        const set = new Map();
        for (const s of Sel.signature(table, {appId: id, exec, ...entry}, opts))
            set.set(s.pid, s.why);
        for (const w of this._lastWin.get(id) ?? []) {
            if (table.info(w.pid)?.start === w.start)
                set.set(w.pid, 'last window owner');
        }
        for (const rec of this._tray.values()) {
            if (rec.appId === id && rec.pid > 0 && table.info(rec.pid))
                set.set(rec.pid, 'tray item owner');
        }
        for (const w of app.get_windows()) {
            if (w.get_pid() > 0)
                set.set(w.get_pid(), 'window owner');
        }
        return set;
    }

    _exec(app) {
        try {
            return app.get_app_info()?.get_commandline() ?? null;
        } catch {
            return null;
        }
    }

    _rescan(why) {
        if (!this._enabled || !this._usage)
            return;
        const t0 = nowMs();
        const table = new Sel.ProcTable();
        const opts = this._opts(table);
        const sys = Shell.AppSystem.get_default();
        const sets = new Map();
        const bg = new Map();
        for (const [id, entry] of this._usage) {
            const app = sys.lookup_app(id);
            if (!app)
                continue;
            const starts = this._starts(table, app, entry, opts);
            if (!starts.size)
                continue;
            const res = Sel.select(table, {appId: id, name: app.get_name(), windowPids: [...starts.keys()],
                exec: this._exec(app)}, opts);
            res.startWhy = starts;
            sets.set(id, res);
            if (app.get_windows().length === 0 && !this._flows.has(id) && res.verdict === 'kill' && res.roots.length)
                bg.set(id, {roots: res.roots, members: res.members, since: this._bg.get(id)?.since ?? nowMs()});
        }
        this._sets = sets;
        const changed = new Set();
        for (const id of new Set([...bg.keys(), ...this._bg.keys()])) {
            if (bg.has(id) !== this._bg.has(id))
                changed.add(id);
        }
        this._bg = bg;
        for (const id of changed) {
            const b = bg.get(id);
            log(b ? `${id}: in the background (no windows; roots ${brief(b.roots)}, ${b.members.length} processes)` +
                ' -> kept in the dock' : `${id}: no longer in the background`);
        }
        if (changed.size)
            this._refreshDock(changed);
        this._syncTray(table);
        const ms = nowMs() - t0;
        if (changed.size || ms > 80)
            log(`rescan (${why}): ${bg.size} background, ${ms.toFixed(1)} ms`);
    }

    _liveness() {
        for (const dock of this._docks()) {
            if (dock.dash && !dock.dash.__appQuitWork) { // a dock built after we hooked
                this._refreshDock(null);
                break;
            }
        }
        for (const [id, b] of this._bg) {
            if (b.roots.some(r => procStart(r.pid) !== r.start)) {
                this._rescan(`${id}: a background root exited`);
                return;
            }
        }
    }

    /** select() inputs; support apps' processes count as windows of other apps (protected). */
    _opts(table) {
        const windows = this._windowMap();
        const base = {selfPid: this._selfPid, uid: this._uid,
            cgroupBase: `/user.slice/user-${this._uid}.slice/user@${this._uid}.service`};
        const sys = Shell.AppSystem.get_default();
        this._supportSets = new Map();
        for (const [id, e] of this._support ?? []) {
            const app = sys.lookup_app(id);
            const sig = Sel.signature(table, {appId: id, exec: app ? this._exec(app) : null, includeScope: true, ...e},
                {...base, windows});
            for (const s of sig) {
                let set = windows.get(s.pid);
                if (!set)
                    windows.set(s.pid, set = new Set());
                set.add(`support:${id}`);
            }
            if (sig.length)
                this._supportSets.set(id, {members: sig, roots: sig});
        }
        return {...base, windows};
    }

    _windowMap() {
        const tracker = Shell.WindowTracker.get_default();
        const map = new Map();
        const add = (pid, id) => {
            if (!(pid > 0))
                return;
            let s = map.get(pid);
            if (!s)
                map.set(pid, s = new Set());
            s.add(id);
        };
        for (const actor of global.get_window_actors()) {
            const w = actor.get_meta_window?.() ?? actor.meta_window;
            if (!w || w.is_override_redirect?.())
                continue;
            const app = tracker.get_window_app(w);
            add(w.get_pid(), app ? app.get_id() : `untracked-window-${w.get_id?.() ?? w.get_pid()}`);
        }
        for (const app of Shell.AppSystem.get_default().get_running()) {
            for (const w of app.get_windows())
                add(w.get_pid(), app.get_id());
        }
        return map;
    }

    // ---- top-bar tray icons ---------------------------------------------------------------

    _statusIcons() {
        return Object.entries(Main.panel.statusArea)
            .filter(([k, v]) => k.startsWith('appindicator-') && v && (v._indicator || v._icon));
    }

    _syncTray(table) {
        const seen = new Set();
        for (const [key, icon] of this._statusIcons()) {
            seen.add(icon);
            let rec = this._tray.get(icon);
            if (!rec) {
                rec = {key, icon, pid: 0, appId: null, hidden: false};
                this._tray.set(icon, rec);
                icon.connectObject('destroy', () => {
                    this._tray.delete(icon);
                }, this);
            }
            if (!rec.pid) {
                if (icon._indicator) {
                    const bus = icon._indicator.busName;
                    if (this._busPid.has(bus))
                        rec.pid = this._busPid.get(bus);
                    else
                        this._fetchBusPid(bus);
                } else {
                    rec.pid = icon._icon?.pid ?? 0;
                    rec.legacy = true;
                }
            }
            if (!rec.pid)
                continue;
            const app = Sel.ownerApp(table, rec.pid, this._sets);
            const support = app ? null : Sel.ownerApp(table, rec.pid, this._supportSets);
            if (app !== rec.appId || support !== rec.supportId) {
                log(`tray ${key} (owner ${rec.pid} ${table.info(rec.pid)?.comm ?? '?'}): ` +
                    `${app ? `usage app ${app}, icon hidden` : support ? `support app ${support}, left alone` : 'not listed, left alone'}`);
            }
            rec.appId = app;
            rec.supportId = support;
            if (app)
                this._hideIcon(rec);
            else
                this._unhideIcon(rec);
        }
        for (const [icon, rec] of this._tray) {
            if (!seen.has(icon)) {
                this._unhideIcon(rec);
                this._tray.delete(icon);
            }
        }
    }

    async _fetchBusPid(bus) {
        if (!bus || this._busPid.has(bus))
            return;
        this._busPid.set(bus, 0);
        try {
            const r = await Gio.DBus.session.call('org.freedesktop.DBus', '/org/freedesktop/DBus',
                'org.freedesktop.DBus', 'GetConnectionUnixProcessID', new GLib.Variant('(s)', [bus]),
                new GLib.VariantType('(u)'), Gio.DBusCallFlags.NONE, 2000, null);
            this._busPid.set(bus, r.deepUnpack()[0]);
            if (this._enabled)
                this._schedule('tray', 50);
        } catch (e) {
            this._busPid.delete(bus);
            console.warn(`${TAG} owner of ${bus}: ${e.message}`);
        }
    }

    _hideIcon(rec) {
        if (rec.hidden)
            return;
        rec.hidden = true;
        rec.icon.visible = false;
        rec.visId = rec.icon.connect('notify::visible', () => {
            if (rec.hidden && !rec.peeking && rec.icon.visible)
                rec.icon.visible = false;
        });
    }

    _unhideIcon(rec) {
        if (!rec.hidden)
            return;
        rec.hidden = false;
        if (rec.visId)
            rec.icon.disconnect(rec.visId);
        rec.visId = 0;
        try {
            if (rec.icon._indicator && rec.icon._showIfReady)
                rec.icon._showIfReady();   // appindicators decides (Passive items stay hidden)
            else
                rec.icon.visible = true;
        } catch {
            rec.icon.visible = true;
        }
    }

    // ---- restore a background app ---------------------------------------------------------

    async _waitWindow(app, ms) {
        const t0 = nowMs();
        while (nowMs() - t0 < ms) {
            if (app.get_windows().length)
                return true;
            // eslint-disable-next-line no-await-in-loop
            await new Promise(r => this._timeout(100, r));
            if (!this._enabled)
                return false;
        }
        return app.get_windows().length > 0;
    }

    async _restore(app, ev, via) {
        const id = app.get_id();
        if (this._restoring?.has(id))
            return;
        (this._restoring ??= new Set()).add(id);
        try {
            const entry = this._usage.get(id);
            const items = [...this._tray.values()].filter(r => r.appId === id);
            const time = ev?.get_time?.() || global.get_current_time();
            const [x, y] = ev?.get_coords?.() ?? [0, 0];
            for (const rec of items) {
                const ind = rec.icon._indicator;
                if (ind && ind.supportsActivation !== false) {
                    log(`${id} (${via}): showing it again through its tray item ${rec.key} (SNI Activate)`);
                    ind.open(Math.round(x), Math.round(y), time)?.catch?.(e => console.warn(`${TAG} Activate: ${e}`));
                } else if (rec.icon._icon?.click && ev) {
                    log(`${id} (${via}): clicking its legacy tray icon ${rec.key}`);
                    rec.peeking = true;
                    rec.icon.visible = true;
                    // eslint-disable-next-line no-await-in-loop
                    await new Promise(r => this._timeout(250, r));
                    try {
                        rec.icon._icon.click(ev);
                    } finally {
                        this._timeout(600, () => {
                            rec.peeking = false;
                            if (rec.hidden)
                                rec.icon.visible = false;
                        });
                    }
                } else {
                    continue;
                }
                // eslint-disable-next-line no-await-in-loop
                if (await this._waitWindow(app, RESTORE_WAIT_MS)) {
                    log(`${id}: window is back`);
                    return;
                }
            }
            if (entry?.flags.has('norelaunch')) {
                log(`${id} (${via}): ${items.length ? 'its tray item did not bring a window back' : 'no tray item found'}; ` +
                    'not relaunching (norelaunch)');
                Main.notify(app.get_name(), items.length
                    ? 'It did not come back from its tray icon. Use its menu or Quit it from the dock.'
                    : 'It has no tray icon to bring it back. Quit it from the dock and start it again.');
                return;
            }
            log(`${id} (${via}): ${items.length ? 'tray item gave no window' : 'no tray item'}; falling back to app.activate()`);
            app.activate();
        } catch (e) {
            console.error(`${TAG} restore ${id}: ${e}\n${e.stack}`);
        } finally {
            this._restoring.delete(id);
        }
    }

    // ---- the quit flow ------------------------------------------------------------------------

    quitRequested(app, via) {
        const appId = app.get_id();
        if (this._support?.has(appId)) {
            log(`${appId} (${via}): support app: graceful close only, never killed`);
            return null;
        }
        if (this._flows.has(appId)) {
            log(`${appId} (${via}): a quit is already in progress; repeat ignored`);
            return null;
        }
        const background = this._usage?.has(appId) && app.get_windows().length === 0;
        const t0 = nowMs();
        const table = new Sel.ProcTable();
        const opts = this._opts(table);
        const target = this._target(app);
        if (background) {
            target.windowPids = [...this._starts(table, app, this._usage.get(appId), opts).keys()];
            for (const r of this._bg.get(appId)?.roots ?? []) {
                if (table.info(r.pid)?.start === r.start)
                    target.windowPids.push(r.pid);
            }
        }
        const snap = Sel.select(table, target, opts);
        const ms = (nowMs() - t0).toFixed(1);
        if (snap.verdict !== 'kill') {
            log(`${appId} (${via}): ${background ? 'background app: ' : ''}graceful close only: ${snap.reason}` +
                `${snap.excluded.length ? `; not killed: ${snap.excluded.slice(0, 8).map(e => `${e.pid}:${e.comm} (${e.reason})`).join('; ')}` : ''}` +
                ` [${ms} ms]`);
            return snap;
        }
        log(`${appId} (${via}): ${background ? 'BACKGROUND app, no window wait; ' : ''}start pids ` +
            `${target.windowPids.join(',')}; roots ${brief(snap.roots)}; K = ${snap.members.length} processes: ` +
            `${brief(snap.members)}; ${snap.excluded.length} candidates not killed [${ms} ms]` +
            `${background ? '' : `. Waiting up to ${WINDOW_TIMEOUT_MS / 1000} s for its windows to close.`}`);
        for (const e of snap.excluded.slice(0, 40))
            log(`${appId}:   not killed ${e.pid} ${e.comm}: ${e.reason}`);
        const flow = {appId, app, target, snap, via, t0: nowMs(), timer: 0, cancelled: false};
        this._flows.set(appId, flow);
        if (this._bg.has(appId))
            this._refreshDock(new Set([appId])); // quitting: the dock lets it go
        if (background)
            flow.timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 0, () => this._stage(flow, 'TERM'));
        else
            flow.timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, POLL_MS, () => this._poll(flow));
        return snap;
    }

    _target(app) {
        const pids = new Set();
        for (const w of app.get_windows()) {
            const p = w.get_pid();
            if (p > 0)
                pids.add(p);
        }
        for (const p of app.get_pids?.() ?? []) {
            if (p > 0)
                pids.add(p);
        }
        let trustedQuit = false;
        try {
            trustedQuit = !!app.action_group?.has_action?.('app.quit');
        } catch {}
        return {appId: app.get_id(), name: app.get_name(), windowPids: [...pids], exec: this._exec(app), trustedQuit};
    }

    _end(flow) {
        flow.timer = 0;
        if (this._flows.get(flow.appId) === flow)
            this._flows.delete(flow.appId);
        if (this._enabled && this._usage?.has(flow.appId))
            this._timeout(300, () => this._rescan(`${flow.appId} quit finished`));
    }

    _poll(flow) {
        if (flow.cancelled)
            return GLib.SOURCE_REMOVE;
        const n = flow.app.get_windows().length;
        const elapsed = Math.round(nowMs() - flow.t0);
        if (n === 0) {
            log(`${flow.appId}: no windows left after ${elapsed} ms; re-checking in ${GRACE_MS} ms`);
            flow.timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, GRACE_MS, () => this._stage(flow, 'TERM'));
            return GLib.SOURCE_REMOVE;
        }
        if (elapsed >= WINDOW_TIMEOUT_MS) {
            log(`${flow.appId}: still ${n} window(s) after ${elapsed} ms: the app is handling the quit ` +
                'itself (e.g. a save dialog). ABORT, nothing killed.');
            this._end(flow);
            return GLib.SOURCE_REMOVE;
        }
        return GLib.SOURCE_CONTINUE;
    }

    _stage(flow, sig) {
        flow.timer = 0;
        if (flow.cancelled || !this._enabled)
            return GLib.SOURCE_REMOVE;
        let r;
        try {
            const table = new Sel.ProcTable();
            r = Sel.killTargets(table, flow.snap, flow.target, this._opts(table));
        } catch (e) {
            console.error(`${TAG} ${flow.appId}: re-validation failed, nothing signalled: ${e}\n${e.stack}`);
            this._end(flow);
            return GLib.SOURCE_REMOVE;
        }
        if (r.abort) {
            log(`${flow.appId}: ${r.abort}. ABORT before SIG${sig}, nothing more signalled.`);
            this._end(flow);
            return GLib.SOURCE_REMOVE;
        }
        for (const d of r.dropped) {
            if (d.why !== 'exited')
                log(`${flow.appId}: SIG${sig} skips ${d.pid}:${d.comm}: ${d.why}`);
        }
        const exited = r.dropped.filter(d => d.why === 'exited').length;
        if (!r.targets.length) {
            log(`${flow.appId}: ${sig === 'TERM' ? 'every process exited by itself' : 'all gone after SIGTERM'}` +
                ` (${exited} exited); done.`);
            this._end(flow);
            return GLib.SOURCE_REMOVE;
        }
        log(`${flow.appId}: SIG${sig} -> ${r.targets.length} processes (${exited} already exited): ${brief(r.targets)}`);
        this._signal(sig, r.targets).then(out => {
            const lines = out.trim().split('\n').filter(Boolean);
            const sent = lines.filter(l => / sent$/.test(l)).length;
            const other = lines.filter(l => !/ sent$/.test(l));
            log(`${flow.appId}: SIG${sig} sent to ${sent}${other.length ? `; ${other.join('; ')}` : ''}`);
        }).catch(e => {
            console.error(`${TAG} ${flow.appId}: SIG${sig} failed: ${e}`);
        }).finally(() => {
            if (flow.cancelled || !this._enabled)
                return;
            if (sig === 'TERM')
                flow.timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, TERM_WAIT_MS, () => this._stage(flow, 'KILL'));
            else
                this._end(flow);
        });
        return GLib.SOURCE_REMOVE;
    }

    async _signal(sig, targets) {
        const python = ['/usr/bin/python3', GLib.find_program_in_path('python3')]
            .find(p => p && GLib.file_test(p, GLib.FileTest.IS_EXECUTABLE));
        let argv;
        if (python) {
            argv = [python, '-I', `${HERE}/sigsafe.py`, sig, ...targets.map(t => `${t.pid}:${t.start}`)];
        } else {
            const ok = targets.filter(t => procStart(t.pid) === t.start).map(t => String(t.pid));
            if (!ok.length)
                return '';
            argv = ['/usr/bin/kill', '-s', sig, '--', ...ok];
        }
        const proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE);
        const [out] = await proc.communicate_utf8_async(null, null);
        return out ?? '';
    }

    // ---- D-Bus ------------------------------------------------------------------------------

    _lookupApp(id) {
        const sys = Shell.AppSystem.get_default();
        return sys.lookup_app(id) ?? sys.lookup_app(`${id}.desktop`) ??
            sys.get_running().find(a => a.get_id() === id || a.get_id() === `${id}.desktop`) ?? null;
    }

    DryRun(appId) {
        const app = this._lookupApp(appId);
        if (!app)
            return `no such app: ${appId}`;
        const table = new Sel.ProcTable();
        const opts = this._opts(table);
        const target = this._target(app);
        const id = app.get_id();
        let kind = 'phase-1 quit (after the windows close)';
        if (this._support.has(id))
            kind = 'SUPPORT app: graceful close only, never killed';
        else if (this._usage.has(id) && !app.get_windows().length) {
            kind = 'BACKGROUND usage app: SIGTERM at once';
            target.windowPids = [...this._starts(table, app, this._usage.get(id), opts).keys()];
        }
        const res = Sel.select(table, target, opts);
        return `DRY RUN (nothing is signalled). ${kind}. start pids: ${target.windowPids.join(',') || '-'}; ` +
            `state ${app.state}\n${Sel.formatReport(res, {maxExcluded: 400})}`;
    }

    Pending() {
        return [...this._flows.values()].map(f => `${f.appId} via ${f.via}, ${Math.round(nowMs() - f.t0)} ms, ` +
            `K=${f.snap.members.length}`).join('\n') || 'none';
    }

    Background() {
        const lines = [`usage: ${[...this._usage.keys()].join(', ')}`, `support: ${[...this._support.keys()].join(', ')}`];
        for (const [id, b] of this._bg)
            lines.push(`background ${id}: roots ${brief(b.roots)}, ${b.members.length} processes`);
        for (const win of this._overlayWins)
            lines.push(`overlay window "${win.get_title()}" (pid ${win.get_pid()}): hidden from overview/switchers`);
        for (const rec of this._tray.values()) {
            lines.push(`tray ${rec.key}: owner ${rec.pid}, ${rec.appId ? `usage ${rec.appId}` : rec.supportId
                ? `support ${rec.supportId}` : 'not listed'}, ${rec.hidden ? 'hidden' : 'shown'}`);
        }
        return lines.join('\n');
    }

    Quit(appId) {
        if (!DEBUG)
            return 'disabled';
        const app = this._lookupApp(appId);
        if (!app)
            return `no such app: ${appId}`;
        if (app.get_windows().length)
            app.request_quit();
        const snap = this.quitRequested(app, 'D-Bus Quit');
        return snap ? Sel.formatReport(snap) : 'not started';
    }
}
