"""Settings, names, Valve's text files and the drive letters."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

from steamengine import config, discovery, drives, vdf
from steamengine.config import Names
from steamengine.drives import DriveMap, Mount

REPO = Path(__file__).resolve().parents[2]


def test_pc_id() -> None:
    assert config.pc_id_of("") == ""
    assert config.pc_id_of("Kinder-PC") == "kinderpc"
    assert config.pc_id_of("Büro Mäx") == "bueromaex"
    assert config.pc_id_of("A" * 30) == "a" * 16
    with pytest.raises(ValueError):
        config.pc_id_of("---")


def test_names() -> None:
    plain = Names("")
    assert plain.agent_state == "steam/agent/state"
    assert plain.unique_id("library") == "steam_pc_library"
    assert plain.device_name == "Steam PC"
    named = Names("Kinder-PC")
    assert named.job == "steam/pc/kinderpc/job"
    assert named.unique_id("library") == "steam_pc_kinderpc_library"
    assert named.device_id == "steam_pc_kinderpc"


def test_settings_roundtrip(tmp_path: Path) -> None:
    file = tmp_path / "settings.ini"
    assert config.load_settings(file).mqtt_host == "homeassistant.local"
    config.save_settings({"mqtt": {"host": "10.0.0.5", "port": "1884"}, "pc": {"name": "Den"}}, file)
    config.save_settings({"mqtt": {"host": "10.0.0.6"}}, file)
    s = config.load_settings(file)
    assert (s.mqtt_host, s.mqtt_port, s.pc_name, s.problem) == ("10.0.0.6", 1884, "Den", "")
    file.write_text("[mqtt]\nport = nope\n[agent]\nidle_backend = psychic\n")
    s = config.load_settings(file)
    assert s.mqtt_port == 1883 and s.idle_backend == "auto" and "port" in s.problem
    file.write_text("no section header\n")
    s = config.load_settings(file)
    assert s.unreadable
    with pytest.raises(ValueError):
        config.names_of(s)


def test_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A system that cannot encrypt for a user: plain text, readable by this user only
    monkeypatch.setattr(config, "_systemd_creds", lambda action, text: None)
    file = tmp_path / "mqtt_credentials"
    assert "missing" in config.load_credentials(file).problem
    assert config.save_credentials("steam", "p=ss word ", file) is False
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    c = config.load_credentials(file)
    assert (c.username, c.password, c.problem, c.usable) == ("steam", "p=ss word ", "", True)
    os.chmod(file, 0o644)
    assert "other users" in config.load_credentials(file).problem


def test_credentials_encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Where systemd can encrypt for a user, the password is not in the file in plain text."""
    key = {"ok": True}

    def creds(action: str, text: str) -> str | None:
        if not key["ok"]:
            return None
        if action == "encrypt":
            return "ENC:" + text.encode().hex() + "\n"
        return bytes.fromhex(text[4:]).decode() if text.startswith("ENC:") else None

    monkeypatch.setattr(config, "_systemd_creds", creds)
    file = tmp_path / "mqtt_credentials"
    assert config.save_credentials("steam", "s3cret word", file) is True
    text = file.read_text()
    assert "s3cret" not in text and "password_encrypted=ENC:" in text and "\npassword=" not in text
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    c = config.load_credentials(file)
    assert (c.username, c.password, c.encrypted, c.problem) == ("steam", "s3cret word", True, "")
    # The file on another PC (or after this PC lost its key): no login, and it says why
    key["ok"] = False
    c = config.load_credentials(file)
    assert not c.usable and "cannot be decrypted" in c.problem
    # What cannot be read back is never written: plain text then
    monkeypatch.setattr(config, "_systemd_creds", lambda action, text: "garbage" if action == "encrypt" else "something else")
    assert config.save_credentials("steam", "pw", file) is False
    assert config.load_credentials(file).password == "pw"


def test_vdf_values_and_parse() -> None:
    text = '"AppState"\n{\n\t"appid"\t\t"440"\n\t"name"\t\t"Team \\"F\\" 2"\n\t"UserConfig"\n\t{\n\t\t"language"\t\t"english"\n\t}\n}\n'
    assert vdf.value_of(text, "appid") == "440"
    assert vdf.number_of(text, "appid") == 440
    assert vdf.value_of(text, "missing") is None
    # As windows/tests/Vdf.Tests.ps1: escaped quotes resolved, keys without case, a size over 4 GB, the
    # first of two equal keys, and a value the text is cut off in is missing (not 0)
    assert vdf.value_of(text, "name") == 'Team "F" 2' and vdf.value_of(text, "NAME") == 'Team "F" 2'
    assert vdf.number_of('"SizeOnDisk"\t\t"12345678901"', "SizeOnDisk") == 12345678901
    assert vdf.value_of('"k" "1" "K" "2"', "k") == "1"
    assert vdf.number_of(text, "name") is None
    flags = '"AppState"\n{\n\t"StateFlags"\t\t"4"\n\t"installdir"\t\t"Sample Game"\n}\n'
    assert vdf.number_of(flags[: flags.index('"StateFlags"') + 15], "StateFlags") is None
    assert vdf.number_of(flags[: flags.index('"installdir"') + 20], "StateFlags") == 4
    assert vdf.value_of(flags[: flags.index('"installdir"') + 20], "installdir") is None
    assert vdf.parse(text)["AppState"]["UserConfig"]["language"] == "english"
    assert vdf.is_complete(text, "AppState")
    assert not vdf.is_complete(text[:-3], "AppState")


def test_library_blocks() -> None:
    text = '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"/home/u/Steam"\n\t\t"contentid"\t\t"7"\n\t\t"apps"\n\t\t{\n\t\t\t"440"\t\t"1"\n\t\t\t"570"\t\t"2"\n\t\t}\n\t}\n\t"1"\n\t{\n\t\t"path"\t\t"/mnt/a b/Lib"\n\t}\n}\n'
    blocks = vdf.library_blocks(text)
    assert blocks is not None
    assert [(b["index"], b["path"], b["apps"]) for b in blocks] == [(0, "/home/u/Steam", ["440", "570"]), (1, "/mnt/a b/Lib", [])]
    # A file Steam is just writing: cut off, or with something after its end
    assert vdf.library_blocks(text[:-4]) is None
    assert vdf.library_blocks(text + "x") is None
    assert vdf.library_blocks("") is None


def test_plain_folder_name() -> None:
    assert vdf.plain_folder_name("Half-Life 2")
    for bad in ("", "  ", "..", "a/b", "a\\b", "C:x", 'a"b', "a*b"):
        assert not vdf.plain_folder_name(bad)


def test_mounts(tmp_path: Path) -> None:
    info = tmp_path / "mountinfo"
    info.write_text(
        "29 1 0:25 /@ / rw,relatime shared:1 - btrfs /dev/mapper/root rw,ssd\n"
        "30 29 0:26 /@home /home rw shared:2 - btrfs /dev/mapper/root rw\n"
        "40 29 8:17 / /mnt/My\\040Games rw shared:9 - ext4 /dev/sdb1 rw\n"
        "broken line\n"
    )
    mounts = drives.read_mounts(str(info))
    assert [m.mountpoint for m in mounts] == ["/", "/home", "/mnt/My Games"]
    assert drives.mount_of("/home/u/.local/share/Steam", mounts).mountpoint == "/home"
    assert drives.mount_of("/mnt/My Games/SteamLibrary", mounts).source == "/dev/sdb1"
    assert drives.mount_of("/homework", mounts).mountpoint == "/"


def test_normalize_letter() -> None:
    assert [drives.normalize_letter(v) for v in ("e", "E:", "f:", "", "EE", None, "1")] == ["E:", "E:", "F:", "", "", "", ""]


def test_drive_letters_follow_the_file_system(tmp_path: Path) -> None:
    home = tmp_path / "home" / "Steam"
    usb = tmp_path / "media" / "usb"
    lib = usb / "SteamLibrary"
    (home / "steamapps").mkdir(parents=True)
    (lib / "steamapps").mkdir(parents=True)
    mounts = [Mount("/", "btrfs", "/dev/root"), Mount(str(tmp_path / "home"), "btrfs", "/dev/root"), Mount(str(usb), "ext4", "/dev/usb")]
    file = tmp_path / "drives.json"
    dm = DriveMap(file, mounts=lambda: list(mounts), key=lambda m: m.source)
    # Two sub-volumes of one file system are one drive
    assert dm.library(str(home)).letter == "C:"
    assert dm.letter_of_path("/etc") == "C:"
    here = dm.library(str(lib))
    assert (here.letter, here.drive_ready, here.ready) == ("D:", True, True)
    # The letters are kept in the file
    assert DriveMap(file, mounts=lambda: list(mounts), key=lambda m: m.source).library(str(lib)).letter == "D:"
    # A person names a drive by the place it is mounted at, never by the letter (its ID)
    assert dm.name_of_letter("D:") == str(usb)
    # The root file system is mounted at two places: named by the one its Steam library lies at
    assert dm.name_of_letter("C:") == str(tmp_path / "home")
    assert dm.name_of_letter("d") == str(usb)
    assert dm.name_of_letter("Q:") == "a drive that is not there"
    assert dm.letter_of_target(str(usb)) == "D:"
    assert dm.letter_of_target(str(usb) + "/") == "D:"
    assert dm.letter_of_target(str(lib)) == ""  # a folder on the drive is not the drive
    assert dm.letter_of_target("/nowhere") == ""
    # A hand start that names something no library can go to spends no ID on it
    mounts.append(Mount("/proc", "proc", "proc"))
    dm.refresh()
    assert dm.letter_of_target("/proc") == ""
    assert "proc" not in file.read_text()
    mounts.pop()
    dm.refresh()
    assert [dm.letter_of_target(v) for v in ("d", "D:", "", "dd", None)] == ["D:", "D:", "", "", ""]
    # The disk is unplugged: its folder is gone and the root file system lies under the path
    mounts.pop()
    (lib / "steamapps").rmdir()
    dm.refresh()
    gone = dm.library(str(lib))
    assert (gone.letter, gone.drive_ready, gone.ready) == ("D:", False, False)
    assert dm.mount_of_key(dm.key_of_letter("d")) is None
    # A library folder deleted on a drive that is there
    (home / "steamapps").rmdir()
    deleted = dm.library(str(home))
    assert (deleted.letter, deleted.drive_ready, deleted.ready) == ("C:", True, False)


def test_space_test_file(tmp_path: Path) -> None:
    file = tmp_path / "space_test_free_gb.txt"
    assert drives.space_test_gb(file, "C:") is None
    file.write_text("F:=20\nd = 7\nnonsense\n50\n")
    assert drives.space_test_gb(file, "F:") == 20
    assert drives.space_test_gb(file, "D:") == 7
    assert drives.space_test_gb(file, "C:") == 50
    assert drives.free_bytes(file, str(tmp_path), "F:") == 20 * 1024**3
    # A drive is named by its mount point in the file too
    file.write_text("/mnt/games = 12\n/mnt/games/more=3\n50\n")
    assert drives.space_test_gb(file, "E:", "/mnt/games") == 12
    assert drives.space_test_gb(file, "E:", "/mnt/games/") == 12
    assert drives.space_test_gb(file, "E:", "/mnt/other") == 50
    assert drives.space_test_gb(file, "E:") == 50
    file.unlink()
    assert drives.free_bytes(file, str(tmp_path), "F:") > 0


def test_hardware(tmp_path: Path) -> None:
    sys_block = tmp_path / "class" / "block"
    devices = tmp_path / "devices"

    def disk(name: str, path: str, rotational: str) -> None:
        node = devices / path / name
        (node / "queue").mkdir(parents=True)
        (node / "queue" / "rotational").write_text(rotational + "\n")
        (sys_block).mkdir(parents=True, exist_ok=True)
        (sys_block / name).symlink_to(node)

    def partition(name: str, parent: str) -> None:
        node = (sys_block / parent).resolve() / name
        node.mkdir()
        (node / "partition").write_text("1\n")
        (sys_block / name).symlink_to(node)

    disk("nvme0n1", "pci0000:00/nvme/nvme0", "0")
    partition("nvme0n1p2", "nvme0n1")
    disk("sda", "pci0000:00/usb1/1-2/host4/target", "1")
    partition("sda1", "sda")
    # An encrypted volume on the NVMe partition
    dm = devices / "virtual" / "block" / "dm-0"
    (dm / "slaves").mkdir(parents=True)
    (dm / "slaves" / "nvme0n1p2").symlink_to(sys_block / "nvme0n1p2")
    (sys_block / "dm-0").symlink_to(dm)
    dev = tmp_path / "dev"
    dev.mkdir()
    for name in ("dm-0", "sda1"):
        (dev / name).write_text("")

    def kind(name: str) -> tuple[str | None, str | None]:
        return drives._disk_kind(drives._base_disks(name, str(sys_block))[0], str(sys_block))

    assert drives._base_disks("dm-0", str(sys_block)) == ["nvme0n1"]
    assert kind("dm-0") == ("nvme", "ssd")
    assert kind("sda1") == ("usb", "hdd")
    assert drives.hardware_of("server:/share") == (None, None)


def test_discovery_matches_the_protocol() -> None:
    """The entities and their unique IDs are the ones PROTOCOL.md lists: the integration finds the
    agent's entities by them, whichever agent sent them."""
    table = (REPO / "PROTOCOL.md").read_text(encoding="utf-8").split("## Entities by MQTT discovery")[1]
    listed = set()
    for row in re.findall(r"^\| [^|]+ \| (\w+) \| `(steam_pc_[a-z_]+)` \| `([a-z_.]+)` \|$", table, re.MULTILINE):
        listed.add((row[0], row[1], row[2]))
    assert len(listed) == 15
    ours = set()
    # With the entity that is announced only with a streaming host
    for topic, cfg in [*discovery.entities(Names("")), discovery.stream_entity(Names(""))]:
        component = topic.split("/")[1]
        assert topic == f"homeassistant/{component}/{cfg['unique_id']}/config"
        assert cfg["device"] == {"identifiers": ["steam_pc"], "name": "Steam PC", "manufacturer": "Steam Engine"}
        ours.add((component, cfg["unique_id"], cfg["default_entity_id"]))
    assert ours == listed
    named = dict(discovery.entities(Names("Den")))
    assert "homeassistant/sensor/steam_pc_den_library/config" in named
    assert named["homeassistant/sensor/steam_pc_den_library/config"]["state_topic"] == "steam/pc/den/library"


def test_discovery_matches_the_windows_agent() -> None:
    """Every key and every plain value of our configs is in the PowerShell that announces the same
    entities, so the two agents cannot drift apart unnoticed."""
    source = (REPO / "windows" / "common" / "mqtt_publish.ps1").read_text(encoding="utf-8")
    source = source[source.index("function Get-SteamEngineDiscovery") :]
    for _topic, cfg in discovery.entities(Names("")) + discovery.plugin_entities(Names(""), ["backup"], ["backup"]):
        for key, value in cfg.items():
            if key in ("unique_id", "default_entity_id", "device", "state_topic", "json_attributes_topic", "command_topic", "availability_topic", "expire_after"):
                continue
            assert re.search(rf"\b{key}\s+=", source), key
            if key in ("value_template", "json_attributes_template", "name", "payload_press"):
                continue
            assert f"'{value}'" in source, (key, value)


def test_space_rule_matches_the_windows_agent() -> None:
    """The rule of the space check goes out with the state as the Windows agent sends it, the free
    space sensor has it as an attribute, and the uninstall clears the same retained topics."""
    from steamengine import install

    source = (REPO / "windows" / "common" / "mqtt_publish.ps1").read_text(encoding="utf-8")
    assert install.SPACE_RESERVE == {"share": 0.1, "min_gb": 5}
    assert "$SteamSpaceReserve = [ordered]@{ share = 0.10; min_gb = 5 }" in source
    assert install.space_reserve(10 * install.GB) == 5 * install.GB
    assert install.space_reserve(80 * install.GB) == 8 * install.GB
    free = dict(discovery.entities(Names("")))["homeassistant/sensor/steam_pc_library_free/config"]
    assert f"'{free['json_attributes_template']}'" in source
    retained = source[source.index("function Get-SteamEngineRetainedTopics") :]
    retained = retained[: retained.index("}")]
    assert len(Names("").retained_topics()) == retained.count("$t.")
    assert {"steam/agent/config", "steam/launch_pending"} <= set(Names("").retained_topics())


def test_plugin_discovery() -> None:
    names = Names("")
    found = dict(discovery.plugin_entities(names, ["My_Backup"], ["My_Backup"]))
    assert found[discovery.plugin_topic(names, "command", "My_Backup")]["payload_press"] == "run:my_backup"
    assert found["homeassistant/binary_sensor/steam_pc_busy_my_backup/config"]["value_template"] == '{{ value_json.busy.my_backup | default("OFF") }}'


def test_stream_discovery_matches_the_windows_agent() -> None:
    """The entity "Streaming" as Get-SteamEngineStreamDiscovery in windows/common/mqtt_publish.ps1 sends it."""
    names = Names("")
    topic, config = discovery.stream_entity(names)
    assert topic == discovery.stream_topic(names) == "homeassistant/binary_sensor/steam_pc_streaming/config"
    assert config["unique_id"] == "steam_pc_streaming"
    assert config["default_entity_id"] == "binary_sensor.steam_pc_streaming"
    assert config["state_topic"] == "steam/agent/state"
    assert config["expire_after"] == 900
    # Unavailable while the agent is offline: a PC shut down during a stream is not streamed to
    assert config["availability_topic"] == "steam/agent/status"
    assert (config["payload_available"], config["payload_not_available"]) == ("online", "offline")
    source = (Path(__file__).resolve().parents[2] / "windows" / "common" / "mqtt_publish.ps1").read_text(encoding="utf-8")
    for key in ("value_template", "json_attributes_template", "icon", "device_class"):
        assert f"'{config[key]}'" in source, key
    assert discovery.stream_topic(Names("Kids PC")) == "homeassistant/binary_sensor/steam_pc_kidspc_streaming/config"


def test_quick_broker_tries_only_until_the_first_connection() -> None:
    """As the Windows agent: every 2 s for 3 minutes after the start, then every 20 s; only a
    refused login is tried less and less often."""
    from steamengine import mqtt

    delays: list[tuple[int, int]] = []
    conn = mqtt.Connection("127.0.0.1", 1883, mqtt.Credentials("u", "p"), "test", "t/status", "t/command", lambda: None, lambda _t, _r: None, lambda _k, _t: None)
    conn._client.reconnect_delay_set = lambda min_delay, max_delay: delays.append((min_delay, max_delay))  # type: ignore[method-assign]
    conn._connect_failed()
    assert delays == []  # still inside the 3 minutes
    conn._quick_until = 1.0  # the 3 minutes are over
    conn._connect_failed()
    conn._connect_failed()
    assert delays == [(20, 20)]
    conn._client.subscribe = lambda topic, qos=0: None  # type: ignore[method-assign]
    conn._connected(conn._client, None, {}, 5)  # not authorised
    assert delays[-1] == (20, 300) and not conn.connected.is_set()
    conn._connected(conn._client, None, {}, 0)
    assert delays[-1] == (20, 20) and conn.connected.is_set()


def test_a_message_that_cannot_go_out_is_an_mqtt_error() -> None:
    """paho 2 raises from is_published when the connection dropped, paho 1 never says yes: the
    jobs catch MqttError and keep their end state."""
    from steamengine import mqtt

    class Dropped:
        def is_published(self) -> bool:
            raise RuntimeError("Message publish failed: The connection was lost.")

    class Sent:
        def is_published(self) -> bool:
            return True

    with pytest.raises(mqtt.MqttError, match="not sent"):
        mqtt._published(Dropped())
    assert mqtt._published(Sent()) is True


def test_a_drive_mounted_at_several_places_has_one_name(tmp_path: Path) -> None:
    """Btrfs sub-volumes: the drive is named by the place its library lies at, as the drives list
    sends it to Home Assistant, also with a second library on the same file system."""
    from steamengine import steam

    home = tmp_path / "home" / "Steam"
    data = tmp_path / "data" / "SteamLibrary"
    for lib in (home, data):
        (lib / "steamapps").mkdir(parents=True)
    mounts = [Mount("/", "btrfs", "/dev/root"), Mount(str(tmp_path / "data"), "btrfs", "/dev/root"), Mount(str(tmp_path / "home"), "btrfs", "/dev/root")]
    dm = DriveMap(tmp_path / "drives.json", mounts=lambda: list(mounts), key=lambda m: m.source)
    libs = [
        steam.Library(str(data), True, True, [], 1, dm.library(str(data)).letter, dm.mount_of(str(data))),
        steam.Library(str(home), True, True, [], 0, dm.library(str(home)).letter, dm.mount_of(str(home))),
    ]
    assert {lib.letter for lib in libs} == {"C:"}
    # The default library's place wins, else the library with the lowest index
    assert steam.drive_name(dm, libs, "C:", str(data)) == str(tmp_path / "data")
    assert steam.drive_name(dm, libs, "C:") == str(tmp_path / "home")
    # A drive without a library: where it is mounted
    assert steam.drive_name(dm, [], "C:") in {str(tmp_path / "data"), str(tmp_path / "home")}
    assert steam.drive_name(dm, libs, "Q:") == "a drive that is not there"


def test_a_damaged_list_of_drive_ids_gives_no_ids(tmp_path: Path) -> None:
    """Home Assistant keeps the IDs too (the overflow drive, a queued install): a list started
    anew could hand one of them to another drive. Nothing is given and nothing written over the
    file until it is repaired or deleted."""
    file = tmp_path / "drives.json"
    mounts = [Mount("/", "ext4", "/dev/root"), Mount("/mnt/games", "ext4", "/dev/games")]
    dm = DriveMap(file, mounts=lambda: list(mounts), key=lambda m: m.source)
    assert not dm.unreadable and dm.letter_of_path("/") == "C:" and dm.letter_of_path("/mnt/games/x") == "D:"
    good = file.read_text()
    for damaged in ("{ cut off", "[]", "", '{"letters": []}'):
        file.write_text(damaged)
        dm = DriveMap(file, mounts=lambda: list(mounts), key=lambda m: m.source)
        assert "cannot be read" in dm.unreadable
        assert dm.letter_of_path("/mnt/games/x") == "" and dm.letter_of_target("/mnt/games") == ""
        assert dm.library("/mnt/games/SteamLibrary").letter == "" and dm.mounts_of_letter("D:") == []
        assert file.read_text() == damaged
    # Repaired: the same IDs as before; deleted: a new list
    file.write_text(good)
    dm.refresh()
    assert not dm.unreadable and dm.letter_of_path("/mnt/games/x") == "D:" and dm.mounts_of_letter("d") == ["/mnt/games"]
    file.unlink()
    dm.refresh()
    assert not dm.unreadable and dm.letter_of_path("/mnt/games/x") == "C:"


def test_drive_key_without_a_file_system_uuid(tmp_path: Path) -> None:
    """/dev/sdX is another disk after the next plug: a file system without a UUID is told by its
    partition's UUID, else by the name of its device by hardware."""
    from steamengine.drives import drive_key

    dev = tmp_path / "dev"
    for folder in ("by-uuid", "by-partuuid", "by-id"):
        (dev / "disk" / folder).mkdir(parents=True)
    for name in ("sda1", "sdb1", "sdc1", "sdd1"):
        (dev / name).write_text("")
    os.symlink(dev / "sda1", dev / "disk" / "by-uuid" / "1111-2222")
    os.symlink(dev / "sda1", dev / "disk" / "by-partuuid" / "aaaa-01")
    os.symlink(dev / "sdb1", dev / "disk" / "by-partuuid" / "bbbb-01")
    os.symlink(dev / "sdc1", dev / "disk" / "by-id" / "usb-Stick_123-part1")
    os.symlink(dev / "sdc1", dev / "disk" / "by-id" / "wwn-0x5000-part1")
    disk = str(dev / "disk")

    def key(name: str) -> str:
        return drive_key(Mount("/mnt/x", "ext4", str(dev / name)), disk)

    assert key("sda1") == "uuid:1111-2222"
    assert key("sdb1") == "partuuid:bbbb-01"
    assert key("sdc1") == "id:usb-Stick_123-part1"  # of several names always the same one
    assert key("sdd1") == f"ext4:{dev / 'sdd1'}"
    assert drive_key(Mount("/mnt/n", "nfs4", "server:/games"), disk) == "nfs4:server:/games"
