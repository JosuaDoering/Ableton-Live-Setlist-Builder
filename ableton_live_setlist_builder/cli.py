"""Command-line interface for headless use and quick inspection."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .als import AlsError, inspect_als
from .merge import merge_sets


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ableton-live-setlist-builder",
        description="Add Live source sets as scenes to a target gig set.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    merge = sub.add_parser("merge", help="Merge source sets into the target set")
    merge.add_argument("--target", "-t", required=True, help="Target set (.als)")
    merge.add_argument(
        "--source",
        "-s",
        action="append",
        required=True,
        help="Source set (.als); repeat for multiple, order = setlist",
    )
    merge.add_argument(
        "--transpose",
        dest="transpose",
        action="append",
        type=int,
        default=None,
        metavar="HT",
        help="Transposition in semitones per --source (e.g. +5; -12 to +12), same order",
    )
    merge.add_argument(
        "--position",
        choices=("end", "start"),
        default="end",
        help="insert new songs at the end (end, default) or at the start (start)",
    )
    merge.add_argument("--no-backup", action="store_true", help="do not create a backup of the target set")
    merge.add_argument("--json", action="store_true", help="print report as JSON")

    inspect = sub.add_parser("inspect", help="summarize a Live set")
    inspect.add_argument("file", help="Liveset (.als)")
    inspect.add_argument("--json", action="store_true", help="print summary as JSON")

    sub.add_parser("gui", help="start the graphical interface")
    return parser


def _print_inspect(info: dict) -> None:
    bpm = f"{info['bpm']:g} BPM" if info.get("bpm") is not None else "BPM unknown"
    print(f"{info['name']}  ({info['live_version']}, {bpm})")
    print(
        f"  {info['scene_count']} scenes · {info['track_count']} tracks "
        f"({info['group_count']} groups) · {info['return_count']} returns · "
        f"{info['clip_count']} clips ({info['midi_clip_count']} MIDI, {info['audio_clip_count']} audio)"
    )
    for track in info["tracks"]:
        print(f"  [{track['kind_label']:>6}] {track['name']}  ({track['clips']} clips)")


def _print_merge_report(report: dict) -> None:
    summary = report["summary"]
    where = "at the start" if report.get("position") == "start" else "at the end"
    print(f"Applied ({where}): {report['target_name']}")
    print(
        f"  +{summary['scenes_added']} scenes · +{summary['clips_added']} clips "
        f"({summary['midi_clips_added']} MIDI, {summary['audio_clips_added']} audio) · "
        f"{summary['tracks_created']} new tracks · {summary['tracks_mapped']} mapped tracks"
    )
    print(
        f"  Scenes: {summary['target_scenes_before']} → {summary['target_scenes_after']} · "
        f"Tracks: {summary['target_tracks_before']} → {summary['target_tracks_after']}"
    )
    for set_report in report["sets"]:
        semitones = int(set_report.get("transpose") or 0)
        transpose_info = (
            f", transpose {semitones:+d} st" if semitones else ", no transposition"
        )
        print(
            f"\n{set_report['name']}  (+{set_report['scenes_added']} scenes, "
            f"+{set_report['clips_added']} clips{transpose_info})"
        )
        for row in set_report["tracks"]:
            marker = "mapped" if row["action"] == "mapped" else "new"
            target = f" → {row['target_name']}" if row["action"] == "mapped" else ""
            clips = f"  [{row['clips_copied']} Clip(e)]" if row["source_clips"] else ""
            flags = ""
            if row.get("warp_mode"):
                flags += f"  [{row['warp_mode']}]"
            if semitones and row.get("transpose") == "excluded":
                flags += "  [Transpose off]"
            elif row.get("transposed_clips"):
                flags += f"  [Transpose {semitones:+d} st]"
            print(f"  [{marker:>7}] {row['source_type']:>6}  {row['source_name']}{target}{clips}{flags}")
            if row.get("note"):
                print(f"            {row['note']}")
        for note in set_report.get("notes", []):
            print(f"  Note: {note}")
        for warning in set_report["warnings"]:
            print(f"  Warning: {warning}")
    if report.get("backup_path"):
        print(f"\nOriginal backup: {report['backup_path']}")
    if report.get("written"):
        print("Target set saved. Please reopen it in Ableton Live.")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command in (None, "gui"):
        try:
            from .gui import main as gui_main
        except ImportError as exc:  # pragma: no cover - depends on optional GUI stack
            print(f"Could not load GUI: {exc}", file=sys.stderr)
            return 1
        gui_main()
        return 0

    try:
        if args.command == "inspect":
            info = inspect_als(args.file)
            if args.json:
                print(json.dumps(info, indent=2, ensure_ascii=False))
            else:
                _print_inspect(info)
            return 0

        if args.command == "merge":
            report = merge_sets(
                args.target,
                args.source,
                transpose=args.transpose,
                position=args.position,
                backup=not args.no_backup,
            )
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                _print_merge_report(report)
            return 0
    except AlsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return 130
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
