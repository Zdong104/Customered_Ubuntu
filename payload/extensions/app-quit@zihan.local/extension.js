// Thin loader: imports the newest impl-N.js so later fixes load with
// `gnome-extensions disable app-quit@zihan.local; sleep 2; gnome-extensions enable ...`
// instead of a relogin (ES modules are cached per file name for the life of the
// shell, so a fix goes into a NEW impl-N.js; a changed select.js likewise needs a
// new name, imported by the new impl).
import Gio from 'gi://Gio';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

export default class AppQuit extends Extension {
    enable() {
        const token = this._token = (this._token ?? 0) + 1;
        let best = 0;
        const it = this.dir.enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        for (let info; (info = it.next_file(null));) {
            const m = /^impl-(\d+)\.js$/.exec(info.get_name());
            if (m)
                best = Math.max(best, Number(m[1]));
        }
        import(`./impl-${best}.js`).then(mod => {
            if (token !== this._token)
                return;
            this._impl = new mod.Impl(this);
            this._impl.enable();
            console.log(`[app-quit] enabled impl-${best}`);
        }).catch(e => logError(e, 'app-quit'));
    }

    disable() {
        this._token = (this._token ?? 0) + 1;
        this._impl?.disable();
        this._impl = null;
    }
}
