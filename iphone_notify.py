#!/usr/bin/python3
"""iphone-notify: mirror iPhone notifications and control its music from Linux.

Uses Apple Notification Center Service (ANCS) and Apple Media Service (AMS)
over Bluetooth LE, the same mechanisms smartwatches use. Nothing has to be
installed on the iPhone.

  iphone-notify            # run the daemon (what the systemd user service runs)
  iphone-notify pair       # pair an iPhone (asks the running daemon if there is one)
  iphone-notify media      # show what is playing on the iPhone
  iphone-notify next       # play, pause, toggle, next, previous, volume-up, ...
  iphone-notify history [TEXT]   # past notifications, optionally only matching TEXT

The daemon exposes io.github.arjun.iPhoneNotify on the session bus, which the
GNOME Shell extension uses for its Quick Settings tile and top-bar menu.
"""
import argparse
import collections
import json
import logging
import os
import signal
import struct
import subprocess
import sys
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import Gio, GLib

log = logging.getLogger("iphone-notify")

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
BATTERY_IFACE = "org.bluez.Battery1"
CHAR_IFACE = "org.bluez.GattCharacteristic1"
AGENT_IFACE = "org.bluez.Agent1"
ADV_IFACE = "org.bluez.LEAdvertisement1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

SVC_NAME = "io.github.arjun.iPhoneNotify"
SVC_PATH = "/io/github/arjun/iPhoneNotify"

ANCS_SERVICE = "7905f431-b5ce-4e99-a40f-4b1e122d00d0"
NOTIF_SOURCE = "9fbf120d-6301-42d9-8c58-25e699a21dbd"
CONTROL_POINT = "69d1d8f3-45e1-49a8-9821-9bbdfdaad9d9"
DATA_SOURCE = "22eac6e9-24d6-4bb5-be44-b36ace7c7bfb"
ANCS_CHARS = (NOTIF_SOURCE, CONTROL_POINT, DATA_SOURCE)

AMS_SERVICE = "89d3502b-0f36-433a-8ef4-c502ad55f8dc"
REMOTE_COMMAND = "9b3c81d8-57b1-4a8a-b8df-0e56f7ca51c2"
ENTITY_UPDATE = "2f7cabce-808d-411f-9a0c-bb92ba96c102"
ENTITY_ATTRIBUTE = "c6b2f38c-23ab-46d8-a6ab-a3a870bbd5d7"
AMS_CHARS = (REMOTE_COMMAND, ENTITY_UPDATE, ENTITY_ATTRIBUTE)

# ANCS protocol constants
EVT_ADDED, EVT_MODIFIED, EVT_REMOVED = 0, 1, 2
FLAG_SILENT, FLAG_IMPORTANT, FLAG_PREEXISTING = 0x01, 0x02, 0x04
FLAG_POSITIVE_ACTION, FLAG_NEGATIVE_ACTION = 0x08, 0x10
CMD_GET_NOTIF_ATTRS, CMD_GET_APP_ATTRS, CMD_PERFORM_ACTION = 0, 1, 2
ATTR_APP_ID, ATTR_TITLE, ATTR_SUBTITLE, ATTR_MESSAGE = 0, 1, 2, 3
ATTR_POSITIVE_LABEL, ATTR_NEGATIVE_LABEL = 6, 7
ATTRS_WITH_MAX_LEN = (ATTR_TITLE, ATTR_SUBTITLE, ATTR_MESSAGE)
ACTION_POSITIVE, ACTION_NEGATIVE = 0, 1
APP_ATTR_DISPLAY_NAME = 0
CATEGORY_INCOMING_CALL = 1
MAX_ATTR_LEN = 512
REQUEST_TIMEOUT_S = 5
RECONNECT_INTERVAL_S = 30
RESUBSCRIBE_S = 15
PAIR_TIMEOUT_S = 180
RECENT_MAX = 20           # notifications the extension's menu gets
HISTORY_MAX = 200         # notifications kept on disk
HISTORY_SAVE_DELAY_S = 2
BATTERY_ALERTS = (20, 10)  # percent; each alerts once until the phone charges past it again
BATTERY_REARM = 5
AWAY_CHECK_S = 10         # how often to try reaching the phone after it drops
AWAY_ATTEMPTS = 6         # failed tries (~1 min) before the phone counts as gone
RING_MAX_S = 60

# AMS protocol constants
ENT_PLAYER, ENT_QUEUE, ENT_TRACK = 0, 1, 2
PLAYER_NAME, PLAYER_PLAYBACK_INFO, PLAYER_VOLUME = 0, 1, 2
QUEUE_INDEX, QUEUE_COUNT, QUEUE_SHUFFLE, QUEUE_REPEAT = 0, 1, 2, 3
TRACK_ARTIST, TRACK_ALBUM, TRACK_TITLE, TRACK_DURATION = 0, 1, 2, 3
UPDATE_TRUNCATED = 0x01
MEDIA_COMMANDS = {
    "play": 0, "pause": 1, "toggle": 2, "next": 3, "previous": 4,
    "volume-up": 5, "volume-down": 6, "repeat": 7, "shuffle": 8,
    "skip-forward": 9, "skip-backward": 10, "like": 11, "dislike": 12, "bookmark": 13,
}
VOLUME_STEP = 1 / 16       # what one iPhone volume button press changes
VOLUME_MAX_STEPS = 20
MEDIA_EMIT_DELAY_MS = 60   # entity updates arrive in bursts; signal once per burst

STATE_DIR = os.path.join(
    os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "iphone-notify")
STATE_FILE = os.path.join(STATE_DIR, "devices")
HISTORY_FILE = os.path.join(STATE_DIR, "history.json")
SETTINGS_FILE = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "iphone-notify", "settings.json")

DEFAULT_SETTINGS = {
    "battery_alerts": True,
    "lock_when_away": False,
    "ringtone": True,
    "muted_apps": [],   # app names as shown in notifications
    "links": {},        # iPhone app id or name -> URL opened when its notification is clicked
}
BOOL_SETTINGS = ("battery_alerts", "lock_when_away", "ringtone")

# Clicking a notification from one of these iPhone apps opens its web version.
WEB_LINKS = {
    "net.whatsapp.WhatsApp": "https://web.whatsapp.com/",
    "net.whatsapp.WhatsAppSMB": "https://web.whatsapp.com/",
    "com.google.Gmail": "https://mail.google.com/",
    "com.tinyspeck.chatlyio": "https://app.slack.com/client",
    "com.microsoft.skype.teams": "https://teams.microsoft.com/",
    "ph.telegra.Telegraph": "https://web.telegram.org/",
    "com.facebook.Messenger": "https://www.messenger.com/",
    "com.burbn.instagram": "https://www.instagram.com/direct/inbox/",
    "com.hammerandchisel.discord": "https://discord.com/app",
    "com.microsoft.Office.Outlook": "https://outlook.office.com/mail/",
    "com.linkedin.LinkedIn": "https://www.linkedin.com/messaging/",
    "com.atebits.Tweetie2": "https://x.com/notifications",
    "com.google.calendar": "https://calendar.google.com/",
    "com.google.ios.youtube": "https://www.youtube.com/",
    "com.reddit.Reddit": "https://www.reddit.com/notifications",
    "com.github.stormbreaker.prod": "https://github.com/notifications",
}


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    """Write atomically so a crash can't leave a half-written file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Desktop notifications (org.freedesktop.Notifications on the session bus)
# --------------------------------------------------------------------------
class Notifier:
    def __init__(self, bus):
        try:
            obj = bus.get_object("org.freedesktop.Notifications", "/org/freedesktop/Notifications")
            self.iface = dbus.Interface(obj, "org.freedesktop.Notifications")
        except dbus.DBusException as e:
            log.warning("No desktop notification service (%s); printing only", e)
            self.iface = None
        self.on_action = None  # callable(desktop_id, action_key)
        if self.iface:
            bus.add_signal_receiver(self._action_invoked, "ActionInvoked",
                                    "org.freedesktop.Notifications")

    def _action_invoked(self, notif_id, key):
        if self.on_action:
            self.on_action(int(notif_id), str(key))

    def show(self, app_name, summary, body, replaces_id=0, urgency=1, actions=(),
             icon="phone-apple-iphone-symbolic", category=None):
        """actions: (key, label) pairs shown as buttons; the key "default" is a
        click on the notification itself."""
        log.info("[%s] %s: %s", app_name, summary, body.replace("\n", " | "))
        if not self.iface:
            return 0
        flat = [s for pair in actions for s in pair]
        hints = {"urgency": dbus.Byte(urgency)}
        if category:
            hints["category"] = dbus.String(category)
        try:
            return int(self.iface.Notify(
                app_name, dbus.UInt32(replaces_id), icon,
                summary, GLib.markup_escape_text(body), dbus.Array(flat, signature="s"),
                hints, dbus.Int32(-1)))
        except dbus.DBusException as e:
            log.warning("Notify failed: %s", e)
            return 0

    def close(self, notif_id):
        if self.iface and notif_id:
            try:
                self.iface.CloseNotification(dbus.UInt32(notif_id))
            except dbus.DBusException:
                pass


# --------------------------------------------------------------------------
# Session-bus API used by the GNOME Shell extension
# --------------------------------------------------------------------------
class DaemonService(dbus.service.Object):
    def __init__(self, bus, app):
        # Passing the BusName to Object keeps it referenced (the name is released
        # when the BusName is garbage collected).
        super().__init__(dbus.service.BusName(SVC_NAME, bus, do_not_queue=True), SVC_PATH)
        self.app = app

    @dbus.service.method(SVC_NAME, in_signature="", out_signature="ssb")
    def GetState(self):
        return self.app.state()

    @dbus.service.method(SVC_NAME, in_signature="", out_signature="a(sssx)")
    def GetRecent(self):
        return dbus.Array(self.app.history(limit=RECENT_MAX), signature="(sssx)")

    @dbus.service.method(SVC_NAME, in_signature="", out_signature="")
    def StartPairing(self):
        self.app.start_pairing(PAIR_TIMEOUT_S)

    @dbus.service.method(SVC_NAME, in_signature="", out_signature="")
    def StopPairing(self):
        self.app.stop_pairing()

    @dbus.service.signal(SVC_NAME, signature="ssb")
    def StateChanged(self, status, device, pairing):
        pass

    @dbus.service.signal(SVC_NAME, signature="u")
    def PairingCode(self, passkey):
        pass

    @dbus.service.signal(SVC_NAME, signature="sssx")
    def NotificationReceived(self, app, title, body, timestamp):
        pass

    # -- media (AMS) and battery --------------------------------------------
    @dbus.service.method(SVC_NAME, in_signature="", out_signature="a{sv}")
    def GetMedia(self):
        return self.app.media()

    @dbus.service.method(SVC_NAME, in_signature="s", out_signature="")
    def MediaCommand(self, name):
        if not self.app.media_command(str(name)):
            raise dbus.exceptions.DBusException(
                f"Cannot send {name!r}: unknown command or no iPhone connected",
                name=SVC_NAME + ".Error.Failed")

    @dbus.service.method(SVC_NAME, in_signature="d", out_signature="")
    def SetVolume(self, volume):
        self.app.set_volume(float(volume))

    @dbus.service.method(SVC_NAME, in_signature="", out_signature="i")
    def GetBattery(self):
        return self.app.battery()

    @dbus.service.signal(SVC_NAME, signature="a{sv}")
    def MediaChanged(self, media):
        pass

    @dbus.service.signal(SVC_NAME, signature="i")
    def BatteryChanged(self, percentage):
        pass

    # -- settings, muted apps and history -----------------------------------
    @dbus.service.method(SVC_NAME, in_signature="", out_signature="a{sv}")
    def GetSettings(self):
        return self.app.settings_dict()

    @dbus.service.method(SVC_NAME, in_signature="sv", out_signature="")
    def SetSetting(self, key, value):
        if not self.app.set_setting(str(key), value):
            raise dbus.exceptions.DBusException(
                f"Unknown setting {key!r}", name=SVC_NAME + ".Error.Failed")

    @dbus.service.method(SVC_NAME, in_signature="sb", out_signature="")
    def SetAppMuted(self, app, muted):
        self.app.set_app_muted(str(app), bool(muted))

    @dbus.service.method(SVC_NAME, in_signature="", out_signature="a(sb)")
    def GetApps(self):
        """Apps seen in the history (newest first) and muted apps, with their muted state."""
        return dbus.Array(self.app.apps(), signature="(sb)")

    @dbus.service.method(SVC_NAME, in_signature="su", out_signature="a(sssx)")
    def GetHistory(self, query, limit):
        return dbus.Array(self.app.history(str(query), int(limit)), signature="(sssx)")

    @dbus.service.signal(SVC_NAME, signature="a{sv}")
    def SettingsChanged(self, settings):
        pass


# --------------------------------------------------------------------------
# BlueZ helper objects we export: pairing agent and LE advertisement
# --------------------------------------------------------------------------
class PairingAgent(dbus.service.Object):
    """Accepts pairing. Only registered with BlueZ while pairing is active."""
    PATH = "/org/iphonenotify/agent"

    def __init__(self, bus, app):
        super().__init__(bus, self.PATH)
        self.app = app

    @dbus.service.method(AGENT_IFACE, in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey):
        self.app.on_pairing_code(passkey)

    @dbus.service.method(AGENT_IFACE, in_signature="o", out_signature="")
    def RequestAuthorization(self, device):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
        return "0000"

    @dbus.service.method(AGENT_IFACE, in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
        return dbus.UInt32(0)

    @dbus.service.method(AGENT_IFACE, in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
        self.app.on_pairing_code(passkey)

    @dbus.service.method(AGENT_IFACE, in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
        log.info("PIN: %s", pincode)

    @dbus.service.method(AGENT_IFACE, in_signature="", out_signature="")
    def Cancel(self):
        log.info("Pairing cancelled by the phone")


class Advertisement(dbus.service.Object):
    """LE advertisement soliciting ANCS, so the iPhone lists/reconnects to us."""
    PATH = "/org/iphonenotify/adv0"

    def __init__(self, bus, name):
        super().__init__(bus, self.PATH)
        self.name = name[:8]  # must fit in the 31-byte advertising payload
        self.discoverable = False  # LE general-discoverable flag, only while pairing

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        if iface != ADV_IFACE:
            raise dbus.exceptions.DBusException(
                "org.freedesktop.DBus.Error.InvalidArgs", "Unknown interface")
        return {
            "Type": "peripheral",
            "SolicitUUIDs": dbus.Array([ANCS_SERVICE], signature="s"),
            "LocalName": dbus.String(self.name),
            "Discoverable": dbus.Boolean(self.discoverable),
        }

    @dbus.service.method(ADV_IFACE, in_signature="", out_signature="")
    def Release(self):
        log.debug("Advertisement released")


# --------------------------------------------------------------------------
# One ANCS session per connected iPhone
# --------------------------------------------------------------------------
class AncsSession:
    NOTIF_ATTRS = (ATTR_APP_ID, ATTR_TITLE, ATTR_SUBTITLE, ATTR_MESSAGE,
                   ATTR_POSITIVE_LABEL, ATTR_NEGATIVE_LABEL)

    def __init__(self, app, dev_path, chars):
        self.app = app
        self.dev_path = dev_path
        self.ns_path = chars[NOTIF_SOURCE]
        self.ds_path = chars[DATA_SOURCE]
        self.cp = dbus.Interface(app.bus.get_object(BLUEZ, chars[CONTROL_POINT]), CHAR_IFACE)
        self.queue = collections.deque()  # pending Control Point requests
        self.inflight = None
        self.buf = bytearray()
        self.timeout_id = None
        self.events = {}            # uid -> (category, flags)
        self.desktop_ids = {}       # uid -> desktop notification id
        self.logged = set()         # uids already added to the history
        self.waiting_for_app = {}   # app_id -> [(uid, attrs)]
        self.ready = False
        self.blocked = False   # connected, but the iPhone won't share notifications
        self.retry_id = None
        self.closed = False
        self.attempts = 0

    # -- setup ------------------------------------------------------------
    def start(self):
        if self.closed:
            return False
        self.attempts += 1
        log.log(logging.DEBUG if self.blocked else logging.INFO,
                "ANCS found on %s, subscribing", self.dev_path)
        ds = dbus.Interface(self.app.bus.get_object(BLUEZ, self.ds_path), CHAR_IFACE)
        ns = dbus.Interface(self.app.bus.get_object(BLUEZ, self.ns_path), CHAR_IFACE)
        # Data Source must be subscribed before Notification Source.
        ds.StartNotify(
            reply_handler=lambda: ns.StartNotify(
                reply_handler=self._subscribed, error_handler=self._sub_error),
            error_handler=self._sub_error)
        return False

    def _subscribed(self):
        # StartNotify can succeed even though the iPhone refused to enable
        # notifications (e.g. "Share System Notifications" is off for this
        # computer). BlueZ only sets Notifying once the phone accepted.
        if not self.closed:
            GLib.timeout_add_seconds(2, self.check_notifying)

    def _notifying(self, path):
        try:
            props = dbus.Interface(self.app.bus.get_object(BLUEZ, path), PROPS_IFACE)
            return bool(props.Get(CHAR_IFACE, "Notifying"))
        except dbus.DBusException:
            return False

    def check_notifying(self, final=True):
        """final=False: one characteristic just started notifying; the other may follow."""
        if self.closed or self.ready:
            return False
        if self._notifying(self.ns_path) and self._notifying(self.ds_path):
            self.ready = True
            self.blocked = False
            log.info("Receiving notifications from %s", self.app.device_name(self.dev_path))
            self.app.on_session_ready(self)
        elif final and not self.retry_id:
            if not self.blocked:
                self.blocked = True
                log.warning("%s is connected but not sharing notifications. On the iPhone: "
                            "Settings > Bluetooth > (i) next to this computer > turn on "
                            "'Share System Notifications'. Retrying every %ds.",
                            self.app.device_name(self.dev_path), RESUBSCRIBE_S)
                self.app.emit_state()
            self.retry_id = GLib.timeout_add_seconds(RESUBSCRIBE_S, self._resubscribe)
        return False

    def _resubscribe(self):
        self.retry_id = None
        if self.closed or self.ready:
            return False
        log.debug("Resubscribing on %s", self.dev_path)
        for path in (self.ns_path, self.ds_path):
            dbus.Interface(self.app.bus.get_object(BLUEZ, path), CHAR_IFACE).StopNotify(
                reply_handler=lambda: None, error_handler=lambda e: None)
        self.attempts = 0
        GLib.timeout_add_seconds(1, self.start)
        return False

    def _sub_error(self, e):
        # Right after a reconnect BlueZ may still be busy restoring the GATT
        # subscription and answers InProgress; that is worth retrying.
        if e.get_dbus_name() == "org.bluez.Error.InProgress" and self.attempts < 5:
            log.debug("Subscribe in progress on %s, retrying", self.dev_path)
            GLib.timeout_add_seconds(2, self.start)
            return
        log.warning("Subscribe failed on %s: %s", self.dev_path, e.get_dbus_message())
        self.app.drop_session(self.dev_path)

    def close(self):
        self.closed = True
        self._cancel_timeout()
        for uid in self.events:
            self.app.stop_ringing((self.dev_path, uid))
        if self.retry_id:
            GLib.source_remove(self.retry_id)
            self.retry_id = None

    # -- incoming characteristic values -----------------------------------
    def on_value(self, char_path, value):
        data = bytes(value)
        if char_path == self.ns_path:
            self._on_notification_source(data)
        elif char_path == self.ds_path:
            self._on_data_source(data)

    def _on_notification_source(self, data):
        if len(data) < 8:
            return
        event, flags, category, _count, uid = struct.unpack_from("<BBBBI", data)
        log.debug("NS event=%d flags=%#x cat=%d uid=%d", event, flags, category, uid)
        if event == EVT_REMOVED:
            self.events.pop(uid, None)
            self.logged.discard(uid)
            self.app.stop_ringing((self.dev_path, uid))
            desktop_id = self.desktop_ids.pop(uid, 0)
            self.app.links.pop(desktop_id, None)
            self.app.notifier.close(desktop_id)
            return
        if event == EVT_ADDED and flags & FLAG_PREEXISTING and not self.app.args.show_existing:
            return
        self.events[uid] = (category, flags)
        req = struct.pack("<BI", CMD_GET_NOTIF_ATTRS, uid)
        for attr in self.NOTIF_ATTRS:
            req += (struct.pack("<BH", attr, MAX_ATTR_LEN) if attr in ATTRS_WITH_MAX_LEN
                    else bytes([attr]))
        self._enqueue(("notif", uid, req))

    def perform_action(self, desktop_id, key):
        """Run a notification's action on the phone (clear it, answer a call, ...)."""
        action = {"positive": ACTION_POSITIVE, "negative": ACTION_NEGATIVE}.get(key)
        uid = next((u for u, d in self.desktop_ids.items() if d == desktop_id), None)
        if action is None or uid is None or self.closed:
            return False
        log.info("Performing %s action on notification %d", key, uid)
        self.app.stop_ringing((self.dev_path, uid))
        self.cp.WriteValue(
            dbus.Array(struct.pack("<BIB", CMD_PERFORM_ACTION, uid, action), signature="y"),
            {"type": dbus.String("request")}, reply_handler=lambda: None,
            error_handler=lambda e: log.debug("Action failed: %s", e.get_dbus_message()))
        return True

    def _on_data_source(self, data):
        if not self.inflight:
            return
        self.buf.extend(data)
        kind = self.inflight[0]
        parsed = self._parse_notif() if kind == "notif" else self._parse_app()
        if parsed is None:
            return  # wait for more fragments
        self._finish()
        if kind == "notif":
            self._got_notif_attrs(*parsed)
        else:
            self._got_app_attrs(*parsed)

    # -- Data Source parsing ----------------------------------------------
    @staticmethod
    def _parse_attrs(buf, pos, count, partial=False):
        """partial: return what has arrived so far instead of None when short."""
        attrs = {}
        for _ in range(count):
            if len(buf) < pos + 3:
                return attrs if partial else None
            attr_id, length = struct.unpack_from("<BH", buf, pos)
            pos += 3
            if len(buf) < pos + length:
                return attrs if partial else None
            attrs[attr_id] = bytes(buf[pos:pos + length]).decode("utf-8", "replace")
            pos += length
        return attrs

    def _parse_notif(self, partial=False):
        if len(self.buf) < 5:
            return None
        uid = struct.unpack_from("<I", self.buf, 1)[0]
        attrs = self._parse_attrs(self.buf, 5, len(self.NOTIF_ATTRS), partial)
        return None if attrs is None else (uid, attrs)

    def _parse_app(self):
        end = self.buf.find(b"\0", 1)
        if end < 0:
            return None
        app_id = bytes(self.buf[1:end]).decode("utf-8", "replace")
        attrs = self._parse_attrs(self.buf, end + 1, 1)
        return None if attrs is None else (app_id, attrs)

    # -- Control Point request queue (one in flight at a time) -------------
    def _enqueue(self, req):
        self.queue.append(req)
        self._pump()

    def _pump(self):
        if self.closed or self.inflight or not self.queue:
            return
        self.inflight = self.queue.popleft()
        self.buf.clear()
        self.cp.WriteValue(
            dbus.Array(self.inflight[2], signature="y"), {"type": dbus.String("request")},
            reply_handler=lambda: None, error_handler=self._write_error)
        self.timeout_id = GLib.timeout_add_seconds(REQUEST_TIMEOUT_S, self._timed_out)

    def _write_error(self, e):
        # e.g. the notification vanished before we asked for it
        log.debug("Control Point write failed: %s", e.get_dbus_message())
        self._finish()

    def _timed_out(self):
        log.debug("Request timed out: %s", self.inflight[:2] if self.inflight else None)
        self.timeout_id = None
        # Show what did arrive rather than dropping the notification.
        parsed = None
        if self.inflight and self.inflight[0] == "notif":
            parsed = self._parse_notif(partial=True)
        self._finish()
        if parsed and ATTR_APP_ID in parsed[1]:
            self._got_notif_attrs(*parsed)
        return False

    def _cancel_timeout(self):
        if self.timeout_id:
            GLib.source_remove(self.timeout_id)
            self.timeout_id = None

    def _finish(self):
        self._cancel_timeout()
        self.inflight = None
        self.buf.clear()
        GLib.idle_add(lambda: self._pump() and False)

    # -- turning attributes into desktop notifications --------------------
    def _got_notif_attrs(self, uid, attrs):
        app_id = attrs.get(ATTR_APP_ID, "")
        if app_id and app_id not in self.app.app_names:
            waiting = self.waiting_for_app.setdefault(app_id, [])
            waiting.append((uid, attrs))
            if len(waiting) == 1:
                req = bytes([CMD_GET_APP_ATTRS]) + app_id.encode() + b"\0" + bytes([APP_ATTR_DISPLAY_NAME])
                self._enqueue(("app", app_id, req))
            return
        self._display(uid, attrs)

    def _got_app_attrs(self, app_id, attrs):
        self.app.app_names[app_id] = attrs.get(APP_ATTR_DISPLAY_NAME) or app_id
        for uid, nattrs in self.waiting_for_app.pop(app_id, []):
            self._display(uid, nattrs)

    def _display(self, uid, attrs):
        if uid not in self.events:
            return  # removed while we were fetching it
        category, flags = self.events[uid]
        app_id = attrs.get(ATTR_APP_ID, "")
        app_name = self.app.app_names.get(app_id) or app_id or "iPhone"
        title = attrs.get(ATTR_TITLE, "").strip()
        body = "\n".join(s for s in (attrs.get(ATTR_SUBTITLE, "").strip(),
                                    attrs.get(ATTR_MESSAGE, "").strip()) if s)
        summary = f"{app_name}: {title}" if title and title != app_name else app_name
        is_call = category == CATEGORY_INCOMING_CALL
        muted = self.app.is_muted(app_name, app_id)
        is_new = uid not in self.logged
        self.logged.add(uid)
        if muted:
            log.debug("Muted: [%s] %s", app_name, summary)
        else:
            urgency = 2 if is_call or flags & FLAG_IMPORTANT else 1
            actions = []
            link = self.app.link_for(app_id, app_name)
            if link:
                actions.append(("default", "Open"))
            if flags & FLAG_POSITIVE_ACTION:
                actions.append(("positive", attrs.get(ATTR_POSITIVE_LABEL, "").strip() or "Open"))
            if flags & FLAG_NEGATIVE_ACTION:
                actions.append(("negative", attrs.get(ATTR_NEGATIVE_LABEL, "").strip() or "Clear"))
            desktop_id = self.app.notifier.show(
                app_name, summary, body, self.desktop_ids.get(uid, 0), urgency, actions,
                icon="call-start-symbolic" if is_call else "phone-apple-iphone-symbolic",
                category="call.incoming" if is_call else None)
            self.desktop_ids[uid] = desktop_id
            if link and desktop_id:
                self.app.links[desktop_id] = link
            if is_call and is_new:
                self.app.start_ringing((self.dev_path, uid))
        if is_new:
            self.app.on_notification(app_name, title, body, app_id, muted)
        if len(self.logged) > 500:  # bound memory for notifications never removed
            for old in list(self.logged)[:100]:
                self.logged.discard(old)
                self.desktop_ids.pop(old, None)
                self.events.pop(old, None)


# --------------------------------------------------------------------------
# One AMS (Apple Media Service) session per connected iPhone
# --------------------------------------------------------------------------
class AmsSession:
    """Tracks what the iPhone is playing and sends it playback commands."""
    SUBSCRIPTIONS = (
        (ENT_PLAYER, (PLAYER_NAME, PLAYER_PLAYBACK_INFO, PLAYER_VOLUME)),
        (ENT_QUEUE, (QUEUE_INDEX, QUEUE_COUNT, QUEUE_SHUFFLE, QUEUE_REPEAT)),
        (ENT_TRACK, (TRACK_ARTIST, TRACK_ALBUM, TRACK_TITLE, TRACK_DURATION)),
    )

    def __init__(self, app, dev_path, chars):
        self.app = app
        self.dev_path = dev_path
        self.rc_path = chars[REMOTE_COMMAND]
        self.eu_path = chars[ENTITY_UPDATE]
        get = lambda uuid: dbus.Interface(app.bus.get_object(BLUEZ, chars[uuid]), CHAR_IFACE)
        self.rc = get(REMOTE_COMMAND)
        self.eu = get(ENTITY_UPDATE)
        self.ea = get(ENTITY_ATTRIBUTE)
        self.values = {}          # (entity, attribute) -> str
        self.info_time = 0.0      # when the playback info (elapsed time) arrived
        self.commands = set()     # command ids the current player accepts
        self.full_queue = collections.deque()  # truncated values to fetch in full
        self.fetching = False
        self.ready = False
        self.closed = False
        self.attempts = 0
        self.retry_id = None
        self.emit_id = None
        self.volume_target = None
        self.volume_steps = 0
        self.volume_timeout_id = None

    # -- setup ------------------------------------------------------------
    def start(self):
        self.retry_id = None
        if self.closed or self.ready:
            return False
        self.attempts += 1
        log.debug("AMS found on %s, subscribing", self.dev_path)
        self._load_cached_commands()
        self.rc.StartNotify(reply_handler=lambda: None, error_handler=lambda e: None)
        self.eu.StartNotify(reply_handler=lambda: self._subscribe(0), error_handler=self._error)
        return False

    def _load_cached_commands(self):
        """On reconnect BlueZ restores the subscription itself, so the phone can send
        its command list before this session exists, and only resends it when it
        changes. BlueZ keeps the last value, so start from that."""
        try:
            props = dbus.Interface(self.app.bus.get_object(BLUEZ, self.rc_path), PROPS_IFACE)
            cached = bytes(props.Get(CHAR_IFACE, "Value"))
        except dbus.DBusException:
            return
        if cached and not self.commands:
            self.commands = set(cached)
            log.debug("AMS commands (cached): %s", sorted(self.commands))

    def _subscribe(self, index):
        """Ask for updates on each entity in turn (one write per entity)."""
        if self.closed:
            return
        if index >= len(self.SUBSCRIPTIONS):
            if not self.ready:
                self.ready = True
                log.info("Media control ready on %s", self.app.device_name(self.dev_path))
                self.app.on_media_changed()
            return
        entity, attrs = self.SUBSCRIPTIONS[index]
        self.eu.WriteValue(
            dbus.Array(bytes((entity,) + attrs), signature="y"), {"type": dbus.String("request")},
            reply_handler=lambda: self._subscribe(index + 1), error_handler=self._error)

    def _error(self, e):
        # Fails until the iPhone has been allowed to share with this computer,
        # and transiently right after a reconnect; keep trying for a while.
        log.debug("AMS subscribe failed on %s: %s", self.dev_path, e.get_dbus_message())
        if not self.closed and not self.retry_id and self.attempts < 20:
            delay = 2 if e.get_dbus_name() == "org.bluez.Error.InProgress" else RESUBSCRIBE_S
            self.retry_id = GLib.timeout_add_seconds(delay, self.start)

    def close(self):
        self.closed = True
        self.ready = False
        for attr in ("retry_id", "emit_id", "volume_timeout_id"):
            if getattr(self, attr):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, None)

    # -- incoming characteristic values -----------------------------------
    def on_value(self, char_path, value):
        data = bytes(value)
        if char_path == self.rc_path:
            self.commands = set(data)
            log.debug("AMS commands: %s", sorted(self.commands))
            self._changed()
        elif char_path == self.eu_path and len(data) >= 3:
            entity, attr, flags = data[0], data[1], data[2]
            self._store(entity, attr, data[3:].decode("utf-8", "replace"))
            if flags & UPDATE_TRUNCATED:
                self.full_queue.append((entity, attr))
                self._fetch_full()

    def _store(self, entity, attr, text):
        log.debug("AMS entity=%d attr=%d value=%r", entity, attr, text)
        self.values[(entity, attr)] = text
        if (entity, attr) == (ENT_PLAYER, PLAYER_PLAYBACK_INFO):
            self.info_time = time.time()
        elif (entity, attr) == (ENT_PLAYER, PLAYER_VOLUME):
            self._volume_step()
        self._changed()

    def _fetch_full(self):
        """Read a value that didn't fit in one update (long titles) in full."""
        if self.fetching or self.closed or not self.full_queue:
            return
        self.fetching = True
        entity, attr = self.full_queue.popleft()

        def done(value=None):
            self.fetching = False
            if value is not None and not self.closed:
                self._store(entity, attr, bytes(value).decode("utf-8", "replace"))
            self._fetch_full()

        self.ea.WriteValue(
            dbus.Array(bytes((entity, attr)), signature="y"), {"type": dbus.String("request")},
            reply_handler=lambda: self.ea.ReadValue(
                {}, reply_handler=done, error_handler=lambda e: done()),
            error_handler=lambda e: done())

    def _changed(self):
        if not self.emit_id and not self.closed:
            self.emit_id = GLib.timeout_add(MEDIA_EMIT_DELAY_MS, self._emit)

    def _emit(self):
        self.emit_id = None
        self.app.on_media_changed()
        return False

    # -- commands ----------------------------------------------------------
    def command(self, name):
        cmd = MEDIA_COMMANDS.get(name)
        if cmd is None or self.closed or not self.ready:
            return False
        log.debug("AMS command %s", name)
        self.rc.WriteValue(
            dbus.Array(bytes((cmd,)), signature="y"), {"type": dbus.String("request")},
            reply_handler=lambda: None,
            error_handler=lambda e: log.debug("AMS command %s failed: %s", name, e.get_dbus_message()))
        return True

    def set_volume(self, target):
        """AMS only has volume up/down, so step until the phone reports the target."""
        self.volume_target = min(1.0, max(0.0, target))
        self.volume_steps = 0
        self._volume_step()

    def _volume_step(self):
        if self.volume_timeout_id:
            GLib.source_remove(self.volume_timeout_id)
            self.volume_timeout_id = None
        current = self._float(ENT_PLAYER, PLAYER_VOLUME, -1.0)
        if self.volume_target is None or current < 0:
            self.volume_target = None
            return
        diff = self.volume_target - current
        if abs(diff) <= VOLUME_STEP * 0.55 or self.volume_steps >= VOLUME_MAX_STEPS:
            self.volume_target = None
            return
        self.volume_steps += 1
        self.command("volume-up" if diff > 0 else "volume-down")
        # The next step is taken when the new volume comes back; give up if it never does.
        self.volume_timeout_id = GLib.timeout_add(1500, self._volume_gave_up)

    def _volume_gave_up(self):
        self.volume_timeout_id = None
        self.volume_target = None
        return False

    # -- state reported to the extension ------------------------------------
    def _float(self, entity, attr, default=0.0):
        try:
            return float(self.values.get((entity, attr), ""))
        except ValueError:
            return default

    def _int(self, entity, attr, default=0):
        return int(self._float(entity, attr, default))

    def media(self):
        v = self.values
        info = (v.get((ENT_PLAYER, PLAYER_PLAYBACK_INFO), "").split(",") + ["", "", ""])[:3]
        try:
            state, rate, elapsed = int(info[0] or 0), float(info[1] or 0), float(info[2] or 0)
        except ValueError:
            state, rate, elapsed = 0, 0.0, 0.0
        return {
            "available": dbus.Boolean(self.ready),
            "player": dbus.String(v.get((ENT_PLAYER, PLAYER_NAME), "")),
            "state": dbus.Int32(state),   # 0 paused, 1 playing, 2 rewinding, 3 fast-forwarding
            "rate": dbus.Double(rate),
            "elapsed": dbus.Double(elapsed),
            "updated": dbus.Double(self.info_time),   # unix time `elapsed` was measured at
            "volume": dbus.Double(self._float(ENT_PLAYER, PLAYER_VOLUME, -1.0)),
            "title": dbus.String(v.get((ENT_TRACK, TRACK_TITLE), "")),
            "artist": dbus.String(v.get((ENT_TRACK, TRACK_ARTIST), "")),
            "album": dbus.String(v.get((ENT_TRACK, TRACK_ALBUM), "")),
            "duration": dbus.Double(self._float(ENT_TRACK, TRACK_DURATION)),
            "queue-index": dbus.Int32(self._int(ENT_QUEUE, QUEUE_INDEX, -1)),
            "queue-count": dbus.Int32(self._int(ENT_QUEUE, QUEUE_COUNT)),
            "shuffle": dbus.Int32(self._int(ENT_QUEUE, QUEUE_SHUFFLE)),   # 0 off, 1 one, 2 all
            "repeat": dbus.Int32(self._int(ENT_QUEUE, QUEUE_REPEAT)),     # 0 off, 1 one, 2 all
            "commands": dbus.Array(sorted(
                n for n, c in MEDIA_COMMANDS.items() if c in self.commands), signature="s"),
        }


# --------------------------------------------------------------------------
# Main application: watches BlueZ, manages sessions and pairing
# --------------------------------------------------------------------------
class App:
    def __init__(self, args, service_bus_name):
        self.args = args
        self.bus = dbus.SystemBus()
        session_bus = dbus.SessionBus()
        self.notifier = Notifier(session_bus)
        self.notifier.on_action = self._on_notification_action
        self.service = DaemonService(session_bus, self) if service_bus_name else None
        self.om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OM_IFACE)
        self.adapter_path = self._find_adapter()
        self.adapter_props = dbus.Interface(
            self.bus.get_object(BLUEZ, self.adapter_path), PROPS_IFACE)
        self.agent_mgr = dbus.Interface(
            self.bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.AgentManager1")
        self.agent = PairingAgent(self.bus, self)
        self.chars = collections.defaultdict(dict)  # dev_path -> {uuid: char_path}
        self.char_owner = {}                        # char_path -> dev_path
        self.sessions = {}                          # dev_path -> AncsSession
        self.media_sessions = {}                    # dev_path -> AmsSession
        self.app_names = {}
        self.settings = self._load_settings()
        self.recent = collections.deque(
            (tuple(h) for h in load_json(HISTORY_FILE, []) if isinstance(h, list) and len(h) == 6),
            maxlen=HISTORY_MAX)   # (app, title, body, ts, app_id, muted), newest first
        self.history_save_id = None
        self.links = {}           # desktop notification id -> URL
        self.ringing = {}         # (dev_path, uid) -> canberra-gtk-play process
        self.battery_alerted = set()
        self.away_id = None
        self.away_attempts = 0
        self.locked_for_away = False
        self.dnd_held = collections.Counter()   # app -> notifications held during DND
        self.notif_settings = None
        try:
            self.notif_settings = Gio.Settings.new("org.gnome.desktop.notifications")
            self.dnd = not self.notif_settings.get_boolean("show-banners")
            self.notif_settings.connect("changed::show-banners", self._on_dnd_changed)
        except Exception as e:  # schema missing outside GNOME
            log.debug("No GNOME notification settings: %s", e)
            self.dnd = False
        self.screensaver = None
        try:
            self.screensaver = dbus.Interface(
                session_bus.get_object("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
                                       introspect=False), "org.gnome.ScreenSaver")
        except dbus.DBusException as e:
            log.debug("No screensaver service: %s", e)
        self.known = self._load_known()
        self.pairing = False
        self.pair_timeout_id = None
        self.loop = GLib.MainLoop()
        self.adv = None
        self.powered = bool(self.adapter_props.Get(ADAPTER_IFACE, "Powered"))

    # -- state reported to the extension ----------------------------------
    def state(self):
        """(status, device, pairing); status is connected, blocked, waiting or bluetooth-off."""
        if not self.powered:
            return ("bluetooth-off", "", self.pairing)
        ready = [s for s in self.sessions.values() if s.ready]
        if ready:
            return ("connected", self.device_name(ready[0].dev_path), self.pairing)
        blocked = [s for s in self.sessions.values() if s.blocked]
        if blocked:
            return ("blocked", self.device_name(blocked[0].dev_path), self.pairing)
        return ("waiting", "", self.pairing)

    def emit_state(self):
        if self.service:
            self.service.StateChanged(*self.state())
            self.emit_battery()

    def on_session_ready(self, session):
        self.remember(session.dev_path)
        self._phone_returned(session.dev_path)
        if self.pairing:
            self.notifier.show("iPhone", f"Connected to {self.device_name(session.dev_path)}",
                               "iPhone notifications will now show up here.")
            self.stop_pairing()
        self.emit_state()

    def _on_notification_action(self, desktop_id, key):
        if key == "default":
            url = self.links.pop(desktop_id, None)
            if url:
                log.info("Opening %s", url)
                try:
                    Gio.AppInfo.launch_default_for_uri(url, None)
                except GLib.Error as e:
                    log.warning("Could not open %s: %s", url, e.message)
            return
        for session in self.sessions.values():
            if session.perform_action(desktop_id, key):
                return

    # -- settings -----------------------------------------------------------
    def _load_settings(self):
        settings = dict(DEFAULT_SETTINGS)
        stored = load_json(SETTINGS_FILE, {})
        if isinstance(stored, dict):
            settings.update({k: v for k, v in stored.items() if k in DEFAULT_SETTINGS})
        return settings

    def settings_dict(self):
        d = {k: dbus.Boolean(bool(self.settings[k])) for k in BOOL_SETTINGS}
        d["muted_apps"] = dbus.Array([str(a) for a in self.settings["muted_apps"]], signature="s")
        return dbus.Dictionary(d, signature="sv")

    def _settings_changed(self):
        save_json(SETTINGS_FILE, self.settings)
        if self.service:
            self.service.SettingsChanged(self.settings_dict())

    def set_setting(self, key, value):
        if key not in BOOL_SETTINGS:
            return False
        self.settings[key] = bool(value)
        log.info("Setting %s = %s", key, self.settings[key])
        if key == "battery_alerts":
            self.battery_alerted.clear()
            self._check_battery(self.battery())
        elif key == "lock_when_away" and not value:
            self._stop_away_check()
        elif key == "ringtone" and not value:
            for key_ in list(self.ringing):
                self.stop_ringing(key_)
        self._settings_changed()
        return True

    def is_muted(self, app_name, app_id=""):
        muted = self.settings["muted_apps"]
        return app_name in muted or (app_id and app_id in muted)

    def set_app_muted(self, app, muted):
        apps = [a for a in self.settings["muted_apps"] if a != app]
        if muted:
            apps.append(app)
        self.settings["muted_apps"] = sorted(apps, key=str.casefold)
        log.info("%s %s", "Muted" if muted else "Unmuted", app)
        self._settings_changed()

    def apps(self):
        seen = []
        for app, *_ in self.recent:
            if app not in seen:
                seen.append(app)
        for app in self.settings["muted_apps"]:
            if app not in seen:
                seen.append(app)
        return [(app, self.is_muted(app)) for app in seen]

    def link_for(self, app_id, app_name):
        links = self.settings.get("links") or {}
        return links.get(app_id) or links.get(app_name) or WEB_LINKS.get(app_id)

    # -- history ------------------------------------------------------------
    def history(self, query="", limit=0):
        q = query.casefold()
        out = []
        for app, title, body, ts, _app_id, _muted in self.recent:
            if q and q not in f"{app}\n{title}\n{body}".casefold():
                continue
            out.append((app, title, body, dbus.Int64(ts)))
            if limit and len(out) >= limit:
                break
        return out

    def _save_history_soon(self):
        if not self.history_save_id:
            self.history_save_id = GLib.timeout_add_seconds(HISTORY_SAVE_DELAY_S, self._save_history)

    def _save_history(self):
        self.history_save_id = None
        try:
            save_json(HISTORY_FILE, [list(h) for h in self.recent])
        except OSError as e:
            log.warning("Could not save history: %s", e)
        return False

    # -- Do Not Disturb summary ----------------------------------------------
    def _on_dnd_changed(self, settings, _key):
        dnd = not settings.get_boolean("show-banners")
        if dnd == self.dnd:
            return
        self.dnd = dnd
        if dnd or not self.dnd_held:
            self.dnd_held.clear()
            return
        total = sum(self.dnd_held.values())
        apps = ", ".join(f"{app} ({n})" if n > 1 else app
                         for app, n in self.dnd_held.most_common(6))
        self.dnd_held.clear()
        self.notifier.show("iPhone", f"{total} iPhone notification{'s' if total != 1 else ''} "
                           "while Do Not Disturb was on", apps)

    # -- incoming call ringtone ---------------------------------------------
    def start_ringing(self, key):
        if not self.settings["ringtone"] or self.dnd or key in self.ringing:
            return
        try:
            proc = subprocess.Popen(
                ["canberra-gtk-play", "-i", "phone-incoming-call", "-d", "iPhone call",
                 "-l", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.debug("No ringtone: %s", e)
            return
        self.ringing[key] = proc
        GLib.timeout_add_seconds(RING_MAX_S, lambda: self.stop_ringing(key) and False)

    def stop_ringing(self, key):
        proc = self.ringing.pop(key, None)
        if proc and proc.poll() is None:
            proc.terminate()
        return False

    # -- lock the screen when the phone leaves -------------------------------
    def _phone_dropped(self):
        """The phone disconnected: a moment's drop is common, so only treat it as
        gone if it can't be reached for about a minute."""
        if not self.settings["lock_when_away"] or not self.powered or self.away_id:
            return
        if self._phone_path():
            return  # another iPhone is still connected
        log.info("iPhone dropped; checking whether it is still nearby")
        self.away_attempts = 0
        self.away_id = GLib.timeout_add_seconds(AWAY_CHECK_S, self._away_check)

    def _away_check(self):
        if self._phone_path():
            self.away_id = None
            return False
        self.away_attempts += 1
        if self.away_attempts < AWAY_ATTEMPTS:
            self._reconnect()
            return True
        self.away_id = None
        if not self.settings["lock_when_away"] or not self.powered:
            return False
        try:
            if self.screensaver and not self.screensaver.GetActive():
                log.info("iPhone is out of range; locking the screen")
                self.locked_for_away = True
                self.screensaver.Lock()
        except dbus.DBusException as e:
            log.warning("Could not lock the screen: %s", e)
        return False

    def _stop_away_check(self):
        if self.away_id:
            GLib.source_remove(self.away_id)
            self.away_id = None

    def _phone_returned(self, dev_path):
        self._stop_away_check()
        if self.locked_for_away:
            self.locked_for_away = False
            self.notifier.show("iPhone", f"{self.device_name(dev_path)} is back",
                               "The screen was locked while your iPhone was away.")

    # -- media and battery --------------------------------------------------
    def _media_session(self):
        ready = [s for s in self.media_sessions.values() if s.ready]
        return ready[0] if ready else None

    def media(self):
        session = self._media_session()
        if session:
            return dbus.Dictionary(session.media(), signature="sv")
        return dbus.Dictionary({"available": dbus.Boolean(False)}, signature="sv")

    def on_media_changed(self):
        if self.service:
            self.service.MediaChanged(self.media())

    def media_command(self, name):
        session = self._media_session()
        return bool(session and session.command(name))

    def set_volume(self, volume):
        session = self._media_session()
        if session:
            session.set_volume(volume)

    def _phone_path(self):
        """The iPhone we are talking to, if any."""
        for sessions in (self.sessions, self.media_sessions):
            for session in sessions.values():
                if session.ready:
                    return session.dev_path
        return None

    def battery(self):
        """Battery percentage of the connected iPhone, or -1 when unknown."""
        path = self._phone_path()
        if not path:
            return -1
        try:
            props = dbus.Interface(self.bus.get_object(BLUEZ, path), PROPS_IFACE)
            return int(props.Get(BATTERY_IFACE, "Percentage"))
        except dbus.DBusException:
            return -1

    def emit_battery(self):
        percentage = self.battery()
        self._check_battery(percentage)
        if self.service:
            self.service.BatteryChanged(dbus.Int32(percentage))

    def _check_battery(self, percentage):
        if percentage < 0:
            return
        for level in BATTERY_ALERTS:
            if percentage > level + BATTERY_REARM:
                self.battery_alerted.discard(level)
        if not self.settings["battery_alerts"]:
            return
        due = [level for level in BATTERY_ALERTS
               if percentage <= level and level not in self.battery_alerted]
        if not due:
            return
        self.battery_alerted.update(due)
        lowest = min(due)
        self.notifier.show(
            "iPhone", f"iPhone battery at {percentage}%",
            "Charge your iPhone soon." if lowest > 10 else "Your iPhone is almost out of charge.",
            urgency=2 if lowest <= 10 else 1,
            icon=f"battery-level-{max(0, percentage // 10 * 10)}-symbolic")

    def on_notification(self, app_name, title, body, app_id="", muted=False):
        ts = int(time.time())
        self.recent.appendleft((app_name, title, body, ts, app_id, bool(muted)))
        self._save_history_soon()
        if self.dnd and not muted:
            self.dnd_held[app_name] += 1
        if self.service:
            self.service.NotificationReceived(app_name, title, body, dbus.Int64(ts))

    def on_pairing_code(self, passkey):
        code = f"{passkey:06d}"
        print(f"\n>>> Pairing code {code} - tap 'Pair' on the iPhone if it shows the same code.\n",
              flush=True)
        self.notifier.show("iPhone", f"Pairing code {code}",
                           "Tap Pair on your iPhone if it shows the same code.", urgency=2)
        if self.service:
            self.service.PairingCode(dbus.UInt32(passkey))

    # -- pairing ------------------------------------------------------------
    def start_pairing(self, timeout_s=None):
        if self.pairing:
            return
        if not self.powered:
            log.warning("Turn Bluetooth on before pairing")
            return
        try:
            self.agent_mgr.RegisterAgent(PairingAgent.PATH, "DisplayYesNo")
            self.agent_mgr.RequestDefaultAgent(PairingAgent.PATH)
            self.adapter_props.Set(ADAPTER_IFACE, "Pairable", dbus.Boolean(True))
        except dbus.DBusException as e:
            log.warning("Could not start pairing: %s", e)
            return
        self.pairing = True
        # Become discoverable over LE only. Making the adapter (classic)
        # discoverable would let the iPhone pair over BR/EDR, where iOS never
        # offers to share notifications.
        self._readvertise(discoverable=True)
        if timeout_s:
            self.pair_timeout_id = GLib.timeout_add_seconds(timeout_s, self._pair_timed_out)
        name = self.adv.name if self.adv else "this computer"
        log.info("Pairing open: on the iPhone go to Settings > Bluetooth and tap %r", name)
        self.emit_state()

    def _pair_timed_out(self):
        self.pair_timeout_id = None
        log.info("Pairing window closed")
        self.stop_pairing()
        return False

    def stop_pairing(self):
        if not self.pairing:
            return
        self.pairing = False
        if self.pair_timeout_id:
            GLib.source_remove(self.pair_timeout_id)
            self.pair_timeout_id = None
        self._readvertise(discoverable=False)
        try:
            self.agent_mgr.UnregisterAgent(PairingAgent.PATH)
        except dbus.DBusException as e:
            log.debug("UnregisterAgent: %s", e)
        log.info("Pairing closed")
        self.emit_state()

    # -- discovery helpers ------------------------------------------------
    def _find_adapter(self):
        for path, ifaces in self.om.GetManagedObjects().items():
            if ADAPTER_IFACE in ifaces and (not self.args.adapter or path.endswith(self.args.adapter)):
                return path
        sys.exit("No Bluetooth adapter found. Is Bluetooth turned on?")

    def _dev_props(self, dev_path):
        try:
            props = dbus.Interface(self.bus.get_object(BLUEZ, dev_path), PROPS_IFACE)
            return props.GetAll(DEVICE_IFACE)
        except dbus.DBusException:
            return {}

    def device_name(self, dev_path):
        p = self._dev_props(dev_path)
        return str(p.get("Alias") or p.get("Address") or dev_path)

    def _load_known(self):
        try:
            with open(STATE_FILE) as f:
                return {line.strip() for line in f if line.strip()}
        except OSError:
            return set()

    def remember(self, dev_path):
        if dev_path in self.known:
            return
        self.known.add(dev_path)
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w") as f:
            f.write("\n".join(sorted(self.known)) + "\n")

    # -- characteristic tracking -----------------------------------------
    def _add_char(self, path, props):
        uuid = str(props.get("UUID", "")).lower()
        if uuid not in ANCS_CHARS + AMS_CHARS or not path.startswith(self.adapter_path + "/"):
            return
        dev_path = path.rsplit("/", 2)[0]
        self.chars[dev_path][uuid] = path
        self.char_owner[path] = dev_path
        self._try_start(dev_path)

    def _try_start(self, dev_path):
        chars = self.chars.get(dev_path, {})
        want_ancs = dev_path not in self.sessions and all(u in chars for u in ANCS_CHARS)
        want_ams = dev_path not in self.media_sessions and all(u in chars for u in AMS_CHARS)
        if not (want_ancs or want_ams):
            return
        props = self._dev_props(dev_path)
        if not (props.get("Connected") and props.get("ServicesResolved")):
            return
        if want_ancs:
            session = AncsSession(self, dev_path, chars)
            self.sessions[dev_path] = session
            session.start()
        if want_ams:
            media = AmsSession(self, dev_path, chars)
            self.media_sessions[dev_path] = media
            media.start()

    def drop_session(self, dev_path):
        media = self.media_sessions.pop(dev_path, None)
        if media:
            media.close()
            self.on_media_changed()
        session = self.sessions.pop(dev_path, None)
        if session:
            was_ready = session.ready
            session.close()
            log.info("Disconnected from %s", dev_path)
            self.emit_state()
            if was_ready:
                self._phone_dropped()

    # -- D-Bus signal handlers -------------------------------------------
    def _on_ifaces_added(self, path, ifaces):
        if CHAR_IFACE in ifaces:
            self._add_char(path, ifaces[CHAR_IFACE])

    def _on_ifaces_removed(self, path, ifaces):
        if CHAR_IFACE in ifaces and path in self.char_owner:
            dev_path = self.char_owner.pop(path)
            self.chars[dev_path] = {u: p for u, p in self.chars[dev_path].items() if p != path}
            self.drop_session(dev_path)
        if DEVICE_IFACE in ifaces:
            self.drop_session(path)
            self.chars.pop(path, None)

    def _on_props_changed(self, iface, changed, _invalidated, path=None):
        if iface == ADAPTER_IFACE and path == self.adapter_path and "Powered" in changed:
            self._set_powered(bool(changed["Powered"]))
        elif iface == CHAR_IFACE and "Value" in changed:
            dev_path = self.char_owner.get(path)
            for session in (self.sessions.get(dev_path), self.media_sessions.get(dev_path)):
                if session:
                    session.on_value(path, changed["Value"])
        elif iface == BATTERY_IFACE and "Percentage" in changed:
            if path == self._phone_path():
                self.emit_battery()
        elif iface == CHAR_IFACE and changed.get("Notifying"):
            session = self.sessions.get(self.char_owner.get(path))
            if session and path in (session.ns_path, session.ds_path):
                session.check_notifying(final=False)
        elif iface == DEVICE_IFACE:
            if changed.get("Connected") is not None and not changed["Connected"]:
                self.drop_session(path)
            if changed.get("ServicesResolved"):
                self._try_start(path)
            if changed.get("Paired") and self.pairing:
                self._trust(path)
                log.info("Paired with %s; waiting for notification access", self.device_name(path))

    def _trust(self, dev_path):
        try:
            props = dbus.Interface(self.bus.get_object(BLUEZ, dev_path), PROPS_IFACE)
            props.Set(DEVICE_IFACE, "Trusted", dbus.Boolean(True))
        except dbus.DBusException as e:
            log.warning("Could not mark device trusted: %s", e)

    # -- Bluetooth on/off ---------------------------------------------------
    def _set_powered(self, powered):
        """Follow the system Bluetooth switch rather than forcing the adapter on."""
        if powered == self.powered:
            return
        self.powered = powered
        if powered:
            log.info("Bluetooth turned on")
            self._register_adv()
            self._reconnect()
        else:
            log.info("Bluetooth turned off; waiting")
            self._stop_away_check()
            self.stop_pairing()
            for dev_path in list(self.sessions):
                self.drop_session(dev_path)
        self.emit_state()

    def _readvertise(self, discoverable):
        if not self.adv or not self.powered:
            return
        self.adv.discoverable = discoverable
        try:
            dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path),
                           "org.bluez.LEAdvertisingManager1").UnregisterAdvertisement(Advertisement.PATH)
        except dbus.DBusException:
            pass
        self._register_adv()

    def _register_adv(self):
        dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path), "org.bluez.LEAdvertisingManager1") \
            .RegisterAdvertisement(Advertisement.PATH, {},
                                   reply_handler=lambda: log.debug("Advertising as %r (discoverable=%s)",
                                                                   self.adv.name, self.adv.discoverable),
                                   error_handler=lambda e: log.warning("Advertising failed: %s", e))

    # -- reconnecting to known iPhones -----------------------------------
    def _reconnect(self):
        if not self.powered:
            return True
        for path, ifaces in self.om.GetManagedObjects().items():
            dev = ifaces.get(DEVICE_IFACE)
            if not dev or not path.startswith(self.adapter_path + "/"):
                continue
            uuids = [str(u).lower() for u in dev.get("UUIDs", [])]
            if dev.get("Paired") and not dev.get("Connected") and (
                    ANCS_SERVICE in uuids or path in self.known):
                log.debug("Trying to reconnect %s", path)
                dbus.Interface(self.bus.get_object(BLUEZ, path), DEVICE_IFACE).Connect(
                    reply_handler=lambda: None, error_handler=lambda e: None, timeout=20)
        return True

    # -- lifecycle --------------------------------------------------------
    def run(self):
        self.bus.add_signal_receiver(self._on_ifaces_added, "InterfacesAdded", OM_IFACE, BLUEZ)
        self.bus.add_signal_receiver(self._on_ifaces_removed, "InterfacesRemoved", OM_IFACE, BLUEZ)
        self.bus.add_signal_receiver(self._on_props_changed, "PropertiesChanged", PROPS_IFACE,
                                     BLUEZ, path_keyword="path")

        name = self.args.name or str(self.adapter_props.Get(ADAPTER_IFACE, "Alias"))
        self.adv = Advertisement(self.bus, name)
        if self.powered:
            self._register_adv()
        else:
            log.info("Bluetooth is off; waiting for it to be turned on")

        for path, ifaces in self.om.GetManagedObjects().items():
            self._on_ifaces_added(path, ifaces)
        self._reconnect()
        GLib.timeout_add_seconds(RECONNECT_INTERVAL_S, self._reconnect)

        if self.args.command == "pair":
            self.start_pairing()
            print(f"""
Ready to pair. On your iPhone:
  1. Settings > Bluetooth, tap "{self.adv.name}" (under Other Devices)
  2. Confirm the pairing code matches the one printed here, tap Pair
  3. Tap Allow when asked to share notifications
""", flush=True)
        log.info("Running; waiting for iPhone (adapter %s)", self.adapter_path)

        try:
            from gi.repository import GLibUnix
            signal_add = GLibUnix.signal_add
        except ImportError:
            signal_add = GLib.unix_signal_add
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal_add(GLib.PRIORITY_DEFAULT, sig, self.loop.quit)
        try:
            self.loop.run()
        finally:
            self._cleanup()

    def _cleanup(self):
        self.stop_pairing()
        for key in list(self.ringing):
            self.stop_ringing(key)
        if self.history_save_id:
            GLib.source_remove(self.history_save_id)
            self._save_history()
        try:
            dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path),
                           "org.bluez.LEAdvertisingManager1").UnregisterAdvertisement(Advertisement.PATH)
        except dbus.DBusException:
            pass


def ask_running_daemon_to_pair():
    """If the service is already running, open its pairing window instead."""
    try:
        obj = dbus.SessionBus().get_object(SVC_NAME, SVC_PATH, introspect=False)
        dbus.Interface(obj, SVC_NAME).StartPairing()
    except dbus.DBusException:
        return False
    print(f"""Pairing started in the running iphone-notify service (open for {PAIR_TIMEOUT_S // 60} min).
On your iPhone: Settings > Bluetooth, tap this computer under Other Devices,
tap Pair when the codes match, then Allow notifications.
The pairing code also appears as a desktop notification.""")
    return True


def ask_running_daemon_for_media(command):
    """`iphone-notify media` and the playback commands talk to the running service."""
    try:
        daemon = dbus.Interface(
            dbus.SessionBus().get_object(SVC_NAME, SVC_PATH, introspect=False), SVC_NAME)
        if command != "media":
            daemon.MediaCommand(command)
            return
        media = daemon.GetMedia()
        battery = int(daemon.GetBattery())
    except dbus.DBusException as e:
        if e.get_dbus_name() == SVC_NAME + ".Error.Failed":
            sys.exit(e.get_dbus_message())
        sys.exit("iphone-notify isn't running (systemctl --user start iphone-notify).")
    if not media.get("available"):
        sys.exit("No iPhone connected for media control.")
    state = {0: "Paused", 1: "Playing", 2: "Rewinding", 3: "Fast-forwarding"}.get(
        int(media["state"]), "Unknown")
    track = " - ".join(str(media[k]) for k in ("title", "artist", "album") if media[k])
    print(f"{state}: {track or 'nothing'}" + (f"  [{media['player']}]" if media["player"] else ""))
    if media["volume"] >= 0:
        print(f"Volume: {round(media['volume'] * 100)}%")
    if battery >= 0:
        print(f"iPhone battery: {battery}%")


def print_history(query):
    """Reads the saved history directly, so it works without the service."""
    q = (query or "").casefold()
    shown = 0
    for app, title, body, ts, _app_id, muted in load_json(HISTORY_FILE, []):
        text = " — ".join(x for x in (title, body.replace("\n", " ")) if x)
        if q and q not in f"{app}\n{title}\n{body}".casefold():
            continue
        when = time.strftime("%b %d %H:%M", time.localtime(ts))
        print(f"{when}  {app}{' (muted)' if muted else ''}: {text}")
        shown += 1
    if not shown:
        print(f"No notifications matching {query!r}." if q else "No notifications yet.")


def main():
    parser = argparse.ArgumentParser(
        description="Mirror iPhone notifications to the desktop and control its music "
                    "(ANCS and AMS over BLE).")
    parser.add_argument("command", nargs="?", default="run",
                        choices=["run", "pair", "media", "history", *MEDIA_COMMANDS],
                        metavar="command",
                        help="'run' (default) the daemon, 'pair' an iPhone, 'history [TEXT]' for "
                             "past notifications, 'media' to show what is playing, or a playback "
                             "command: " + ", ".join(MEDIA_COMMANDS))
    parser.add_argument("query", nargs="?", help="with 'history': only show notifications containing this")
    parser.add_argument("--name", help="name shown on the iPhone (max 8 chars; default: adapter alias)")
    parser.add_argument("--adapter", help="Bluetooth adapter, e.g. hci0")
    parser.add_argument("--show-existing", action="store_true",
                        help="also show notifications already on the phone when it connects")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)

    if args.command == "history":
        print_history(args.query)
        return
    if args.query:
        parser.error("only 'history' takes a second argument")
    if args.command == "media" or args.command in MEDIA_COMMANDS:
        ask_running_daemon_for_media(args.command)
        return
    if args.command == "pair" and ask_running_daemon_to_pair():
        return
    try:
        app = App(args, service_bus_name=True)
    except dbus.exceptions.NameExistsException:
        sys.exit("iphone-notify is already running (systemctl --user status iphone-notify).")
    app.run()


if __name__ == "__main__":
    main()
