"""A small character scene for the skeletal tests, saved to /tmp/char/char.blend.

- "Rig": root > spine > chest > (head, upper_arm > forearm > hand), plus a non-deform control bone
  "hand_ik" with an IK constraint on forearm (so the arm is moved by a constraint, not keys).
  The rig object sits at (2, 1, 0), turned 30 degrees, and slides along X in the scene.
- "Body" (2 material slots) and "Hat" are skinned to it; "Sword" is parented to the hand bone.
- "Sockets": an armature nothing is skinned to, with "Lamp" parented to it (stays a static mesh).
- Actions "Walk" (used in the scene) and "Wave" (only in the library)."""
import math
import os

import bpy
from mathutils import Vector

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.frame_start, scene.frame_end = 1, 24
scene.render.fps = 24

arm_data = bpy.data.armatures.new("RigData")
rig = bpy.data.objects.new("Rig", arm_data)
scene.collection.objects.link(rig)
bpy.context.view_layer.objects.active = rig
bpy.ops.object.mode_set(mode='EDIT')
eb = arm_data.edit_bones


def bone(name, head, tail, parent=None, deform=True, connect=False):
    b = eb.new(name)
    b.head, b.tail = Vector(head), Vector(tail)
    b.parent = eb[parent] if parent else None
    b.use_connect = connect
    b.use_deform = deform
    return b


bone("root", (0, 0, 0), (0, 0.3, 0))
bone("spine", (0, 0, 0.2), (0, 0, 0.8), "root")
bone("chest", (0, 0, 0.8), (0, 0, 1.3), "spine", connect=True)
bone("head", (0, 0, 1.3), (0, 0, 1.7), "chest", connect=True)
bone("upper_arm", (0.2, 0, 1.2), (0.6, 0, 1.2), "chest")
bone("forearm", (0.6, 0, 1.2), (1.0, 0, 1.25), "upper_arm", connect=True)
bone("hand", (1.0, 0, 1.25), (1.2, 0, 1.25), "forearm", connect=True)
bone("hand_ik", (1.0, -0.3, 1.0), (1.2, -0.3, 1.0), "root", deform=False)
bpy.ops.object.mode_set(mode='OBJECT')
ik = rig.pose.bones["forearm"].constraints.new('IK')
ik.target, ik.subtarget, ik.chain_count = rig, "hand_ik", 2
rig.location = (2.0, 1.0, 0.0)
rig.rotation_euler = (0.0, 0.0, math.radians(30))


def material(name, color):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    m.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*color, 1.0)
    return m


def skinned(name, verts_fn, groups, mats):
    bpy.ops.mesh.primitive_cylinder_add(vertices=12, radius=0.15, depth=1.6, location=(0, 0, 0.8))
    obj = bpy.context.active_object
    obj.name = name
    for v in obj.data.vertices:
        v.co = verts_fn(v.co)
    for m in mats:
        obj.data.materials.append(m)
    for i, p in enumerate(obj.data.polygons):
        p.material_index = i % len(mats)
    vgs = {g: obj.vertex_groups.new(name=g) for g in groups}
    for v in obj.data.vertices:
        z = v.co.z
        if len(groups) == 1:
            vgs[groups[0]].add([v.index], 1.0, 'REPLACE')
        else:
            t = max(0.0, min(1.0, (z - 0.2) / 1.2))
            vgs["spine"].add([v.index], 1.0 - t, 'REPLACE')
            vgs["chest"].add([v.index], t, 'REPLACE')
    obj.matrix_world = rig.matrix_world.copy() @ obj.matrix_world
    mod = obj.modifiers.new("Armature", 'ARMATURE')
    mod.object = rig
    obj.parent = rig
    obj.matrix_parent_inverse = rig.matrix_world.inverted()
    return obj


skin = material("Skin", (0.8, 0.6, 0.5))
cloth = material("Cloth", (0.1, 0.2, 0.7))
skinned("Body", lambda c: c, ["spine", "chest"], [skin, cloth])
skinned("Hat", lambda c: Vector((c.x * 0.8, c.y * 0.8, 1.5 + (c.z - 0.8) * 0.12)), ["head"], [cloth])

bpy.ops.mesh.primitive_cube_add(size=0.1)
sword = bpy.context.active_object
sword.name = "Sword"
sword.parent, sword.parent_type, sword.parent_bone = rig, 'BONE', "hand"

sock = bpy.data.objects.new("Sockets", bpy.data.armatures.new("SocketsData"))
scene.collection.objects.link(sock)
bpy.context.view_layer.objects.active = sock
bpy.ops.object.mode_set(mode='EDIT')
b = sock.data.edit_bones.new("socket")
b.head, b.tail = (0, 0, 0), (0, 0.2, 0)
bpy.ops.object.mode_set(mode='OBJECT')
sock.location = (-3, 0, 0)
bpy.ops.mesh.primitive_cube_add(size=0.3, location=(-3, 0, 0.5))
lamp = bpy.context.active_object
lamp.name = "Lamp"
lamp.parent = sock
lamp.matrix_parent_inverse = sock.matrix_world.inverted()

# "Bottle": a game-rip style prop rig that never moves. Its mesh is weighted to the single bone,
# and a cap is parented to that bone without weights.
bdata = bpy.data.armatures.new("BottleData")
brig = bpy.data.objects.new("Bottle Armature", bdata)
scene.collection.objects.link(brig)
bpy.context.view_layer.objects.active = brig
bpy.ops.object.mode_set(mode='EDIT')
bb = bdata.edit_bones.new("bottle")
bb.head, bb.tail = (0, 0, 0), (0, 0, 0.3)
bpy.ops.object.mode_set(mode='OBJECT')
brig.location = (-5, 2, 0)
bpy.ops.mesh.primitive_cylinder_add(vertices=8, radius=0.05, depth=0.3, location=(-5, 2, 0.15))
bottle = bpy.context.active_object
bottle.name = "Bottle"
bottle.vertex_groups.new(name="bottle").add(list(range(len(bottle.data.vertices))), 1.0, 'REPLACE')
bottle.modifiers.new("Armature", 'ARMATURE').object = brig
bottle.parent = brig
bottle.matrix_parent_inverse = brig.matrix_world.inverted()
bpy.ops.mesh.primitive_cube_add(size=0.04)
cap = bpy.context.active_object
cap.name = "BottleCap"
cap.parent, cap.parent_type, cap.parent_bone = brig, 'BONE', "bottle"

# Actions: Walk (scene), Wave (library only)
def key_action(name, keys):
    act = bpy.data.actions.new(name)
    ad = rig.animation_data or rig.animation_data_create()
    ad.action = act
    for frame, poses in keys:
        for bname, (prop, value) in poses.items():
            pb = rig.pose.bones[bname]
            pb.rotation_mode = 'XYZ' if prop == "rotation_euler" else pb.rotation_mode
            setattr(pb, prop, value)
            pb.keyframe_insert(prop, frame=frame)
    return act


wave = key_action("Wave", [(1, {"head": ("rotation_euler", (0, 0, 0))}),
                           (12, {"head": ("rotation_euler", (0, 0, math.radians(40)))}),
                           (20, {"head": ("rotation_euler", (0, 0, 0))})])
walk = key_action("Walk", [(1, {"spine": ("rotation_euler", (math.radians(10), 0, 0)),
                                "hand_ik": ("location", (0, 0, 0))}),
                           (12, {"spine": ("rotation_euler", (math.radians(-10), 0, 0)),
                                 "hand_ik": ("location", (0, 0.3, 0.4))}),
                           (24, {"spine": ("rotation_euler", (math.radians(10), 0, 0)),
                                 "hand_ik": ("location", (0, 0, 0))})])
wave.use_fake_user = True
rig.keyframe_insert("location", frame=1)
rig.location.x = 4.0
rig.keyframe_insert("location", frame=24)
scene.frame_set(1)

os.makedirs("/tmp/char", exist_ok=True)
bpy.ops.wm.save_as_mainfile(filepath="/tmp/char/char.blend")
print("saved /tmp/char/char.blend")
