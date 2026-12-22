"""Unreal side of characters, in a fake Unreal, with the manifest test_characters.py exported:
skeletal mesh + animations imported with the right Interchange settings (animations onto the
character's skeleton), our names kept, materials by slot name, unchanged files skipped on
re-import, actors placed and animated, the sword attached to the hand bone, and the sequence
getting an animation section and a transform track."""
import json
import sys
import types
from unittest.mock import MagicMock

sys.path.insert(0, "/home/claude/bridge/unreal/BlenderBridge/Content/Python")
u = types.ModuleType("unreal")
sys.modules["unreal"] = u
for n in ("log", "log_warning", "log_error"):
    setattr(u, n, lambda *a: None)


class Obj:
    def __init__(self, path, **props):
        self.path, self.p = path, dict(props)
    def get_path_name(self):
        return self.path + "." + self.path.split("/")[-1]
    def get_name(self):
        return self.path.split("/")[-1]
    def set_editor_property(self, k, v):
        self.p[k] = v
    def get_editor_property(self, k):
        return self.p.get(k)


class SkeletalMesh(Obj): pass
class Skeleton(Obj): pass
class AnimSequence(Obj): pass
class PhysicsAsset(Obj): pass
class MaterialInterface(Obj): pass


class SkeletalMaterial(Obj):
    pass


class Pipe(Obj):
    def __init__(self):
        super().__init__("pipe")
        for sub in ("material_pipeline", "mesh_pipeline", "common_meshes_properties",
                    "common_skeletal_meshes_and_animations_properties", "animation_pipeline"):
            self.p[sub] = Obj(sub)
        self.p["material_pipeline"].p["texture_pipeline"] = Obj("tex")


class Override:
    def __init__(self): self.pipes = []
    def add_pipeline(self, p): self.pipes.append(p)


class Task:
    def __init__(self): self.filename = self.destination_path = self.destination_name = None; self.options = None
    def get_editor_property(self, k):
        return getattr(self, k, None)
    def set_editor_property(self, k, v):
        setattr(self, k, v)


store, meta, imports = {}, {}, []


def import_tasks(tasks):
    for t in tasks:
        pipe = t.options.pipes[0]
        anims_only = pipe.p["common_skeletal_meshes_and_animations_properties"].p.get("import_only_animations")
        imports.append((t.filename.split("/")[-1], anims_only,
                        pipe.p["common_skeletal_meshes_and_animations_properties"].p.get("skeleton")))
        if anims_only:
            # Interchange names the animation after the take, not our destination name
            path = f"{t.destination_path}/{t.destination_name}_Anim"
            store[path] = AnimSequence(path)
            t.imported_object_paths = [store[path].get_path_name()]
        else:
            path = f"{t.destination_path}/{t.destination_name}"
            skel = Skeleton(path[:-0 or None] + "_Skeleton")
            mats = [SkeletalMaterial("m", material_slot_name=n) for n in ("MI_Skin", "MI_Cloth")]
            store[path] = SkeletalMesh(path, skeleton=skel, materials=mats)
            t.imported_object_paths = [store[path].get_path_name(), skel.get_path_name()]


def load(path):
    return store.get(path.split(".")[0])


def rename(old, new):
    store[new] = store.pop(old)
    store[new].path = new
    return True


u.SkeletalMesh, u.Skeleton, u.AnimSequence, u.PhysicsAsset = SkeletalMesh, Skeleton, AnimSequence, PhysicsAsset
u.MaterialInterface = MaterialInterface
u.InterchangeGenericAssetsPipeline = Pipe
u.InterchangePipelineStackOverride = Override
u.AssetImportTask = Task
u.InterchangeForceMeshType = types.SimpleNamespace(IFMT_SKELETAL_MESH="SK")
u.InterchangeMaterialSearchLocation = types.SimpleNamespace(ALL_ASSETS="ALL")
u.EditorAssetLibrary = types.SimpleNamespace(
    load_asset=load, does_asset_exist=lambda p: p in store, rename_asset=rename,
    delete_loaded_asset=lambda a: store.pop(a.path, None),
    get_metadata_tag=lambda a, k: meta.get((a.path, k)), set_metadata_tag=lambda a, k, v: meta.__setitem__((a.path, k), v))
u.AssetToolsHelpers = types.SimpleNamespace(get_asset_tools=lambda: types.SimpleNamespace(import_asset_tasks=import_tasks))
u.__getattr__ = lambda name: MagicMock(name=name)

from blender_bridge import characters, util  # noqa: E402
from blender_bridge.util import Log  # noqa: E402
util.load = load
characters.load = load
characters.asset_tools = lambda: types.SimpleNamespace(import_asset_tasks=import_tasks)

man = json.load(open("/tmp/exp/char_scene/manifest.json"))
mats = {k: MaterialInterface(f"/Game/M/{e['asset_name']}") for k, e in man["materials"].items()}
HASH = "BB"
unchanged = lambda a, sha: bool(sha) and meta.get((a.path, HASH)) == sha   # noqa: E731
stamp = lambda a, sha: meta.__setitem__((a.path, HASH), sha)              # noqa: E731
norm = lambda n: str(n).lower()                                           # noqa: E731
task = types.SimpleNamespace(enter_progress_frame=lambda *a: None)

log = Log()
out = characters.import_characters(man, "/tmp/exp/char_scene", "/Game/X/Characters", mats, log, task,
                                   unchanged, stamp, norm)
rig = out["Rig"]
assert isinstance(rig["mesh"], SkeletalMesh) and rig["mesh"].path == "/Game/X/Characters/Rig/SK_Rig"
assert sorted(rig["anims"]) == ["A_Rig_Scene", "A_Rig_Walk", "A_Rig_Wave"], sorted(rig["anims"])
for name, seq in rig["anims"].items():
    assert seq.path == f"/Game/X/Characters/Rig/Animations/{name}", seq.path       # renamed to our name
assert imports[0][1] is False and all(i[1] is True and i[2] is rig["skeleton"] for i in imports[1:]), imports
slot_mi = {m.p["material_slot_name"]: m.p["material_interface"].path.split("/")[-1] for m in rig["mesh"].p["materials"]}
assert slot_mi == {"MI_Skin": "MI_Skin", "MI_Cloth": "MI_Cloth"}, slot_mi
assert not log.warnings, log.warnings
print("import:", rig["mesh"].path, "| skeleton", rig["skeleton"].path, "| anims", sorted(rig["anims"]), "|", log.notes[-1])

n_before = len(imports)
out2 = characters.import_characters(man, "/tmp/exp/char_scene", "/Game/X/Characters", mats, Log(), task,
                                    unchanged, stamp, norm)
assert len(imports) == n_before and out2["Rig"]["mesh"] is rig["mesh"]
print("re-import with nothing changed: nothing imported again")

# placement + attaching
spawned = []


class Actor:
    def __init__(self, asset, loc, rot):
        self.asset, self.loc, self.rot, self.calls = asset, loc, rot, []
        self.comp = MagicMock()
        self.root = MagicMock()
    def get_editor_property(self, k):
        return {"skeletal_mesh_component": self.comp, "root_component": self.root}[k]
    def set_actor_scale3d(self, s): self.calls.append(("scale", s))
    def attach_to_actor(self, parent, socket, *rules): self.calls.append(("attach", parent, socket))
    def set_actor_relative_location(self, v, *a): self.calls.append(("rel_loc", v))
    def set_actor_relative_rotation(self, v, *a): self.calls.append(("rel_rot", v))
    def set_actor_relative_scale3d(self, v): self.calls.append(("rel_scale", v))


eas = types.SimpleNamespace(spawn_actor_from_object=lambda a, l, r: spawned.append(Actor(a, l, r)) or spawned[-1])
finished = []
placed = characters.place(man, eas, out, lambda a, label, folder: finished.append(label), lambda p: "Blender", log)
actor = placed["Rig"]
assert actor.asset is rig["mesh"] and finished == ["Rig"]
actor.comp.set_animation.assert_called_once_with(rig["anims"]["A_Rig_Scene"])
sword_i = next(i for i, o in enumerate(man["objects"]) if o["name"] == "Sword")
sword = Actor("sword", None, None)
n = characters.attach_props(man, {sword_i: sword}, placed, log)
assert n == 1 and sword.calls[0] == ("attach", actor, "hand"), sword.calls
sword.root.set_mobility.assert_called_once()
print("placed the character playing A_Rig_Scene; Sword attached to bone 'hand' with its offset")

# sequence tracks
from blender_bridge import sequence  # noqa: E402
tracks = []


class Section:
    def __init__(self): self.p = {"params": Obj("params")}; self.range = None
    def get_editor_property(self, k): return self.p[k]
    def set_editor_property(self, k, v): self.p[k] = v


class Track:
    def __init__(self, cls): self.cls, self.sections = cls, []
    def add_section(self):
        self.sections.append(Section()); return self.sections[-1]


class Binding:
    def add_track(self, cls):
        tracks.append(Track(cls)); return tracks[-1]


seq = types.SimpleNamespace(add_possessable=lambda a: Binding())
u.MovieSceneSkeletalAnimationTrack = "SkelAnimTrack"
u.MovieScene3DTransformTrack = "TransformTrack"
keyed = []
sequence._set_range = lambda sec, clock, a, b: setattr(sec, "range", (a, b))
sequence._unbounded = lambda *a: None
sequence._channels = lambda sec: [types.SimpleNamespace(set_default=lambda v: None) for _ in range(9)]
sequence._key_all = lambda ch, clock, start, values: keyed.append(len(values))
sequence.wanted_keys = lambda a, clock, start: {k: [(0, 0.0)] * len(a["location"]) for k in sequence.TRANSFORM_KEYS}
place = man["character_placements"][0]
ok, anim_binding = sequence._character_tracks(seq, None, 1, 24, place, actor, out["Rig"], False, log)
assert ok and anim_binding is not None
anim_track = next(t for t in tracks if t.cls == "SkelAnimTrack")
sec = anim_track.sections[0]
assert sec.p["params"].p["animation"] is rig["anims"]["A_Rig_Scene"] and sec.range == (1, 25), sec.range
assert any(t.cls == "TransformTrack" for t in tracks) and keyed == [24] * 6, keyed
print("sequence: animation section frames 1-25 with A_Rig_Scene, transform track keyed on 24 frames")

# Control Rig: FK controls per bone wired Get -> Set, and the bake call on the sequence
from blender_bridge import controlrig  # noqa: E402
bones = [types.SimpleNamespace(name=n) for n in man["characters"]["Rig"]["bones"]]
parents = {"root": None, "spine": "root", "chest": "spine", "head": "chest", "upper_arm": "chest",
           "forearm": "upper_arm", "hand": "forearm"}
added, offsets, nodes, links, defaults = [], [], [], [], {}


class Hier:
    def get_bones(self): return bones
    def get_first_parent(self, b):
        p = parents[str(b.name)]
        return types.SimpleNamespace(name=p or "")
    def make_control_value_from_euler_transform(self, t): return "value"
    def set_control_offset_transform(self, ctrl, t, *a): offsets.append(ctrl)
    def get_global_transform(self, b, initial): return ("global", str(b.name))
    def get_local_transform(self, b, initial): return ("local", str(b.name))


class HC:
    def add_control(self, name, parent, settings, value, offset_transform=None, shape_transform=None,
                    setup_undo=True, print_python_command=False):
        offsets.append(offset_transform)
        added.append((name, getattr(parent, "cname", None))); return types.SimpleNamespace(cname=name)


class Node:
    def __init__(self, n): self.n = n
    def get_name(self): return self.n
    def get_node_title(self): return self.n


class Ctl:
    def get_graph(self): return types.SimpleNamespace(get_nodes=lambda: [Node("RigUnit_BeginExecution")])
    def add_unit_node_from_struct_path(self, path, method, pos, name):
        nodes.append((path.split("_")[-1], name)); return Node(name)
    def set_pin_default_value(self, pin, value, *a): defaults[pin] = value
    def add_link(self, a, b): links.append((a, b))


class BP:
    def get_path_name(self): return "/Game/X/Characters/Rig/CR_Rig.CR_Rig"
    def get_name(self): return "CR_Rig"
    def get_hierarchy(self): return Hier()
    def get_hierarchy_controller(self): return HC()
    def get_controller_by_name(self, n): return Ctl()
    def recompile_vm(self): pass


u.ControlRigBlueprintFactory = types.SimpleNamespace(create_control_rig_from_skeletal_mesh_or_skeleton=lambda m: BP())
u.RigElementKey = lambda: types.SimpleNamespace(cname=None)
u.EditorAssetLibrary.save_loaded_asset = lambda *a: True
controlrig.load = lambda p: None
clog = Log()
bp = controlrig.build_rig(rig["mesh"], "/Game/X/Characters/Rig", "CR_Rig", clog)
assert not clog.warnings, clog.warnings
assert [a[0] for a in added] == [f"{b.name}_ctrl" for b in bones]
assert dict(added)["forearm_ctrl"] == "upper_arm_ctrl" and dict(added)["root_ctrl"] is None, added
assert len(offsets) == len(bones) and len(nodes) == 2 * len(bones)
assert offsets[0] == ("global", "root") and offsets[1] == ("local", "spine"), offsets[:2]
assert defaults["Set_hand.Item"] == '(Type=Bone,Name="hand")' and defaults["Get_hand.Item"] == '(Type=Control,Name="hand_ctrl")'
assert links[1] == ("RigUnit_BeginExecution.ExecuteContext", "Set_root.ExecuteContext"), links[:3]
print(f"Control Rig: {len(added)} FK controls in the bone hierarchy, {len(nodes)} graph nodes, execution chained")

baked = []
u.UnrealEditorSubsystem = "UES"
u.get_editor_subsystem = lambda c: types.SimpleNamespace(get_editor_world=lambda: "world")
u.LevelSequenceEditorBlueprintLibrary = types.SimpleNamespace(open_level_sequence=lambda s: baked.append("open"))
u.FKControlRig = types.SimpleNamespace(static_class=lambda: "FKControlRig")
u.ControlRigSequencerLibrary = types.SimpleNamespace(
    bake_to_control_rig=lambda w, s, c, o, r, t, b: baked.append((w, c, b)) or True)
blog = Log()
assert controlrig.bake_sequence("seq", [("Rig", anim_binding)], blog) == 1
assert baked == ["open", ("world", "FKControlRig", anim_binding)], baked
print("FK bake:", blog.notes[-1])
print("OK characters (Unreal side)")
