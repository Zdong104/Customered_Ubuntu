/**
 * menu-labels.js: dock / app grid menu items that only relaunch an app (pure,
 * testable under plain gjs). For a background usage app (Shell.App STOPPED,
 * processes alive) the dock's "New Window" is app.open_new_window() on a stopped
 * app, i.e. a plain launch of its Exec line, and the GPU item exists only for a
 * stopped app and calls app.launch(): both relaunch it (stuck umu forwarders for
 * Teams; a second-instance hand-off at best for WeChat/Claude, which the dock
 * click already does through the tray item). Desktop actions, Pin/Unpin and
 * Quit are not in this list.
 */
export const RELAUNCH_LABELS = ['New Window', 'Launch using Discrete Graphics Card',
    'Launch using Integrated Graphics Card'];

/** English labels plus their translations through each `translate` function. */
export function relaunchLabels(translate = []) {
    const out = new Set(RELAUNCH_LABELS);
    for (const l of RELAUNCH_LABELS) {
        for (const t of translate) {
            try {
                const s = t(l);
                if (s)
                    out.add(s);
            } catch {}
        }
    }
    return out;
}

/** The items of `items` ({label: {text}}) to hide. */
export function relaunchItems(items, labels) {
    return items.filter(i => i?.label?.text && labels.has(i.label.text));
}
