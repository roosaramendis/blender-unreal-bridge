"""Advanced Import: work out what an export would bring in and what it would change, without
touching anything. The window shows this plan; options_from_plan turns the user's ticks and
choices back into options for importer.import_manifest."""
import json
import os

import unreal

from . import graphs, importer, masters, scatter, sequence
from .util import Log, exists, load

# statuses
NEW = "New"
SAME = "Unchanged"
BLENDER = "Changed in Blender"
UNREAL = "Changed in Unreal"
BOTH = "Changed in both"
NO_RECORD = "Differs (no record of edits)"
GONE = "Gone from Blender"
PRESENT = "In Unreal"

CHOICES = {"blender": "Use Blender", "unreal": "Keep Unreal", "merge": "Merge (keep my edits)"}
ASSET_DIRS = ("Meshes", "Materials", "Textures", "Blueprints", "Foliage")


def _item(id, name, status, tick=True, choices=(), choice=None, note=""):
    return {"id": id, "name": name, "status": status, "tick": tick, "choices": list(choices),
            "choice": choice, "note": note}


def _status(recorded, current, wanted):
    if recorded is None:
        return SAME if current == wanted else NO_RECORD
    edited, changed = current != recorded, wanted != recorded
    if edited and changed:
        return BOTH
    return UNREAL if edited else BLENDER if changed else SAME


def _materials(man, root, log):
    items = []
    textures = importer.texture_lookup(man, root + "/Textures")
    for key, entry in man["materials"].items():
        path = f"{root}/Materials/{entry['asset_name']}"
        mi = load(path)
        if mi is None:
            items.append(_item("mat:" + key, entry["asset_name"], NEW))
            continue
        if entry.get("graph"):
            wanted = importer.normalize_params(
                graphs.instance_params(entry, textures, graphs.base_path(man, entry["graph"]["family"])))
        else:
            master = masters.master_path(entry.get("blend_mode", "opaque"))
            wanted = importer.normalize_params(importer.material_params(key, entry, textures, master, Log()))
        status = _status(importer.recorded_params(mi), importer.normalize_params(importer.read_params(mi)), wanted)
        if status in (UNREAL, BOTH, NO_RECORD):
            choice, note = "merge", "Merge keeps the settings you changed in Unreal and takes the rest from Blender"
        else:
            choice, note = "blender", ""
        items.append(_item("mat:" + key, entry["asset_name"], status, True,
                           ("blender", "unreal", "merge"), choice, note))
    return items


def _meshes(man, root):
    items = []
    for key, info in man["meshes"].items():
        mesh = load(f"{root}/Meshes/{info['asset_name']}")
        if mesh is None:
            status = NEW
        else:
            status = SAME if importer._unchanged(mesh, info.get("sha1")) else BLENDER
        items.append(_item("mesh:" + key, info["asset_name"], status,
                           note="Unticked: the mesh in Unreal is left as it is"))
    return items


def _actors():
    try:
        return {str(a.get_actor_label()): a for a in importer._tagged_actors()}
    except Exception:
        return {}


def _present(map_exists, map_open):
    """Is an actor with this label already in the export's map? (Only checkable while it's open.)"""
    if not map_exists:
        return lambda label: False
    if not map_open:
        return lambda label: True
    actors = _actors()
    return lambda label: label in actors


def _lights_cameras(man, present):
    L = importer._label
    lights = [_item("light:" + L(l), L(l), PRESENT if present(L(l)) else NEW,
                    note=f"{l['type'].title()} light. Unticked: left out (or left as it is in Unreal)")
              for l in man.get("lights", [])]
    cams = [_item("cam:" + L(c), L(c), PRESENT if present(L(c)) else NEW,
                  note=("Camera with animation" if c.get("animation") else "Camera")
                  + ". Unticked: left out (or left as it is in Unreal)")
            for c in man.get("cameras", [])]
    return lights, cams


def _camera_animation(man):
    folder, name = sequence.sequence_path(man)
    seq = load(f"{folder}/{name}")
    items = []
    for c in man.get("cameras", []):
        a = c.get("animation")
        if not a:
            continue
        label = importer._label(c)
        frames = f"frames {a['frame_start']}-{a['frame_end']}"
        binding = sequence.find_binding(seq, label) if seq is not None else None
        if binding is None:
            items.append(_item("anim:" + label, label, NEW, note=frames))
            continue
        tick = (24000, 1)
        try:
            tick = sequence._rate(seq.get_tick_resolution())
        except Exception:
            pass
        clock = sequence.Clock(a["fps"], tick)
        wanted = sequence.keys_hash(sequence.wanted_keys(a, clock, int(a["frame_start"])))
        current = sequence.keys_hash(sequence.current_keys(seq, binding, clock))
        status = _status(sequence.recorded_keys(seq, label), current, wanted)
        choice = "unreal" if status in (UNREAL, BOTH) else "blender"
        note = frames + "; tracks you added under this camera are kept either way"
        items.append(_item("anim:" + label, label, status, True, ("blender", "unreal"), choice, note))
    return items


def _scatters(man, root, present, map_exists, map_open):
    """Foliage: Blender's or Unreal's version. Instanced actors: in or left as they are. Scatters
    inside a group's Blueprint aren't listed (Blueprints are always rebuilt)."""
    items = []
    blueprint_mode = (man.get("hierarchy") or {}).get("mode") == "BLUEPRINT"
    for sc in man.get("scatters") or []:
        label = scatter.label_of(sc)
        n = f"{sc['count']:,} copies"
        if sc["as"] != "FOLIAGE":
            if not (blueprint_mode and sc.get("unit") is not None):
                items.append(_item("scatter:" + label, label, PRESENT if present(label) else NEW,
                                   note=n + ", instanced actor. Unticked: left out (or left as it is in Unreal)"))
            continue
        state = scatter.foliage_state(root, sc, map_open) if map_exists else "new"
        status = {"new": NEW, "same": SAME, "blender": BLENDER, "unreal": UNREAL, "both": BOTH}[state]
        # nothing new in Blender: keeping what's in the level is always safe
        choice = "blender" if state in ("new", "blender") else "unreal"
        note = n + ", foliage. Keep Unreal keeps what you painted or erased"
        if state != "new" and not map_open:
            note += ". Open the export's map first to see if you did"
        items.append(_item("scatter:" + label, label, status, True, ("blender", "unreal"), choice, note))
    return items


def _world(man, present):
    world = man.get("world") or {}
    if world.get("type", "none") == "none":
        return []
    status = PRESENT if any(present(l) for l in importer.WORLD_LABELS) else NEW
    what = "HDRI " + world.get("asset_name", "") if world.get("type") == "hdri" else "Sky colour"
    return [_item("world", "Sky dome + sky light", status, note=what)]


def _expected(man):
    names = {i["asset_name"] for i in man["meshes"].values()}
    names |= {i["asset_name"] for i in man["materials"].values()}
    names |= {i["asset_name"] for i in man["textures"].values()}
    names.add(f"M_{man['name']}_Sky")
    world = man.get("world") or {}
    if world.get("asset_name"):
        names.add(world["asset_name"])
    for sc in man.get("scatters") or []:
        names |= {p["foliage"] for p in sc["parts"] if p.get("foliage")}
        if sc.get("blueprint"):
            names.add(sc["blueprint"])
    for unit in (man.get("hierarchy") or {}).get("units", []):
        if unit.get("blueprint"):
            names.add(unit["blueprint"])
    return names


def _gone(man, root):
    expected = _expected(man)
    items = []
    for sub in ASSET_DIRS:
        folder = f"{root}/{sub}"
        if not unreal.EditorAssetLibrary.does_directory_exist(folder):
            continue
        for p in unreal.EditorAssetLibrary.list_assets(folder, recursive=False):
            path = str(p).split(".")[0]
            name = path.split("/")[-1]
            if name not in expected:
                items.append(_item("gone:" + path, f"{sub}/{name}", GONE, tick=False,
                                   note="Ticked: deleted from Unreal"))
    return items


def choices_file(name):
    return os.path.join(unreal.Paths.project_saved_dir(), "BlenderBridge", f"advanced_{name}.json")


def build_plan(manifest_path):
    with open(manifest_path, encoding="utf-8") as f:
        man = json.load(f)
    if man.get("format") != "blender_bridge":
        raise ValueError("that file is not a Blender Bridge manifest")
    root = man["unreal_root"].rstrip("/")
    scene = man.get("mode") == "SCENE"
    map_path = f"{root}/Maps/{man['name']}"
    map_exists = scene and exists(map_path)
    map_open = False
    if map_exists:
        try:
            world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
            map_open = str(world.get_path_name()).split(".")[0] == map_path
        except Exception:
            pass
    log = Log()
    groups = [
        {"id": "meshes", "title": "Meshes", "items": _meshes(man, root)},
        {"id": "materials", "title": "Materials", "items": _materials(man, root, log)},
    ]
    if scene:
        present = _present(map_exists, map_open)
        lights, cams = _lights_cameras(man, present)
        groups += [{"id": "lights", "title": "Lights", "items": lights},
                   {"id": "cameras", "title": "Cameras", "items": cams},
                   {"id": "camera_anim", "title": "Camera animation (Level Sequence)",
                    "items": _camera_animation(man)},
                   {"id": "scatters", "title": "Scattered copies",
                    "items": _scatters(man, root, present, map_exists, map_open)},
                   {"id": "world", "title": "World / HDRI", "items": _world(man, present)}]
    groups.append({"id": "gone", "title": "Gone from Blender (in Unreal, not in this export)",
                   "items": _gone(man, root)})
    groups = [g for g in groups if g["items"]]
    first = not any(unreal.EditorAssetLibrary.does_directory_exist(f"{root}/{d}") for d in ASSET_DIRS)
    plan = {"manifest": manifest_path, "name": man["name"], "root": root, "mode": man.get("mode"),
            "first_import": first, "map_exists": map_exists, "map_open": map_open, "groups": groups}
    _apply_saved(plan)
    return plan


def _apply_saved(plan):
    """Pre-fill the ticks and choices made the last time for this export."""
    try:
        with open(choices_file(plan["name"]), encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    for g in plan["groups"]:
        for it in g["items"]:
            s = saved.get(it["id"])
            if not s or it["status"] == GONE:
                continue
            it["tick"] = bool(s.get("tick", it["tick"]))
            if s.get("choice") in it["choices"] and it["status"] not in (NEW, SAME):
                it["choice"] = s["choice"]


def save_choices(plan):
    data = {it["id"]: {"tick": it["tick"], "choice": it["choice"]}
            for g in plan["groups"] for it in g["items"] if it["status"] != GONE}
    path = choices_file(plan["name"])
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
    except OSError:
        pass


def options_from_plan(plan):
    """Ticks and choices -> importer options."""
    o = {"meshes": {"skip": set()}, "materials": {"skip": set(), "choice": {}},
         "lights": {"skip": set()}, "cameras": {"skip": set()},
         "camera_anim": {"skip": set(), "choice": {}}, "scatters": {"skip": set(), "choice": {}}, "world": {"skip": False}, "delete": []}
    for g in plan["groups"]:
        for it in g["items"]:
            kind, _, key = it["id"].partition(":")
            if kind == "gone":
                if it["tick"]:
                    o["delete"].append(key)
                continue
            if kind == "world":
                o["world"]["skip"] = not it["tick"]
                continue
            section = {"mesh": "meshes", "mat": "materials", "light": "lights", "cam": "cameras",
                       "anim": "camera_anim", "scatter": "scatters"}[kind]
            if not it["tick"]:
                o[section]["skip"].add(key)
            elif it["choice"] and "choice" in o[section]:
                o[section]["choice"][key] = it["choice"]
    return o
