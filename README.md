# Timetrack

Self-hosted, cross-device app-time tracking with per-app daily limits. The first
version includes a Docker-hosted API and dashboard, an Android client, and a
Linux client for X11, KDE Plasma, Sway, and Hyprland sessions.

## Run the central server

Create an admin token and a separate device-pairing token, then start the
service:

```sh
export TIMETRACK_ADMIN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export TIMETRACK_PAIRING_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up --build -d
```

Open `http://localhost:8000` and enter the admin token. Keep both tokens
private. The admin token is used by the dashboard; the pairing token is used
once when registering each device. Device tokens are then stored locally by
their clients.

Data is stored in the `timetrack-data` Docker volume. Back it up before
upgrading or moving the server.

## Linux client (X11 and Wayland)

The client detects the active compositor. On X11 it uses `xprop`; `xprintidle`
or, as a fallback, `xssstate` reads the X server's idle counter. Both mouse
movement/clicks and keyboard activity reset that counter; Timetrack stores
only the idle duration and does not record input events or key contents. On
Wayland, it reads the compositor's active-window API:

- KDE Plasma: install `kdotool` (the client calls `getactivewindow`,
  `getwindowclassname`, and `getwindowpid`).
- Sway: install/use `swaymsg` (normally included with Sway).
- Hyprland: install/use `hyprctl` (normally included with Hyprland).

On Debian with KDE Plasma 6, install the build dependencies and `kdotool`
from crates.io (it is not in Debian's stable package list):

```sh
sudo apt update
sudo apt install cargo build-essential pkg-config libdbus-1-dev
cargo install kdotool --locked
fish_add_path ~/.cargo/bin
command -v kdotool
```

For Bash instead of Fish, add Cargo's bin directory to the current shell with
`export PATH="$HOME/.cargo/bin:$PATH"`. `kdotool` 0.3 and newer support Plasma 6;
Plasma 5 needs the older 0.2.3 release.

Install Python 3 and the matching compositor utility, then run:

```sh
python3 clients/linux/timetrack_client.py \
  --server http://192.168.2.22:8001 \
  --pairing-token "$TIMETRACK_PAIRING_TOKEN" \
  --name "KDE Desktop"
```

Run it from your logged-in desktop session as your normal user (not with
`sudo`), so the client can access Wayland/X11 and save its device token in your
own home directory. Keep the terminal open while tracking. After the first
successful pairing, start it with the same command but omit
`--pairing-token`; it reuses `~/.config/timetrack/device-token`. If you already
paired this desktop under another user account, use that account or pair it
again to create a device for the current desktop user.

On first registration, the device token is saved with owner-only permissions
at `~/.config/timetrack/device-token`; keep it private. App identifiers are
the lower-case first `WM_CLASS` value on X11, the app ID on Sway/Hyprland, or
the window class reported by `kdotool` on KDE. Sway and Hyprland close the
active window when its limit is reached; X11 and KDE use best-effort process
termination, which may close other windows belonging to that process and
cannot prevent the app from being restarted. AFK timing uses the configured
`--afk-minutes` threshold. Install `xprintidle` (recommended) or `xssstate` on
X11; both report time since mouse or keyboard activity. GNOME Wayland uses
Mutter's idle-time service and KDE Wayland uses the desktop screensaver
idle-time service when `gdbus` is installed; both reset on mouse or keyboard
activity and honor the configured threshold. Other Wayland desktops fall back
to the session manager's `IdleHint`, which may use
the compositor's own threshold. The client logs a warning if it cannot find
an idle-time source.

When an app limit or focus schedule is reached, the Linux client also shows a
full-screen blocking overlay. It uses Tk from the system Python; on
Debian-based systems, install it with `sudo apt install python3-tk`. The
overlay is best-effort and can be dismissed; the client continues closing the
blocked app window/process when the desktop permits it.

## Android client

Open `clients/android` in Android Studio and install the app on the device.
Enter the server URL, a device name, and the pairing token. Grant Usage Access
and enable the Timetrack Accessibility service when prompted. Keep battery
optimization from stopping the tracking service if reliable background
tracking is needed.

The Android client uses package names as app identifiers. It tracks active
screen usage while the display is on; screen-off intervals are AFK. On Android
10 and newer, the client also uses app user-interaction events, and the
Accessibility service captures touch, gesture, click, and scroll activity for
a five-minute idle threshold. When a limit is reached, the enabled
Accessibility service displays a blocking overlay over the app, with an action
to return to the home screen. Android may restrict background services
depending on vendor and battery settings.

## Trackers and device assignment

Create an app or website tracker in the dashboard with an application
identifier or website hostname and a daily limit in minutes. Use **Edit** on
any existing tracker to change its name, app/domain, daily limit, reminder, or
device assignments without losing its category. Website trackers
include subdomains (for example, `example.com` also tracks
`video.example.com`). Select one or more registered devices to assign it to.
Usage is accumulated for the current UTC day across assigned devices; AFK
intervals do not count toward limits. A tracker with no assigned devices is
inactive.

The dashboard has separate Dashboard, Devices & logs, Blockers, and Settings
pages. Device details include recent sessions and daily active/AFK statistics
for 7 or 30 days. Linux reports the active window title and a discovered PNG
application icon; Android reports the app label and icon; browser tracking
reports the active tab title and favicon. Older records without metadata fall
back to the application ID or website hostname.

Create blocker categories from existing app and website limits to toggle those
limits together. A disabled category pauses enforcement on every assigned
device; the members' individual daily usage and limits remain separate.

Remove a device from the dashboard's Devices section to revoke its device
token. This permanently deletes that device's usage history and removes its
tracker and focus-schedule assignments. If you remove a desktop that is still
running, stop its client; register it again with the pairing token before
starting it again.

### Browser extension for website tracking

The browser extension records the active HTTP/HTTPS tab while the browser
window is focused. It pairs as its own device, so website trackers must be
assigned to that browser device in the dashboard. It checks limits and updates
the blocking overlay once per minute; browser background scheduling can delay
checks. Internal browser pages (such as settings and
extension stores) cannot be tracked or blocked. Only hostnames are recorded;
URL paths, query strings, and page contents are not collected.

For Chromium, load `clients/browser` as an unpacked extension from
`chrome://extensions` → Developer mode → Load unpacked. For Firefox 128+, first
run `python3 clients/browser/package_firefox.py`, then open `about:debugging` →
This Firefox → Load Temporary Add-on and select
`clients/browser/firefox-build/manifest.json`. Firefox uses a separate MV3
background-script manifest because it does not support extension service
workers. Open the extension's options, enter the server URL, a device name, and
the pairing token. Then assign website trackers to the new Browser device in
the dashboard. The extension requires permission to read tab URLs and inject a
blocking overlay on websites. Its device token is stored in browser extension
storage; do not share the browser profile. Pairing requests are sent by the
extension background script. If Firefox reports that it is upgrading the
local `http://` address to HTTPS, add that LAN server address as an exception
in Firefox's HTTPS-Only Mode settings, then retry pairing.

The dashboard also provides a 1-, 7-, and 30-day daily trend chart for active
screen time and AFK time, an app breakdown, and CSV export. A tracker can send
one reminder per day after its configured
usage threshold. Focus schedules block selected apps on selected devices
during recurring weekday/time windows, interpreted in each device's local
time zone. Schedule times may cross midnight.

Linux reminders use the desktop notification service (`notify-send`); install
`libnotify-bin` on Debian-based desktops. Android reminders use system
notifications. Scheduled blocking requires the Linux client or the Android
Accessibility blocker to be running/enabled.

The server API is intentionally small and documented by its OpenAPI page at
`/docs`. This initial version is designed for a trusted private network; put it
behind HTTPS before exposing it beyond that network.

Run backend tests from `server/` with `pip install -r requirements-dev.txt`
followed by `pytest`.

Widgets and a separate mobile sleep-mode UI are not included yet; schedules
can be used to configure overnight app blocks.
