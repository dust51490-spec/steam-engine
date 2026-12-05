"""Space on the PC's drives (space.py): drive letters and labels for pushes, the fit rule of the
install job's space check, the drives from the agent's free space sensor, the deletion candidates
for a game without space and the drives a game can be moved to (the pushes that use them:
test_no_space.py)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.steam_engine.pc import PcNames
from custom_components.steam_engine.space import (
    GB,
    Reserve,
    deletion_candidates,
    drive_id,
    drive_label,
    drive_letter,
    drive_name,
    drive_short,
    drives_of,
    find_drive,
    fits,
    frees_enough_alone,
    missing_gb,
    missing_whole_gb,
    move_needed_gb,
    move_targets,
    name_fields,
    needed_gb,
    reserve_of,
    short_path,
    shown,
)

LIBRARY_FREE = "sensor.steam_pc_library_free"
SPACE_RESERVE = {"share": 0.1, "min_gb": 5}  # as the agent sends it (space_reserve)
RESERVE = Reserve(0.1, 5)
DRIVES = [
    {"drive": "F:", "free_gb": 42, "library": "F:\\SteamLibrary", "default": True, "bus": "nvme", "media": "ssd"},
    {"drive": "E:", "free_gb": 812, "library": "E:\\SteamLibrary", "default": False, "bus": "sata", "media": "hdd"},
    {"drive": "G:", "free_gb": 230, "library": None, "default": False, "bus": "usb", "media": "ssd"},
    {"drive": "H:", "free_gb": 90, "library": None, "default": False, "bus": "usb", "media": None},
    {"drive": "C:", "free_gb": 60, "library": None, "default": False, "bus": None, "media": None},
]


def _game(appid: str, size_gb: float, drive: str = "F:", played: str = "", **extra: Any) -> dict[str, Any]:
    return {"appid": appid, "name": f"G{appid}", "size_mb": size_gb * 1024, "drive": drive, "last_played": played, **extra}


def test_drive_letter() -> None:
    assert drive_letter("F:") == "F:"
    assert drive_letter("f") == "F:"
    assert drive_letter("e:\\SteamLibrary") == "E:"
    assert drive_letter("") == ""
    assert drive_letter(None) == ""
    assert drive_letter("\\\\server\\share") == ""
    assert drive_letter("Fx") == ""


def test_drive_label_and_short() -> None:
    assert drive_label("F:", DRIVES) == "F: (SSD)"  # NVMe is not named
    assert drive_label("e", DRIVES) == "E: (HDD)"
    assert drive_label("G:", DRIVES) == "G: (SSD, USB)"
    assert drive_label("H:", DRIVES) == "H: (USB)"  # media unknown: only the bus
    assert drive_label("C:", DRIVES) == "C:"  # nothing known
    assert drive_label("Z:", DRIVES) == "Z:"  # not reported
    assert drive_label("F:") == "F:"
    assert drive_short("E:", DRIVES) == "E: HDD"
    assert drive_short("G:", DRIVES) == "G: SSD USB"
    assert drive_short("C:", DRIVES) == "C:"


def test_fit_rule_like_install_ps1() -> None:
    """needed = size + max(min_gb, share of the size), by the rule the PC sends; the install job
    refuses when free < needed."""
    assert needed_gb(20 * GB, RESERVE) == 25  # the minimum reserve
    assert needed_gb(100 * GB, RESERVE) == 110  # 10 %
    assert needed_gb(100 * GB, Reserve(0.2, 1)) == 120  # another rule of the PC counts
    assert needed_gb(100 * GB, None) is None  # no rule: no estimate
    assert fits(100 * GB, 110, RESERVE) is True
    assert fits(100 * GB, 109.9, RESERVE) is False
    assert fits(20 * GB, "25", RESERVE) is True
    assert fits(None, 500, RESERVE) is None  # size unknown
    assert fits(20 * GB, None, RESERVE) is None
    assert fits(20 * GB, "x", RESERVE) is None
    assert fits(20 * GB, 500, None) is None  # rule unknown


async def test_reserve_of(hass: HomeAssistant) -> None:
    assert reserve_of(hass) is None  # no sensor
    hass.states.async_set(LIBRARY_FREE, "812", {"drives": []})
    assert reserve_of(hass) is None  # an agent without the rule
    hass.states.async_set(LIBRARY_FREE, "812", {"drives": [], "space_reserve": SPACE_RESERVE})
    assert reserve_of(hass) == RESERVE
    for bad in ({"share": "x", "min_gb": 5}, {"share": -0.1, "min_gb": 5}, {"share": 0.1}, [0.1, 5], {"share": "inf", "min_gb": 5}):
        hass.states.async_set(LIBRARY_FREE, "812", {"space_reserve": bad})
        assert reserve_of(hass) is None, bad


def test_missing() -> None:
    assert round(missing_gb({"needed_gb": 73.4, "free_gb": 42}), 6) == 31.4
    assert missing_whole_gb({"needed_gb": 73.4, "free_gb": 42}) == 32  # rounded up
    assert missing_whole_gb({"needed_gb": 73, "free_gb": 42}) == 31
    assert missing_gb({"needed_gb": 10, "free_gb": 20}) == 0
    assert missing_gb({}) == 0


def test_candidates_only_single_games_on_the_full_drive() -> None:
    no_space = {"appid": "1", "needed_gb": 73, "free_gb": 42, "drive": "f:"}  # 31 GB missing
    library = [
        _game("10", 200, drive="E:"),  # another drive
        _game("11", 30),  # too small alone
        _game("12", 31),  # just enough
        _game("13", 120),
        _game("14", 60, drive="f:"),  # the letter in lower case counts too
        _game("15", 500, unavailable=True),  # its drive is not there
        _game("16", 0),  # size unknown
    ]
    found = deletion_candidates(library, no_space)
    assert [g["appid"] for g in found] == ["13", "14", "12"]  # largest first


def test_candidates_order_and_exclusions() -> None:
    no_space = {"appid": "1", "needed_gb": 30, "free_gb": 10, "drive": "F:"}  # 20 GB missing
    library = [
        _game("1", 300),  # the game without space itself
        _game("20", 100, played="2026-11-05"),  # played recently
        _game("21", 40, played="2026-01-01"),
        _game("22", 200),  # automatic update pending
        _game("23", 80),
        _game("24", 150),  # running
        _game("25", 250),  # in the job / queue / after_game
        _game("26", 25),
    ]
    found = deletion_candidates(
        library, no_space, exclude={"24", "25"}, recent_since="2026-10-28", auto_pending={"22"}
    )
    assert [g["appid"] for g in found] == ["23", "21", "26"]  # at most three
    # Fewer old games: the recent one comes next, the one with a pending update last
    found = deletion_candidates(
        [library[i] for i in (1, 2, 3)], no_space, recent_since="2026-10-28", auto_pending={"22"}
    )
    assert [g["appid"] for g in found] == ["21", "20", "22"]


def test_no_candidates() -> None:
    library = [_game("10", 30), _game("11", 25)]
    # No single game frees enough (no combinations)
    assert deletion_candidates(library, {"appid": "1", "needed_gb": 80, "free_gb": 20, "drive": "F:"}) == []
    # No drive in the entry
    assert deletion_candidates(library, {"appid": "1", "needed_gb": 30, "free_gb": 20}) == []


def test_frees_enough_alone_ignores_the_exclusions() -> None:
    no_space = {"appid": "1", "needed_gb": 73, "free_gb": 42, "drive": "F:"}  # 31 GB missing
    # The only fitting game is running or held: no candidate, but one game alone would free enough
    library = [_game("1", 300), _game("10", 30), _game("11", 40), _game("12", 500, drive="E:")]
    assert deletion_candidates(library, no_space, exclude={"11"}) == []
    assert frees_enough_alone(library, no_space) is True
    # Certain: every other game on the drive is known and too small
    assert frees_enough_alone([_game("1", 300), _game("10", 30), _game("13", 99, unavailable=True)], no_space) is False
    # Unknown: no library, a game of unknown size on the drive, or no drive in the entry
    assert frees_enough_alone([], no_space) is None
    assert frees_enough_alone([_game("10", 30), _game("14", 0)], no_space) is None
    assert frees_enough_alone(library, {"appid": "1", "needed_gb": 73, "free_gb": 42}) is None


def test_move_needed_and_targets() -> None:
    """A move needs the game and its workshop content plus the reserve of an install (of the game
    alone), as move.ps1 counts it; the drives it fits on are the others, those with a library first,
    then an SSD, otherwise in the PC's order."""
    assert move_needed_gb(_game("20", 60), RESERVE) == 66
    assert move_needed_gb(_game("20", 60, workshop_mb=2048), RESERVE) == 68
    assert move_needed_gb(_game("20", 200), RESERVE) == 220
    assert move_needed_gb(_game("20", 0), RESERVE) is None
    assert move_needed_gb(_game("20", 60), None) is None
    assert [d["drive"] for d in move_targets(_game("20", 60), DRIVES, RESERVE)] == ["E:", "G:", "H:"]
    # 99 GB: H: (90 GB free) is too small; C: is never big enough here
    assert [d["drive"] for d in move_targets(_game("30", 90), DRIVES, RESERVE)] == ["E:", "G:"]
    # From E: the F: library (42 GB free) is too small for 66 GB
    assert [d["drive"] for d in move_targets(_game("20", 60, drive="E:"), DRIVES, RESERVE)] == ["G:", "H:"]
    # Its drive unknown or not there, its size or the rule unknown: nowhere
    assert move_targets(_game("20", 60, drive=""), DRIVES, RESERVE) == []
    assert move_targets(_game("20", 60, unavailable=True), DRIVES, RESERVE) == []
    assert move_targets(_game("20", 0), DRIVES, RESERVE) == []
    assert move_targets(_game("20", 60), DRIVES, None) == []
    assert move_targets(_game("20", 60), [{"drive": "E:", "free_gb": None}, {"drive": "G:", "free_gb": "x"}], RESERVE) == []


def test_all_candidates_without_the_limit() -> None:
    library = [_game(str(i), 100 + i) for i in range(5)]
    no_space = {"appid": "40", "needed_gb": 66, "free_gb": 42, "drive": "F:"}
    assert len(deletion_candidates(library, no_space)) == 3
    assert [g["appid"] for g in deletion_candidates(library, no_space, limit=None)] == ["4", "3", "2", "1", "0"]


# A Linux PC: no drive letters, the agent's letter is only the ID of a drive and "mount" its name
LINUX = [
    {"drive": "C:", "free_gb": 492, "library": "/home/me/.local/share/Steam", "default": True, "bus": "nvme", "media": "ssd", "mount": "/home"},
    {"drive": "D:", "free_gb": 107, "library": None, "default": False, "bus": "usb", "media": "ssd", "mount": "/run/media/me/Lexar"},
    {"drive": "E:", "free_gb": 800, "library": "/mnt/games/SteamLibrary", "default": False, "bus": "sata", "media": "hdd", "mount": "/mnt/games"},
]


def test_linux_drive_named_by_its_mount_point() -> None:
    assert drive_name("C:", LINUX) == "/home"
    assert drive_name("d", LINUX) == "/run/media/me/Lexar"
    assert drive_name("F:", LINUX) == "?"  # not reported, nothing known of it: no letter all the same
    assert drive_label("F:", LINUX) == "?"
    assert drive_name("C:", [{**LINUX[0], "mount": " /home "}]) == "/home"
    assert drive_label("C:", LINUX) == "/home (SSD)"
    assert drive_label("d", LINUX) == "/run/media/me/Lexar (SSD, USB)"
    assert drive_short("E:", LINUX) == "/mnt/games HDD"
    assert drive_short("D:", LINUX) == "…/Lexar SSD USB"  # a button has little room
    # A Windows PC sends no mount: the letter, as before (also for a field that is no path)
    assert drive_name("F:", DRIVES) == "F:"
    assert drive_name("e", DRIVES) == "E:"
    assert drive_name("F:", [{**DRIVES[0], "mount": "games"}, {**DRIVES[1], "mount": 5}]) == "F:"
    assert drive_name("", DRIVES) == ""
    assert drive_name("F:") == "F:"


def test_short_names_of_linux_drives_stay_apart() -> None:
    """Two drives whose mount points end alike get as many folders as it takes on a push button."""
    assert short_path("/mnt/games") == "/mnt/games"
    assert short_path("/run/media/me/Lexar") == "…/Lexar"
    assert short_path("/run/media/a/games", ["/run/media/b/games", "/run/media/a/games"]) == "…/a/games"
    assert short_path("/srv/disks/a/games", ["/mnt/games"]) == "…/a/games"
    assert short_path("/long/path/x/games", ["/other/path/x/games"]) == "/long/path/x/games"  # only the whole path differs
    twins = [
        {"drive": "D:", "mount": "/run/media/a/games", "media": "ssd"},
        {"drive": "E:", "mount": "/run/media/b/games", "media": "hdd"},
    ]
    assert [drive_short(d["drive"], twins) for d in twins] == ["…/a/games SSD", "…/b/games HDD"]


def test_names_for_events_and_logs_only_on_linux() -> None:
    move = {"from": "C:", "drive": "D:", "appid": "20"}
    assert name_fields(move, LINUX, ("from", "drive")) == {"from_name": "/home", "drive_name": "/run/media/me/Lexar"}
    assert name_fields({"drive": "F:"}, LINUX) == {"drive_name": "?"}  # not reported: no letter as a name
    assert name_fields({"from": None, "drive": "E:"}, DRIVES, ("from", "drive")) == {}
    assert name_fields({"drive": "?"}, DRIVES) == {}
    assert (shown("d", LINUX), shown("D:", LINUX)) == ("/run/media/me/Lexar", "/run/media/me/Lexar")
    # A Windows PC: the value as it was given, whatever its form
    assert [shown(v, DRIVES) for v in ("e", "E:", "", None, "Z:")] == ["e", "E:", "", None, "Z:"]


def test_drive_given_by_letter_or_mount_point() -> None:
    assert drive_id("E", DRIVES) == "e"
    assert drive_id("e:", DRIVES) == "e"
    assert drive_id("z") == "z"  # a letter needs no list
    assert drive_id("") == ""
    assert drive_id("ef", DRIVES) == ""
    assert drive_id("/run/media/me/Lexar", LINUX) == "d"
    assert drive_id("/mnt/games/", LINUX) == "e"
    assert drive_id("/mnt/Games", LINUX) == ""  # paths are case sensitive
    assert drive_id("/mnt", LINUX) == ""  # no drive is mounted there
    assert drive_id("/mnt/games", DRIVES) == ""
    found = find_drive(LINUX, "/home")
    assert found is not None and found["drive"] == "C:"
    assert find_drive(LINUX, "d") == LINUX[1]
    assert find_drive(DRIVES, "/home") is None


async def test_drive_not_there_keeps_its_name(hass: HomeAssistant) -> None:
    """A USB disk that is unplugged is no longer reported: its last mount point still names it."""
    hass.states.async_set(LIBRARY_FREE, "492", {"drives": LINUX})
    assert drive_name("D:", drives_of(hass)) == "/run/media/me/Lexar"
    hass.states.async_set(LIBRARY_FREE, "492", {"drives": [LINUX[0], LINUX[2]]})
    drives = drives_of(hass)
    assert [d["drive"] for d in drives] == ["C:", "E:"]
    assert find_drive(drives, "D:") is None
    assert drive_name("D:", drives) == "/run/media/me/Lexar"
    assert drive_label("D:", drives) == "/run/media/me/Lexar"
    assert drive_id("/run/media/me/Lexar", drives) == "d"
    # Another stick is mounted at that place: the one that is gone no longer claims the name
    hass.states.async_set(LIBRARY_FREE, "492", {"drives": [LINUX[0], {**LINUX[1], "drive": "F:"}]})
    drives = drives_of(hass)
    assert (drive_name("F:", drives), drive_name("D:", drives)) == ("/run/media/me/Lexar", "?")
    assert drive_id("/run/media/me/Lexar", drives) == "f"
    # The same PC started with Windows: letters are names again, also of a drive that is not there
    hass.states.async_set(LIBRARY_FREE, "42", {"drives": [DRIVES[0]]})
    assert drive_name("D:", drives_of(hass)) == "D:"
    assert drive_id("/run/media/me/Lexar", drives_of(hass)) == ""


async def test_drives_of(hass: HomeAssistant) -> None:
    assert drives_of(hass) == []
    hass.states.async_set(LIBRARY_FREE, "812", {"drives": [{"drive": "f:", "free_gb": 42}, "junk", {"drive": ""}]})
    assert drives_of(hass) == [{"drive": "F:", "free_gb": 42}]
    hass.states.async_set(LIBRARY_FREE, "812", {})
    assert drives_of(hass) == []
    # A named PC reads its own sensor
    kids = PcNames("kinderpc", "Kinder-PC")
    assert drives_of(hass, kids) == []
    hass.states.async_set("sensor.steam_pc_kinderpc_library_free", "100", {"drives": [{"drive": "D:", "free_gb": 100}]})
    assert drives_of(hass, kids) == [{"drive": "D:", "free_gb": 100}]
