# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Typed ctypes binding for the Rust tinycv image core.

The shared object is the S2a C ABI implemented by ``rust/os-autoinst-core``.
Only marshalling happens here; every operation and every pixel comes from the
Rust core, so this module cannot drift from it.
"""

from __future__ import annotations

import ctypes
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Self

REPOSITORY = Path(__file__).resolve().parents[2]
DEFAULT_LIBRARY = REPOSITORY / "rust/target/release/libos_autoinst_core.so"
COORDINATES = 2

_FUNCTIONS: dict[str, object] = {}


class _Vector(ctypes.Structure):
    _fields_ = [
        ("start", ctypes.c_void_p),
        ("finish", ctypes.c_void_p),
        ("end_of_storage", ctypes.c_void_p),
    ]


def library_path() -> Path:
    """Return the configured core library path."""
    return Path(os.environ.get("OS_AUTOINST_CORE_LIB", DEFAULT_LIBRARY))


def load(path: Path | None = None) -> ctypes.CDLL:
    """Load the core library and declare the C ABI signatures."""
    library = ctypes.CDLL(str(path or library_path()))
    signatures = {
        "_Z10image_readPKc": ([ctypes.c_char_p], ctypes.c_void_p),
        "_Z11image_writePK5ImagePKc": ([ctypes.c_void_p, ctypes.c_char_p], ctypes.c_bool),
        "_Z10image_xresP5Image": ([ctypes.c_void_p], ctypes.c_long),
        "_Z10image_yresP5Image": ([ctypes.c_void_p], ctypes.c_long),
        "_Z13image_destroyP5Image": ([ctypes.c_void_p], None),
        "_Z16image_similarityP5ImageS0_": ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_double),
        "_Z11image_scaleP5Imageii": ([ctypes.c_void_p, ctypes.c_int, ctypes.c_int], ctypes.c_void_p),
        "_Z12image_searchP5ImageS0_lllllRd": (
            [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_long,
                ctypes.c_long,
                ctypes.c_long,
                ctypes.c_long,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_double),
            ],
            _Vector,
        ),
    }
    for name, (argument_types, result_type) in signatures.items():
        function = getattr(library, name)
        function.argtypes = argument_types
        function.restype = result_type
        _FUNCTIONS[name] = function
    return library


def _call(name: str, *arguments: object) -> object:
    """Invoke a declared C ABI function."""
    return _FUNCTIONS[name](*arguments)  # type: ignore[operator]


_library = load()


@dataclass(frozen=True)
class Rect:
    """Region of a needle to look for, in needle coordinates."""

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Match:
    """Where the needle was found and how similar it is, in the 0..1 scale."""

    x: int
    y: int
    similarity: float


class Image:
    """Owned BGR image; the pointer belongs to the Rust core."""

    def __init__(self, pointer: int) -> None:
        """Wrap an existing core pointer."""
        if not pointer:
            message = "image pointer must not be null"
            raise ValueError(message)
        self._pointer = pointer

    @classmethod
    def read(cls, path: str | Path) -> Image | None:
        """Decode a PNG, PPM or JPEG file, or return None when it cannot be read."""
        pointer = _call("_Z10image_readPKc", os.fsencode(path))
        return None if not pointer else cls(pointer)  # type: ignore[arg-type]

    @property
    def pointer(self) -> int:
        """Underlying core pointer, for tests and interop."""
        return self._pointer

    @property
    def width(self) -> int:
        """Pixel width."""
        return int(_call("_Z10image_xresP5Image", self._pointer))  # type: ignore[arg-type]

    @property
    def height(self) -> int:
        """Pixel height."""
        return int(_call("_Z10image_yresP5Image", self._pointer))  # type: ignore[arg-type]

    def write(self, path: str | Path) -> bool:
        """Encode to PNG or PPM, chosen by extension."""
        return bool(_call("_Z11image_writePK5ImagePKc", self._pointer, os.fsencode(path)))

    def scale(self, width: int, height: int) -> Image:
        """Return a scaled copy with the Rust core's OpenCV-compatible filter."""
        return Image(_call("_Z11image_scaleP5Imageii", self._pointer, width, height))  # type: ignore[arg-type]

    def search(self, needle: Image, roi: Rect, margin: int = 0) -> Match | None:
        """Search ``needle`` in this image; None means the core rejected the input."""
        similarity = ctypes.c_double(0.0)
        found = _call(
            "_Z12image_searchP5ImageS0_lllllRd",
            self._pointer,
            needle._pointer,
            roi.x,
            roi.y,
            roi.width,
            roi.height,
            margin,
            ctypes.byref(similarity),
        )
        count = (found.finish - found.start) // ctypes.sizeof(ctypes.c_int) if found.start else 0  # type: ignore[attr-defined]
        if count < COORDINATES:
            return None
        values = ctypes.cast(found.start, ctypes.POINTER(ctypes.c_int))  # type: ignore[attr-defined]
        return Match(values[0], values[1], similarity.value)

    def ppm_data(self) -> bytes:
        """Return the image encoded as binary PPM."""
        with tempfile.NamedTemporaryFile(suffix=".ppm", delete=False) as handle:
            path = Path(handle.name)
        try:
            if not self.write(path):
                return b""
            return path.read_bytes()
        finally:
            path.unlink(missing_ok=True)

    def similarity(self, other: Image) -> int:
        """Return the tinycv similarity score against another image."""
        return int(_call("_Z16image_similarityP5ImageS0_", self._pointer, other._pointer))

    def close(self) -> None:
        """Release the core image; safe on a half-built or already closed object."""
        pointer = getattr(self, "_pointer", 0)
        if pointer:
            _call("_Z13image_destroyP5Image", pointer)
            self._pointer = 0

    def __enter__(self) -> Self:
        """Enter a context manager."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Release the image when the context ends."""
        self.close()

    def __del__(self) -> None:
        """Release the image when it is garbage collected."""
        self.close()
