# Calendar

A Google Calendar-style **Calendar** app, and a top-bar clock menu that opens it. It works on the
calendars GNOME already knows about: your Google (or other online) accounts from **Settings → Online
Accounts**, and the local "On This Computer" calendar. Edits are saved through GNOME's own calendar
service (evolution-data-server), so a change you make here is synced to Google like any other.

It also takes over event reminders from the stock "Events and Tasks Reminders" window.

- [The Calendar app](#the-calendar-app)
- [Reminders](#reminders)
- [Clock menu click-through](#clock-menu-click-through)
- [Troubleshooting](#troubleshooting)

---

## The Calendar app

Open **Calendar** from the app grid (or click an event in the clock menu, below).

| View | Shortcut |
| --- | --- |
| Day | `D` |
| Week | `W` |
| Month | `M` |
| Schedule (agenda list) | `A` |
| Today | `T` |
| Previous / next | `←` / `→` (or `Page Up` / `Page Down`) |
| New event | `Ctrl+N` |

- **Create:** drag across empty time in Day or Week view, or press `Ctrl+N`.
- **Move and resize:** drag an event, or drag its bottom edge. For a repeating event you are asked
  whether to change only this one or all of them.
- **Edit:** click an event for its details, then edit title, time, calendar, location, notes and
  reminder. Meeting links (Google Meet, Zoom, Teams) get a **Join** button.
- **Tasks** from your task lists show with a checkbox; tick it to mark the task done.
- **Zoom the time axis:** pinch on the touchpad, or `Ctrl+scroll`, from the whole day on one screen
  down to 5-minute slots. The point under your fingers stays put. `Ctrl+=` / `Ctrl+-` zoom in and
  out, and `Ctrl+0` resets the zoom. The zoom level is remembered.
- Calendars you cannot write to (holidays, shared calendars you only see) are marked read-only.

## Reminders

The stock GNOME reminder window lists past events as if they were overdue tasks and offers a
"snooze" that makes little sense for a calendar. Calendar replaces it:

| Stock "Events and Tasks Reminders" | Calendar |
| --- | --- |
| A reminder stays in a list window until you dismiss it, even after the event is over. | A reminder is a normal desktop notification with **Join** (when the event has a meeting link) and **Dismiss**. A reminder whose event has already ended is cleared on its own. |
| Past events show up as "overdue". | Only tasks can be overdue. |
| Snooze. | No snooze. |

Calendar starts in the background at login to deliver reminders; no window opens until you ask for
one. The stock reminder service is not started while Calendar is installed, so you are not notified
twice.

## Clock menu click-through

In the top bar's date menu:

- **Click an event** to open it in Calendar, ready to edit.
- **Click the events card** to open the selected day in Calendar.
- **Double-click a day** in the month grid to open that day. A single click still just selects it.

If the menu's event list ever does not match what Calendar knows about, the rows stay as in stock
GNOME (not clickable) rather than opening the wrong event.

## Troubleshooting

- **No events:** add your account in **Settings → Online Accounts** and turn on **Calendar** for it.
  The app shows what GNOME's calendar service has.
- **Clicks in the clock menu do nothing:** the extension needs a log-out and log-in after it was
  installed. Check that **Calendar click-through** is on in the Extensions app.
- **Log file:** `~/.cache/reminders-plus/reminders-plus.log`. Window size, view and zoom are saved in
  `~/.config/reminders-plus/state.json`.

**Source:** `payload/rootfs/usr/local/share/reminders-plus/` (app),
`payload/rootfs/usr/local/bin/reminders-plus` (launcher),
`payload/extensions/calendar-click@zihan.local/` (clock menu).
