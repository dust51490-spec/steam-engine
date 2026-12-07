"""Setting up this PC (python3 -m steamengine setup), looking at what the agent sees (status) and
taking it away again (remove).

The setup asks for the MQTT broker and its login, tries the login with the broker before it saves
it, and creates the systemd user service "steam-engine-agent" that starts the agent with the
desktop. No Home Assistant token is stored on the PC.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import context, discovery, idle, mqtt, plugins, report, steam
from .config import (
    Credentials,
    Names,
    computer_name,
    config_dir,
    credentials_file,
    load_credentials,
    load_settings,
    plugins_file,
    save_credentials,
    save_settings,
    settings_file,
    state_dir,
)
from .util import Log, read_tail, read_text

SERVICE = "steam-engine-agent.service"


def unit_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / SERVICE


def systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, check=False)


def unit_text(target: str) -> str:
    package_parent = Path(__file__).resolve().parent.parent
    return f"""[Unit]
Description=Steam Engine agent (Steam and this PC for Home Assistant)
Documentation=https://github.com/dust51490-spec/steam-engine
After={target}
{"PartOf=graphical-session.target" if target == "graphical-session.target" else ""}

[Service]
Type=simple
# From the folder of the agent, not from the home folder: Python looks for modules in the folder it
# is started in first, and a file there with the name of one would be taken for it. The jobs the
# agent starts run in the same folder.
WorkingDirectory={package_parent}
ExecStart={sys.executable} -m steamengine agent
Environment=PYTHONPATH={package_parent}
Environment=PYTHONUNBUFFERED=1
# Started again after a crash, not after a clean stop and not while the settings are unusable (78)
Restart=on-failure
RestartSec=20
RestartPreventExitStatus=78
# Only the agent itself is stopped with the service: a running install job goes on, and so does a
# Steam client the agent started
KillMode=process

[Install]
WantedBy={target}
"""


def ask(prompt: str, default: str = "") -> str:
    text = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    return text or default


def try_login(host: str, port: int, creds: Credentials, names: Names) -> tuple[str, bytes | None]:
    """Tries the login with the broker: ('', the agent info another setup left there) when it
    works, else why not."""
    try:
        info = mqtt.read_retained(host, port, creds, f"{computer_name().lower()}-steam-setup", names.agent_info, timeout=3)
        return "", info
    except mqtt.MqttError as err:
        return str(err), None


def setup(args: argparse.Namespace) -> int:
    print("Steam Engine: setting up this PC\n")
    settings = load_settings()
    if settings.unreadable:
        print(f"{settings_file()} cannot be read ({settings.problem}). Fix or delete it, then run the setup again.")
        return 1
    first = not settings_file().exists()

    root = steam.find_steam_root(settings)
    if not os.path.isdir(os.path.join(root, "steamapps")):
        print(f"No Steam found (looked in {root} and the usual places).")
        print("Install Steam and start it once, or name its folder in settings.ini ([steam] root = ...), then run the setup again.")
        return 1
    print(f"Steam folder: {root}")
    print(f"Steam client: {' '.join(steam.steam_command(settings, root))}\n")

    host = args.mqtt_host or (ask("Address of the MQTT broker (Home Assistant)", settings.mqtt_host) if first else settings.mqtt_host)
    port = args.mqtt_port or settings.mqtt_port
    pc_name = settings.pc_name
    if args.pc_name is not None:
        pc_name = args.pc_name.strip()
    elif first:
        pc_name = ask("Name of this PC (only for a second PC on the same Home Assistant, else leave empty)")
    try:
        names = Names(pc_name)
    except ValueError as err:
        print(err)
        return 1

    creds = load_credentials()
    ask_login = args.mqtt_login or not creds.usable
    while True:
        if ask_login:
            print("\nMQTT login (use an MQTT user just for Steam Engine: port 1883 sends it unencrypted over the network).")
            username = ask("MQTT user name", creds.username)
            password = getpass.getpass("MQTT password: ")
            creds = Credentials(username, password)
            if not creds.usable:
                print("User name and password must not be empty.")
                continue
        problem, info = try_login(host, port, creds, names)
        if not problem:
            break
        print(f"\nThe broker did not take that: {problem}")
        if "refused" in problem:
            ask_login = True
        else:
            host = ask("Address of the MQTT broker", host)
            port_text = ask("Port", str(port))
            port = int(port_text) if port_text.isdigit() else port
    print(f"\nMQTT login works ({host}:{port}).")

    # Another computer set up as the same PC would share its topics and take over its jobs
    if info:
        try:
            other = str(json.loads(info.decode("utf-8")).get("computer") or "")
        except (ValueError, AttributeError, UnicodeDecodeError):
            other = ""
        if other and other.lower() != computer_name().lower():
            print(f"\nNote: the computer '{other}' is set up as {'the PC ' + repr(names.pc_name) if names.pc_id else 'the PC without a name'} already.")
            print("Two computers must not share one name. Give this one a name (--pc-name), unless it replaces the other.")
            if ask("Go on anyway? (y/n)", "n").lower() not in ("y", "yes"):
                return 1

    save_settings({"mqtt": {"host": host, "port": str(port)}, "pc": {"name": names.pc_name}})
    # Also a login that lies there in plain text: written again, encrypted where this system can
    if ask_login or not credentials_file().exists() or not creds.encrypted:
        encrypted = save_credentials(creds.username, creds.password)
    else:
        encrypted = True
    print(f"Settings: {settings_file()}")
    if encrypted:
        print(f"MQTT login: {credentials_file()} (password encrypted for your user on this PC)")
    else:
        print(f"MQTT login: {credentials_file()} (readable by you only; in plain text, this system cannot encrypt it for a user)")

    if args.no_service:
        print("\nNo service created (--no-service). Start the agent with: steam-engine agent")
        return 0
    if not shutil.which("systemctl"):
        print("\nsystemctl not found: no service created. Start the agent with your desktop: steam-engine agent")
        return 0
    # With the desktop where that is a systemd target (GNOME, KDE, Hyprland with uwsm, ...), else
    # with the login
    target = "graphical-session.target" if systemctl("is-active", "graphical-session.target").stdout.strip() == "active" else "default.target"
    unit = unit_file()
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(unit_text(target), encoding="utf-8")
    systemctl("daemon-reload")
    done = systemctl("enable", SERVICE)
    if done.returncode != 0:
        print(f"\nThe service could not be enabled: {(done.stderr or done.stdout).strip()}")
        return 1
    done = systemctl("restart", SERVICE)
    if done.returncode != 0:
        print(f"\nThe service could not be started: {(done.stderr or done.stdout).strip()}")
        return 1
    print(f"\nService {SERVICE} created (starts with {target}).")

    # Does the agent run and reach Home Assistant?
    print("Waiting for the agent ...", end="", flush=True)
    online = False
    for _ in range(15):
        time.sleep(2)
        print(".", end="", flush=True)
        try:
            status = mqtt.read_retained(host, port, creds, f"{computer_name().lower()}-steam-setup", names.agent_status, timeout=2)
        except mqtt.MqttError:
            status = None
        if status == b"online":
            online = True
            break
    print()
    if online:
        print("The agent runs and reaches the MQTT broker.\n")
        print("Left to do in Home Assistant: Settings > Devices & services > Add integration > Steam Engine")
        print("(the PC shows up there as found once the MQTT integration has seen it).")
        return 0
    print("The agent does not report yet. Its log says:")
    for line in (read_tail(state_dir() / "agent.log", 2000) or "").splitlines()[-8:]:
        print("  " + line)
    print(f"\nLook at: systemctl --user status {SERVICE}   and   {state_dir() / 'agent.log'}")
    return 1


def status() -> int:
    """What the agent would report, without sending anything."""
    try:
        ctx = context.Context.load()
    except (ValueError, OSError) as err:
        print(f"Not usable: {err}")
        return 1
    print(f"PC:            {ctx.names.device_name} (topics {ctx.names.base}/..., computer {computer_name()})")
    print(f"MQTT broker:   {ctx.settings.mqtt_host}:{ctx.settings.mqtt_port} ({'login stored' if ctx.creds.usable else 'NO LOGIN: ' + ctx.creds.problem})")
    print(f"Steam folder:  {ctx.steam_root}")
    print(f"Steam client:  {' '.join(ctx.client.command)} ({'running' if ctx.client.running() else 'not running'})")
    if shutil.which("systemctl"):
        print(f"Service:       {systemctl('is-active', SERVICE).stdout.strip() or 'unknown'}")
    try:
        libs = steam.read_libraries(ctx.steam_root, ctx.drives)
    except OSError as err:
        print(f"Libraries:     {err}")
        return 1
    default = steam.default_library(ctx.steam_root, libs)
    print("Libraries:")
    for lib in libs:
        marks = []
        if default.library is lib:
            marks.append("default" if default.from_star else "default (main folder)")
        if not lib.drive_ready:
            marks.append("drive not there")
        elif not lib.ready:
            marks.append("folder gone")
        where = f"on the drive mounted at {lib.mount.mountpoint}" if lib.mount else ""
        print(f"  {lib.path}  {where}{'  [' + ', '.join(marks) + ']' if marks else ''}")
    log = Log(state_dir() / "status.log")
    try:
        games, _depots, _updated, unavailable = report.collect_games(ctx, log)
        print(f"Games:         {len(games)} installed" + (f", {len(unavailable)} on drives that are not there" if unavailable else ""))
        for g in games:
            print(f"  {g['appid']:>8}  {g['size_mb'] / 1024:6.1f} GB  {g['name']}  ({steam.drive_name(ctx.drives, libs, g['drive'], default.library.path if default.library else '') if g['drive'] else 'drive unknown'})")
    except OSError as err:
        print(f"Games:         {err}")
    apps = steam.running_apps()
    print(f"Game running:  {', '.join(apps) if apps else 'none'}")
    source = idle.make_source(ctx.settings.idle_backend, lambda _text: None)
    last = source.last_input()
    print(f"Last input:    from {source.name}" + (f", {time.time() - last:.0f} s ago" if last is not None else " (unknown: no automatic shutdown)"))
    source.close()
    found = plugins.load(plugins_file(), ctx.names, lambda text: print("  " + text))
    print(f"Plugins:       commands [{', '.join(found.commands)}], busy [{', '.join(found.busy)}]")
    return 0


# remove: nothing was taken away, a job still works or a move is not finished (uninstall.sh keeps
# the installed copy then)
EXIT_BUSY = 2


def remove() -> int:
    """Stops the agent and clears what it left at the broker (an empty retained message removes an
    entity in Home Assistant), then deletes the stored MQTT login. The settings stay; the files
    are named at the end. Not while a Steam job runs or a move waits to be finished or taken back
    (as Uninstall-SteamEngine.ps1): the job would send its states after they were cleared, and
    nothing would be left to deal with the move's journal."""
    try:
        ctx: context.Context | None = context.Context.load()
    except (ValueError, OSError):
        ctx = None  # said below, where the entities cannot be cleared
    lock = ctx.job_lock() if ctx else None
    if ctx and lock:
        from . import move

        if not lock.acquire(0):
            print("A Steam job (install, uninstall or move) still runs. Nothing was removed: try again when it has ended.")
            return EXIT_BUSY
        waiting = move.journals(ctx.state)
        if waiting:
            lock.release()
            print(
                "A move of a game was cut off and is not dealt with yet "
                f"({', '.join(p.name for p in waiting)}). Nothing was removed.\n"
                "Finish it first with: steam-engine move --recover (with the game's drive plugged in), then try again."
            )
            return EXIT_BUSY
    try:
        return _remove(ctx)
    finally:
        if lock:
            lock.release()


def _remove(ctx: context.Context | None) -> int:
    if shutil.which("systemctl") and unit_file().exists():
        systemctl("disable", "--now", SERVICE)
        try:
            unit_file().unlink()
        except OSError:
            pass
        systemctl("daemon-reload")
        print(f"Service {SERVICE} stopped and removed.")
    if ctx is None:
        try:
            ctx = context.Context.load()
        except (ValueError, OSError) as err:
            print(f"The entities in Home Assistant were not cleared: {err}")
            return 1
    # The sensor "Streaming" too (clearing one that was never announced does no harm), and the
    # plugin entities: those in the plugin file and those the agent announced (also of plugins
    # taken out of the file since)
    topics = [topic for topic, _config in discovery.entities(ctx.names)] + [discovery.stream_topic(ctx.names)]
    topics += plugins.load(plugins_file(), ctx.names, lambda _text: None).declared
    topics += [line for line in (read_text(ctx.file("announced_plugins.txt")) or "").splitlines() if line.startswith("homeassistant/")]
    topics += ctx.names.retained_topics()
    topics = list(dict.fromkeys(topics))
    if not ctx.creds.usable:
        print(f"The entities in Home Assistant were not cleared: MQTT login not usable ({ctx.creds.problem}).")
        return 1
    try:
        mqtt.publish_many(ctx.settings.mqtt_host, ctx.settings.mqtt_port, ctx.creds, ctx.client_id("setup"), [(t, "", True) for t in topics])
        print(f"Entities and states cleared at the broker ({len(topics)} topics).")
    except mqtt.MqttError as err:
        print(f"The entities in Home Assistant were not cleared: {err}")
        return 1
    # The login is of no use without the PC side and should not lie around (kept above, where the
    # entities could not be cleared, for another try)
    try:
        credentials_file().unlink()
        print("Stored MQTT login deleted.")
    except FileNotFoundError:
        pass
    except OSError as err:
        print(f"The stored MQTT login could not be deleted: {err}")
    print(f"\nLeft on this PC (delete them if you do not set it up again):\n  {config_dir()}\n  {state_dir()}")
    return 0
