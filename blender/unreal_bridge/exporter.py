# SPDX-License-Identifier: GPL-3.0-or-later
"""Core export: per-mesh FBX files + textures + manifest.json."""
import hashlib
import json
import os
import re
import shutil
import time

import bmesh
import bpy
import numpy as np
import math

from mathutils import Matrix, Vector

from . import alpha as alpha_mod
from . import baker, graph, hierarchy, scatter, skeletal
from .materials import MaterialExporter

FORMAT_VERSION = 4
ADDON_VERSION = "0.20.0"
MESH_TYPES = {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}
POINTER_FILE = os.path.join(os.path.expanduser("~"), ".config", "blender_bridge", "last_export.json")
# Blender image format -> extension Unreal can import
IMAGE_EXT = {'PNG': '.png', 'JPEG': '.jpg', 'TARGA': '.tga', 'TARGA_RAW': '.tga', 'BMP': '.bmp',
             'TIFF': '.tif', 'OPEN_EXR': '.exr', 'HDR': '.hdr'}
COPY_EXT = {'.png', '.jpg', '.jpeg', '.tga', '.bmp', '.tif', '.tiff', '.exr', '.hdr'}
# Formats Unreal's importer can't be trusted with (BC7 .dds and partial mip chains are refused);
# Blender decodes these and they are written as PNG, exactly as Blender shows them.
DECODE_EXT = {'.dds', '.webp', '.cin', '.dpx', '.sgi', '.rgb', '.jp2', '.j2c'}


class ExportError(Exception):
    pass


class Report:
    def __init__(self):
        self.warnings = []

    def warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)


class Names:
    """Unreal-safe, unique asset names."""

    def __init__(self):
        self.used = set()

    def make(self, prefix, raw):
        base = prefix + (re.sub(r'[^A-Za-z0-9_]+', '_', raw).strip('_') or "Unnamed")
        name, i = base, 1
        while name.lower() in self.used:
            i += 1
            name = f"{base}_{i}"
        self.used.add(name.lower())
        return name


def content_path(raw):
    """Accept '/Game/Foo' or a real folder inside a project's Content directory."""
    p = raw.strip().replace("\\", "/")
    if not p.startswith("/Game"):
        i = p.find("/Content")
        rest = p[i + len("/Content"):] if i >= 0 else p
        p = "/Game/" + rest.strip("/")
    parts = [re.sub(r'[^A-Za-z0-9_]+', '_', x) for x in p.split("/") if x]
    return "/" + "/".join(parts)


def safe_name(raw):
    return re.sub(r'[^A-Za-z0-9_]+', '_', raw).strip('_') or "Untitled"


def to_unreal(matrix, unit):
    """Blender world matrix -> Unreal location (cm) / quaternion (x,y,z,w) / scale.
    Blender is right-handed, Unreal left-handed: the Y axis is mirrored."""
    loc, rot, scale = hierarchy.decompose(matrix)     # mirrors as one negative axis
    return {
        "location": [loc.x * unit, -loc.y * unit, loc.z * unit],
        "rotation_quat": [-rot.x, rot.y, -rot.z, rot.w],
        "scale": [scale.x, scale.y, scale.z],
    }


def to_unreal_aim(matrix, unit):
    """Lights and cameras: Blender looks down local -Z with +Y up. Unreal gets the world-space
    forward and up vectors and builds its own rotation from them."""
    rot = matrix.to_3x3().normalized()
    f, u, loc = rot @ Vector((0.0, 0.0, -1.0)), rot @ Vector((0.0, 1.0, 0.0)), matrix.translation
    return {"location": [loc.x * unit, -loc.y * unit, loc.z * unit],
            "forward": [f.x, -f.y, f.z], "up": [u.x, -u.y, u.z]}


def _collection_paths(scene):
    """object name -> 'Collection/Sub collection' path for Outliner folders."""
    paths = {}

    def walk(col, prefix):
        for child in col.children:
            path = f"{prefix}/{child.name}" if prefix else child.name
            for o in child.objects:
                paths.setdefault(o.name, path)
            walk(child, path)
    walk(scene.collection, "")
    return paths


def _light_entry(obj, matrix, unit):
    """Intensities use measured Cycles behaviour, on the scale 'Blender value 1.0 = 1 nit':
    sun W/m2 -> lux 1:1, point/spot W -> candela W/(4 pi), area W -> candela W/pi."""
    l = obj.data
    scale = matrix.to_scale()
    e = {"type": l.type, "color": list(l.color), "energy": l.energy, "cast_shadow": bool(l.use_shadow),
         "unreal": to_unreal_aim(matrix, unit)}
    if getattr(l, "use_temperature", False):
        e["temperature"] = l.temperature
    if l.type == 'SUN':
        e.update(intensity=l.energy, units="lux", angle=math.degrees(l.angle))
    elif l.type in {'POINT', 'SPOT'}:
        e.update(intensity=l.energy / (4.0 * math.pi), units="candela", radius=l.shadow_soft_size * unit)
        if l.type == 'SPOT':
            outer = math.degrees(l.spot_size) / 2.0
            e.update(outer_cone=outer, inner_cone=outer * (1.0 - l.spot_blend))
    elif l.type == 'AREA':
        sx = l.size * abs(scale.x)
        sy = (l.size_y if l.shape in {'RECTANGLE', 'ELLIPSE'} else l.size) * abs(scale.y)
        e.update(intensity=l.energy / math.pi, units="candela", shape=l.shape,
                 width=sx * unit, height=sy * unit)
    return e


def _camera_entry(obj, matrix, unit, scene):
    c = obj.data
    r = scene.render
    rx, ry = r.resolution_x * r.pixel_aspect_x, r.resolution_y * r.pixel_aspect_y
    if c.sensor_fit == 'VERTICAL' or (c.sensor_fit == 'AUTO' and ry > rx):
        sh = c.sensor_height if c.sensor_fit == 'VERTICAL' else c.sensor_width
        sw = sh * rx / ry
    else:
        sw = c.sensor_width
        sh = sw * ry / rx
    e = {"type": c.type, "lens": c.lens, "sensor_width": sw, "sensor_height": sh,
         "active": scene.camera == obj, "unreal": to_unreal_aim(matrix, unit),
         "use_dof": bool(c.dof.use_dof), "fstop": c.dof.aperture_fstop}
    focus = c.dof.focus_distance
    if c.dof.focus_object is not None:
        focus = (c.dof.focus_object.matrix_world.translation - matrix.translation).length
    e["focus_distance"] = focus * unit
    return e


def _has_anim(idb):
    ad = getattr(idb, "animation_data", None) if idb is not None else None
    return bool(ad and (ad.action or len(ad.drivers) or len(ad.nla_tracks)))


def _chain_moves(obj):
    """Can this object's world position change over time? Keyframes, drivers, constraints
    (Camera Solver, Follow Path, Track To, ...) on it or on any of its parents."""
    seen = set()
    while obj is not None and obj.name not in seen:
        seen.add(obj.name)
        if _has_anim(obj) or len(obj.constraints):
            return True
        if obj.parent_type == 'BONE' and obj.parent is not None and _has_anim(obj.parent):
            return True
        obj = obj.parent
    return False


def camera_moves(obj):
    """Might this camera change over the frame range (position, focal length or focus)?"""
    cam = obj.data
    focus = cam.dof.focus_object
    return (_chain_moves(obj) or _has_anim(cam)
            or (focus is not None and _chain_moves(focus)))


def frame_rate(render):
    """Scene frame rate as an exact fraction: 24 -> (24, 1), 23.976 -> (24000, 1001)."""
    from fractions import Fraction
    base = Fraction(render.fps_base).limit_denominator(1000)     # 1.001 is stored as 1.00100004...
    rate = Fraction(render.fps) / base
    return [rate.numerator, rate.denominator]


def _camera_sample(obj, depsgraph, unit):
    ev = obj.evaluated_get(depsgraph)
    m = ev.matrix_world.copy()
    aim = to_unreal_aim(m, unit)
    cam = ev.data
    focus = cam.dof.focus_distance
    if cam.dof.focus_object is not None:
        f = cam.dof.focus_object.evaluated_get(depsgraph).matrix_world.translation
        focus = (f - m.translation).length
    return aim, cam.lens, focus * unit


def sample_cameras(context, scene, cams, unit):
    """Step through every frame of the scene and record where each camera really is.
    cams: {name: camera object}. Yields (fraction, text) for progress; returns
    {name: animation entry} for the cameras that actually change. The scene is always put back
    on the frame it was on."""
    start, end = scene.frame_start, scene.frame_end
    if end < start or not cams:
        return {}
    tracks = {n: {"location": [], "forward": [], "up": [], "lens": [], "focus_distance": []} for n in cams}
    frame0, sub0 = scene.frame_current, scene.frame_subframe
    total = end - start + 1
    try:
        for i, f in enumerate(range(start, end + 1)):
            scene.frame_set(f)
            dg = context.evaluated_depsgraph_get()
            for n, obj in cams.items():
                aim, lens, focus = _camera_sample(obj, dg, unit)
                t = tracks[n]
                t["location"].append([round(v, 4) for v in aim["location"]])
                t["forward"].append([round(v, 7) for v in aim["forward"]])
                t["up"].append([round(v, 7) for v in aim["up"]])
                t["lens"].append(round(lens, 5))
                t["focus_distance"].append(round(focus, 4))
            if i % 10 == 0:
                yield i / total, f"Camera animation: frame {f} ({i + 1} of {total})"
    finally:
        scene.frame_set(frame0, subframe=sub0)

    def varies(values, tol):
        first = values[0]
        if isinstance(first, list):
            return any(abs(a - b) > tol for v in values for a, b in zip(v, first))
        return any(abs(v - first) > tol for v in values)

    out = {}
    for n, t in tracks.items():
        moves = (varies(t["location"], 1e-3) or varies(t["forward"], 1e-6) or varies(t["up"], 1e-6))
        lens = varies(t["lens"], 1e-4)
        focus = varies(t["focus_distance"], 1e-3)
        if not (moves or lens or focus):
            continue
        out[n] = {"frame_start": start, "frame_end": end, "fps": frame_rate(scene.render),
                  "location": t["location"], "forward": t["forward"], "up": t["up"],
                  "lens": t["lens"] if lens else None,
                  "focus_distance": t["focus_distance"] if focus else None}
    return out


def _export_world(scene, out_dir, names, report):
    """Background colour or equirectangular HDRI of the scene's world."""
    from .materials import MaterialExporter, _plain
    world = scene.world
    if world is None:
        return {"type": "none"}
    tree = world.node_tree
    if tree is None:
        return {"type": "color", "color": list(world.color), "strength": 1.0}
    mx = MaterialExporter(report)      # separate instance: its image list is not exported as textures
    info = {"type": "color", "color": [0.05, 0.05, 0.05], "strength": 1.0, "node_tree": mx.dump_tree(tree)}
    out = None
    for target in ('ALL', 'CYCLES', 'EEVEE'):
        out = tree.get_output_node(target)
        if out:
            break
    node, _, ctx, _ = mx._src(out.inputs["Surface"], ()) if out else (None, None, (), None)
    if node is None or node.type != 'BACKGROUND':
        report.warn("World: only a plain Background shader is supported; a dark grey sky is used")
        return info
    strength = mx._const(node.inputs["Strength"], ctx)
    info["strength"] = strength if isinstance(strength, (int, float)) else 1.0
    src, _, sctx, term = mx._src(node.inputs["Color"], ctx)
    if src is None:
        if term is not None:
            info["color"] = list(_plain(term.default_value))[:3]
        return info
    if src.type == 'TEX_ENVIRONMENT' and src.image is not None:
        if src.projection != 'EQUIRECTANGULAR':
            report.warn("World: only equirectangular HDRIs are supported")
            return info
        m, _, mctx, _ = mx._src(src.inputs["Vector"], sctx)
        rot_z = 0.0
        if m is not None and m.type == 'MAPPING':
            r = mx._const(m.inputs["Rotation"], mctx)
            rot_z = r[2] if r else 0.0
        img = src.image
        hdri_dir = os.path.join(out_dir, "hdri")
        os.makedirs(hdri_dir, exist_ok=True)
        clean = re.sub(r'\.(hdr|exr|png|jpe?g|tiff?)$', '', re.sub(r'\.\d{3}$', '', img.name), flags=re.IGNORECASE)
        asset = names.make("HDR_", clean)
        dest = os.path.join(hdri_dir, asset + ".hdr")
        path = bpy.path.abspath(img.filepath_raw, library=img.library) if img.filepath_raw else ""
        try:
            if path.lower().endswith(".hdr") and os.path.isfile(path) and not img.packed_file:
                shutil.copy2(path, dest)
            else:  # Unreal only builds a cubemap from .hdr, so convert (EXR etc.)
                st = scene.render.image_settings
                old_format = st.file_format
                st.file_format = 'HDR'
                try:
                    img.save_render(dest, scene=scene)
                finally:
                    st.file_format = old_format
        except Exception as exc:
            report.warn(f"World: could not export HDRI '{img.name}': {exc}")
            return info
        info.update(type="hdri", asset_name=asset, file="hdri/" + asset + ".hdr", sha1=_sha1(dest),
                    rotation_z=rot_z, image=img.name)
        return info
    if src.type == 'TEX_SKY':
        info["type"] = "sky"
        report.warn("World: the procedural Sky Texture is not converted yet; a dark grey sky is used")
        return info
    report.warn(f"World: colour comes from '{src.bl_idname}', which is not supported; a dark grey sky is used")
    return info


def _sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# Modifiers whose result depends only on the mesh and their own settings. Anything else (a
# Boolean cutter, Geometry Nodes, Shrinkwrap, physics...) can differ per copy.
_LOCAL_MODIFIERS = {
    'BEVEL', 'SUBSURF', 'MULTIRES', 'WEIGHTED_NORMAL', 'TRIANGULATE', 'EDGE_SPLIT', 'SOLIDIFY',
    'DECIMATE', 'WELD', 'MIRROR', 'ARRAY', 'SMOOTH', 'LAPLACIANSMOOTH', 'REMESH', 'SCREW', 'SKIN',
    'WIREFRAME', 'DISPLACE', 'SIMPLE_DEFORM', 'CAST', 'MASK', 'BUILD', 'NORMAL_EDIT'}
_VOLATILE_PROPS = {"name", "show_expanded", "is_active", "persistent_uid", "is_override_data",
                   "show_on_cage", "show_in_editmode", "use_pin_to_last", "execution_time",
                   "show_render", "use_apply_on_spline"}


def _modifier_signature(obj):
    """Text describing the modifier stack, or None if copies could come out different."""
    parts = []
    for mod in obj.modifiers:
        if not mod.show_viewport:
            continue
        if mod.type not in _LOCAL_MODIFIERS:
            return None
        if mod.type == 'DISPLACE' and mod.texture_coords in {'GLOBAL', 'OBJECT'}:
            return None
        props = []
        for p in mod.bl_rna.properties:
            pid = p.identifier
            if pid in _VOLATILE_PROPS or pid == "rna_type":
                continue
            val = getattr(mod, pid, None)
            if isinstance(val, bpy.types.Object):
                return None                     # mirror object, array offset object, ...
            if isinstance(val, bpy.types.ID):
                val = "ID:" + val.name
            elif p.type in {'BOOLEAN', 'INT', 'FLOAT', 'STRING', 'ENUM'}:
                try:
                    val = tuple(val) if p.type != 'STRING' and getattr(p, "array_length", 0) else val
                except TypeError:
                    pass
                if isinstance(val, set):
                    val = tuple(sorted(val))
            else:
                continue
            props.append((pid, val))
        parts.append((mod.type, tuple(props)))
    return repr(parts)


def _mesh_key(obj, bake_scale=False):
    """Objects with the same key share one exported mesh."""
    if obj.type != 'MESH' or any(s.link != 'DATA' for s in obj.material_slots):
        return "object:" + obj.name
    key = "data:" + obj.data.name
    if any(m.show_viewport for m in obj.modifiers):
        sig = _modifier_signature(obj)
        if sig is None:
            return "object:" + obj.name
        key += "#" + hashlib.sha1(sig.encode()).hexdigest()[:10]
    if bake_scale:      # Assets mode bakes each object's scale into its mesh
        sc = obj.matrix_world.to_scale()
        if any(abs(c - 1.0) > 1e-6 for c in sc):
            key += "@" + ",".join(f"{c:.5f}" for c in sc)
    return key


def _fix_slots(obj, mesh):
    """Material slots of a temporary mesh exactly as the object shows them (object-linked slots,
    face indices past the end). Returns the list of materials, [None] for a mesh with none."""
    for i, slot in enumerate(obj.material_slots):
        if slot.link == 'OBJECT' and i < len(mesh.materials):
            mesh.materials[i] = slot.material
    slots = list(mesh.materials)
    if slots:
        idx = np.zeros(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("material_index", idx)
        if idx.size and idx.max() >= len(slots):
            mesh.polygons.foreach_set("material_index", np.clip(idx, 0, len(slots) - 1))
        return slots
    return [None]


def _build_temp_mesh(obj, depsgraph, bake_scale):
    """Evaluated copy of the object's geometry. Material slots are kept exactly as in Blender:
    same count, same order, empty and unused slots included."""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = bpy.data.meshes.new_from_object(eval_obj, preserve_all_data_layers=True, depsgraph=depsgraph)
    if mesh is None or len(mesh.polygons) == 0:
        if mesh is not None:
            bpy.data.meshes.remove(mesh)
        return None, []
    for i, slot in enumerate(obj.material_slots):
        if slot.link == 'OBJECT' and i < len(mesh.materials):
            mesh.materials[i] = slot.material
    slots = list(mesh.materials)
    if slots:
        # Blender draws a face whose slot index is past the end with the last slot.
        idx = np.zeros(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("material_index", idx)
        if idx.size and idx.max() >= len(slots):
            mesh.polygons.foreach_set("material_index", np.clip(idx, 0, len(slots) - 1))
    else:
        slots = [None]
    if bake_scale:
        s = obj.matrix_world.to_scale()
        if any(abs(c - 1.0) > 1e-6 for c in s):
            mesh.transform(Matrix.Diagonal((s.x, s.y, s.z, 1.0)))
            if s.x * s.y * s.z < 0:
                mesh.flip_normals()
    mesh.update()
    return mesh, slots


def triangulate_keep_normals(mesh):
    """Triangulate `mesh` in place (Beauty, like Ctrl+T) and give every new corner exactly the
    normal its original corner had, so the shading can't change. Works for custom normals,
    sharp edges and flat-shaded faces alike. Returns False if the mesh was already all triangles."""
    sizes = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get("loop_total", sizes)
    if sizes.size == 0 or sizes.max() <= 3:
        return False
    normals = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get("vector", normals)
    normals = normals.reshape(-1, 3)
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        layer = bm.loops.layers.int.new("bb_corner")
        index = 0
        for face in bm.faces:                   # same face and corner order as the mesh
            for loop in face.loops:
                loop[layer] = index
                index += 1
        bmesh.ops.triangulate(bm, faces=bm.faces[:], quad_method='BEAUTY', ngon_method='BEAUTY')
        bm.to_mesh(mesh)
    finally:
        bm.free()
    attr = mesh.attributes.get("bb_corner")
    origin = np.empty(len(mesh.loops), dtype=np.int32)
    attr.data.foreach_get("value", origin)
    mesh.attributes.remove(attr)
    # Store the normals uncompressed ("free" custom normals). The usual compressed form is tied to
    # each face, so re-storing it on the new triangles would shift normals by up to ~0.7 degrees.
    old_attr = mesh.attributes.get("custom_normal")
    if old_attr is not None:
        mesh.attributes.remove(old_attr)
    try:
        free = mesh.attributes.new("custom_normal", 'FLOAT_VECTOR', 'CORNER')
        free.data.foreach_set("vector", normals[origin].ravel())
    except Exception:                       # older Blender: compressed custom normals
        mesh.normals_split_custom_set(normals[origin].tolist())
    mesh.update()
    return True


def bake_linear(mesh, linear):
    """Apply a 3x3 transform (e.g. a slant) to the mesh itself, keeping shading exact: every corner
    normal is transformed properly and stored uncompressed; a mirror also flips the faces."""
    n = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get("vector", n)
    inv_t = np.array(linear.inverted_safe().transposed(), dtype=np.float64)
    n = n.reshape(-1, 3).astype(np.float64) @ inv_t.T
    n /= np.maximum(np.linalg.norm(n, axis=1), 1e-12)[:, None]
    keep = mesh.attributes.new("bb_normal", 'FLOAT_VECTOR', 'CORNER')
    keep.data.foreach_set("vector", n.astype(np.float32).ravel())
    mesh.transform(linear.to_4x4())
    if linear.determinant() < 0:
        mesh.flip_normals()                     # corner attributes follow the flipped corners
    keep = mesh.attributes["bb_normal"]
    out = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    keep.data.foreach_get("vector", out)
    mesh.attributes.remove(keep)
    old = mesh.attributes.get("custom_normal")
    if old is not None:
        mesh.attributes.remove(old)
    try:
        mesh.attributes.new("custom_normal", 'FLOAT_VECTOR', 'CORNER').data.foreach_set("vector", out)
    except Exception:
        mesh.normals_split_custom_set(out.reshape(-1, 3).tolist())
    mesh.update()


def _first_uv(mesh, name=None):
    """Unreal uses the FIRST UV map. Put `name` there, or else the map Blender renders with."""
    uvs = mesh.uv_layers
    if name is not None and name in uvs:
        render = list(uvs.keys()).index(name)
    else:
        render = next((i for i, l in enumerate(uvs) if l.active_render), 0)
    if render > 0:
        n = len(mesh.loops) * 2
        a, b = np.empty(n, dtype=np.float32), np.empty(n, dtype=np.float32)
        uvs[0].uv.foreach_get("vector", a)
        uvs[render].uv.foreach_get("vector", b)
        uvs[0].uv.foreach_set("vector", b)
        uvs[render].uv.foreach_set("vector", a)
        name0, name1 = uvs[0].name, uvs[render].name
        uvs[0].name = "__bb_swap__"
        uvs[render].name = name0
        uvs[0].name = name1
    if len(uvs):
        uvs[0].active_render = True
        uvs.active_index = 0


def empty_entry():
    """Neutral grey material for empty slots."""
    plain = lambda v: {"value": v, "texture": None, "unsupported": None}
    return {"name": "EmptySlot", "shader": "principled", "blend_mode": "opaque", "two_sided": False,
            "channels": {"base_color": plain([0.8, 0.8, 0.8, 1.0]), "metallic": plain(0.0),
                         "roughness": plain(0.5)},
            "extra": {}, "warnings": [], "bake_warnings": [], "node_tree": None}


def _work_scene(scene):
    """An empty scene for the temporary export objects, so the user's scene is never re-evaluated."""
    work = bpy.data.scenes.new("BB_export_work")
    us, ws = scene.unit_settings, work.unit_settings
    ws.system, ws.scale_length, ws.length_unit = us.system, us.scale_length, us.length_unit
    return work


def _export_fbx(context, work, obj, filepath, custom_normals=False):
    """custom_normals: the mesh is already triangulated with its normals kept; write those normals
    with smoothing groups and Blender's (MikkTSpace) tangents, colours as sRGB."""
    view_layer = work.view_layers[0]
    tangents = custom_normals and len(obj.data.uv_layers) > 0
    with context.temp_override(scene=work, view_layer=view_layer, selected_objects=[obj],
                               active_object=obj, object=obj):
        obj.select_set(True, view_layer=view_layer)
        view_layer.objects.active = obj
        bpy.ops.export_scene.fbx(
            filepath=filepath, use_selection=True, object_types={'MESH'},
            use_mesh_modifiers=True, mesh_smooth_type='SMOOTH_GROUP' if custom_normals else 'FACE',
            use_tspace=tangents, use_triangles=True, colors_type='SRGB',
            bake_anim=False, add_leaf_bones=False, embed_textures=False,
            axis_forward='-Z', axis_up='Y', apply_scale_options='FBX_SCALE_NONE',
            global_scale=1.0, use_custom_props=False)
    return tangents


def _export_image(img, tex_dir, asset_name, report):
    """Returns (file name, copy job or None). A copy job (src, dest) is run later on a thread;
    images that must be written by Blender (packed, generated, edited) are saved right away."""
    if img.source == 'TILED':
        report.warn(f"Image '{img.name}' is a UDIM set; UDIMs are not supported yet")
        return None, None
    if img.source not in {'FILE', 'GENERATED'}:
        report.warn(f"Image '{img.name}' ({img.source}) is not a still image; skipped")
        return None, None
    src = bpy.path.abspath(img.filepath_raw, library=img.library) if img.filepath_raw else ""
    ext = os.path.splitext(src)[1].lower()
    if (img.source == 'FILE' and not img.packed_file and not img.is_dirty
            and os.path.isfile(src) and ext in COPY_EXT):
        dest = os.path.join(tex_dir, asset_name + ext)
        return os.path.basename(dest), (src, dest)
    own_ext = os.path.splitext(img.filepath_raw or img.name or "")[1].lower()
    if own_ext in DECODE_EXT or img.file_format in ('DDS', 'WEBP', '') or img.file_format not in IMAGE_EXT:
        dest = os.path.join(tex_dir, asset_name + ".png")
        return _decode_to_png(img, dest, report), None
    ext = IMAGE_EXT.get(img.file_format)
    if ext is None:
        report.warn(f"Image '{img.name}' has format {img.file_format}, which Unreal can't import; skipped")
        return None, None
    if not img.has_data:
        try:
            img.pixels[0]  # forces a load
        except Exception:
            pass
    if not img.has_data:
        report.warn(f"Image '{img.name}' has no pixel data (missing file?); skipped")
        return None, None
    dest = os.path.join(tex_dir, asset_name + ext)
    try:
        img.save(filepath=dest, save_copy=True)
    except Exception as exc:
        report.warn(f"Could not save image '{img.name}': {exc}")
        return None, None
    return os.path.basename(dest), None


def _decode_to_png(img, dest, report):
    """Write the pixels Blender decoded (DDS and friends) as a lossless PNG. Returns the file name."""
    if not img.has_data:
        try:
            img.pixels[0]  # forces a load
        except Exception:
            pass
    if not img.has_data or img.size[0] == 0:
        report.warn(f"Image '{img.name}' has no pixel data (missing file?); skipped")
        return None
    w, h = img.size
    px = np.empty(w * h * 4, np.float32)
    tmp = None
    try:
        img.pixels.foreach_get(px)
        tmp = bpy.data.images.new("__bb_png", w, h, alpha=True, float_buffer=img.is_float)
        tmp.colorspace_settings.name = img.colorspace_settings.name
        tmp.pixels.foreach_set(px)
        tmp.filepath_raw = dest
        tmp.file_format = 'PNG'
        tmp.save()
    except Exception as exc:
        report.warn(f"Could not write image '{img.name}' as PNG: {exc}")
        return None
    finally:
        if tmp is not None:
            bpy.data.images.remove(tmp)
    return os.path.basename(dest)


def _copy_and_hash(job, path):
    """Thread worker: copy (if needed) then SHA-1. Both release the GIL."""
    if job is not None:
        src, dest = job
        if not (os.path.isfile(dest) and os.path.samefile(src, dest)):
            shutil.copy2(src, dest)
    return _sha1(path)


def _placements(context, settings, report):
    """Everything to export as (object, world matrix): the chosen objects themselves plus the pieces
    of collection instances. Scattered copies (Geometry Nodes, particles) come back separately.
    Returns (placements, scatters, temporary objects)."""
    scene = context.scene
    if settings.mode == 'ASSETS' or settings.selected_only:
        chosen = list(context.selected_objects)
        if not chosen:
            raise ExportError("Nothing is selected. Select the objects to export.")
    else:
        chosen = [o for o in scene.objects if not o.hide_render]
    paths = _collection_paths(scene)
    chosen_names = {o.name for o in chosen}
    out = [{"obj": o, "matrix": o.matrix_world.copy(), "name": o.name,
            "collection": paths.get(o.name), "instancer": None,
            "parent": o.parent.name if o.parent is not None and o.parent.name in chosen_names else None}
           for o in sorted(chosen, key=lambda o: o.name)]
    for p in out:
        if scatter.hides_itself(p["obj"]):
            p["structural"] = True              # Show Emitter is off: only its copies are exported
    with scatter.render_counts(context, chosen) as depsgraph:
        loose, scatters, generated, skipped = scatter.collect(depsgraph, chosen_names, MESH_TYPES)
    counts = {}
    for parent, src, matrix in loose:
        n = counts[parent.name] = counts.get(parent.name, 0) + 1
        out.append({"obj": src, "matrix": matrix, "name": f"{parent.name}.{src.name}.{n:03d}",
                    "collection": paths.get(parent.name), "instancer": parent.name,
                    "parent": parent.name})
    for sc in scatters:
        sc.collection = paths.get(sc.parent.name)
        for sname, s in sc.sources.items():     # the scattered meshes themselves, exported once each
            s["place"] = {"obj": s["obj"], "matrix": Matrix.Identity(4), "name": f"{sc.parent.name}*{sname}",
                          "collection": None, "instancer": sc.parent.name, "parent": None, "source_only": True}
            out.append(s["place"])
    if skipped:
        report.warn(f"{skipped} scattered hair curve(s), point cloud(s) or volume(s) skipped: only meshes can be copied")
    realized, strands = scatter.cant_follow(chosen, scatters)
    if realized:
        report.warn("Realize Instances merges the copies into one mesh, so these arrive as a single mesh. "
                    "Remove that node to get real copies: " + ", ".join(realized[:12]))
    if strands:
        report.warn("Hair strands can't be exported yet (Unreal needs a Groom for them): " + ", ".join(strands[:12]))
    if settings.mode == 'SCENE' and getattr(settings, "hierarchy", 'AS_IS') != 'AS_IS':
        # Parents that aren't exported themselves (hidden for render, or not selected) still hold
        # the hierarchy together: add them as structure only.
        have = {p["name"] for p in out if not p.get("source_only")}
        for p in list(out):
            o = p["obj"] if p["instancer"] is None else None
            while o is not None and o.parent is not None and o.parent.name not in have:
                par = o.parent
                have.add(par.name)
                out.append({"obj": par, "matrix": par.matrix_world.copy(), "name": par.name,
                            "collection": paths.get(par.name), "instancer": None, "structural": True,
                            "parent": par.parent.name if par.parent is not None else None})
                o = par
        for p in out:     # a parent added above now exists for its children
            if p["parent"] is None and p["instancer"] is None and p["obj"].parent is not None:
                p["parent"] = p["obj"].parent.name if p["obj"].parent.name in have else None
    if not any(p["obj"].type in MESH_TYPES and not p.get("structural") for p in out):
        raise ExportError("No mesh objects to export.")
    return out, scatters, generated


def run_export(context, settings):
    """Run the whole export in one go. Returns (manifest_path, Report)."""
    result = {}
    for _ in export_steps(context, settings, result):
        pass
    return result["manifest"], result["report"]


def export_steps(context, settings, result):
    """The export as a generator yielding (fraction 0..1, status text) between small steps, so the
    UI can redraw and show progress. Fills result["manifest"] and result["report"] at the end.
    Closing the generator early (cancel) still cleans up everything temporary."""
    t0 = time.time()
    report = Report()
    scene = context.scene

    if settings.export_dir.startswith("//") and not bpy.data.filepath:
        raise ExportError("Save the .blend file first, or pick an absolute export folder.")
    export_dir = bpy.path.abspath(settings.export_dir)
    blend_stem = os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else ""
    name = safe_name(settings.export_name or blend_stem or scene.name)
    out_dir = os.path.join(export_dir, name)
    mesh_dir = os.path.join(out_dir, "meshes")
    tex_dir = os.path.join(out_dir, "textures")
    for d in (mesh_dir, tex_dir):
        os.makedirs(d, exist_ok=True)

    if context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    asset_mode = settings.mode == 'ASSETS'
    unit = scene.unit_settings.scale_length * 100.0
    names = Names()
    alpha = alpha_mod.Reader(getattr(settings, "soft_alpha", 'TRANSLUCENT'))
    mat_exp = MaterialExporter(report, alpha)
    depsgraph = context.evaluated_depsgraph_get()
    yield 0.0, "Collecting objects"
    placements, scatters, generated = _placements(context, settings, report)
    depsgraph = context.evaluated_depsgraph_get()
    # Meshes skinned to an armature become characters (skeletal meshes), not static meshes.
    # Characters setting: AUTO = only rigs whose bones move in the scene timeline (in Assets mode:
    # rigs that have an action), ALL = every skinned mesh, NONE = never. Skinned meshes of other
    # rigs stay static meshes, posed as they look, inside their armature's group like before.
    char_mode = getattr(settings, "characters", 'AUTO')
    chars = {}
    if char_mode != 'NONE':
        for p in placements:
            if p["obj"].type == 'MESH' and p["instancer"] is None and not p.get("structural"):
                arm = skeletal.skin_armature(p["obj"])
                if arm is not None:
                    chars.setdefault(arm.name, {"arm": arm, "meshes": [], "collection": p["collection"]})["meshes"].append(p)
    if chars and char_mode == 'AUTO':
        kept_static = []
        for aname in sorted(chars):
            c = chars[aname]
            arm = c["arm"]
            if asset_mode:
                animated = bool(skeletal.actions_for(arm))
            elif skeletal.is_animated(arm):
                gen = skeletal.sample(context, scene, arm, list(range(scene.frame_start, scene.frame_end + 1)))
                while True:
                    try:
                        next(gen)
                    except StopIteration as stop:
                        c["scene_sample"] = stop.value
                        break
                animated = skeletal.poses_change(c["scene_sample"]["bones"])
            else:
                animated = False
            if not animated:
                kept_static.append(aname)
                del chars[aname]
        if kept_static:
            report.warn(f"{len(kept_static)} rig(s) with skinned meshes kept as static meshes, because their bones "
                        f"don't move {'in any action' if asset_mode else 'in the scene'} (Characters: Auto): "
                        + ", ".join(kept_static[:12]) + (" ..." if len(kept_static) > 12 else ""))
    if chars:
        skinned = {m["name"] for c in chars.values() for m in c["meshes"]}
        placements = [p for p in placements if p["name"] not in skinned]
        # Objects parented to a character's armature (props on a hand bone, ...) are placed on
        # their own and attached to the character in Unreal, at that bone.
        for p in placements:
            o = p["obj"]
            if p["instancer"] is None and o.parent is not None and o.parent.name in chars and o.type != 'ARMATURE':
                p["parent"] = None
                arm = o.parent
                bone = o.parent_bone if o.parent_type == 'BONE' and o.parent_bone in arm.pose.bones else None
                frame = arm.matrix_world @ arm.pose.bones[bone].matrix if bone else arm.matrix_world
                # offset from the bone (or the character), the same whatever pose the rig is in
                p["attach"] = {"character": arm.name, "bone": bone,
                               "relative": to_unreal(frame.inverted() @ p["matrix"], unit)}
    lights, cameras = [], []
    cam_anim = {}
    if not asset_mode:
        moving = {p["name"]: p["obj"] for p in placements
                  if p["obj"].type == 'CAMERA' and p["instancer"] is None and not p.get("structural")
                  and camera_moves(p["obj"])}
        if moving:
            cam_anim = yield from sample_cameras(context, scene, moving, unit)
            depsgraph = context.evaluated_depsgraph_get()
    mesh_total = max(1, len({_mesh_key(p["obj"], asset_mode) for p in placements
                             if p["obj"].type in MESH_TYPES and not p.get("structural")}))
    work = _work_scene(scene)
    group_mode = 'AS_IS' if asset_mode else getattr(settings, "hierarchy", 'AS_IS')
    group_by = getattr(settings, "group_by", 'PARENT')
    nodes = []
    skew = {}
    pivots = None
    scatter_as = getattr(settings, "scatter_as", 'AUTO')

    def as_foliage(sc):
        return scatter_as == 'FOLIAGE' or (scatter_as == 'AUTO' and sc.kind == 'HAIR')

    def scatter_label(sc):
        several = sum(1 for o in scatters if o.parent.name == sc.parent.name) > 1
        return safe_name(f"{sc.parent.name}_{sc.system or 'Nodes'}" if several else sc.parent.name)

    def scatter_node(sc, ref=0):
        return {"name": f"{sc.parent.name}*{sc.system}", "parent": sc.parent.name, "kind": "scatter", "ref": ref,
                "label": scatter_label(sc) + "_Scatter", "collection": sc.collection,
                "matrix": scatter.origin_of(sc.parent)}
    if not asset_mode:
        yield 0.0, "Checking transforms"
        plan = [scatter_node(sc) for sc in scatters if not as_foliage(sc)]
        for p in placements:
            if p.get("source_only"):
                continue
            k = hierarchy.node_kind(p["obj"].type, MESH_TYPES)
            plan.append({"name": p["name"], "parent": p.get("parent"), "kind": "empty" if p.get("structural") else k,
                         "label": safe_name(p["name"]), "ref": 0 if k in ("light", "camera") else None,
                         "collection": p["collection"], "structural": p.get("structural", False),
                         "matrix": hierarchy.aim_matrix(p["matrix"]) if k in ("light", "camera") else p["matrix"],
                         "corners": [p["matrix"] @ Vector(c) for c in p["obj"].bound_box]
                         if k == "mesh" and not p.get("structural") else None})
        if group_mode != 'AS_IS' and group_by == 'COLLECTION':
            pivots = hierarchy.collection_pivots(plan, report)
        skew = hierarchy.plan_skew(plan, group_mode, group_by, pivots, to_unreal, unit)

    meshes, objects = {}, []
    temp_objs, temp_meshes = list(generated), [o.data for o in generated]
    instancers = {sc.parent.name for sc in scatters}
    base_entries = {}                   # Blender material name -> resolved entry (before baking)
    materials = {}                      # manifest key -> entry
    baked_textures = {}
    bake_on = getattr(settings, "fallback", 'BAKE') == 'BAKE'
    rebuild = getattr(settings, "material_mode", 'CONVERT') == 'REBUILD'
    families, functions, graph_members, graph_failed = {}, {}, {}, {}
    if rebuild:
        yield 0.0, "Reading material node setups"
        used, uv_of = [], {}
        for p in placements + [m for c in chars.values() for m in c["meshes"]]:
            o = p["obj"]
            if o.type not in MESH_TYPES or p.get("structural"):
                continue
            for slot in o.material_slots:
                m = slot.material
                if m is not None and m.name not in uv_of:
                    used.append(m)
                    uv_of[m.name] = [uv.name for uv in o.data.uv_layers] if o.type == 'MESH' else []
        families, functions, graph_members, graph_failed = graph.build_families(
            used, lambda m: uv_of.get(m.name, []), names, report, alpha)
    keep_normals = bool(getattr(settings, "custom_normals", True))
    no_tangents = []
    resolution = int(getattr(settings, "bake_resolution", "2048"))

    canonical = {}          # content signature -> manifest key of the first material with it
    canon_of = {}           # Blender material name -> manifest key it shares
    stand_ins = {}          # slot name -> stand-in material written into the FBX

    def resolve(mat):
        if mat.name not in base_entries:
            member = graph_members.get(mat.name)
            if member is None:
                base_entries[mat.name] = mat_exp.export_material(mat)
            else:
                base_entries[mat.name] = graph_entry(mat, member)
        return base_entries[mat.name]

    def graph_entry(mat, member):
        """A material rebuilt as an instance of its family's base material."""
        for name, iname in member["textures"].items():
            img = bpy.data.images.get(iname) if iname else None
            if img is not None:
                mat_exp._use_image(img, "color" if member["samplers"][name] == "color" else "data")
        return {"name": mat.name, "shader": "graph", "blend_mode": member["blend_mode"],
                "two_sided": member["two_sided"], "channels": {}, "extra": {}, "warnings": [],
                "bake_warnings": [], "node_tree": mat_exp.dump_tree(mat.node_tree), "graph": member}

    def material_key(mat, entry):
        """Materials identical in every node, link and value share one Unreal material."""
        if mat.name not in canon_of:
            sig = mat_exp.signature(mat, entry)
            if sig not in canonical:
                canonical[sig] = mat.name
            canon_of[mat.name] = canonical[sig]
        return canon_of[mat.name]

    def register(key, entry, raw_name):
        """Give a manifest material its Unreal Material Instance name."""
        if key not in materials:
            entry["asset_name"] = names.make("MI_", re.sub(r'\.\d{3}$', '', raw_name))
            materials[key] = entry
        return materials[key]["asset_name"]

    def stand_in(slot_name):
        """A material datablock named `slot_name` for one FBX slot. Every slot of a mesh gets its own,
        so the FBX exporter can't merge two slots that use the same material."""
        if slot_name not in stand_ins:
            mat = bpy.data.materials.new(slot_name)
            stand_ins[slot_name] = mat      # its real name may differ if the name was taken
        return stand_ins[slot_name]

    def assign_slots(obj, mesh, tmp, slots, asset):
        """Material slots of one exported mesh: bake what needs baking, give every slot a stand-in
        material named after its Unreal Material Instance. Returns (slot keys, slot names, baked)."""
        entries = [resolve(m) if m is not None else None for m in slots]
        variants = [None] * len(slots)
        if bake_on and any(e is not None and baker.needs_bake(e) for e in entries):
            stems = [f"{m.name}_{asset[3:]}" if m is not None else "" for m in slots]
            yield 0.75 * len(meshes) / mesh_total, f"Baking materials of {obj.name}"
            with context.temp_override(scene=work, view_layer=work.view_layers[0]):
                variants, new_tex, ok = baker.bake_mesh(context, tmp, slots, entries, stems, tex_dir,
                                                        resolution, names, report)
            baked_textures.update(new_tex)
            if ok:
                _first_uv(mesh, baker.BAKE_UV)
        if not any(v is not None for v in variants):
            _first_uv(mesh)
        # One stand-in material per slot, named after the Unreal Material Instance it gets.
        # A material used in two slots gives two stand-ins (MI_X, MI_X__slot2) so both slots
        # survive the FBX export; both point to the same Unreal material.
        repeats = {}
        for m in slots:
            if m is not None:
                repeats[m.name] = repeats.get(m.name, 0) + 1
        slot_keys, slot_names, seen = [], [], {}
        for i, m in enumerate(slots):
            if m is None:
                mat_key = "__empty__"
                mi_name = register(mat_key, empty_entry(), "EmptySlot")
            elif variants[i] is not None:
                mat_key = f"{material_key(m, entries[i])}@{asset}"
                if repeats[m.name] > 1:
                    mat_key += f"#{i}"      # each slot was baked on its own
                mi_name = register(mat_key, variants[i], f"{m.name}_{asset[3:]}")
            else:
                mat_key = material_key(m, entries[i])
                mi_name = register(mat_key, base_entries[mat_key], mat_key)
            n = seen[mi_name] = seen.get(mi_name, 0) + 1
            stand = stand_in(mi_name if n == 1 else f"{mi_name}__slot{n}")
            if i < len(mesh.materials):
                mesh.materials[i] = stand
            else:                   # a mesh with no slots at all gets one neutral slot
                mesh.materials.append(stand)
            slot_keys.append(mat_key)
            slot_names.append(stand.name)
        return slot_keys, slot_names, any(v is not None for v in variants)

    characters, char_places, temp_actions = {}, [], []
    export_anims = bool(getattr(settings, "export_animations", True))

    def drive(gen, text, start_frac, span):
        """Run a skeletal.sample generator, yielding progress; returns its result."""
        i = 0
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                return stop.value
            i += 1
            if i % 10 == 0:
                yield start_frac + span * min(1.0, i / 1000.0), f"{text}: frame {i}"

    def anim_entry(arm, tmp_arm, bones, label, char_dir, frame_start):
        n = len(next(iter(bones.values()))) if bones else 0
        asset = names.make("A_", f"{arm.name}_{label}")
        act = skeletal.baked_action(tmp_arm, bones, asset)
        temp_actions.append(act)
        path = os.path.join(char_dir, asset + ".fbx")
        skeletal.export_fbx(context, work, [tmp_arm], tmp_arm, path, animation=True, frame_end=n - 1)
        tmp_arm.animation_data.action = None
        return {"asset_name": asset, "file": "characters/" + asset + ".fbx", "sha1": _sha1(path),
                "frames": n, "frame_start": frame_start, "fps": frame_rate(scene.render), "source": label}

    def motion_of(world):
        loc, fwd, up = [], [], []
        for m in world:
            t, r = m.translation, m.to_3x3().normalized()
            x, z = r.col[0], r.col[2]
            loc.append([round(t.x * unit, 4), round(-t.y * unit, 4), round(t.z * unit, 4)])
            fwd.append([round(x.x, 7), round(-x.y, 7), round(x.z, 7)])
            up.append([round(z.x, 7), round(-z.y, 7), round(z.z, 7)])
        return {"frame_start": scene.frame_start, "frame_end": scene.frame_end, "fps": frame_rate(scene.render),
                "location": loc, "forward": fwd, "up": up}

    def export_characters():
        """Each armature with skinned meshes -> one skeletal FBX (rest pose, at the origin) plus one
        animation FBX per baked animation (the scene timeline, and every action of the rig)."""
        out, places = {}, []
        char_dir = os.path.join(out_dir, "characters")
        os.makedirs(char_dir, exist_ok=True)
        for ci, (aname, c) in enumerate(sorted(chars.items())):
            arm = c["arm"]
            yield 0.75, f"Character {ci + 1} of {len(chars)}: {aname}"
            tmp_arm = skeletal.temp_armature(arm, work)
            temp_objs.append(tmp_arm)
            asset = names.make("SK_", aname)
            inv = arm.matrix_world.inverted()
            parts, slot_keys, slot_names, slot_faces, baked_any = [], [], [], [], False
            lo, hi = [1e30] * 3, [-1e30] * 3
            for p in sorted(c["meshes"], key=lambda p: p["name"]):
                obj = p["obj"]
                mesh = skeletal.rest_mesh(context, obj, arm)
                if mesh is None or len(mesh.polygons) == 0:
                    report.warn(f"'{obj.name}' has no faces; skipped")
                    continue
                temp_meshes.append(mesh)
                slots = _fix_slots(obj, mesh)
                if keep_normals:
                    triangulate_keep_normals(mesh)
                tmp = bpy.data.objects.new(obj.name, mesh)
                work.collection.objects.link(tmp)
                temp_objs.append(tmp)
                if len(tmp.vertex_groups) == 0:
                    for vg in obj.vertex_groups:
                        tmp.vertex_groups.new(name=vg.name)
                tmp.parent = tmp_arm
                tmp.matrix_world = inv @ obj.matrix_world
                mod = tmp.modifiers.new("Armature", 'ARMATURE')
                mod.object = tmp_arm
                keys, snames, baked = yield from assign_slots(obj, mesh, tmp, slots, asset)
                baked_any = baked_any or baked
                fidx = np.empty(len(mesh.polygons), dtype=np.int32)
                mesh.polygons.foreach_get("material_index", fidx)
                faces = np.bincount(fidx, minlength=len(snames))[:len(snames)].tolist()
                for k, sn, nf in zip(keys, snames, faces):
                    if sn in slot_names:
                        slot_faces[slot_names.index(sn)] += nf
                    else:
                        slot_keys.append(k)
                        slot_names.append(sn)
                        slot_faces.append(nf)
                m2a = tmp.matrix_world
                for v in mesh.vertices:
                    w = m2a @ v.co
                    for i in range(3):
                        lo[i], hi[i] = min(lo[i], w[i]), max(hi[i], w[i])
                parts.append(tmp)
            if not parts:
                continue
            path = os.path.join(char_dir, asset + ".fbx")
            yield 0.78, f"Character {aname}: skeletal mesh"
            skeletal.export_fbx(context, work, [tmp_arm] + parts, tmp_arm, path)
            entry = {"asset_name": asset, "skeleton": asset[3:] + "_Skeleton", "file": "characters/" + asset + ".fbx",
                     "sha1": _sha1(path), "armature": aname, "material_slots": slot_keys, "slot_names": slot_names,
                     "slot_faces": slot_faces, "baked": baked_any, "custom_normals": keep_normals,
                     "bones": [b.name for b in arm.data.bones if b.use_deform],
                     "meshes": [p.name for p in parts], "bounds_min": lo, "bounds_max": hi,
                     "animations": []}
            for p in parts:
                bpy.data.objects.remove(p, do_unlink=True)
                temp_objs.remove(p)
            scene_anim, motion = None, None
            library = [a for a in skeletal.actions_for(arm) if a not in temp_actions] if export_anims else []
            if not asset_mode and (skeletal.is_animated(arm) or _chain_moves(arm)):
                frames = list(range(scene.frame_start, scene.frame_end + 1))
                data = c.get("scene_sample") or (yield from drive(
                    skeletal.sample(context, scene, arm, frames), f"Character {aname}: scene", 0.79, 0.02))
                if skeletal.poses_change(data["bones"]):
                    a = anim_entry(arm, tmp_arm, data["bones"], "Scene", char_dir, scene.frame_start)
                    entry["animations"].append(a)
                    scene_anim = a["asset_name"]
                if skeletal.moves(data["world"]):
                    motion = motion_of(data["world"])
            if library:
                for act in library:
                    first, last = (int(round(v)) for v in act.frame_range)
                    restore = skeletal._assign_action(arm, act)
                    try:
                        data = yield from drive(skeletal.sample(context, scene, arm, list(range(first, last + 1))),
                                                f"Character {aname}: action {act.name}", 0.81, 0.02)
                    finally:
                        restore()
                    entry["animations"].append(anim_entry(arm, tmp_arm, data["bones"], act.name, char_dir, first))
            out[aname] = entry
            places.append({"name": aname, "label": safe_name(aname), "character": aname,
                           "collection": c["collection"], "unreal": to_unreal(arm.matrix_world, unit),
                           "matrix_world": [list(r) for r in arm.matrix_world],
                           "animation": scene_anim, "motion": motion})
        if out:
            n_anim = sum(len(e["animations"]) for e in out.values())
            report.warn(f"{len(out)} character(s) exported as skeletal meshes with {n_anim} animation(s) "
                        f"(Characters: {char_mode.title()}): " + ", ".join(sorted(out)))
        return out, places

    scatter_list, matcher = [], scatter.Matcher()

    def scatter_entry(sc):
        """Manifest entry of one scatter; the copies themselves are kept in "data" until written."""
        origin = scatter.origin_of(sc.parent)
        parts, slanted = [], 0
        for sname in sorted(sc.sources):
            s = sc.sources[sname]
            if s["place"].get("mesh") is None:
                continue
            groups_, bent = scatter.transforms(s["rows"], origin, unit)
            slanted += bent
            for mirrored, data in groups_:
                parts.append({"mesh": s["place"]["mesh"], "mirrored": mirrored, "count": len(data), "data": data})
        if not parts:
            return None
        total = sum(p["count"] for p in parts)
        label = scatter_label(sc)
        foliage = as_foliage(sc)
        if foliage and any(p["mirrored"] for p in parts):
            foliage = False
            report.warn(f"Scatter '{label}' has mirrored copies, which foliage can't show, so it becomes an "
                        f"instanced actor")
        if slanted:
            report.warn(f"Scatter '{label}': {slanted} of {total} copies are slanted, because '{sc.parent.name}' is "
                        f"scaled unevenly. Unreal gets the closest match; Apply Scale in Blender makes them exact")
        return {"name": f"{sc.parent.name}*{sc.system}", "label": label + "_Scatter", "kind": sc.kind,
                "as": "FOLIAGE" if foliage else "ACTOR", "instancer": sc.parent.name, "collection": sc.collection,
                "unreal": to_unreal(origin, unit), "count": total, "parts": parts,
                "sha1": matcher.key(parts), "blueprint": None}

    try:
        for place in placements:
            obj, matrix = place["obj"], place["matrix"]
            source_only = place.get("source_only")
            original = matrix
            fix = skew.get(place["name"])
            if fix is not None:
                matrix = fix[1]                 # the slant goes into the mesh instead
            kind = hierarchy.node_kind(obj.type, MESH_TYPES)
            node = {"name": place["name"], "parent": place.get("parent"), "kind": kind, "ref": None,
                    "label": safe_name(place["name"]), "collection": place["collection"],
                    "matrix": hierarchy.aim_matrix(matrix) if kind in ("light", "camera") else matrix}
            if kind == "mesh" and not place.get("structural"):
                node["corners"] = [original @ Vector(c) for c in obj.bound_box]
            if not source_only:
                nodes.append(node)
            if place.get("structural"):
                node["kind"] = "empty"
                continue
            if obj.type not in MESH_TYPES:
                if not asset_mode and obj.type in {'LIGHT', 'CAMERA'}:
                    entry = (_light_entry(obj, matrix, unit) if obj.type == 'LIGHT'
                             else _camera_entry(obj, matrix, unit, scene))
                    entry.update(name=place["name"], label=safe_name(place["name"]),
                                 collection=place["collection"])
                    if place["name"] in cam_anim:
                        entry["animation"] = cam_anim[place["name"]]
                    target = lights if obj.type == 'LIGHT' else cameras
                    node["ref"] = len(target)
                    target.append(entry)
                continue
            key = _mesh_key(obj, asset_mode)
            if fix is not None:
                lin = fix[0]
                key += "~" + hashlib.sha1(repr([round(v, 5) + 0.0 for row in lin for v in row]).encode()).hexdigest()[:10]
            if key not in meshes:
                yield 0.75 * len(meshes) / mesh_total, f"Mesh {len(meshes) + 1} of {mesh_total}: {obj.name}"
                mesh, slots = _build_temp_mesh(obj, depsgraph, bake_scale=asset_mode)
                if mesh is None:
                    if obj.name not in instancers:
                        report.warn(f"'{obj.name}' has no faces; skipped")
                    meshes[key] = None
                    continue
                temp_meshes.append(mesh)
                if fix is not None:
                    bake_linear(mesh, fix[0])
                if keep_normals:
                    triangulate_keep_normals(mesh)     # before baking, so bakes use the final triangles
                raw = obj.data.name if key.startswith("data:") else obj.name
                if fix is not None:
                    raw += "_slant"
                asset = names.make("SM_", raw)
                mesh.name = asset
                tmp = bpy.data.objects.new(asset, mesh)
                work.collection.objects.link(tmp)
                temp_objs.append(tmp)
                fbx_path = os.path.join(mesh_dir, asset + ".fbx")
                slot_keys, slot_names, baked_any = yield from assign_slots(obj, mesh, tmp, slots, asset)
                fidx = np.empty(len(mesh.polygons), dtype=np.int32)
                mesh.polygons.foreach_get("material_index", fidx)
                slot_faces = np.bincount(fidx, minlength=len(slot_names))[:len(slot_names)].tolist()
                tangents = _export_fbx(context, work, tmp, fbx_path, keep_normals)
                if keep_normals and not tangents:
                    no_tangents.append(asset)
                bb = [v[:] for v in obj.bound_box]
                meshes[key] = {
                    "asset_name": asset, "file": "meshes/" + asset + ".fbx", "sha1": _sha1(fbx_path),
                    "material_slots": slot_keys,
                    "baked": baked_any,
                    "custom_normals": keep_normals, "tangents": keep_normals and asset not in no_tangents,
                    "slot_names": slot_names,
                    "slot_faces": slot_faces,
                    "vertices": len(mesh.vertices), "polygons": len(mesh.polygons),
                    "bounds_min": [min(c[i] for c in bb) for i in range(3)],
                    "bounds_max": [max(c[i] for c in bb) for i in range(3)],
                    "source": raw,
                }
                bpy.data.objects.remove(tmp, do_unlink=True)
                temp_objs.remove(tmp)
            if meshes[key] is None:
                continue
            if source_only:
                place["mesh"] = key
                continue
            node["ref"] = len(objects)
            objects.append({
                "name": place["name"], "label": safe_name(place["name"]), "type": obj.type, "mesh": key,
                "parent": obj.parent.name if obj.parent else None,
                "collection": place["collection"], "instancer": place["instancer"],
                "matrix_world": [list(r) for r in matrix],
                "unreal": to_unreal(matrix, unit),
                "attach": place.get("attach"),
            })
        if chars:
            characters, char_places = yield from export_characters()
        if not asset_mode:
            yield 0.75, "Scattered copies"
            for sc in scatters:
                entry = scatter_entry(sc)
                if entry is not None:
                    if entry["as"] == "ACTOR":
                        nodes.append(scatter_node(sc, len(scatter_list)))
                    scatter_list.append(entry)
    finally:
        for act in temp_actions:
            bpy.data.actions.remove(act)
        for tmp in temp_objs:
            bpy.data.objects.remove(tmp, do_unlink=True)
        for mesh in temp_meshes:
            bpy.data.meshes.remove(mesh)
        for mat in stand_ins.values():
            bpy.data.materials.remove(mat)
        bpy.data.scenes.remove(work)

    meshes = {k: v for k, v in meshes.items() if v is not None}
    if not meshes and not characters:
        raise ExportError("None of the objects had any geometry to export.")

    used_images = {}        # image name -> set of usages, from the materials that are really exported
    unconvertible = 0
    for key in sorted(materials):
        entry = materials[key]
        for w in entry.get("warnings", []) + entry.get("bake_warnings", []):
            report.warn(f"Material '{entry['name']}': {w}")
        if not rebuild and entry.get("bake_warnings"):
            unconvertible += 1
        gm = entry.get("graph")
        if gm:
            for tname, iname in gm["textures"].items():
                if iname:
                    used_images.setdefault(iname, set()).add("color" if gm["samplers"][tname] == "color" else "data")
        for channel, c in entry["channels"].items():
            refs = [(c.get("texture"), "normal" if channel == "normal" else
                     "color" if channel in ("base_color", "emission_color") else "data")]
            if c.get("ao"):
                refs.append((c["ao"]["texture"], "data"))
            for tex, usage in refs:
                if tex and tex["image"] not in baked_textures:
                    used_images.setdefault(tex["image"], set()).add("alpha" if tex["channel"] == "a" else usage)
        for k in [k for k in entry if k.startswith("_")]:
            del entry[k]

    textures, by_source, jobs = dict(baked_textures), {}, []
    tex_total = max(1, len(used_images))
    for ti, iname in enumerate(sorted(used_images)):
        yield 0.75 + 0.1 * ti / tex_total, f"Texture {ti + 1} of {tex_total}"
        info = mat_exp.images.get(iname)
        if info is None:
            continue
        info = dict(info, usage=used_images[iname])
        img = info["image"]
        # Image.001 / Image.002 copies of one file become a single Unreal texture.
        source = None
        if img.source == 'FILE' and not img.packed_file and not img.is_dirty and img.filepath_raw:
            source = (os.path.normpath(bpy.path.abspath(img.filepath_raw, library=img.library)),
                      img.colorspace_settings.name)
        if source in by_source:
            shared = textures[by_source[source]]
            shared["usage"] = sorted(set(shared["usage"]) | info["usage"])
            shared["normal_directx"] = shared["normal_directx"] or bool(info.get("directx"))
            textures[iname] = shared
            continue
        clean = re.sub(r'\.\d{3}$', '', iname)
        clean = re.sub(r'\.(png|jpe?g|tga|bmp|tiff?|exr|hdr)$', '', clean, flags=re.IGNORECASE)
        asset = names.make("T_", clean)
        fname, job = _export_image(img, tex_dir, asset, report)
        if fname is None:
            continue
        jobs.append((iname, job, os.path.join(tex_dir, fname)))
        textures[iname] = {
            "asset_name": asset, "file": "textures/" + fname, "sha1": None,
            "colorspace": img.colorspace_settings.name, "is_data": bool(img.colorspace_settings.is_data),
            "is_float": bool(img.is_float), "usage": sorted(info["usage"]), "size": list(img.size),
            "alpha_mode": img.alpha_mode, "normal_directx": bool(info.get("directx")),
        }
        if source:
            by_source[source] = iname

    if jobs:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            futures = [(iname, pool.submit(_copy_and_hash, job, path)) for iname, job, path in jobs]
            for done, (iname, fut) in enumerate(futures):
                while not fut.done():
                    yield 0.85 + 0.1 * done / len(futures), f"Copying textures ({done} of {len(futures)})"
                    time.sleep(0.02)
                try:
                    textures[iname]["sha1"] = fut.result()
                except OSError as exc:
                    report.warn(f"Could not copy texture '{iname}': {exc}")
                    del textures[iname]
        for iname, t in list(textures.items()):      # shared entries point at a dropped texture
            if t.get("sha1") is None and not t.get("baked"):
                del textures[iname]

    yield 0.95, "World, groups and manifest"
    if no_tangents:
        shown = ", ".join(no_tangents[:5]) + (f" and {len(no_tangents) - 5} more" if len(no_tangents) > 5 else "")
        report.warn(f"{len(no_tangents)} mesh(es) have no UV map, so no tangents were exported for them "
                    f"(Unreal computes their own): {shown}")
    if cam_anim:
        frames = scene.frame_end - scene.frame_start + 1
        report.warn(f"{len(cam_anim)} animated camera(s) kept with every frame ({scene.frame_start}-"
                    f"{scene.frame_end}, {frames} frames) -> Level Sequence in Unreal: " + ", ".join(sorted(cam_anim)))
    world = {"type": "none"} if asset_mode else _export_world(scene, out_dir, names, report)
    groups = {"mode": "AS_IS", "units": [], "blueprints": {}}
    if group_mode != 'AS_IS':
        groups = hierarchy.build(nodes, objects, lights, cameras, to_unreal, unit, group_mode,
                                 getattr(settings, "instance_repeats", True), names, report, group_by, pivots,
                                 scatters=scatter_list)
        inside = sum(1 for o in objects if o.get("unit") is not None)
        outside = [o for o in objects if o.get("unit") is None]
        scene_coll = sum(1 for o in outside if not o.get("collection"))
        report.warn(f"Placement: {inside} piece(s) inside groups/Blueprints, {len(outside)} on their own"
                    + (f" ({scene_coll} directly in Scene Collection -> folder 'Scene Collection')" if scene_coll else "")
                    + (f"; {sum(1 for p in placements if p['name'] in skew)} slanted piece(s) kept exact by "
                       f"baking the slant into {sum(1 for k, v in meshes.items() if v and '~' in k)} mesh copy(ies)"
                       if skew else ""))
    elif skew:
        report.warn(f"{len(skew)} slanted piece(s) kept exact by baking the slant into "
                    f"{sum(1 for k, v in meshes.items() if v and '~' in k)} mesh copy(ies)")
    shared = {}                 # equal scatters share one Blueprint
    for i, e in enumerate(scatter_list):
        in_blueprint = group_mode == 'BLUEPRINT' and e.get("unit") is not None
        if not in_blueprint:
            if e["sha1"] not in shared:
                shared[e["sha1"]] = names.make("BP_", e["label"])
            e["blueprint"] = shared[e["sha1"]]
        if e["as"] == "FOLIAGE":
            for p in e["parts"]:
                p["foliage"] = names.make("FT_", f"{e['label'][:-8]}_{meshes[p['mesh']]['asset_name'][3:]}")
        e["file"] = f"scatter/{i:03d}_{e['label']}.bin"
        scatter.write(os.path.join(out_dir, *e["file"].split("/")), e["parts"])
    if scatter_list:
        def line(e):
            n = len({p["mesh"] for p in e["parts"]})
            how = "foliage" if e["as"] == "FOLIAGE" else "instanced"
            return f"{e['label'][:-8]}: {e['count']:,} copies of {n} mesh{'es' if n != 1 else ''} ({how})"
        report.warn(f"{len(scatter_list)} scatter(s), copies stay copies: " + "; ".join(line(e) for e in scatter_list[:12])
                    + (" ..." if len(scatter_list) > 12 else ""))
    elif scatters and asset_mode:
        report.warn(f"Assets mode: {len(scatters)} scatter(s) export only the meshes they scatter, once each. "
                    f"Use Scene mode for the copies")
    if unconvertible:
        report.warn(f"{unconvertible} material(s) use nodes the Convert mode can't follow"
                    f" ({'baked' if bake_on else 'plain placeholder values used'}). Set Materials to "
                    f"'Rebuild Node Graphs' to rebuild them as real Unreal materials.")
    if rebuild:
        used_fams = {e["graph"]["family"] for e in materials.values() if e.get("graph")}
        families = {k: v for k, v in families.items() if k in used_fams}
        n_inst = sum(1 for e in materials.values() if e.get("graph"))
        sizes = sorted((len(f["members"]) for f in families.values()), reverse=True)
        report.warn(f"Materials rebuilt from nodes: {n_inst} instance(s) of {len(families)} base material(s) "
                    f"({' + '.join(str(x) for x in sizes[:8])}{' + ...' if len(sizes) > 8 else ''})"
                    + (f", {len(functions)} Material Function(s)" if functions else ""))
        for fam in families.values():
            for note in fam.get("notes", []):
                report.warn(f"{fam['name']}: {note}")
        fell = sorted((n, why) for n, why in graph_failed.items() if n in base_entries)
        if fell:
            how = "baked" if bake_on else "converted with placeholders"
            report.warn(f"{len(fell)} material(s) {how} instead of rebuilt: "
                        + "; ".join(f"{n} ({why})" for n, why in fell[:12]) + (" ..." if len(fell) > 12 else ""))
    soft = sorted(e["name"] for e in materials.values() if e["blend_mode"] in ("translucent", "dithered")
                  and alpha._kinds.get(e["name"]) == 'soft'
                  and getattr(bpy.data.materials.get(e["name"]), "surface_render_method", "") == 'DITHERED')
    if soft:
        kind = "Dithered Mask" if alpha.soft_blend == "dithered" else "Translucent"
        report.warn(f"{len(soft)} material(s) with in-between alpha values become {kind} in Unreal (Soft Alpha): "
                    + ", ".join(soft[:12]) + (" ..." if len(soft) > 12 else ""))
    r = scene.render

    manifest = {
        "format": "blender_bridge", "version": FORMAT_VERSION,
        "generator": {"blender": bpy.app.version_string, "addon": ADDON_VERSION},
        "exported": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": settings.mode, "name": name,
        "bake": {"enabled": bake_on, "resolution": resolution},
        "custom_normals": keep_normals,
        "unreal_root": content_path(settings.unreal_root) + "/" + name,
        "source_blend": bpy.data.filepath,
        "units": {"scale_length": scene.unit_settings.scale_length, "to_unreal": unit},
        "textures": textures, "materials": materials, "node_groups": mat_exp.node_groups,
        "meshes": meshes, "objects": objects, "scatters": scatter_list, "lights": lights, "cameras": cameras, "world": world,
        "characters": characters, "character_placements": char_places,
        "control_rig": getattr(settings, "control_rig", 'NONE'),
        "hierarchy": groups,
        "graphs": {"families": families, "functions": functions} if rebuild else None,
        "render": {"resolution": [r.resolution_x, r.resolution_y], "fps": r.fps / r.fps_base,
                   "frame_rate": frame_rate(r), "frame_start": scene.frame_start, "frame_end": scene.frame_end},
        "warnings": report.warnings,
    }
    manifest_path = os.path.join(out_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1, default=str)

    try:
        os.makedirs(os.path.dirname(POINTER_FILE), exist_ok=True)
        with open(POINTER_FILE, "w", encoding="utf-8") as f:
            json.dump({"manifest": manifest_path, "exported": manifest["exported"]}, f)
    except OSError as exc:
        report.warn(f"Could not write {POINTER_FILE}: {exc}")

    report.summary = (f"{len(meshes)} meshes, " + (f"{len(characters)} characters, " if characters else "")
                      + f"{len(materials)} materials, "
                      f"{len({t['asset_name'] for t in textures.values()})} textures, "
                      f"{len(objects)} objects"
                      + (f", {sum(1 for m in meshes.values() if m.get('baked'))} baked" if baked_textures else "")
                      + (f", {len(lights)} lights, {len(cameras)} cameras" if not asset_mode else "")
                      + (f", {len(groups['units'])} groups" if group_mode == 'GROUPED' else "")
                      + (f", {len(groups['units'])} groups as {len(groups['blueprints'])} Blueprints"
                         if group_mode == 'BLUEPRINT' else "")
                      + f" in {time.time() - t0:.1f}s")
    result["manifest"], result["report"] = manifest_path, report
    yield 1.0, "Done"
