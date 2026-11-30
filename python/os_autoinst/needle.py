# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Needle JSON and image management matching needle.pm."""

from __future__ import annotations

import ctypes
import json
import operator
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import core, log, osutils
from os_autoinst import vars as autoinst_vars

if TYPE_CHECKING:
    from collections.abc import Callable

SYM_REPLACERECT = "_Z17image_replacerectP5Imagellll"
SYM_COPYRECT = "_Z14image_copyrectP5Imagellll"
DEFAULT_MARGIN = 50
ERR_UNINITIALIZED = "needles not initialized via needle::init() before needle constructor called"

needles: dict[str, Needle] = {}
tags: dict[str, list[Needle]] = {}
cleanuphandler: Callable[[], None] | None = None
_needles_dir: str | None = None
_image_cache: dict[str, dict[str, object]] = {}
_image_cache_tick: int = 0


def is_click_point_valid(click_point: object) -> bool:
    """Validate whether click_point format is accepted."""
    if click_point == "center":
        return True
    return bool(isinstance(click_point, dict) and click_point.get("xpos") and click_point.get("ypos"))


def replace_image_rect(image: core.Image, x: int, y: int, width: int, height: int) -> None:
    """Mask specified rectangular region of image with zero pixels."""
    lib = core.load()
    fn = getattr(lib, SYM_REPLACERECT)
    fn.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_long]
    fn.restype = None
    fn(image.pointer, x, y, width, height)


def copy_image_rect(image: core.Image, x: int, y: int, width: int, height: int) -> core.Image | None:
    """Return a new Image subregion cut from source image."""
    lib = core.load()
    fn = getattr(lib, SYM_COPYRECT)
    fn.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_long]
    fn.restype = ctypes.c_void_p
    ptr = fn(image.pointer, x, y, width, height)
    return core.Image(ptr) if ptr else None


def _validate_click_point(
    click_point: object,
    json_path: str,
    click_state: list[bool],
) -> bool:
    """Validate click point and update click state flags [got_cp, got_cp_id]."""
    if click_state[0]:
        log.fctwarn(f"{json_path} has more than one area with a click point without assigning IDs to each")
        return False
    if not is_click_point_valid(click_point):
        log.fctwarn(f"{json_path} has an area with invalid click point")
        return False
    if not isinstance(click_point, dict) or "id" not in click_point:
        click_state[0] = True
    else:
        click_state[1] = True
    if click_state[0] and click_state[1]:
        log.fctwarn(f"{json_path} has more than one area with a click point without assigning IDs to each")
        return False
    return True


def _parse_single_area(
    area_dict: dict[str, object],
    json_path: str,
    click_state: list[bool],
) -> dict[str, object] | None:
    """Parse and validate one area dictionary."""
    area: dict[str, object] = {tag: area_dict.get(tag) or 0 for tag in ("xpos", "ypos", "width", "height")}
    for tag in ("processing_flags", "max_offset"):
        if area_dict.get(tag):
            area[tag] = area_dict[tag]
    if area_dict.get("match"):
        area["match"] = area_dict["match"]
    area["type"] = area_dict.get("type") or "match"
    area["margin"] = area_dict.get("margin") or DEFAULT_MARGIN

    click_point = area_dict.get("click_point")
    if click_point:
        if not _validate_click_point(click_point, json_path, click_state):
            return None
        area["click_point"] = click_point
    return area


def _parse_areas(json_path: str, raw_areas: list[object]) -> list[dict[str, object]] | None:
    """Parse area list and validate click points and match criteria."""
    gotmatch = False
    click_state = [False, False]
    parsed_areas: list[dict[str, object]] = []

    for raw in raw_areas:
        if not isinstance(raw, dict):
            continue
        parsed = _parse_single_area(raw, json_path, click_state)
        if parsed is None:
            return None
        if re.search(r"match|ocr", str(parsed["type"])):
            gotmatch = True
        parsed_areas.append(parsed)

    if not gotmatch:
        log.fctwarn(f"{json_path} missing match area")
        return None
    return parsed_areas


class Needle:
    """Needle descriptor and match area definition matching needle.pm."""

    def __new__(cls, *args: object, **kwargs: object) -> Needle | None:
        """Construct needle, returning None if file is broken or validation fails."""
        instance = super().__new__(cls)
        valid = instance._init(*args, **kwargs)
        return instance if valid else None

    def _resolve_json_path(
        self,
        jsonfile: str | Path | dict[str, object],
    ) -> tuple[str, dict[str, object] | None]:
        """Resolve absolute JSON path and relative needle file name."""
        if _needles_dir is None:
            raise RuntimeError(ERR_UNINITIALIZED)

        dir_str = str(_needles_dir)
        if isinstance(jsonfile, dict):
            json_data = jsonfile
            candidate = json_data.get("file") or str(Path(dir_str) / f"{json_data.get('name')}.json")
            json_path = str(candidate)
        else:
            json_data = None
            json_path = str(jsonfile)

        if json_path.startswith(dir_str):
            self.file = json_path[len(dir_str) + 1 :]
        elif (Path(dir_str) / json_path).is_file():
            self.file = json_path
            json_path = str(Path(dir_str) / json_path)
        else:
            msg = f"Needle {json_path} is not under needle directory {dir_str}"
            raise RuntimeError(msg)

        return json_path, json_data

    def _init(self, jsonfile: str | Path | dict[str, object]) -> bool:
        """Initialize needle fields and register tags, returning True on success."""
        json_path, json_data = self._resolve_json_path(jsonfile)

        if json_data is None:
            try:
                content = Path(json_path).read_text(encoding="utf-8")
                loaded = json.loads(content)
                json_data = loaded if isinstance(loaded, dict) else None
            except (json.JSONDecodeError, OSError) as err:
                log.fctwarn(f"broken json {json_path}: {err}")
                return False

        if not json_data:
            return False

        self.tags = [str(t) for t in (json_data.get("tags") or [])]
        raw_props = json_data.get("properties") or []
        self.properties: list[object] = raw_props if isinstance(raw_props, list) else []

        raw_areas = json_data.get("area") or []
        areas = _parse_areas(json_path, raw_areas if isinstance(raw_areas, list) else [])
        if areas is None:
            return False
        self.area = areas

        self.name = Path(json_path).stem
        png_name = json_data.get("png") or f"{self.name}.png"
        self.png = str(Path(json_path).parent / str(png_name))
        png_path = Path(self.png)
        if not png_path.is_file() or png_path.stat().st_size == 0:
            log.fctwarn(f"{self.png} is empty or not found")
            return False

        self.unregistered: str | None = None
        self.register()
        return True

    def register(self) -> None:
        """Register needle in global tags lookup."""
        seen: set[str] = set()
        for g in self.tags:
            if g in seen:
                log.diag(f"{self.name} contains {g} twice")
                continue
            seen.add(g)
            tags.setdefault(g, []).append(self)

    def unregister(self, reason: str | None = None) -> None:
        """Unregister needle from global tags index."""
        for g in self.tags:
            if g in tags:
                tags[g] = [n for n in tags[g] if n is not self]
                if not tags[g]:
                    del tags[g]
        if self.unregistered is None:
            self.unregistered = reason or "unknown reason"

    def has_tag(self, tag: str) -> bool:
        """Return True if needle contains specified tag."""
        return tag in self.tags

    def has_property(self, property_name: str) -> bool:
        """Return True if needle defines specified property."""
        for p in self.properties:
            if isinstance(p, dict) and p.get("name") == property_name:
                return True
            if p == property_name:
                return True
        return False

    def get_property_value(self, property_name: str) -> object:
        """Return value of defined property, or extract workaround ticket identifier."""
        for p in self.properties:
            if isinstance(p, dict) and p.get("name") == property_name:
                return p.get("value")
        if property_name == "workaround":
            match = re.search(r"\S+-(bsc|poo|bnc|boo)(\d+)-\S+", self.name)
            if match:
                return f"{match.group(1)}#{match.group(2)}"
        return None

    def _load_image(self, image_path: str) -> dict[str, object] | None:
        """Load image file and blank exclude areas."""
        image = core.Image.read(image_path)
        if not image:
            return None
        for area in self.area:
            if area.get("type") == "exclude":
                replace_image_rect(
                    image,
                    int(area["xpos"]),  # type: ignore[arg-type]
                    int(area["ypos"]),  # type: ignore[arg-type]
                    int(area["width"]),  # type: ignore[arg-type]
                    int(area["height"]),  # type: ignore[arg-type]
                )
        return {"image": image, "image_path": image_path}

    def _load_image_with_caching(self) -> core.Image | None:
        """Retrieve image from global cache or decode and store it."""
        global _image_cache_tick  # ruff: ignore[global-statement]
        item = _image_cache.get(self.png)
        if not item:
            new_item = self._load_image(self.png)
            if not new_item:
                return None
            _image_cache[self.png] = new_item
            item = new_item
        _image_cache_tick += 1
        item["last_use"] = _image_cache_tick
        res: object = item["image"]
        return res if isinstance(res, core.Image) else None

    def get_image(self, area: dict[str, object] | None = None) -> core.Image | None:
        """Return image or cropped area rectangle."""
        image = self._load_image_with_caching()
        if not image:
            return None
        if not area:
            return image
        if "img" not in area:
            area["img"] = copy_image_rect(
                image,
                int(area["xpos"]),  # type: ignore[arg-type]
                int(area["ypos"]),  # type: ignore[arg-type]
                int(area["width"]),  # type: ignore[arg-type]
                int(area["height"]),  # type: ignore[arg-type]
            )
        res: object = area.get("img")
        return res if isinstance(res, core.Image) else None

    def to_json(self) -> dict[str, object]:
        """Serialize needle attributes to dict matching Perl TO_JSON."""
        return {
            "tags": self.tags,
            "properties": self.properties,
            "area": self.area,
            "file": self.file,
            "png": self.png,
            "unregistered": self.unregistered,
            "name": self.name,
        }


def default_needles_dir() -> str:
    """Return default needles directory path based on PRODUCTDIR variable."""
    productdir = autoinst_vars.get_var("PRODUCTDIR")
    return f"{productdir}/needles"


def needles_dir() -> str | None:
    """Return active needles directory."""
    return _needles_dir


def set_needles_dir(directory: str | Path) -> None:
    """Set active needles directory."""
    global _needles_dir  # ruff: ignore[global-statement]
    _needles_dir = str(directory)


def checkout_git_refspec(
    directory: str | Path,
    refspec_var: str = "NEEDLES_GIT_REFSPEC",
) -> tuple[str | None, str | None]:
    """Check out git refspec in target directory and return remote url and commit hash."""
    dir_path = Path(directory)
    if not dir_path.is_dir():
        return None, None
    refspec = autoinst_vars.get_var(refspec_var)
    if refspec:
        log.diag(f"Checking out local git refspec '{refspec}' in '{dir_path}'")
        status, _ = osutils.run("git", "-C", str(dir_path), "checkout", "-q", str(refspec))
        if status != 0:
            msg = f"Failed to check out '{refspec}' in '{dir_path}'"
            raise RuntimeError(msg)

    git_dir = dir_path / ".git"
    fetch_head = dir_path / "FETCH_HEAD"
    if not git_dir.exists() and not fetch_head.exists():
        url: str | None = "UNKNOWN (no .git found)"
        git_hash: str | None = "UNKNOWN"
    else:
        status, hash_out = osutils.run("git", "-C", str(dir_path), "rev-parse", "HEAD")
        git_hash = hash_out.strip() if status == 0 else "UNKNOWN"
        status, remotes_out = osutils.run("git", "-C", str(dir_path), "remote")
        remotes = remotes_out.splitlines() if status == 0 else []
        if "origin" in remotes:
            status, url_out = osutils.run("git", "-C", str(dir_path), "remote", "get-url", "origin")
            url = url_out.strip() if status == 0 else "UNKNOWN (error on git remote call)"
        else:
            url = "UNKNOWN (origin remote not found)"

    log.diag(f"git hash in '{dir_path}': {git_hash}")
    log.diag(f"git url in '{dir_path}': \"{url}\"")
    return url, git_hash


def init(init_needles_dir: str | Path | None = None) -> str:
    """Scan and initialize all needles from target directory."""
    global _needles_dir  # ruff: ignore[global-statement]
    target_dir = init_needles_dir if init_needles_dir is not None else autoinst_vars.get_var("NEEDLES_DIR")
    if target_dir is None:
        target_dir = default_needles_dir()

    dir_str = str(target_dir)
    if not Path(dir_str).is_dir():
        if Path(dir_str).is_absolute():
            msg = f"Can't init needles from {dir_str}"
            raise RuntimeError(msg)
        casedir = autoinst_vars.get_var("CASEDIR")
        dir_str = str(Path(str(casedir or ""), dir_str))
        if not Path(dir_str).is_dir():
            msg = (
                f"Can't init needles from {target_dir}; If one doesn't specify NEEDLES_DIR, "
                f"the needles will be loaded from $PRODUCTDIR/needles firstly or {dir_str} "
                f"($CASEDIR + {target_dir}), check vars.json"
            )
            raise RuntimeError(msg)

    _needles_dir = dir_str
    url, git_hash = checkout_git_refspec(_needles_dir, "NEEDLES_GIT_REFSPEC")
    autoinst_vars.set_var("NEEDLES_GIT_URL", url)
    autoinst_vars.set_var("NEEDLES_GIT_HASH", git_hash)

    needles.clear()
    tags.clear()
    log.diag(f"init needles from {_needles_dir}")

    for root, _dirs, files in os.walk(_needles_dir, followlinks=True):
        for f in files:
            if f.endswith(".json"):
                full_path = Path(root) / f
                n = Needle(full_path)
                if n is not None:
                    needles[n.name] = n

    log.diag(f"loaded {len(needles)} needles")
    if cleanuphandler:
        cleanuphandler()
    return _needles_dir


def tags_search(wanted: str) -> list[Needle]:
    """Return needles matching space-separated tags."""
    wanted_tags = wanted.split()
    if not wanted_tags:
        return []
    first_tag = wanted_tags[0]
    candidates = tags.get(first_tag, [])
    if not candidates or len(wanted_tags) == 1:
        return list(candidates)

    results: list[Needle] = []
    for n in candidates:
        if all(n.has_tag(t) for t in wanted_tags[1:]):
            log.diag(f"adding {n.name}")
            results.append(n)
    return results


# Perl aliases
def needle_tags(wanted: str) -> list[Needle]:
    """Alias for tags_search."""
    return tags_search(wanted)


def all_needles() -> list[Needle]:
    """Return all loaded needles."""
    return list(needles.values())


def clean_image_cache(limit: int = 30) -> None:
    """Prune least-recently-used images until cache size reaches limit."""
    global _image_cache_tick  # ruff: ignore[global-statement]
    cache_items = list(_image_cache.values())
    cache_size = len(cache_items)
    to_delete = cache_size - limit
    if to_delete <= 0 or to_delete > cache_size:
        return

    sorted_items = sorted(cache_items, key=operator.itemgetter("last_use"))  # type: ignore[arg-type]
    min_last_use = _image_cache_tick if to_delete == cache_size else int(sorted_items[to_delete]["last_use"])  # type: ignore[arg-type]
    _image_cache_tick -= min_last_use

    for idx, item in enumerate(sorted_items):
        if idx < to_delete:
            del _image_cache[str(item["image_path"])]
        else:
            item["last_use"] = int(item["last_use"]) - min_last_use  # type: ignore[call-overload]


def image_cache_size() -> int:
    """Return number of cached images."""
    return len(_image_cache)
