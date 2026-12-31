"""Scattered copies from Blender (Geometry Nodes, particles) as instanced actors or foliage.

Instanced actor: one Blueprint per scatter with one instanced component per mesh.
Foliage: one Foliage Type per scattered mesh, with every copy added to the level's foliage."""
import array
import os
import sys

import unreal

from .util import asset_tools, get_prop, load, set_prop

TAG = "BlenderBridgeScatter"        # on our Foliage Types: "<fingerprint>:<copies added>"
TAG_OF = "BlenderBridgeScatterOf"   # ... and which scatter they belong to
FOLIAGE_DIR = "/Foliage"


def label_of(sc):
    return sc.get("label") or sc["name"]


def foliage_path(root, part):
    return f"{root}{FOLIAGE_DIR}/{part['foliage']}"


# ---------------------------------------------------------------- data
def read(base_dir, sc):
    """All numbers of a scatter: 10 per copy (location, quaternion, scale), relative to its origin."""
    data = array.array("d")
    with open(os.path.join(base_dir, *sc["file"].split("/")), "rb") as f:
        data.frombytes(f.read())
    if sys.byteorder == "big":
        data.byteswap()
    return data


def _part(data, part):
    """[Transform] of one part."""
    T, V, Q = unreal.Transform, unreal.Vector, unreal.Quat
    out = []
    for i in range(part["first"] * 10, (part["first"] + part["count"]) * 10, 10):
        x, y, z, qx, qy, qz, qw, sx, sy, sz = data[i:i + 10]
        out.append(T(V(x, y, z), Q(qx, qy, qz, qw).rotator(), V(sx, sy, sz)))
    return out


def _rotate(q, v):
    x, y, z, w = q
    tx, ty, tz = 2 * (y * v[2] - z * v[1]), 2 * (z * v[0] - x * v[2]), 2 * (x * v[1] - y * v[0])
    return (v[0] + w * tx + y * tz - z * ty, v[1] + w * ty + z * tx - x * tz, v[2] + w * tz + x * ty - y * tx)


def _times(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz)


def to_world(data, origin):
    """The same numbers in world space (foliage has no actor to be relative to)."""
    q, o = origin["rotation_quat"], origin["location"]
    out = array.array("d", data)
    for i in range(0, len(out), 10):
        p = _rotate(q, out[i:i + 3])
        out[i], out[i + 1], out[i + 2] = p[0] + o[0], p[1] + o[1], p[2] + o[2]
        out[i + 3:i + 7] = array.array("d", _times(q, out[i + 3:i + 7]))
    return out


# ---------------------------------------------------------------- instanced components
def _fill(comp, xforms):
    try:
        comp.add_instances(xforms, False, False)
    except Exception:
        for t in xforms:
            comp.add_instance(t, False)
    try:
        return comp.get_instance_count() == len(xforms)
    except Exception:
        return True


def add_components(builder, parent, sc, base_dir, man, mesh_assets, log):
    """One instanced component per mesh of the scatter, under `parent` (None = the Blueprint's root)."""
    data = read(base_dir, sc)
    ok = True
    for part in sc["parts"]:
        mesh = mesh_assets.get(part["mesh"])
        if mesh is None:
            log.warn(f"scatter '{label_of(sc)}': mesh '{part['mesh']}' is missing, {part['count']} copies left out")
            continue
        asset = man["meshes"].get(part["mesh"], {}).get("asset_name", "Mesh")
        _, comp = builder.add(unreal.InstancedStaticMeshComponent, parent,
                              "ISM_" + (asset[3:] if asset.startswith("SM_") else asset)
                              + ("_Mirrored" if part["mirrored"] else ""))
        comp.set_static_mesh(mesh)
        if part["mirrored"]:        # Unreal decides "mirrored or not" once per component
            set_prop(comp, "relative_scale3d", unreal.Vector(-1.0, 1.0, 1.0))
        if not _fill(comp, _part(data, part)):
            ok = False
            log.warn(f"scatter '{label_of(sc)}': Unreal did not take all {part['count']} copies of {asset}")
    return ok


def _place_actor(eas, sc, classes, man, base_dir, root, mesh_assets, finish, folder_of, log):
    from . import blueprints
    name = sc["blueprint"]
    if name not in classes:
        bp, path = blueprints._get_blueprint(root + "/Blueprints", name)
        b = blueprints._Builder(bp, log)
        add_components(b, None, sc, base_dir, man, mesh_assets, log)
        blueprints.finish_blueprint(bp, log)
        classes[name] = unreal.EditorAssetLibrary.load_blueprint_class(path)
    loc, rot, scale = blueprints._xf(sc["unreal"])
    actor = eas.spawn_actor_from_class(classes[name], loc, rot)
    if actor is None:
        raise RuntimeError("the actor could not be placed")
    actor.set_actor_scale3d(scale)
    finish(actor, label_of(sc), folder_of(sc))
    return actor


# ---------------------------------------------------------------- foliage
def _world():
    return unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()


def count_foliage(mesh):
    """Copies of a mesh in the open level's foliage, or None if that can't be read."""
    try:
        n = 0
        for a in unreal.GameplayStatics.get_all_actors_of_class(_world(), unreal.InstancedFoliageActor):
            for c in a.get_components_by_class(unreal.InstancedStaticMeshComponent):
                if get_prop(c, "static_mesh") == mesh:
                    n += c.get_instance_count()
        return n
    except Exception:
        return None


def _copies_now(root, ft):
    """Copies of one of our Foliage Types in the open level (None = can't tell)."""
    try:
        n = sum(len(a.get_instance_transforms(ft)) for a in
                unreal.GameplayStatics.get_all_actors_of_class(_world(), unreal.InstancedFoliageActor))
        if n:
            return n
    except Exception:
        pass
    # Some versions don't list copies added by script: count by mesh, minus our other types using it.
    now = count_foliage(get_prop(ft, "mesh"))
    if now is None:
        return None
    return now - sum(recorded(o)[1] or 0 for o in _our_types(root).values()
                     if o != ft and get_prop(o, "mesh") == get_prop(ft, "mesh"))


def recorded(ftype):
    """(fingerprint, copies added) of one of our Foliage Types, or (None, None)."""
    try:
        sha, _, n = str(unreal.EditorAssetLibrary.get_metadata_tag(ftype, TAG)).partition(":")
        return (sha, int(n)) if n else (None, None)
    except Exception:
        return None, None


def _our_types(root):
    folder = root + FOLIAGE_DIR
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        return {}
    out = {}
    for p in unreal.EditorAssetLibrary.list_assets(folder, recursive=False):
        path = str(p).split(".")[0]
        ft = load(path)
        if ft is not None and recorded(ft)[0]:       # only types we made; yours are never touched
            out[path] = ft
    return out


def _foliage_type(root, part, mesh):
    path = foliage_path(root, part)
    ft = load(path)
    if ft is None:
        for factory in (None, "FoliageType_InstancedStaticMeshFactory", "FoliageTypeFactory"):
            cls = getattr(unreal, factory, None) if factory else None
            if factory and cls is None:
                continue
            try:
                ft = asset_tools().create_asset(part["foliage"], root + FOLIAGE_DIR,
                                                unreal.FoliageType_InstancedStaticMesh, cls() if cls else None)
            except Exception:
                ft = None
            if ft is not None:
                break
    if ft is None:
        raise RuntimeError(f"could not create the Foliage Type {part['foliage']}")
    if get_prop(ft, "mesh") != mesh:
        ft.set_editor_property("mesh", mesh)
    return ft


def _place_foliage(sc, man, base_dir, root, mesh_assets, log):
    world = _world()
    data = to_world(read(base_dir, sc), sc["unreal"])
    made = []
    try:
        for part in sc["parts"]:
            mesh = mesh_assets.get(part["mesh"])
            if mesh is None:
                log.warn(f"scatter '{label_of(sc)}': mesh '{part['mesh']}' is missing, {part['count']} copies left out")
                continue
            ft = _foliage_type(root, part, mesh)
            made.append(ft)
            before = count_foliage(mesh)
            unreal.InstancedFoliageActor.add_instances(world, ft, _part(data, part))
            after = count_foliage(mesh)
            if before is not None and after is not None and after - before != part["count"]:
                raise RuntimeError(f"{after - before} of {part['count']} copies arrived")
            unreal.EditorAssetLibrary.set_metadata_tag(ft, TAG, f"{sc['sha1']}:{part['count']}")
            unreal.EditorAssetLibrary.set_metadata_tag(ft, TAG_OF, label_of(sc))
    except Exception:
        for ft in made:                 # leave nothing half done
            try:
                unreal.InstancedFoliageActor.remove_all_instances(world, ft)
            except Exception:
                pass
        raise


def _clear_foliage(man, root, options, log):
    """Take out the foliage we added last time, except what Advanced Import keeps."""
    keep, deleted = set(), set((options or {}).get("delete", []))
    if options is not None:
        so = options.get("scatters", {})
        for sc in man.get("scatters", []):
            if label_of(sc) in so.get("skip", ()) or so.get("choice", {}).get(label_of(sc)) == "unreal":
                keep |= {foliage_path(root, p) for p in sc["parts"] if p.get("foliage")}
    labels = {label_of(sc) for sc in man.get("scatters", [])}
    kept_labels = {label_of(sc) for sc in man.get("scatters", [])
                   if any(p.get("foliage") and foliage_path(root, p) in keep for p in sc["parts"])}
    for path, ft in _our_types(root).items():
        owner = str(unreal.EditorAssetLibrary.get_metadata_tag(ft, TAG_OF))
        if path in keep or owner in kept_labels:
            continue
        # A scatter that left Blender keeps its foliage in Advanced Import until you tick it. One that
        # is still there is replaced as a whole, also when it now uses other meshes or became an actor.
        if options is not None and owner not in labels and path not in deleted:
            continue
        try:
            unreal.InstancedFoliageActor.remove_all_instances(_world(), ft)
        except Exception as exc:
            log.warn(f"could not clear the old foliage of {path.split('/')[-1]}: {exc}")


# ---------------------------------------------------------------- all scatters of a scene
def place(eas, man, base_dir, root, mesh_assets, finish, folder_of, log, options=None):
    """Returns (actors placed, {scatter index: actor}). Scatters inside a Blueprint are built with it."""
    scatters = man.get("scatters") or []
    _clear_foliage(man, root, options, log)
    so = (options or {}).get("scatters", {})
    blueprint_mode = (man.get("hierarchy") or {}).get("mode") == "BLUEPRINT"
    classes, placed, lines, copies = {}, {}, [], 0
    for i, sc in enumerate(scatters):
        label = label_of(sc)
        if blueprint_mode and sc.get("unit") is not None:
            copies += sc["count"]
            continue
        if label in so.get("skip", ()):
            continue
        if sc["as"] == "FOLIAGE":
            if so.get("choice", {}).get(label) == "unreal":
                lines.append(f"{label}: your foliage kept")
                continue
            try:
                _place_foliage(sc, man, base_dir, root, mesh_assets, log)
                copies += sc["count"]
                continue
            except Exception as exc:
                log.warn(f"scatter '{label}': adding foliage failed ({exc}); placed as an instanced actor instead")
        try:
            placed[i] = _place_actor(eas, sc, classes, man, base_dir, root, mesh_assets, finish, folder_of, log)
            copies += sc["count"]
        except Exception as exc:
            log.warn(f"scatter '{label}' failed: {exc}")
    if scatters:
        foliage = sum(1 for s in scatters if s["as"] == "FOLIAGE")
        log.notes.append(f"{len(scatters)} scatter(s) with {copies:,} copies"
                         + (f" ({foliage} as foliage)" if foliage else "") + "".join("; " + x for x in lines))
    return len(placed), placed


def foliage_state(root, sc, map_open):
    """For Advanced Import: 'new', 'same', 'blender', 'unreal' or 'both' for a foliage scatter."""
    fts = [load(foliage_path(root, p)) for p in sc["parts"]]
    if any(ft is None for ft in fts):
        return "new"
    changed = edited = False
    for ft, part in zip(fts, sc["parts"]):
        sha, n = recorded(ft)
        if sha is None:
            return "new"
        changed |= sha != sc["sha1"]
        if map_open:
            now = _copies_now(root, ft)
            edited |= now is not None and now != n
    return "both" if changed and edited else "blender" if changed else "unreal" if edited else "same"
