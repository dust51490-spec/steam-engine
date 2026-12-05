"""Space on the drives of a PC: the drives the agent reports, how they are named in pushes, whether a
game fits, and which installed game to delete when one did not fit.

The drives come from the attribute "drives" of the agent's free space sensor (library_free,
PROTOCOL.md): one entry per drive letter with free_gb, library, default, bus and media. The rule of
the PC's space check comes from its attribute "space_reserve" (Reserve): the PC alone sets it, so
every estimate here counts as the job will. The sensor is looked up in the entity registry like the
card does it (websocket.py); it is not one of AGENT_ENTITIES, so a PC side without it raises no
"agent missing" hint.

A Linux PC has no drive letters: its agent gives each drive one as an ID for the commands and says
in "mount" where the drive is mounted. Such a drive is named by that path wherever a person reads
or gives a drive (drive_name, drive_id); the letter is never shown. A Windows PC sends no "mount",
so its drives are named by their letter as before.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import math
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .agent_entities import PLATFORM
from .pc import UNNAMED, PcNames
from .values import number

GB = 1024**3  # the PC counts in GiB (1GB in PowerShell)
SUGGEST_LIMIT = 3  # deletion candidates at most (three buttons on Android)


def drive_letter(value: Any) -> str:
    """A drive as the PC names it in upper case with a colon ("F:"), from "f", "F:", "f:\\..." or "";
    "" when there is no letter."""
    text = str(value or "").strip()
    if not text or not text[0].isalpha() or not text[0].isascii() or (len(text) > 1 and text[1] != ":"):
        return ""
    return text[0].upper() + ":"


@dataclass(frozen=True)
class Reserve:
    """The reserve the PC's install and move jobs keep free besides a game: share of its size, at
    least min_gb (space_reserve, PROTOCOL.md)."""

    share: float
    min_gb: float

    def gb(self, size_gb: float) -> float:
        return max(self.min_gb, size_gb * self.share)


def mount_of(entry: dict[str, Any] | None) -> str:
    """Where a drive of a Linux PC is mounted ("/mnt/games"), "" for a drive of a Windows PC."""
    mount = entry.get("mount") if entry else None
    mount = mount.strip() if isinstance(mount, str) else ""
    return mount if mount.startswith("/") else ""


class Drives(list[dict[str, Any]]):
    """The drives a PC reports, and in mounts where each drive of a Linux PC was last mounted
    ({"D:": "/mnt/games"}): the name of a drive that is not there right now (a USB disk unplugged)."""

    mounts: dict[str, str]

    def __init__(self, drives: Iterable[dict[str, Any]] = (), mounts: dict[str, str] | None = None) -> None:
        super().__init__(drives)
        self.mounts = mounts if mounts is not None else {}


UNKNOWN_DRIVE = "?"  # a drive of a Linux PC that is not there and was never seen (the card: the same)
# hass.data: {entity ID of a PC's free space sensor: {"D:": "/mnt/games"}}, kept until a restart
MOUNTS_KEY = "steam_engine_drive_mounts"


def _free_entity_id(hass: HomeAssistant, names: PcNames) -> str:
    """The entity ID of the PC's library_free sensor."""
    unique_id, default_entity_id = names.agent_entity("library_free")
    domain = default_entity_id.split(".", 1)[0]
    return er.async_get(hass).async_get_entity_id(domain, PLATFORM, unique_id) or default_entity_id


def _free_attribute(hass: HomeAssistant, names: PcNames, name: str) -> Any:
    """An attribute of the PC's library_free sensor, None while the sensor is not there."""
    state = hass.states.get(_free_entity_id(hass, names))
    return state.attributes.get(name) if state is not None else None


def reserve_of(hass: HomeAssistant, names: PcNames = UNNAMED) -> Reserve | None:
    """The rule of the PC's space check (attribute space_reserve of its library_free sensor); None
    while it is not there or not valid: then no estimate is made, as with an unknown size."""
    rule = _free_attribute(hass, names, "space_reserve")
    if not isinstance(rule, dict):
        return None
    share, min_gb = number(rule.get("share"), None), number(rule.get("min_gb"), None)
    if share is None or min_gb is None or not (0 <= share < math.inf and 0 <= min_gb < math.inf):
        return None
    return Reserve(share, min_gb)


def drives_of(hass: HomeAssistant, names: PcNames = UNNAMED) -> list[dict[str, Any]]:
    """The drives the PC reported (attribute drives of its library_free sensor), each with "drive" in
    upper case; [] while the sensor or the attribute is not there."""
    mounts: dict[str, str] = hass.data.setdefault(MOUNTS_KEY, {}).setdefault(_free_entity_id(hass, names), {})
    drives = _free_attribute(hass, names, "drives")
    if not isinstance(drives, list):
        return Drives(mounts=mounts)
    found = Drives(mounts=mounts)
    for item in drives:
        if isinstance(item, dict) and drive_letter(item.get("drive")):
            found.append({**item, "drive": drive_letter(item.get("drive"))})
            if mount_of(item):
                # Another drive is mounted where one that is gone was: that one has no name now
                for other in [k for k, v in mounts.items() if v == mount_of(item)]:
                    del mounts[other]
                mounts[drive_letter(item.get("drive"))] = mount_of(item)
    if found and not any(mount_of(d) for d in found):
        mounts.clear()  # the PC runs Windows now (two systems on one PC): letters are names again
    return found


def find_drive(drives: Iterable[dict[str, Any]], drive: Any) -> dict[str, Any] | None:
    """The entry of a drive letter ("f", "F:") or, for a Linux PC, of the place a drive is mounted
    at ("/mnt/games"); None when the PC does not report it."""
    text = str(drive or "").strip()
    if text.startswith("/"):
        path = text.rstrip("/") or "/"
        return next((d for d in drives if mount_of(d) and (mount_of(d).rstrip("/") or "/") == path), None)
    letter = drive_letter(drive)
    return next((d for d in drives if letter and d.get("drive") == letter), None)


def drive_id(drive: Any, drives: Iterable[dict[str, Any]] = ()) -> str:
    """A drive as a command names it, one lower-case letter ("e"), from what a person gave: a letter
    ("E", "e:") or, for a Linux PC, the place the drive is mounted at ("/mnt/games"). "" when it is
    neither, or no drive is or was mounted there."""
    text = str(drive or "").strip()
    if text.startswith("/"):
        entry = find_drive(drives, text)
        if entry:
            return str(entry["drive"])[0].lower()
        # Not there right now (a USB disk unplugged): the drive last seen at this place
        path = text.rstrip("/") or "/"
        known: dict[str, str] = getattr(drives, "mounts", {})
        return next((letter[0].lower() for letter, mount in known.items() if (mount.rstrip("/") or "/") == path), "")
    if len(text) > 2 or (len(text) == 2 and text[1] != ":"):
        return ""
    return drive_letter(text)[:1].lower()


def drive_name(drive: Any, drives: Iterable[dict[str, Any]] = ()) -> str:
    """A drive as a person reads it: its letter ("F:"), for a drive of a Linux PC the place it is
    mounted at ("/mnt/games", also the last one known of a drive that is not there now). A drive of
    a Linux PC of which no place is known (not there since Home Assistant started) is "?": its
    letter would say nothing. What is no drive letter stays as it is."""
    letter = drive_letter(drive)
    if not letter:
        return str(drive or "")
    entry = find_drive(drives, letter)
    if entry is not None:
        return mount_of(entry) or letter
    known: dict[str, str] = getattr(drives, "mounts", {})
    if known.get(letter):
        return known[letter]
    return UNKNOWN_DRIVE if known or any(mount_of(d) for d in drives) else letter


def linux_name(drive: Any, drives: Iterable[dict[str, Any]] = ()) -> str:
    """The name of a drive of a Linux PC (drive_name), "" for a drive that is named by its letter:
    every drive of a Windows PC. For fields and log texts that are there only for a Linux PC."""
    name = drive_name(drive, drives)
    return name if name.startswith("/") or (name == UNKNOWN_DRIVE and bool(drive_letter(drive))) else ""


def shown(drive: Any, drives: Iterable[dict[str, Any]] = ()) -> Any:
    """A drive for a log line: as it was given (the letter), for a drive of a Linux PC its name."""
    return linux_name(drive, drives) or drive


def name_fields(data: dict[str, Any], drives: Iterable[dict[str, Any]], keys: tuple[str, ...] = ("drive",)) -> dict[str, str]:
    """{"<key>_name": the name} for each drive in data that is one of a Linux PC, whose letter
    (data[key]) is only its ID: {"drive_name": "/mnt/games"}. Nothing for a drive of a Windows PC."""
    found = {key: linux_name(data.get(key), drives) for key in keys if data.get(key)}
    return {f"{key}_name": name for key, name in found.items() if name}


def short_path(path: str, others: Iterable[str] = ()) -> str:
    """A mount point for a place with little room (a push button): "/mnt/games" as it is, a longer
    one by its last folder ("…/Lexar"), with as many folders before it as it takes to tell it from
    the others ("…/a/games" next to "…/b/games")."""
    parts = [p for p in path.split("/") if p]
    if len(path) <= 12 or not parts:
        return path
    rest = [[p for p in other.split("/") if p] for other in others if other != path]
    for count in range(1, len(parts)):
        if all(other[-count:] != parts[-count:] for other in rest):
            return "…/" + "/".join(parts[-count:])
    return path


def kinds_of(entry: dict[str, Any] | None) -> list[str]:
    """SSD or HDD, and USB for a disk on USB; only USB when the media is unknown."""
    if not entry:
        return []
    media = str(entry.get("media") or "").lower()
    kinds = [media.upper()] if media in ("ssd", "hdd") else []
    if str(entry.get("bus") or "").lower() == "usb":
        kinds.append("USB")
    return kinds


def drive_label(drive: Any, drives: Iterable[dict[str, Any]] = ()) -> str:
    """A drive for push texts: "F: (SSD)", "G: (HDD, USB)", "G: (USB)" when the media is unknown,
    only "F:" when nothing is known (or the drive is not reported). A drive of a Linux PC by the
    place it is mounted at: "/mnt/games (SSD)"."""
    letter = drive_letter(drive) or str(drive or "")
    kinds = kinds_of(find_drive(drives, letter))
    name = drive_name(letter, drives)
    return f"{name} ({', '.join(kinds)})" if kinds else name


def drive_short(drive: Any, drives: Iterable[dict[str, Any]] = ()) -> str:
    """A drive for a push button, short: "E: HDD", "G: SSD USB", "F:"; a drive of a Linux PC as
    "/mnt/games SSD", "…/Lexar SSD USB"."""
    letter = drive_letter(drive) or str(drive or "")
    name = drive_name(letter, drives)
    if name.startswith("/"):
        drives = list(drives)
        name = short_path(name, [mount_of(d) for d in drives if mount_of(d)])
    return " ".join([name, *kinds_of(find_drive(drives, letter))])


def needed_gb(size_bytes: float, reserve: Reserve | None) -> float | None:
    """Space a first install of this size needs, with the reserve (install.ps1: the missing part of
    the game, all of it for a first install, plus the reserve); None without the rule."""
    if reserve is None:
        return None
    size_gb = size_bytes / GB
    return size_gb + reserve.gb(size_gb)


def move_needed_gb(game: dict[str, Any], reserve: Reserve | None) -> float | None:
    """Space moving an installed game needs on the target drive, as move.ps1 counts it (PROTOCOL.md
    "Move"): size_mb + workshop_mb of the library plus the reserve of an install for size_mb; None
    when the size or the rule is not known."""
    size_gb = number(game.get("size_mb")) / 1024
    if size_gb <= 0 or reserve is None:
        return None
    return size_gb + max(0.0, number(game.get("workshop_mb"))) / 1024 + reserve.gb(size_gb)


def drive_rank(drive: dict[str, Any]) -> tuple[int, int]:
    """The order in which drives are offered: those with a Steam library before those without one
    (the PC creates one there), an SSD before others; sorted stably, so the PC's order stays next."""
    return (0 if drive.get("library") else 1, 0 if str(drive.get("media") or "").lower() == "ssd" else 1)


def move_targets(
    game: dict[str, Any], drives: Iterable[dict[str, Any]], reserve: Reserve | None
) -> list[dict[str, Any]]:
    """The drives an installed game fits on when moved (move_needed_gb), not its own drive, in the
    order of drive_rank; [] when its size, the rule or its drive is not known or it is on a drive
    that is not there."""
    needed = move_needed_gb(game, reserve)
    own = drive_letter(game.get("drive"))
    if needed is None or not own or game.get("unavailable"):
        return []
    fitting = []
    for drive in drives:
        free = drive.get("free_gb")
        if drive.get("drive") == own or free is None:
            continue
        try:
            if float(free) >= needed:
                fitting.append(drive)
        except (TypeError, ValueError):
            continue
    return sorted(fitting, key=drive_rank)


def fits(size_bytes: float | None, free_gb: Any, reserve: Reserve | None) -> bool | None:
    """Whether a first install of this size fits into free_gb (install.ps1 refuses when free is less
    than needed); None when the size, the rule or the free space is not known."""
    needed = needed_gb(size_bytes, reserve) if size_bytes is not None else None
    if needed is None or free_gb is None:
        return None
    try:
        free = float(free_gb)
    except (TypeError, ValueError):
        return None
    return free >= needed


def missing_gb(no_space: dict[str, Any]) -> float:
    """What a no_space entry of the PC lacks: needed_gb (with the reserve) minus free_gb."""
    return max(0.0, number(no_space.get("needed_gb")) - number(no_space.get("free_gb")))


def missing_whole_gb(no_space: dict[str, Any]) -> int:
    """missing_gb rounded up for texts, so it never says less than lacks."""
    return math.ceil(round(missing_gb(no_space), 3))


def deletion_candidates(
    library: Iterable[dict[str, Any]],
    no_space: dict[str, Any],
    *,
    exclude: Iterable[str] = (),
    recent_since: str = "",
    auto_pending: Iterable[str] = (),
    limit: int | None = SUGGEST_LIMIT,
) -> list[dict[str, Any]]:
    """Installed games whose removal alone frees enough on the drive of a no_space entry: only games
    on that drive (upper-case letters compared), each at least as big as what lacks. The largest
    first; games last played on or after recent_since (YYYY-MM-DD) after them, games with an
    automatic update pending last. Never a game of exclude (the running game, those a job, the
    queue or after_game holds, the games without space), nor one on a drive that is not there
    (unavailable). At most limit (None: all); [] when none frees enough alone (no combinations), or
    the entry has no drive. The games to move off the drive instead are the same in the same order,
    those that fit on another drive (move_targets)."""
    letter = drive_letter(no_space.get("drive"))
    if not letter:
        return []
    lacking = missing_gb(no_space)
    skip = {str(i) for i in exclude} | {str(no_space.get("appid"))}
    pending = {str(i) for i in auto_pending}
    found = []
    for game in library:
        appid = str(game.get("appid"))
        if appid in skip or game.get("unavailable") or drive_letter(game.get("drive")) != letter:
            continue
        size_gb = number(game.get("size_mb")) / 1024
        if size_gb <= 0 or size_gb < lacking:
            continue
        recent = bool(recent_since) and str(game.get("last_played") or "") >= recent_since
        found.append(((appid in pending, recent, -size_gb), game))
    found.sort(key=lambda pair: pair[0])
    return [game for _, game in (found if limit is None else found[:limit])]


def frees_enough_alone(library: Iterable[dict[str, Any]], no_space: dict[str, Any]) -> bool | None:
    """Whether some installed game on the drive of a no_space entry would free enough by itself,
    without the exclusions of deletion_candidates (running, held by a job, the queue or after_game).
    False only when that is certain: the library is known and every other game on that drive has a
    known size below what lacks. None when it cannot be told (no drive, no library, a game on that
    drive of unknown size)."""
    letter = drive_letter(no_space.get("drive"))
    games = list(library)
    if not letter or not games:
        return None
    lacking = missing_gb(no_space)
    own = str(no_space.get("appid"))
    unknown = False
    for game in games:
        if str(game.get("appid")) == own or game.get("unavailable") or drive_letter(game.get("drive")) != letter:
            continue
        size_gb = number(game.get("size_mb")) / 1024
        if size_gb <= 0:
            unknown = True
        elif size_gb >= lacking:
            return True
    return None if unknown else False
