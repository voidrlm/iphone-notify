import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Pango from 'gi://Pango';
import St from 'gi://St';

import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Slider} from 'resource:///org/gnome/shell/ui/slider.js';

// GTypes can't be re-registered, so give each load unique names; this lets
// the extension be reloaded in a running session without logging out.
const TYPE_SUFFIX = Date.now();

const RECENT_SHOWN = 5;
const STATE_PLAYING = 1;
// After the user moves the volume slider, ignore the phone's reports for a
// moment: they trail behind while it steps towards the chosen level.
const VOLUME_HOLD_MS = 2500;
const VOLUME_SEND_DELAY_MS = 150;

export const PHONE_ICON = new Gio.ThemedIcon({
    names: ['phone-apple-iphone-symbolic', 'phone-symbolic'],
});

function fmtTime(ts) {
    const dt = GLib.DateTime.new_from_unix_local(Number(ts));
    const now = GLib.DateTime.new_now_local();
    return dt.format(dt.get_day_of_year() === now.get_day_of_year() ? '%H:%M' : '%b %e');
}

function fmtDuration(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = String(s % 60).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
}

/** Fills a menu section with the most recent notifications. */
export function fillRecent(section, items) {
    section.removeAll();
    if (!items.length) {
        section.addMenuItem(new PopupMenu.PopupMenuItem('No notifications yet', {reactive: false}));
        return;
    }
    for (const [app, title, body, ts] of items.slice(0, RECENT_SHOWN)) {
        const item = new PopupMenu.PopupBaseMenuItem({reactive: false});
        const box = new St.BoxLayout({orientation: Clutter.Orientation.VERTICAL, x_expand: true,
            style_class: 'iphone-notify-recent'});
        const head = new St.Label({text: `${app} · ${fmtTime(ts)}`,
            style_class: 'iphone-notify-recent-app'});
        const text = new St.Label({text: [title, body].filter(Boolean).join(' — ') || app,
            style_class: 'iphone-notify-recent-text'});
        text.clutterText.ellipsize = Pango.EllipsizeMode.END;
        box.add_child(head);
        box.add_child(text);
        item.add_child(box);
        section.addMenuItem(item);
    }
}

/** The now-playing card: track, progress, transport buttons and volume. */
const MediaItem = GObject.registerClass({
    GTypeName: `IPhoneNotifyMediaItem${TYPE_SUFFIX}`,
}, class MediaItem extends PopupMenu.PopupBaseMenuItem {
    _init(actions) {
        super._init({reactive: false, can_focus: false, style_class: 'iphone-media-item'});
        this._actions = actions;
        this._media = {};
        this._volumeHoldUntil = 0;
        this._volumeSendId = 0;

        const box = new St.BoxLayout({orientation: Clutter.Orientation.VERTICAL, x_expand: true,
            style_class: 'iphone-media'});
        this.add_child(box);

        this._title = new St.Label({style_class: 'iphone-media-title'});
        this._title.clutterText.ellipsize = Pango.EllipsizeMode.END;
        this._artist = new St.Label({style_class: 'iphone-media-artist'});
        this._artist.clutterText.ellipsize = Pango.EllipsizeMode.END;
        this._source = new St.Label({style_class: 'iphone-media-source'});
        this._source.clutterText.ellipsize = Pango.EllipsizeMode.END;
        box.add_child(this._title);
        box.add_child(this._artist);
        box.add_child(this._source);

        // Progress. AMS can't seek, so this is a display, not a slider.
        this._progressRow = new St.BoxLayout({style_class: 'iphone-media-progress-row'});
        this._elapsed = new St.Label({style_class: 'iphone-media-time',
            y_align: Clutter.ActorAlign.CENTER});
        this._track = new St.Widget({style_class: 'iphone-media-track', x_expand: true,
            y_align: Clutter.ActorAlign.CENTER, layout_manager: new Clutter.FixedLayout()});
        this._fill = new St.Widget({style_class: 'iphone-media-fill'});
        this._track.add_child(this._fill);
        this._track.connect('notify::width', () => this.updateProgress());
        this._duration = new St.Label({style_class: 'iphone-media-time',
            y_align: Clutter.ActorAlign.CENTER});
        this._progressRow.add_child(this._elapsed);
        this._progressRow.add_child(this._track);
        this._progressRow.add_child(this._duration);
        box.add_child(this._progressRow);

        // Transport buttons
        const controls = new St.BoxLayout({style_class: 'iphone-media-controls',
            x_align: Clutter.ActorAlign.CENTER});
        box.add_child(controls);
        this._buttons = {};
        const addButton = (key, iconName, label, command, extraClass = '') => {
            const button = new St.Button({
                style_class: `icon-button iphone-media-button ${extraClass}`,
                child: new St.Icon({icon_name: iconName}),
                can_focus: true,
                accessible_name: label,
                y_align: Clutter.ActorAlign.CENTER,
            });
            button.connect('clicked', () =>
                this._actions.command(typeof command === 'function' ? command() : command));
            controls.add_child(button);
            this._buttons[key] = button;
        };
        addButton('shuffle', 'media-playlist-shuffle-symbolic', 'Shuffle', 'shuffle');
        addButton('previous', 'media-skip-backward-symbolic', 'Previous', 'previous');
        addButton('skip-backward', 'media-seek-backward-symbolic', 'Skip back', 'skip-backward');
        addButton('play', 'media-playback-start-symbolic', 'Play', () => this._playCommand(),
            'iphone-media-play');
        addButton('skip-forward', 'media-seek-forward-symbolic', 'Skip ahead', 'skip-forward');
        addButton('next', 'media-skip-forward-symbolic', 'Next', 'next');
        addButton('repeat', 'media-playlist-repeat-symbolic', 'Repeat', 'repeat');

        // Volume
        this._volumeRow = new St.BoxLayout({style_class: 'iphone-media-volume'});
        this._volumeIcon = new St.Icon({icon_name: 'audio-volume-medium-symbolic',
            style_class: 'popup-menu-icon', y_align: Clutter.ActorAlign.CENTER});
        this._slider = new Slider(0);
        this._slider.accessible_name = 'iPhone volume';
        this._slider.x_expand = true;
        this._sliderId = this._slider.connect('notify::value', () => this._volumeMoved());
        this._volumeRow.add_child(this._volumeIcon);
        this._volumeRow.add_child(this._slider);
        box.add_child(this._volumeRow);

        this.connect('destroy', () => {
            if (this._volumeSendId)
                GLib.source_remove(this._volumeSendId);
            this._volumeSendId = 0;
        });

        this.setMedia({});
    }

    get playing() {
        return this._media.state === STATE_PLAYING;
    }

    _can(command) {
        // An empty list means it hasn't arrived from the phone, not that nothing
        // works; let the phone ignore what it doesn't support.
        const commands = this._media.commands ?? [];
        return commands.length === 0 || commands.includes(command);
    }

    _playCommand() {
        // Prefer the explicit command so a stale state can't flip it the wrong way.
        const wanted = this.playing ? 'pause' : 'play';
        return this._can(wanted) ? wanted : 'toggle';
    }

    setMedia(media) {
        this._media = media;
        const {title = '', artist = '', album = '', player = ''} = media;
        const queueIndex = media['queue-index'] ?? -1;
        const queueCount = media['queue-count'] ?? 0;

        this._title.text = title || 'Nothing playing';
        this._artist.text = [artist, album].filter(Boolean).join(' — ');
        this._artist.visible = this._artist.text !== '';
        const position = queueCount > 1 && queueIndex >= 0 ? `${queueIndex + 1} of ${queueCount}` : '';
        this._source.text = [player, position].filter(Boolean).join(' · ');
        this._source.visible = this._source.text !== '';

        const play = this._buttons.play;
        play.child.icon_name = this.playing
            ? 'media-playback-pause-symbolic' : 'media-playback-start-symbolic';
        play.accessible_name = this.playing ? 'Pause' : 'Play';
        this._setEnabled(play, this._can('play') || this._can('pause') || this._can('toggle'));
        for (const key of ['shuffle', 'previous', 'next', 'repeat'])
            this._setEnabled(this._buttons[key], this._can(key));
        // Only podcast-style players skip by a few seconds; hide rather than grey out.
        for (const key of ['skip-backward', 'skip-forward'])
            this._buttons[key].visible = (this._media.commands ?? []).includes(key);

        this._setChecked(this._buttons.shuffle, (media.shuffle ?? 0) !== 0);
        this._setChecked(this._buttons.repeat, (media.repeat ?? 0) !== 0);
        this._buttons.repeat.child.icon_name = media.repeat === 1
            ? 'media-playlist-repeat-song-symbolic' : 'media-playlist-repeat-symbolic';

        const volume = media.volume ?? -1;
        this._volumeRow.visible = volume >= 0;
        if (volume >= 0 && GLib.get_monotonic_time() / 1000 > this._volumeHoldUntil)
            this._showVolume(volume);

        this.updateProgress();
    }

    _setEnabled(button, enabled) {
        button.reactive = enabled;
        button.can_focus = enabled;
        button.opacity = enabled ? 255 : 90;
    }

    _setChecked(button, checked) {
        if (checked)
            button.add_style_pseudo_class('checked');
        else
            button.remove_style_pseudo_class('checked');
    }

    _showVolume(volume) {
        this._slider.block_signal_handler(this._sliderId);
        this._slider.value = volume;
        this._slider.unblock_signal_handler(this._sliderId);
        this._syncVolumeIcon(volume);
    }

    _syncVolumeIcon(volume) {
        let level = 'muted';
        if (volume > 0.66)
            level = 'high';
        else if (volume > 0.33)
            level = 'medium';
        else if (volume > 0)
            level = 'low';
        this._volumeIcon.icon_name = `audio-volume-${level}-symbolic`;
    }

    _volumeMoved() {
        this._volumeHoldUntil = GLib.get_monotonic_time() / 1000 + VOLUME_HOLD_MS;
        this._syncVolumeIcon(this._slider.value);
        if (this._volumeSendId)
            return;
        this._volumeSendId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, VOLUME_SEND_DELAY_MS, () => {
            this._volumeSendId = 0;
            this._actions.setVolume(this._slider.value);
            return GLib.SOURCE_REMOVE;
        });
    }

    /** Position right now: the phone only reports it when playback changes. */
    updateProgress() {
        const {duration = 0, elapsed = 0, updated = 0, rate = 0} = this._media;
        this._progressRow.visible = duration > 0;
        if (duration <= 0)
            return;
        let position = elapsed;
        if (this.playing && updated > 0)
            position += (GLib.get_real_time() / 1e6 - updated) * (rate || 1);
        position = Math.min(Math.max(position, 0), duration);
        this._elapsed.text = fmtDuration(position);
        this._duration.text = fmtDuration(duration);
        this._fill.width = Math.round(this._track.width * position / duration);
    }
});

/** Top-bar phone icon with a menu to control the iPhone's music. */
export const IPhoneButton = GObject.registerClass({
    GTypeName: `IPhoneNotifyButton${TYPE_SUFFIX}`,
}, class IPhoneButton extends PanelMenu.Button {
    _init(actions) {
        super._init(0.5, 'iPhone');
        this._tickId = 0;

        this.add_child(new St.Icon({gicon: PHONE_ICON, style_class: 'system-status-icon'}));
        this.menu.box.add_style_class_name('iphone-notify-menu');

        // Header: phone name and battery
        const header = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        header.add_child(new St.Icon({gicon: PHONE_ICON, style_class: 'popup-menu-icon'}));
        this._name = new St.Label({text: 'iPhone', x_expand: true,
            y_align: Clutter.ActorAlign.CENTER, style_class: 'iphone-notify-device'});
        this._name.clutterText.ellipsize = Pango.EllipsizeMode.END;
        this._batteryIcon = new St.Icon({style_class: 'popup-menu-icon'});
        this._battery = new St.Label({y_align: Clutter.ActorAlign.CENTER,
            style_class: 'iphone-notify-battery'});
        header.add_child(this._name);
        header.add_child(this._batteryIcon);
        header.add_child(this._battery);
        this.menu.addMenuItem(header);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._media = new MediaItem(actions);
        this.menu.addMenuItem(this._media);
        this._unavailable = new PopupMenu.PopupMenuItem(
            'Music controls will appear once the iPhone shares media.', {reactive: false});
        this._unavailable.label.clutterText.lineWrap = true;
        this._unavailable.label.add_style_class_name('iphone-notify-hint');
        this.menu.addMenuItem(this._unavailable);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem('Recent notifications'));
        this._recent = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._recent);

        this.menu.connect('open-state-changed', (_menu, open) => this._setTicking(open));
        this.connect('destroy', () => this._setTicking(false));

        this.setDevice('');
        this.setBattery(-1);
        this.setMedia({});
        this.setRecent([]);
    }

    setDevice(name) {
        this._name.text = name || 'iPhone';
    }

    setBattery(percentage) {
        const known = percentage >= 0;
        this._battery.visible = known;
        this._batteryIcon.visible = known;
        if (!known)
            return;
        this._battery.text = `${percentage}%`;
        const level = Math.min(100, Math.floor(percentage / 10) * 10);
        this._batteryIcon.gicon = new Gio.ThemedIcon({
            names: [`battery-level-${level}-symbolic`, 'battery-symbolic'],
        });
    }

    setMedia(media) {
        const available = Boolean(media.available);
        this._media.visible = available;
        this._unavailable.visible = !available;
        this._media.setMedia(available ? media : {});
        this._setTicking(this.menu.isOpen);
    }

    setRecent(items) {
        fillRecent(this._recent, items);
    }

    // Advance the progress bar once a second, only while it can be seen.
    _setTicking(wanted) {
        const tick = wanted && this._media.visible && this._media.playing;
        if (tick === (this._tickId !== 0))
            return;
        if (tick) {
            this._media.updateProgress();
            this._tickId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 1, () => {
                this._media.updateProgress();
                return GLib.SOURCE_CONTINUE;
            });
        } else {
            GLib.source_remove(this._tickId);
            this._tickId = 0;
        }
    }
});
