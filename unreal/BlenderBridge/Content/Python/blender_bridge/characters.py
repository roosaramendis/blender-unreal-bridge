"""Characters from Blender: Skeletal Mesh + Skeleton + Animation Sequences, then placed in the
map (and animated by the Level Sequence, see sequence.py).

Each character comes as one skeletal FBX (rest pose, at the origin, centimetres) and one
animation-only FBX per animation, all on the same skeleton."""
import os

import unreal

from .util import asset_tools, get_prop, load, set_prop


def _pipeline(log, skeleton=None, animations=False, custom_normals=True):
    """Interchange settings: skeletal mesh only (no materials or textures: ours are assigned by
    slot name afterwards), or animations only onto an existing skeleton."""
    try:
        pipe = unreal.InterchangeGenericAssetsPipeline()
        set_prop(pipe, "use_source_name_for_asset", True)
        mat = get_prop(pipe, "material_pipeline")
        if mat is not None:
            set_prop(mat, "import_materials", False)
            search = getattr(unreal, "InterchangeMaterialSearchLocation", None)
            for name in ("ALL_ASSETS", "UNDER_ROOT", "UNDER_PARENT"):
                if search is not None and hasattr(search, name):
                    set_prop(mat, "search_location", getattr(search, name))
                    break
            tex = get_prop(mat, "texture_pipeline")
            if tex is not None:
                set_prop(tex, "import_textures", False)
        mesh = get_prop(pipe, "mesh_pipeline")
        if mesh is not None:
            set_prop(mesh, "import_static_meshes", False)
            set_prop(mesh, "import_skeletal_meshes", not animations)
            set_prop(mesh, "combine_skeletal_meshes", True)
            set_prop(mesh, "import_morph_targets", True)
            set_prop(mesh, "create_physics_asset", not animations)
        common = get_prop(pipe, "common_meshes_properties")
        force = getattr(getattr(unreal, "InterchangeForceMeshType", None), "IFMT_SKELETAL_MESH", None)
        if common is not None:
            if force is not None:
                set_prop(common, "force_all_mesh_as_type", force)
            set_prop(common, "recompute_normals", not custom_normals)
            set_prop(common, "recompute_tangents", True)
            set_prop(common, "use_mikk_t_space", True)
        sk = get_prop(pipe, "common_skeletal_meshes_and_animations_properties")
        if sk is not None:
            set_prop(sk, "import_only_animations", animations)
            set_prop(sk, "use_t0_as_ref_pose", False)
            if skeleton is not None:
                set_prop(sk, "skeleton", skeleton)
        anim = get_prop(pipe, "animation_pipeline")
        if anim is not None:
            set_prop(anim, "import_animations", animations)
            set_prop(anim, "import_bone_tracks", True)
        override = unreal.InterchangePipelineStackOverride()
        override.add_pipeline(pipe)
        return override, pipe
    except Exception as exc:
        log.warn(f"Interchange pipeline override unavailable ({exc}); using the engine's default FBX import")
        return None, None


def _imported(task_obj, cls):
    out = []
    for p in list(get_prop(task_obj, "imported_object_paths") or []):
        obj = unreal.EditorAssetLibrary.load_asset(str(p).split(".")[0])
        if isinstance(obj, cls):
            out.append(obj)
    return out


def _task(src, dest, name, options):
    t = unreal.AssetImportTask()
    t.filename, t.destination_path, t.destination_name = src, dest, name
    t.automated, t.replace_existing, t.save = True, True, False
    if options is not None:
        t.options = options
    return t


def _rename(asset, dest, name, log):
    """Interchange names some assets after the file contents; give them our name if it's free."""
    want = f"{dest}/{name}"
    have = asset.get_path_name().split(".")[0]
    if have == want or unreal.EditorAssetLibrary.does_asset_exist(want):
        return asset
    if unreal.EditorAssetLibrary.rename_asset(have, want):
        return load(want) or asset
    log.info(f"could not rename {have} to {want}")
    return asset


def assign_materials(mesh, info, mat_assets, log, norm):
    """Skeletal mesh slots are matched to our Material Instances by slot name."""
    mats = list(get_prop(mesh, "materials") or [])
    wanted = {norm(n): k for n, k in zip(info.get("slot_names", []), info.get("material_slots", []))}
    changed, missing = False, []
    for sm in mats:
        name = ""
        for attr in ("material_slot_name", "imported_material_slot_name"):
            name = str(get_prop(sm, attr) or "")
            if norm(name) in wanted:
                break
        key = wanted.get(norm(name))
        mi = mat_assets.get(key) if key else None
        if mi is None:
            missing.append(name or "?")
            continue
        if get_prop(sm, "material_interface") != mi:
            set_prop(sm, "material_interface", mi)
            changed = True
    if changed:
        set_prop(mesh, "materials", mats)
    if missing:
        log.warn(f"character '{info['asset_name']}': no material for slot(s) {', '.join(missing)}")


def import_characters(man, base_dir, dest, mat_assets, log, task, unchanged, stamp, norm):
    """-> {character name: {"mesh": SkeletalMesh, "skeleton": Skeleton, "anims": {name: AnimSequence}}}"""
    chars = man.get("characters") or {}
    out = {}
    if not chars:
        return out
    custom_normals = bool(man.get("custom_normals", True))
    keep = []
    imported_meshes = imported_anims = 0
    for cname, info in sorted(chars.items()):
        task.enter_progress_frame(1, f"Character {cname}")
        folder = f"{dest}/{info['asset_name'][3:]}"
        mesh = load(f"{folder}/{info['asset_name']}")
        if not (isinstance(mesh, unreal.SkeletalMesh) and unchanged(mesh, info.get("sha1"))):
            src = os.path.join(base_dir, info["file"])
            if not os.path.isfile(src):
                log.warn(f"character file missing: {info['file']}")
                continue
            options, pipe = _pipeline(log, custom_normals=custom_normals)
            keep.append(pipe)
            t = _task(src, folder, info["asset_name"], options)
            asset_tools().import_asset_tasks([t])
            found = _imported(t, unreal.SkeletalMesh) or ([load(f"{folder}/{info['asset_name']}")]
                                                          if isinstance(load(f"{folder}/{info['asset_name']}"),
                                                                        unreal.SkeletalMesh) else [])
            if not found:
                log.warn(f"character '{cname}' did not import as a skeletal mesh")
                continue
            mesh = _rename(found[0], folder, info["asset_name"], log)
            stamp(mesh, info.get("sha1"))
            imported_meshes += 1
        skeleton = get_prop(mesh, "skeleton")
        assign_materials(mesh, info, mat_assets, log, norm)
        anims = {}
        for a in info.get("animations", []):
            path = f"{folder}/Animations/{a['asset_name']}"
            seq = load(path)
            if isinstance(seq, unreal.AnimSequence) and unchanged(seq, a.get("sha1")):
                anims[a["asset_name"]] = seq
                continue
            src = os.path.join(base_dir, a["file"])
            if not os.path.isfile(src):
                log.warn(f"animation file missing: {a['file']}")
                continue
            options, pipe = _pipeline(log, skeleton=skeleton, animations=True, custom_normals=custom_normals)
            keep.append(pipe)
            t = _task(src, f"{folder}/Animations", a["asset_name"], options)
            asset_tools().import_asset_tasks([t])
            found = _imported(t, unreal.AnimSequence)
            if not found and isinstance(load(path), unreal.AnimSequence):
                found = [load(path)]
            if not found:
                log.warn(f"animation '{a['asset_name']}' of '{cname}' did not import")
                continue
            seq = _rename(found[0], f"{folder}/Animations", a["asset_name"], log)
            stamp(seq, a.get("sha1"))
            anims[a["asset_name"]] = seq
            imported_anims += 1
            # skeletal mesh / skeleton copies Interchange may make next to an animation are not ours
            for stray in _imported(t, unreal.SkeletalMesh) + _imported(t, unreal.PhysicsAsset):
                if stray != mesh:
                    unreal.EditorAssetLibrary.delete_loaded_asset(stray)
        out[cname] = {"mesh": mesh, "skeleton": skeleton, "anims": anims, "info": info}
    total_anims = sum(len(c["anims"]) for c in out.values())
    log.notes.append(f"{len(out)} character(s) with {total_anims} animation(s) "
                     f"({imported_meshes} skeletal mesh(es) and {imported_anims} animation(s) imported, the rest unchanged)")
    log.info(log.notes[-1])
    return out


def _transform(tr):
    q = tr["rotation_quat"]
    return (unreal.Vector(*tr["location"]), unreal.Quat(q[0], q[1], q[2], q[3]).rotator(),
            unreal.Vector(*tr["scale"]))


def place(man, eas, assets, finish, folder_of, log):
    """Skeletal Mesh Actors where the armatures are. Returns {character name: actor}."""
    placed = {}
    for p in man.get("character_placements", []):
        a = assets.get(p["character"])
        if a is None:
            continue
        loc, rot, scale = _transform(p["unreal"])
        actor = eas.spawn_actor_from_object(a["mesh"], loc, rot)
        if actor is None:
            log.warn(f"could not place character '{p['name']}'")
            continue
        actor.set_actor_scale3d(scale)
        anim = a["anims"].get(p.get("animation")) if p.get("animation") else None
        if anim is not None:
            comp = get_prop(actor, "skeletal_mesh_component")
            try:
                comp.set_animation_mode(unreal.AnimationMode.ANIMATION_SINGLE_NODE)
                comp.set_animation(anim)
            except Exception as exc:
                log.info(f"character '{p['name']}': could not set its animation on the actor ({exc})")
        finish(actor, p.get("label") or p["name"], folder_of(p))
        placed[p["character"]] = actor
    return placed


def attach_props(man, placed_objects, placed_chars, log):
    """Objects parented to a character in Blender (a sword on the hand bone, ...) follow it in
    Unreal: attached to the Skeletal Mesh Actor at that bone, with Blender's offset."""
    n = 0
    for i, obj in enumerate(man.get("objects", [])):
        att = obj.get("attach")
        actor = placed_objects.get(i)
        parent = placed_chars.get((att or {}).get("character"))
        if not att or actor is None or parent is None:
            continue
        rule = unreal.AttachmentRule.SNAP_TO_TARGET
        socket = att.get("bone") or "None"
        try:
            root = actor.get_editor_property("root_component")
            root.set_mobility(unreal.ComponentMobility.MOVABLE)       # it moves with the animation
            actor.attach_to_actor(parent, socket, rule, rule, rule, False)
            loc, rot, scale = _transform(att["relative"])
            actor.set_actor_relative_location(loc, False, False)
            actor.set_actor_relative_rotation(rot, False, False)
            actor.set_actor_relative_scale3d(scale)
            n += 1
        except Exception as exc:
            log.warn(f"could not attach '{obj['name']}' to character '{att['character']}': {exc}")
    if n:
        log.info(f"{n} object(s) attached to characters")
    return n
