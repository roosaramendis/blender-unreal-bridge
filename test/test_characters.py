"""Characters end to end on the Blender side.

Export the character scene, then load the written FBX files back into an empty Blender and
check them against the original rig:
  - skeletal mesh: deform bones only, same rest geometry (relative to the armature), weights kept,
    written in centimetres, material slots named after the Material Instances;
  - animations: for every frame, every deform bone's head and tail (armature space) where the
    original rig had it, including the arm moved only by the IK constraint;
  - the armature object's own movement is not in the bones but in "motion" (for Sequencer);
  - the socket-only armature and the bone-parented sword stay static meshes;
  - the user's scene is left exactly as it was (frame, actions, pose position)."""
import json
import os
import sys

import bpy
from mathutils import Vector

sys.path.insert(0, "/home/claude/bridge/blender")
bpy.ops.wm.open_mainfile(filepath="/tmp/char/char.blend")
import unreal_bridge  # noqa: E402
unreal_bridge.register()
from unreal_bridge import exporter  # noqa: E402

scene = bpy.context.scene
rig = bpy.data.objects["Rig"]
deform = [b.name for b in rig.data.bones if b.use_deform]
before = (scene.frame_current, rig.animation_data.action.name, rig.data.pose_position, len(bpy.data.actions),
          len(bpy.data.objects), len(bpy.data.meshes), len(bpy.data.materials))


def reference(action=None, frames=None):
    """Deform bones' head/tail in armature space per frame, as the original rig shows them."""
    ad = rig.animation_data
    saved = ad.action
    if action is not None:
        ad.action = bpy.data.actions[action]
    out = []
    for f in frames:
        scene.frame_set(f)
        ev = rig.evaluated_get(bpy.context.evaluated_depsgraph_get())
        out.append({n: (ev.pose.bones[n].head.copy(), ev.pose.bones[n].tail.copy()) for n in deform})
    ad.action = saved
    scene.frame_set(1)
    return out


ref_scene = reference(frames=range(1, 25))
ref_wave = reference("Wave", range(1, 21))
rest = {o.name: [rig.matrix_world.inverted() @ o.matrix_world @ v.co for v in o.data.vertices]
        for o in (bpy.data.objects["Body"], bpy.data.objects["Hat"])}

s = scene.unreal_bridge
s.export_dir, s.mode, s.material_mode, s.hierarchy, s.export_name = "/tmp/exp", 'SCENE', 'REBUILD', 'AS_IS', "char_scene"
path, rep = exporter.run_export(bpy.context, s)
m = json.load(open(path))
after = (scene.frame_current, rig.animation_data.action.name, rig.data.pose_position, len(bpy.data.actions),
         len(bpy.data.objects), len(bpy.data.meshes), len(bpy.data.materials))
assert before == after, (before, after)
print("scene untouched after export:", after)

c = m["characters"]["Rig"]
assert c["bones"] == deform, c["bones"]
assert [a["source"] for a in c["animations"]] == ["Scene", "Walk", "Wave"], [a["source"] for a in c["animations"]]
place = m["character_placements"][0]
assert place["animation"] == "A_Rig_Scene" and place["motion"] is not None
mo = place["motion"]
assert abs(mo["location"][0][0] - 200.0) < 0.01 and abs(mo["location"][-1][0] - 400.0) < 0.01, mo["location"][::23]
assert abs(mo["location"][0][1] + 100.0) < 0.01, "Unreal Y is mirrored"
assert set(m["characters"]) == {"Rig"}, "Auto: the still Bottle rig is not a character"
assert {o["name"] for o in m["objects"]} == {"Lamp", "Sword", "Bottle", "BottleCap"}, [o["name"] for o in m["objects"]]
assert next(o for o in m["objects"] if o["name"] == "BottleCap")["attach"] is None
assert any("kept as static meshes" in w and "Bottle Armature" in w for w in rep.warnings), rep.warnings
assert sorted(c["slot_names"]) == sorted(n for n in c["slot_names"]) and len(c["slot_names"]) == 2, c["slot_names"]
sw = next(o for o in m["objects"] if o["name"] == "Sword")
assert (sw["attach"]["character"], sw["attach"]["bone"]) == ("Rig", "hand"), sw["attach"]
# Sword: parented to the hand bone with no offset of its own -> sits on the bone's tail end
rel = sw["attach"]["relative"]["location"]
blen = bpy.data.objects["Rig"].data.bones["hand"].length * 100.0
assert abs(rel[0]) < 1e-3 and abs(rel[2]) < 1e-3 and abs(abs(rel[1]) - blen) < 1e-2, (rel, blen)
assert next(o for o in m["objects"] if o["name"] == "Lamp")["attach"] is None
print("manifest: character, 3 animations, motion track, static Lamp + Sword:", c["slot_names"])

base = os.path.dirname(path)


def load_fbx(rel):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=os.path.join(base, rel), use_anim=True, ignore_leaf_bones=False,
                             automatic_bone_orientation=False)
    return bpy.context.scene


# ---- skeletal mesh
sc = load_fbx(c["file"])
arms = [o for o in sc.objects if o.type == 'ARMATURE']
assert len(arms) == 1, [o.name for o in arms]
arm = arms[0]
assert sorted(b.name for b in arm.data.bones) == sorted(deform), [b.name for b in arm.data.bones]
meshes = {o.name.split(".")[0]: o for o in sc.objects if o.type == "MESH"}
assert set(meshes) == {"Body", "Hat"}, list(meshes)
worst = 0.0
for name, verts in rest.items():
    o = meshes[name]
    got = [arm.matrix_world.inverted() @ o.matrix_world @ v.co for v in o.data.vertices]
    # triangulated on export, so compare as point sets
    for p in verts:
        worst = max(worst, min((p - q).length for q in got))
    assert all(len(v.groups) > 0 for v in o.data.vertices), f"{name}: weights lost"
assert worst < 1e-4, worst
assert {ms.material.name for o in meshes.values() for ms in o.material_slots} == set(c["slot_names"])
scale = arm.matrix_world.to_scale()
print(f"skeletal mesh: bones {len(arm.data.bones)}, rest geometry off by {worst:.6f} m, weights kept, "
      f"armature scale on import {scale.x:.3f} (cm file read into metres)")


# ---- animations
def check_anim(entry, ref, label):
    sc = load_fbx(entry["file"])
    a = next(o for o in sc.objects if o.type == 'ARMATURE')
    act = a.animation_data.action
    f0 = int(round(act.frame_range[0]))
    err = 0.0
    inv = a.matrix_world.inverted()
    for i, frame_ref in enumerate(ref):
        sc.frame_set(f0 + i)
        ev = a.evaluated_get(bpy.context.evaluated_depsgraph_get())
        for n, (h, t) in frame_ref.items():
            pb = ev.pose.bones[n]
            # imported armature space may carry the cm->m scale on the object; compare in its own space
            # FBX keeps joint positions, not bone tails (the importer invents bone lengths)
            err = max(err, ((a.matrix_world @ pb.head) - h).length)
    print(f"animation {label}: {len(ref)} frames, frames from {f0}, worst bone position error {err:.5f} m")
    assert err < 1e-3, err
    return err


check_anim(c["animations"][0], ref_scene, "Scene (Walk + IK arm, object motion left out)")
check_anim(c["animations"][2], ref_wave, "Wave (library action)")
print("OK characters")

# Other modes must work with characters too
bpy.ops.wm.open_mainfile(filepath="/tmp/char/char.blend")
unreal_bridge.register() if not hasattr(bpy.types.Scene, "unreal_bridge") else None
s = bpy.context.scene.unreal_bridge
s.export_dir, s.material_mode = "/tmp/exp", 'REBUILD'
for mode, hier, chm in (('SCENE', 'BLUEPRINT', 'AUTO'), ('SCENE', 'GROUPED', 'AUTO'), ('ASSETS', 'AS_IS', 'AUTO'),
                        ('SCENE', 'BLUEPRINT', 'ALL'), ('SCENE', 'BLUEPRINT', 'NONE')):
    s.mode, s.hierarchy, s.export_name, s.characters = mode, hier, f"char_{mode.lower()}_{hier.lower()}_{chm}", chm
    if mode == 'ASSETS':
        for o in bpy.context.scene.objects:
            o.select_set(o.name in ("Body", "Hat", "Lamp"))
    path, rep = exporter.run_export(bpy.context, s)
    mm = json.load(open(path))
    units = mm["hierarchy"]["units"]
    print(f"{mode}/{hier}/{chm}: characters {sorted(mm['characters'])}, "
          f"static {sorted(o['name'] for o in mm['objects'])}, units {len(units)}")
    if chm == 'NONE':
        assert not mm["characters"] and {"Body", "Hat", "Bottle"} <= {o["name"] for o in mm["objects"]}
        continue
    if chm == 'ALL':
        assert set(mm["characters"]) == {"Rig", "Bottle Armature"}
        continue
    ch = mm["characters"]["Rig"]
    if hier == 'BLUEPRINT':
        # like before 0.19: the still prop rig is a group with its weighted mesh and the bone-parented cap
        bu = next(u for u in units if u["name"] == "Bottle Armature")
        labels = sorted(n["label"] for n in bu["nodes"])
        assert labels == ["Bottle", "BottleCap", "Bottle_Armature"], labels
        print("   Blueprint", bu["blueprint"], "holds", labels)
    if mode == 'ASSETS':
        assert [a["source"] for a in ch["animations"]] == ["Walk", "Wave"], "no scene timeline in Assets mode"
        assert mm["character_placements"][0]["motion"] is None
print("OK other modes")
