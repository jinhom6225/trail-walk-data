"""Defensive GPX 1.1 reading: track points only.

Downloaded files are untrusted. defusedxml is not available, so bodies with
a DOCTYPE or ENTITY declaration, or any NUL byte (UTF-16/32 could hide one),
are refused before `xml.etree.ElementTree` sees them. Waypoints (`wpt`) are ignored: some
Durunubi files repeat every track point as a waypoint.

Only the first track (`trk`) with at least 2 points is used; its segments
join in order. Some Durunubi files carry a second `trk` that is the whole
course again, and joining tracks doubled the length. Route points
(`rte/rtept`) are read only when a file has no usable track.

kfs (산림청) GPX files come zipped (`gpx_from_zip`) and split a course into
several tracks in file order; `join_tracks` joins the ones that touch.
"""

from __future__ import annotations

import io
import math
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import List, Sequence, Tuple

from .config import KOREA_BOX, MAX_GPX_BYTES, MAX_UNZIPPED_BYTES, MAX_ZIP_BYTES, MAX_ZIP_MEMBERS
from .geometry import Point, haversine_m, path_length_m

_DECLARATION = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)


class GpxError(ValueError):
    """The file is not a usable GPX track. Messages are fixed words only."""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def refuse_declarations(data: bytes) -> None:
    if b"\x00" in data:
        # UTF-16/32 bodies could hide a DOCTYPE from this byte search.
        # Durunubi serves UTF-8, so any NUL byte is refused outright.
        raise GpxError("NUL bytes refused (UTF-8 only)")
    if _DECLARATION.search(data):
        raise GpxError("DOCTYPE/ENTITY refused")


def _point(element: ET.Element) -> Point:
    try:
        lat, lon = float(element.attrib["lat"]), float(element.attrib["lon"])
    except (KeyError, ValueError):
        raise GpxError("bad coordinate") from None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise GpxError("bad coordinate")
    south, west, north, east = KOREA_BOX
    if not (south <= lat <= north and west <= lon <= east):
        raise GpxError("point outside Korea")
    return (lat, lon)


def _root(data: bytes) -> ET.Element:
    if len(data) > MAX_GPX_BYTES:
        raise GpxError("file too large")
    refuse_declarations(data)
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise GpxError("not well-formed XML") from None
    except (ValueError, LookupError):
        # expat: multi-byte (EUC-KR) or unknown declared encodings.
        raise GpxError("unsupported XML encoding") from None
    if _local(root.tag) != "gpx":
        raise GpxError("not a GPX document")
    return root


def _children(element: ET.Element, name: str) -> List[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def parse_gpx_tracks(data: bytes) -> List[List[Point]]:
    """Every track's points (segments joined), in file order."""
    root = _root(data)
    return [
        [_point(point) for segment in _children(trk, "trkseg") for point in _children(segment, "trkpt")]
        for trk in _children(root, "trk")
    ]


def parse_gpx(data: bytes) -> List[Point]:
    """The course line: the first track with 2+ points, else the first route."""
    for track in parse_gpx_tracks(data):
        if len(track) >= 2:
            return track
    for route in _children(_root(data), "rte"):
        points = [_point(point) for point in _children(route, "rtept")]
        if len(points) >= 2:
            return points
    raise GpxError("fewer than 2 track points")


# Everything zipfile may raise on a hostile or broken archive.
_ZIP_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, OSError,
               RuntimeError, NotImplementedError, ValueError, KeyError)


def _single_gpx_member(archive: zipfile.ZipFile) -> zipfile.ZipInfo:
    members = archive.infolist()
    if len(members) > MAX_ZIP_MEMBERS:
        raise GpxError("too many zip members")
    if sum(member.file_size for member in members) > MAX_UNZIPPED_BYTES:
        raise GpxError("zip too large when unpacked")
    # Names are mis-encoded in the real files, so only the extension counts.
    gpx = [m for m in members if not m.is_dir() and m.filename.lower().endswith(".gpx")]
    if len(gpx) != 1:
        raise GpxError("zip needs exactly one .gpx member")
    if gpx[0].file_size > MAX_GPX_BYTES:
        raise GpxError("file too large")
    if gpx[0].compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        # bzip2/lzma decompressors are not size-bounded on older Pythons.
        raise GpxError("unsupported zip compression")
    return gpx[0]


def gpx_from_zip(data: bytes) -> bytes:
    """The single `.gpx` member of a downloaded zip (other members such as
    the xlsx are ignored, nothing is written to disk). Sizes are capped
    before and while unpacking; member names never appear in errors."""
    if len(data) > MAX_ZIP_BYTES:
        raise GpxError("zip too large")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            member = _single_gpx_member(archive)
            with archive.open(member) as file:
                body = file.read(MAX_GPX_BYTES + 1)
    except GpxError:
        raise
    except _ZIP_ERRORS:
        raise GpxError("not a usable zip") from None
    if len(body) > MAX_GPX_BYTES:
        raise GpxError("file too large")
    return body


def join_tracks(tracks: Sequence[Sequence[Point]], max_gap_m: float) -> Tuple[List[Point], int]:
    """The longest chain of consecutive tracks (2+ points each, file order)
    where each next track starts within `max_gap_m` of the previous end, and
    how many tracks it joins. Tracks are never reversed or reordered."""
    usable = [list(track) for track in tracks if len(track) >= 2]
    if not usable:
        raise GpxError("fewer than 2 track points")
    chains: List[Tuple[List[Point], int]] = []
    points, count = usable[0], 1
    for track in usable[1:]:
        if haversine_m(points[-1], track[0]) <= max_gap_m:
            points, count = points + track, count + 1
        else:
            chains.append((points, count))
            points, count = track, 1
    chains.append((points, count))
    return max(chains, key=lambda chain: path_length_m(chain[0]))
