/**
 * select-3.js: which processes may "Quit" end? (app-quit@zihan.local)
 * (select.js + process signatures for background "usage apps" and app lists;
 * a new file name because the live shell caches select.js.)
 *
 * Pure selection logic plus a /proc + cgroupfs reader. No Shell/Meta/St
 * imports: it runs inside gnome-shell and under plain `gjs -m` (the tests
 * inject the window-owner PIDs that only the shell knows).
 *
 * Vocabulary
 *   windows       Map pid -> Set(app id) for every window on screen (all apps).
 *   root          the top of an app's own process tree: start at a window
 *                 owner, climb parents while the parent is "exclusively this
 *                 app's" (see climbStop()).
 *   foreign root  the same climb done for every window of ANOTHER app; the
 *                 subtree under a foreign root is never touched.
 *   K             the kill set: descendants of the target's roots, minus
 *                 foreign subtrees / infrastructure / terminals, plus members
 *                 of the app's own systemd scopes whose executable is the
 *                 app's (orphans such as crashpad handlers).
 *
 * Nothing here sends signals. select() is run twice by the extension: at the
 * click (snapshot) and again right before each signal (kill time, with
 * fixedRoots), and the extension only signals what passes both.
 */
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';

const decoder = new TextDecoder();

// ---- name lists (matched on /proc comm and on the executable's basename) ----

export const SHELLS = new Set(['bash', 'sh', 'zsh', 'fish', 'dash', 'ksh', 'mksh', 'tcsh', 'csh', 'nu',
    'elvish', 'xonsh', 'busybox']);

// Terminals, multiplexers and remote-login daemons host other people's work:
// a climb stops at them and a descent never enters them.
export const TERMINALS = new Set(['gnome-terminal-server', 'gnome-terminal', 'gnome-terminal.real', 'ptyxis',
    'ptyxis-agent', 'kgx', 'konsole', 'xterm', 'uxterm', 'alacritty', 'kitty', 'wezterm', 'wezterm-gui',
    'wezterm-mux-server', 'foot', 'footclient', 'tilix', 'terminator', 'terminology', 'urxvt', 'rxvt',
    'tmux', 'tmux: server', 'tmux: client', 'screen', 'SCREEN', 'zellij', 'byobu', 'abduco', 'dtach',
    'sshd', 'sshd-session', 'sshd-auth', 'mosh-server', 'ghostty', 'contour', 'blackbox', 'rio',
    'xfce4-terminal', 'mate-terminal', 'lxterminal', 'qterminal', 'guake', 'tilda', 'yakuake', 'sakura',
    'cool-retro-term', 'deepin-terminal', 'warp-terminal', 'tabby', 'termite', 'roxterm']);

// Generic launchers/supervisors that are never "the app" (climb stops below them).
export const WRAPPERS = new Set(['dbus-run-session', 'systemd-run', 'sudo', 'su', 'pkexec', 'run0', 'doas',
    'gdb', 'lldb', 'strace', 'ltrace', 'valgrind', 'perf', 'rr', 'flatpak-spawn', 'xdg-open', 'gio',
    'gtk-launch', 'gnome-session-binary', 'supervisord', 'runsv', 'runsvdir', 's6-supervise', 'init']);

// Desktop infrastructure: never signalled, and a descent never enters it.
export const INFRA_EXACT = new Set(['systemd', 'init', 'gnome-shell', 'Xwayland', 'Xorg', 'X', 'pipewire',
    'pipewire-pulse', 'pipewire-media-session', 'wireplumber', 'dbus-daemon', 'dbus-broker',
    'dbus-broker-launch', 'gnome-keyring-daemon', 'polkitd', 'polkit-gnome-authentication-agent-1',
    'at-spi-bus-launcher', 'at-spi2-registryd', 'ibus-daemon', 'fcitx5', 'mutter-x11-frames', 'gvfsd',
    'gnome-session-binary', 'gnome-session-ctl', 'gnome-session-service', 'xdg-desktop-portal',
    'xdg-document-portal', 'xdg-permission-store', 'ssh-agent', 'gpg-agent', 'gcr-ssh-agent',
    'dconf-service', 'gnome-shell-calendar-server', 'evolution-source-registry', 'goa-daemon',
    'goa-identity-service', 'localsearch-3', 'tracker-miner-fs-3', 'snapd-desktop-integration',
    'flatpak-session-helper', 'flatpak-portal', 'keyd', 'ydotoold', 'org.gnome.Shell.Notifications']);
export const INFRA_PREFIX = ['gsd-', 'gnome-shell', 'gnome-session', 'xdg-desktop-por', 'xdg-document-po',
    'xdg-permission-', 'pipewire', 'wireplumber', 'dbus-daemon', 'dbus-broker', 'systemd', 'at-spi',
    'ibus-', 'fcitx', 'Xwayland', 'gvfs', 'evolution-', 'tracker-', 'localsearch', 'goa-', 'dconf-',
    'gnome-keyring', 'flatpak-', 'snapd', 'mutter-', 'org.gnome.Shell'];

// Browser executables: a window of another app owned by one of these is a web app.
export const BROWSERS = new Set(['chrome', 'chromium', 'chromium-browser', 'msedge', 'microsoft-edge',
    'firefox', 'firefox-bin', 'firefox-esr', 'librewolf', 'brave', 'brave-browser', 'vivaldi-bin', 'opera',
    'thorium', 'waterfox', 'floorp', 'zen', 'zen-bin']);

const basename = p => (p ? p.slice(p.lastIndexOf('/') + 1) : '');
const dirname = p => (p && p.lastIndexOf('/') > 0 ? p.slice(0, p.lastIndexOf('/')) : '/');

/** comm is cut to 15 bytes by the kernel: compare long names by prefix too. */
function nameIn(set, i) {
    const exe = basename(i.exe);
    if (set.has(i.comm) || (exe && set.has(exe)))
        return set.has(i.comm) ? i.comm : exe;
    if (i.comm.length === 15) {
        for (const n of set) {
            if (n.length > 15 && n.startsWith(i.comm))
                return n;
        }
    }
    return null;
}

export function infraName(i) {
    const hit = nameIn(INFRA_EXACT, i);
    if (hit)
        return hit;
    for (const n of [i.comm, basename(i.exe)]) {
        if (n && INFRA_PREFIX.some(p => n.startsWith(p)))
            return n;
    }
    return null;
}

/** systemd unit-name unescape: "ms\x2dteams" -> "ms-teams". */
export const unescapeUnit = s => s.replace(/\\x([0-9a-fA-F]{2})/g, (_, h) => String.fromCharCode(parseInt(h, 16)));

// ---- /proc and cgroupfs ------------------------------------------------------

/** Reads the live system. All methods return null / [] on races and EACCES. */
export class ProcReader {
    constructor({procRoot = '/proc', cgroupRoot = '/sys/fs/cgroup'} = {}) {
        this.procRoot = procRoot;
        this.cgroupRoot = cgroupRoot;
    }

    _read(path) {
        try {
            const [ok, bytes] = GLib.file_get_contents(path);
            return ok ? decoder.decode(bytes) : null;
        } catch {
            return null;
        }
    }

    listPids() {
        const out = [];
        const dir = GLib.Dir.open(this.procRoot, 0);
        try {
            for (let n; (n = dir.read_name()) !== null;) {
                if (/^\d+$/.test(n))
                    out.push(Number(n));
            }
        } finally {
            dir.close();
        }
        return out;
    }

    /** {comm, ppid, tty, start}; start = field 22 (clock ticks since boot), the PID-reuse guard. */
    stat(pid) {
        const s = this._read(`${this.procRoot}/${pid}/stat`);
        if (!s)
            return null;
        const l = s.indexOf('(');
        const r = s.lastIndexOf(')');
        if (l < 0 || r < l)
            return null;
        const f = s.slice(r + 2).split(' ');
        return {comm: s.slice(l + 1, r), ppid: Number(f[1]), tty: Number(f[4]), start: f[19]};
    }

    uid(pid) {
        const s = this._read(`${this.procRoot}/${pid}/status`);
        const m = s && /^Uid:\s+(\d+)/m.exec(s);
        return m ? Number(m[1]) : null;
    }

    exe(pid) {
        try {
            return GLib.file_read_link(`${this.procRoot}/${pid}/exe`).replace(/ \(deleted\)$/, '');
        } catch {
            return null;
        }
    }

    /** device:inode of the running executable (namespace-proof identity). */
    exeId(pid) {
        try {
            const info = Gio.File.new_for_path(`${this.procRoot}/${pid}/exe`)
                .query_info('unix::device,unix::inode', Gio.FileQueryInfoFlags.NONE, null);
            return `${info.get_attribute_uint32('unix::device')}:${info.get_attribute_uint64('unix::inode')}`;
        } catch {
            return null;
        }
    }

    cgroup(pid) {
        const s = this._read(`${this.procRoot}/${pid}/cgroup`);
        const line = s?.split('\n').find(l => l.startsWith('0::'));
        return line ? line.slice(3) : null;
    }

    mntns(pid) {
        try {
            return GLib.file_read_link(`${this.procRoot}/${pid}/ns/mnt`);
        } catch {
            return null;
        }
    }

    argv(pid) {
        const s = this._read(`${this.procRoot}/${pid}/cmdline`);
        return s ? s.split('\0').filter((a, i, all) => i < all.length - 1 || a) : null;
    }

    /** Names of the child cgroups of `rel` (a path like /user.slice/...). */
    cgroupChildren(rel) {
        const out = [];
        let dir;
        try {
            dir = GLib.Dir.open(`${this.cgroupRoot}${rel}`, 0);
        } catch {
            return out;
        }
        try {
            for (let n; (n = dir.read_name()) !== null;) {
                if (GLib.file_test(`${this.cgroupRoot}${rel}/${n}`, GLib.FileTest.IS_DIR))
                    out.push(n);
            }
        } finally {
            dir.close();
        }
        return out;
    }

    /** PIDs in cgroup `rel` and all cgroups below it. */
    cgroupProcs(rel) {
        const out = [];
        const walk = (r, depth) => {
            const s = this._read(`${this.cgroupRoot}${r}/cgroup.procs`);
            for (const l of s?.split('\n') ?? []) {
                if (/^\d+$/.test(l))
                    out.push(Number(l));
            }
            if (depth < 8) {
                for (const c of this.cgroupChildren(r))
                    walk(`${r}/${c}`, depth + 1);
            }
        };
        walk(rel, 0);
        return out;
    }
}

/**
 * Synthetic system for unit tests: procs = [{pid, ppid, comm, exe, uid, tty,
 * start, cgroup, mntns, exeId}]; exeId defaults to the exe path.
 */
export class FakeReader {
    constructor(procs) {
        this.procs = new Map(procs.map(p => [p.pid, {uid: 1000, tty: 0, start: String(1000 + p.pid),
            mntns: 'mnt:[1]', ...p}]));
    }

    listPids() {
        return [...this.procs.keys()];
    }

    stat(pid) {
        const p = this.procs.get(pid);
        return p ? {comm: p.comm.slice(0, 15), ppid: p.ppid, tty: p.tty, start: p.start} : null;
    }

    uid(pid) {
        return this.procs.get(pid)?.uid ?? null;
    }

    exe(pid) {
        return this.procs.get(pid)?.exe ?? null;
    }

    exeId(pid) {
        const p = this.procs.get(pid);
        return p ? p.exeId ?? p.exe ?? null : null;
    }

    cgroup(pid) {
        return this.procs.get(pid)?.cgroup ?? null;
    }

    mntns(pid) {
        return this.procs.get(pid)?.mntns ?? null;
    }

    argv(pid) {
        const p = this.procs.get(pid);
        return p ? p.argv ?? [p.exe ?? p.comm] : null;
    }

    cgroupChildren(rel) {
        const names = new Set();
        for (const p of this.procs.values()) {
            if (p.cgroup?.startsWith(`${rel}/`))
                names.add(p.cgroup.slice(rel.length + 1).split('/')[0]);
        }
        return [...names];
    }

    cgroupProcs(rel) {
        return [...this.procs.values()].filter(p => p.cgroup === rel || p.cgroup?.startsWith(`${rel}/`))
            .map(p => p.pid);
    }
}

/** One consistent read of the process tree (stat for all; the rest lazily). */
export class ProcTable {
    constructor(reader = new ProcReader()) {
        this.reader = reader;
        this._stat = new Map();
        this._kids = new Map();
        this._info = new Map();
        for (const pid of reader.listPids()) {
            const st = reader.stat(pid);
            if (st)
                this._stat.set(pid, st);
        }
        for (const [pid, st] of this._stat) {
            let k = this._kids.get(st.ppid);
            if (!k)
                this._kids.set(st.ppid, k = []);
            k.push(pid);
        }
    }

    get size() {
        return this._stat.size;
    }

    ppid(pid) {
        return this._stat.get(pid)?.ppid ?? 0;
    }

    children(pid) {
        return this._kids.get(pid) ?? [];
    }

    /** Lazy per-process record, or null when the process is gone. */
    info(pid) {
        if (this._info.has(pid))
            return this._info.get(pid);
        const st = this._stat.get(pid);
        let rec = null;
        if (st) {
            const r = this.reader;
            const lazy = {};
            const get = (k, f) => () => (k in lazy ? lazy[k] : (lazy[k] = f()));
            rec = {pid, comm: st.comm, ppid: st.ppid, tty: st.tty, start: st.start};
            for (const [k, f] of Object.entries({
                uid: () => r.uid(pid), exe: () => r.exe(pid), exeId: () => r.exeId(pid),
                cgroup: () => r.cgroup(pid), mntns: () => r.mntns(pid), argv: () => r.argv?.(pid) ?? null,
            }))
                Object.defineProperty(rec, k, {get: get(k, f), enumerable: true});
        }
        this._info.set(pid, rec);
        return rec;
    }

    ancestors(pid) {
        const out = [];
        for (let p = this.ppid(pid), n = 0; p > 0 && n < 256; p = this.ppid(p), n++)
            out.push(p);
        return out;
    }
}

// ---- helpers about apps --------------------------------------------------------

const SYSTEM_DIRS = new Set(['/', '/bin', '/sbin', '/usr', '/usr/bin', '/usr/sbin', '/usr/lib', '/usr/lib64',
    '/usr/lib32', '/usr/libexec', '/usr/local', '/usr/local/bin', '/usr/local/sbin', '/usr/local/lib',
    '/usr/local/libexec', '/usr/games', '/usr/lib/x86_64-linux-gnu', '/usr/lib/aarch64-linux-gnu',
    '/usr/lib/i386-linux-gnu', '/usr/lib/cargo/bin', '/usr/lib/cargo/bin/coreutils', '/usr/share',
    '/snap/bin', '/opt', '/app', '/app/bin', '/app/lib', '/app/libexec', '/tmp', '/var/tmp']);

/**
 * The directory an app is installed in, judged from one of its executables:
 * /opt/wechat/wechat -> /opt/wechat. null for shared system/bin directories,
 * where only the very same executable counts.
 */
export function installTree(exe, home) {
    if (!exe || !exe.startsWith('/'))
        return null;
    const d = dirname(exe);
    const h = home ?? GLib.get_home_dir();
    const homeDeny = ['', '/bin', '/.local', '/.local/bin', '/.local/share', '/.local/lib', '/.cargo/bin',
        '/go/bin', '/.npm-global/bin', '/.bun/bin', '/.deno/bin', '/.nvm', '/Desktop', '/Downloads'].map(s => h + s);
    if (SYSTEM_DIRS.has(d) || homeDeny.includes(d) || /\/s?bin$/.test(d) || d.split('/').length < 3)
        return null;
    return d;
}

/** Program the desktop entry runs (after `env` and VAR=value), or null. */
export function execProgram(exec) {
    if (!exec)
        return null;
    let argv;
    try {
        [, argv] = GLib.shell_parse_argv(exec);
    } catch {
        return null;
    }
    let i = 0;
    if (basename(argv[0]) === 'env') {
        i = 1;
        while (i < argv.length) {
            const a = argv[i];
            if (a === '-u' || a === '--unset' || a === '-C' || a === '--chdir')
                i += 2;
            else if (a.startsWith('-') || /^[A-Za-z_][A-Za-z0-9_]*=/.test(a))
                i++;
            else
                break;
        }
    }
    while (i < argv.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(argv[i]))
        i++;
    return argv[i] ?? null;
}

/** Absolute path of a program after following symlinks (/usr/bin/x -> /opt/x/x). */
export function realProgram(prog) {
    if (!prog)
        return null;
    const p = prog.includes('/') ? prog : GLib.find_program_in_path(prog);
    return p ? resolveLinks(GLib.canonicalize_filename(p, null)) : null;
}

function resolveLinks(p) {
    for (let n = 0; n < 16; n++) {
        let t;
        try {
            t = GLib.file_read_link(p);
        } catch {
            return p;
        }
        p = t.startsWith('/') ? t : `${dirname(p)}/${t}`;
        p = GLib.canonicalize_filename(p, null);
    }
    return p;
}

/** Scope/service names systemd and launchers give this app id (rule a). */
export function scopeNamedFor(name, appId) {
    const id = appId.replace(/\.desktop$/, '');
    const cands = raw => [raw, raw.replace(/^gnome-/, ''), raw.replace(/^flatpak-/, '')].map(unescapeUnit);
    let m = /^app-(.+)-(\d+)\.scope$/.exec(name);
    if (m && cands(m[1]).includes(id))
        return true;
    m = /^app-(.+?)(?:-autostart|@[^@/]*)\.service$/.exec(name);
    if (m && cands(m[1]).includes(id))
        return true;
    m = /^dbus-:[\d.]+-(.+)@\d+\.service$/.exec(name);
    if (m && unescapeUnit(m[1]) === id)
        return true;
    const snap = /^([^_]+)_(.+)$/.exec(id);
    if (snap && name.startsWith(`snap.${snap[1]}.${snap[2]}-`) &&
        /^[0-9a-f-]+\.scope$/.test(name.slice(`snap.${snap[1]}.${snap[2]}-`.length)))
        return true;
    return false;
}

/** Leader PID encoded in a scope name (app-<id>-<pid>.scope), or 0 (rule b). */
export function scopeLeader(name) {
    const m = /-(\d+)\.scope$/.exec(name);
    return m ? Number(m[1]) : 0;
}

// ---- the selection --------------------------------------------------------------

/**
 * @param {ProcTable} table
 * @param {object} target  {appId, name?, windowPids: number[], exec?: string,
 *                          trustedQuit?: boolean}
 * @param {object} opts    {windows: Map<pid, Set<appId>>, selfPid, uid, cgroupBase,
 *                          home?, fixedRoots?: rec[], priorMembers?: Map<pid, start>,
 *                          anchors?: rec[]}
 *   fixedRoots: kill time. The target's roots from the snapshot (still alive,
 *   same start time); no climbing, and every window on screen counts as
 *   another app's.
 * @returns {object} {appId, verdict: 'kill'|'graceful-only', reason, roots,
 *                    members, excluded, foreign, anchors}
 */
export function select(table, target, opts) {
    const appId = target.appId;
    const res = {appId, name: target.name ?? appId, verdict: 'graceful-only', reason: '', roots: [],
        members: [], excluded: [], foreign: new Map(), anchors: []};
    const killTime = !!opts.fixedRoots;
    const home = opts.home ?? GLib.get_home_dir();
    const appSlice = `${opts.cgroupBase}/app.slice/`;
    const windows = opts.windows ?? new Map();
    const shellChain = new Set([opts.selfPid, ...table.ancestors(opts.selfPid)]);
    const excludedSeen = new Set();
    const exclude = (pid, reason) => {
        if (excludedSeen.has(pid))
            return;
        excludedSeen.add(pid);
        const i = table.info(pid);
        res.excluded.push({pid, comm: i?.comm ?? '?', cgroup: i?.cgroup ?? '', reason});
    };

    const hardExcluded = i => {
        if (!i)
            return 'gone';
        if (i.pid <= 1)
            return 'pid 1';
        if (shellChain.has(i.pid))
            return 'gnome-shell or one of its ancestors';
        if (i.uid !== opts.uid)
            return `belongs to uid ${i.uid}`;
        const cg = i.cgroup;
        if (!cg || !cg.startsWith(appSlice))
            return `outside ${appSlice.replace(/^.*\/(user@)/, '$1')}`;
        const infra = infraName(i);
        if (infra)
            return `desktop infrastructure (${infra})`;
        return null;
    };

    // Apps whose windows sit somewhere in each process's subtree.
    const subtreeApps = new Map();
    for (const [pid, apps] of windows) {
        for (const p of [pid, ...table.ancestors(pid)]) {
            let s = subtreeApps.get(p);
            if (!s)
                subtreeApps.set(p, s = new Set());
            for (const a of apps)
                s.add(a);
        }
    }

    /** Why the climb must not step onto parent p (null: it may). */
    const climbStop = (p, ownApps, stopAt) => {
        if (!(p > 1))
            return {why: 'pid 1'};
        const i = table.info(p);
        if (!i)
            return {why: 'parent gone'};
        if (stopAt?.has(p))
            return {why: 'a root of the app being quit'};
        const hx = hardExcluded(i);
        if (hx)
            return {why: hx};
        if (i.tty)
            return {why: 'has a controlling terminal'};
        const n = nameIn(SHELLS, i) ?? nameIn(TERMINALS, i) ?? nameIn(WRAPPERS, i);
        if (n)
            return {why: `shell/terminal/launcher (${n})`};
        const other = [...subtreeApps.get(p) ?? []].filter(a => !ownApps.has(a));
        if (other.length)
            return {why: `its subtree shows windows of ${other.join(', ')}`, foreign: true};
        return null;
    };

    const climb = (start, ownApps, stopAt) => {
        let r = start;
        for (let n = 0; n < 256; n++) {
            const p = table.ppid(r);
            const stop = climbStop(p, ownApps, stopAt);
            if (stop)
                return {root: r, stop: p, ...stop};
            r = p;
        }
        return {root: r, stop: 0, why: 'depth limit'};
    };

    // 1. foreign roots: every window owner of another app, climbed the same way.
    //    Such a climb never steps onto the target's own start points (a background
    //    app's processes own no windows, so nothing else would stop it there).
    const fixedSet = new Set([...(opts.fixedRoots ?? []).map(r => r.pid),
        ...(killTime ? [] : target.windowPids ?? [])]);
    for (const [pid, apps] of windows) {
        const others = [...apps].filter(a => killTime || a !== appId);
        if (!others.length)
            continue;
        const {root} = climb(pid, new Set(apps), fixedSet);
        let s = res.foreign.get(root);
        if (!s)
            res.foreign.set(root, s = new Set());
        for (const a of others)
            s.add(a);
        if (!res.foreign.has(pid))
            res.foreign.set(pid, new Set(others));
    }
    const foreignOf = pid => res.foreign.get(pid);

    // 2. the target's roots
    const roots = new Map();
    if (killTime) {
        for (const r of opts.fixedRoots)
            roots.set(r.pid, {...r, how: r.how ?? 'root at the click'});
        res.anchors = opts.anchors ?? opts.fixedRoots;
    } else {
        if (target.trustedQuit) {
            res.reason = 'the app exports app.quit (GApplication): it quits by itself, never killed';
            return res;
        }
        const winPids = [...new Set(target.windowPids ?? [])].filter(p => p > 0);
        if (!winPids.length) {
            res.reason = 'no window process IDs known';
            return res;
        }
        const prog = execProgram(target.exec);
        if (target.exec && /(^|\s)--app(-id)?=/.test(target.exec)) {
            res.reason = 'browser web app (--app-id/--app in Exec): graceful close only, the browser keeps running';
            return res;
        }
        for (const w of winPids) {
            const i = table.info(w);
            const b = i && BROWSERS.has(basename(i.exe)) ? basename(i.exe) : null;
            if (b) {
                const real = realProgram(prog);
                const browserTree = installTree(i.exe, home);
                const isBrowserItself = !!real && !!browserTree && (real === i.exe || real.startsWith(`${browserTree}/`));
                if (!isBrowserItself) {
                    res.reason = `window process ${w} is the browser ${b} but the app is not that browser (web app): ` +
                        'graceful close only';
                    return res;
                }
            }
            if (i && nameIn(TERMINALS, i)) {
                res.reason = `window process ${w} is a terminal (${i.comm}): closing its windows is enough`;
                return res;
            }
        }
        for (const w of winPids) {
            const i = table.info(w);
            const hx = hardExcluded(i);
            if (hx) {
                exclude(w, `window owner: ${hx}`);
                continue;
            }
            const other = [...windows.get(w) ?? []].filter(a => a !== appId);
            if (other.length) {
                exclude(w, `window owner that also shows windows of ${other.join(', ')}`);
                continue;
            }
            const c = climb(w, new Set([appId]));
            if (c.foreign) {
                exclude(c.root, `runs under ${c.stop} (${table.info(c.stop)?.comm}) whose subtree shows another ` +
                    `app's windows (${c.why}): nested in another app`);
                continue;
            }
            const ri = table.info(c.root);
            if (!roots.has(c.root)) {
                roots.set(c.root, {pid: c.root, start: ri.start, comm: ri.comm, exe: ri.exe, exeId: ri.exeId,
                    mntns: ri.mntns, how: c.root === w ? `owns the app's windows; stop: parent ${c.stop} (${c.why})`
                        : `climbed from window owner ${w}; stop: parent ${c.stop} (${c.why})`});
            }
            res.anchors.push({pid: w, start: i.start, comm: i.comm, exe: i.exe, exeId: i.exeId, mntns: i.mntns});
        }
        for (const r of roots.values())
            res.anchors.push(r);
        if (!roots.size) {
            res.reason = 'no root process passed the rules (see "not killed")';
            res.roots = [];
            return res;
        }
    }
    res.roots = [...roots.values()];

    // 3. descendants of the roots
    const members = new Map();
    const prune = exclude; // a descent stops there; the subtree is kept
    const visit = (start, why, isRoot) => {
        const stack = [[start, why]];
        while (stack.length) {
            const [p, reason] = stack.pop();
            if (members.has(p))
                continue;
            const i = table.info(p);
            if (!i)
                continue;
            const f = foreignOf(p);
            if (f) {
                prune(p, `belongs to ${[...f].join(', ')} (shows its windows); subtree kept`);
                continue;
            }
            if (killTime && windows.has(p)) {
                prune(p, 'shows a window now; subtree kept');
                continue;
            }
            const hx = hardExcluded(i);
            if (hx) {
                prune(p, `${hx}; subtree kept`);
                continue;
            }
            const term = nameIn(TERMINALS, i);
            if (term && !(isRoot && p === start)) {
                prune(p, `terminal/multiplexer (${term}) hosts other work; subtree kept`);
                continue;
            }
            members.set(p, {pid: p, start: i.start, comm: i.comm, exe: i.exe, cgroup: i.cgroup, reason});
            for (const c of table.children(p))
                stack.push([c, `descendant of ${start} (${table.info(start)?.comm})`]);
        }
    };
    for (const r of roots.values()) {
        const i = table.info(r.pid);
        if (!i || i.start !== r.start) {
            exclude(r.pid, 'root has exited');
            continue;
        }
        visit(r.pid, `root: ${r.how}`, true);
    }

    // 4. the app's own scopes: (a) named for the app id, (b) started by a member.
    //    Members join only when their executable is the app's (same file, or
    //    inside the install tree of a root/window owner), in the same mount ns.
    const anchors = res.anchors.filter(a => a.exe);
    const exeMatch = i => {
        for (const a of anchors) {
            if (!i.mntns || i.mntns !== a.mntns)
                continue;
            if (i.exeId && i.exeId === a.exeId)
                return `same executable as ${a.pid} (${basename(a.exe)})`;
            const tree = installTree(a.exe, home);
            if (tree && i.exe?.startsWith(`${tree}/`))
                return `executable inside ${tree}`;
        }
        return null;
    };
    // snapshot members (pid -> start): a scope they started still counts when
    // the leader has exited, but not when its PID now belongs to someone else
    const prior = opts.priorMembers ?? new Map();
    const priorLeader = pid => prior.has(pid) && (table.info(pid)?.start ?? prior.get(pid)) === prior.get(pid);
    const appSliceRel = appSlice.replace(/\/$/, '');
    const scopeNames = table.reader.cgroupChildren(appSliceRel);
    const doneScopes = new Set();
    for (let changed = true; changed;) {
        changed = false;
        for (const name of scopeNames) {
            if (doneScopes.has(name))
                continue;
            let qual = null;
            if (scopeNamedFor(name, appId))
                qual = 'named for the app';
            else if (members.has(scopeLeader(name)) || priorLeader(scopeLeader(name)))
                qual = `started by member ${scopeLeader(name)}`;
            if (!qual)
                continue;
            doneScopes.add(name);
            for (const m of table.reader.cgroupProcs(`${appSliceRel}/${name}`)) {
                if (members.has(m))
                    continue;
                const i = table.info(m);
                if (!i)
                    continue;
                const match = exeMatch(i);
                if (!match) {
                    exclude(m, `in ${name} (${qual}) but ${i.exe ?? i.comm} is not the app's executable`);
                    continue;
                }
                // Only orphans (re-parented to the user manager) and processes
                // the shell itself started join this way: anything with another
                // parent is somebody's child, and was either pruned from the
                // app's tree on purpose or belongs to another tree.
                const par = table.ppid(m);
                const pi = table.info(par);
                const sysParent = par <= 1 || shellChain.has(par) ||
                    (pi?.comm === 'systemd' && pi.uid === opts.uid && !pi.cgroup?.startsWith(appSlice));
                if (!sysParent) {
                    exclude(m, `in ${name} but its parent ${par} (${pi?.comm ?? '?'}) is not the user manager ` +
                        'or the shell: only orphans join through a scope');
                    continue;
                }
                const before = members.size;
                visit(m, `in ${name} (${qual}); ${match}`, false);
                if (members.size !== before)
                    changed = true;
            }
        }
    }

    res.members = [...members.values()];
    // excluded entries that later joined through another path are not exclusions
    res.excluded = res.excluded.filter(e => !members.has(e.pid));
    res.verdict = res.members.length ? 'kill' : 'graceful-only';
    res.reason = res.members.length ? `${res.members.length} processes` : 'nothing left to kill';
    return res;
}

/**
 * Kill-time pass: what may be signalled now. Re-reads everything; signals only
 * processes that are (a) found again from the snapshot's roots under the same
 * rules, or (b) snapshot members that are still the same process (start time)
 * and still pass every exclusion against the windows on screen NOW.
 *
 * @returns {object} {abort?: string, targets: rec[], dropped: rec[], fresh}
 */
export function killTargets(table, snapshot, target, opts) {
    const appId = target.appId;
    for (const [pid, apps] of opts.windows ?? new Map()) {
        if (apps.has(appId))
            return {abort: `${appId} shows a window again (process ${pid})`, targets: [], dropped: []};
    }
    const alive = snapshot.roots.filter(r => table.info(r.pid)?.start === r.start);
    const fresh = select(table, {...target, windowPids: []}, {...opts, fixedRoots: alive,
        anchors: snapshot.anchors, priorMembers: new Map(snapshot.members.map(m => [m.pid, m.start]))});
    const targets = new Map(fresh.members.map(m => [m.pid, m]));
    const dropped = [];
    const appSlice = `${opts.cgroupBase}/app.slice/`;
    const shellChain = new Set([opts.selfPid, ...table.ancestors(opts.selfPid)]);
    const freshExcluded = new Map(fresh.excluded.map(e => [e.pid, e.reason]));
    for (const m of snapshot.members) {
        if (targets.has(m.pid))
            continue;
        const i = table.info(m.pid);
        let why = null;
        if (!i)
            why = 'exited';
        else if (i.start !== m.start)
            why = 'PID reused (start time differs)';
        else if (freshExcluded.has(m.pid))
            why = freshExcluded.get(m.pid);
        else if (shellChain.has(m.pid))
            why = 'gnome-shell or one of its ancestors';
        else if (i.uid !== opts.uid)
            why = `belongs to uid ${i.uid}`;
        else if (!i.cgroup?.startsWith(appSlice))
            why = 'left app.slice';
        else if (infraName(i))
            why = `desktop infrastructure (${infraName(i)})`;
        else if (opts.windows?.has(m.pid))
            why = 'shows a window now';
        else {
            // inside another app's tree now?
            for (const a of [m.pid, ...table.ancestors(m.pid)]) {
                if (alive.some(r => r.pid === a))
                    break;
                if (fresh.foreign.has(a) || opts.windows?.has(a)) {
                    why = `now under ${a} (${table.info(a)?.comm}), which belongs to another app`;
                    break;
                }
                const ai = table.info(a);
                if (a !== m.pid && ai && nameIn(TERMINALS, ai)) {
                    why = `now under terminal ${a} (${ai.comm})`;
                    break;
                }
            }
        }
        if (why)
            dropped.push({...m, why});
        else
            targets.set(m.pid, {...m, reason: `${m.reason} (re-validated)`});
    }
    return {targets: [...targets.values()], dropped, fresh};
}

/** Human-readable report (D-Bus DryRun, tests, journal). */
export function formatReport(res, {maxExcluded = 60} = {}) {
    const short = cg => (cg ?? '').replace(/^.*\/user@\d+\.service\//, '').replace(/^app\.slice\//, '');
    const lines = [];
    lines.push(`app: ${res.appId}${res.name && res.name !== res.appId ? ` (${res.name})` : ''}`);
    lines.push(`verdict: ${res.verdict}${res.reason ? ` (${res.reason})` : ''}`);
    if (res.roots.length) {
        lines.push('roots:');
        for (const r of res.roots)
            lines.push(`  ${r.pid} ${r.comm}: ${r.how}`);
    }
    if (res.members.length) {
        lines.push(`kill set (${res.members.length}):`);
        for (const m of [...res.members].sort((a, b) => a.pid - b.pid))
            lines.push(`  ${String(m.pid).padStart(7)} ${m.comm.padEnd(15)} ${short(m.cgroup)}  [${m.reason}]`);
    }
    if (res.excluded.length) {
        lines.push(`not killed (${res.excluded.length}):`);
        for (const e of res.excluded.slice(0, maxExcluded))
            lines.push(`  ${String(e.pid).padStart(7)} ${e.comm.padEnd(15)} ${short(e.cgroup)}  [${e.reason}]`);
        if (res.excluded.length > maxExcluded)
            lines.push(`  ... ${res.excluded.length - maxExcluded} more`);
    }
    return lines.join('\n');
}

// ---- phase 2: app lists and process signatures ------------------------------------

/**
 * Parses usage-apps.txt / support-apps.txt: one desktop id per line, `#`
 * comments, optional hints that identify the app's processes when its Exec is
 * a script or an interpreter:
 *   argv0=NAME   basename of argv[0] (split on / and \, case-insensitive),
 *                e.g. argv0=ms-teams.exe for a Wine app
 *   comm=NAME    the process name (/proc/PID/comm, 15 bytes max)
 *   exe=PATH     the executable path, or a directory prefix ending in /
 *   norelaunch   never fall back to relaunching the app to show it again
 *   overlay-title="TITLE"   (support apps) a window of this app with exactly
 *                this title is an overlay: kept out of the overview, workspace
 *                thumbnails, Alt+Tab and the window switcher (repeatable)
 * Values may be double-quoted (spaces); # starts a comment outside quotes.
 */
export function parseAppList(text) {
    const out = [];
    for (const raw of (text ?? '').split('\n')) {
        // drop a comment: the first # outside double quotes
        let line = '', quoted = false;
        for (const ch of raw) {
            if (ch === '"')
                quoted = !quoted;
            else if (ch === '#' && !quoted)
                break;
            line += ch;
        }
        const tokens = line.match(/[^\s"=]+="[^"]*"|[^\s"]+/g) ?? [];
        if (!tokens.length)
            continue;
        const [id, ...rest] = tokens;
        const entry = {id: id.endsWith('.desktop') ? id : `${id}.desktop`, argv0: [], comm: [], exe: [],
            overlayTitle: [], flags: new Set()};
        for (const t of rest) {
            const m = /^(argv0|comm|exe|overlay-title)=(.*)$/.exec(t);
            if (!m) {
                entry.flags.add(t);
                continue;
            }
            const value = m[2].replace(/^"(.*)"$/, '$1');
            if (m[1] === 'overlay-title')
                entry.overlayTitle.push(value);
            else
                entry[m[1]].push(m[1] === 'argv0' ? value.toLowerCase() : value);
        }
        out.push(entry);
    }
    return out;
}

// An Exec program that is one of these says nothing about which app a process is.
const GENERIC_PROGRAMS = /^(python[\d.]*|perl[\d.]*|ruby[\d.]*|node(js)?|java|bash|sh|dash|zsh|fish|env|flatpak|snap|gjs(-console)?|electron\d*|wine(64)?(-preloader)?|wine64-preloader|mono|dotnet|steam|bwrap|xdg-open|gio|busybox|sudo|pkexec|systemd-run|dbus-run-session|appimagekit.*|AppRun)$/;

const argv0Base = a => (a ?? '').split(/[\\/]/).pop().toLowerCase();

/**
 * The processes that ARE this app, found without any window: start points for
 * the same climb select() does from window owners. Sources:
 *   - executable == the desktop entry's program (after symlinks), unless that
 *     program is generic (python, bash, env, snap, wine, ...),
 *   - the hints (argv0= / comm= / exe=),
 *   - with includeScope (support apps only, i.e. protection): members of the
 *     app's own scopes. Never for kill start points: Claude's scope also holds
 *     everything Claude Code sessions left behind.
 * Only this uid, app.slice, and the shell's own mount namespace (a container
 * with the same /opt/wechat paths is never matched).
 */
export function signature(table, spec, opts) {
    const appSlice = `${opts.cgroupBase}/app.slice/`;
    const selfNs = table.info(opts.selfPid)?.mntns ?? null;
    const prog = realProgram(execProgram(spec.exec));
    const progOk = prog && prog.startsWith('/') && !GENERIC_PROGRAMS.test(basename(prog)) ? prog : null;
    const hints = {argv0: spec.argv0 ?? [], comm: spec.comm ?? [], exe: spec.exe ?? []};
    const needArgv = hints.argv0.length > 0;
    let scopePids = null;
    if (spec.includeScope) {
        scopePids = new Set();
        const rel = appSlice.replace(/\/$/, '');
        for (const name of table.reader.cgroupChildren(rel)) {
            if (scopeNamedFor(name, spec.appId)) {
                for (const p of table.reader.cgroupProcs(`${rel}/${name}`))
                    scopePids.add(p);
            }
        }
    }
    const out = [];
    for (const pid of table._stat.keys()) {
        if (pid === opts.selfPid)
            continue;
        const st = table._stat.get(pid);
        const commHit = hints.comm.includes(st.comm);
        const scopeHit = scopePids?.has(pid) ?? false;
        // cheap filters first: only read exe/argv for plausible processes
        let why = commHit ? `comm ${st.comm}` : scopeHit ? 'in the app\'s scope' : null;
        if (!why && (progOk || hints.exe.length || needArgv)) {
            const i = table.info(pid);
            const exe = i?.exe;
            if (exe && progOk && exe === progOk)
                why = `executable ${exe}`;
            else if (exe && hints.exe.some(h => (h.endsWith('/') ? exe.startsWith(h) : exe === h)))
                why = `executable ${exe}`;
            else if (needArgv && i && hints.argv0.includes(argv0Base(i.argv?.[0])))
                why = `argv0 ${argv0Base(i.argv?.[0])}`;
        }
        if (!why)
            continue;
        const i = table.info(pid);
        if (!i || i.uid !== opts.uid || !i.cgroup?.startsWith(appSlice))
            continue;
        // An executable PATH means nothing in another mount namespace (container,
        // snap): there only with the app's own scope as proof (snap.<name>.<app>-*).
        // comm/argv0 hints are not paths (Proton apps run in a pressure-vessel ns).
        // Docker is out anyway (system.slice).
        if (/^executable /.test(why) && selfNs && i.mntns && i.mntns !== selfNs) {
            const scope = i.cgroup.slice(appSlice.length).split('/')[0];
            if (!scopeNamedFor(scope, spec.appId))
                continue;
        }
        out.push({pid, start: i.start, comm: i.comm, why});
    }
    return out;
}

/**
 * Which listed app a process (e.g. a tray item's D-Bus owner) belongs to:
 * the app whose kill set contains it, or one of whose roots is an ancestor.
 * @param {Map<string, {members: object[], roots: object[]}>} sets per app id
 */
export function ownerApp(table, pid, sets) {
    const chain = [pid, ...table.ancestors(pid)];
    for (const [appId, res] of sets) {
        if (res.members?.some(m => m.pid === pid))
            return appId;
    }
    for (const [appId, res] of sets) {
        const roots = new Set((res.roots ?? []).map(r => r.pid));
        if (chain.some(p => roots.has(p)))
            return appId;
    }
    return null;
}
