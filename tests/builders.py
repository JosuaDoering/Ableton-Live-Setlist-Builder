"""Small synthetic ALS builder used by the test-suite.

The XML intentionally mirrors the parts of Ableton Live 11/12 sets that the
merge engine touches (tracks, mixers/sends, devices with automation targets,
clip slots, scenes, group slots, arrangement/take-lane containers).
"""

from __future__ import annotations

import gzip
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


def _sub(parent: ET.Element, tag: str, **attrs: str) -> ET.Element:
    return ET.SubElement(parent, tag, {key: str(value) for key, value in attrs.items()})


@dataclass
class DeviceSpec:
    tag: str
    label: str
    params: list[str]
    targets: dict[tuple[str, str], int] = field(default_factory=dict)
    pointee_id: int = 0


@dataclass
class ClipSpec:
    kind: str
    name: str
    envelopes: list[int]
    sample_rel: str | None = None
    sample_path: str | None = None
    color: int = 5
    midi_keys: list[int] = field(default_factory=lambda: [60])
    pitch_coarse: int = 0
    warp_mode: int = 0
    is_warped: bool = False


@dataclass
class TrackSpec:
    tag: str
    element: ET.Element
    name: str
    id: int
    parent: TrackSpec | None = None
    devices: list[DeviceSpec] = field(default_factory=list)
    controller_targets: dict[str, int] = field(default_factory=dict)
    send_targets: list[int] = field(default_factory=list)
    clips: dict[int, ClipSpec] = field(default_factory=dict)
    arrangement_clips: list[str] = field(default_factory=list)
    take_lane_names: list[str] = field(default_factory=list)
    group_slots: list[ET.Element] = field(default_factory=list)

    @property
    def targets(self) -> dict[tuple[str, str], int]:
        result: dict[tuple[str, str], int] = {}
        for device in self.devices:
            for key, value in device.targets.items():
                result[key] = value
        for label, value in self.controller_targets.items():
            result[("ctrl", label)] = value
        return result


class GigSetBuilder:
    """Builds a minimal but structurally faithful Live set in memory."""

    def __init__(
        self,
        *,
        creator: str = "Ableton Live 12.2.1",
        schema: str = "12.0_12203",
        returns: list[str] | None = None,
        start_id: int = 1000,
        next_pointee_extra: int = 0,
    ) -> None:
        self.creator = creator
        self.schema = schema
        self.returns: list[str] = list(returns or [])
        self._next_id = start_id
        self.next_pointee_extra = next_pointee_extra
        self.root = ET.Element(
            "Ableton",
            {
                "MajorVersion": "5",
                "MinorVersion": schema,
                "SchemaChangeCount": "3",
                "Creator": creator,
                "Revision": "test",
            },
        )
        self.live = _sub(self.root, "LiveSet")
        self._next_el = _sub(self.live, "NextPointeeId", Value="0")
        _sub(self.live, "OverwriteProtectionNumber", Value="1")
        self.tracks_el = _sub(self.live, "Tracks")
        self.master = _sub(self.live, "MasterTrack")
        mixer = _sub(_sub(_sub(self.master, "DeviceChain"), "Mixer"), "Tempo")
        _sub(mixer, "Manual", Value="120")
        self.scenes_el = _sub(self.live, "Scenes")
        self.scene_ids: list[int] = []
        self.tracks: list[TrackSpec] = []
        self.return_specs: list[TrackSpec] = []
        self.arrangement_templates: list[tuple[TrackSpec, str, str]] = []
        self._send_holder_templates: list[tuple[ET.Element, int]] = []

    # -- ids --------------------------------------------------------------

    def new_id(self) -> int:
        value = self._next_id
        self._next_id += 1
        return value

    # -- scenes -----------------------------------------------------------

    def add_scene(
        self,
        name: str = "",
        *,
        tempo: float = 120,
        color: int = -1,
        time_signature: int = 201,
        time_signature_enabled: bool = False,
        scene_id: int | None = None,
    ) -> int:
        sid = self.new_id() if scene_id is None else scene_id
        scene = _sub(self.scenes_el, "Scene", Id=sid)
        _sub(scene, "Name", Value=name)
        _sub(scene, "Annotation", Value="")
        _sub(scene, "Color", Value=color)
        _sub(scene, "Tempo", Value=str(tempo))
        _sub(scene, "IsTempoEnabled", Value="false")
        _sub(scene, "TimeSignatureId", Value=str(time_signature))
        _sub(scene, "IsTimeSignatureEnabled", Value="true" if time_signature_enabled else "false")
        _sub(scene, "LomId", Value="0")
        _sub(scene, "ClipSlotsListWrapper", LomId="0")
        self.scene_ids.append(sid)
        return sid

    # -- tracks -----------------------------------------------------------

    def _make_name(self, parent: ET.Element, name: str) -> None:
        name_el = _sub(parent, "Name")
        _sub(name_el, "EffectiveName", Value=name)
        _sub(name_el, "UserName", Value=name)

    def _make_send_holder(self, index: int, value: str = "0.0003162277571") -> tuple[ET.Element, int]:
        holder = ET.Element("TrackSendHolder", {"Id": str(index)})
        send = _sub(holder, "Send")
        _sub(send, "LomId", Value="0")
        _sub(send, "Manual", Value=value)
        ranges = _sub(send, "MidiControllerRange")
        _sub(ranges, "Min", Value="0.0003162277571")
        _sub(ranges, "Max", Value="1")
        automation_id = self.new_id()
        _sub(_sub(send, "AutomationTarget", Id=automation_id), "LockEnvelope", Value="0")
        _sub(_sub(send, "ModulationTarget", Id=self.new_id()), "LockEnvelope", Value="0")
        _sub(holder, "EnabledByUser", Value="true")
        return holder, automation_id

    def _make_mixer(self, sends: list[float] | None) -> tuple[ET.Element, list[int]]:
        mixer = ET.Element("Mixer")
        _sub(mixer, "Pointee", Id=self.new_id())
        sends_el = _sub(mixer, "Sends")
        send_targets: list[int] = []
        values = list(sends or [])
        for index in range(len(self.returns)):
            value = values[index] if index < len(values) else 0.0003162277571
            holder, automation_id = self._make_send_holder(index, str(value))
            sends_el.append(holder)
            send_targets.append(automation_id)
        volume = _sub(mixer, "Volume")
        _sub(_sub(volume, "AutomationTarget", Id=self.new_id()), "LockEnvelope", Value="0")
        return mixer, send_targets

    def _add_device(
        self,
        devices_el: ET.Element,
        tag: str,
        label: str,
        params: list[str],
        *,
        also_modulation: bool = False,
    ) -> DeviceSpec:
        device = _sub(devices_el, tag)
        pointee = self.new_id()
        _sub(device, "Pointee", Id=pointee)
        spec = DeviceSpec(tag=tag, label=label, params=list(params), pointee_id=pointee)
        for param in params:
            param_el = _sub(device, param)
            target_id = self.new_id()
            _sub(param_el, "AutomationTarget", Id=target_id)
            if also_modulation:
                _sub(param_el, "ModulationTarget", Id=self.new_id())
            spec.targets[(label, param)] = target_id
        return spec

    def _new_track(
        self,
        tag: str,
        name: str,
        *,
        parent: TrackSpec | None = None,
        devices: list[dict] | None = None,
        controllers: int = 0,
        sends: list[float] | None = None,
        output: str | None = None,
        input_target: str | None = None,
    ) -> TrackSpec:
        tid = self.new_id()
        el = _sub(self.tracks_el, tag, Id=tid)
        self._make_name(el, name)
        _sub(el, "TrackGroupId", Value=str(parent.id if parent else -1))
        _sub(el, "LinkedTrackGroupId", Value="-1")
        _sub(_sub(el, "AutomationEnvelopes"), "Envelopes")
        _sub(_sub(el, "TakeLanes"), "TakeLanes")
        _sub(el, "Freeze", Value="false")
        _sub(el, "NeedArrangerRefreeze", Value="true")
        spec = TrackSpec(tag=tag, element=el, name=name, id=tid, parent=parent)

        if tag == "GroupTrack":
            slots_el = _sub(el, "Slots")
            spec.group_slots = list(slots_el)
            device_chain = _sub(el, "DeviceChain")
            mixer, send_targets = self._make_mixer(sends)
            device_chain.append(mixer)
            _sub(device_chain, "Devices")
            _sub(device_chain, "MainSequencer").append(ET.Element("ClipSlotList"))
            _sub(_sub(device_chain, "FreezeSequencer"), "ClipSlotList")
            spec.send_targets = send_targets
        else:
            device_chain = _sub(el, "DeviceChain")
            mixer, send_targets = self._make_mixer(sends)
            device_chain.append(mixer)
            devices_el = _sub(_sub(device_chain, "DeviceChain"), "Devices")
            for device_def in devices or []:
                spec.devices.append(
                    self._add_device(
                        devices_el,
                        device_def.get("tag", "Eq8"),
                        device_def["label"],
                        list(device_def.get("params", [])),
                        also_modulation=bool(device_def.get("modulation", False)),
                    )
                )
            main = _sub(device_chain, "MainSequencer")
            _sub(main, "ClipSlotList")
            if tag == "MidiTrack":
                timeable = _sub(main, "ClipTimeable")
                arranger = _sub(timeable, "ArrangerAutomation")
                _sub(arranger, "Events")
                controllers_el = _sub(main, "MidiControllers")
            else:
                sample = _sub(main, "Sample")
                arranger = _sub(sample, "ArrangerAutomation")
                _sub(arranger, "Events")
                controllers_el = _sub(main, "MidiControllers")
            for index in range(1, controllers + 1):
                label = f"ControllerTargets.{index}"
                controller_id = self.new_id()
                _sub(controllers_el, label, Id=controller_id)
                spec.controller_targets[label] = controller_id
            routing = _sub(device_chain, "AudioInputRouting")
            _sub(routing, "Target", Value=input_target or "AudioIn/External/S0")
            _sub(_sub(device_chain, "AudioOutputRouting"), "Target", Value=output or "AudioOut/Main")
            _sub(_sub(device_chain, "MidiInputRouting"), "Target", Value="MidiIn/External.All/-1")
            _sub(_sub(device_chain, "MidiOutputRouting"), "Target", Value="MidiOut/None")
            _sub(_sub(device_chain, "FreezeSequencer"), "ClipSlotList")
            spec.send_targets = send_targets
        return spec

    def add_group(
        self,
        name: str,
        *,
        parent: TrackSpec | None = None,
        sends: list[float] | None = None,
    ) -> TrackSpec:
        spec = self._new_track("GroupTrack", name, parent=parent, sends=sends)
        self.tracks.append(spec)
        return spec

    def add_midi_track(
        self,
        name: str,
        *,
        parent: TrackSpec | None = None,
        devices: list[dict] | None = None,
        controllers: int = 0,
        sends: list[float] | None = None,
        output: str | None = None,
        input_target: str | None = None,
    ) -> TrackSpec:
        spec = self._new_track(
            "MidiTrack",
            name,
            parent=parent,
            devices=devices,
            controllers=controllers,
            sends=sends,
            output=output,
            input_target=input_target,
        )
        self.tracks.append(spec)
        return spec

    def add_audio_track(
        self,
        name: str,
        *,
        parent: TrackSpec | None = None,
        devices: list[dict] | None = None,
        sends: list[float] | None = None,
        output: str | None = None,
        input_target: str | None = None,
    ) -> TrackSpec:
        spec = self._new_track(
            "AudioTrack",
            name,
            parent=parent,
            devices=devices,
            sends=sends,
            output=output,
            input_target=input_target,
        )
        self.tracks.append(spec)
        return spec

    def add_returns(self, names: list[str]) -> None:
        self.returns.extend(names)

    # -- clips, envelopes, routing ---------------------------------------

    def add_clip(
        self,
        track: TrackSpec,
        scene_index: int,
        name: str,
        *,
        envelopes: list[int] | None = None,
        sample_rel: str | None = None,
        sample_path: str | None = None,
        color: int = 5,
        midi_keys: list[int] | None = None,
        pitch_coarse: int = 0,
        warp_mode: int = 0,
        is_warped: bool = False,
    ) -> None:
        kind = "MidiClip" if track.tag == "MidiTrack" else "AudioClip"
        track.clips[scene_index] = ClipSpec(
            kind=kind,
            name=name,
            envelopes=list(envelopes or []),
            sample_rel=sample_rel,
            sample_path=sample_path,
            color=color,
            midi_keys=list(midi_keys) if midi_keys is not None else [60],
            pitch_coarse=pitch_coarse,
            warp_mode=warp_mode,
            is_warped=is_warped,
        )

    def add_track_envelope(self, track: TrackSpec, target_id: int) -> None:
        envelope = _sub(track.element.find("AutomationEnvelopes/Envelopes"), "AutomationEnvelope", Id="0")
        _sub(_sub(envelope, "EnvelopeTarget"), "PointeeId", Value=str(target_id))
        _sub(_sub(envelope, "Automation"), "Events")

    def add_arrangement_clip(self, track: TrackSpec, name: str) -> None:
        track.arrangement_clips.append(name)

    def add_take_lane(self, track: TrackSpec, name: str) -> None:
        track.take_lane_names.append(name)

    def set_output(self, track: TrackSpec, target: str) -> None:
        routing = track.element.find("DeviceChain/AudioOutputRouting")
        assert routing is not None
        routing.find("Target").set("Value", target)  # type: ignore[union-attr]

    def set_input(self, track: TrackSpec, target: str) -> None:
        routing = track.element.find("DeviceChain/AudioInputRouting")
        assert routing is not None
        routing.find("Target").set("Value", target)  # type: ignore[union-attr]

    def add_routing_display(self, track: TrackSpec, text: str) -> None:
        routing = track.element.find("DeviceChain/AudioOutputRouting")
        assert routing is not None
        _sub(routing, "UpperDisplayString", Value=text)

    # -- clip XML ---------------------------------------------------------

    def _make_clip(self, scene_index: int, clip: ClipSpec) -> ET.Element:
        if clip.kind == "MidiClip":
            el = ET.Element("MidiClip", {"Id": "0", "Time": "0"})
            _sub(el, "CurrentStart", Value="0")
            _sub(el, "CurrentEnd", Value="4")
            _sub(el, "Name", Value=clip.name)
            _sub(el, "Color", Value=str(clip.color))
            envelopes = _sub(_sub(el, "Envelopes"), "Envelopes")
            for index, target in enumerate(clip.envelopes, start=1):
                env = _sub(envelopes, "ClipEnvelope", Id=str(index))
                _sub(_sub(env, "EnvelopeTarget"), "PointeeId", Value=str(target))
                events = _sub(_sub(env, "Automation"), "Events")
                _sub(events, "FloatEvent", Id="0", Time="0", Value="1")
            key_tracks = _sub(_sub(el, "Notes"), "KeyTracks")
            for index, midi_key in enumerate(clip.midi_keys):
                key_track = _sub(key_tracks, "KeyTrack", Id=str(index))
                note_list = _sub(key_track, "Notes")
                _sub(
                    note_list,
                    "MidiNoteEvent",
                    Time="0",
                    Duration="1",
                    Velocity="100",
                    NoteId=str(index + 1),
                )
                _sub(key_track, "MidiKey", Value=str(midi_key))
            _sub(_sub(_sub(_sub(el, "TimeSignature"), "TimeSignatures"), "RemoteableTimeSignature", Id="0"), "Numerator", Value="4")
        else:
            el = ET.Element("AudioClip", {"Id": "7", "Time": "0"})
            _sub(el, "CurrentStart", Value="0")
            _sub(el, "CurrentEnd", Value="8")
            _sub(el, "Name", Value=clip.name)
            _sub(el, "Color", Value=str(clip.color))
            envelopes = _sub(_sub(el, "Envelopes"), "Envelopes")
            for index, target in enumerate(clip.envelopes, start=1):
                env = _sub(envelopes, "ClipEnvelope", Id=str(index))
                _sub(_sub(env, "EnvelopeTarget"), "PointeeId", Value=str(target))
                _sub(_sub(env, "Automation"), "Events")
            _sub(el, "IsWarped", Value="true" if clip.is_warped else "false")
            ref = _sub(_sub(el, "SampleRef"), "FileRef", Id="2")
            _sub(ref, "RelativePathType", Value="3")
            _sub(ref, "RelativePath", Value=clip.sample_rel or f"Samples/{clip.name}.wav")
            if clip.sample_path is not None:
                _sub(ref, "Path", Value=clip.sample_path)
            _sub(ref, "Type", Value="1")
            _sub(ref, "OriginalFileSize", Value="1234")
            _sub(el, "WarpMode", Value=str(clip.warp_mode))
            markers = _sub(el, "WarpMarkers")
            _sub(markers, "WarpMarker", Id="0", SecTime="0", BeatTime="0")
            _sub(markers, "WarpMarker", Id="1", SecTime="4", BeatTime="4")
            _sub(el, "PitchCoarse", Value=str(clip.pitch_coarse))
            _sub(el, "PitchFine", Value="0")
        return el

    def _empty_slot(self, scene_id: int) -> ET.Element:
        slot = ET.Element("ClipSlot", {"Id": str(scene_id)})
        _sub(slot, "LomId", Value="0")
        inner = _sub(slot, "ClipSlot")
        _sub(inner, "Value")
        _sub(slot, "HasStop", Value="true")
        return slot

    def _fill_slot(self, scene_id: int, clip_el: ET.Element) -> ET.Element:
        slot = self._empty_slot(scene_id)
        inner = slot.find("ClipSlot/Value")
        assert inner is not None
        inner.append(clip_el)
        return slot

    def _empty_freeze_slot(self, scene_id: int) -> ET.Element:
        slot = ET.Element("ClipSlot", {"Id": str(scene_id)})
        _sub(slot, "LomId", Value="0")
        inner = _sub(slot, "ClipSlot")
        _sub(inner, "Value")
        _sub(slot, "HasStop", Value="true")
        return slot

    # -- assembling -------------------------------------------------------

    def _build_returns(self) -> None:
        for name in self.returns:
            tid = self.new_id()
            el = _sub(self.tracks_el, "ReturnTrack", Id=tid)
            self._make_name(el, name)
            _sub(el, "TrackGroupId", Value="-1")
            device_chain = _sub(el, "DeviceChain")
            mixer, _ = self._make_mixer(None)
            sends_el = mixer.find("Sends")
            for holder in list(sends_el):  # type: ignore[union-attr]
                sends_el.remove(holder)  # type: ignore[union-attr]
            device_chain.append(mixer)
            _sub(_sub(device_chain, "DeviceChain"), "Devices")
            spec = TrackSpec(tag="ReturnTrack", element=el, name=name, id=tid)
            self.return_specs.append(spec)

    def _build_track_runtime(self, spec: TrackSpec) -> None:
        if spec.tag == "GroupTrack":
            slots_el = spec.element.find("Slots")
            assert slots_el is not None
            for child in list(slots_el):
                slots_el.remove(child)
            for scene_id in self.scene_ids:
                slot = _sub(slots_el, "GroupTrackSlot", Id=scene_id)
                _sub(slot, "LomId", Value="0")
            freeze_list = spec.element.find("DeviceChain/FreezeSequencer/ClipSlotList")
            assert freeze_list is not None
            for child in list(freeze_list):
                freeze_list.remove(child)
            for scene_id in self.scene_ids:
                freeze_list.append(self._empty_freeze_slot(scene_id))
            return

        main = spec.element.find("DeviceChain/MainSequencer")
        assert main is not None
        clip_slots_el = main.find("ClipSlotList")
        assert clip_slots_el is not None
        for child in list(clip_slots_el):
            clip_slots_el.remove(child)
        for index, scene_id in enumerate(self.scene_ids):
            if index in spec.clips:
                clip_el = self._make_clip(index, spec.clips[index])
                clip_slots_el.append(self._fill_slot(scene_id, clip_el))
            else:
                clip_slots_el.append(self._empty_slot(scene_id))

        freeze_list = spec.element.find("DeviceChain/FreezeSequencer/ClipSlotList")
        assert freeze_list is not None
        for child in list(freeze_list):
            freeze_list.remove(child)
        for scene_id in self.scene_ids:
            freeze_list.append(self._empty_freeze_slot(scene_id))

        events = main.find("ClipTimeable/ArrangerAutomation/Events")
        if events is None:
            events = main.find("Sample/ArrangerAutomation/Events")
        assert events is not None
        for name in spec.arrangement_clips:
            if spec.tag == "MidiTrack":
                clip = _sub(events, "MidiClip", Id="0", Time="0")
                _sub(clip, "Name", Value=name)
            else:
                clip = _sub(events, "AudioClip", Id="0", Time="0")
                _sub(clip, "Name", Value=name)

        take_lanes = spec.element.find("TakeLanes/TakeLanes")
        assert take_lanes is not None
        for index, name in enumerate(spec.take_lane_names):
            lane = _sub(take_lanes, "TakeLane", Id=str(index))
            _sub(lane, "Name", Value=name)

    def build(self) -> ET.Element:
        # Scene elements are added first by callers; tracks follow.  Now build
        # returns and runtime slots, then set NextPointeeId.
        self._build_returns()
        for spec in self.tracks:
            self._build_track_runtime(spec)
        max_id = self._next_id - 1
        self._next_el.set("Value", str(max_id + 1 + self.next_pointee_extra))
        return self.root

    def write(self, path: Path, *, extra_bytes: bytes | None = None) -> Path:
        root = self.build()
        xml = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = gzip.compress(xml)
        if extra_bytes:
            data += extra_bytes
        path.write_bytes(data)
        return path


def make_basic_set(path: Path, *, creator: str = "Ableton Live 12.2.1", schema: str = "12.0_12203") -> Path:
    """A tiny valid set: one group, one MIDI track, one audio track, one return."""
    builder = GigSetBuilder(creator=creator, schema=schema, returns=["A-Reverb"])
    builder.add_scene("Intro", tempo=128)
    builder.add_scene("Drop", tempo=130, time_signature=2, time_signature_enabled=True)
    group = builder.add_group("Band")
    midi = builder.add_midi_track("Keys", parent=group, devices=[{"label": "EQ", "params": ["Freq", "Gain"]}])
    audio = builder.add_audio_track("Vox", devices=[{"label": "Comp", "params": ["Threshold"]}])
    builder.add_clip(midi, 0, "Keys Intro", envelopes=[midi.targets[("EQ", "Freq")]])
    builder.add_clip(audio, 1, "Vox Drop", sample_rel="Samples/vox.wav", sample_path="/nonexistent/source/Samples/vox.wav")
    return builder.write(path)
