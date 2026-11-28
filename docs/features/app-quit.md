# App Quit

In stock GNOME, **Quit** in an app icon's right-click menu only closes the app's windows. Apps that
live in the tray, such as WeChat or the Claude desktop app, keep running in the background with no
dock dot to show it. With App Quit, **Quit really ends the app**, and a dock dot always means the app
is running.

- [What Quit does](#what-quit-does)
- [Mac-style apps: X hides, Quit quits](#mac-style-apps-x-hides-quit-quits)
- [Helper apps](#helper-apps)
- [Checking what Quit would do](#checking-what-quit-would-do)

---

## What Quit does

Right-click (or press and hold) an app in the dock, the dash or the app grid and choose **Quit**.

1. The app is first asked to close normally, as in stock GNOME.
2. If a window is still open 10 seconds later, for example a "Save changes?" dialog, App Quit stops
   there and ends nothing. Answer the dialog, then choose Quit again.
3. Otherwise, once the last window is gone, the app's own processes are asked to exit, and anything
   still running a few seconds later is stopped.

Only that app's own processes are ever touched. Other apps, terminals and everything outside your
desktop session's apps are left alone. Browser web apps (Chrome apps such as Teams or Outlook on the
web), apps that have their own "Quit" and apps started from a terminal are only closed normally,
never stopped.

## Mac-style apps: X hides, Quit quits

For **WeChat** and the **Claude** desktop app, closing the window (X) hides it to the background, as
those apps intend, but the app keeps its dock dot. Clicking the dock icon shows the window again,
and **Quit** in the dock menu ends the app. Their top-bar tray icons are hidden, because the dock
already shows them.

The list is `~/.config/app-quit/usage-apps.txt`: one app id (the `.desktop` file name) per line,
`#` for comments. Saved changes apply straight away.

## Helper apps

Vocalinux (voice typing) and LocalSend are background helpers. They are listed in
`~/.config/app-quit/support-apps.txt`: Quit never force-stops them, and they stay out of the dock's
list of running apps while keeping their dot in the app grid. Vocalinux's dictation overlay is also
kept out of the overview, workspace thumbnails and `Alt+Tab`.

## Checking what Quit would do

Without ending anything, this lists the processes Quit would end for an app:

```sh
n=io.github.zdong104.AppQuit
gdbus call --session --dest $n --object-path /${n//.//} --method $n.DryRun wechat.desktop
```

Log lines are tagged `[app-quit]`: `journalctl --user -b | grep app-quit`.

**Source:** `payload/extensions/app-quit@zihan.local/`
