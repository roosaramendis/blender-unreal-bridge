"""Blueprint mode: each Blender parent + children becomes a Blueprint, placed once per copy.

Components are added with the SubobjectDataSubsystem (the same machinery as the Blueprint
editor's "Add Component" button). Identical houses share one Blueprint, so editing it updates
every copy in the level.
"""
import unreal

from .util import Log, asset_tools, exists, load, set_prop

LIGHT_COMPONENTS = {"SUN": "DirectionalLightComponent", "POINT": "PointLightComponent",
                    "SPOT": "SpotLightComponent", "AREA": "RectLightComponent"}


def _xf(t):
    q = t["rotation_quat"]
    return (unreal.Vector(*t["location"]), unreal.Quat(q[0], q[1], q[2], q[3]).rotator(),
            unreal.Vector(*t["scale"]))


def _set_relative(comp, t, log):
    loc, rot, scale = _xf(t)
    ok = (set_prop(comp, "relative_location", loc) and set_prop(comp, "relative_rotation", rot)
          and set_prop(comp, "relative_scale3d", scale))
    if not ok:
        try:
            comp.set_relative_transform(unreal.Transform(loc, rot, scale), False, False)
        except Exception as exc:
            log.warn(f"could not set the transform of component '{comp.get_name()}': {exc}")


class _Builder:
    def __init__(self, bp, log):
        self.bp, self.log = bp, log
        self.sds = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        self.lib = unreal.SubobjectDataBlueprintFunctionLibrary
        self.names = set()
        handles = self.sds.k2_gather_subobject_data_for_blueprint(bp)
        if not handles:
            raise RuntimeError("the Blueprint has no root to add components to")
        self.root = handles[0]
        self._clear(handles)

    def _obj(self, handle):
        return self.lib.get_object(self.lib.get_data(handle))

    def _clear(self, handles):
        """Re-import: remove every component we added last time (the scene root stays)."""
        doomed, datas = [], {}
        for h in handles[1:]:
            data = self.lib.get_data(h)
            obj = self.lib.get_object(data)
            if obj is None or self._keep(data, obj):
                continue
            doomed.append(h)
            datas[id(h)] = data
        # Delete deepest first, using Unreal's own attachment info: a component is only ever
        # deleted when nothing is attached to it any more, so Unreal never has to promote
        # children (that promotion is what raised the "ParentNode" ensure).
        above = {id(h): [a for a in doomed if a is not h and self._attached(datas[id(h)], a)] for h in doomed}
        depth = {}

        def level(h, seen=()):
            if id(h) not in depth:
                parents = [a for a in above[id(h)] if id(a) not in seen]
                depth[id(h)] = 1 + max((level(a, seen + (id(h),)) for a in parents), default=0)
            return depth[id(h)]

        for h in sorted(doomed, key=level, reverse=True):
            try:
                if self.lib.is_handle_valid(h):
                    self.sds.delete_subobjects(self.root, [h], self.bp)
            except Exception as exc:
                self.log.warn(f"Blueprint '{self.bp.get_name()}': could not remove an old component ({exc})")

    def _keep(self, data, obj):
        """The Blueprint's own scene root and anything inherited from a parent class stay."""
        if obj.get_name().startswith("DefaultSceneRoot"):
            return True
        for test in ("is_default_scene_root", "is_inherited_component", "is_native_component"):
            fn = getattr(self.lib, test, None)
            try:
                if fn is not None and fn(data):
                    return True
            except Exception:
                pass
        return False

    def _attached(self, data, handle):
        try:
            return bool(self.lib.is_attached_to(data, handle))
        except Exception:
            return False

    def add(self, cls, parent, label):
        params = unreal.AddNewSubobjectParams(parent_handle=parent or self.root, new_class=cls,
                                              blueprint_context=self.bp)
        handle, reason = self.sds.add_new_subobject(params)
        if not self.lib.is_handle_valid(handle):
            raise RuntimeError(f"could not add a {cls.__name__}: {reason}")
        name, n = label, 1
        while name.lower() in self.names:
            n += 1
            name = f"{label}_{n}"
        self.names.add(name.lower())
        try:
            self.sds.rename_subobject(handle, unreal.Text(name))
        except Exception:
            pass
        return handle, self._obj(handle)


def _build(bp, unit, man, mesh_assets, instanced, log, base_dir=""):
    from . import scatter
    from .importer import configure_camera, configure_light
    b = _Builder(bp, log)
    nodes = unit["nodes"]
    handles = {}

    # Pieces that use the same mesh more than once (and have no children) -> one instanced component.
    pooled = {}
    if instanced:
        groups = {}
        for n in nodes:
            if n["kind"] == "mesh" and n.get("leaf") and n.get("in_root") is not None:
                groups.setdefault(man["objects"][n["ref"]]["mesh"], []).append(n)
        pooled = {}
        for k, v in groups.items():
            # Unreal decides "mirrored or not" once per component, so mirrored copies get their own
            # instanced component that carries the mirror (instances inside it are unmirrored).
            normal = [n for n in v if not n.get("mirrored")]
            mirrored = [n for n in v if n.get("mirrored") and n.get("in_root_unmirrored")]
            if len(normal) > 1:
                pooled[(k, False)] = normal
            if len(mirrored) > 1:
                pooled[(k, True)] = mirrored
    pooled_ids = {n["id"] for v in pooled.values() for n in v}

    for n in nodes:
        if n["id"] in pooled_ids:
            continue
        parent = handles.get(n["parent"]) if n["parent"] is not None else None
        kind = n["kind"]
        if kind == "mesh":
            mesh = mesh_assets.get(man["objects"][n["ref"]]["mesh"])
            if mesh is None:
                kind = "empty"
        if kind == "mesh":
            handle, comp = b.add(unreal.StaticMeshComponent, parent, n["label"])
            comp.set_static_mesh(mesh)
        elif kind == "light":
            light = man["lights"][n["ref"]]
            cls = getattr(unreal, LIGHT_COMPONENTS.get(light["type"], ""), None)
            if (light.get("label") or light["name"]) in man.get("_skip_lights", ()):
                kind = "empty"          # unticked in Advanced Import
            elif cls is None:
                log.warn(f"light '{light['name']}': type {light['type']} is not supported")
                kind = "empty"
            else:
                handle, comp = b.add(cls, parent, n["label"])
                configure_light(comp, light, log, template=True)
        elif kind == "camera":
            handle, comp = b.add(unreal.CineCameraComponent, parent, n["label"])
            configure_camera(comp, man["cameras"][n["ref"]], log)
        elif kind == "scatter":
            handle, comp = b.add(unreal.SceneComponent, parent, n["label"])
            _set_relative(comp, n["local"], log)
            handles[n["id"]] = handle
            scatter.add_components(b, handle, man["scatters"][n["ref"]], base_dir, man, mesh_assets, log)
            continue
        if kind == "empty":
            if n["id"] == 0:
                continue            # the Blueprint's own scene root stands in for the root empty
            handle, comp = b.add(unreal.SceneComponent, parent, n["label"])
        _set_relative(comp, n["local"], log)
        handles[n["id"]] = handle

    for (key, mirrored), members in pooled.items():
        mesh = mesh_assets.get(key)
        if mesh is None:
            continue
        asset = man["meshes"].get(key, {}).get("asset_name", "Mesh")
        handle, comp = b.add(unreal.InstancedStaticMeshComponent, None,
                             "ISM_" + (asset[3:] if asset.startswith("SM_") else asset)
                             + ("_Mirrored" if mirrored else ""))
        comp.set_static_mesh(mesh)
        if mirrored:
            _set_relative(comp, {"location": [0, 0, 0], "rotation_quat": [0, 0, 0, 1],
                                 "scale": [-1.0, 1.0, 1.0]}, log)
        added = 0
        for n in members:
            loc, rot, scale = _xf(n["in_root_unmirrored"] if mirrored else n["in_root"])
            try:
                comp.add_instance(unreal.Transform(loc, rot, scale), False)
                added += 1
            except Exception as exc:
                log.warn(f"Blueprint '{bp.get_name()}': could not add an instance of {key}: {exc}")
                break
        try:
            if comp.get_instance_count() != added:
                added = -1
        except Exception:
            pass
        if added != len(members):
            # fall back to one component per piece
            b.sds.delete_subobjects(b.root, [handle], bp)
            for n in members:
                h, c = b.add(unreal.StaticMeshComponent, handles.get(n["parent"]), n["label"])
                c.set_static_mesh(mesh)
                _set_relative(c, n["local"], log)
    finish_blueprint(bp, log)


def finish_blueprint(bp, log):
    try:
        unreal.BlueprintEditorLibrary.compile_blueprint(bp)
    except Exception as exc:
        log.warn(f"Blueprint '{bp.get_name()}' could not be compiled from Python ({exc}); open and compile it once")
    unreal.EditorAssetLibrary.save_loaded_asset(bp)


def _get_blueprint(folder, name):
    path = f"{folder}/{name}"
    bp = load(path)
    if bp is None:
        factory = unreal.BlueprintFactory()
        factory.set_editor_property("parent_class", unreal.Actor)
        bp = asset_tools().create_asset(name, folder, unreal.Blueprint, factory)
    if bp is None:
        raise RuntimeError(f"could not create Blueprint {path}")
    return bp, path


def place_blueprints(eas, man, root, mesh_assets, log, base_dir=""):
    from .importer import _finish_actor, _folder
    hierarchy = man["hierarchy"]
    folder = root + "/Blueprints"
    classes = {}
    for name, info in hierarchy["blueprints"].items():
        unit = hierarchy["units"][info["source_unit"]]
        try:
            bp, path = _get_blueprint(folder, name)
            _build(bp, unit, man, mesh_assets, hierarchy.get("instanced", True), log, base_dir)
            classes[name] = unreal.EditorAssetLibrary.load_blueprint_class(path)
        except Exception as exc:
            log.warn(f"Blueprint '{name}' failed: {exc}")
    count = 0
    for unit in hierarchy["units"]:
        cls = classes.get(unit["blueprint"])
        if cls is None:
            continue
        loc, rot, scale = _xf(unit["world"])
        actor = eas.spawn_actor_from_class(cls, loc, rot)
        if actor is None:
            log.warn(f"could not place Blueprint '{unit['blueprint']}' for '{unit['label']}'")
            continue
        actor.set_actor_scale3d(scale)
        _finish_actor(actor, unit["label"], _folder(unit))
        count += 1
    log.info(f"Blueprints: {len(classes)} built, {count} placed")
    return count
