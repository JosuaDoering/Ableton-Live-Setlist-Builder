from __future__ import annotations

import gzip
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from builders import GigSetBuilder, make_basic_set

from ableton_live_setlist_builder import merge_sets
from ableton_live_setlist_builder.als import (
    AlsError,
    freeze_slots,
    group_slots,
    inspect_als,
    live_set,
    load_als,
    regular_tracks,
    scene_elements,
    session_slots,
    slot_clip,
    tracks_container,
)

XML_DECL = b'<?xml version="1.0" encoding="UTF-8"?>\n'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def write_root(root: ET.Element, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(XML_DECL + ET.tostring(root, encoding="utf-8")))
    return path


def read_live(path: Path) -> ET.Element:
    root, _ = load_als(path)
    return live_set(root)


def read_root(path: Path) -> ET.Element:
    root, _ = load_als(path)
    return root


def track_by_name(live: ET.Element, name: str, tag: str | None = None) -> ET.Element:
    matches = [
        track
        for track in live.find("Tracks")
        if track.find("Name/EffectiveName").get("Value") == name  # type: ignore[union-attr]
        and (tag is None or track.tag == tag)
    ]
    assert matches, f"track {name!r} ({tag}) not found"
    return matches[0]


def tracks_by_name(live: ET.Element, name: str) -> list[ET.Element]:
    return [
        track
        for track in live.find("Tracks")
        if track.find("Name/EffectiveName").get("Value") == name  # type: ignore[union-attr]
        and track.tag != "ReturnTrack"
    ]


def scene_names(live: ET.Element) -> list[str]:
    return [scene.find("Name").get("Value") for scene in scene_elements(live)]  # type: ignore[union-attr]


def slot_clip_names(track: ET.Element) -> list[str | None]:
    names: list[str | None] = []
    for slot in session_slots(track):
        clip = slot_clip(slot)
        names.append(None if clip is None else clip.find("Name").get("Value"))  # type: ignore[union-attr]
    return names


def send_values(track: ET.Element) -> list[float]:
    return [
        float(holder.find("Send/Manual").get("Value"))  # type: ignore[union-attr]
        for holder in track.findall("DeviceChain/Mixer/Sends/TrackSendHolder")
    ]


def value_attr(element: ET.Element, path: str) -> str:
    child = element.find(path)
    assert child is not None, f"{path} missing below {element.tag}"
    return child.get("Value")  # type: ignore[return-value]


def envelope_target_ids(element: ET.Element) -> list[str]:
    return [
        target.find("PointeeId").get("Value")  # type: ignore[union-attr]
        for target in element.iter("EnvelopeTarget")
    ]


def clip_midi_keys(clip: ET.Element) -> list[int]:
    return [
        int(key.get("Value"))  # type: ignore[arg-type]
        for key in clip.findall("Notes/KeyTracks/KeyTrack/MidiKey")
    ]


def clip_pitch(clip: ET.Element) -> int:
    return int(clip.find("PitchCoarse").get("Value"))  # type: ignore[union-attr,arg-type]


def clip_is_warped(clip: ET.Element) -> bool:
    return clip.find("IsWarped").get("Value") == "true"  # type: ignore[union-attr]


def clip_warp_mode(clip: ET.Element) -> int:
    return int(clip.find("WarpMode").get("Value"))  # type: ignore[union-attr,arg-type]


def global_pointee_ids(live: ET.Element) -> list[str]:
    ids: list[str] = []
    for element in live.iter():
        if element.get("Id") is None:
            continue
        if element.tag == "Pointee" or element.tag.endswith("Target") or element.tag.startswith("ControllerTargets"):
            ids.append(element.get("Id"))  # type: ignore[arg-type]
    return ids


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------


def test_inspect_als_summary(tmp_path):
    path = make_basic_set(tmp_path / "basic.als")
    info = inspect_als(path)
    assert info["name"] == "basic.als"
    assert info["live_version"] == "Ableton Live 12.2.1"
    assert info["scene_count"] == 2
    assert info["track_count"] == 3
    assert info["group_count"] == 1
    assert info["return_count"] == 1
    assert info["clip_count"] == 2
    assert info["midi_clip_count"] == 1
    assert info["audio_clip_count"] == 1
    assert info["bpm"] == 120.0
    assert [(t["name"], t["kind_label"], t["clips"]) for t in info["tracks"]] == [
        ("Band", "Group", 0),
        ("Keys", "MIDI", 1),
        ("Vox", "Audio", 1),
    ]
    assert info["return_names"] == ["A-Reverb"]


# ---------------------------------------------------------------------------
# Core merge behaviour
# ---------------------------------------------------------------------------


def test_creates_tracks_and_appends_scenes_and_backup(tmp_path):
    src_dir = tmp_path / "src"
    (src_dir / "Samples").mkdir(parents=True)
    sample = src_dir / "Samples" / "vox.wav"
    sample.write_bytes(b"RIFFdemo")

    target = GigSetBuilder(returns=["A-Reverb"])
    target.add_scene("Gig Intro", tempo=118)
    gig_keys = target.add_midi_track("Gig Keys", devices=[{"label": "GigEQ", "params": ["X"]}])
    target.add_clip(gig_keys, 0, "Gig Clip")
    target_path = target.write(tmp_path / "Gig.als")
    original_bytes = target_path.read_bytes()

    source = GigSetBuilder(returns=["A-Reverb"])
    source.add_scene("Song Intro", tempo=128)
    source.add_scene("Song Drop", tempo=130, color=4, time_signature=2, time_signature_enabled=True)
    band = source.add_group("Band")
    keys = source.add_midi_track(
        "Keys", parent=band, devices=[{"label": "EQ", "params": ["Freq", "Gain"]}]
    )
    vox = source.add_audio_track("Vox", devices=[{"label": "Comp", "params": ["Threshold"]}])
    source.add_clip(keys, 0, "Keys Intro", envelopes=[keys.targets[("EQ", "Freq")]])
    source.add_clip(
        vox,
        1,
        "Vox Drop",
        sample_rel="Samples/vox.wav",
        sample_path=str(sample),
    )
    source_path = source.write(src_dir / "Song.als")

    report = merge_sets(target_path, [source_path])

    assert report["written"] is True
    summary = report["summary"]
    assert summary["sources"] == 1
    assert summary["scenes_added"] == 3  # two song scenes + one empty separator scene
    assert summary["separator_scenes_added"] == 1
    assert report["sets"][0]["song_scenes_added"] == 2
    assert report["sets"][0]["separator_scenes_added"] == 1
    assert summary["clips_added"] == 2
    assert summary["midi_clips_added"] == 1
    assert summary["audio_clips_added"] == 1
    assert summary["tracks_created"] == 3
    assert summary["tracks_mapped"] == 0
    assert summary["groups_created"] == 1
    assert summary["target_scenes_before"] == 1
    assert summary["target_scenes_after"] == 4
    assert summary["target_tracks_before"] == 1
    assert summary["target_tracks_after"] == 4
    assert report["warnings"] == []

    backup = Path(report["backup_path"])
    assert backup.exists()
    assert backup.parent.name == "Backup"
    assert backup.read_bytes() == original_bytes

    live = read_live(target_path)
    assert scene_names(live) == ["Gig Intro", "Song Intro", "Song Drop", ""]
    scenes = scene_elements(live)
    assert value_attr(scenes[1], "Tempo") == "128"
    assert value_attr(scenes[2], "Tempo") == "130"
    assert value_attr(scenes[2], "Color") == "4"
    assert value_attr(scenes[2], "TimeSignatureId") == "2"
    assert value_attr(scenes[2], "IsTimeSignatureEnabled") == "true"
    # Separator scene is neutral: no name, no custom color/tempo/time signature.
    assert value_attr(scenes[3], "Color") == "-1"
    assert value_attr(scenes[3], "Tempo") == "120"
    assert value_attr(scenes[3], "IsTempoEnabled") == "false"
    assert value_attr(scenes[3], "TimeSignatureId") == "201"
    assert value_attr(scenes[3], "IsTimeSignatureEnabled") == "false"

    regular = regular_tracks(live)
    assert [(t.tag, t.find("Name/EffectiveName").get("Value")) for t in regular] == [  # type: ignore[union-attr]
        ("MidiTrack", "Gig Keys"),
        ("GroupTrack", "Band"),
        ("MidiTrack", "Keys"),
        ("AudioTrack", "Vox"),
    ]
    assert [t.tag for t in tracks_container(live)][-1] == "ReturnTrack"

    # Existing target track keeps its clip and gets empty slots for the new scenes.
    loaded_gig = track_by_name(live, "Gig Keys")
    assert slot_clip_names(loaded_gig) == ["Gig Clip", None, None, None]
    assert loaded_gig.find("DeviceChain/DeviceChain/Devices/Eq8") is not None

    loaded_band = track_by_name(live, "Band")
    loaded_keys = track_by_name(live, "Keys")
    loaded_vox = track_by_name(live, "Vox")

    # New tracks are empty in the pre-existing target scene, then carry source clips.
    assert slot_clip_names(loaded_keys) == [None, "Keys Intro", None, None]
    assert slot_clip_names(loaded_vox) == [None, None, "Vox Drop", None]
    assert value_attr(loaded_keys, "TrackGroupId") == loaded_band.get("Id")
    assert value_attr(loaded_vox, "TrackGroupId") == "-1"

    # All clip slots and group slots align with the scene Ids.
    scene_ids = [s.get("Id") for s in scenes]
    for track in (loaded_gig, loaded_keys, loaded_vox):
        assert [slot.get("Id") for slot in session_slots(track)] == scene_ids
    assert [slot.get("Id") for slot in loaded_band.findall("Slots/GroupTrackSlot")] == scene_ids

    # Live's FreezeSequencer keeps a parallel slot list that must grow too,
    # for session tracks and group tracks alike.
    for track in (loaded_gig, loaded_keys, loaded_vox, loaded_band):
        frozen_slots = freeze_slots(track)
        assert len(frozen_slots) == 4
        assert [slot.get("Id") for slot in frozen_slots] == scene_ids
        assert all(slot.find("ClipSlot/Value/*") is None for slot in frozen_slots)

    # Source untouched, new track Ids are freshly allocated.
    assert source_path.read_bytes() != b""
    source_live = read_live(source_path)
    assert loaded_keys.get("Id") != track_by_name(source_live, "Keys").get("Id")
    assert loaded_band.get("Id") != track_by_name(source_live, "Band").get("Id")


def test_maps_existing_tracks_and_remaps_clip_automation_by_parameter_path(tmp_path):
    target = GigSetBuilder(returns=["A-Reverb"])
    target.add_scene("Gig 1")
    target.add_scene("Gig 2")
    target_band = target.add_group("Band")
    target_keys = target.add_midi_track(
        "Keys",
        parent=target_band,
        devices=[{"label": "EQ", "params": ["Freq", "Gain"]}],
    )
    target.add_clip(target_keys, 0, "Gig Keys Clip")
    target_vox = target.add_audio_track("Vox", devices=[{"label": "Comp", "params": ["Threshold"]}])
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=["A-Reverb"])
    source.add_scene("Song 1")
    source_band = source.add_group("Band")
    # Same structure, freshly allocated (colliding) Ids.
    source_keys = source.add_midi_track(
        "Keys",
        parent=source_band,
        devices=[{"label": "EQ", "params": ["Freq", "Gain"]}],
    )
    source_vox = source.add_audio_track("Vox", devices=[{"label": "Comp", "params": ["Threshold"]}])
    source.add_clip(
        source_keys,
        0,
        "Song Keys Clip",
        envelopes=[source_keys.targets[("EQ", "Freq")], source_keys.targets[("EQ", "Gain")]],
    )
    source.add_clip(source_vox, 0, "Song Vox Clip", sample_path=str(tmp_path / "vox.wav"))
    (tmp_path / "vox.wav").write_bytes(b"x")
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    summary = report["summary"]
    assert summary["tracks_created"] == 0
    assert summary["tracks_mapped"] == 3
    assert summary["groups_mapped"] == 1
    assert summary["clips_added"] == 2
    assert summary["target_tracks_after"] == summary["target_tracks_before"] == 3

    live = read_live(target_path)
    assert scene_names(live) == ["Gig 1", "Gig 2", "Song 1", ""]
    assert len(regular_tracks(live)) == 3

    keys = track_by_name(live, "Keys")
    assert keys.get("Id") == str(target_keys.id)
    assert slot_clip_names(keys) == ["Gig Keys Clip", None, "Song Keys Clip", None]

    # Clip envelopes now target the *existing* target track's parameters.
    clip = slot_clip(session_slots(keys)[2])
    assert clip is not None
    pids = envelope_target_ids(clip)
    assert pids == [
        str(target_keys.targets[("EQ", "Freq")]),
        str(target_keys.targets[("EQ", "Gain")]),
    ]
    assert str(source_keys.targets[("EQ", "Freq")]) not in pids
    # Clip-local Ids are left untouched.
    assert clip.get("Id") == "0"
    assert clip.find("Notes/KeyTracks/KeyTrack").get("Id") == "0"  # type: ignore[union-attr]

    vox = track_by_name(live, "Vox")
    assert vox.get("Id") == str(target_vox.id)
    assert slot_clip_names(vox) == [None, None, "Song Vox Clip", None]

    band = track_by_name(live, "Band")
    assert band.get("Id") == str(target_band.id)
    scene_ids = [s.get("Id") for s in scene_elements(live)]
    assert [slot.get("Id") for slot in band.findall("Slots/GroupTrackSlot")] == scene_ids


def test_duplicate_names_type_mismatch_and_unmappable_clip_envelopes(tmp_path):
    target = GigSetBuilder(returns=["A-Reverb"])
    target.add_scene("Gig")
    target_keys = target.add_midi_track("Keys", devices=[{"label": "EQ", "params": ["Cutoff"]}])
    target_bass = target.add_audio_track("Bass")
    target.add_clip(target_bass, 0, "Gig Bass")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=["A-Reverb"])
    source.add_scene("Song")
    keys = source.add_midi_track("Keys", devices=[{"label": "EQ", "params": ["Freq"]}])
    source.add_clip(keys, 0, "Keys Clip", envelopes=[keys.targets[("EQ", "Freq")]])
    # Same name as a target *audio* track, but this is a MIDI track.
    source_bass_midi = source.add_midi_track("Bass")
    source.add_clip(source_bass_midi, 0, "Bass MIDI Clip")
    # Duplicate same name/type within the library set -> second one is created.
    source_bass_midi_2 = source.add_midi_track("Bass")
    source.add_clip(source_bass_midi_2, 0, "Bass MIDI Clip 2")
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    set_report = report["sets"][0]
    rows = set_report["tracks"]
    assert [(r["source_name"], r["source_type"], r["action"]) for r in rows] == [
        ("Keys", "MIDI", "mapped"),
        ("Bass", "MIDI", "created"),
        ("Bass", "MIDI", "created"),
    ]
    assert "different type" in rows[1]["note"]
    assert "duplicated" in rows[2]["note"]
    assert set_report["dropped_clip_envelopes"] == 1
    assert any("clip automation" in w for w in report["warnings"])
    assert report["summary"]["tracks_mapped"] == 1
    assert report["summary"]["tracks_created"] == 2

    live = read_live(target_path)
    # The audio track "Bass" was not a valid mapping candidate and keeps no new clip.
    audio_bass = track_by_name(live, "Bass", "AudioTrack")
    assert audio_bass.get("Id") == str(target_bass.id)
    assert slot_clip_names(audio_bass) == ["Gig Bass", None, None]

    mapped_keys = track_by_name(live, "Keys")
    assert mapped_keys.get("Id") == str(target_keys.id)
    clip = slot_clip(session_slots(mapped_keys)[1])
    assert clip is not None
    assert clip.find("Name").get("Value") == "Keys Clip"  # type: ignore[union-attr]
    assert list(clip.iter("ClipEnvelope")) == []  # no dangling target left behind

    midi_basses = tracks_by_name(live, "Bass")
    midi_basses = [t for t in midi_basses if t.tag == "MidiTrack"]
    assert len(midi_basses) == 2
    assert sorted(slot_clip_names(t)[1] for t in midi_basses) == ["Bass MIDI Clip", "Bass MIDI Clip 2"]


def test_multi_source_order_evolving_target_and_duplicate_handling(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig Start")
    target_path = target.write(tmp_path / "Gig.als")

    source_a = GigSetBuilder(returns=[])
    source_a.add_scene("A1")
    source_a.add_scene("A2")
    drums = source_a.add_midi_track("Drums")
    bass_a = source_a.add_midi_track("Bass")
    source_a.add_clip(drums, 0, "Drums A1")
    source_a.add_clip(bass_a, 1, "Bass A2")
    source_a_path = source_a.write(tmp_path / "A.als")

    source_b = GigSetBuilder(returns=[])
    source_b.add_scene("B1")
    bass_b = source_b.add_midi_track("Bass")
    bass_dup = source_b.add_midi_track("Bass")
    lead = source_b.add_midi_track("Lead")
    source_b.add_clip(bass_b, 0, "Bass B1")
    source_b.add_clip(bass_dup, 0, "Bass Dup")
    source_b.add_clip(lead, 0, "Lead B1")
    source_b_path = source_b.write(tmp_path / "B.als")

    report = merge_sets(target_path, [source_a_path, source_b_path])
    assert [s["name"] for s in report["sets"]] == ["A.als", "B.als"]
    assert report["sets"][0]["tracks"][0]["action"] == "created"
    assert [r["action"] for r in report["sets"][1]["tracks"]] == ["mapped", "created", "created"]
    assert "duplicated" in report["sets"][1]["tracks"][1]["note"]
    assert report["summary"]["tracks_created"] == 4
    assert report["summary"]["tracks_mapped"] == 1
    assert report["summary"]["scenes_added"] == 5  # 2 + separator, then 1 + separator
    assert report["summary"]["separator_scenes_added"] == 2
    assert report["summary"]["clips_added"] == 5

    live = read_live(target_path)
    assert scene_names(live) == ["Gig Start", "A1", "A2", "", "B1", ""]
    regular = regular_tracks(live)
    assert [t.find("Name/EffectiveName").get("Value") for t in regular] == [  # type: ignore[union-attr]
        "Drums",
        "Bass",
        "Bass",
        "Lead",
    ]
    drums, bass_one, bass_two, lead_track = regular
    assert slot_clip_names(drums) == [None, "Drums A1", None, None, None, None]
    # Bass created from library set A is reused by library set B.
    assert slot_clip_names(bass_one) == [None, None, "Bass A2", None, "Bass B1", None]
    # The duplicate Bass inside B gets its own track instead of overwriting.
    assert slot_clip_names(bass_two) == [None, None, None, None, "Bass Dup", None]
    assert slot_clip_names(lead_track) == [None, None, None, None, "Lead B1", None]
    assert len({t.get("Id") for t in regular}) == 4


def test_separator_scene_works_across_separate_merge_runs(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")

    def source(name: str, clip_name: str) -> Path:
        builder = GigSetBuilder(returns=[])
        builder.add_scene(name)
        track = builder.add_midi_track("Keys")
        builder.add_clip(track, 0, clip_name)
        return builder.write(tmp_path / f"{name}.als")

    source_a = source("A", "A Clip")
    source_b = source("B", "B Clip")

    first = merge_sets(target_path, [source_a])
    assert first["summary"]["scenes_added"] == 2
    assert first["summary"]["target_scenes_after"] == 3
    second = merge_sets(target_path, [source_b])
    assert second["summary"]["scenes_added"] == 2
    assert second["summary"]["separator_scenes_added"] == 1
    assert second["summary"]["target_scenes_before"] == 3
    assert second["summary"]["target_scenes_after"] == 5

    live = read_live(target_path)
    assert scene_names(live) == ["Gig", "A", "", "B", ""]
    assert slot_clip_names(track_by_name(live, "Keys")) == [None, "A Clip", None, "B Clip", None]


def test_clip_automation_on_new_track_follows_remapped_builtin_targets(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    lead = source.add_midi_track(
        "Lead",
        devices=[{"label": "EQ", "params": ["Freq", "Gain"], "modulation": True}],
        controllers=2,
    )
    freq = lead.targets[("EQ", "Freq")]
    ctrl = lead.targets[("ctrl", "ControllerTargets.1")]
    source.add_clip(lead, 0, "Lead Clip", envelopes=[freq, ctrl])
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["tracks_created"] == 1
    assert report["summary"]["tracks_mapped"] == 0
    assert report["sets"][0]["dropped_clip_envelopes"] == 0

    live = read_live(target_path)
    new_lead = track_by_name(live, "Lead")
    assert new_lead.get("Id") != str(lead.id)
    clip = slot_clip(session_slots(new_lead)[1])
    assert clip is not None
    pids = envelope_target_ids(clip)
    assert len(pids) == 2

    defined = set(global_pointee_ids(new_lead))
    assert set(pids) <= defined
    assert str(freq) not in pids
    assert str(ctrl) not in pids

    # The EQ parameter path now belongs to the new track's remapped AutomationTarget,
    # the second target is the remapped ControllerTargets.1.
    controls = new_lead.find("DeviceChain/MainSequencer/MidiControllers/ControllerTargets.1")
    assert controls is not None
    assert pids[1] == controls.get("Id")


# ---------------------------------------------------------------------------
# Sends, automation and routing
# ---------------------------------------------------------------------------


def test_sends_and_envelopes_are_remapped_to_target_returns_by_name(tmp_path):
    target = GigSetBuilder(returns=["A-Reverb", "B-Delay", "D-FX"])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")

    # Different order + one return that does not exist in the target.
    source = GigSetBuilder(returns=["B-Delay", "A-Reverb", "C-Chorus"])
    source.add_scene("Song")
    keys = source.add_midi_track(
        "Keys",
        devices=[{"label": "EQ", "params": ["Freq"]}],
        sends=[0.5, 0.25, 0.75],
    )
    source.add_clip(keys, 0, "Keys Clip", envelopes=[keys.targets[("EQ", "Freq")]])
    for target_id in keys.send_targets:
        source.add_track_envelope(keys, target_id)
    source.add_track_envelope(keys, keys.targets[("EQ", "Freq")])
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    set_report = report["sets"][0]
    assert set_report["dropped_sends"] == ["C-Chorus"]
    assert any("C-Chorus" in w and "sends" in w for w in report["warnings"])
    assert any("track automation" in w for w in report["warnings"])

    live = read_live(target_path)
    new_keys = track_by_name(live, "Keys")
    holders = new_keys.findall("DeviceChain/Mixer/Sends/TrackSendHolder")
    assert [holder.get("Id") for holder in holders] == ["0", "1", "2"]
    values = send_values(new_keys)
    assert values[0] == pytest.approx(0.25)  # A-Reverb came from source index 1
    assert values[1] == pytest.approx(0.5)  # B-Delay came from source index 0
    assert values[2] == pytest.approx(0.0003162277571)  # neutral send for D-FX
    assert holders[2].find("EnabledByUser").get("Value") == "true"  # type: ignore[union-attr]

    # Send envelopes for matched returns survive and point at the new holders;
    # the envelope for the dropped C-Chorus send and the device envelope remain.
    envelopes = new_keys.findall("AutomationEnvelopes/Envelopes/AutomationEnvelope")
    assert len(envelopes) == 3
    defined = set(global_pointee_ids(new_keys))
    envelope_pids = [e.find("EnvelopeTarget/PointeeId").get("Value") for e in envelopes]  # type: ignore[union-attr]
    assert len(set(envelope_pids)) == 3
    assert all(pid in defined for pid in envelope_pids)
    send_targets = {
        holder.find("Send/AutomationTarget").get("Id")  # type: ignore[union-attr]
        for holder in holders
    }
    assert len(send_targets & set(envelope_pids)) == 2
    # Neutral holder uses fresh target Ids, not the pre-allocated source send Ids.
    assert holders[2].find("Send/AutomationTarget").get("Id") not in {str(i) for i in keys.send_targets}  # type: ignore[union-attr]

    clip = slot_clip(session_slots(new_keys)[1])
    assert clip is not None
    clip_pids = envelope_target_ids(clip)
    assert len(clip_pids) == 1
    assert clip_pids[0] in defined


def test_routing_group_membership_and_return_remap(tmp_path):
    target = GigSetBuilder(returns=["A-Reverb"])
    target.add_scene("Gig")
    target_band = target.add_group("Band")
    target_path = target.write(tmp_path / "Gig.als")
    target_return_id = target.return_specs[0].id

    source = GigSetBuilder(returns=["A-Reverb", "C-Chorus"])
    source.add_scene("Song")
    band = source.add_group("Band")
    keys = source.add_midi_track("Keys", parent=band)
    vox = source.add_audio_track("Vox", parent=band)
    source.add_audio_track("Pad", parent=band)
    source_root = source.build()
    return_ids = {spec.name: spec.id for spec in source.return_specs}

    def set_route(track_name: str, routing: str, value: str) -> None:
        track = next(
            t
            for t in source_root.find("LiveSet/Tracks")
            if t.tag in ("MidiTrack", "AudioTrack")
            and t.find("Name/EffectiveName").get("Value") == track_name  # type: ignore[union-attr]
        )
        track.find(f"DeviceChain/{routing}/Target").set("Value", value)  # type: ignore[union-attr]

    set_route("Keys", "AudioOutputRouting", f"AudioOut/Track.{vox.id}/TrackIn")
    set_route("Vox", "AudioOutputRouting", f"AudioOut/Track.{return_ids['A-Reverb']}/TrackIn")
    set_route("Vox", "AudioInputRouting", f"AudioIn/Track.{keys.id}/PostFx")
    set_route("Pad", "AudioOutputRouting", f"AudioOut/Track.{return_ids['C-Chorus']}/TrackIn")
    source_path = write_root(source_root, tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["tracks_created"] == 3
    assert report["summary"]["tracks_mapped"] == 1
    assert any("routing reference" in w for w in report["warnings"])

    live = read_live(target_path)
    loaded_band = track_by_name(live, "Band")
    loaded_keys = track_by_name(live, "Keys")
    loaded_vox = track_by_name(live, "Vox")
    loaded_pad = track_by_name(live, "Pad")
    assert loaded_band.get("Id") == str(target_band.id)
    assert value_attr(loaded_keys, "TrackGroupId") == str(target_band.id)
    assert value_attr(loaded_vox, "TrackGroupId") == str(target_band.id)
    assert value_attr(loaded_pad, "TrackGroupId") == str(target_band.id)

    assert value_attr(loaded_keys, "DeviceChain/AudioOutputRouting/Target") == (
        f"AudioOut/Track.{loaded_vox.get('Id')}/TrackIn"
    )
    assert value_attr(loaded_vox, "DeviceChain/AudioOutputRouting/Target") == (
        f"AudioOut/Track.{target_return_id}/TrackIn"
    )
    assert value_attr(loaded_vox, "DeviceChain/AudioInputRouting/Target") == (
        f"AudioIn/Track.{loaded_keys.get('Id')}/PostFx"
    )
    # The source output to a return missing in the target falls back to the
    # track's group (Pad is a child of the mapped Band group).
    assert value_attr(loaded_pad, "DeviceChain/AudioOutputRouting/Target") == "AudioOut/GroupTrack"

    scene_ids = [s.get("Id") for s in scene_elements(live)]
    assert [slot.get("Id") for slot in loaded_band.findall("Slots/GroupTrackSlot")] == scene_ids
    assert len(loaded_band.findall("Slots/GroupTrackSlot")) == 3


# ---------------------------------------------------------------------------
# Session-only copying, samples, ids, versions
# ---------------------------------------------------------------------------


def test_arrangement_and_take_lanes_are_not_copied(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    keys = source.add_midi_track("Keys")
    vox = source.add_audio_track("Vox")
    source.add_clip(keys, 0, "Session Keys")
    source.add_clip(vox, 0, "Session Vox", sample_path=str(tmp_path / "vox.wav"))
    (tmp_path / "vox.wav").write_bytes(b"x")
    source.add_arrangement_clip(keys, "ARRANGEMENT-MIDI")
    source.add_arrangement_clip(vox, "ARRANGEMENT-AUDIO")
    source.add_take_lane(keys, "TAKE-MIDI")
    source.add_take_lane(vox, "TAKE-AUDIO")
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["clips_added"] == 2
    merged_text = gzip.decompress(target_path.read_bytes()).decode("utf-8")
    for marker in ("ARRANGEMENT-MIDI", "ARRANGEMENT-AUDIO", "TAKE-MIDI", "TAKE-AUDIO"):
        assert marker not in merged_text

    live = read_live(target_path)
    for name in ("Keys", "Vox"):
        track = track_by_name(live, name)
        assert track.find("TakeLanes/TakeLanes") is not None
        assert len(track.find("TakeLanes/TakeLanes")) == 0
        events = track.find("DeviceChain/MainSequencer/ClipTimeable/ArrangerAutomation/Events")
        if events is None:
            events = track.find("DeviceChain/MainSequencer/Sample/ArrangerAutomation/Events")
        assert events is not None
        assert len(events) == 0
    # Session clips still exist; the separator scene stays empty.
    assert slot_clip_names(track_by_name(live, "Keys")) == [None, "Session Keys", None]
    assert slot_clip_names(track_by_name(live, "Vox")) == [None, "Session Vox", None]

    # The library source file was not modified by stripping.
    source_text = gzip.decompress(source_path.read_bytes()).decode("utf-8")
    for marker in ("ARRANGEMENT-MIDI", "ARRANGEMENT-AUDIO", "TAKE-MIDI", "TAKE-AUDIO"):
        assert marker in source_text


def test_source_relative_sample_paths_are_relinked_and_missing_ones_reported(tmp_path):
    src_dir = tmp_path / "Library"
    (src_dir / "Samples").mkdir(parents=True)
    (src_dir / "Samples" / "loop.wav").write_bytes(b"RIFFloop")

    target_dir = tmp_path / "Gig Project"
    target_dir.mkdir()
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(target_dir / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    vox = source.add_audio_track("Vox")
    pad = source.add_audio_track("Pad")
    source.add_clip(
        vox,
        0,
        "Loop",
        sample_rel="Samples/loop.wav",
        sample_path="/definitely/missing/loop.wav",
    )
    source.add_clip(
        pad,
        0,
        "Gone",
        sample_rel="Samples/gone.wav",
        sample_path="/definitely/missing/gone.wav",
    )
    source_path = source.write(src_dir / "Song.als")

    report = merge_sets(target_path, [source_path])
    set_report = report["sets"][0]
    assert set_report["missing_samples"] == ["gone.wav"]
    assert set_report["relinked_samples"] == 1
    assert any("sample file" in w and "gone.wav" in w for w in report["warnings"])
    assert any("sample path" in note for note in set_report["notes"])

    live = read_live(target_path)
    loop_clip = slot_clip(session_slots(track_by_name(live, "Vox"))[1])
    assert loop_clip is not None
    loop_ref = loop_clip.find("SampleRef/FileRef")
    assert loop_ref is not None
    sample_abs = (src_dir / "Samples" / "loop.wav").resolve()
    assert value_attr(loop_ref, "Path") == sample_abs.as_posix()
    assert value_attr(loop_ref, "RelativePathType") == "1"
    assert value_attr(loop_ref, "RelativePath") == os.path.relpath(sample_abs, target_dir.resolve()).replace(os.sep, "/")
    assert (target_dir / value_attr(loop_ref, "RelativePath")).resolve() == sample_abs
    gone_clip = slot_clip(session_slots(track_by_name(live, "Pad"))[1])
    assert gone_clip is not None
    gone_ref = gone_clip.find("SampleRef/FileRef")
    assert gone_ref is not None
    assert value_attr(gone_ref, "Path") == "/definitely/missing/gone.wav"


def test_sample_links_are_rewritten_for_target_project_folder(tmp_path):
    target_dir = tmp_path / "Gig Project"
    (target_dir / "Samples").mkdir(parents=True)
    source_dir = tmp_path / "Library"
    (source_dir / "MultiTracks").mkdir(parents=True)
    shared_dir = tmp_path / "Shared"
    shared_dir.mkdir()

    internal = source_dir / "MultiTracks" / "LS Loop 1.wav"
    internal.write_bytes(b"RIFFinternal")
    shared = shared_dir / "piano.wav"
    shared.write_bytes(b"RIFFshared")
    target_local = target_dir / "Samples" / "targetlocal.wav"
    target_local.write_bytes(b"RIFFlocal")

    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_vox = target.add_audio_track("Vox")
    target.add_clip(
        target_vox, 0, "Target Existing", sample_rel="Samples/old.wav", sample_path="/old/Samples/old.wav"
    )
    target_path = target.write(target_dir / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    keys = source.add_audio_track("Keys")
    source.add_clip(
        keys, 0, "Source Internal", sample_rel="MultiTracks/LS Loop 1.wav", sample_path=str(internal)
    )
    vox = source.add_audio_track("Vox")
    source.add_clip(vox, 0, "Source Mapped", sample_rel="Samples/old.wav", sample_path=str(shared))
    cello = source.add_audio_track("Cello")
    source.add_clip(
        cello, 0, "Target Local", sample_rel="Elsewhere/local.wav", sample_path=str(target_local)
    )
    source_root = source.build()
    for clip in source_root.iter("AudioClip"):
        clip_name = clip.find("Name").get("Value")  # type: ignore[union-attr]
        file_ref = clip.find("SampleRef/FileRef")
        if file_ref is None:
            continue
        if clip_name == "Source Mapped":
            # External sample: type 1 + path relative to the library project.
            file_ref.find("RelativePathType").set("Value", "1")  # type: ignore[union-attr]
            file_ref.find("RelativePath").set("Value", "../Shared/piano.wav")  # type: ignore[union-attr]
            file_ref.find("Path").set("Value", str(shared))  # type: ignore[union-attr]
        elif clip_name == "Target Local":
            # Source-relative path is stale, absolute Path still finds the file.
            file_ref.find("RelativePathType").set("Value", "3")  # type: ignore[union-attr]
            file_ref.find("RelativePath").set("Value", "Elsewhere/local.wav")  # type: ignore[union-attr]
            file_ref.find("Path").set("Value", str(target_local))  # type: ignore[union-attr]
    source_path = write_root(source_root, source_dir / "Song.als")

    report = merge_sets(target_path, [source_path])
    set_report = report["sets"][0]
    assert set_report["missing_samples"] == []
    assert set_report["relinked_samples"] == 2  # external mapped ref already matched target-relative
    assert report["warnings"] == []

    live = read_live(target_path)
    target_root = target_dir.resolve()

    # 1) Project-internal library sample now points from the gig folder back
    #    to the original file (external reference, RelativePathType 1).
    keys_clip = slot_clip(session_slots(track_by_name(live, "Keys"))[1])
    assert keys_clip is not None
    keys_ref = keys_clip.find("SampleRef/FileRef")
    assert keys_ref is not None
    assert value_attr(keys_ref, "RelativePathType") == "1"
    assert value_attr(keys_ref, "RelativePath") == os.path.relpath(internal.resolve(), target_root).replace(os.sep, "/")
    assert value_attr(keys_ref, "Path") == internal.resolve().as_posix()
    assert (target_root / value_attr(keys_ref, "RelativePath")).resolve() == internal.resolve()

    # 2) External library sample is re-expressed relative to the gig folder and
    #    does not overwrite the existing target clip's own reference.
    vox_track = track_by_name(live, "Vox")
    existing_clip = slot_clip(session_slots(vox_track)[0])
    assert existing_clip is not None
    existing_ref = existing_clip.find("SampleRef/FileRef")
    assert existing_ref is not None
    assert value_attr(existing_ref, "RelativePath") == "Samples/old.wav"
    assert value_attr(existing_ref, "Path") == "/old/Samples/old.wav"
    mapped_clip = slot_clip(session_slots(vox_track)[1])
    assert mapped_clip is not None
    mapped_ref = mapped_clip.find("SampleRef/FileRef")
    assert mapped_ref is not None
    assert value_attr(mapped_ref, "RelativePathType") == "1"
    assert value_attr(mapped_ref, "RelativePath") == os.path.relpath(shared.resolve(), target_root).replace(os.sep, "/")
    assert (target_root / value_attr(mapped_ref, "RelativePath")).resolve() == shared.resolve()

    # 3) A sample that already lives inside the gig project folder stays a
    #    project-relative reference (RelativePathType 3).
    cello_clip = slot_clip(session_slots(track_by_name(live, "Cello"))[1])
    assert cello_clip is not None
    cello_ref = cello_clip.find("SampleRef/FileRef")
    assert cello_ref is not None
    assert value_attr(cello_ref, "RelativePathType") == "3"
    assert value_attr(cello_ref, "RelativePath") == "Samples/targetlocal.wav"
    assert (target_root / value_attr(cello_ref, "RelativePath")).resolve() == target_local.resolve()


def test_pointee_ids_are_unique_and_next_pointee_is_bumped(tmp_path):
    target = GigSetBuilder(returns=["A-Reverb"], start_id=500, next_pointee_extra=200)
    target_sid = target.add_scene("Gig")
    target_track = target.add_midi_track("Keys", devices=[{"label": "EQ", "params": ["Freq"]}])
    target.add_clip(target_track, 0, "Gig Clip")
    target_path = target.write(tmp_path / "Gig.als")

    # Stale/low NextPointeeId in the target must not lead to collisions.
    target_root = read_root(target_path)
    target_root.find("LiveSet/NextPointeeId").set("Value", "3")  # type: ignore[union-attr]
    write_root(target_root, target_path)

    source = GigSetBuilder(returns=["A-Reverb"], start_id=500)
    source.add_scene("Song 1")
    source.add_scene("Song 2")
    band = source.add_group("Band")
    keys = source.add_midi_track(
        "Keys", parent=band, devices=[{"label": "EQ", "params": ["Freq", "Gain"]}]
    )
    lead = source.add_midi_track(
        "Lead", parent=band, devices=[{"label": "EQ", "params": ["Freq"]}], controllers=2
    )
    source.add_clip(keys, 0, "Keys Clip", envelopes=[keys.targets[("EQ", "Freq")]])
    source.add_clip(lead, 1, "Lead Clip", envelopes=[lead.targets[("EQ", "Freq")]])
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    assert report["written"] is True

    root = read_root(target_path)
    live = live_set(root)
    next_pointee = int(live.find("NextPointeeId").get("Value"))  # type: ignore[arg-type]
    all_ids = global_pointee_ids(live)
    assert len(all_ids) == len(set(all_ids))
    track_ids = [
        t.get("Id")
        for t in tracks_container(live)
        if t.tag in ("AudioTrack", "MidiTrack", "GroupTrack", "ReturnTrack")
    ]
    assert len(track_ids) == len(set(track_ids))
    scene_ids = [s.get("Id") for s in scene_elements(live)]
    assert len(scene_ids) == len(set(scene_ids))
    # NextPointeeId is above every Id attribute in the merged document.
    every_id = [
        int(v)
        for element in live.iter()
        for key, v in element.attrib.items()
        if key in ("Id", "PointeeId") and v.lstrip("-").isdigit()
    ]
    assert next_pointee > max(every_id)
    # Target's old clip and scene are still intact.
    assert target_sid == int(scene_ids[0])
    assert slot_clip_names(track_by_name(live, "Keys"))[0] == "Gig Clip"


def test_preflight_writes_nothing_and_creates_no_backup(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")
    before = target_path.read_bytes()

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    track = source.add_midi_track("Lead")
    source.add_clip(track, 0, "Lead Clip")
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path], apply=False)
    assert report["written"] is False
    assert report["backup_path"] is None
    assert report["summary"]["scenes_added"] == 2  # song scene + separator
    assert report["summary"]["clips_added"] == 1
    assert report["summary"]["target_scenes_after"] == 3
    assert target_path.read_bytes() == before
    assert not (tmp_path / "Backup").exists()


def test_version_rules_and_schema_warning(tmp_path):
    def simple(name: str, creator: str, schema: str) -> Path:
        builder = GigSetBuilder(creator=creator, schema=schema, returns=[])
        builder.add_scene(name)
        builder.add_midi_track(f"Track {name}")
        return builder.write(tmp_path / f"{name.replace(' ', '_')}.als")

    target_11 = simple("Target 11", "Ableton Live 11.3.13", "11.0_11300")
    source_11 = simple("Source 11", "Ableton Live 11.1.5", "11.0_436")
    report = merge_sets(target_11, [source_11], apply=False)
    assert report["summary"]["tracks_created"] == 1
    assert any("11.1.5" in w for w in report["warnings"])

    target_12 = simple("Target 12", "Ableton Live 12.2.1", "12.0_12203")
    source_12 = simple("Source 12", "Ableton Live 12.3.2", "12.0_12300")
    report = merge_sets(target_12, [source_12], apply=False)
    assert any("12.3.2" in w for w in report["warnings"])

    before = target_11.read_bytes()
    with pytest.raises(AlsError, match="Live major version"):
        merge_sets(target_11, [source_12])
    assert target_11.read_bytes() == before


def test_stale_slot_ids_are_handled_positionally(tmp_path):
    """Live 12.4 sets can carry slot Ids that differ from their scene Ids.

    The slot at position N belongs to scene N regardless of its Id.  Both the
    library set and the target must load, and new slots are appended by position.
    """
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig 0")
    target.add_scene("Gig 1")
    target.add_group("Band")
    target_next = target.add_midi_track(
        "NEXT", devices=[{"label": "EQ", "params": ["Freq"]}]
    )
    target.add_clip(target_next, 1, "Gig NEXT Old")
    target_path = target.write(tmp_path / "Gig.als")

    # Reproduce the stale-Id pattern seen in real Live 12.4 sets.
    target_root = read_root(target_path)
    target_slots = target_root.findall(
        "LiveSet/Tracks/MidiTrack/DeviceChain/MainSequencer/ClipSlotList/ClipSlot"
    )
    target_slots[0].set("Id", "7001")
    target_slots[1].set("Id", "7002")
    target_freeze = target_root.findall(
        "LiveSet/Tracks/MidiTrack/DeviceChain/FreezeSequencer/ClipSlotList/ClipSlot"
    )
    target_freeze[0].set("Id", "7001")
    target_freeze[1].set("Id", "7002")
    for group_slot, stale in zip(
        target_root.findall("LiveSet/Tracks/GroupTrack/Slots/GroupTrackSlot"), ("0", "99")
    ):
        group_slot.set("Id", stale)
    write_root(target_root, target_path)

    source = GigSetBuilder(returns=[])
    source.add_scene("Song 0")
    source.add_scene("Song 1")
    source.add_scene("Song 2")
    source.add_group("Band")
    source_next = source.add_midi_track(
        "NEXT", devices=[{"label": "EQ", "params": ["Freq"]}]
    )
    source.add_clip(source_next, 1, "Song NEXT Middle")
    lead = source.add_midi_track("Lead")
    source.add_clip(lead, 2, "Song Lead Last")
    source_path = source.write(tmp_path / "Song.als")

    source_root = read_root(source_path)
    source_slots = source_root.findall(
        f"LiveSet/Tracks/MidiTrack[@Id='{source_next.id}']/DeviceChain/MainSequencer/ClipSlotList/ClipSlot"
    )
    for slot, stale in zip(source_slots, ("500", "501", "502")):
        slot.set("Id", stale)
    for group_slot, stale in zip(
        source_root.findall("LiveSet/Tracks/GroupTrack/Slots/GroupTrackSlot"), ("600", "601", "602")
    ):
        group_slot.set("Id", stale)
    write_root(source_root, source_path)

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["scenes_added"] == 4  # 3 song scenes + separator
    assert report["summary"]["clips_added"] == 2
    assert report["summary"]["tracks_mapped"] == 2
    assert report["summary"]["tracks_created"] == 1
    assert report["summary"]["target_scenes_after"] == 6

    live = read_live(target_path)
    assert scene_names(live) == ["Gig 0", "Gig 1", "Song 0", "Song 1", "Song 2", ""]
    all_scene_ids = [scene.get("Id") for scene in scene_elements(live)]
    new_scene_ids = all_scene_ids[2:]

    # The stale slot Ids of the target/source (7001/7002, 500…) are repaired:
    # every slot Id now equals the Scene Id at the same position.
    mapped = track_by_name(live, "NEXT")
    mapped_slots = session_slots(mapped)
    assert [slot.get("Id") for slot in mapped_slots] == all_scene_ids
    assert slot_clip_names(mapped) == [None, "Gig NEXT Old", None, "Song NEXT Middle", None, None]

    # Newly created tracks are normalised to the destination scene Ids as well.
    created = track_by_name(live, "Lead")
    created_slots = session_slots(created)
    assert [slot.get("Id") for slot in created_slots] == all_scene_ids
    assert slot_clip_names(created) == [None, None, None, None, "Song Lead Last", None]

    # FreezeSequencer slot lists stay in sync for mapped and created tracks.
    mapped_freeze = freeze_slots(mapped)
    assert [slot.get("Id") for slot in mapped_freeze] == all_scene_ids
    assert all(slot.find("ClipSlot/Value/*") is None for slot in mapped_freeze)
    created_freeze = freeze_slots(created)
    assert [slot.get("Id") for slot in created_freeze] == all_scene_ids
    assert all(slot.find("ClipSlot/Value/*") is None for slot in created_freeze)

    # Clips follow slot position, and group slots carry the canonical scene Ids.
    band = track_by_name(live, "Band")
    assert [slot.get("Id") for slot in group_slots(band)] == all_scene_ids
    assert [slot.get("Id") for slot in freeze_slots(band)] == all_scene_ids
    assert mapped_slots[4].get("Id") == new_scene_ids[2]
    assert mapped_slots[3].get("Id") == new_scene_ids[1]


def test_copied_lom_ids_are_remapped_to_fresh_unique_values(tmp_path):
    def set_lom(element: ET.Element, value: int) -> None:
        lom = element.find("LomId")
        if lom is None:
            lom = ET.Element("LomId")
            element.insert(0, lom)
        lom.set("Value", str(value))

    def get_lom(element: ET.Element) -> int:
        lom = element.find("LomId")
        assert lom is not None
        return int(lom.get("Value"))

    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_keys = target.add_midi_track("Keys")
    target.add_clip(target_keys, 0, "Gig Clip")
    target_root = target.build()
    set_lom(scene_elements(live_set(target_root))[0], 500)
    target_clip_before = slot_clip(session_slots(target_keys.element)[0])
    assert target_clip_before is not None
    set_lom(target_clip_before, 501)
    target_path = write_root(target_root, tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("S0")
    source.add_scene("S1")
    keys = source.add_midi_track("Keys")
    source.add_clip(keys, 0, "S0 Clip")
    source.add_clip(keys, 1, "S1 Clip")
    lead = source.add_midi_track("Lead")
    source.add_clip(lead, 0, "Lead Clip")
    source_root = source.build()
    source_scenes = scene_elements(live_set(source_root))
    set_lom(source_scenes[0], 10)
    set_lom(source_scenes[1], 11)
    set_lom(keys.element, 30)
    set_lom(lead.element, 31)
    next_clip_lom = 20
    for clip in source_root.iter("MidiClip"):
        set_lom(clip, next_clip_lom)
        next_clip_lom += 1
    source_lom_ids = {10, 11, 20, 21, 22, 30, 31}
    source_path = write_root(source_root, tmp_path / "Song.als")

    merge_sets(target_path, [source_path])
    live = read_live(target_path)

    # Existing target LOM ids are untouched.
    assert get_lom(scene_elements(live)[0]) == 500
    assert get_lom(slot_clip(session_slots(track_by_name(live, "Keys"))[0])) == 501  # type: ignore[arg-type]

    # Every copied scene, clip and new track got a fresh LOM id above all old ids.
    copied_elements: list[ET.Element] = []
    copied_elements.extend(scene_elements(live)[1:])  # new song scenes + separator
    keys_track = track_by_name(live, "Keys")
    copied_elements.extend(slot_clip(slot) for slot in session_slots(keys_track)[1:] if slot_clip(slot) is not None)  # type: ignore[arg-type]
    lead_track = track_by_name(live, "Lead")
    copied_elements.append(lead_track)
    copied_elements.extend(slot_clip(slot) for slot in session_slots(lead_track) if slot_clip(slot) is not None)  # type: ignore[arg-type]

    copied_loms = [get_lom(element) for element in copied_elements]
    nonzero_copied_loms = [value for value in copied_loms if value > 0]
    assert nonzero_copied_loms
    assert all(value > 501 for value in nonzero_copied_loms)
    assert not (set(nonzero_copied_loms) & source_lom_ids)
    # Every copied scene, including the generated separator, gets a real handle.
    assert copied_loms.count(0) == 0
    scene_loms = [get_lom(scene) for scene in scene_elements(live)[1:]]
    assert all(value > 501 for value in scene_loms)
    assert len(scene_loms) == len(set(scene_loms))

    # All non-zero LOM ids in the merged set are now globally unique.
    all_loms = [int(lom.get("Value")) for lom in live.iter("LomId") if lom.get("Value") not in (None, "0")]
    assert len(all_loms) == len(set(all_loms))
    assert set(all_loms) >= {500, 501, *nonzero_copied_loms}


def test_scenes_with_zero_lom_id_and_repeated_references_are_repaired(tmp_path):
    """Zero scene handles (e.g. imported sets) and Max ref pairs are fixed."""
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    keys = target.add_midi_track("Keys")
    target.add_clip(keys, 0, "Gig Clip")
    target_root = target.build()
    target_scenes = scene_elements(live_set(target_root))
    target_scenes[0].find("LomId").set("Value", "500")  # type: ignore[union-attr]
    target_path = write_root(target_root, tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    lead = source.add_midi_track("Lead")
    source.add_clip(lead, 0, "Lead Clip")
    source_root = source.build()
    # Source scenes carry LomId 0, while the copied track has a paired Max
    # reference that must keep sharing its LomId.
    for scene in scene_elements(live_set(source_root)):
        scene.find("LomId").set("Value", "0")  # type: ignore[union-attr]
    devices = lead.element.find("DeviceChain/DeviceChain/Devices")
    assert devices is not None
    device = ET.SubElement(devices, "MxDeviceAudioEffect")
    ET.SubElement(device, "LomId", {"Value": "77"})
    refs = ET.SubElement(ET.SubElement(device, "IdRefList"), "MxDIdRef", {"Id": "0"})
    ET.SubElement(refs, "LomId", {"Value": "77"})
    source_path = write_root(source_root, tmp_path / "Song.als")

    merge_sets(target_path, [source_path])
    live = read_live(target_path)

    scene_loms = [
        int(scene.find("LomId").get("Value"))  # type: ignore[union-attr]
        for scene in scene_elements(live)[1:]
    ]
    assert all(value > 500 for value in scene_loms)
    assert len(scene_loms) == len(set(scene_loms))

    copied_lead = track_by_name(live, "Lead")
    assert copied_lead is not None
    copied_device = copied_lead.find("DeviceChain/DeviceChain/Devices/MxDeviceAudioEffect")
    assert copied_device is not None
    device_lom = copied_device.find("LomId").get("Value")  # type: ignore[union-attr]
    ref_lom = copied_device.find("IdRefList/MxDIdRef/LomId").get("Value")  # type: ignore[union-attr]
    assert int(device_lom) > 500
    assert ref_lom == device_lom


def test_older_group_freeze_slot_lists_stay_empty(tmp_path):
    """Older sets keep an empty FreezeSequencer slot list on group tracks."""
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target.add_group("Band")

    sample_file = tmp_path / "lead.wav"
    sample_file.write_bytes(b"RIFFlead")
    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    source.add_group("Band")
    lead = source.add_audio_track("Lead")
    source.add_clip(lead, 0, "Lead Clip", sample_path=str(sample_file))

    def empty_group_freeze(builder: GigSetBuilder, name: str) -> Path:
        root = builder.build()
        for container in root.findall(
            "LiveSet/Tracks/GroupTrack/DeviceChain/FreezeSequencer/ClipSlotList"
        ):
            for child in list(container):
                container.remove(child)
        return write_root(root, tmp_path / name)

    target_path = empty_group_freeze(target, "Gig.als")
    source_path = empty_group_freeze(source, "Song.als")
    assert inspect_als(target_path)["group_count"] == 1
    assert inspect_als(source_path)["group_count"] == 1

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["scenes_added"] == 2  # song scene + separator
    assert report["summary"]["groups_mapped"] == 1
    assert report["summary"]["tracks_created"] == 1
    live = read_live(target_path)
    band = track_by_name(live, "Band")
    band_freeze = band.find("DeviceChain/FreezeSequencer/ClipSlotList")
    assert band_freeze is not None
    assert band_freeze.findall("ClipSlot") == []
    lead_track = track_by_name(live, "Lead")
    assert len(freeze_slots(lead_track)) == 3
    assert slot_clip_names(lead_track) == [None, "Lead Clip", None]


def test_older_sets_without_freeze_slot_lists_still_merge(tmp_path):
    """Older Live 11/12 schemas may omit FreezeSequencer ClipSlotLists entirely."""
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target.add_midi_track("Keys", devices=[{"label": "EQ", "params": ["Freq"]}])

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    source.add_midi_track("Keys", devices=[{"label": "EQ", "params": ["Freq"]}])
    source.add_midi_track("Lead")

    def strip_freeze(builder: GigSetBuilder, name: str) -> Path:
        root = builder.build()
        for parent in root.iter():
            for child in list(parent):
                if child.tag == "FreezeSequencer":
                    parent.remove(child)
        return write_root(root, tmp_path / name)

    target_path = strip_freeze(target, "Gig.als")
    source_path = strip_freeze(source, "Song.als")

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["scenes_added"] == 2  # song scene + separator
    assert report["summary"]["tracks_created"] == 1
    assert report["summary"]["tracks_mapped"] == 1
    live = read_live(target_path)
    for name in ("Keys", "Lead"):
        track = track_by_name(live, name)
        assert track.find("DeviceChain/FreezeSequencer") is None
        assert freeze_slots(track) == []


def test_new_children_of_existing_groups_keep_group_blocks_contiguous(tmp_path):
    """A new child of an existing target group must be inserted inside that group.

    Appending it at the end of the track list makes Live reject the set with
    "Track grouping corrupt".
    """
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    mid = target.add_group("Mid")
    target.add_audio_track("Existing", parent=mid)
    target.add_audio_track("After")  # ungrouped track after the group block
    other = target.add_group("Other")
    target.add_audio_track("OtherChild", parent=other)
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    src_mid = source.add_group("Mid")
    source.add_audio_track("NewA", parent=src_mid)
    src_sub = source.add_group("SubNew", parent=src_mid)  # new group inside mapped group
    source.add_midi_track("SubChild", parent=src_sub)
    source.add_audio_track("NewB")  # new top-level track
    source.add_group("NewGroup")
    source.add_midi_track("NewChild", parent=source.tracks[-1])
    src_other = source.add_group("Other")
    source.add_audio_track("NewOtherChild", parent=src_other)
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path])
    assert report["summary"]["groups_mapped"] == 2
    assert report["summary"]["groups_created"] == 2
    assert report["summary"]["tracks_created"] == 7

    live = read_live(target_path)
    order = [
        (track.tag, track.find("Name/EffectiveName").get("Value"))  # type: ignore[union-attr]
        for track in regular_tracks(live)
    ]
    assert [name for _, name in order] == [
        "Mid",
        "Existing",
        "NewA",  # inserted at the end of the mapped "Mid" block
        "SubNew",  # new subgroup nested inside the mapped "Mid" block
        "SubChild",
        "After",
        "Other",
        "OtherChild",
        "NewOtherChild",  # inserted at the end of the mapped "Other" block
        "NewB",
        "NewGroup",
        "NewChild",
    ]
    assert value_attr(track_by_name(live, "NewA"), "TrackGroupId") == str(mid.id)
    assert value_attr(track_by_name(live, "SubNew"), "TrackGroupId") == str(mid.id)
    assert value_attr(track_by_name(live, "SubChild"), "TrackGroupId") == track_by_name(live, "SubNew").get("Id")
    assert value_attr(track_by_name(live, "NewOtherChild"), "TrackGroupId") == str(other.id)
    new_group = track_by_name(live, "NewGroup")
    assert value_attr(new_group, "TrackGroupId") == "-1"
    assert value_attr(track_by_name(live, "NewChild"), "TrackGroupId") == new_group.get("Id")


def test_grouping_corruption_is_detected_on_load(tmp_path):
    builder = GigSetBuilder(returns=[])
    builder.add_scene("Gig")
    group = builder.add_group("Group")
    builder.add_audio_track("Child", parent=group)
    builder.add_audio_track("After")
    root = builder.build()
    tracks = root.find("LiveSet/Tracks")
    assert tracks is not None
    child = next(
        t for t in tracks if t.tag == "AudioTrack" and t.find("Name/EffectiveName").get("Value") == "Child"  # type: ignore[union-attr]
    )
    tracks.remove(child)
    tracks.append(child)  # now "Child" sits after "After", outside its group block
    path = write_root(root, tmp_path / "BrokenGrouping.als")
    with pytest.raises(AlsError, match="track grouping"):
        read_live(path)


def test_audio_transpose_warp_modes_and_name_exclusions(tmp_path):
    sample_file = tmp_path / "stem.wav"
    sample_file.write_bytes(b"RIFFstem")

    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")

    # name, initial PitchCoarse, initial WarpMode, initial IsWarped
    specs = [
        ("Loop 1", 0, 0, False),
        ("Drums", 2, 0, False),
        ("Percussion 2", -1, 0, False),
        ("Bass", 1, 0, False),
        ("Keys 1", 46, 0, False),
        ("LTC 00:00", 0, 1, False),
        ("BGVS 1", 0, 0, False),
        ("Vocal Chops", 0, 4, False),
        ("Out Vox", 0, 0, False),
        ("Choir 1", 0, 0, False),
        ("Alto 1", 0, 0, False),
        ("Sopran 1", 0, 0, False),
    ]
    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    for name, pitch, warp_mode, is_warped in specs:
        track = source.add_audio_track(name)
        source.add_clip(
            track,
            0,
            f"{name} Clip",
            sample_rel="Samples/stem.wav",
            sample_path=str(sample_file),
            pitch_coarse=pitch,
            warp_mode=warp_mode,
            is_warped=is_warped,
        )
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path], transpose=5)
    set_report = report["sets"][0]
    assert set_report["transpose"] == 5
    assert set_report["warped_audio_clips"] == 11  # all except the untouched LTC track
    assert set_report["transposed_audio_clips"] == 8
    assert set_report["transpose_excluded_tracks"] == [
        "Loop 1",
        "Drums",
        "Percussion 2",
        "LTC 00:00",
    ]
    assert report["summary"]["transposed_clips"] == 8
    assert report["summary"]["warped_audio_clips"] == 11
    assert any("audio clip transposition" in w and "limited" in w for w in report["warnings"])

    rows = {row["source_name"]: row for row in set_report["tracks"]}
    assert rows["Loop 1"]["transpose"] == "excluded"
    assert rows["Drums"]["transpose"] == "excluded"
    assert rows["Percussion 2"]["transpose"] == "excluded"
    assert rows["LTC 00:00"]["transpose"] == "excluded"
    assert rows["LTC 00:00"]["warp_mode"] == "Timecode (unchanged)"
    assert rows["Bass"]["transpose"] == "applied"
    assert rows["Bass"]["warp_mode"] == "Complex"
    assert rows["Bass"]["transposed_clips"] == 1
    assert rows["BGVS 1"]["warp_mode"] == "Complex Pro"
    assert rows["Alto 1"]["warp_mode"] == "Complex Pro"
    assert rows["Sopran 1"]["warp_mode"] == "Complex Pro"
    assert rows["Loop 1"]["warp_mode"] == "Complex"

    live = read_live(target_path)
    vocal_tracks = {"BGVS 1", "Vocal Chops", "Out Vox", "Choir 1", "Alto 1", "Sopran 1"}
    excluded = {"Loop 1": 0, "Drums": 2, "Percussion 2": -1}
    expected_pitch = {
        "Bass": 6,
        "Keys 1": 48,  # 46 + 5 clamped to +48
        "Loop 1": 0,
        "Drums": 2,
        "Percussion 2": -1,
    }
    for name, _, _, _ in specs:
        track = track_by_name(live, name)
        clip = slot_clip(session_slots(track)[1])
        assert clip is not None, name
        if name == "LTC 00:00":
            # Timecode protection: neither warped nor transposed.
            assert clip_is_warped(clip) is False, name
            assert clip_warp_mode(clip) == 1, name
            assert clip_pitch(clip) == 0, name
            continue
        assert clip_is_warped(clip) is True, name
        assert clip_warp_mode(clip) == (6 if name in vocal_tracks else 4), name
        if name in excluded:
            assert clip_pitch(clip) == excluded[name], name
        elif name in expected_pitch:
            assert clip_pitch(clip) == expected_pitch[name], name
        else:
            assert clip_pitch(clip) == 5, name


def test_midi_transpose_on_mapped_and_new_tracks_with_exclusion(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig 1")
    target.add_scene("Gig 2")
    target_keys = target.add_midi_track("Keys")
    target.add_clip(target_keys, 0, "Gig Keys", midi_keys=[60])
    target_drum_loop = target.add_midi_track("Drum Loop")
    target.add_clip(target_drum_loop, 0, "Gig Drums", midi_keys=[60, 61])
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    keys = source.add_midi_track("Keys")
    source.add_clip(keys, 0, "Song Keys", midi_keys=[60, 64, 67])
    drum_loop = source.add_midi_track("Drum Loop")
    source.add_clip(drum_loop, 0, "Song Drums", midi_keys=[36, 38])
    guide = source.add_midi_track("Guide")
    source.add_clip(guide, 0, "Song Guide", midi_keys=[120, 126])
    source_path = source.write(tmp_path / "Song.als")

    report = merge_sets(target_path, [source_path], transpose=[5])
    set_report = report["sets"][0]
    assert set_report["transpose"] == 5
    assert set_report["transposed_midi_clips"] == 2
    assert set_report["transpose_excluded_tracks"] == ["Drum Loop"]
    assert report["summary"]["transposed_clips"] == 2
    assert any("MIDI note" in w and "limited" in w for w in report["warnings"])

    rows = {row["source_name"]: row for row in set_report["tracks"]}
    assert rows["Keys"]["action"] == "mapped"
    assert rows["Keys"]["transpose"] == "applied"
    assert rows["Keys"]["warp_mode"] is None
    assert rows["Keys"]["transposed_clips"] == 1
    assert rows["Drum Loop"]["action"] == "mapped"
    assert rows["Drum Loop"]["transpose"] == "excluded"
    assert rows["Drum Loop"]["transposed_clips"] == 0
    assert rows["Guide"]["action"] == "created"
    assert rows["Guide"]["transposed_clips"] == 1

    live = read_live(target_path)
    # Existing target clips stay untouched.
    target_keys_clip = slot_clip(session_slots(track_by_name(live, "Keys"))[0])
    assert target_keys_clip is not None
    assert clip_midi_keys(target_keys_clip) == [60]
    # Appended clip on the mapped track is transposed.
    mapped_keys_clip = slot_clip(session_slots(track_by_name(live, "Keys"))[2])
    assert mapped_keys_clip is not None
    assert clip_midi_keys(mapped_keys_clip) == [65, 69, 72]
    # Excluded track is appended untouched.
    mapped_drum_clip = slot_clip(session_slots(track_by_name(live, "Drum Loop"))[2])
    assert mapped_drum_clip is not None
    assert clip_midi_keys(mapped_drum_clip) == [36, 38]
    existing_drum_clip = slot_clip(session_slots(track_by_name(live, "Drum Loop"))[0])
    assert existing_drum_clip is not None
    assert clip_midi_keys(existing_drum_clip) == [60, 61]
    # New track: empty for target scenes, then the transposed clip, then the separator;
    # notes clamp at 127.
    guide_track = track_by_name(live, "Guide")
    assert [slot_clip(slot) is None for slot in session_slots(guide_track)] == [True, True, False, True]
    new_guide_clip = slot_clip(session_slots(guide_track)[2])
    assert new_guide_clip is not None
    assert clip_midi_keys(new_guide_clip) == [125, 127]


def test_transpose_is_per_source_and_zero_still_warps(tmp_path):
    sample_file = tmp_path / "stem.wav"
    sample_file.write_bytes(b"RIFFstem")

    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")

    def make_source(name: str, track_name: str, clip_name: str) -> Path:
        builder = GigSetBuilder(returns=[])
        builder.add_scene(name)
        track = builder.add_audio_track(track_name)
        builder.add_clip(
            track,
            0,
            clip_name,
            sample_rel="Samples/stem.wav",
            sample_path=str(sample_file),
            pitch_coarse=0,
            warp_mode=0,
            is_warped=False,
        )
        return builder.write(tmp_path / f"{name}.als")

    source_a = make_source("A", "Bass", "Bass A")
    source_b = make_source("B", "Bass", "Bass B")
    source_c = make_source("C", "Keys", "Keys C")

    report = merge_sets(target_path, [source_a, source_b, source_c], transpose=[5, -2, 0])
    assert [s["transpose"] for s in report["sets"]] == [5, -2, 0]
    assert [s["transposed_audio_clips"] for s in report["sets"]] == [1, 1, 0]
    assert [s["warped_audio_clips"] for s in report["sets"]] == [1, 1, 1]
    assert report["summary"]["tracks_created"] == 2
    assert report["summary"]["tracks_mapped"] == 1
    assert report["summary"]["transposed_clips"] == 2

    live = read_live(target_path)
    # Scenes: Gig, A, sep, B, sep, C, sep.
    assert scene_names(live) == ["Gig", "A +5", "", "B -2", "", "C", ""]
    bass_1 = track_by_name(live, "Bass")
    bass_slots = session_slots(bass_1)
    assert len(bass_slots) == 7
    assert slot_clip(bass_slots[0]) is None
    clip_a = slot_clip(bass_slots[1])
    assert clip_a is not None
    assert slot_clip(bass_slots[2]) is None  # separator after A
    clip_b = slot_clip(bass_slots[3])
    assert clip_b is not None
    assert all(slot_clip(slot) is None for slot in bass_slots[4:])
    assert clip_pitch(clip_a) == 5
    assert clip_pitch(clip_b) == -2
    assert clip_is_warped(clip_a) and clip_is_warped(clip_b)
    assert clip_warp_mode(clip_a) == 4 and clip_warp_mode(clip_b) == 4

    keys_track = track_by_name(live, "Keys")
    keys_slots = session_slots(keys_track)
    assert len(keys_slots) == 7
    assert all(slot_clip(slot) is None for slot in keys_slots[:5])
    clip_c = slot_clip(keys_slots[5])
    assert clip_c is not None
    assert clip_pitch(clip_c) == 0  # transpose 0: no pitch change …
    assert clip_is_warped(clip_c) is True  # … but the clip is still warped/Complex
    assert clip_warp_mode(clip_c) == 4
    set_c = report["sets"][2]
    row_c = set_c["tracks"][0]
    assert row_c["transpose"] == "applied"
    assert row_c["transposed_clips"] == 0
    assert row_c["warp_mode"] == "Complex"


def test_invalid_transpose_values_are_rejected_without_writing(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")
    before = target_path.read_bytes()

    source_a = make_basic_set(tmp_path / "A.als")
    builder_b = GigSetBuilder(returns=[])
    builder_b.add_scene("B")
    builder_b.add_midi_track("Lead")
    source_b = builder_b.write(tmp_path / "B.als")

    with pytest.raises(AlsError, match="one transposition"):
        merge_sets(target_path, [source_a, source_b], transpose=[5], apply=False)
    with pytest.raises(AlsError, match="between -12 and \\+12"):
        merge_sets(target_path, [source_a], transpose=25, apply=False)
    with pytest.raises(AlsError, match="between -12 and \\+12"):
        merge_sets(target_path, [source_a], transpose=[-25], apply=False)
    with pytest.raises(AlsError, match="whole number"):
        merge_sets(target_path, [source_a], transpose=[1.5], apply=False)
    with pytest.raises(AlsError, match="whole number"):
        merge_sets(target_path, [source_a], transpose=[True], apply=False)
    assert target_path.read_bytes() == before


def test_validation_errors_leave_target_untouched(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_path = target.write(tmp_path / "Gig.als")
    before = target_path.read_bytes()

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    source.add_midi_track("Lead")
    source_path = source.write(tmp_path / "Song.als")

    # Same file as source and target.
    with pytest.raises(AlsError, match="both source and target"):
        merge_sets(target_path, [target_path])

    # Duplicate source.
    with pytest.raises(AlsError, match="more than once"):
        merge_sets(target_path, [source_path, source_path])

    # Missing source.
    with pytest.raises(AlsError, match="not found"):
        merge_sets(target_path, [tmp_path / "nope.als"])

    # Wrong extension.
    not_als = tmp_path / "song.txt"
    not_als.write_text("x")
    with pytest.raises(AlsError, match="\\.als"):
        merge_sets(target_path, [not_als])

    # No sources.
    with pytest.raises(AlsError, match="at least one"):
        merge_sets(target_path, [])

    # Corrupt source and Live 10 source.
    corrupt = tmp_path / "corrupt.als"
    corrupt.write_bytes(b"not gzip data")
    with pytest.raises(AlsError, match="could not be read"):
        merge_sets(target_path, [corrupt])

    old = GigSetBuilder(creator="Ableton Live 10.1.9", schema="10.0_3777", returns=[])
    old.add_scene("Old")
    old_path = old.write(tmp_path / "old.als")
    with pytest.raises(AlsError, match="Live 10"):
        merge_sets(target_path, [old_path])
    with pytest.raises(AlsError, match="Live 10"):
        inspect_als(old_path)

    # A source whose track/slot layout no longer matches its scenes.
    broken = read_root(source_path)
    slot_list = broken.find("LiveSet/Tracks/MidiTrack/DeviceChain/MainSequencer/ClipSlotList")
    assert slot_list is not None
    slot_list.remove(slot_list[-1])
    write_root(broken, source_path)
    with pytest.raises(AlsError, match="clip slots"):
        merge_sets(target_path, [source_path])

    assert target_path.read_bytes() == before
    assert not (tmp_path / "Backup").exists()


def test_empty_slots_do_not_contain_need_refreeze(tmp_path):
    """Live treats a NeedRefreeze node inside ClipSlot as corrupt document."""
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target.add_midi_track("Keys")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    source.add_midi_track("Keys")
    source_path = source.write(tmp_path / "Song.als")

    merge_sets(target_path, [source_path])
    root = read_root(target_path)
    assert list(root.iter("NeedRefreeze")) == []


def test_aux_track_freeze_slot_lists_are_extended(tmp_path):
    """MainTrack/PreHearTrack freeze ClipSlotLists must grow with scenes."""
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target.add_midi_track("Keys")
    target_path = target.write(tmp_path / "Gig.als")
    root = read_root(target_path)
    live = live_set(root)
    # Add a MainTrack with a FreezeSequencer ClipSlotList mirroring the scenes.
    main = ET.SubElement(live, "MainTrack")
    chain = ET.SubElement(main, "DeviceChain")
    freeze = ET.SubElement(chain, "FreezeSequencer")
    sequencer = ET.SubElement(freeze, "AudioSequencer", {"Id": "0"})
    slot_list = ET.SubElement(sequencer, "ClipSlotList")
    slot = ET.SubElement(slot_list, "ClipSlot", {"Id": "1000"})
    ET.SubElement(slot, "LomId", {"Value": "0"})
    inner = ET.SubElement(slot, "ClipSlot")
    ET.SubElement(inner, "Value")
    ET.SubElement(slot, "HasStop", {"Value": "true"})
    root = write_root(root, target_path)

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    source.add_midi_track("Keys")
    source_path = source.write(tmp_path / "Song.als")

    merge_sets(target_path, [source_path])
    live = read_live(target_path)
    aux_slots = live.findall("MainTrack/DeviceChain/FreezeSequencer/AudioSequencer/ClipSlotList/ClipSlot")
    assert len(aux_slots) == len(scene_elements(live))
    assert [slot.get("Id") for slot in aux_slots] == [scene.get("Id") for scene in scene_elements(live)]


def test_insert_at_start_keeps_scene_order_and_all_slot_lists_aligned(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig 1")
    target.add_scene("Gig 2")
    keys = target.add_midi_track("Keys")
    target.add_clip(keys, 0, "Gig Clip")
    target_path = target.write(tmp_path / "Gig.als")

    source_a = GigSetBuilder(returns=[])
    source_a.add_scene("A1")
    source_a.add_scene("A2")
    a_keys = source_a.add_midi_track("Keys")
    source_a.add_clip(a_keys, 0, "Keys A1")
    a_lead = source_a.add_midi_track("Lead")
    source_a.add_clip(a_lead, 1, "Lead A2")
    source_a_path = source_a.write(tmp_path / "A.als")

    source_b = GigSetBuilder(returns=[])
    source_b.add_scene("B1")
    b_keys = source_b.add_midi_track("Keys")
    source_b.add_clip(b_keys, 0, "Keys B1")
    source_b_path = source_b.write(tmp_path / "B.als")

    report = merge_sets(target_path, [source_a_path, source_b_path], position="start")
    assert report["position"] == "start"
    assert report["summary"]["scenes_added"] == 5  # A (2+sep) + B (1+sep)

    live = read_live(target_path)
    assert scene_names(live) == ["A1", "A2", "", "B1", "", "Gig 1", "Gig 2"]
    assert slot_clip_names(track_by_name(live, "Keys")) == [
        "Keys A1",
        None,
        None,
        "Keys B1",
        None,
        "Gig Clip",
        None,
    ]
    lead = track_by_name(live, "Lead")
    assert slot_clip_names(lead) == [None, "Lead A2", None, None, None, None, None]

    scene_ids = [scene.get("Id") for scene in scene_elements(live)]
    for track in regular_tracks(live):
        if track.tag == "GroupTrack":
            slots = group_slots(track)
        else:
            slots = session_slots(track)
        assert [slot.get("Id") for slot in slots] == scene_ids
        freeze = freeze_slots(track)
        if freeze:
            assert [slot.get("Id") for slot in freeze] == scene_ids

    with pytest.raises(AlsError):
        merge_sets(target_path, [source_a_path], position="middle")


def test_copied_clips_get_source_grooves_remapped_into_target_pool(tmp_path):
    """Clips referencing source grooves must not leave dangling GrooveIds."""
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    keys = target.add_midi_track("Keys")
    target.add_clip(keys, 0, "Gig Clip")
    target_root = target.build()
    target_path = write_root(target_root, tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    src_keys = source.add_midi_track("Keys")
    source.add_clip(src_keys, 0, "Groove Clip")
    source_root = source.build()
    live = live_set(source_root)
    pool = ET.SubElement(live, "GroovePool")
    ET.SubElement(pool, "LomId", {"Value": "0"})
    grooves = ET.SubElement(pool, "Grooves")
    groove = ET.SubElement(grooves, "Groove", {"Id": "4"})
    ET.SubElement(groove, "LomId", {"Value": "0"})
    ET.SubElement(groove, "Name", {"Value": "Source Groove"})
    clip_el = ET.SubElement(ET.SubElement(groove, "Clip"), "Value")
    midi = ET.SubElement(clip_el, "MidiClip", {"Id": "0", "Time": "0"})
    ET.SubElement(midi, "LomId", {"Value": "0"})
    ET.SubElement(ET.SubElement(midi, "GrooveSettings"), "GrooveId", {"Value": "-1"})
    ET.SubElement(pool, "DefaultGrooveId", {"Value": "-1"})
    ET.SubElement(pool, "GroovesListWrapper", {"LomId": "0"})
    # Source clip uses groove id 4.
    clip = source_root.find(".//ClipSlot/ClipSlot/Value/MidiClip")
    assert clip is not None
    groove_id = ET.SubElement(ET.SubElement(clip, "GrooveSettings"), "GrooveId", {"Value": "4"})
    assert groove_id.get("Value") == "4"
    source_path = write_root(source_root, tmp_path / "Song.als")

    merge_sets(target_path, [source_path])

    tlive = read_live(target_path)
    pool = tlive.find("GroovePool")
    assert pool is not None
    grooves = pool.findall("Grooves/Groove")
    assert len(grooves) == 1
    new_groove = grooves[0]
    new_id = new_groove.get("Id")
    assert new_id is not None and int(new_id) >= 1
    assert new_groove.find("Name").get("Value") == "Source Groove"  # type: ignore[union-attr]
    copied_clip = slot_clip(session_slots(track_by_name(tlive, "Keys"))[1])
    assert copied_clip is not None
    copied_groove_id = copied_clip.find("GrooveSettings/GrooveId")
    assert copied_groove_id is not None
    assert copied_groove_id.get("Value") == new_id


def test_manual_track_mapping_maps_otherwise_created_track(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target_lead = target.add_midi_track("Lead")
    target_pad = target.add_midi_track("Pad")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    guide = source.add_midi_track("Guide")
    source.add_clip(guide, 0, "Guide Clip")
    source_path = source.write(tmp_path / "Song.als")

    preview = merge_sets(target_path, [source_path], apply=False)
    assert preview["target_tracks"] == [
        {"id": target_lead.id, "name": "Lead", "kind": "midi", "kind_label": "MIDI"},
        {"id": target_pad.id, "name": "Pad", "kind": "midi", "kind_label": "MIDI"},
    ]
    row = preview["sets"][0]["tracks"][0]
    assert row["action"] == "created"
    assert row["source_id"] == guide.id

    report = merge_sets(
        target_path,
        [source_path],
        track_map={str(source_path): {guide.id: target_pad.id}},
    )
    row = report["sets"][0]["tracks"][0]
    assert row["action"] == "mapped"
    assert row["target_id"] == target_pad.id
    assert row["note"] == "Mapped manually."
    assert report["summary"]["tracks_created"] == 0
    assert report["summary"]["tracks_mapped"] == 1

    live = read_live(target_path)
    pad = track_by_name(live, "Pad")
    assert pad.get("Id") == str(target_pad.id)
    assert slot_clip_names(pad) == [None, "Guide Clip", None]
    assert [
        t.find("Name/EffectiveName").get("Value")  # type: ignore[union-attr]
        for t in regular_tracks(live)
    ] == ["Lead", "Pad"]


def test_manual_track_mapping_validates_target(tmp_path):
    target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target.add_audio_track("Vox")
    target.add_midi_track("Pad")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    guide = source.add_midi_track("Guide")
    keys = source.add_midi_track("Keys")
    source_path = source.write(tmp_path / "Song.als")

    with pytest.raises(AlsError, match="incompatible track type"):
        merge_sets(
            target_path,
            [source_path],
            apply=False,
            track_map={str(source_path): {guide.id: target.tracks[0].id}},
        )
    with pytest.raises(AlsError, match="Two source tracks"):
        merge_sets(
            target_path,
            [source_path],
            apply=False,
            track_map={str(source_path): {guide.id: target.tracks[1].id, keys.id: target.tracks[1].id}},
        )
    with pytest.raises(AlsError, match="unknown target track"):
        merge_sets(
            target_path,
            [source_path],
            apply=False,
            track_map={str(source_path): {guide.id: 999999}},
        )
    with pytest.raises(AlsError, match="unknown source track"):
        merge_sets(
            target_path,
            [source_path],
            apply=False,
            track_map={str(source_path): {999999: target.tracks[1].id}},
        )
    with pytest.raises(AlsError, match="not selected"):
        merge_sets(
            target_path,
            [source_path],
            apply=False,
            track_map={str(tmp_path / "Other.als"): {guide.id: target.tracks[1].id}},
        )


def test_exclude_tracks_skips_selected_source_tracks(tmp_path):
    target = parse_target = GigSetBuilder(returns=[])
    target.add_scene("Gig")
    target.add_midi_track("Keys")
    target_path = target.write(tmp_path / "Gig.als")

    source = GigSetBuilder(returns=[])
    source.add_scene("Song")
    keys = source.add_midi_track("Keys")
    source.add_midi_track("Lead")
    source_path = source.write(tmp_path / "Song.als")

    info = inspect_als(source_path)
    lead = next(t for t in info["tracks"] if t["name"] == "Lead")
    report = merge_sets(
        target_path,
        [source_path],
        exclude_tracks={str(source_path.resolve()): [lead["id"]]},
        apply=False,
    )
    names = [row["source_name"] for row in report["sets"][0]["tracks"]]
    assert "Keys" in names
    assert "Lead" not in names
    assert "Lead" in report["sets"][0]["excluded_tracks"]
    assert keys.name == "Keys"


def test_transpose_limit_is_twelve(tmp_path):
    target = make_basic_set(tmp_path / "Gig.als")
    source = make_basic_set(tmp_path / "Song.als")
    with pytest.raises(AlsError, match="between -12 and \\+12"):
        merge_sets(target, [source], transpose=13, apply=False)
    with pytest.raises(AlsError, match="between -12 and \\+12"):
        merge_sets(target, [source], transpose=-13, apply=False)
