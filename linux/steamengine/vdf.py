"""Reading Valve's text files (appmanifest_*.acf, libraryfolders.vdf, localconfig.vdf)."""

from __future__ import annotations

import re
from typing import Any

from .util import read_text

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|\{|\}')
_STRICT_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|\{|\}|(\S)')


def value_of(text: str | None, key: str) -> str | None:
    """The first value of "<key>" "<value>" in a vdf text with its escapes resolved (a name with
    quotes, 'Sample \\"Game\\"'), or None; also None for a value the text is cut off in."""
    if not text:
        return None
    m = re.search('"' + re.escape(key) + r'"\s+"((?:[^"\\]|\\.)*)"', text, re.IGNORECASE)
    return unescape(m.group(1)) if m else None


def file_value(path: str, key: str) -> str | None:
    return value_of(read_text(path), key)


def number_of(text: str | None, key: str) -> int | None:
    v = value_of(text, key)
    return int(v) if v is not None and v.isdigit() else None


def file_number(path: str, key: str) -> int | None:
    return number_of(read_text(path), key)


def unescape(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def parse(text: str) -> dict[str, Any]:
    """A minimal vdf reader (keys and values in quotes, blocks in braces) into nested dicts.
    Values stay as written (escapes included); cut-off text gives what was read so far."""
    root: dict[str, Any] = {}
    stack: list[dict[str, Any]] = []
    cur = root
    key: str | None = None
    for m in _TOKEN.finditer(text or ""):
        token = m.group(0)
        if token == "{":
            block: dict[str, Any] = {}
            if key is not None:
                cur[key] = block
            stack.append(cur)
            cur = block
            key = None
        elif token == "}":
            if not stack:
                break
            cur = stack.pop()
            key = None
        elif key is None:
            key = m.group(1)
        else:
            cur[key] = m.group(1)
            key = None
    return root


def is_complete(text: str | None, top_key: str) -> bool:
    """True when the text is a whole vdf file with this top key: Steam rewrites its files now and
    then, and one read in that moment can be empty or cut off."""
    if not text or f'"{top_key}"' not in text:
        return False
    return text.count("{") == text.count("}") and text.rstrip().endswith("}")


def library_blocks(text: str | None) -> list[dict[str, Any]] | None:
    """The library blocks of a libraryfolders.vdf text, each {index, path, contentid, apps}, or None
    when the text is not a complete, well-formed libraryfolders.vdf (braces, quotes, nothing after
    the last brace but white space)."""
    if not text:
        return None
    blocks: list[dict[str, Any]] = []
    depth = 0
    done = False
    first = True
    key: str | None = None
    block_key: str | None = None
    cur: dict[str, Any] = {}
    in_apps = False
    for m in _STRICT_TOKEN.finditer(text):
        if m.group(2) is not None or done:
            return None
        token = m.group(0)
        if first:
            if token != '"libraryfolders"':
                return None
            first = False
            continue
        if token == "{":
            if key is None and depth > 0:
                return None
            depth += 1
            if depth == 2:
                block_key = key
                cur = {"path": None, "contentid": None, "apps": []}
            elif depth == 3:
                in_apps = (key or "").lower() == "apps"
            key = None
        elif token == "}":
            if key is not None or depth <= 0:
                return None
            if depth == 2 and block_key is not None and block_key.isdigit():
                blocks.append({"index": int(block_key), **cur})
            if depth == 3:
                in_apps = False
            depth -= 1
            if depth == 0:
                done = True
        elif key is None:
            if depth == 0:
                return None
            key = m.group(1)
        else:
            value = unescape(m.group(1))
            if depth == 2:
                if key.lower() == "path":
                    cur["path"] = value
                elif key.lower() == "contentid":
                    cur["contentid"] = value
            elif depth == 3 and in_apps and key.isdigit() and key not in cur["apps"]:
                cur["apps"].append(key)
            key = None
    return blocks if done else None


def plain_folder_name(name: str | None) -> bool:
    """True for an installdir that is a plain folder name: not empty, no path separator, wildcard,
    quote or control character, and not only dots (so it stays inside steamapps/common)."""
    if not name or not name.strip():
        return False
    if re.search(r'[\\/:*?"<>|\x00-\x1f]', name) or re.fullmatch(r"\.+", name):
        return False
    return True
