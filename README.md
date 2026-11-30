# iphone-notify

Mirror iPhone notifications to the GNOME desktop on Linux over Bluetooth and
control the iPhone's music from the top bar. Nothing needs to be installed on
the iPhone.

It uses Apple's [Notification Center Service (ANCS)][ancs] and [Media Service
(AMS)][ams] over Bluetooth Low Energy — the same mechanisms smartwatches use.
The computer advertises itself as an accessory, the iPhone pairs with it, and:

- **Notifications** — each notification on the phone becomes a desktop
  notification. Clearing it on the phone clears it on the desktop, and its
  buttons work the other way: **Clear** removes it from the phone, and an
  incoming call can be answered or declined.
- **Music** — a phone icon in the top bar opens a menu with what is playing
  (in any app: Music, Spotify, YouTube, podcasts…), a progress bar,
  play/pause, previous/next, shuffle, repeat and a volume slider.
- **Battery** — the iPhone's battery level is shown in the same menu.

## Parts

- **`iphone_notify.py`** — daemon (systemd user service). Talks to BlueZ over
  D-Bus, handles pairing, subscribes to ANCS and AMS, posts desktop
  notifications, and exposes `io.github.arjun.iPhoneNotify` on the session bus.
- **`extension/`** — GNOME Shell extension (GNOME 50/51). While the phone is
  connected, a top-bar icon with the music controls, battery level and recent
  notifications; plus a Quick Settings tile to turn the service on/off and pair
  an iPhone. Bluetooth work stays in the daemon so a Bluetooth hiccup can't
  freeze the shell.

## Requirements

- Linux with BlueZ 5.x and a Bluetooth LE adapter
- `python3-dbus` and `python3-gobject` (installed by `install.sh` on Fedora)
- GNOME Shell 50 or 51 for the extension (the daemon works without it)

## Install

```sh
./install.sh
```

Then log out and back in so GNOME Shell loads the extension.

## Pair your iPhone

1. Open pairing: Quick Settings › iPhone › **Pair new iPhone…**, or run
   `iphone-notify pair`. The window stays open for 3 minutes.
2. On the iPhone: Settings › Bluetooth, tap this computer under Other Devices.
3. Tap **Pair** when the codes match (the code is also shown on the desktop).
4. Tap **Allow** when iOS asks whether to share notifications.

**Already paired the iPhone over classic Bluetooth (e.g. via GNOME Settings)?**
iOS only shares notifications with accessories paired over LE, and in that case
won't show a *Share System Notifications* switch. Forget the computer on the
iPhone, remove the iPhone on the computer (`bluetoothctl remove <address>`),
then pair again as above. Pairing mode advertises over LE only so the phone
can't pick classic Bluetooth again.

## Usage

Click the phone icon in the top bar for the music controls. The same controls
work from a terminal, which makes them easy to bind to keyboard shortcuts:

```sh
iphone-notify media          # what is playing, volume, battery
iphone-notify toggle         # also: play, pause, next, previous,
iphone-notify volume-up      #   volume-down, shuffle, repeat,
                             #   skip-forward, skip-backward, like, dislike
```

Which commands work depends on the app that is playing; the menu greys out or
hides the ones the current app doesn't accept.

Daemon:

```sh
journalctl --user -u iphone-notify -f     # daemon logs
iphone-notify -v                          # run in the foreground, verbose
iphone-notify --show-existing             # also show notifications already on the phone
systemctl --user disable --now iphone-notify   # turn off (the tile does this too)
```

## Limitations

- Bluetooth range (~10 m).
- Replying to messages isn't possible; ANCS only offers each notification's
  own two actions (usually just *Clear*).
- AMS has no seek and no absolute volume: the progress bar is display-only, and
  the volume slider works by sending volume up/down steps until the phone
  reports the chosen level.
- Album art isn't available over AMS.
- Notifications already on the phone when it connects are skipped unless
  `--show-existing` is given.

[ams]: https://developer.apple.com/library/archive/documentation/CoreBluetooth/Reference/AppleMediaService_Reference/Introduction/Introduction.html
[ancs]: https://developer.apple.com/library/archive/documentation/CoreBluetooth/Reference/AppleNotificationCenterServiceSpecification/Introduction/Introduction.html
