# App Quit (`app-quit@zihan.local`)

"Quit" in an app icon's right-click menu (app grid, dash, Ubuntu Dock) normally
only closes windows, so tray apps such as WeChat or the Claude desktop app stay
running in the background. With this extension "Quit" really ends the app.

## What Quit does

1. It runs the normal, graceful close first.
2. If a window is still open 10 s later (for example a "save changes?" dialog),
   it stops there and kills nothing.
3. Otherwise, 1.5 s after the last window is gone, the app's own processes get
   SIGTERM, and whatever is left 4 s later gets SIGKILL.

The kill set is built per app, not from a whole cgroup: the app's root process
and its subtree, plus orphans in the app's scope whose executable is the same
file or lies in the app's install tree. Other apps' windows and process trees,
terminals and anything outside `app.slice` are never touched. Signals are sent
through a pidfd after re-checking each process's start time (`sigsafe.py`), so
a reused PID is never hit.

These are only closed gracefully, never killed: browser web apps (Chrome PWAs),
GApplication apps that export `app.quit`, and apps started from a terminal.

## Mac style for "usage apps"

`~/.config/app-quit/usage-apps.txt` is created on first use with WeChat and the
Claude desktop app. For these apps:

- closing the window (X) hides it to the tray, and the app keeps its dock dot;
- a dock click shows it again (through its tray item);
- dock "Quit" ends it;
- its top-bar tray icon is hidden, since the dock already shows it.

One desktop id per line, `#` comments. Optional hints when the app's Exec line is
a script or interpreter: `argv0=NAME`, `comm=NAME`, `exe=PATH`. The flag
`norelaunch` means "never relaunch the app just to show it".

## Support apps

`~/.config/app-quit/support-apps.txt` (created with Vocalinux and LocalSend)
lists helper apps that are never force-killed, not even by Quit, and that stay
out of the dock's list of running apps (they keep their dot in the app grid).
`overlay-title="TITLE"` marks a window of that app with exactly that title as an
overlay: it is kept out of the overview, workspace thumbnails and Alt+Tab
(Vocalinux's dictation overlay).

Both files are watched: saved changes apply right away, no relogin needed.

## D-Bus (session bus, read-only)

`io.github.zdong104.AppQuit` (object path: the name with dots turned into slashes):

- `DryRun(appId)`: what Quit would end for that app, without doing it;
- `Pending()`: quits in progress;
- `Background()`: state of the usage and support apps and their tray items.

    n=io.github.zdong104.AppQuit
    gdbus call --session --dest $n --object-path /${n//.//} --method $n.DryRun wechat.desktop

Journal lines are tagged `[app-quit]`.

## Files

| File | Role |
|---|---|
| `extension.js` | loader: imports the newest `impl-N.js` |
| `impl-4.js` | menus, dock hooks, quit flow, usage/support apps, D-Bus |
| `select-3.js` | which processes Quit may end (pure logic) |
| `menu-labels.js` | menu items that only relaunch an app |
| `sigsafe.py` | sends signals through pidfds after checking start times |
