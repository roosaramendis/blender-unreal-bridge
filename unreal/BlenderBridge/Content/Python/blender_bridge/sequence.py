"""Animated cameras from Blender -> one Level Sequence with a key on every frame."""
import math
from fractions import Fraction

import unreal

from .util import asset_tools, load

KEY_INTERP = "AUTO"


def continuous_euler(rotations):
    """Rotations as (roll, pitch, yaw) degrees, one per frame, made continuous so Sequencer never
    spins the long way round between two frames. Each frame picks, among the equivalent forms
    (+/-360 on any axis, or the flipped form roll+180 / 180-pitch / yaw+180), the one closest to
    the previous frame."""
    def near(a, ref):
        return a + 360.0 * round((ref - a) / 360.0)

    out, prev = [], None
    for r, p, y in rotations:
        if prev is None:
            prev = (r, p, y)
        else:
            best = None
            for cr, cp, cy in ((r, p, y), (r + 180.0, 180.0 - p, y + 180.0)):
                c = (near(cr, prev[0]), near(cp, prev[1]), near(cy, prev[2]))
                d = sum(abs(a - b) for a, b in zip(c, prev))
                if best is None or d < best[0] - 1e-9:
                    best = (d, c)
            prev = best[1]
        out.append(prev)
    return out


def _first(obj, names, *args):
    for n in names:
        fn = getattr(obj, n, None)
        if fn is not None:
            return fn(*args)
    raise AttributeError(f"{type(obj).__name__} has none of {names}")


class Clock:
    """Turns Blender frame numbers into exact Unreal times. Keys are placed in the sequence's own
    tick units, worked out here, so they land on the right second whatever display rate Unreal
    uses for the conversion (a 23.976 fps camera was once keyed as if it were 30 fps)."""

    def __init__(self, fps, tick):
        self.fps = Fraction(int(fps[0]), int(fps[1]))
        self.tick = Fraction(int(tick[0]), int(tick[1]))

    def seconds(self, frame):
        return Fraction(frame) / self.fps

    def ticks(self, frame):
        """(whole tick, fraction of a tick) for a frame."""
        t = self.seconds(frame) * self.tick
        whole = math.floor(t)
        return int(whole), float(t - whole)


def _rate(r):
    return (int(r.numerator), int(r.denominator))


def _unbounded(section, clock, start, end):
    """The camera keeps its first / last pose before and after the keys."""
    done = 0
    for fn in ("set_start_frame_bounded", "set_end_frame_bounded"):
        try:
            getattr(section, fn)(False)
            done += 1
        except Exception:
            pass
    if done < 2:
        _set_range(section, clock, start, end)


def _set_range(section, clock, start, end):
    try:
        section.set_range_seconds(float(clock.seconds(start)), float(clock.seconds(end)))
    except Exception:
        section.set_range(start, end)


def _key_all(channel, clock, start, values):
    interp = getattr(unreal.MovieSceneKeyInterpolation, KEY_INTERP)
    unit = unreal.MovieSceneTimeUnit.TICK_RESOLUTION
    for i, v in enumerate(values):
        whole, sub = clock.ticks(start + i)
        channel.add_key(unreal.FrameNumber(whole), float(v), sub, unit, interp)
    try:
        channel.set_default(float(values[0]))
    except Exception:
        pass


def _last_key_seconds(channel, clock):
    keys = list(channel.get_keys())
    if not keys:
        return None
    t = keys[-1].get_time(unreal.MovieSceneTimeUnit.TICK_RESOLUTION)
    ticks = Fraction(int(t.frame_number.value)) + Fraction(float(t.sub_frame))
    return float(ticks / clock.tick)


def _channels(section):
    chans = list(section.get_all_channels())
    by_name = {}
    for c in chans:
        try:
            by_name[str(c.channel_name)] = c
        except Exception:
            pass
    order = ["Location.X", "Location.Y", "Location.Z", "Rotation.X", "Rotation.Y", "Rotation.Z",
             "Scale.X", "Scale.Y", "Scale.Z"]
    if all(n in by_name for n in order):
        return [by_name[n] for n in order]
    return chans[:9]


TRANSFORM_KEYS = ("Location.X", "Location.Y", "Location.Z", "Rotation.X", "Rotation.Y", "Rotation.Z")
CAM_TAG = "BlenderBridgeCam_"
OUR_FLOATS = ("CurrentFocalLength", "ManualFocusDistance")


def sequence_path(man):
    root = man["unreal_root"].rstrip("/")
    return f"{root}/Sequences", "LS_" + man["name"]


def wanted_keys(a, clock, start):
    """The keys Blender asks for: name -> [(seconds, value)]."""
    rots = []
    for fwd, up in zip(a["forward"], a["up"]):
        r = unreal.MathLibrary.make_rot_from_xz(unreal.Vector(*fwd), unreal.Vector(*up))
        rots.append((r.roll, r.pitch, r.yaw))
    rots = continuous_euler(rots)
    secs = [float(clock.seconds(start + i)) for i in range(len(a["location"]))]
    out = {}
    for axis in range(3):
        out[TRANSFORM_KEYS[axis]] = list(zip(secs, [p[axis] for p in a["location"]]))
        out[TRANSFORM_KEYS[3 + axis]] = list(zip(secs, [r[axis] for r in rots]))
    if a.get("lens"):
        out["lens"] = list(zip(secs, a["lens"]))
    if a.get("focus_distance"):
        out["focus"] = list(zip(secs, a["focus_distance"]))
    return out


def _channel_keys(channel, clock):
    out = []
    for k in channel.get_keys():
        t = k.get_time(unreal.MovieSceneTimeUnit.TICK_RESOLUTION)
        ticks = Fraction(int(t.frame_number.value)) + Fraction(float(t.sub_frame))
        out.append((float(ticks / clock.tick), float(k.get_value())))
    return out


def current_keys(seq, binding, clock):
    """The keys our tracks hold now, in the same form as wanted_keys."""
    out = {}
    for t in binding.get_tracks():
        if isinstance(t, unreal.MovieScene3DTransformTrack):
            sections = list(t.get_sections())
            if sections:
                for n, c in zip(TRANSFORM_KEYS, _channels(sections[0])[:6]):
                    out[n] = _channel_keys(c, clock)
            break
    child = _child_binding(seq, binding)
    if child is not None:
        for t in child.get_tracks():
            if isinstance(t, unreal.MovieSceneFloatTrack):
                prop = str(t.get_property_name())
                if prop in OUR_FLOATS and list(t.get_sections()):
                    out["lens" if prop == "CurrentFocalLength" else "focus"] = \
                        _channel_keys(t.get_sections()[0].get_all_channels()[0], clock)
    return out


def keys_hash(keys):
    import hashlib
    import json
    norm = {n: [[round(s, 4), round(v, 2) + 0.0] for s, v in ks] for n, ks in sorted(keys.items())}
    return hashlib.sha1(json.dumps(norm, sort_keys=True).encode()).hexdigest()


def _tag(label):
    import re
    return CAM_TAG + re.sub(r"[^A-Za-z0-9_]", "_", label)


def record_keys(seq, label, digest):
    unreal.EditorAssetLibrary.set_metadata_tag(seq, _tag(label), digest)


def recorded_keys(seq, label):
    try:
        return str(unreal.EditorAssetLibrary.get_metadata_tag(seq, _tag(label)) or "") or None
    except Exception:
        return None


def find_binding(seq, label):
    """The top-level binding Unreal shows with this name (component bindings sit under it)."""
    bindings = list(seq.get_bindings())
    ids = {str(b.get_id()) for b in bindings}
    for b in bindings:
        try:
            parent = b.get_parent()
            if parent is not None and str(parent.get_id()) in ids and str(parent.get_id()) != str(b.get_id()):
                continue
        except Exception:
            pass
        if str(b.get_display_name()) == label:
            return b
    return None


def _child_binding(seq, binding):
    for b in seq.get_bindings():
        try:
            parent = b.get_parent()
            if parent is not None and str(parent.get_id()) == str(binding.get_id()):
                return b
        except Exception:
            pass
    return None


def _component_binding(seq, binding, actor):
    child = _child_binding(seq, binding)
    if child is not None:
        return child
    comp_binding = seq.add_possessable(actor.get_cine_camera_component())
    try:
        comp_binding.set_parent(binding)
    except Exception:
        pass
    return comp_binding


def _remove_our_tracks(seq, binding):
    ours = tuple(c for c in (getattr(unreal, "MovieScene3DTransformTrack", None),
                             getattr(unreal, "MovieSceneSkeletalAnimationTrack", None),
                             getattr(unreal, "MovieSceneControlRigParameterTrack", None))
                 if isinstance(c, type))
    for t in list(binding.get_tracks()):
        if ours and isinstance(t, ours):
            binding.remove_track(t)
    child = _child_binding(seq, binding)
    if child is not None:
        for t in list(child.get_tracks()):
            if isinstance(t, unreal.MovieSceneFloatTrack) and str(t.get_property_name()) in OUR_FLOATS:
                child.remove_track(t)


def _clear(seq, labels):
    """Re-import: drop our old camera bindings (their actors were replaced) and the camera cuts.
    Anything else someone added to the sequence by hand stays."""
    bindings = list(seq.get_bindings())
    ours = set()
    for b in bindings:
        if str(b.get_display_name()) in labels:
            ours.add(str(b.get_id()))
    for b in bindings:
        try:
            parent = b.get_parent()
            if parent is not None and str(parent.get_id()) in ours:
                b.remove()
        except Exception:
            pass
    for b in list(seq.get_bindings()):
        if str(b.get_id()) in ours:
            b.remove()
    tracks = _first(seq, ("get_tracks", "get_master_tracks"))
    for t in list(tracks):
        if isinstance(t, unreal.MovieSceneCameraCutTrack):
            _first(seq, ("remove_track", "remove_master_track"), t)


def _binding_id(seq, binding):
    """The camera cut's reference to a binding (the API name moved between engine versions)."""
    attempts = (lambda: seq.get_binding_id(binding),
                lambda: seq.get_portable_binding_id(seq, binding),
                lambda: unreal.MovieSceneSequenceExtensions.get_portable_binding_id(seq, seq, binding),
                lambda: seq.make_binding_id(binding, unreal.MovieSceneObjectBindingSpace.LOCAL))
    last = None
    for attempt in attempts:
        try:
            return attempt()
        except Exception as exc:
            last = exc
    raise last


def _float_track(binding, prop, path, clock, start, end, values):
    track = binding.add_track(unreal.MovieSceneFloatTrack)
    track.set_property_name_and_path(prop, path)
    section = track.add_section()
    _unbounded(section, clock, start, end + 1)
    _key_all(section.get_all_channels()[0], clock, start, values)


def _playback(seq, clock, start, end):
    """Playback, work and view ranges, set by exact time."""
    s0, s1 = float(clock.seconds(start)), float(clock.seconds(end + 1))
    try:
        seq.set_playback_start_seconds(s0)
        seq.set_playback_end_seconds(s1)
    except Exception:
        seq.set_playback_start(start)
        seq.set_playback_end(end + 1)
    pad = float(clock.seconds(5))
    for fn, v in (("set_work_range_start", s0), ("set_work_range_end", s1),
                  ("set_view_range_start", s0 - pad), ("set_view_range_end", s1 + pad)):
        try:
            getattr(seq, fn)(v)
        except Exception:
            pass


def _character_tracks(seq, clock, start, end, place, actor, assets, advanced, log):
    """One character: its scene animation as a Skeletal Animation section, and the armature's own
    movement as a transform track (location / rotation on every frame, like the cameras)."""
    label = place.get("label") or place["name"]
    binding = find_binding(seq, label) if advanced else None
    if binding is None:
        binding = seq.add_possessable(actor)
    else:
        _remove_our_tracks(seq, binding)
    anim = (assets.get("anims") or {}).get(place.get("animation")) if place.get("animation") else None
    if anim is not None:
        info = next((a for a in (assets.get("info") or {}).get("animations", []) if a["asset_name"] == place["animation"]),
                    None)
        a_start = int(info["frame_start"]) if info else start
        frames = int(info["frames"]) if info else end - start + 1
        track = binding.add_track(unreal.MovieSceneSkeletalAnimationTrack)
        section = track.add_section()
        params = section.get_editor_property("params")
        params.set_editor_property("animation", anim)
        section.set_editor_property("params", params)
        _set_range(section, clock, a_start, a_start + frames)
    motion = place.get("motion")
    if motion:
        keys = wanted_keys(motion, clock, int(motion["frame_start"]))
        track = binding.add_track(unreal.MovieScene3DTransformTrack)
        section = track.add_section()
        _unbounded(section, clock, start, end + 1)
        ch = _channels(section)
        for n, c in zip(TRANSFORM_KEYS, ch[:6]):
            _key_all(c, clock, int(motion["frame_start"]), [v for _, v in keys[n]])
        scale = place["unreal"]["scale"]
        for axis, value in zip((6, 7, 8), scale):
            try:
                ch[axis].set_default(float(value))
            except Exception:
                pass
    try:
        record_keys(seq, label, keys_hash(current_keys(seq, binding, clock)))
    except Exception:
        pass
    return (anim is not None or bool(motion)), (binding if anim is not None else None)


def build_sequence(man, root, placed_cameras, eas, finish, log, options=None, placed_chars=None, char_assets=None):
    """placed_cameras: manifest camera index -> CineCameraActor. Returns actors placed (0 or 1).
    options (Advanced Import): {'skip': labels left untouched, 'choice': {label: 'blender'|'unreal'}}.
    Advanced keeps each camera's binding (so tracks added by hand stay) and an existing camera cut.
    placed_chars / char_assets: characters, whose animation and movement go in the sequence too."""
    advanced = options is not None
    skip, choice = (options or {}).get("skip", set()), (options or {}).get("choice", {})
    cams = man.get("cameras", [])
    animated = [(i, c) for i, c in enumerate(cams) if c.get("animation") and placed_cameras.get(i)
                and (c.get("label") or c["name"]) not in skip]
    placed_chars, char_assets = placed_chars or {}, char_assets or {}
    moving_chars = [p for p in man.get("character_placements", [])
                    if placed_chars.get(p["character"]) is not None and (p.get("animation") or p.get("motion"))]
    if not animated and not moving_chars:
        return 0
    if animated:
        first = animated[0][1]["animation"]
    else:
        r = man.get("render") or {}
        first = {"frame_start": r.get("frame_start", 1), "frame_end": r.get("frame_end", 250),
                 "fps": r.get("frame_rate") or [24, 1]}
    start, end = int(first["frame_start"]), int(first["frame_end"])
    num, den = (int(v) for v in first["fps"])
    folder, name = sequence_path(man)
    seq = load(f"{folder}/{name}")
    if seq is None:
        seq = asset_tools().create_asset(name, folder, unreal.LevelSequence, unreal.LevelSequenceFactoryNew())
    if seq is None:
        log.warn(f"could not create the Level Sequence {folder}/{name}; camera animation was not imported")
        return 0
    labels = {c.get("label") or c["name"] for c in cams} | {p.get("label") or p["name"] for p in moving_chars}
    if not advanced:
        _clear(seq, labels)     # Quick Import: the camera bindings and the camera cut are rebuilt

    seq.set_display_rate(unreal.FrameRate(num, den))
    # Every display frame should land on a whole tick (29.97 fps does not with the default 24000).
    tick = _rate(seq.get_tick_resolution())
    if (tick[0] * den) % (num * tick[1]):
        per_frame = math.ceil(tick[0] * den / (tick[1] * num))
        try:
            seq.set_tick_resolution(unreal.FrameRate(num * per_frame, den))
        except Exception as exc:
            log.info(f"could not set the sequence tick resolution ({exc}); keys use sub-ticks instead")
        tick = _rate(seq.get_tick_resolution())
    clock = Clock((num, den), tick)
    _playback(seq, clock, start, end)

    bound = {}
    keyed = 0
    check = None
    for i, cam in animated:
        actor = placed_cameras[i]
        a = cam["animation"]
        label = cam.get("label") or cam["name"]
        if (int(a["frame_start"]), int(a["frame_end"])) != (start, end) or list(a["fps"]) != first["fps"]:
            log.warn(f"camera '{cam['name']}': its frame range or frame rate differs from the others; skipped")
            continue
        binding = find_binding(seq, label) if advanced else None
        if binding is not None and choice.get(label, "blender") == "unreal":
            bound[i] = binding          # keep the keys made in Unreal; the binding still points at the camera
            continue
        if binding is None:
            binding = seq.add_possessable(actor)
        else:
            _remove_our_tracks(seq, binding)     # tracks added by hand under the camera stay
        bound[i] = binding
        keys = wanted_keys(a, clock, start)
        track = binding.add_track(unreal.MovieScene3DTransformTrack)
        section = track.add_section()
        _unbounded(section, clock, start, end + 1)
        ch = _channels(section)
        for n, c in zip(TRANSFORM_KEYS, ch[:6]):
            _key_all(c, clock, start, [v for _, v in keys[n]])
        if check is None:
            check = ch[0]
        for axis in (6, 7, 8):
            try:
                ch[axis].set_default(1.0)                   # unkeyed scale would default to 0
            except Exception:
                pass
        if a.get("lens") or a.get("focus_distance"):
            comp_binding = _component_binding(seq, binding, actor)
            if a.get("lens"):
                _float_track(comp_binding, "CurrentFocalLength", "CurrentFocalLength", clock, start, end, a["lens"])
            if a.get("focus_distance"):
                _float_track(comp_binding, "ManualFocusDistance", "FocusSettings.ManualFocusDistance",
                             clock, start, end, a["focus_distance"])
        try:
            record_keys(seq, label, keys_hash(current_keys(seq, binding, clock)))
        except Exception as exc:
            log.info(f"camera '{label}': could not record its keys ({exc})")
        keyed += 1

    chars_done, to_bake = 0, []
    for p in moving_chars:
        try:
            ok, anim_binding = _character_tracks(seq, clock, start, end, p, placed_chars[p["character"]],
                                                 char_assets.get(p["character"], {}), advanced, log)
            if ok:
                chars_done += 1
            if anim_binding is not None:
                to_bake.append((p.get("label") or p["name"], anim_binding))
        except Exception as exc:
            log.warn(f"character '{p['name']}': could not add it to the sequence ({exc})")
    man["_bake_to_rig"] = (seq, to_bake)

    # Camera cut: look through Blender's active camera (bound even if it doesn't move).
    active = next((i for i, c in enumerate(cams) if c.get("active") and placed_cameras.get(i)), None)
    if active is not None and active not in bound:
        bound[active] = seq.add_possessable(placed_cameras[active])
    view = active if active is not None else next(iter(bound), None)
    has_cut = advanced and any(isinstance(t, unreal.MovieSceneCameraCutTrack)
                               for t in _first(seq, ("get_tracks", "get_master_tracks")))
    if view is not None and not has_cut:
        try:
            cut = _first(seq, ("add_track", "add_master_track"), unreal.MovieSceneCameraCutTrack)
            section = cut.add_section()
            _set_range(section, clock, start, end + 1)
            section.set_camera_binding_id(_binding_id(seq, bound[view]))
        except Exception as exc:
            log.warn(f"could not add the camera cut to the sequence: {exc}")

    # Unreal must show the Blender frame rate, and the last key must sit at the right second.
    seq.set_display_rate(unreal.FrameRate(num, den))
    _playback(seq, clock, start, end)
    shown = _rate(seq.get_display_rate())
    if Fraction(*shown) != clock.fps:
        log.warn(f"the sequence shows {shown[0] / shown[1]:.3f} fps instead of Blender's {num / den:.3f} fps; "
                 f"timing is still correct in seconds")
    timing = ""
    if check is not None:
        try:
            got, want = _last_key_seconds(check, clock), float(clock.seconds(end))
            timing = f"; last camera key at {got:.3f} s (expected {want:.3f} s)"
            if got is None or abs(got - want) > 0.5 / float(clock.fps):
                log.warn(f"camera keys are mistimed: the last key is at {got} s, it should be at {want:.3f} s")
        except Exception as exc:
            log.info(f"could not read the camera keys back to check their timing: {exc}")

    unreal.EditorAssetLibrary.save_loaded_asset(seq, False)
    log.notes.append(f"{keyed} animated camera(s)" + (f" and {chars_done} character(s)" if chars_done else "")
                     + f" -> Level Sequence {folder}/{name} (frames {start}-{end} at {num / den:.3f} fps{timing})")
    actor = eas.spawn_actor_from_class(unreal.LevelSequenceActor, unreal.Vector(0, 0, 0), unreal.Rotator(0, 0, 0))
    if actor is None:
        return 0
    try:
        actor.set_sequence(seq)
    except Exception:
        try:
            actor.set_editor_property("level_sequence_asset", seq)
        except Exception as exc:
            log.warn(f"sequence actor: could not assign the sequence ({exc})")
    finish(actor, name, "Blender/Sequence")
    return 1
