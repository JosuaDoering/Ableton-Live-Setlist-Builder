"""Merge Session-View scenes from several library sets into one gig set.

The merge works directly on the decompressed ``.als`` XML:

* all scenes of each library set are appended to the target's scene list,
* every library track is mapped to an existing target track with the same name
  and type, or created as a new track (including its instrument/effects/mixer),
* each scene's clip is placed into the matching destination slot,
* all Ableton Live pointee Ids of newly created tracks and scenes are freshly allocated,
* clip automation on mapped tracks is re-pointed by parameter path where possible,
* sends of new tracks are matched to the target's return tracks by name.

The original target file is never modified in place without a backup, and all
validation happens before a single byte is written.
"""

from __future__ import annotations

import copy
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .als import (
    REGULAR_TRACK_TAGS,
    SESSION_TRACK_TAGS,
    AlsError,
    LiveVersion,
    clip_count,
    clip_slot_list,
    element_track_id,
    encode_als,
    freeze_slot_list,
    freeze_slots,
    group_slots,
    kind_label,
    live_set,
    load_als,
    make_backup,
    match_name,
    max_any_numeric_id,
    regular_tracks,
    return_tracks,
    scene_elements,
    scene_ids,
    scenes_container,
    session_slots,
    slot_clip,
    track_kind,
    track_name,
    tracks_container,
    validate_structure,
    write_als_atomic,
)

MIN_SEND = "0.0003162277571"
_TRACK_REF_RE = re.compile(r"Track\.(\d+)")

MAX_TRANSPOSE = 12
MIN_PITCH_COARSE = -48
MAX_PITCH_COARSE = 48

# Track-name rules (case-insensitive substrings).  "drum" also covers "Drums".
TRANSPOSE_EXCLUDE_TERMS = ("loop", "drum", "percussion")
COMPLEX_PRO_TERMS = ("bgv", "vocal", "vox", "choir", "alto", "sopran")
# Timecode audio must never be warped or pitch-shifted, or LTC sync breaks.
TIMECODE_TERMS = ("ltc", "timecode")

# Ableton Live's WarpMode enum: 4 = Complex, 6 = Complex Pro (5 is Rex/legacy).
WARP_MODE_COMPLEX = 4
WARP_MODE_COMPLEX_PRO = 6


# ---------------------------------------------------------------------------
# Small data containers
# ---------------------------------------------------------------------------


class _IdAllocator:
    def __init__(self, next_id: int) -> None:
        self.next = max(1, next_id)

    def allocate(self) -> int:
        value = self.next
        self.next += 1
        return value


@dataclass
class _SourceDoc:
    path: Path
    root: ET.Element
    version: LiveVersion
    transpose: int = 0
    groove_map: dict[int, int] = field(default_factory=dict)
    track_map: dict[int, int] = field(default_factory=dict)
    exclude_tracks: set[int] = field(default_factory=set)

    @property
    def live(self) -> ET.Element:
        return live_set(self.root)


@dataclass
class _TrackPlan:
    src_track: ET.Element
    src_id: int
    name: str
    kind: str
    action: str  # "mapped" | "created"
    dst_id: int
    dst_track: ET.Element | None = None
    dst_name: str = ""
    dst_group_id: int = -1
    note: str | None = None
    row: dict = field(default_factory=dict)


@dataclass
class _CopyStats:
    dropped_clip_envelopes: int = 0
    pruned_envelopes: int = 0
    dropped_sends: list[str] = field(default_factory=list)
    routing_fallbacks: int = 0
    relinked_samples: set[str] = field(default_factory=set)
    missing_samples: set[str] = field(default_factory=set)
    warped_audio_clips: int = 0
    clamped_pitches: int = 0
    clamped_midi_notes: int = 0


def _max_lom_id(tree: ET.Element) -> int:
    highest = 0
    for element in tree.iter("LomId"):
        try:
            value = int(element.get("Value", "0"))
        except (TypeError, ValueError):
            continue
        highest = max(highest, value)
    return highest


def _remap_lom_ids(
    element: ET.Element, allocator: _IdAllocator, *, remap_zero: bool = False
) -> None:
    """Give LOM ids in copied content fresh, globally unique values.

    ``LomId`` is the Ableton Live Object Model handle and is independent of the
    ``NextPointeeId`` sequence.  Copying scenes/clips/tracks from a library set
    without remapping would duplicate handles that already exist in the gig set
    (and across library sets); Live can then resolve a scene or clip to the
    wrong object and crash while editing scenes.

    Equal old ids inside the copied element are mapped to the same new id so
    internal references (e.g. Max device ``MxDIdRef`` elements) stay paired.
    ``remap_zero`` is used for scenes: Live needs a real handle for every scene,
    and library sets can contain scenes saved with ``LomId`` 0.
    """
    mapping: dict[int, int] = {}
    for lom in element.iter("LomId"):
        try:
            value = int(lom.get("Value", "0"))
        except (TypeError, ValueError):
            continue
        if value <= 0 and not remap_zero:
            continue
        if value not in mapping:
            mapping[value] = allocator.allocate()
        lom.set("Value", str(mapping[value]))


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def merge_sets(
    target: str | os.PathLike[str],
    sources: list[str | os.PathLike[str]] | tuple[str | os.PathLike[str], ...],
    *,
    transpose: int | Sequence[int | None] | None = None,
    position: str = "end",
    apply: bool = True,
    backup: bool = True,
    track_map: Mapping[str, Mapping[int | str, int | str]] | None = None,
    exclude_tracks: Mapping[str, Sequence[int | str]] | None = None,
) -> dict:
    """Insert all scenes of ``sources`` into ``target`` (in source order).

    ``position`` controls where the imported songs are placed: ``"end"`` appends
    them after the target scenes, ``"start"`` inserts them before the target
    scenes.  ``transpose`` is either one semitone value for all sources, or one
    value per source in the same order (``None`` = 0, no transposition).  Allowed
    range: -12 … +12 semitones.  Audio clips are always warped (Complex Pro for
    vocal tracks, Complex otherwise); non-excluded tracks are pitch-shifted by
    their source's value.

    Returns a JSON-friendly report.  Raises :class:`AlsError` for any problem;
    in that case the target is left untouched.
    """
    if not sources:
        raise AlsError("Please select at least one source set.")
    position = str(position or "").strip().lower()
    if position not in ("end", "start"):
        raise AlsError("Invalid insert position. Allowed: start or end.")
    target_path = _existing_als_path(target, "Target set")
    source_paths = [_existing_als_path(p, "Source set") for p in sources]

    seen_sources: set[Path] = set()
    for path in source_paths:
        if path == target_path:
            raise AlsError(
                f"'{path.name}' is selected as both source and target. "
                "Please choose a different target set."
            )
        if path in seen_sources:
            raise AlsError(f"'{path.name}' is selected as a source more than once.")
        seen_sources.add(path)

    transpose_values = _normalize_transpose_values(len(source_paths), transpose)
    manual_maps = _normalize_track_map(track_map, source_paths)
    excluded_maps = _normalize_exclude_tracks(exclude_tracks, source_paths)

    target_root, target_version = load_als(target_path)
    target_live = live_set(target_root)

    source_docs: list[_SourceDoc] = []
    for path, semitones in zip(source_paths, transpose_values):
        root, version = load_als(path)
        if version.major != target_version.major:
            raise AlsError(
                f"'{path.name}' was saved with {version.creator}, the target set with "
                f"{target_version.creator}. Please open and save all sets with the same "
                "Live major version."
            )
        source_docs.append(
            _SourceDoc(
                path=path,
                root=root,
                version=version,
                transpose=semitones,
                track_map=manual_maps.get(path, {}),
                exclude_tracks=excluded_maps.get(path, set()),
            )
        )

    target_tracks = regular_tracks(target_live)
    target_returns = return_tracks(target_live)
    target_scene_ids = scene_ids(target_live)

    # Start above every Id in the target *and* the sources (including clip-local
    # Ids, which are not pointees but would confuse simple Id-max validators).
    highest = max_any_numeric_id(target_root)
    for doc in source_docs:
        highest = max(highest, max_any_numeric_id(doc.root))
    next_el = target_live.find("NextPointeeId")
    next_value = 1
    if next_el is not None:
        try:
            next_value = int(next_el.get("Value", "1"))
        except ValueError:
            next_value = 1
    allocator = _IdAllocator(max(highest + 1, next_value))
    if next_el is None:
        next_el = ET.Element("NextPointeeId")
        target_live.insert(0, next_el)

    # LOM ids use their own counter (independent of NextPointeeId).
    highest_lom = _max_lom_id(target_root)
    for doc in source_docs:
        highest_lom = max(highest_lom, _max_lom_id(doc.root))
    lom_allocator = _IdAllocator(highest_lom + 1)

    report: dict = {
        "target": str(target_path),
        "target_name": target_path.name,
        "position": position,
        "written": False,
        "backup_path": None,
        "summary": {
            "sources": len(source_docs),
            "scenes_added": 0,
            "clips_added": 0,
            "midi_clips_added": 0,
            "audio_clips_added": 0,
            "tracks_created": 0,
            "tracks_mapped": 0,
            "groups_created": 0,
            "groups_mapped": 0,
            "warped_audio_clips": 0,
            "transposed_clips": 0,
            "separator_scenes_added": 0,
            "target_scenes_before": len(target_scene_ids),
            "target_scenes_after": len(target_scene_ids),
            "target_tracks_before": len(target_tracks),
            "target_tracks_after": len(target_tracks),
        },
        "sets": [],
        "warnings": [],
        "target_tracks": [
            {
                "id": element_track_id(track),
                "name": track_name(track) or "Unnamed",
                "kind": track_kind(track),
                "kind_label": kind_label(track),
            }
            for track in target_tracks
        ],
    }

    prefix_count = 0
    for doc in source_docs:
        current_scene_ids = scene_ids(target_live)
        if position == "start":
            insert_at = prefix_count
        else:
            insert_at = len(current_scene_ids)
        before_scene_ids = current_scene_ids[:insert_at]
        after_scene_ids = current_scene_ids[insert_at:]
        previous_count = len(current_scene_ids)
        doc.groove_map = _sync_source_grooves(doc, target_live, lom_allocator)
        _merge_one_source(
            doc,
            target_live,
            target_version,
            target_returns,
            before_scene_ids,
            after_scene_ids,
            insert_at,
            allocator,
            lom_allocator,
            report,
            target_path.parent,
        )
        added_count = len(scene_elements(target_live)) - previous_count
        if position == "start":
            prefix_count += added_count

    next_el.set("Value", str(allocator.next))

    # Make the scene/slot relationship canonical across the whole target: the
    # wrapper Id at position N must equal the scene Id at position N for main,
    # group and freeze slots.  This also repairs stale Ids of older target sets.
    _normalize_slot_ids(target_live)

    # Everything is still in memory.  Refuse to save a structurally broken set.
    validate_structure(target_root, label=f"Result '{target_path.name}'")
    _validate_slot_ids(target_live)
    _validate_global_ids(target_live)
    _validate_pointee_references(target_live)
    if allocator.next <= max_any_numeric_id(target_live):
        raise AlsError(
            "Internal error: NextPointeeId is not above the highest allocated Id. "
            "Nothing was saved."
        )

    summary = report["summary"]
    summary["target_scenes_after"] = len(scene_elements(target_live))
    summary["target_tracks_after"] = len(regular_tracks(target_live))

    if not apply:
        return report

    try:
        compressed = encode_als(target_root)
    except Exception as exc:  # pragma: no cover - only on pathological XML
        raise AlsError(
            f"The result could not be serialized ({exc}). Nothing was saved."
        ) from None

    if backup:
        try:
            report["backup_path"] = str(make_backup(target_path))
        except OSError as exc:
            raise AlsError(
                f"The target set backup could not be created ({exc}). "
                "Nothing was changed."
            ) from None

    try:
        write_als_atomic(target_path, data=compressed)
    except OSError as exc:
        hint = (
            f" The unchanged original is in the backup: {report['backup_path']}."
            if report.get("backup_path")
            else " The original was not changed."
        )
        raise AlsError(f"The target set could not be saved ({exc}).{hint}") from None
    report["written"] = True
    return report


def _normalize_track_map(
    raw: Mapping[str, Mapping[int | str, int | str]] | None,
    source_paths: list[Path],
) -> dict[Path, dict[int, int]]:
    if not raw:
        return {}
    if not isinstance(raw, Mapping):
        raise AlsError("Invalid manual track mapping.")
    known = set(source_paths)
    result: dict[Path, dict[int, int]] = {}
    for raw_path, entries in raw.items():
        try:
            path = Path(str(raw_path)).expanduser().resolve()
        except OSError:
            path = Path(str(raw_path)).expanduser()
        if path not in known:
            raise AlsError(
                f"Manual track mapping refers to a set that was not selected: {raw_path}"
            )
        if not isinstance(entries, Mapping):
            raise AlsError("Invalid manual track mapping.")
        mapping: dict[int, int] = {}
        for raw_src, raw_dst in entries.items():
            if isinstance(raw_src, bool) or isinstance(raw_dst, bool):
                raise AlsError("Invalid manual track mapping.")
            try:
                src_id = int(raw_src)
                dst_id = int(raw_dst)
            except (TypeError, ValueError):
                raise AlsError("Invalid manual track mapping.") from None
            mapping[src_id] = dst_id
        result[path] = mapping
    return result


def _normalize_exclude_tracks(
    raw: Mapping[str, Sequence[int | str]] | None,
    source_paths: list[Path],
) -> dict[Path, set[int]]:
    if not raw:
        return {}
    if not isinstance(raw, Mapping):
        raise AlsError("Invalid track selection.")
    known = set(source_paths)
    result: dict[Path, set[int]] = {}
    for raw_path, entries in raw.items():
        try:
            path = Path(str(raw_path)).expanduser().resolve()
        except OSError:
            path = Path(str(raw_path)).expanduser()
        if path not in known:
            raise AlsError(
                f"Track selection refers to a set that was not selected: {raw_path}"
            )
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
            raise AlsError("Invalid track selection.")
        excluded: set[int] = set()
        for raw_id in entries:
            if isinstance(raw_id, bool):
                raise AlsError("Invalid track selection.")
            try:
                excluded.add(int(raw_id))
            except (TypeError, ValueError):
                raise AlsError("Invalid track selection.") from None
        result[path] = excluded
    return result


def _normalize_transpose_values(
    source_count: int, transpose: int | Sequence[int | None] | None
) -> list[int]:
    if transpose is None:
        values: list[object] = [0] * source_count
    elif isinstance(transpose, bool):
        raise AlsError("Invalid transposition value.")
    elif isinstance(transpose, int):
        values = [transpose] * source_count
    elif isinstance(transpose, Sequence) and not isinstance(transpose, (str, bytes)):
        values = list(transpose)
        if len(values) != source_count:
            raise AlsError(
                "Exactly one transposition value is required per source set "
                f"({source_count} sets, {len(values)} values)."
            )
    else:
        raise AlsError("Invalid transposition value.")

    result: list[int] = []
    for value in values:
        if value is None:
            result.append(0)
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise AlsError("The transposition must be a whole number of semitones.")
        if value < -MAX_TRANSPOSE or value > MAX_TRANSPOSE:
            raise AlsError(
                f"The transposition must be between -{MAX_TRANSPOSE} and +{MAX_TRANSPOSE} "
                "semitones."
            )
        result.append(value)
    return result


def _is_timecode_track(track_name: str) -> bool:
    lowered = track_name.casefold()
    return any(term in lowered for term in TIMECODE_TERMS)


def _is_transpose_excluded(track_name: str) -> bool:
    if _is_timecode_track(track_name):
        return True
    lowered = track_name.casefold()
    return any(term in lowered for term in TRANSPOSE_EXCLUDE_TERMS)


def _warp_mode_for_track(track_name: str) -> tuple[str, int]:
    lowered = track_name.casefold()
    if any(term in lowered for term in COMPLEX_PRO_TERMS):
        return "Complex Pro", WARP_MODE_COMPLEX_PRO
    return "Complex", WARP_MODE_COMPLEX


def _append_scene_transpose(scene: ET.Element, semitones: int) -> None:
    name_el = scene.find("Name")
    if name_el is None:
        name_el = ET.SubElement(scene, "Name")
    base = (name_el.get("Value") or "").strip()
    suffix = f"{semitones:+d}"
    name_el.set("Value", f"{base} {suffix}" if base else suffix)


def _existing_als_path(value: str | os.PathLike[str], label: str) -> Path:
    path = Path(value).expanduser()
    try:
        path = path.resolve(strict=True)
    except OSError:
        raise AlsError(f"{label} not found: {value}") from None
    if not path.is_file():
        raise AlsError(f"{label} is not a file: {path}")
    if path.suffix.lower() != ".als":
        raise AlsError(f"{label} must be a .als file: {path.name}")
    return path


# ---------------------------------------------------------------------------
# Groove pool
# ---------------------------------------------------------------------------


def _sync_source_grooves(
    doc: _SourceDoc, target_live: ET.Element, lom_allocator: _IdAllocator
) -> dict[int, int]:
    """Copy referenced source grooves into the target and map their ids.

    Clips refer to GroovePool entries by ``GrooveSettings/GrooveId``.  Copying a
    clip without its groove makes Live reject the set with "GroovePool corrupted".
    Each copied source groove gets a fresh id so it cannot collide with existing
    target grooves.
    """
    referenced: set[int] = set()
    for clip in doc.root.iter():
        if clip.tag not in ("MidiClip", "AudioClip"):
            continue
        groove_id = clip.find("GrooveSettings/GrooveId")
        if groove_id is None:
            continue
        try:
            value = int(groove_id.get("Value", "-1"))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            referenced.add(value)
    if not referenced:
        return {}

    src_pool = doc.live.find("GroovePool")
    source_grooves: dict[int, ET.Element] = {}
    if src_pool is not None:
        for groove in src_pool.findall("Grooves/Groove"):
            try:
                source_grooves[int(groove.get("Id", ""))] = groove
            except (TypeError, ValueError):
                continue

    target_pool = target_live.find("GroovePool")
    if target_pool is None:
        target_pool = ET.SubElement(target_live, "GroovePool")
        ET.SubElement(target_pool, "LomId", {"Value": "0"})
        ET.SubElement(target_pool, "Grooves")
        ET.SubElement(target_pool, "DefaultGrooveId", {"Value": "-1"})
        ET.SubElement(target_pool, "GroovesListWrapper", {"LomId": "0"})
    grooves_el = target_pool.find("Grooves")
    if grooves_el is None:
        grooves_el = ET.SubElement(target_pool, "Grooves")

    existing_ids: set[int] = set()
    for groove in grooves_el.findall("Groove"):
        try:
            existing_ids.add(int(groove.get("Id", "")))
        except (TypeError, ValueError):
            continue
    next_id = max(existing_ids) + 1 if existing_ids else 1

    mapping: dict[int, int] = {}
    for src_id in sorted(referenced):
        source_groove = source_grooves.get(src_id)
        if source_groove is None:
            mapping[src_id] = -1
            continue
        new_id = next_id
        next_id += 1
        groove = copy.deepcopy(source_groove)
        groove.set("Id", str(new_id))
        _remap_lom_ids(groove, lom_allocator)
        grooves_el.append(groove)
        existing_ids.add(new_id)
        mapping[src_id] = new_id
    return mapping


def _remap_groove_ids(element: ET.Element, mapping: dict[int, int]) -> None:
    if not mapping:
        return
    for clip in element.iter():
        if clip.tag not in ("MidiClip", "AudioClip"):
            continue
        groove_id = clip.find("GrooveSettings/GrooveId")
        if groove_id is None:
            continue
        try:
            old = int(groove_id.get("Value", "-1"))
        except (TypeError, ValueError):
            continue
        if old in mapping:
            groove_id.set("Value", str(mapping[old]))


# ---------------------------------------------------------------------------
# Merging one library set
# ---------------------------------------------------------------------------


def _merge_one_source(
    doc: _SourceDoc,
    target_live: ET.Element,
    target_version: LiveVersion,
    target_returns: list[ET.Element],
    before_scene_ids: list[int],
    after_scene_ids: list[int],
    insert_at: int,
    allocator: _IdAllocator,
    lom_allocator: _IdAllocator,
    report: dict,
    target_dir: Path,
) -> None:
    src_live = doc.live
    all_regular = regular_tracks(src_live)
    known_track_ids = {element_track_id(track) for track in all_regular}
    unknown = doc.exclude_tracks - known_track_ids
    if unknown:
        raise AlsError(
            f"Track selection for '{doc.path.name}' refers to an unknown track Id."
        )
    excluded = set(doc.exclude_tracks)
    if excluded:
        changed = True
        while changed:
            changed = False
            for track in all_regular:
                track_id = element_track_id(track)
                if _raw_group_id(track) in excluded and track_id not in excluded:
                    excluded.add(track_id)
                    changed = True
    src_regular = [t for t in all_regular if element_track_id(t) not in excluded]
    src_scenes = scene_elements(src_live)
    src_returns = return_tracks(src_live)
    target_regular = regular_tracks(target_live)

    set_report: dict = {
        "name": doc.path.name,
        "path": str(doc.path),
        "live_version": doc.version.creator,
        "transpose": doc.transpose,
        "scenes_added": len(src_scenes),
        "clips_added": 0,
        "midi_clips_added": 0,
        "audio_clips_added": 0,
        "warped_audio_clips": 0,
        "transposed_clips": 0,
        "transposed_audio_clips": 0,
        "transposed_midi_clips": 0,
        "transpose_excluded_tracks": [],
        "excluded_tracks": [
            track_name(track) or "Unnamed"
            for track in all_regular
            if element_track_id(track) in excluded
        ],
        "tracks": [],
        "warnings": [],
        "notes": [],
        "dropped_clip_envelopes": 0,
        "dropped_sends": [],
        "relinked_samples": 0,
        "missing_samples": [],
    }
    report["sets"].append(set_report)

    if doc.version.schema != target_version.schema:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}' was saved with {doc.version.creator}, the target with "
            f"{target_version.creator}. Merging is possible; if the sets were saved with "
            "different Live versions, please check the result after opening.",
        )

    # 1. Decide which source track maps onto which destination track.
    plans, _group_dst_ids = _plan_tracks(
        src_regular, target_regular, allocator, doc.track_map
    )

    # 2. Allocate the new scene Ids and append copied Scene elements.  Every
    #    imported song is followed by one empty separator scene, so there is
    #    always exactly one empty scene between two imported songs (even across
    #    separate merge runs; the previous separator becomes that gap).
    scene_template = scene_elements(target_live)[-1]
    new_scene_ids = [allocator.allocate() for _ in src_scenes]
    separator_id = allocator.allocate()
    dst_scenes = scenes_container(target_live)
    for offset, (src_scene, scene_id) in enumerate(zip(src_scenes, new_scene_ids)):
        scene = copy.deepcopy(src_scene)
        scene.set("Id", str(scene_id))
        if offset == 0 and doc.transpose:
            _append_scene_transpose(scene, doc.transpose)
        _remap_lom_ids(scene, lom_allocator, remap_zero=True)
        dst_scenes.insert(insert_at + offset, scene)
    separator = _make_separator_scene(scene_template, separator_id)
    _remap_lom_ids(separator, lom_allocator, remap_zero=True)
    dst_scenes.insert(insert_at + len(src_scenes), separator)
    new_scene_ids.append(separator_id)
    set_report["scenes_added"] = len(new_scene_ids)
    set_report["song_scenes_added"] = len(src_scenes)
    set_report["separator_scenes_added"] = 1
    report["summary"]["scenes_added"] += len(new_scene_ids)
    report["summary"]["separator_scenes_added"] += 1

    stats = _CopyStats()

    # 3. Existing target tracks get empty slots for the new scenes.  Mapped
    #    audio/MIDI tracks are skipped here because they receive cloned wrappers.
    mapped_session_targets = {
        id(plan.dst_track)
        for plan in plans
        if plan.action == "mapped" and plan.kind in ("midi", "audio") and plan.dst_track is not None
    }
    for track in target_regular:
        if id(track) in mapped_session_targets:
            continue
        _insert_empty_slots(track, new_scene_ids, insert_at)
    _insert_empty_slots_to_aux_tracks(target_live, new_scene_ids, insert_at)

    # 4. Build/mapped tracks and clips in source order.
    new_track_elements: list[ET.Element] = []
    new_track_plans: list[_TrackPlan] = []
    for plan in plans:
        plan.row = {
            "source_id": plan.src_id,
            "source_name": plan.name or "Unnamed",
            "source_type": kind_label(plan.src_track),
            "source_kind": plan.kind,
            "action": plan.action,
            "target_name": plan.dst_name or "Unnamed",
            "target_id": plan.dst_id,
            "clips_copied": 0,
            "source_clips": clip_count(plan.src_track) if plan.kind in ("midi", "audio") else 0,
            "transpose": "none",
            "transposed_clips": 0,
            "warp_mode": None,
        }
        if plan.note:
            plan.row["note"] = plan.note
        set_report["tracks"].append(plan.row)
        row_stats = _new_row_stats(plan.src_track)

        if plan.action == "created":
            clone, clips = _build_created_track(
                plan,
                doc,
                plans,
                target_live,
                target_version,
                target_regular,
                target_returns,
                src_returns,
                before_scene_ids,
                new_scene_ids,
                after_scene_ids,
                allocator,
                lom_allocator,
                stats,
                set_report,
                report,
                row_stats,
                target_dir,
            )
            new_track_elements.append(clone)
            new_track_plans.append(plan)
            plan.row["clips_copied"] = clips
            set_report["tracks"][-1] = plan.row
            report["summary"]["tracks_created"] += 1
            if plan.kind == "group":
                report["summary"]["groups_created"] += 1
        else:
            report["summary"]["tracks_mapped"] += 1
            if plan.kind == "group":
                report["summary"]["groups_mapped"] += 1
            if plan.kind in ("midi", "audio") and plan.dst_track is not None:
                clips = _append_mapped_clips(
                    plan.dst_track,
                    plan.src_track,
                    new_scene_ids,
                    insert_at,
                    doc,
                    stats,
                    row_stats,
                    lom_allocator,
                    target_dir,
                )
                plan.row["clips_copied"] = clips
                set_report["tracks"][-1] = plan.row

        # Accumulate clip, transpose and warp counters.
        plan.row.update(row_stats)
        row = plan.row
        set_report["clips_added"] += row["clips_copied"]
        report["summary"]["clips_added"] += row["clips_copied"]
        set_report["transposed_clips"] += row["transposed_clips"]
        report["summary"]["transposed_clips"] += row["transposed_clips"]
        # A source slot can only contain one clip type because the track type is fixed.
        if plan.kind == "midi":
            set_report["midi_clips_added"] += row["clips_copied"]
            report["summary"]["midi_clips_added"] += row["clips_copied"]
            set_report["transposed_midi_clips"] += row["transposed_clips"]
        elif plan.kind == "audio":
            set_report["audio_clips_added"] += row["clips_copied"]
            report["summary"]["audio_clips_added"] += row["clips_copied"]
            set_report["transposed_audio_clips"] += row["transposed_clips"]
        if (
            plan.kind in ("audio", "midi")
            and row["transpose"] == "excluded"
            and plan.name not in set_report["transpose_excluded_tracks"]
        ):
            set_report["transpose_excluded_tracks"].append(plan.name)

    # 5. Insert new tracks.  Ungrouped tracks and top-level groups go to the end
    #    of the regular track list (before returns).  New children of an existing
    #    group must be inserted at the end of that group's contiguous block,
    #    otherwise Live rejects the set with "Track grouping corrupt".
    tracks_el = tracks_container(target_live)
    for plan, element in zip(new_track_plans, new_track_elements):
        _insert_new_track(tracks_el, element, plan.dst_group_id)

    # 6. Report the source-specific findings.
    merged_dropped_sends = sorted({name for name in stats.dropped_sends if name})
    set_report["dropped_sends"] = merged_dropped_sends
    set_report["dropped_clip_envelopes"] = stats.dropped_clip_envelopes
    set_report["relinked_samples"] = len(stats.relinked_samples)
    set_report["missing_samples"] = sorted(stats.missing_samples)
    set_report["warped_audio_clips"] = stats.warped_audio_clips
    report["summary"]["warped_audio_clips"] += stats.warped_audio_clips

    if stats.dropped_clip_envelopes:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': {stats.dropped_clip_envelopes} clip automation(s) "
            "had no matching target on the mapped track and were removed.",
        )
    if stats.pruned_envelopes:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': {stats.pruned_envelopes} track automation(s) "
            "pointed to parameters that were not transfered and were removed.",
        )
    if merged_dropped_sends:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': sends to return tracks missing in the target set "
            f"were removed ({', '.join(merged_dropped_sends)}).",
        )
    if stats.routing_fallbacks:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': {stats.routing_fallbacks} routing reference(s) to tracks "
            "that were not transferred were redirected to Main/None.",
        )
    if stats.missing_samples:
        sample_list = ", ".join(sorted(stats.missing_samples)[:4])
        more = " …" if len(stats.missing_samples) > 4 else ""
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': {len(stats.missing_samples)} sample file(s) were not "
            f"found at the source location ({sample_list}{more}). The clips were transferred anyway.",
        )
    if stats.relinked_samples:
        set_report["notes"].append(
            f"{len(stats.relinked_samples)} sample path(s) were rewritten relative to the target set "
            "to the original files."
        )
    if stats.clamped_pitches:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': {stats.clamped_pitches} audio clip transposition(s) were "
            f"limited to the valid range ({MIN_PITCH_COARSE} to +{MAX_PITCH_COARSE} semitones).",
        )
    if stats.clamped_midi_notes:
        _warn(
            set_report,
            report,
            f"'{doc.path.name}': {stats.clamped_midi_notes} MIDI note(s) were limited to "
            "the valid MIDI range (0–127) during transposition.",
        )


def _warn(set_report: dict, report: dict, message: str) -> None:
    set_report["warnings"].append(message)
    if message not in report["warnings"]:
        report["warnings"].append(message)


def _make_separator_scene(template: ET.Element, scene_id: int) -> ET.Element:
    """Create a neutral empty scene (fresh Id) between two imported songs."""
    scene = copy.deepcopy(template)
    scene.set("Id", str(scene_id))
    neutral_values = {
        "Name": "",
        "Annotation": "",
        "Color": "-1",
        "Tempo": "120",
        "IsTempoEnabled": "false",
        "TimeSignatureId": "201",
        "IsTimeSignatureEnabled": "false",
    }
    for tag, value in neutral_values.items():
        element = scene.find(tag)
        if element is None:
            element = ET.SubElement(scene, tag)
        element.set("Value", value)
    follow_action = scene.find("FollowAction")
    if follow_action is not None:
        enabled = follow_action.find("FollowActionEnabled")
        if enabled is not None:
            enabled.set("Value", "false")
    lom_id = scene.find("LomId")
    if lom_id is not None:
        lom_id.set("Value", "0")
    wrapper = scene.find("ClipSlotsListWrapper")
    if wrapper is not None:
        wrapper.set("LomId", "0")
    return scene


# ---------------------------------------------------------------------------
# Track planning (name + type mapping)
# ---------------------------------------------------------------------------


def _plan_tracks(
    src_regular: list[ET.Element],
    target_regular: list[ET.Element],
    allocator: _IdAllocator,
    manual_map: Mapping[int, int] | None = None,
) -> tuple[list[_TrackPlan], dict[int, int]]:
    claimed: set[int] = set()  # Python object ids of target tracks used in this source
    plans_by_obj: dict[int, _TrackPlan] = {}
    group_dst_ids: dict[int, int] = {}
    seen_source_keys: set[tuple[str, str]] = set()

    target_by_id = {element_track_id(track): track for track in target_regular}
    src_by_id = {element_track_id(track): track for track in src_regular}
    manual_targets: dict[int, ET.Element] = {}
    for src_id, dst_id in (manual_map or {}).items():
        src_track = src_by_id.get(src_id)
        if src_track is None:
            raise AlsError(
                f"Manual track mapping refers to an unknown source track (Id {src_id})."
            )
        dst_track = target_by_id.get(dst_id)
        if dst_track is None:
            raise AlsError(
                f"Manual track mapping refers to an unknown target track (Id {dst_id})."
            )
        if dst_track.tag != src_track.tag:
            raise AlsError(
                f"Track '{track_name(src_track) or 'Unnamed'}' ({kind_label(src_track)}) cannot "
                f"be mapped to '{track_name(dst_track) or 'Unnamed'}' ({kind_label(dst_track)}): "
                "incompatible track type."
            )
        if id(dst_track) in claimed:
            raise AlsError(
                f"Two source tracks cannot be mapped to the same target track "
                f"'{track_name(dst_track) or 'Unnamed'}'."
            )
        claimed.add(id(dst_track))
        manual_targets[src_id] = dst_track

    def find_candidate(src_track: ET.Element) -> tuple[ET.Element | None, str | None]:
        key = match_name(src_track)
        if not key:
            return None, "Unnamed track — created new."
        same_name = [t for t in target_regular if t.tag == src_track.tag and match_name(t) == key]
        for candidate in same_name:
            if id(candidate) not in claimed:
                return candidate, None
        # Explain why no match was possible.
        if same_name:
            return None, "Name duplicated in source set — created separate track."
        other_type = [
            t
            for t in target_regular
            if t.tag != src_track.tag and t.tag in REGULAR_TRACK_TAGS and match_name(t) == key
        ]
        if other_type:
            return None, "Target only has a track of a different type with this name — created new."
        return None, None

    # Groups first, so every track can resolve its destination group.
    src_groups = [t for t in src_regular if t.tag == "GroupTrack"]
    for track in src_groups:
        key = match_name(track)
        duplicate_in_source = bool(key) and (track.tag, key) in seen_source_keys
        src_id = element_track_id(track)
        if src_id in manual_targets:
            candidate = manual_targets[src_id]
            note = "Mapped manually."
        else:
            candidate, note = find_candidate(track)
            if candidate is None and duplicate_in_source:
                note = "Name duplicated in source set — created separate track."
        if key:
            seen_source_keys.add((track.tag, key))
        if candidate is not None:
            claimed.add(id(candidate))
            dst_id = element_track_id(candidate)
            action = "mapped"
            dst_track = candidate
            dst_name = track_name(candidate)
        else:
            dst_id = allocator.allocate()
            action = "created"
            dst_track = None
            dst_name = track_name(track)
        group_dst_ids[src_id] = dst_id
        plans_by_obj[id(track)] = _TrackPlan(
            src_track=track,
            src_id=src_id,
            name=track_name(track),
            kind="group",
            action=action,
            dst_id=dst_id,
            dst_track=dst_track,
            dst_name=dst_name,
            note=note,
        )

    for track in src_regular:
        if track.tag == "GroupTrack":
            continue
        key = match_name(track)
        duplicate_in_source = bool(key) and (track.tag, key) in seen_source_keys
        src_id = element_track_id(track)
        if src_id in manual_targets:
            candidate = manual_targets[src_id]
            note = "Mapped manually."
        else:
            candidate, note = find_candidate(track)
            if candidate is None and duplicate_in_source:
                note = "Name duplicated in source set — created separate track."
        if key:
            seen_source_keys.add((track.tag, key))
        if candidate is not None:
            claimed.add(id(candidate))
            dst_id = element_track_id(candidate)
            action = "mapped"
            dst_track = candidate
            dst_name = track_name(candidate)
        else:
            dst_id = allocator.allocate()
            action = "created"
            dst_track = None
            dst_name = track_name(track)
        plans_by_obj[id(track)] = _TrackPlan(
            src_track=track,
            src_id=src_id,
            name=track_name(track),
            kind=track_kind(track),
            action=action,
            dst_id=dst_id,
            dst_track=dst_track,
            dst_name=dst_name,
            note=note,
        )

    # Resolve destination group membership for newly created tracks.
    for plan in plans_by_obj.values():
        raw_group = _raw_group_id(plan.src_track)
        plan.dst_group_id = group_dst_ids.get(raw_group, -1) if raw_group != -1 else -1

    return [plans_by_obj[id(t)] for t in src_regular], group_dst_ids


def _raw_group_id(track: ET.Element) -> int:
    element = track.find("TrackGroupId")
    if element is None:
        return -1
    try:
        return int(element.get("Value", "-1"))
    except ValueError:
        return -1


def _return_id_remap(
    src_returns: list[ET.Element], target_returns: list[ET.Element]
) -> dict[int, int]:
    """Map source return Ids to target return Ids where the return name matches."""
    target_by_name: dict[str, int] = {}
    for track in target_returns:
        name = track_name(track).strip()
        if name and name not in target_by_name:
            target_by_name[name] = element_track_id(track)
    mapping: dict[int, int] = {}
    for track in src_returns:
        name = track_name(track).strip()
        if name and name in target_by_name:
            mapping[element_track_id(track)] = target_by_name[name]
    return mapping


# ---------------------------------------------------------------------------
# Slot helpers
# ---------------------------------------------------------------------------


def _clone_group_slot(template: ET.Element | None, scene_id: int) -> ET.Element:
    if template is not None:
        slot = copy.deepcopy(template)
    else:
        slot = ET.Element("GroupTrackSlot")
        ET.SubElement(slot, "LomId", {"Value": "0"})
    slot.set("Id", str(scene_id))
    return slot


def _empty_wrapper(template: ET.Element | None, scene_id: int) -> ET.Element:
    if template is not None:
        wrapper = copy.deepcopy(template)
    else:
        wrapper = ET.Element("ClipSlot")
        ET.SubElement(wrapper, "LomId", {"Value": "0"})
        inner = ET.SubElement(wrapper, "ClipSlot")
        ET.SubElement(inner, "Value")
    wrapper.set("Id", str(scene_id))
    inner = wrapper.find("ClipSlot")
    if inner is None:
        inner = ET.SubElement(wrapper, "ClipSlot")
    value = inner.find("Value")
    if value is None:
        value = ET.SubElement(inner, "Value")
    for child in list(value):
        value.remove(child)
    lom = wrapper.find("LomId")
    if lom is not None:
        lom.set("Value", "0")
    has_stop = wrapper.find("HasStop")
    if has_stop is None:
        has_stop = ET.SubElement(wrapper, "HasStop")
    has_stop.set("Value", "true")
    # Live rejects an unexpected NeedRefreeze node in ClipSlot on load and
    # marks the document corrupt; it does not exist in real sets.
    for stale in wrapper.findall("NeedRefreeze"):
        wrapper.remove(stale)
    return wrapper


def _ensure_slot_wrapper_template(track: ET.Element) -> ET.Element | None:
    slots = session_slots(track)
    return slots[0] if slots else None


def _empty_freeze_wrapper(template: ET.Element | None, scene_id: int) -> ET.Element:
    """An empty slot for the FreezeSequencer's parallel ClipSlotList."""
    if template is not None:
        wrapper = copy.deepcopy(template)
        wrapper.set("Id", str(scene_id))
        inner = wrapper.find("ClipSlot")
        if inner is None:
            inner = ET.SubElement(wrapper, "ClipSlot")
        value = inner.find("Value")
        if value is None:
            value = ET.SubElement(inner, "Value")
        for child in list(value):
            value.remove(child)
        lom = wrapper.find("LomId")
        if lom is not None:
            lom.set("Value", "0")
        has_stop = wrapper.find("HasStop")
        if has_stop is None:
            has_stop = ET.SubElement(wrapper, "HasStop")
        has_stop.set("Value", "true")
        return wrapper

    wrapper = ET.Element("ClipSlot", {"Id": str(scene_id)})
    ET.SubElement(wrapper, "LomId", {"Value": "0"})
    inner = ET.SubElement(wrapper, "ClipSlot")
    ET.SubElement(inner, "Value")
    ET.SubElement(wrapper, "HasStop", {"Value": "true"})
    return wrapper


def _insert_empty_freeze_slots(
    track: ET.Element, scene_ids_to_add: list[int], insert_at: int
) -> None:
    container = freeze_slot_list(track)
    if container is None:
        return
    # Older Live schemas keep group-track FreezeSequencer slot lists empty;
    # preserve that style instead of populating it.
    existing = container.findall("ClipSlot")
    if not existing:
        return
    template = existing[0]
    for offset, scene_id in enumerate(scene_ids_to_add):
        container.insert(insert_at + offset, _empty_freeze_wrapper(template, scene_id))


def _rebuild_freeze_slots(track: ET.Element, all_scene_ids: list[int]) -> None:
    """Reset a cloned track's FreezeSequencer slot list to empty destination slots."""
    container = freeze_slot_list(track)
    if container is None:
        return
    existing = container.findall("ClipSlot")
    if not existing:
        # Keep empty (older group-track style) rather than inventing slots.
        return
    template = existing[0]
    for child in list(container):
        container.remove(child)
    for scene_id in all_scene_ids:
        container.append(_empty_freeze_wrapper(template, scene_id))


def _insert_empty_slots_to_aux_tracks(
    live: ET.Element, scene_ids_to_add: list[int], insert_at: int
) -> None:
    """Keep MainTrack/PreHearTrack FreezeSequencer slot lists in sync too."""
    for aux_tag in ("MainTrack", "PreHearTrack", "MasterTrack"):
        aux = live.find(aux_tag)
        if aux is None:
            continue
        for container in aux.iter("ClipSlotList"):
            existing = container.findall("ClipSlot")
            if not existing:
                continue
            template = existing[0]
            for offset, scene_id in enumerate(scene_ids_to_add):
                container.insert(insert_at + offset, _empty_freeze_wrapper(template, scene_id))


def _insert_empty_slots(track: ET.Element, scene_ids_to_add: list[int], insert_at: int) -> None:
    """Insert empty clip/group slots for newly added scenes at ``insert_at``."""
    if track.tag == "GroupTrack":
        container = track.find("Slots")
        if container is None:
            container = ET.SubElement(track, "Slots")
        template = container.find("GroupTrackSlot")
        for offset, scene_id in enumerate(scene_ids_to_add):
            container.insert(insert_at + offset, _clone_group_slot(template, scene_id))
        _insert_empty_freeze_slots(track, scene_ids_to_add, insert_at)
        return

    container = clip_slot_list(track)
    if container is None:
        raise AlsError(f"Track '{track_name(track)}' has no ClipSlotList.")
    template = _ensure_slot_wrapper_template(track)
    for offset, scene_id in enumerate(scene_ids_to_add):
        container.insert(insert_at + offset, _empty_wrapper(template, scene_id))
    _insert_empty_freeze_slots(track, scene_ids_to_add, insert_at)


def _replace_clip_slot_list(track: ET.Element) -> ET.Element:
    container = clip_slot_list(track)
    if container is None:
        raise AlsError(f"Track '{track_name(track)}' has no ClipSlotList.")
    for child in list(container):
        container.remove(child)
    return container


# ---------------------------------------------------------------------------
# Id remapping for newly created tracks
# ---------------------------------------------------------------------------


def _session_clip_roots(track: ET.Element) -> set[ET.Element]:
    roots: set[ET.Element] = set()
    if track.tag not in SESSION_TRACK_TAGS:
        return roots
    for slot in session_slots(track):
        clip = slot_clip(slot)
        if clip is not None:
            roots.add(clip)
    return roots


def _walk_non_clip(element: ET.Element, clip_roots: set[ET.Element]):
    if element in clip_roots:
        return
    yield element
    for child in element:
        yield from _walk_non_clip(child, clip_roots)


def _is_global_target(element: ET.Element) -> bool:
    """True for elements defining a globally allocated target/link Id."""
    if element.get("Id") is None:
        return False
    return element.tag.endswith("Target") or element.tag.startswith("ControllerTargets")


def _build_and_apply_id_map(track: ET.Element, allocator: _IdAllocator) -> tuple[dict[int, int], int]:
    """Give every pointee/target in ``track`` a fresh Id and re-point references.

    Plugin-local ``Id`` attributes (plugin parameter indices, preset refs, event
    Ids, clip-local Ids) are intentionally left alone.  Only Ableton Live pointees are
    rewritten: ``Pointee`` self references, ``*Target`` elements, controller
    targets, and the ``PointeeId`` references pointing at them.
    """
    clip_roots = _session_clip_roots(track)
    id_map: dict[int, int] = {}
    dropped_clip_envelopes = 0

    # First pass: allocate and replace definitions.
    for element in _walk_non_clip(track, clip_roots):
        if element.get("Id") is not None and (
            element.tag == "Pointee" or _is_global_target(element)
        ):
            _map_definition(element, id_map, allocator)

    # Second pass: re-point track automation envelopes (outside session clips).
    for element in _walk_non_clip(track, clip_roots):
        if element.tag == "PointeeId":
            _remap_pointee_id_element(element, id_map)

    # Third pass: clip automation targets in session clips.
    for clip in clip_roots:
        dropped_clip_envelopes += _remap_clip_envelopes_with_map(clip, id_map)

    return id_map, dropped_clip_envelopes


def _map_definition(element: ET.Element, id_map: dict[int, int], allocator: _IdAllocator) -> None:
    try:
        old = int(element.get("Id", ""))
    except ValueError:
        return
    if old not in id_map:
        id_map[old] = allocator.allocate()
    element.set("Id", str(id_map[old]))


def _remap_pointee_id_element(pointee_el: ET.Element, id_map: dict[int, int]) -> bool:
    value = pointee_el.get("Value")
    try:
        old = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    new = id_map.get(old)
    if new is None:
        return False
    pointee_el.set("Value", str(new))
    return True


def _remove_clip_envelopes_without_target(clip: ET.Element, resolve) -> int:
    """Remove clip envelopes whose pointee has no destination; returns count removed."""
    parents = {child: parent for parent in clip.iter() for child in parent}
    dropped = 0
    for envelope in list(clip.iter("ClipEnvelope")):
        target = envelope.find("EnvelopeTarget/PointeeId")
        new_id = resolve(target.get("Value") if target is not None else None)
        if new_id is None:
            parent = parents.get(envelope)
            if parent is not None:
                parent.remove(envelope)
            dropped += 1
        else:
            target.set("Value", str(new_id))  # type: ignore[union-attr]
    return dropped


def _remap_clip_envelopes_with_map(clip: ET.Element, id_map: dict[int, int]) -> int:
    def resolve(value: str | None) -> int | None:
        try:
            return id_map.get(int(value))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    return _remove_clip_envelopes_without_target(clip, resolve)


def _defined_target_ids(track: ET.Element) -> set[str]:
    return {
        element.get("Id")
        for element in track.iter()
        if _is_global_target(element) and element.get("Id") is not None
    }


def _prune_dangling_envelopes(track: ET.Element) -> int:
    defined = _defined_target_ids(track)
    clip_roots = _session_clip_roots(track)
    removed = 0

    def prune(parent: ET.Element) -> None:
        nonlocal removed
        for child in list(parent):
            if child in clip_roots:
                continue
            if child.tag == "AutomationEnvelope":
                target = child.find("EnvelopeTarget/PointeeId")
                if target is None or target.get("Value") not in defined:
                    parent.remove(child)
                    removed += 1
                    continue
            prune(child)

    prune(track)
    return removed


# ---------------------------------------------------------------------------
# New track construction
# ---------------------------------------------------------------------------


def _strip_arrangement(track: ET.Element) -> None:
    """Keep a copied track usable in Session View without its arrangement/takes."""
    for element in track.iter():
        if element.tag == "ArrangerAutomation":
            events = element.find("Events")
            if events is not None:
                events.clear()
    take_lanes = track.find("TakeLanes/TakeLanes")
    if take_lanes is not None:
        take_lanes.clear()
    freeze = track.find("Freeze")
    if freeze is not None:
        freeze.set("Value", "false")
    refreeze = track.find("NeedArrangerRefreeze")
    if refreeze is not None:
        refreeze.set("Value", "true")
    # Session playback state copied from the library set should not leak over.
    saved_slot = track.find("SavedPlayingSlot")
    if saved_slot is not None:
        saved_slot.set("Value", "-1")
    saved_offset = track.find("SavedPlayingOffset")
    if saved_offset is not None:
        saved_offset.set("Value", "0")


def _new_row_stats(src_track: ET.Element) -> dict:
    """Per-track transpose/warp report info for copied clips."""
    if src_track.tag not in SESSION_TRACK_TAGS:
        return {"transpose": "none", "transposed_clips": 0, "warp_mode": None}
    name = track_name(src_track)
    row_stats: dict = {
        "transpose": "excluded" if _is_transpose_excluded(name) else "applied",
        "transposed_clips": 0,
        "warp_mode": None,
    }
    if src_track.tag == "AudioTrack":
        row_stats["warp_mode"] = (
            "Timecode (unchanged)" if _is_timecode_track(name) else _warp_mode_for_track(name)[0]
        )
    return row_stats


def _set_value(parent: ET.Element, tag: str, value: str) -> ET.Element:
    element = parent.find(tag)
    if element is None:
        element = ET.SubElement(parent, tag)
    element.set("Value", value)
    return element


def _apply_clip_transform(
    clip: ET.Element,
    track_name_value: str,
    semitones: int,
    row_stats: dict,
    stats: _CopyStats,
) -> None:
    """Warp and transpose one copied clip according to its *source* track name.

    - Audio clips are always marked warped and get Complex Pro (vocal tracks) or
      Complex (all others).  Excluded tracks (Loop/Drums/Percussion) keep their
      original pitch.  All other audio clips get ``semitones`` added to PitchCoarse.
      LTC/Timecode tracks are left completely untouched.
    - MIDI clips on non-excluded tracks get their MidiKey values shifted by
      ``semitones`` (clamped to 0…127).
    """
    excluded = row_stats.get("transpose") == "excluded"
    if clip.tag == "AudioClip":
        if _is_timecode_track(track_name_value):
            # Linear timecode is not musical audio: warping or transposing it
            # would destroy the timecode signal, so leave the clip exactly as is.
            row_stats["warp_mode"] = "Timecode (unchanged)"
            return
        mode_label, mode_value = _warp_mode_for_track(track_name_value)
        # Always force warping, including on excluded drum/loop/percussion tracks.
        _set_value(clip, "IsWarped", "true")
        _set_value(clip, "WarpMode", str(mode_value))
        row_stats["warp_mode"] = mode_label
        stats.warped_audio_clips += 1
        if excluded or semitones == 0:
            return

        pitch_el = clip.find("PitchCoarse")
        if pitch_el is None:
            pitch_el = ET.SubElement(clip, "PitchCoarse")
        try:
            old_pitch = round(float(pitch_el.get("Value", "0")))
        except (TypeError, ValueError):
            old_pitch = 0
        new_pitch = old_pitch + semitones
        if new_pitch < MIN_PITCH_COARSE:
            new_pitch = MIN_PITCH_COARSE
            stats.clamped_pitches += 1
        elif new_pitch > MAX_PITCH_COARSE:
            new_pitch = MAX_PITCH_COARSE
            stats.clamped_pitches += 1
        pitch_el.set("Value", str(new_pitch))
        row_stats["transposed_clips"] += 1

    elif clip.tag == "MidiClip":
        if excluded or semitones == 0:
            return
        key_elements = clip.findall("Notes/KeyTracks/KeyTrack/MidiKey")
        if not key_elements:
            return
        for key_el in key_elements:
            try:
                old_key = round(float(key_el.get("Value", "60")))
            except (TypeError, ValueError):
                continue
            new_key = old_key + semitones
            if new_key < 0:
                new_key = 0
                stats.clamped_midi_notes += 1
            elif new_key > 127:
                new_key = 127
                stats.clamped_midi_notes += 1
            if new_key != old_key:
                key_el.set("Value", str(new_key))
        row_stats["transposed_clips"] += 1


def _build_created_track(
    plan: _TrackPlan,
    doc: _SourceDoc,
    plans: list[_TrackPlan],
    target_live: ET.Element,
    target_version: LiveVersion,
    target_regular: list[ET.Element],
    target_returns: list[ET.Element],
    src_returns: list[ET.Element],
    before_scene_ids: list[int],
    new_scene_ids: list[int],
    after_scene_ids: list[int],
    allocator: _IdAllocator,
    lom_allocator: _IdAllocator,
    stats: _CopyStats,
    set_report: dict,
    report: dict,
    row_stats: dict,
    target_dir: Path,
) -> tuple[ET.Element, int]:
    src_track = plan.src_track
    clone = copy.deepcopy(src_track)
    _strip_arrangement(clone)

    clone.set("Id", str(plan.dst_id))
    _remap_lom_ids(clone, lom_allocator)
    _remap_groove_ids(clone, doc.groove_map)

    group_el = clone.find("TrackGroupId")
    if group_el is not None:
        group_el.set("Value", str(plan.dst_group_id))
    linked_el = clone.find("LinkedTrackGroupId")
    if linked_el is not None:
        linked_el.set("Value", "-1")

    _id_map, dropped = _build_and_apply_id_map(clone, allocator)
    stats.dropped_clip_envelopes += dropped

    # Re-point routing strings such as "AudioOut/Track.20/TrackIn".
    ref_map = {p.src_id: p.dst_id for p in plans}
    ref_map.update(_return_id_remap(src_returns, target_returns))
    stats.routing_fallbacks += _remap_routing(clone, ref_map, target_version, plan.dst_group_id)

    # Sends are ordered like the return tracks, so adapt them to the target.
    fallback_holder = None
    for target_track in target_regular:
        sends = target_track.find("DeviceChain/Mixer/Sends")
        if sends is not None:
            holder = sends.find("TrackSendHolder")
            if holder is not None:
                fallback_holder = holder
                break
    dropped_sends = _remap_sends(
        clone, target_returns, src_returns, allocator, fallback_holder
    )
    stats.dropped_sends.extend(dropped_sends)

    clips_copied = 0
    if plan.kind == "group":
        _rebuild_group_slots(clone, [*before_scene_ids, *new_scene_ids, *after_scene_ids])
    else:
        clips_copied = _rebuild_session_slots(
            clone,
            before_scene_ids,
            new_scene_ids,
            after_scene_ids,
            doc,
            stats,
            plan.name,
            row_stats,
        )

    # Rewrite every sample reference in the new track (clips and instrument
    # devices) so it resolves from the gig set's project folder, just like the
    # clips that already live in the target.
    _retarget_sample_refs(clone, doc.path.parent, target_dir, stats)

    stats.pruned_envelopes += _prune_dangling_envelopes(clone)
    return clone, clips_copied


def _insert_new_track(
    tracks_el: ET.Element, element: ET.Element, dst_group_id: int
) -> None:
    """Insert a new track/group while keeping Ableton Live's group blocks contiguous."""
    children = list(tracks_el)
    if dst_group_id == -1:
        insert_at = next(
            (i for i, child in enumerate(children) if child.tag == "ReturnTrack"),
            len(children),
        )
        tracks_el.insert(insert_at, element)
        return

    group_index = next(
        (
            i
            for i, child in enumerate(children)
            if child.tag == "GroupTrack" and child.get("Id") == str(dst_group_id)
        ),
        None,
    )
    if group_index is None:
        # Should be unreachable for validated sets; appending keeps the failure
        # visible to the final grouping validation instead of hiding it.
        insert_at = next(
            (i for i, child in enumerate(children) if child.tag == "ReturnTrack"),
            len(children),
        )
        tracks_el.insert(insert_at, element)
        return

    # Walk to the end of the group's contiguous subtree (nested groups included).
    descendants = {str(dst_group_id)}
    end = group_index
    index = group_index + 1
    while index < len(children) and children[index].tag in REGULAR_TRACK_TAGS:
        child = children[index]
        gid_el = child.find("TrackGroupId")
        raw_gid = gid_el.get("Value", "-1") if gid_el is not None else "-1"
        if raw_gid not in descendants:
            break
        end = index
        if child.tag == "GroupTrack" and child.get("Id") is not None:
            descendants.add(child.get("Id"))  # type: ignore[arg-type]
        index += 1
    tracks_el.insert(end + 1, element)


def _rebuild_group_slots(track: ET.Element, all_scene_ids: list[int]) -> None:
    container = track.find("Slots")
    if container is None:
        container = ET.SubElement(track, "Slots")
    template = container.find("GroupTrackSlot")
    for child in list(container):
        container.remove(child)
    for scene_id in all_scene_ids:
        container.append(_clone_group_slot(template, scene_id))
    _rebuild_freeze_slots(track, all_scene_ids)


def _rebuild_session_slots(
    track: ET.Element,
    before_scene_ids: list[int],
    new_scene_ids: list[int],
    after_scene_ids: list[int],
    doc: _SourceDoc,
    stats: _CopyStats,
    track_name_value: str,
    row_stats: dict,
) -> int:
    """Replace the cloned track's slots with empties + inserted source clips."""
    cloned_source_slots = session_slots(track)
    template = cloned_source_slots[0] if cloned_source_slots else None
    container = _replace_clip_slot_list(track)

    for scene_id in before_scene_ids:
        container.append(_empty_wrapper(template, scene_id))

    # Slots for the inserted source scenes: cloned wrappers with remapped clips.
    copied = 0
    for index, scene_id in enumerate(new_scene_ids):
        if index >= len(cloned_source_slots):
            container.append(_empty_wrapper(template, scene_id))
            continue
        wrapper = copy.deepcopy(cloned_source_slots[index])
        wrapper.set("Id", str(scene_id))
        clip = slot_clip(wrapper)
        if clip is not None:
            _apply_clip_transform(
                clip, track_name_value, doc.transpose, row_stats, stats
            )
            copied += 1
        container.append(wrapper)

    for scene_id in after_scene_ids:
        container.append(_empty_wrapper(template, scene_id))

    # The FreezeSequencer slot list must grow with the main list.  New scenes are
    # not frozen, so they get empty freeze slots.
    _rebuild_freeze_slots(track, [*before_scene_ids, *new_scene_ids, *after_scene_ids])
    return copied


# ---------------------------------------------------------------------------
# Mapped track clips
# ---------------------------------------------------------------------------


def _iter_non_clip_with_path(track: ET.Element, clip_roots: set[ET.Element]):
    """Yield ``(element, path)`` excluding session clips, arrangement and takes."""

    def rec(element: ET.Element, path: tuple):
        if element in clip_roots:
            return
        yield element, path
        if element.tag in ("ArrangerAutomation", "TakeLanes"):
            return
        child_counts: dict[str, int] = {}
        for child in element:
            position = child_counts.get(child.tag, 0)
            child_counts[child.tag] = position + 1
            yield from rec(child, path + ((child.tag, position),))

    yield from rec(track, ())


def _parameter_index(track: ET.Element) -> tuple[dict[int, tuple], dict[tuple, int]]:
    clip_roots = _session_clip_roots(track)
    by_id: dict[int, tuple] = {}
    by_key: dict[tuple, int] = {}
    for element, path in _iter_non_clip_with_path(track, clip_roots):
        if not _is_global_target(element):
            continue
        try:
            target_id = int(element.get("Id", ""))
        except ValueError:
            continue
        by_id[target_id] = path
        by_key[path] = target_id
    return by_id, by_key


def _append_mapped_clips(
    dst_track: ET.Element,
    src_track: ET.Element,
    new_scene_ids: list[int],
    insert_at: int,
    doc: _SourceDoc,
    stats: _CopyStats,
    row_stats: dict,
    lom_allocator: _IdAllocator,
    target_dir: Path,
) -> int:
    src_slots = session_slots(src_track)
    container = clip_slot_list(dst_track)
    if container is None:
        raise AlsError(f"Target track '{track_name(dst_track)}' has no ClipSlotList.")
    template = src_slots[0] if src_slots else (session_slots(dst_track)[0] if session_slots(dst_track) else None)
    src_by_id, _ = _parameter_index(src_track)
    _, dst_by_key = _parameter_index(dst_track)

    copied = 0
    for index, scene_id in enumerate(new_scene_ids):
        if index >= len(src_slots):
            container.insert(insert_at + index, _empty_wrapper(template, scene_id))
            continue
        wrapper = copy.deepcopy(src_slots[index])
        wrapper.set("Id", str(scene_id))
        _remap_lom_ids(wrapper, lom_allocator)
        _remap_groove_ids(wrapper, doc.groove_map)
        clip = slot_clip(wrapper)
        if clip is not None:
            def resolve(value: str | None) -> int | None:
                try:
                    key = src_by_id.get(int(value))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return None
                if key is None:
                    return None
                return dst_by_key.get(key)

            stats.dropped_clip_envelopes += _remove_clip_envelopes_without_target(clip, resolve)
            _retarget_sample_refs(wrapper, doc.path.parent, target_dir, stats)
            _apply_clip_transform(
                clip, track_name(src_track), doc.transpose, row_stats, stats
            )
            copied += 1
        container.insert(insert_at + index, wrapper)

    # Keep the parallel FreezeSequencer list the same length as the main list.
    _insert_empty_freeze_slots(dst_track, new_scene_ids, insert_at)
    return copied


# ---------------------------------------------------------------------------
# Routing, sends and sample references
# ---------------------------------------------------------------------------


def _remap_routing(
    track: ET.Element,
    ref_map: dict[int, int],
    target_version: LiveVersion,
    group_id: int,
) -> int:
    """Rewrite ``Track.<id>`` references in routing fields.  Returns fallback count."""
    fallbacks = 0

    def replace_match(match: re.Match) -> str:
        mapped = ref_map.get(int(match.group(1)))
        return match.group(0) if mapped is None else f"Track.{mapped}"

    for routing in track.iter():
        if not routing.tag.endswith("Routing"):
            continue
        for element in routing.iter():
            if element.tag != "Target":
                continue
            value = element.get("Value", "") or ""
            if "Track." not in value:
                continue
            new_value = _TRACK_REF_RE.sub(replace_match, value)
            unresolved = [
                int(m.group(1))
                for m in _TRACK_REF_RE.finditer(value)
                if int(m.group(1)) not in ref_map
            ]
            if unresolved:
                tag = routing.tag
                if tag == "AudioOutputRouting":
                    new_value = (
                        "AudioOut/GroupTrack"
                        if group_id != -1
                        else ("AudioOut/Master" if target_version.major <= 11 else "AudioOut/Main")
                    )
                elif tag == "AudioInputRouting":
                    new_value = "AudioIn/None"
                elif tag == "MidiInputRouting":
                    new_value = "MidiIn/None"
                elif tag == "MidiOutputRouting":
                    new_value = "MidiOut/None"
                fallbacks += 1
            element.set("Value", new_value)
    return fallbacks


def _fresh_target_ids(element: ET.Element, allocator: _IdAllocator) -> None:
    for child in element.iter():
        if _is_global_target(child):
            child.set("Id", str(allocator.allocate()))


def _reset_send_value(holder: ET.Element) -> None:
    send = holder.find("Send")
    if send is None:
        return
    minimum_el = send.find("MidiControllerRange/Min")
    minimum = minimum_el.get("Value", MIN_SEND) if minimum_el is not None else MIN_SEND
    manual = send.find("Manual")
    if manual is not None:
        manual.set("Value", minimum)
    enabled = holder.find("EnabledByUser")
    if enabled is not None:
        enabled.set("Value", "true")


def _build_fresh_send_holder(index: int, allocator: _IdAllocator) -> ET.Element:
    holder = ET.Element("TrackSendHolder", {"Id": str(index)})
    send = ET.SubElement(holder, "Send")
    ET.SubElement(send, "LomId", {"Value": "0"})
    ET.SubElement(send, "Manual", {"Value": MIN_SEND})
    ranges = ET.SubElement(send, "MidiControllerRange")
    ET.SubElement(ranges, "Min", {"Value": MIN_SEND})
    ET.SubElement(ranges, "Max", {"Value": "1"})
    automation = ET.SubElement(send, "AutomationTarget", {"Id": str(allocator.allocate())})
    ET.SubElement(automation, "LockEnvelope", {"Value": "0"})
    modulation = ET.SubElement(send, "ModulationTarget", {"Id": str(allocator.allocate())})
    ET.SubElement(modulation, "LockEnvelope", {"Value": "0"})
    ET.SubElement(holder, "EnabledByUser", {"Value": "true"})
    return holder


def _neutral_send_holder(
    template: ET.Element | None, index: int, allocator: _IdAllocator
) -> ET.Element:
    if template is None:
        return _build_fresh_send_holder(index, allocator)
    holder = copy.deepcopy(template)
    holder.set("Id", str(index))
    _fresh_target_ids(holder, allocator)
    _reset_send_value(holder)
    return holder


def _remap_sends(
    track: ET.Element,
    target_returns: list[ET.Element],
    src_returns: list[ET.Element],
    allocator: _IdAllocator,
    fallback_template: ET.Element | None,
) -> list[str]:
    sends = track.find("DeviceChain/Mixer/Sends")
    if sends is None:
        return []
    old_holders = sends.findall("TrackSendHolder")

    source_by_name: dict[str, int] = {}
    for index, return_track in enumerate(src_returns):
        name = track_name(return_track).strip()
        if name and name not in source_by_name:
            source_by_name[name] = index
    target_names = [track_name(t).strip() for t in target_returns]
    target_name_set = {name for name in target_names if name}

    dropped: list[str] = []
    for return_track in src_returns:
        name = track_name(return_track).strip()
        if name and name not in target_name_set and name not in dropped:
            dropped.append(name)

    for holder in list(old_holders):
        sends.remove(holder)

    fallback = fallback_template if fallback_template is not None else (
        old_holders[0] if old_holders else None
    )
    for target_index, name in enumerate(target_names):
        source_index = source_by_name.get(name) if name else None
        if source_index is not None and source_index < len(old_holders):
            holder = copy.deepcopy(old_holders[source_index])
            holder.set("Id", str(target_index))
        else:
            holder = _neutral_send_holder(fallback, target_index, allocator)
        sends.append(holder)
    return dropped


def _sample_name(file_ref: ET.Element) -> str:
    relative = file_ref.find("RelativePath")
    if relative is not None and relative.get("Value"):
        value = relative.get("Value", "")
    else:
        value = (file_ref.find("Path").get("Value", "") if file_ref.find("Path") is not None else "")
    parts = re.split(r"[/\\]", value)
    return parts[-1] if parts else value or "unbekannt"


def _set_file_ref_value(file_ref: ET.Element, tag: str, value: str) -> None:
    element = file_ref.find(tag)
    if element is None:
        element = ET.SubElement(file_ref, tag)
    element.set("Value", value)


def _resolve_sample_file(file_ref: ET.Element, source_dir: Path) -> Path | None:
    """Resolve a FileRef to the real file, relative to the library project."""
    path_el = file_ref.find("Path")
    rel_el = file_ref.find("RelativePath")
    path_value = (path_el.get("Value", "") or "").strip() if path_el is not None else ""
    rel_value = (rel_el.get("Value", "") or "").strip() if rel_el is not None else ""

    candidates: list[Path] = []
    if path_value:
        raw_path = Path(path_value).expanduser()
        if raw_path.is_absolute():
            candidates.append(raw_path)
        else:
            candidates.append(source_dir / path_value.replace("\\", "/"))
    if rel_value:
        # RelativePath is stored relative to the owning .als project folder,
        # both for project-internal (type 3) and external files (type 1).
        candidates.append(source_dir / rel_value.replace("\\", "/"))

    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _target_relative_link(resolved: Path, target_dir: Path) -> tuple[str, str]:
    """Return (RelativePathType, RelativePath) as seen from the gig set."""
    target_root = target_dir.resolve()
    try:
        inside = resolved.relative_to(target_root)
        return "3", inside.as_posix()
    except ValueError:
        pass
    try:
        relative = os.path.relpath(str(resolved), str(target_root))
    except ValueError:  # different drive on Windows
        relative = resolved.as_posix()
    return "1", Path(relative).as_posix()


def _retarget_sample_refs(
    container: ET.Element, source_dir: Path, target_dir: Path, stats: _CopyStats
) -> None:
    """Keep copied clips/devices connected to their original sample files.

    Samples are not duplicated.  Project-relative FileRefs (RelativePathType
    1 = external, 3 = inside the library project) are resolved against the
    library project and re-expressed relative to the *gig set's* project folder
    (type 1 + ``../../…`` for external files, type 3 for files inside the gig
    project), with the absolute ``Path`` kept as fallback.  Core Library,
    User Library and Pack references (types 0/5/6/7) are left untouched because
    Live resolves those through its own library roots.
    """
    parents = {child: parent for parent in container.iter() for child in parent}
    for file_ref in container.iter("FileRef"):
        path_el = file_ref.find("Path")
        rel_el = file_ref.find("RelativePath")
        type_el = file_ref.find("RelativePathType")
        old_path = path_el.get("Value", "") if path_el is not None else ""
        old_rel = rel_el.get("Value", "") if rel_el is not None else ""
        old_type = type_el.get("Value", "") if type_el is not None else ""
        if old_type not in ("1", "3"):
            continue
        if not old_path and not old_rel:
            continue

        resolved = _resolve_sample_file(file_ref, source_dir)
        if resolved is None:
            # OriginalFileRef is only fallback metadata; don't warn if the
            # primary SampleRef FileRef resolved fine.
            parent = parents.get(file_ref)
            if parent is None or parent.tag != "OriginalFileRef":
                stats.missing_samples.add(_sample_name(file_ref))
            continue

        new_type, new_rel = _target_relative_link(resolved, target_dir)
        new_path = resolved.as_posix()
        old_path_cmp = Path(old_path).as_posix() if old_path else old_path
        old_rel_cmp = old_rel.replace("\\", "/")
        if (old_type, old_rel_cmp, old_path_cmp) != (new_type, new_rel, new_path):
            stats.relinked_samples.add(new_path)
        _set_file_ref_value(file_ref, "RelativePathType", new_type)
        _set_file_ref_value(file_ref, "RelativePath", new_rel)
        _set_file_ref_value(file_ref, "Path", new_path)


# ---------------------------------------------------------------------------
# Final consistency checks
# ---------------------------------------------------------------------------


def _normalize_slot_ids(live: ET.Element) -> None:
    """Align every main, group and freeze slot Id with its scene Id.

    In a cleanly saved Live set the ClipSlot / GroupTrackSlot / Freeze ClipSlot
    at position N carries the Id of the Scene at position N.  Target sets that
    went through other tools or older merges can have stale local slot Ids;
    mixing those with canonical Ids for new scenes makes Live unstable when
    scenes are edited.  Re-indexing everything by position repairs this.
    """
    scene_id_strings = [scene.get("Id") for scene in scene_elements(live)]
    for track in regular_tracks(live):
        if track.tag in SESSION_TRACK_TAGS:
            for slots in (session_slots(track), freeze_slots(track)):
                for slot, scene_id in zip(slots, scene_id_strings):
                    slot.set("Id", scene_id)  # type: ignore[arg-type]
        elif track.tag == "GroupTrack":
            for slots in (group_slots(track), freeze_slots(track)):
                for slot, scene_id in zip(slots, scene_id_strings):
                    slot.set("Id", scene_id)  # type: ignore[arg-type]


def _validate_slot_ids(live: ET.Element) -> None:
    scene_id_strings = [scene.get("Id") for scene in scene_elements(live)]
    for track in regular_tracks(live):
        slot_lists: list[tuple[str, list[ET.Element]]] = []
        if track.tag in SESSION_TRACK_TAGS:
            slot_lists = [
                ("Clip-Slots", session_slots(track)),
                ("Freeze slots", freeze_slots(track)),
            ]
        elif track.tag == "GroupTrack":
            slot_lists = [
                ("Group slots", group_slots(track)),
                ("Freeze slots", freeze_slots(track)),
            ]
        for label, slots in slot_lists:
            if not slots:
                continue
            if [slot.get("Id") for slot in slots] != scene_id_strings:
                raise AlsError(
                    f"Internal error: {label} of '{track_name(track) or 'Track'}' are not "
                    "in sync with scene Ids after merging. "
                    "Nothing was saved."
                )


def _validate_global_ids(live: ET.Element) -> None:
    """Track Ids and pointee/target Ids must each be unique after merging.

    Ableton Live keeps separate Id spaces: track Ids can legitimately equal scene Ids
    or automation-target Ids (and clip-local Ids repeat freely).  Pointees
    (``Pointee``) and parameter targets (``*Target``/``ControllerTargets``) share
    one global pointee space, which is what ``NextPointeeId`` counts.
    """
    seen: dict[str, str] = {}
    duplicates: list[str] = []

    def register(namespace: str, kind: str, item: ET.Element) -> None:
        value = item.get("Id")
        if value is None:
            return
        key = f"{namespace}:{value}"
        if key in seen:
            duplicates.append(f"{kind} {value} ({seen[key]} / {item.tag})")
        else:
            seen[key] = kind

    for track in tracks_container(live):
        if track.tag in (*REGULAR_TRACK_TAGS, "ReturnTrack"):
            register("track", "track", track)
    for element in live.iter():
        if element.tag == "Pointee" and element.get("Id") is not None:
            register("pointee", "pointee", element)
        elif _is_global_target(element):
            register("pointee", "target", element)

    if duplicates:
        raise AlsError(
            "Internal error: duplicate Ableton Live Ids after merging "
            f"({', '.join(duplicates[:5])}). Nothing was saved."
        )


def _validate_pointee_references(live: ET.Element) -> None:
    """Every envelope target in a track must point at a target in that track."""
    for track in regular_tracks(live):
        defined = _defined_target_ids(track)
        for envelope_target in track.iter("EnvelopeTarget"):
            pointee = envelope_target.find("PointeeId")
            if pointee is None:
                continue
            if pointee.get("Value") not in defined:
                raise AlsError(
                    f"Internal error: '{track_name(track) or 'Track'}' contains an "
                    "automation reference without a target. Nothing was saved."
                )
