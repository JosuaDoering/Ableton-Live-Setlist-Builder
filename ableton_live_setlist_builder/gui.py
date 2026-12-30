"""pywebview desktop shell for the Ableton Live Setlist Builder.

The UI is plain HTML/CSS/JS in ``ableton_live_setlist_builder/web``.  This module only exposes
three small operations to JavaScript: choose a source, choose a target, merge.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .als import AlsError, inspect_als
from .merge import merge_sets

_FILE_TYPES = ("Ableton Live Set (*.als)",)


_MAX_RECENTS = 8


def _recents_file() -> Path:
    override = os.environ.get("GIGSET_RECENTS_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".ableton_live_setlist_builder" / "recents.json"


def _load_recents() -> list[dict]:
    try:
        data = json.loads(_recents_file().read_text(encoding="utf-8"))
        return [item for item in data if isinstance(item, dict) and item.get("path")][:_MAX_RECENTS]
    except (OSError, ValueError, TypeError):
        return []


def _save_recents(recents: list[dict]) -> None:
    path = _recents_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(recents, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


class Api:
    """Methods in this class are callable from JS via ``window.pywebview.api``."""

    def __init__(self, window=None) -> None:
        self.window = window
        self._last_dir: str | None = None

    # -- file dialogs -----------------------------------------------------

    def _dialog_type(self):
        import webview

        file_dialog = getattr(webview, "FileDialog", None)
        if file_dialog is not None:
            return file_dialog.OPEN
        return webview.OPEN_DIALOG

    def _start_dir(self) -> str:
        candidates = [self._last_dir, str(Path.home() / "Music"), str(Path.home())]
        for candidate in candidates:
            if candidate and Path(candidate).is_dir():
                return candidate
        return ""

    def _pick_als(self) -> dict:
        if self.window is None:
            return {"ok": False, "error": "The app window is not available."}
        try:
            selection = self.window.create_file_dialog(
                self._dialog_type(),
                directory=self._start_dir(),
                allow_multiple=False,
                file_types=_FILE_TYPES,
            )
        except Exception as exc:  # pragma: no cover - OS/dialog dependent
            return {"ok": False, "error": f"The file dialog could not be opened: {exc}"}
        if not selection:
            return {"ok": True, "cancelled": True}
        if isinstance(selection, (list, tuple)):
            chosen = selection[0] if selection else ""
        else:
            chosen = str(selection)
        if not chosen:
            return {"ok": True, "cancelled": True}
        path = Path(chosen).expanduser()
        self._last_dir = str(path.parent)
        try:
            info = inspect_als(path)
        except AlsError as exc:
            return {"ok": False, "error": str(exc), "path": str(path)}
        except Exception as exc:  # defensive: never leave the UI without an answer
            return {
                "ok": False,
                "error": f"'{path.name}' could not be read: {exc}",
                "path": str(path),
            }
        return {"ok": True, "cancelled": False, "path": info["path"], "info": info}

    def choose_source(self) -> dict:
        return self._pick_als()

    def choose_target(self) -> dict:
        return self._pick_als()

    def get_info(self, path: str) -> dict:
        """Re-read a set's metadata (used to refresh the target after merging)."""
        try:
            return {"ok": True, "info": inspect_als(str(path))}
        except AlsError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"The file could not be read: {exc}"}

    # -- merge ------------------------------------------------------------

    def merge(self, sources, target, position: str = "end", track_map=None) -> dict:
        return self._run_merge(sources, target, True, position, track_map)

    def preflight(self, sources, target, position: str = "end") -> dict:
        """Compute the merge report without writing (used for the mapping step)."""
        return self._run_merge(sources, target, False, position, None)

    def _run_merge(self, sources, target, apply: bool, position: str, track_map) -> dict:
        try:
            if not isinstance(sources, (list, tuple)):
                return {"ok": False, "error": "Invalid source list."}
            paths: list[str] = []
            transpose: list[int] = []
            exclude_tracks: dict[str, list[int]] = {}
            for item in sources:
                if isinstance(item, dict):
                    path = item.get("path")
                    raw_transpose = item.get("transpose", 0)
                    raw_excluded = item.get("exclude_tracks") or []
                else:
                    path = item
                    raw_transpose = 0
                    raw_excluded = []
                if not path:
                    return {"ok": False, "error": "At least one source has no file path."}
                try:
                    if raw_transpose in (None, ""):
                        value = 0
                    elif isinstance(raw_transpose, bool):
                        raise ValueError
                    elif isinstance(raw_transpose, int):
                        value = raw_transpose
                    else:
                        value = int(str(raw_transpose).strip().replace("+", "", 1))
                except (TypeError, ValueError):
                    return {
                        "ok": False,
                        "error": "The transposition must be a whole number of semitones.",
                    }
                excluded_ids: list[int] = []
                if not isinstance(raw_excluded, (list, tuple)):
                    return {"ok": False, "error": "Invalid track selection."}
                for raw_id in raw_excluded:
                    if isinstance(raw_id, bool):
                        return {"ok": False, "error": "Invalid track selection."}
                    try:
                        excluded_ids.append(int(raw_id))
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "Invalid track selection."}
                paths.append(str(path))
                transpose.append(value)
                if excluded_ids:
                    exclude_tracks[str(path)] = excluded_ids
            report = merge_sets(
                str(target),
                paths,
                transpose=transpose,
                position=position,
                apply=apply,
                track_map=track_map,
                exclude_tracks=exclude_tracks or None,
            )
            return {"ok": True, "report": report}
        except AlsError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # keep the GUI alive and show something useful
            return {"ok": False, "error": f"Unexpected error while merging: {exc}"}

    # -- recents ----------------------------------------------------------

    def get_recents(self) -> dict:
        return {"ok": True, "recents": _load_recents()}

    def add_recent(self, info) -> dict:
        if not isinstance(info, dict) or not info.get("path"):
            return {"ok": False, "error": "Invalid recent set."}
        recents = [item for item in _load_recents() if item.get("path") != info["path"]]
        recents.insert(0, info)
        recents = recents[:_MAX_RECENTS]
        _save_recents(recents)
        return {"ok": True, "recents": recents}

    def remove_recent(self, path) -> dict:
        recents = [item for item in _load_recents() if item.get("path") != str(path)]
        _save_recents(recents)
        return {"ok": True, "recents": recents}

    # -- convenience ------------------------------------------------------

    def open_path(self, path: str) -> dict:
        """Open a file with its default application (used for the target set)."""
        target = Path(str(path)).expanduser()
        if not target.exists():
            return {"ok": False, "error": "File not found."}
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            elif os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return {"ok": True}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc)}

    def reveal(self, path: str) -> dict:
        """Reveal a file (used for the backup) in the system file manager."""
        target = Path(str(path)).expanduser()
        if not target.exists():
            return {"ok": False, "error": "File not found."}
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(target)])
            elif os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target.parent)])
            return {"ok": True}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc)}


def _web_dir() -> Path:
    # In a PyInstaller .app bundle the web assets live in Contents/Frameworks
    # (sys._MEIPASS)/ableton_live_setlist_builder/web; in a source checkout next to gui.py.
    if getattr(sys, "frozen", False):
        bundle_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        candidate = bundle_dir / "ableton_live_setlist_builder" / "web"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "web"


def main() -> None:
    try:
        import webview
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "pywebview is not installed. Please run first:\n"
            "  python -m pip install -r requirements.txt"
        ) from exc

    index = _web_dir() / "index.html"
    if not index.is_file():
        raise SystemExit(f"Missing GUI file: {index}")

    api = Api()
    window = webview.create_window(
        "Ableton Live Setlist Builder",
        url=index.as_uri(),
        js_api=api,
        width=1120,
        height=900,
        min_size=(860, 640),
        resizable=True,
        background_color="#d2d2d2",
        text_select=True,
    )
    api.window = window
    debug = bool(os.environ.get("GIGSET_DEBUG"))
    webview.start(debug=debug)


if __name__ == "__main__":  # pragma: no cover
    main()
