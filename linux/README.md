# Steam Engine on a Linux PC

The PC side of Steam Engine for Linux: the same job the PowerShell scripts in [`windows/`](../windows) do on
Windows, speaking the same MQTT messages ([PROTOCOL.md](../PROTOCOL.md)). The Home Assistant
integration does not know which of the two it talks to.

> **Status: experimental.** Written and tried on two setups, both with Steam from the
> distribution: Arch Linux with Hyprland (the agent, the library report, the setup), and Bazzite
> with KDE Plasma on Wayland and Steam in Big Picture mode, where everything in the table below
> was run through Home Assistant with real games (state, install, update, uninstall, moving a game
> to a USB disk and back, start, close games, shut down, wake). **Not tried:** Steam as a Flatpak
> or a Snap (the agent looks for them, nothing more), and Steam's Gaming Mode session (gamescope,
> as on a Steam Deck). Expect rough edges, and please report them.

```
Home Assistant                                Linux PC
  Steam Engine integration  <---- MQTT ---->    Steam agent (systemd user service)
  (logic, settings, pushes)                     install / uninstall / move job (Steam client)
                                                library report (every 30 minutes)
```

## What works

| | |
|---|---|
| Steam and PC state (Steam running, downloading, game running, free space, drives) | yes |
| Last input and network rate | yes, see [Last input](#last-input) |
| Library, depots and update history | yes |
| Install and update games (`install`), also several in one job | yes |
| Uninstall a game (`uninstall`) | yes |
| Start a game (`launch`) | yes |
| Shut down, restart, lock, close games | yes |
| Plugins (commands and "busy" sensors) | yes, [`plugins.example.ini`](plugins.example.ini) |
| A second PC on the same Home Assistant (PC name) | yes |
| Streaming with Sunshine (clients connected, the host's ID) | yes, see [Streaming](#streaming) |
| Move a game to another drive (`move`), with its workshop content and Proton folder | yes |
| First install or move to a drive without a Steam library (a new library `SteamLibrary` there) | yes, see [Drives](#drives) |
| Automatic sign-in and the lock right after it, game start without the lock | **not yet**, see [Starting with the PC](#starting-with-the-pc) |

## Requirements

- Home Assistant with the Steam Engine integration and MQTT, as in the [main README](../README.md).
- Steam for Linux from the distribution's package, in the desktop (also in Big Picture mode),
  started once and signed in with the account remembered: the Steam client installs the games. The
  Flatpak and the Snap are looked for too but were never tried.
- Python 3.10 or newer and systemd (any current desktop distribution).
- `paho-mqtt` for Python. The setup uses the distribution's package when it is installed
  (`python-paho-mqtt` on Arch, `python3-paho-mqtt` on Debian, Ubuntu and Fedora), else it puts a
  private copy next to the agent (needs `python3-venv` and internet once).

## Installation

Download `SteamEngine-Linux-<version>.zip` from the
[releases](https://github.com/dust51490-spec/steam-engine/releases) (the same version as the
integration), unpack it and run in the unpacked folder, as the user who plays on this PC (not as
root):

```sh
bash install.sh
```

Instead of the zip you can use the `linux` folder of a clone of this repository: it holds the same
files.

It copies the agent to `~/.local/share/steam-engine`, asks for the MQTT broker address and login,
tries the login with the broker before it saves it, and creates the systemd user service
`steam-engine-agent`, which starts with your desktop. At the end it says whether the agent runs and
reaches the broker, and what is left to do in Home Assistant. Run it again to update.

```sh
bash install.sh --mqtt-login            # enter a new MQTT login
bash install.sh --mqtt-host 192.168.1.10
bash install.sh --pc-name "Kids PC"     # a second PC on the same Home Assistant
bash uninstall.sh                       # take it away again (clears the PC's entities in HA and the
                                        # stored MQTT login; not while a job or a move is unfinished)
```

The MQTT login is stored in `~/.config/steam-engine/mqtt_credentials`, readable by your user only
(mode 600). With systemd 256 or newer the password in it is encrypted for your user on this PC
(`systemd-creds`, with the PC's key and its TPM chip where there is one), like DPAPI on Windows:
that keeps it from other accounts and from copies of the file (a backup, another PC), not from
programs running as you. On an older systemd it is in plain text; the setup says which. After a
reinstall of the system or a move to another PC the login is entered again (`--mqtt-login`). MQTT
on port 1883 sends the login unencrypted over the network: use an MQTT user just for Steam Engine.

To see what the agent sees, without sending anything:

```sh
~/.local/share/steam-engine/steam-engine status     # or just "steam-engine status" with ~/.local/bin in PATH
```

## Drives

Linux has no drive letters, so a drive is named by the place it is mounted at (`/mnt/games`): in
`steam-engine status`, in the agent's logs, and in Home Assistant (the card, the pushes, the
overflow drive, the field `drive` of the actions `install` and `move`; an integration older than
1.1.1 does not know mount points and shows a letter instead, see below).

The protocol between the PC and Home Assistant names a drive by a letter. The agent therefore gives
every file system it reports (with a Steam library on it, or one a new library can go to) a letter
as its ID (the first one found is `C:`, the
next `D:`, and so on). It is only used inside the messages; you never need it.

- An ID belongs to the file system (its UUID), not to where it is mounted: a USB disk stays the
  same drive for Home Assistant when it comes back at another place.
- The sub-volumes of one Btrfs file system (`/` and `/home`) are one drive: they share their space.
- The IDs are kept in `~/.config/steam-engine/drives.json`. Home Assistant stores them too (the
  overflow drive), so do not delete that file without need. If the file is damaged, the agent
  gives no drive an ID and reports no drives (its log says so) instead of starting a new list, in
  which an ID Home Assistant knows could name another drive: repair the file, or delete it to
  start anew and then choose the overflow drive again.
- A library whose disk is not mounted counts as "not there", like an unplugged drive on Windows:
  its games keep their last known state and are not reported as removed.

A disk without a Steam library is offered too, when it has a Linux file system (ext4, Btrfs, XFS,
F2FS), is mounted where you may write (e.g. under `/run/media/<you>` or `/mnt`, not `noexec`) and
has at least 10 GB free. A first install or a move to it adds the library `SteamLibrary` there,
the way Steam's own storage settings do; if Steam does not take it, `libraryfolders.vdf` is put
back from its backup. The disk must be mounted before the agent can see it: a USB disk your desktop
mounts only when you open it is not there after a boot until then.

Moving a game copies it while Steam runs, closes Steam for the switch and deletes the old folder
only once Steam shows the game installed in the new place. The Proton folder of a Windows game
(`compatdata/<appid>`, where saves outside the Steam Cloud live) moves with it.

## Last input

Home Assistant never shuts down a PC that had keyboard or mouse input a moment ago, so the agent
must know when the last input was. Linux has no single place to ask:

| Desktop | Source |
|---|---|
| Hyprland, Sway and other wlroots compositors, KDE Plasma 6, COSMIC, niri | `wayland`: the protocol ext-idle-notify-v1, asked directly, nothing to install |
| GNOME | `gnome`: Mutter's idle monitor over D-Bus (`gdbus`) |
| An X11 session | `x11`: the X screen saver extension (`libXss`) |
| Anything else | `none`: unknown |

`idle_backend = auto` (the default) takes the first that works. **With `none`, Home Assistant does
not shut the PC down by itself** (it cannot tell an idle PC from one in use): the safe side. The
agent's log says which source it uses, `steam-engine status` too.

On a compositor that only has version 1 of ext-idle-notify, a playing video (an "idle inhibitor")
counts as input as well; from version 2 on only real input does.

## The screen

A Steam client started while the display is powered off (the screen of an idle PC sleeps, the TV of
a living-room PC is off) starts up but **does not sign in** until the screen comes back, and a
client that is not signed in installs nothing. So the agent's jobs switch the screen on before they
start the client and keep doing so until it has signed in: with `kscreen-doctor` on KDE Plasma,
`hyprctl` on Hyprland, `swaymsg` on Sway, Mutter on GNOME and `xset` on X11. The agent's log says at
its start which command it uses. The desktop's own idle timer switches the screen off again.

`wake_display` in `settings.ini` takes a command of your own, or `off`. A TV that switches itself on
when its HDMI input wakes up (HDMI-CEC) will do so for a job; a display that is always there (an
HDMI dummy plug, as often used for game streaming) avoids that, and then `wake_display = off` fits.

## Big Picture mode

A Steam client that starts in Big Picture mode (usual on a living-room PC) takes the command the
update job sends it, `steam://validate/<appid>`, and does nothing with it. The job notices within
30 seconds and asks for the update the way a first install does instead: it closes the client,
marks the game as "update required" in its manifest and starts the client again, which then
updates the game at once. So an update restarts Steam there, and waits while a game runs.

## Streaming

When Sunshine runs on the PC (or is set up as a systemd user service), the agent finds it by
itself and tells Home Assistant how many clients are connected to it: the entity *Streaming*
appears, and with it what the [main README](../README.md) describes for streaming (the PC stays on
while a stream is connected, a stream to a TV can be started from Home Assistant). Nothing is to be
set up for it.

The agent reads the number from the host's log (`~/.config/sunshine/sunshine.log`, the Flatpak's
`~/.var/app/dev.lizardbyte.app.Sunshine/config/sunshine/sunshine.log`, or the `log_path` of
`sunshine.conf`) and the host's ID from `sunshine_state.json` next to it. Only the number, the kind
of host and that ID leave the PC: no line of the log, no address, no client name. The host's log
level must be `info` or lower (the default). The agent's log says at its start which host it found.

## Starting with the PC

The agent starts with your desktop session. For Home Assistant to wake the PC and have games
updated while nobody is there, the PC must sign in by itself after it boots: set up automatic login
in your display manager (GDM, SDDM, greetd, ...) and let Steam sign in by itself. If you want the
screen locked right after that, start your lock screen from the session's autostart.

What the Windows side does on top is not done here yet: setting up the automatic sign-in, locking
right after it, and leaving the lock out once for a game started from Home Assistant
(`steam/launch_pending`). A game or a stream started from Home Assistant on a locked PC runs behind the lock.

## Differences from Windows

- **Games running**: Steam starts every game through its launcher `reaper`; a game counts as running
  while such a launcher is there. *Close games* asks the processes below it to end (`SIGTERM`) and
  stops those still running after 10 seconds by force.
- **Proton and the Steam Linux Runtime** have app manifests but are no games: they are left out of
  the library (Steam updates them by itself).
- **Sizes**: for the space check a game with Linux depots counts with those, a Windows game (run
  with Proton) with its Windows depots. Home Assistant's own estimate, shown before an install,
  always uses the Windows depots.
- **Uninstall** leaves `steamapps/compatdata/<appid>` (the Wine prefix of a Windows game) alone: it
  can hold saves that are not in the Steam Cloud. `delete_proton_prefix = yes` in `settings.ini`
  makes an uninstall delete it too.
- **Shut down / restart** use `systemctl poweroff` / `reboot`, 10 seconds after a note on the
  screen; **lock** uses `loginctl lock-session`, or `lock_command` from the settings when your
  desktop does not listen to that.
- **Plugins** are an INI file, `~/.config/steam-engine/plugins.ini`, and start any program; an
  argument from Home Assistant comes as the program's last argument.

## Files

| | |
|---|---|
| `~/.local/share/steam-engine/` | the agent (`steamengine/`), and `venv/` when paho-mqtt came from pip |
| `~/.config/steam-engine/settings.ini` | broker address, PC name, optional settings ([`settings.example.ini`](settings.example.ini)) |
| `~/.config/steam-engine/mqtt_credentials` | the MQTT login |
| `~/.config/steam-engine/drives.json` | the drive IDs |
| `~/.config/steam-engine/plugins.ini` | your plugins (optional) |
| `~/.local/state/steam-engine/` | logs (`agent.log`, `report.log`, `install.log`, `uninstall.log`, `move.log`), the library cache, the update history, and while a move is not through its journal (`move_pending_<appid>_<time>.json`) or an end state that could not be sent (`move_final.json`, `install_final.json`) |
| `~/.config/systemd/user/steam-engine-agent.service` | the service |

```sh
systemctl --user status steam-engine-agent
systemctl --user restart steam-engine-agent      # after editing settings.ini or plugins.ini
tail -f ~/.local/state/steam-engine/agent.log
```

## Development

```sh
pip install paho-mqtt pytest
cd linux && pytest
```

The tests need no Steam and no broker: they build a Steam folder in a temporary place and play the
Steam client by writing what it would write (its log, its manifests, the bytes it wrote).
