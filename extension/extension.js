import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {QuickMenuToggle, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';

import {IPhoneButton, PHONE_ICON, fillRecent} from './panel.js';

// The Bluetooth work (ANCS notifications, AMS media control) lives in the
// iphone-notify daemon (a systemd user service). This extension is only its
// UI, talking to it over the session bus.
const BUS_NAME = 'io.github.arjun.iPhoneNotify';
const OBJ_PATH = '/io/github/arjun/iPhoneNotify';
const UNIT = 'iphone-notify.service';
const STATUS_AREA_ID = 'iphone-notify';

// GTypes can't be re-registered, so give each load unique names; this lets
// the extension be reloaded in a running session without logging out.
const TYPE_SUFFIX = Date.now();

const DaemonProxy = Gio.DBusProxy.makeProxyWrapper(`
<node>
  <interface name="${BUS_NAME}">
    <method name="GetState">
      <arg type="s" direction="out"/><arg type="s" direction="out"/><arg type="b" direction="out"/>
    </method>
    <method name="GetRecent"><arg type="a(sssx)" direction="out"/></method>
    <method name="StartPairing"/>
    <method name="StopPairing"/>
    <method name="GetMedia"><arg type="a{sv}" direction="out"/></method>
    <method name="MediaCommand"><arg type="s" direction="in"/></method>
    <method name="SetVolume"><arg type="d" direction="in"/></method>
    <method name="GetBattery"><arg type="i" direction="out"/></method>
    <method name="GetSettings"><arg type="a{sv}" direction="out"/></method>
    <method name="SetSetting"><arg type="s" direction="in"/><arg type="v" direction="in"/></method>
    <method name="SetAppMuted"><arg type="s" direction="in"/><arg type="b" direction="in"/></method>
    <method name="GetApps"><arg type="a(sb)" direction="out"/></method>
    <signal name="StateChanged"><arg type="s"/><arg type="s"/><arg type="b"/></signal>
    <signal name="PairingCode"><arg type="u"/></signal>
    <signal name="NotificationReceived">
      <arg type="s"/><arg type="s"/><arg type="s"/><arg type="x"/>
    </signal>
    <signal name="MediaChanged"><arg type="a{sv}"/></signal>
    <signal name="BatteryChanged"><arg type="i"/></signal>
    <signal name="SettingsChanged"><arg type="a{sv}"/></signal>
  </interface>
</node>`);

/** a{sv} arrives as {key: GLib.Variant}; turn it into plain values. */
function unpackDict(dict) {
    return Object.fromEntries(Object.entries(dict).map(([k, v]) => [k, v.recursiveUnpack()]));
}

const IPhoneToggle = GObject.registerClass({
    GTypeName: `IPhoneNotifyToggle${TYPE_SUFFIX}`,
}, class IPhoneToggle extends QuickMenuToggle {
    _init(indicator) {
        super._init({title: 'iPhone', gicon: PHONE_ICON, toggleMode: false});
        this._indicator = indicator;
        this._state = {running: false, status: 'waiting', device: '', pairing: false};
        this._code = null;

        this.menu.setHeader(PHONE_ICON, 'iPhone Notifications');

        this._pairItem = this.menu.addAction('Pair new iPhone…', () => this._togglePairing());
        this._hintItem = new PopupMenu.PopupMenuItem('', {reactive: false});
        this._hintItem.label.clutterText.lineWrap = true;
        this._hintItem.label.add_style_class_name('iphone-notify-hint');
        this.menu.addMenuItem(this._hintItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem('Recent'));
        this._recentSection = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._recentSection);

        this.connect('clicked', () => this._setServiceEnabled(!this._state.running));
        this._sync();
    }

    setState(patch) {
        Object.assign(this._state, patch);
        if (!this._state.pairing)
            this._code = null;
        this._sync();
    }

    setPairingCode(code) {
        this._code = String(code).padStart(6, '0');
        this._sync();
    }

    setRecent(items) {
        fillRecent(this._recentSection, items);
    }

    _sync() {
        const {running, status, device, pairing} = this._state;
        this.checked = running;
        let subtitle;
        if (!running)
            subtitle = 'Off';
        else if (status === 'bluetooth-off')
            subtitle = 'Bluetooth is off';
        else if (pairing)
            subtitle = 'Pairing…';
        else if (status === 'connected')
            subtitle = device || 'Connected';
        else if (status === 'blocked')
            subtitle = 'Allow on iPhone';
        else
            subtitle = 'Not connected';
        this.subtitle = subtitle;
        this.menu.setHeader(PHONE_ICON, 'iPhone Notifications', subtitle);

        this._pairItem.visible = running && status !== 'bluetooth-off';
        this._pairItem.label.text = pairing ? 'Cancel pairing' : 'Pair new iPhone…';

        let hint = null;
        if (!running)
            hint = 'Turn on to mirror notifications from a paired iPhone.';
        else if (pairing && this._code)
            hint = `Pairing code ${this._code}\nTap Pair on the iPhone if it shows the same code, then Allow notifications.`;
        else if (pairing)
            hint = 'On the iPhone: Settings › Bluetooth, tap this computer under Other Devices.';
        else if (status === 'blocked')
            hint = `${device || 'The iPhone'} is connected but isn't sharing notifications. On the iPhone: Settings › Bluetooth › ⓘ next to this computer › turn on Share System Notifications.`;
        this._hintItem.visible = hint !== null;
        this._hintItem.label.text = hint ?? '';

        this._indicator.setConnected(running && status === 'connected', device);
    }

    _togglePairing() {
        this._indicator.callDaemon(this._state.pairing ? 'StopPairing' : 'StartPairing');
    }

    _setServiceEnabled(enable) {
        try {
            const proc = Gio.Subprocess.new(
                ['systemctl', '--user', enable ? 'enable' : 'disable', '--now', UNIT],
                Gio.SubprocessFlags.STDERR_PIPE);
            proc.communicate_utf8_async(null, null, (p, res) => {
                try {
                    const [, , stderr] = p.communicate_utf8_finish(res);
                    if (!p.get_successful())
                        Main.notifyError('iPhone Notifications', stderr.trim() ||
                            `Could not ${enable ? 'start' : 'stop'} ${UNIT}. Run install.sh first.`);
                } catch (e) {
                    logError(e, 'iphone-notify');
                }
            });
        } catch (e) {
            Main.notifyError('iPhone Notifications', e.message);
        }
    }
});

const IPhoneIndicator = GObject.registerClass({
    GTypeName: `IPhoneNotifyIndicator${TYPE_SUFFIX}`,
}, class IPhoneIndicator extends SystemIndicator {
    _init() {
        super._init();

        // The top-bar icon is its own button (shown while the phone is
        // connected) so clicking it opens the music controls.
        this._button = new IPhoneButton({
            command: name => this.callDaemon('MediaCommand', name),
            setVolume: volume => this.callDaemon('SetVolume', volume),
            setSetting: (key, value) =>
                this.callDaemon('SetSetting', key, new GLib.Variant('b', value)),
            setAppMuted: (app, muted) => this.callDaemon('SetAppMuted', app, muted),
        });
        this._button.visible = false;
        const quickSettings = Main.panel.statusArea.quickSettings?.container;
        const index = Main.panel._rightBox.get_children().indexOf(quickSettings);
        Main.panel.addToStatusArea(STATUS_AREA_ID, this._button, Math.max(index, 0), 'right');

        this._toggle = new IPhoneToggle(this);
        this.quickSettingsItems.push(this._toggle);

        this._proxy = null;
        this._signalIds = [];
        this._cancellable = new Gio.Cancellable();
        new DaemonProxy(Gio.DBus.session, BUS_NAME, OBJ_PATH, (proxy, error) => {
            if (error) {
                if (!error.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                    logError(error, 'iphone-notify: proxy');
                return;
            }
            this._attach(proxy);
        }, this._cancellable, Gio.DBusProxyFlags.DO_NOT_AUTO_START);
    }

    _attach(proxy) {
        this._proxy = proxy;
        this._signalIds = [
            proxy.connectSignal('StateChanged', (_p, _s, [status, device, pairing]) =>
                this._toggle.setState({status, device, pairing})),
            proxy.connectSignal('PairingCode', (_p, _s, [code]) =>
                this._toggle.setPairingCode(code)),
            proxy.connectSignal('NotificationReceived', () => this._refreshRecent()),
            proxy.connectSignal('SettingsChanged', (_p, _s, [settings]) => {
                this._button?.setSettings(unpackDict(settings));
                this._refreshApps();
            }),
            proxy.connectSignal('MediaChanged', (_p, _s, [media]) =>
                this._button?.setMedia(unpackDict(media))),
            proxy.connectSignal('BatteryChanged', (_p, _s, [percentage]) =>
                this._button?.setBattery(percentage)),
        ];
        this._ownerId = proxy.connect('notify::g-name-owner', () => this._refresh());
        this._refresh();
    }

    async _refresh() {
        if (!this._proxy?.g_name_owner) {
            this._toggle?.setState({running: false, status: 'waiting', device: '', pairing: false});
            this._toggle?.setRecent([]);
            this._button?.setRecent([]);
            this._button?.setMedia({});
            this._button?.setBattery(-1);
            this._button?.setSettings({});
            this._button?.setApps([]);
            return;
        }
        try {
            const [status, device, pairing] = await this._proxy.GetStateAsync();
            this._toggle?.setState({running: true, status, device, pairing});
            await this._refreshRecent();
        } catch (e) {
            logError(e, 'iphone-notify: GetState');
        }
        await this._refreshMedia();
        await this._refreshSettings();
    }

    async _refreshSettings() {
        try {
            const [settings] = await this._proxy.GetSettingsAsync();
            this._button?.setSettings(unpackDict(settings));
        } catch (e) {
            if (!e.matches?.(Gio.DBusError, Gio.DBusError.UNKNOWN_METHOD))
                logError(e, 'iphone-notify: GetSettings');
            this._button?.setSettings({});
        }
        await this._refreshApps();
    }

    async _refreshApps() {
        try {
            const [apps] = await this._proxy.GetAppsAsync();
            this._button?.setApps(apps);
        } catch (e) {
            if (!e.matches?.(Gio.DBusError, Gio.DBusError.UNKNOWN_METHOD))
                logError(e, 'iphone-notify: GetApps');
        }
    }

    async _refreshRecent() {
        try {
            const [items] = await this._proxy.GetRecentAsync();
            this._toggle?.setRecent(items);
            this._button?.setRecent(items);
            this._refreshApps();
        } catch (e) {
            logError(e, 'iphone-notify: GetRecent');
        }
    }

    async _refreshMedia() {
        try {
            const [media] = await this._proxy.GetMediaAsync();
            this._button?.setMedia(unpackDict(media));
            const [percentage] = await this._proxy.GetBatteryAsync();
            this._button?.setBattery(percentage);
        } catch (e) {
            // A daemon from before media control was added doesn't have these.
            if (!e.matches?.(Gio.DBusError, Gio.DBusError.UNKNOWN_METHOD))
                logError(e, 'iphone-notify: GetMedia');
            this._button?.setMedia({});
            this._button?.setBattery(-1);
        }
    }

    callDaemon(method, ...args) {
        this._proxy?.[`${method}Async`](...args).catch(e => logError(e, `iphone-notify: ${method}`));
    }

    setConnected(connected, device) {
        this._button.visible = connected;
        this._button.setDevice(device);
        if (!connected)
            this._button.menu.close();
    }

    destroy() {
        this._cancellable.cancel();
        if (this._proxy) {
            this._signalIds.forEach(id => this._proxy.disconnectSignal(id));
            if (this._ownerId)
                this._proxy.disconnect(this._ownerId);
            this._proxy = null;
        }
        this.quickSettingsItems.forEach(item => item.destroy());
        this._toggle = null;
        this._button.destroy();
        this._button = null;
        super.destroy();
    }
});

export default class IPhoneNotifyExtension extends Extension {
    enable() {
        this._indicator = new IPhoneIndicator();
        Main.panel.statusArea.quickSettings.addExternalIndicator(this._indicator);
    }

    disable() {
        this._indicator?.destroy();
        this._indicator = null;
    }
}
