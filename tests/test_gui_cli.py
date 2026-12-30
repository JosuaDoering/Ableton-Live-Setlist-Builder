from __future__ import annotations

import json
from pathlib import Path

from builders import GigSetBuilder, make_basic_set

from ableton_live_setlist_builder import cli
from ableton_live_setlist_builder.gui import Api


class FakeWindow:
    def __init__(self, selection):
        self.selection = selection
        self.calls: list[dict] = []

    def create_file_dialog(self, dialog_type, directory="", allow_multiple=False, file_types=()):
        self.calls.append(
            {
                "dialog_type": dialog_type,
                "directory": directory,
                "allow_multiple": allow_multiple,
                "file_types": tuple(file_types),
            }
        )
        return self.selection


def test_api_pick_source_target_merge_and_refresh(tmp_path):
    target = make_basic_set(tmp_path / "Gig.als")
    source = make_basic_set(tmp_path / "Song.als")
    before = target.read_bytes()

    window = FakeWindow([str(source)])
    api = Api(window=window)

    # Cancelled dialog.
    window.selection = None
    assert api.choose_source() == {"ok": True, "cancelled": True}

    # Single selection as a tuple (pywebview's macOS/Windows return shape).
    window.selection = (str(source),)
    picked = api.choose_source()
    assert picked["ok"] is True
    assert picked["cancelled"] is False
    assert picked["path"] == str(source.resolve())
    assert picked["info"]["scene_count"] == 2
    assert picked["info"]["track_count"] == 3
    assert window.calls[-1]["allow_multiple"] is False
    assert window.calls[-1]["file_types"] == ("Ableton Live Set (*.als)",)
    assert window.calls[-1]["directory"]

    # Invalid selection produces a readable error, not an exception.
    bad = tmp_path / "broken.als"
    bad.write_bytes(b"not a gzip file")
    window.selection = [str(bad)]
    failed = api.choose_target()
    assert failed["ok"] is False
    assert "could not be read" in failed["error"]

    # Target selection succeeds and remembers the directory for the next dialog.
    window.selection = [str(target)]
    picked_target = api.choose_target()
    assert picked_target["ok"] is True
    assert picked_target["info"]["name"] == "Gig.als"
    assert window.calls[-1]["directory"] == str(tmp_path.resolve())

    # Preflight through the API leaves the target untouched.
    preview = api.preflight([picked["path"]], picked_target["path"])
    assert preview["ok"] is True
    assert preview["report"]["written"] is False
    assert target.read_bytes() == before

    # Real merge writes the target and backup.
    merged = api.merge([picked["path"]], picked_target["path"])
    assert merged["ok"] is True
    report = merged["report"]
    assert report["written"] is True
    assert report["summary"]["scenes_added"] == 3  # 2 source scenes + 1 separator scene
    assert report["summary"]["separator_scenes_added"] == 1
    assert report["summary"]["tracks_created"] == 0
    assert report["summary"]["tracks_mapped"] == 3
    assert Path(report["backup_path"]).read_bytes() == before

    # The UI refreshes the target metadata after merging.
    refreshed = api.get_info(picked_target["path"])
    assert refreshed["ok"] is True
    assert refreshed["info"]["scene_count"] == 5
    assert refreshed["info"]["clip_count"] == 4

    # Core/API errors are returned as data.
    duplicate = api.merge([picked["path"], picked["path"]], picked_target["path"])
    assert duplicate["ok"] is False
    assert "more than once" in duplicate["error"]

    missing_target = api.merge([picked["path"]], str(tmp_path / "missing.als"))
    assert missing_target["ok"] is False
    assert "not found" in missing_target["error"]

    assert api.reveal(str(tmp_path / "missing.als"))["ok"] is False


def test_api_merge_accepts_source_objects_with_transpose(tmp_path):
    target = make_basic_set(tmp_path / "Gig.als")
    source_path = make_basic_set(tmp_path / "Song.als")
    info = Api(window=None).get_info(str(source_path))["info"]
    api = Api(window=None)

    response = api.preflight(
        [{"path": str(source_path), "transpose": "+5"}],
        str(target),
    )
    assert response["ok"] is True
    report = response["report"]
    assert report["sets"][0]["transpose"] == 5
    assert report["summary"]["warped_audio_clips"] == 1
    assert report["summary"]["transposed_clips"] == 2  # one MIDI clip + one audio clip
    track_rows = {row["source_name"]: row for row in report["sets"][0]["tracks"]}
    assert track_rows["Keys"]["transpose"] == "applied"
    assert track_rows["Keys"]["warp_mode"] is None
    assert track_rows["Vox"]["warp_mode"] == "Complex Pro"  # "Vox" is a vocal track
    assert info["name"] == "Song.als"

    bad = api.preflight([{"path": str(source_path), "transpose": "abc"}], str(target))
    assert bad["ok"] is False
    assert "whole number" in bad["error"]
    too_high = api.preflight([{"path": str(source_path), "transpose": 25}], str(target))
    assert too_high["ok"] is False
    assert "between -12 and +12" in too_high["error"]


def test_api_without_window_and_missing_info(tmp_path):
    api = Api(window=None)
    assert api.choose_source()["ok"] is False
    assert api.get_info(str(tmp_path / "missing.als"))["ok"] is False


def test_api_reveal_opens_the_containing_folder(tmp_path, monkeypatch):
    set_file = tmp_path / "Song.als"
    set_file.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(
        "ableton_live_setlist_builder.gui.subprocess.Popen", lambda command: calls.append(command)
    )
    api = Api(window=None)
    assert api.reveal(str(set_file)) == {"ok": True}
    assert len(calls) == 1
    assert str(set_file) in calls[0]
    assert calls[0][0] in ("open", "explorer", "xdg-open")

    needs_folder = tmp_path / "Song Ordner" / "Song.als"
    needs_folder.parent.mkdir()
    needs_folder.write_bytes(b"x")
    assert api.reveal(str(needs_folder)) == {"ok": True}
    assert str(needs_folder) in calls[-1]


def test_cli_inspect_and_merge(tmp_path, capsys):
    target_builder = GigSetBuilder(returns=[])
    target_builder.add_scene("Gig")
    target = target_builder.write(tmp_path / "Gig.als")

    source_builder = GigSetBuilder(returns=[])
    source_builder.add_scene("Song")
    lead = source_builder.add_midi_track("Lead")
    source_builder.add_clip(lead, 0, "Lead Clip")
    source = source_builder.write(tmp_path / "Song.als")

    assert cli.main(["inspect", str(source)]) == 0
    out = capsys.readouterr().out
    assert "Song.als" in out
    assert "1 scenes" in out
    assert "Lead" in out

    assert cli.main(["inspect", str(source), "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["scene_count"] == 1
    assert info["tracks"][0]["name"] == "Lead"

    assert (
        cli.main(
            [
                "merge",
                "--target",
                str(target),
                "--source",
                str(source),
                "--transpose",
                "5",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Applied" in out
    assert "transpose +5 st" in out
    assert "Lead" in out
    assert "Original backup" in out

    # Errors return exit code 1 and a readable message.
    assert cli.main(["inspect", str(tmp_path / "missing.als")]) == 1
    err = capsys.readouterr().err
    assert "Error:" in err
    assert "not found" in err


def test_api_and_cli_support_insert_position_start(tmp_path, capsys):
    target = make_basic_set(tmp_path / "Gig.als")
    source = make_basic_set(tmp_path / "Song.als")
    info = Api(window=None).get_info(str(source))["info"]
    assert info["scene_count"] == 2

    api = Api(window=None)
    preview = api.preflight([str(source)], str(target), position="start")
    assert preview["ok"] is True
    assert preview["report"]["position"] == "start"

    assert (
        cli.main(
            [
                "merge",
                "--target",
                str(target),
                "--source",
                str(source),
                "--position",
                "start",
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["position"] == "start"
    assert report["summary"]["target_scenes_after"] == 5


def test_api_merge_accepts_manual_track_map(tmp_path):
    target_builder = GigSetBuilder(returns=[])
    target_builder.add_scene("Gig")
    target_pad = target_builder.add_midi_track("Pad")
    target = target_builder.write(tmp_path / "Gig.als")

    source_builder = GigSetBuilder(returns=[])
    source_builder.add_scene("Song")
    guide = source_builder.add_midi_track("Guide")
    source_builder.add_clip(guide, 0, "Guide Clip")
    source = source_builder.write(tmp_path / "Song.als")

    api = Api(window=None)
    preview = api.preflight([str(source)], str(target))
    row = preview["report"]["sets"][0]["tracks"][0]
    assert row["action"] == "created"

    merged = api.merge(
        [str(source)],
        str(target),
        track_map={str(source.resolve()): {row["source_id"]: target_pad.id}},
    )
    assert merged["ok"] is True
    mapped_row = merged["report"]["sets"][0]["tracks"][0]
    assert mapped_row["action"] == "mapped"
    assert mapped_row["target_id"] == target_pad.id


def test_recents_are_persisted_to_disk(tmp_path, monkeypatch):
    recents_file = tmp_path / "recents.json"
    monkeypatch.setenv("GIGSET_RECENTS_FILE", str(recents_file))
    api = Api(window=None)
    info_a = {"path": "/music/A.als", "name": "A.als", "scene_count": 3}
    info_b = {"path": "/music/B.als", "name": "B.als", "scene_count": 2}
    assert api.add_recent(info_a)["ok"] is True
    assert api.add_recent(info_b)["ok"] is True
    assert api.add_recent(info_a)["ok"] is True
    fresh = Api(window=None).get_recents()
    assert [item["path"] for item in fresh["recents"]] == ["/music/A.als", "/music/B.als"]
    api.remove_recent("/music/A.als")
    assert [item["path"] for item in Api(window=None).get_recents()["recents"]] == ["/music/B.als"]
