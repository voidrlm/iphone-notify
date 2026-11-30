<div align="center">

<img src="icon.svg" width="112" alt="iPhone Notify icon">

# iPhone Notify

**Your iPhone's notifications, music and battery on the GNOME desktop.**

Works over Bluetooth with what's already on the iPhone: no app to install on the phone, no cable and
no account. It uses the same Apple services that smartwatches use.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![GNOME 50 · 51](https://img.shields.io/badge/GNOME%20Shell-50%20%C2%B7%2051-4a86cf)
![Bluetooth LE](https://img.shields.io/badge/Bluetooth-LE-lightgrey)
[![Latest release](https://img.shields.io/github/v/release/voidrlm/iphone-notify)](https://github.com/voidrlm/iphone-notify/releases)

[Install](#install) · [Pair your iPhone](#pair-your-iphone) · [What it does](#what-it-does) · [Terminal](#from-a-terminal) · [Troubleshooting](#troubleshooting)

<img src="screenshots/menu.png" alt="The top-bar menu: phone name and battery, the song playing with playback and volume controls, Mirror iPhone screen, recent notifications and settings" width="352">

</div>

## Install

Paste this into a terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/voidrlm/iphone-notify/main/install.sh | bash
```

Then log out and back in so GNOME Shell loads the top-bar menu. The installer adds the few system
packages it needs (dbus-python, PyGObject, BlueZ and libcanberra for the call ringtone), asks for your
password once, installs everything for your user only, and updates it when you run it again.

**Runs on:** Linux with GNOME Shell 50 or 51, BlueZ 5 and a Bluetooth LE adapter. The notifications
work on other desktops too; only the top-bar menu needs GNOME.

<details>
<summary>Other ways to install</summary>

From a clone:

```sh
git clone https://github.com/voidrlm/iphone-notify && cd iphone-notify && ./install.sh
```

`--no-deps` skips the system packages. Remove it with `./install.sh --uninstall` (your settings and
notification history are kept).

</details>

## Pair your iPhone

1. Open pairing: Quick Settings › **iPhone** › **Pair new iPhone…**, or run `iphone-notify pair`.
   The window stays open for 3 minutes.
2. On the iPhone: **Settings › Bluetooth**, tap this computer under *Other Devices*.
3. Tap **Pair** when the codes match (the code also appears on the desktop).
4. Tap **Allow** when iOS asks whether to share notifications.

After that the iPhone reconnects by itself whenever it's in range, and a phone icon appears in the top
bar.

## What it does

**Notifications.** Every notification on the phone shows up on the desktop, and clearing it on the
phone clears it here. Each one keeps the phone's own buttons (*Clear*, or *Answer* and *Decline* for a
call). Clicking a notification from WhatsApp, Gmail, Slack, Teams, Telegram, Messenger, Instagram,
Discord, Outlook, LinkedIn, X, Google Calendar, YouTube, Reddit or GitHub opens that app's website.

**Calls.** An incoming call stays on screen until you answer or decline it, and rings on the computer.

**Music.** Click the phone icon for whatever is playing in any app (Music, Spotify, YouTube,
podcasts…), a progress bar, play/pause, previous/next, shuffle, repeat and a volume slider.

**Battery.** The phone's battery level sits next to its icon in the top bar and turns orange at 20%.
You get an alert at 20% and again at 10%.

**Muting.** Settings › *Muted apps* stops chosen apps from popping up on the desktop. They still go into
the history.

**Do Not Disturb.** While GNOME's Do Not Disturb is on, notifications collect quietly in the message
list. When you turn it off, one summary tells you how many came in and from which apps.

**History.** The last 200 notifications are kept across restarts. The menu shows the latest ones, with
more under *N more*, and `iphone-notify history` searches all of them.

**Lock when you walk away** (off by default). If the iPhone can't be reached for about a minute, the
screen locks. A notification tells you when it's back. Brief Bluetooth drops don't count: it keeps
trying to reconnect before deciding the phone is gone.

**Screen mirroring.** If [Phone Mirror](https://github.com/voidrlm/phone-mirror) is installed, *Mirror
iPhone screen* in the menu opens it.

## From a terminal

The playback commands are handy for keyboard shortcuts (Settings › Keyboard › Custom Shortcuts):

```sh
iphone-notify media              # what is playing, the volume and the phone's battery
iphone-notify toggle             # also: play, pause, next, previous, volume-up, volume-down,
                                 #       shuffle, repeat, skip-forward, skip-backward, like, dislike
iphone-notify history            # past notifications, newest first
iphone-notify history dinner     # only the ones containing "dinner"
iphone-notify pair               # open pairing
```

Which playback commands work depends on the app that is playing; the menu greys out or hides the ones
it doesn't accept.

## Settings

The switches in the menu (low battery alerts, ringing for calls, locking when the phone leaves, muted
apps) are stored in `~/.config/iphone-notify/settings.json`. That file also takes your own
click-to-open links, by iPhone app name or bundle id:

```json
{
  "links": {
    "Messages": "https://messages.google.com/web",
    "com.example.app": "https://example.com/inbox"
  }
}
```

Restart the service after editing the file: `systemctl --user restart iphone-notify`.

## Troubleshooting

**Paired, but no notifications.** On the iPhone: Settings › Bluetooth › ⓘ next to this computer › turn
on **Share System Notifications**. The menu says *Allow on iPhone* while this is off.

**There's no Share System Notifications switch.** The iPhone was paired over classic Bluetooth (for
example from GNOME Settings), and iOS only shares notifications with accessories paired over Bluetooth
LE. Forget the computer on the iPhone, remove the iPhone on the computer
(`bluetoothctl remove <address>`), then pair again from the menu. Pairing from the menu only uses LE, so
the phone can't pick classic Bluetooth again.

**Something else.** Watch the logs while it happens: `journalctl --user -u iphone-notify -f`. For more
detail, stop the service and run `iphone-notify -v` in a terminal.

## Limitations

These come from what the iPhone offers over Bluetooth:

- No replying to or sending messages. Each notification only has the phone's own one or two actions.
- No seeking within a song; the progress bar is for display. The volume slider moves in the phone's
  own volume steps.
- No album art.
- Notifications already on the phone when it connects are skipped (`iphone-notify --show-existing`
  shows them).
- Range is Bluetooth range, roughly 10 m.

## How it works

`iphone_notify.py` is a small Python service (systemd user unit) that talks to BlueZ over D-Bus. It
advertises the computer as a Bluetooth LE accessory and subscribes to the iPhone's
[Apple Notification Center Service][ancs] for notifications and [Apple Media Service][ams] for
playback. The GNOME Shell extension in `extension/` only draws the menu and the Quick Settings tile,
talking to the service over the session bus (`io.github.arjun.iPhoneNotify`), so a Bluetooth problem
can never freeze the shell.

## License

[MIT](LICENSE)

[ams]: https://developer.apple.com/library/archive/documentation/CoreBluetooth/Reference/AppleMediaService_Reference/Introduction/Introduction.html
[ancs]: https://developer.apple.com/library/archive/documentation/CoreBluetooth/Reference/AppleNotificationCenterServiceSpecification/Introduction/Introduction.html
