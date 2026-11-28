// Focus Info: a tiny session-bus service that reports the focused native
// Wayland window, because GNOME has no compositor CLI (like hyprctl/swaymsg)
// for this. The hyprctl shim (/usr/local/lib/preload/shims/hyprctl) is a shim that calls Get() and prints the
// result in the JSON shape Vocalinux's focused-window probe parses
// (vocalinux/text_injection/focused_window.py, _focused_from_json_object:
// keys "class", "app_id", "pid"). Title is deliberately left out.
// XWayland windows return '' so Vocalinux falls back to its xdotool probe.
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BUS_NAME = 'io.github.zdong104.FocusInfo';
const OBJECT_PATH = `/${BUS_NAME.replaceAll('.', '/')}`;
const IFACE = `
<node>
  <interface name="io.github.zdong104.FocusInfo">
    <method name="Get">
      <arg type="s" direction="out" name="json"/>
    </method>
  </interface>
</node>`;

class FocusInfoService {
    Get() {
        try {
            const w = global.display.focus_window;
            if (!w || w.get_client_type() !== Meta.WindowClientType.WAYLAND)
                return '';
            const wmClass = w.get_wm_class() ?? '';
            return JSON.stringify({class: wmClass, app_id: wmClass, pid: w.get_pid()});
        } catch (e) {
            return '';
        }
    }
}

export default class FocusInfoExtension extends Extension {
    enable() {
        this._service = new FocusInfoService();
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, this._service);
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);
        this._nameId = Gio.bus_own_name_on_connection(Gio.DBus.session, BUS_NAME,
            Gio.BusNameOwnerFlags.NONE, null, null);
    }

    disable() {
        if (this._nameId)
            Gio.bus_unown_name(this._nameId);
        this._nameId = 0;
        this._dbus?.unexport();
        this._dbus = null;
        this._service = null;
    }
}
