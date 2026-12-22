"""Characters: meshes skinned to an armature become one Unreal Skeletal Mesh, and the armature's
animation becomes Animation Sequences on its Skeleton.

Armatures with nothing skinned to them (used only as parents / sockets) are left to the normal
static-mesh path. Animation is baked frame by frame from what Blender really shows (constraints,
IK, drivers, NLA all included) onto a temporary copy of the armature, so the exported keys don't
depend on how the rig is built."""
import bpy
from mathutils import Matrix

ROOT_NAME = "Armature"      # Unreal drops an FBX armature node with this name instead of adding a root bone


def skin_armature(obj):
    """The armature `obj` is skinned to (Armature modifier + weighted vertex groups), or None."""
    if obj.type != 'MESH':
        return None
    for mod in obj.modifiers:
        if mod.type != 'ARMATURE' or not (mod.show_viewport or mod.show_render):
            continue
        arm = mod.object
        if arm is None or arm.type != 'ARMATURE' or not mod.use_vertex_groups:
            continue
        deform = {b.name for b in arm.data.bones if b.use_deform}
        groups = {vg.index for vg in obj.vertex_groups if vg.name in deform}
        if not groups:
            continue
        for v in obj.data.vertices:
            for g in v.groups:
                if g.group in groups and g.weight > 0.0:
                    return arm
    return None


def action_fcurves(action):
    """F-curves of an action, for both the layered (4.4+) and the old action layout."""
    out = []
    for layer in getattr(action, "layers", []) or []:
        for strip in layer.strips:
            for bag in getattr(strip, "channelbags", []) or []:
                out.extend(bag.fcurves)
    if not out and hasattr(action, "fcurves"):
        try:
            out = list(action.fcurves)
        except Exception:
            out = []
    return out


def actions_for(arm):
    """Actions that animate bones of this armature, sorted by name."""
    bones = {b.name for b in arm.data.bones}
    found = []
    for act in bpy.data.actions:
        for fc in action_fcurves(act):
            path = fc.data_path
            if path.startswith('pose.bones["'):
                name = path[len('pose.bones["'):].split('"]', 1)[0]
                if name in bones:
                    found.append(act)
                    break
    return sorted(found, key=lambda a: a.name)


def is_animated(arm):
    ad = arm.animation_data
    if ad is not None and (ad.action is not None or len(ad.nla_tracks) or len(ad.drivers)):
        return True
    return any(len(pb.constraints) for pb in arm.pose.bones)


def _assign_action(arm, action):
    """Make `arm` play `action` alone (no NLA). Returns a function that puts everything back."""
    ad = arm.animation_data or arm.animation_data_create()
    saved = {"action": ad.action, "use_nla": getattr(ad, "use_nla", True),
             "slot": getattr(ad, "action_slot", None)}
    ad.action = action
    if hasattr(ad, "action_slot") and action is not None:
        suitable = list(getattr(ad, "action_suitable_slots", []) or [])
        if suitable and ad.action_slot not in suitable:
            ad.action_slot = suitable[0]
    if hasattr(ad, "use_nla"):
        ad.use_nla = False

    def restore():
        ad.action = saved["action"]
        if saved["slot"] is not None and hasattr(ad, "action_slot"):
            try:
                ad.action_slot = saved["slot"]
            except Exception:
                pass
        if hasattr(ad, "use_nla"):
            ad.use_nla = saved["use_nla"]
    return restore


def sample(context, scene, arm, frames):
    """Step through `frames` and record every bone's local (basis) transform, as Blender evaluates
    it, plus the armature object's world matrix. Generator yielding None per frame; returns
    {"bones": {name: [Matrix per frame]}, "world": [Matrix per frame]}."""
    names = [b.name for b in arm.data.bones]
    bones = {n: [] for n in names}
    world = []
    frame0, sub0 = scene.frame_current, scene.frame_subframe
    try:
        for f in frames:
            scene.frame_set(f)
            dg = context.evaluated_depsgraph_get()
            ev = arm.evaluated_get(dg)
            world.append(ev.matrix_world.copy())
            for pb in ev.pose.bones:
                try:
                    local = ev.convert_space(pose_bone=pb, matrix=pb.matrix, from_space='POSE', to_space='LOCAL')
                except Exception:
                    local = _local_from_pose(ev, pb)
                bones[pb.name].append(local.copy())
            yield None
    finally:
        scene.frame_set(frame0, subframe=sub0)
    return {"bones": bones, "world": world}


def _local_from_pose(ev, pb):
    b = pb.bone
    if b.parent is None:
        rest_rel, pose_rel = b.matrix_local, pb.matrix
    else:
        rest_rel = b.parent.matrix_local.inverted() @ b.matrix_local
        pose_rel = ev.pose.bones[b.parent.name].matrix.inverted() @ pb.matrix
    return rest_rel.inverted() @ pose_rel


def moves(world, tol=1e-5):
    first = world[0]
    return any(any(abs(a - b) > tol for ra, rb in zip(m, first) for a, b in zip(ra, rb)) for m in world[1:])


def poses_change(bones, tol=1e-5):
    for mats in bones.values():
        first = mats[0]
        for m in mats[1:]:
            if any(abs(a - b) > tol for ra, rb in zip(m, first) for a, b in zip(ra, rb)):
                return True
    return False


def temp_armature(arm, work, name=ROOT_NAME):
    """An object sharing the armature's bones, at the origin, in the work scene, in rest pose."""
    obj = bpy.data.objects.new(name, arm.data)
    work.collection.objects.link(obj)
    if obj.name != name:            # taken: try the armature's own name with a suffix
        obj.name = f"{arm.name}_Armature"
    work.view_layers[0].update()    # gives the new object its pose
    for pb in obj.pose.bones:
        pb.rotation_mode = 'QUATERNION'
        pb.matrix_basis = Matrix.Identity(4)
    return obj


def baked_action(tmp, bones, name):
    """An action on `tmp` with a key on every frame (frame 0, 1, 2, ...) for every bone."""
    act = bpy.data.actions.new(name)
    ad = tmp.animation_data or tmp.animation_data_create()
    ad.action = act
    if hasattr(ad, "action_slot") and getattr(ad, "action_slot", None) is None:
        suitable = list(getattr(ad, "action_suitable_slots", []) or [])
        if suitable:
            ad.action_slot = suitable[0]
    for bname, mats in bones.items():
        locs, quats, scales = [], [], []
        prev = None
        for m in mats:
            loc, q, sc = m.decompose()
            if prev is not None and prev.dot(q) < 0.0:
                q = -q                    # keep the shortest way between frames
            prev = q
            locs.append(loc)
            quats.append(q)
            scales.append(sc)
        group = bname
        for prop, values, n in (("location", locs, 3), ("rotation_quaternion", quats, 4), ("scale", scales, 3)):
            path = f'pose.bones["{bname}"].{prop}'
            for i in range(n):
                fc = _fcurve(act, tmp, path, i, group)
                fc.keyframe_points.add(len(values))
                co = []
                for f, v in enumerate(values):
                    co.extend((float(f), float(v[i])))
                fc.keyframe_points.foreach_set("co", co)
                for kp in fc.keyframe_points:
                    kp.interpolation = 'LINEAR'
                fc.update()
    return act


def _fcurve(act, owner, path, index, group):
    ensure = getattr(act, "fcurve_ensure_for_datablock", None)
    if ensure is not None:
        return ensure(owner, path, index=index, group_name=group)
    return act.fcurves.new(path, index=index, action_group=group)        # Blender before 4.4


def export_fbx(context, work, objects, active, filepath, animation=False, frame_end=0):
    """Skeletal FBX in centimetres (FBX_SCALE_ALL: geometry and bones scaled, no scale on nodes).
    animation: armature only, every frame of the work scene's range (0..frame_end)."""
    view_layer = work.view_layers[0]
    if animation:
        work.frame_start, work.frame_end = 0, max(1, frame_end)
    with context.temp_override(scene=work, view_layer=view_layer, selected_objects=objects,
                               active_object=active, object=active):
        view_layer.update()            # temporary objects may just have been removed
        for o in view_layer.objects:
            if o is not None:
                o.select_set(o in objects)
        view_layer.objects.active = active
        bpy.ops.export_scene.fbx(
            filepath=filepath, use_selection=True,
            object_types={'ARMATURE'} if animation else {'ARMATURE', 'MESH'},
            use_mesh_modifiers=True, mesh_smooth_type='FACE', use_tspace=False, use_triangles=True,
            colors_type='SRGB', add_leaf_bones=False, use_armature_deform_only=True,
            primary_bone_axis='Y', secondary_bone_axis='X', armature_nodetype='NULL',
            bake_anim=animation, bake_anim_use_all_bones=True, bake_anim_use_nla_strips=False,
            bake_anim_use_all_actions=False, bake_anim_force_startend_keying=True, bake_anim_step=1.0,
            bake_anim_simplify_factor=0.0, embed_textures=False,
            axis_forward='-Z', axis_up='Y', apply_scale_options='FBX_SCALE_ALL',
            global_scale=1.0, use_custom_props=False)


def rest_mesh(context, obj, arm):
    """The skinned mesh in rest pose with every other modifier applied, vertex groups kept."""
    data = arm.data
    saved = data.pose_position
    data.pose_position = 'REST'
    try:
        context.view_layer.update()
        dg = context.evaluated_depsgraph_get()
        ev = obj.evaluated_get(dg)
        mesh = bpy.data.meshes.new_from_object(ev, preserve_all_data_layers=True, depsgraph=dg)
    finally:
        data.pose_position = saved
        context.view_layer.update()
    return mesh
