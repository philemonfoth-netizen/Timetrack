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

The client detects the active compositor. On X11 it uses `xprop` and
`xprintidle`. On Wayland, it reads the compositor's active-window API:

- KDE Plasma: install `kdotool` (the client calls `getactivewindow`,
  `getwindowclassname`, and `getwindowpid`).
- Sway: install/use `swaymsg` (normally included with Sway).
- Hyprland: install/use `hyprctl` (normally included with Hyprland).

Install Python 3 and the matching compositor utility, then run:

```sh
python3 clients/linux/timetrack_client.py \
  --server http://localhost:8000 \
  --pairing-token "$TIMETRACK_PAIRING_TOKEN" \
  --name "My Linux PC"
```

On first registration, the device token is saved with owner-only permissions
at `~/.config/timetrack/device-token`; keep it private. App identifiers are
the lower-case first `WM_CLASS` value on X11, the app ID on Sway/Hyprland, or
the window class reported by `kdotool` on KDE. Sway and Hyprland close the
active window when its limit is reached; X11 and KDE use best-effort process
termination, which may close other windows belonging to that process and
cannot prevent the app from being restarted. AFK timing uses `xprintidle` on
X11; on Wayland it falls back to the session manager's `IdleHint` when
available, which may use the compositor's own idle threshold rather than
`--afk-minutes`. Wayland compositors do not share a standard active-window or
idle-time protocol, so support depends on the compositor utility above.

## Android client

Open `clients/android` in Android Studio and install the app on the device.
Enter the server URL, a device name, and the pairing token. Grant Usage Access
and enable the Timetrack Accessibility service when prompted. Keep battery
optimization from stopping the tracking service if reliable background
tracking is needed.

The Android client uses package names as app identifiers. It tracks active
screen usage while the display is on; screen-off intervals and five minutes
without observed accessibility interaction are reported as AFK when the
Accessibility service is enabled. Accessibility-based blocking returns to the
home screen when a blocked app is opened. Android may restrict background
services depending on vendor and battery settings.

## Trackers and device assignment

Create a tracker in the dashboard with an application identifier and a daily
limit in minutes. Select one or more registered devices to assign it to. Usage
is accumulated for the current UTC day across assigned devices; AFK intervals
do not count toward limits. A tracker with no assigned devices is inactive.

The server API is intentionally small and documented by its OpenAPI page at
`/docs`. This initial version is designed for a trusted private network; put it
behind HTTPS before exposing it beyond that network.

Run backend tests from `server/` with `pip install -r requirements-dev.txt`
followed by `pytest`.
