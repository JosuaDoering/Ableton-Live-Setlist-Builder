# Ableton Live Setlist Builder

A small desktop app that merges multiple Ableton Live library sets (one song per set) into a
single gig set as Session View scenes in setlist order.

![Ableton Live Setlist Builder](docs/screenshot-1-setlist.png)

## What the app does

- **Merge songs into a gig set:** Pick any number of library sets, order them via drag-and-drop, and
  append their Session View scenes to a target set in your chosen order. Existing scenes and clips
  stay untouched.
- **Track mapping:** Tracks with the same name and type are mapped automatically; unmatched
  tracks can be assigned manually, created as new tracks, or excluded.
- **Per-song transposition & warping:** Transpose each song ±12 semitones; audio clips are
  warped automatically (Complex Pro for vocals, Complex otherwise).
- **Safe saving:** The target is backed up before writing, writes are atomic, and the result is
  validated.
- **Report:** See what was mapped, created, copied and any warnings after each run.

## Workflow at a glance

1. **Pick your songs and the target set.** Add the library sets in setlist order, adjust their
transposition if needed, and choose the gig set that the scenes will be appended to.

   ![Selecting source sets and the target set](docs/screenshot-1-setlist.png)

2. **Resolve differing tracks.** If a source track has no matching track in the gig set, the app
shows a mapping dialog. For each track you can choose an existing target track of the same type,
create a new track, or exclude the track so it is not transferred at all.

   ![Manual track mapping dialog](docs/screenshot-2-mapping.png)

3. **Check the result in Ableton Live.** After the merge, the report lists what was mapped,
created and copied. Open the target set and your songs appear in the Session View in setlist
order, each followed by an empty separator scene.

   ![Imported scenes in the target set in Ableton Live](docs/screenshot-3-results.png)

> **Important:** Close the gig set in Ableton Live before applying. If Live still has the set
> open, it may overwrite the changes on its next save.


## Download

Ready-made builds for macOS and Windows are available on the
[GitHub Releases page](https://github.com/JosuaDoering/Ableton-Live-Setlist-Builder/releases).

- **macOS:** unzip the archive, move the app to `/Applications`, and start it. On first launch,
  open **System Settings → Privacy & Security**, scroll down and click **Open Anyway**, or
  right-click the app → **Open**.
- **Windows:** unzip the archive and run `Ableton Live Setlist Builder.exe`. The WebView2 runtime
  is required (preinstalled on Windows 11; if missing, install it from Microsoft).



## Behavior in detail

### Scenes and tracks

- All scenes of a library set are appended — including empty ones. Scene name, color, tempo and
  time-signature settings are copied. If the song is transposed, the first scene's name gets the
  signed semitone value added (e.g. `Eb Lebensstil -6`). It is always followed directly by an
  empty separator scene. When another song is imported later, the previous trailing empty scene
  already serves as the gap to the new song, so there is never a double empty scene between two
  songs. The empty scene is included in validation and summaries.
- Mapping uses the displayed track name (`EffectiveName`, falling back to `UserName`). The name
  must match exactly (whitespace at the edges is ignored), and the track type must match.
  Unmapped tracks can be manually assigned to a target track of the same type before applying.
- If the same name occurs more than once in a library set, the first track is mapped and each
  additional one is created as a separate new track instead of overwriting clips.
- Tracks created by an earlier library set are available as target tracks for later library sets
  (same name + type).
- For newly created tracks, arrangement clips and take lanes are **not** copied — the gig set is
  a Session-View set. Devices, effects, mixer settings and session clips come along.
- Return tracks are not copied. Sends of new tracks are mapped to the gig set's returns by return
  name. If a return does not match, the send is removed and reported. The same applies to routing
  references to tracks that were not transferred.
- Track selection: excluded tracks are neither mapped nor created; their clips are not copied.
  Excluding a group also excludes all of its channels.

### Clips and automation

- Clip-local IDs remain unchanged; all global Ableton Live IDs of newly created tracks and
  scenes are freshly allocated. `NextPointeeId` is raised accordingly.
- Track automation (including sends) of new tracks is rewritten too.
- Clip automation on mapped tracks is preserved when the target track has the same parameter at
  the same position. Otherwise the affected clip automation is removed to avoid invalid
  references — with a note in the report.

### Transposition and warping

These rules apply to all **clips copied from the library set** (on both mapped and newly created
tracks). Existing clips in the gig set are untouched. The **source track's name** is what counts,
case-insensitively:

| Track name contains … | Transposition | Warping algorithm |
| --- | --- | --- |
| `Loop`, `Drum`, `Drums`, `Percussion` | **excluded** – `PitchCoarse` stays as in the source set | **Complex** |
| `LTC`, `Timecode` | **excluded** | **unchanged** (timecode is not warped) |
| `BGVS`, `BGV`, `Vocal`, `Vox`, `Choir`, `Alto`, `Sopran` | yes (if ≠ 0) | **Complex Pro** |
| all other tracks | yes (if ≠ 0) | **Complex** |

- **Audio clips:** `IsWarped` is set to `true`, `WarpMode` to `6` (Complex Pro) or `4` (Complex —
  note: in Ableton Live, `5` is Rex, not Complex Pro). The transposition is added to
  `PitchCoarse` (existing value + input), clamped to −48 … +48 semitones.
- **MIDI clips:** All `MidiKey` values (notes) on non-excluded tracks are shifted by the semitone
  value and clamped to 0 … 127. On excluded tracks, MIDI notes remain unchanged.
- **Even with transpose `0`**, audio clips are warped and get the matching algorithm (Complex or
  Complex Pro); pitch stays unchanged.
- **LTC/timecode protection:** A linear timecode signal becomes unusable through warping or
  pitch-shifting. Tracks with `LTC` or `Timecode` in their name are therefore neither warped nor
  transposed and keep `IsWarped`, `WarpMode` and `PitchCoarse` exactly as in the library set.
- **Limits:** Input is limited to −12 … +12 semitones. If clips or MIDI notes are shifted beyond
  that, the app clamps to the valid range and reports it as a warning.
- The report shows the transposition per set and, per track, `+N st` or `Transpose off` plus the
  warp mode used (`Complex`, `Complex Pro` or `Timecode (unchanged)`).

### Audio samples and sample references

Sample files are **not** copied or collected into the target project (no "Collect All and Save")
— the original files stay where they are. To keep clips in the gig set connected to their
original samples, the app rewrites the sample references of all copied clips (and, for newly
created tracks, sample references in instruments/drum racks) relative to the gig set's project
folder:

- Every project-relative reference (`RelativePathType` `1` or `3`) is resolved relative to the
  source project and saved again relative to the **gig set folder**:
  - Sample outside the gig project folder → `RelativePathType=1` with a `../../…` path to the
    original (exactly how Live stores already working clips in the gig set).
  - Sample inside the gig project folder → `RelativePathType=3` with a project-relative path.
  - The absolute `Path` to the original file is additionally kept as a fallback.
- References to Core Library, User Library and Packs (`RelativePathType` `0`, `5`, `6`, `7`) are
  untouched — Live resolves them through its own library paths.
- Missing project-relative samples are listed as warnings in the report; the clips are still
  imported. The number of rewritten sample paths is reported as a note.

### Versions and validation

- Supported are sets from **Ableton Live 11 and 12** (XML schema). Sets from Live 10 or older
  are rejected with a message.
- Sources and target must share the same Live **major version**. If stored Live versions differ
  only in the minor version, the merge is allowed and the app shows a note.
- Before writing, the app validates among other things: unique scene IDs, clip-slot count, group
  slots, freeze slots and auxiliary track freeze slots (`MainTrack`/`PreHearTrack`/`MasterTrack`)
  matching the scene count, unique track IDs, unique pointee/target IDs, no invalid automation
  references, and `NextPointeeId` above all IDs.
- **Empty clip slots contain no `NeedRefreeze`:** Live marks a `ClipSlot` with an unexpected
  `NeedRefreeze` node as a corrupt document on load (`corrupt_document: Unexpected node
  'NeedRefreeze'`) and crashes when cutting scenes. The app writes only `HasStop` there and
  removes any `NeedRefreeze` nodes from copied slots.
- **Slot IDs are treated positionally when reading and canonicalized when writing:** Live 12.4
  stores partially stale slot IDs in valid sets (e.g. `17, 18, 19` instead of `18, 17, 20`). The
  app accepts such sets but aligns all clip, group and freeze slot IDs to the scene IDs in the
  result (slot at position N = scene ID at position N). This also repairs older inconsistent
  target sets and prevents crashes while editing scenes.
- **Grooves are carried over:** If copied clips reference grooves from the source set
  (`GrooveSettings/GrooveId`), the needed groove definitions are copied into the target's
  `GroovePool` with fresh IDs and the clip references are rewritten. If a groove definition is
  missing in the source set, the reference is set to `-1` instead of leaving a broken
  `GroovePool`.
- **LOM IDs of copied objects are reassigned:** Scenes, clips and newly created tracks bring their
  own `LomId` handles (some library sets store `0` for scenes). On copy, all copied scenes —
  including generated separator scenes — get fresh globally unique `LomId`s above all existing
  LOM IDs; related references within a copied track stay paired. This prevents Live from
  colliding with objects from the target set or other library sets when editing scenes.

## Project structure

```
ableton_live_setlist_builder/
  als.py            Read/write .als, versions, structure and ID helpers, backup
  merge.py          Merge engine: scenes, track mapping, clips, automation, sends, validation
  gui.py            pywebview shell + JS API
  cli.py            Command line
  web/              GUI (index.html, styles.css, app.js – no external dependencies)
tests/
  builders.py       Synthetic .als generator for tests
  test_merge.py     Merge, mapping, automation, sends, routing, ID and error tests
  test_gui_cli.py   API, file dialog and CLI tests
run.command         macOS launcher (source)
run.bat             Windows launcher (source)
build_macos.command Builds the standalone app (PyInstaller → .app, ZIP, DMG)
packaging/          PyInstaller spec, entry point, app icon (SVG + ICNS)
dist/               Finished app artifacts (Ableton Live Setlist Builder.app, ZIP, DMG)
docs/               Screenshots
```

## Tests

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest
```

The tests build their `.als` files themselves and do not require an Ableton Live installation. The
engine was additionally validated during development against publicly available Live 11 and Live
12 sets (including `pyableton` and `ableton-inspector` test fixtures).

## License

This project is licensed under the **GNU General Public License v3.0** (GPL-3.0-only). See
[LICENSE](LICENSE) for the full text.

## Inspiration & scope

The XML-level approach (`.als` = gzip-compressed XML, direct editing without Ableton Live
running) is inspired by
[hodel33/ableton-project-processor](https://github.com/hodel33/ableton-project-processor).
This app is an independent implementation for importing session scenes; no code was copied from
that project (whose license restricts redistribution).

## Known limits

- Audio samples are not copied into the target project folder. (Use "Collect All & Save" to do that.)
- Return tracks are not imported (sends are mapped by name).
- Arrangement and take lanes of library sets are not imported into the gig set.
- No concurrent editing while the target set is open in Ableton Live.
