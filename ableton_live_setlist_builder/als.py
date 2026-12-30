"""Low-level helpers for reading, checking and writing Ableton Live ``.als`` files.

An ``.als`` file is a gzip-compressed XML document.  This module deliberately uses
only the Python standard library so the merge engine can also run headlessly.
"""

from __future__ import annotations

import gzip
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MIN_LIVE_MAJOR = 11
SESSION_TRACK_TAGS = ("AudioTrack", "MidiTrack")
REGULAR_TRACK_TAGS = ("GroupTrack", "AudioTrack", "MidiTrack")
RETURN_TRACK_TAG = "ReturnTrack"
CLIP_TAGS = ("MidiClip", "AudioClip")


class AlsError(Exception):
    """A problem that should be shown directly to the user."""


@dataclass(frozen=True)
class LiveVersion:
    major: int
    schema: str
    creator: str

    @property
    def short(self) -> str:
        """Human-friendly version, e.g. ``12.3.2``."""
        return self.creator.replace("Ableton Live", "").strip() or self.creator


# ---------------------------------------------------------------------------
# Loading and inspecting
# ---------------------------------------------------------------------------


def parse_live_version(root: ET.Element) -> LiveVersion:
    creator = root.get("Creator", "") or ""
    schema = root.get("MinorVersion", "") or ""
    match = re.search(r"Ableton Live\s+(\d+)", creator)
    if match:
        major = int(match.group(1))
    else:
        match = re.match(r"(\d+)\.", schema)
        if not match:
            raise AlsError("Could not detect the Live version of this set.")
        major = int(match.group(1))
    if major < MIN_LIVE_MAJOR:
        raise AlsError(
            f"This set was saved with Ableton Live {major}. "
            f"Only Live {MIN_LIVE_MAJOR} and newer are supported — "
            "please open and save the set once in a current Live version."
        )
    return LiveVersion(major=major, schema=schema, creator=creator or f"Ableton Live {major}")


def load_als(path: str | os.PathLike[str]) -> tuple[ET.Element, LiveVersion]:
    """Read and parse an ``.als`` file and return ``(root, version)``."""
    source = Path(path).expanduser()
    if not source.exists():
        raise AlsError(f"File not found: {source}")
    if not source.is_file():
        raise AlsError(f"Not a file: {source}")
    if source.suffix.lower() != ".als":
        raise AlsError(f"Please choose an Ableton Live set file (.als): {source.name}")
    try:
        with gzip.open(source, "rb") as handle:
            raw = handle.read()
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile):
        raise AlsError(
            f"'{source.name}' could not be read. Is it a valid, undamaged "
            ".als file? With cloud storage (OneDrive, iCloud, Dropbox), please download "
            "the file fully to this device first."
        ) from None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise AlsError(f"'{source.name}' contains invalid XML ({exc}).") from None
    if root.tag != "Ableton" or root.find("LiveSet") is None:
        raise AlsError(f"'{source.name}' is not an Ableton Live set (LiveSet missing).")
    version = parse_live_version(root)
    validate_structure(root, label=source.name)
    return root, version


def live_set(root: ET.Element) -> ET.Element:
    element = root.find("LiveSet")
    if element is None:
        raise AlsError("The set contains no LiveSet section.")
    return element


def get_required(parent: ET.Element, path: str, label: str) -> ET.Element:
    element = parent.find(path)
    if element is None:
        raise AlsError(f"{label}: erwarteter Bereich '{path}' fehlt.")
    return element


def tracks_container(live: ET.Element) -> ET.Element:
    return get_required(live, "Tracks", "Liveset")


def scenes_container(live: ET.Element) -> ET.Element:
    return get_required(live, "Scenes", "Liveset")


def scene_elements(live: ET.Element) -> list[ET.Element]:
    return list(scenes_container(live).findall("Scene"))


def scene_ids(live: ET.Element) -> list[int]:
    ids: list[int] = []
    for scene in scene_elements(live):
        value = scene.get("Id")
        try:
            ids.append(int(value))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise AlsError("A scene has no valid Id.") from None
    return ids


def regular_tracks(live: ET.Element) -> list[ET.Element]:
    return [t for t in tracks_container(live) if t.tag in REGULAR_TRACK_TAGS]


def session_tracks(live: ET.Element) -> list[ET.Element]:
    return [t for t in tracks_container(live) if t.tag in SESSION_TRACK_TAGS]


def return_tracks(live: ET.Element) -> list[ET.Element]:
    return [t for t in tracks_container(live) if t.tag == RETURN_TRACK_TAG]


def element_track_id(track: ET.Element) -> int:
    try:
        return int(track.get("Id", ""))
    except ValueError:
        raise AlsError(f"Track '{track_name(track)}' has no valid Id.") from None


def track_name(track: ET.Element) -> str:
    """Displayed track name with sensible fallbacks."""
    for path in ("Name/EffectiveName", "Name/UserName"):
        element = track.find(path)
        if element is not None:
            value = element.get("Value", "") or ""
            if value.strip():
                return value
    return ""


def match_name(track: ET.Element) -> str:
    """Name used for mapping. Blank names are never mapped by name."""
    return track_name(track).strip()


def track_kind(track: ET.Element) -> str:
    return {
        "MidiTrack": "midi",
        "AudioTrack": "audio",
        "GroupTrack": "group",
        "ReturnTrack": "return",
    }.get(track.tag, "other")


def kind_label(track: ET.Element | str) -> str:
    kind = track_kind(track) if isinstance(track, ET.Element) else track
    return {"midi": "MIDI", "audio": "Audio", "group": "Group", "return": "Return"}.get(
        kind, kind
    )


def session_slots(track: ET.Element) -> list[ET.Element]:
    return list(track.findall("DeviceChain/MainSequencer/ClipSlotList/ClipSlot"))


def clip_slot_list(track: ET.Element) -> ET.Element | None:
    return track.find("DeviceChain/MainSequencer/ClipSlotList")


def freeze_slot_list(track: ET.Element) -> ET.Element | None:
    """The FreezeSequencer keeps a parallel slot list that Live requires in sync."""
    return track.find("DeviceChain/FreezeSequencer/ClipSlotList")


def freeze_slots(track: ET.Element) -> list[ET.Element]:
    container = freeze_slot_list(track)
    return list(container.findall("ClipSlot")) if container is not None else []


def group_slots(track: ET.Element) -> list[ET.Element]:
    return list(track.findall("Slots/GroupTrackSlot"))


def slot_clip(slot: ET.Element) -> ET.Element | None:
    value = slot.find("ClipSlot/Value")
    if value is None:
        return None
    for child in value:
        if child.tag in CLIP_TAGS:
            return child
    return None


def clip_count(track: ET.Element) -> int:
    return sum(1 for slot in session_slots(track) if slot_clip(slot) is not None)


def max_any_numeric_id(tree: ET.Element) -> int:
    """Highest non-negative number found in any ``Id`` attribute or ``PointeeId``."""
    highest = 0
    for element in tree.iter():
        for key, value in element.attrib.items():
            if key == "Id" or key == "PointeeId":
                try:
                    number = int(value)
                except (TypeError, ValueError):
                    continue
                highest = max(highest, number)
    return highest


# ---------------------------------------------------------------------------
# Structural validation
# ---------------------------------------------------------------------------


def _describe_track(track: ET.Element) -> str:
    name = track_name(track) or "ohne Namen"
    return f"{kind_label(track)} track '{name}'"


def validate_structure(root: ET.Element, label: str = "Liveset") -> None:
    """Check the invariants the merge engine relies on.

    Live keeps parallel lists: the scenes, the clip slots of every audio/MIDI
    track, and the group slots of every group track.  Their *position* defines
    which slot belongs to which scene, so their counts must match the scene
    count.  Their ``Id`` attributes, however, are not reliable: Live 12.4 can
    save perfectly valid sets where individual tracks carry stale slot Ids
    (e.g. 17/18/19 instead of 18/17/20).  Slot Ids are therefore not compared.
    """
    live = live_set(root)
    tracks = tracks_container(live)
    scenes = scene_elements(live)
    if not scenes:
        raise AlsError(f"{label}: the set contains no scenes.")
    try:
        s_ids = scene_ids(live)
    except AlsError as exc:
        raise AlsError(f"{label}: {exc}") from None
    if len(set(s_ids)) != len(s_ids):
        raise AlsError(f"{label}: scene Ids are not unique.")

    track_ids: set[int] = set()
    group_ids: set[int] = set()
    all_regular: list[ET.Element] = []
    for track in tracks:
        if track.tag not in (*REGULAR_TRACK_TAGS, RETURN_TRACK_TAG):
            raise AlsError(f"{label}: unknown track type '{track.tag}'.")
        tid = element_track_id(track)
        if tid in track_ids:
            raise AlsError(f"{label}: duplicate track Id {tid}.")
        track_ids.add(tid)
        if track.tag in REGULAR_TRACK_TAGS:
            all_regular.append(track)
        if track.tag == "GroupTrack":
            group_ids.add(tid)

    for track in all_regular:
        if track.tag in SESSION_TRACK_TAGS:
            slots = session_slots(track)
            for slot in slots:
                clip = slot_clip(slot)
                if clip is None:
                    continue
                expected = "MidiClip" if track.tag == "MidiTrack" else "AudioClip"
                if clip.tag != expected:
                    raise AlsError(
                        f"{label}: {_describe_track(track)} contains a {clip.tag} "
                        f"in a {track.tag} (expected: {expected})."
                    )
            if len(slots) != len(s_ids):
                raise AlsError(
                    f"{label}: {_describe_track(track)} has {len(slots)} clip slots, "
                    f"but the set has {len(s_ids)} scenes. "
                    "Please open and save the set in Ableton Live again."
                )
        else:  # GroupTrack
            g_slots = group_slots(track)
            if len(g_slots) != len(s_ids):
                raise AlsError(
                    f"{label}: {_describe_track(track)} has {len(g_slots)} group slots, "
                    f"but the set has {len(s_ids)} scenes. "
                    "Please open and save the set in Ableton Live again."
                )
        # Live keeps a parallel slot list in the FreezeSequencer.  For audio/MIDI
        # tracks its length must match the scene count (otherwise Live refuses to
        # open the set with "Slot count mismatch").  Group tracks either have no
        # slots there (older Live versions, count 0) or mirror the scene count
        # (Live 12.4+).
        f_list = freeze_slot_list(track)
        if f_list is not None:
            f_count = len(f_list.findall("ClipSlot"))
            valid_counts = (0, len(s_ids)) if track.tag == "GroupTrack" else (len(s_ids),)
            if f_count not in valid_counts:
                raise AlsError(
                    f"{label}: {_describe_track(track)} has {f_count} freeze clip slots, "
                    f"but the set has {len(s_ids)} scenes. "
                    "Please open and save the set in Ableton Live again."
                )

    sends_expected = len(return_tracks(live))
    for track in all_regular:
        gid_el = track.find("TrackGroupId")
        if gid_el is not None:
            try:
                gid = int(gid_el.get("Value", "-1"))
            except ValueError:
                gid = -2
            if gid not in (-1, *group_ids):
                raise AlsError(
                    f"{label}: {_describe_track(track)} refers to a missing group."
                )
        sends = track.find("DeviceChain/Mixer/Sends")
        holder_count = len(sends.findall("TrackSendHolder")) if sends is not None else 0
        if holder_count != sends_expected:
            raise AlsError(
                f"{label}: {_describe_track(track)} has {holder_count} sends, "
                f"but the set has {sends_expected} return tracks."
            )

    for aux_tag in ("MainTrack", "PreHearTrack", "MasterTrack"):
        aux = live.find(aux_tag)
        if aux is None:
            continue
        for container in aux.iter("ClipSlotList"):
            slot_count = len(container.findall("ClipSlot"))
            if slot_count and slot_count != len(s_ids):
                raise AlsError(
                    f"{label}: {aux_tag} has {slot_count} freeze clip slots, "
                    f"but the set has {len(s_ids)} scenes. "
                    "Please open and save the set in Ableton Live again."
                )

    _validate_group_order(tracks, label)


def _validate_group_order(tracks: ET.Element, label: str) -> None:
    """Groups must form contiguous pre-order blocks in the flat Tracks list.

    Live stores hierarchy only via ``TrackGroupId`` and expects every group to
    appear before its children, with all descendants directly following it (a
    nested group included).  A track pointing at a group outside the currently
    open block makes Live reject the set with "Track grouping corrupt".
    """
    open_groups: list[int] = []
    for track in tracks:
        if track.tag not in REGULAR_TRACK_TAGS:
            continue
        gid_el = track.find("TrackGroupId")
        try:
            gid = int(gid_el.get("Value", "-1")) if gid_el is not None else -1
        except ValueError:
            gid = -2

        if track.tag == "GroupTrack":
            if gid == -1:
                open_groups.clear()
            else:
                if gid not in open_groups:
                    raise AlsError(
                        f"{label}: {_describe_track(track)} is not contiguous "
                        "within its parent group (track grouping corrupt)."
                    )
                while open_groups and open_groups[-1] != gid:
                    open_groups.pop()
            open_groups.append(element_track_id(track))
        else:
            if gid == -1:
                open_groups.clear()
            else:
                if gid not in open_groups:
                    raise AlsError(
                        f"{label}: {_describe_track(track)} is not contiguous "
                        "within its group (track grouping corrupt)."
                    )
                while open_groups and open_groups[-1] != gid:
                    open_groups.pop()


# ---------------------------------------------------------------------------
# Public inspection
# ---------------------------------------------------------------------------


def inspect_als(path: str | os.PathLike[str]) -> dict:
    """Return a JSON-friendly summary for the GUI."""
    source = Path(path).expanduser().resolve()
    root, version = load_als(source)
    live = live_set(root)
    tracks = regular_tracks(live)
    returns = return_tracks(live)
    bpm = None
    for master_path in ("MasterTrack", "MainTrack"):
        tempo = live.find(f"{master_path}/DeviceChain/Mixer/Tempo/Manual")
        if tempo is not None:
            try:
                bpm = float(tempo.get("Value", ""))
            except ValueError:
                bpm = None
            break
    midi_clips = 0
    audio_clips = 0
    track_rows: list[dict] = []
    for track in tracks:
        slots = session_slots(track)
        m = a = 0
        for slot in slots:
            clip = slot_clip(slot)
            if clip is None:
                continue
            if clip.tag == "MidiClip":
                m += 1
            else:
                a += 1
        midi_clips += m
        audio_clips += a
        group_el = track.find("TrackGroupId")
        try:
            group_id = int(group_el.get("Value", "-1")) if group_el is not None else -1
        except (TypeError, ValueError):
            group_id = -1
        track_rows.append(
            {
                "id": element_track_id(track),
                "group_id": group_id,
                "name": track_name(track) or "Unnamed",
                "kind": track_kind(track),
                "kind_label": kind_label(track),
                "clips": m + a,
            }
        )
    return {
        "name": source.name,
        "path": str(source),
        "size_bytes": source.stat().st_size,
        "live_version": version.creator,
        "live_short": version.short,
        "live_major": version.major,
        "schema": version.schema,
        "bpm": bpm,
        "scene_count": len(scene_elements(live)),
        "track_count": len(tracks),
        "session_track_count": len(session_tracks(live)),
        "group_count": sum(1 for t in tracks if t.tag == "GroupTrack"),
        "return_count": len(returns),
        "clip_count": midi_clips + audio_clips,
        "midi_clip_count": midi_clips,
        "audio_clip_count": audio_clips,
        "tracks": track_rows,
        "return_names": [track_name(t) for t in returns],
    }


# ---------------------------------------------------------------------------
# Serialising, backups and atomic writes
# ---------------------------------------------------------------------------


def serialize_xml(root: ET.Element) -> bytes:
    """Serialise the XML tree with readable indentation and an XML declaration."""
    ET.indent(root, space="\t")
    body = ET.tostring(root, encoding="unicode", short_empty_elements=True)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n").encode("utf-8")


def make_backup(target: Path) -> Path:
    """Copy the untouched target into its ``Backup`` folder (or next to it)."""
    backup_dir = target.parent / "Backup"
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        backup_dir = target.parent
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{target.stem}_gigset-backup_{stamp}"
    candidate = backup_dir / f"{base}.als"
    counter = 2
    while candidate.exists():
        candidate = backup_dir / f"{base}-{counter}.als"
        counter += 1
    shutil.copy2(target, candidate)
    return candidate


def encode_als(root: ET.Element) -> bytes:
    """Serialise ``root`` and return the gzip-compressed ``.als`` bytes."""
    xml_bytes = serialize_xml(root)
    return gzip.compress(xml_bytes, compresslevel=6, mtime=0)


def write_als_atomic(target: Path, root: ET.Element | None = None, *, data: bytes | None = None) -> None:
    """Write gzip-compressed ``data`` (or encoded ``root``) to ``target`` atomically."""
    compressed = data if data is not None else encode_als(root)  # type: ignore[arg-type]
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(compressed)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            shutil.copymode(target, temp_path)
        except OSError:
            pass
        os.replace(temp_path, target)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
