"""Imports a manifest.json written by the Blender 'Unreal Bridge' addon."""
import json
import math
import os
import re

import unreal

from . import blueprints, characters, controlrig, graphs, masters, scatter, sequence
from .util import Log, asset_tools, exists, get_prop, load, set_prop

POINTER_FILE = os.path.join(os.path.expanduser("~"), ".config", "blender_bridge", "last_export.json")
OVERVIEW_MAP = "/Game/BlenderBridge/Maps/BB_AssetOverview"
TEMPLATE_MAP = "/Engine/Maps/Templates/Template_Default"
TAG = "BlenderBridge"
SUPPORTED_VERSION = 4
mel = unreal.MaterialEditingLibrary
CHANNEL_MASK = {"r": (1, 0, 0, 0), "g": (0, 1, 0, 0), "b": (0, 0, 1, 0), "a": (0, 0, 0, 1), "rgb": (1, 0, 0, 0)}


# --------------------------------------------------------------------------- entry points
def import_latest():
    """Menu entry: import whatever Blender exported last."""
    if not os.path.isfile(POINTER_FILE):
        _dialog("Nothing to import", f"No export found.\nExport from Blender first.\n\n(looked for {POINTER_FILE})")
        return
    with open(POINTER_FILE, encoding="utf-8") as f:
        path = json.load(f).get("manifest", "")
    import_manifest(path)


def import_manifest(manifest_path, options=None):
    """Import one export. manifest_path = .../<name>/manifest.json
    options = None: Quick Import - everything is rebuilt from Blender (as it always was).
    options = dict from Advanced Import (see plan.options_from_plan):
      meshes {skip}, materials {skip, choice}, lights {skip}, cameras {skip},
      camera_anim {skip, choice}, scatters {skip, choice}, world {skip}, delete [asset paths]"""
    log = Log()
    if not os.path.isfile(manifest_path):
        _dialog("Import failed", f"Manifest not found:\n{manifest_path}")
        return
    with open(manifest_path, encoding="utf-8") as f:
        man = json.load(f)
    if man.get("format") != "blender_bridge":
        _dialog("Import failed", "That file is not a Blender Bridge manifest.")
        return
    if man.get("version", 0) > SUPPORTED_VERSION:
        log.warn(f"manifest version {man.get('version')} is newer than this plugin understands")

    # Switching maps discards unsaved work, so offer to save first.
    if not unreal.EditorLoadingAndSavingUtils.save_dirty_packages_with_dialog(True, True):
        log.info("import cancelled")
        return

    base_dir = os.path.dirname(manifest_path)
    root = man["unreal_root"].rstrip("/")
    steps = len(man["textures"]) + len(man["materials"]) + len(man["meshes"]) + len(man.get("characters") or {}) + 2
    opts = options or {}
    # Unreal shows a notification pop-up for every imported file, and on Linux each one is its
    # own window. Hundreds of them in a minute overload KDE Plasma's taskbar until it crashes,
    # so pop-ups stay off while we import and go back to how they were afterwards.
    quiet = _Quiet(log)
    try:
        with unreal.ScopedSlowTask(steps, "Importing from Blender...") as task:
            task.make_dialog(True)
            needed = None
            if options is not None:     # only the textures of materials that are built from Blender
                mo = opts.get("materials", {})
                needed = set()
                for key, entry in man["materials"].items():
                    if key not in mo.get("skip", set()) and mo.get("choice", {}).get(key, "blender") != "unreal":
                        needed |= material_images(entry)
            tex_assets = _import_textures(man, base_dir, root + "/Textures", log, task, needed)
            bases = {}
            if (man.get("graphs") or {}).get("families"):
                task.enter_progress_frame(0, "Base materials from Blender node setups")
                bases = graphs.build_families(man, tex_assets, log, task)
            mat_assets = _build_materials(man, root + "/Materials", tex_assets, log, task, opts.get("materials"), bases)
            mesh_assets = _import_meshes(man, base_dir, root + "/Meshes", mat_assets, log, task,
                                         opts.get("meshes", {}).get("skip", set()))
            char_assets = {}
            if man.get("characters"):
                try:
                    char_assets = characters.import_characters(man, base_dir, root + "/Characters", mat_assets,
                                                               log, task, _unchanged, _stamp, _norm)
                except Exception as exc:
                    log.warn(f"characters failed: {exc}")
            man["_char_assets"] = char_assets
            if char_assets and man.get("control_rig") == "FK":
                for cname, a in char_assets.items():
                    folder = a["mesh"].get_path_name().rsplit("/", 1)[0]
                    a["control_rig"] = controlrig.build_rig(a["mesh"], folder, "CR_" + a["info"]["asset_name"][3:], log)
            unreal.EditorAssetLibrary.save_directory(root, only_if_is_dirty=True, recursive=True)
            unreal.EditorAssetLibrary.save_directory(masters.MASTER_DIR, only_if_is_dirty=True, recursive=True)
            task.enter_progress_frame(1, "Placing actors")
            if man.get("mode") == "SCENE":
                placed = _place_scene(man, base_dir, root, mesh_assets, log, options)
            else:
                placed = _place_overview(man, mesh_assets, log)
            if opts.get("delete"):
                _delete_assets(opts["delete"], log)
            task.enter_progress_frame(1, "Saving")
            unreal.EditorAssetLibrary.save_directory(root, only_if_is_dirty=True, recursive=True)
            unreal.get_editor_subsystem(unreal.LevelEditorSubsystem).save_current_level()
    finally:
        quiet.restore()

    summary = (f"{len(mesh_assets)} meshes, {len(mat_assets)} materials, {len(tex_assets)} textures, "
               f"{placed} actors placed.\nAssets: {root}")
    for w in man.get("warnings", []):
        log.info("Blender warning: " + w)
    for note in log.notes:
        summary += "\n" + note
    if log.warnings:
        shown = "\n".join("- " + w for w in log.warnings[:15])
        more = f"\n... and {len(log.warnings) - 15} more (see Output Log)" if len(log.warnings) > 15 else ""
        summary += f"\n\n{len(log.warnings)} warnings:\n{shown}{more}"
    log.info(summary.replace("\n", " | "))
    _dialog("Blender import finished", summary)


class _Quiet:
    """Turns Unreal's notification pop-ups off for the import, then restores the old setting."""
    CVAR = "Slate.bAllowNotifications"

    def __init__(self, log):
        self.log, self.old = log, None
        try:
            old = str(unreal.SystemLibrary.get_console_variable_string_value(self.CVAR) or "").strip()
        except Exception:
            old = ""
        if old in ("", "0", "false", "False"):
            return          # setting missing in this engine, or the user already has pop-ups off
        self.old = old
        self._set("0")

    def _set(self, value):
        try:
            unreal.SystemLibrary.execute_console_command(None, f"{self.CVAR} {value}")
        except Exception as exc:
            self.log.warn(f"could not change {self.CVAR}: {exc}")

    def restore(self):
        if self.old is not None:
            self._set(self.old)
            self.old = None


def _dialog(title, message):
    unreal.log("[BlenderBridge] " + message.replace("\n", " | "))
    try:
        unreal.EditorDialog.show_message(title, message, unreal.AppMsgType.OK)
    except Exception:
        pass


# --------------------------------------------------------------------------- textures
HASH_TAG = "BlenderBridgeHash"


HASH_SALT = "3:"   # bump to force every asset to be re-imported once after an importer fix


def _unchanged(asset, sha1):
    try:
        return bool(sha1) and asset is not None and \
            str(unreal.EditorAssetLibrary.get_metadata_tag(asset, HASH_TAG)) == HASH_SALT + sha1
    except Exception:
        return False


def _stamp(asset, sha1):
    try:
        if sha1:
            unreal.EditorAssetLibrary.set_metadata_tag(asset, HASH_TAG, HASH_SALT + sha1)
    except Exception:
        pass


def _texture_class(info):
    usage = set(info.get("usage", []))
    if "normal" in usage:
        return "normal"
    if info.get("is_float"):
        return "hdr"
    if "color" in usage:
        return "color"
    if "data" in usage or "alpha" in usage:     # an alpha channel on its own is never sRGB
        return "data"
    return "data" if info.get("is_data") or info.get("colorspace") == "Non-Color" else "color"


def _apply_texture_settings(tex, key, info, cls, log):
    """Set everything in ONE call and only if needed: every change re-encodes the texture."""
    want = {}
    if cls == "normal":
        want = {"srgb": False, "compression_settings": unreal.TextureCompressionSettings.TC_NORMALMAP,
                # Blender normals are OpenGL style; a map Blender was already converting is left alone.
                "flip_green_channel": not info.get("normal_directx", False)}
        if set(info.get("usage", [])) - {"normal", "alpha"}:
            log.warn(f"texture '{key}' is used as a normal map and as something else; only the normal use works")
    elif cls == "data":
        want = {"srgb": False}
    elif cls == "color":
        want = {"srgb": True}
        if info.get("colorspace") not in ("sRGB", None):
            log.warn(f"texture '{key}' is '{info.get('colorspace')}' in Blender but used as colour; treated as sRGB")
    # One property at a time and only when it differs: each change re-encodes the texture.
    # (Setting several at once with set_editor_properties left textures with no mips.)
    for k, v in want.items():
        if get_prop(tex, k) != v:
            set_prop(tex, k, v, log)


def _import_textures(man, base_dir, dest, log, task, needed=None):
    """Returns {image key: (Texture2D, class)}. Several keys may share one texture.
    needed: image keys to bring in from Blender (None = all); the others are used as they are."""
    unique = {}
    for key, info in man["textures"].items():
        if needed is not None and key not in needed:
            continue
        unique.setdefault(info["asset_name"], (key, info))
    assets, tasks, skipped, refused, failed = {}, [], 0, [], []
    for name, (key, info) in unique.items():
        existing = load(f"{dest}/{name}")
        if _unchanged(existing, info.get("sha1")):
            assets[name] = existing
            skipped += 1
            continue
        src = os.path.join(base_dir, info["file"])
        if not os.path.isfile(src):
            log.warn(f"texture file missing: {info['file']}")
            continue
        why = unreadable_texture(src)
        if why:
            refused.append((os.path.basename(src), why))
            continue
        t = unreal.AssetImportTask()
        t.filename, t.destination_path, t.destination_name = src, dest, name
        t.automated, t.replace_existing, t.save = True, True, False
        tasks.append(t)
    task.enter_progress_frame(len(man["textures"]), f"Importing {len(tasks)} textures ({skipped} unchanged)")
    if tasks:
        asset_tools().import_asset_tasks(tasks)
    for t in tasks:
        tex = load(f"{dest}/{t.destination_name}")
        if tex is None:
            failed.append(os.path.basename(t.filename))
            continue
        assets[t.destination_name] = tex
    # One line each, not one per texture: a long run of failures used to mean a long run of warnings.
    if refused:
        reasons = sorted({why for _, why in refused})
        log.warn(f"{len(refused)} texture(s) skipped because Unreal can't read them ({'; '.join(reasons)}): "
                 + ", ".join(n for n, _ in refused[:8]) + (" ..." if len(refused) > 8 else "")
                 + ". Export again with Blender Bridge 0.18.1 or newer, which writes these as PNG.")
    if failed:
        log.warn(f"{len(failed)} texture(s) did not import (details in the Output Log): "
                 + ", ".join(failed[:8]) + (" ..." if len(failed) > 8 else ""))
    out = {}
    for name, (key, info) in unique.items():
        tex = assets.get(name)
        if tex is None:
            continue
        _apply_texture_settings(tex, key, info, _texture_class(info), log)
        _stamp(tex, info.get("sha1"))
    for key, info in man["textures"].items():
        tex = assets.get(info["asset_name"])
        if tex is None and needed is not None:
            tex = load(f"{dest}/{info['asset_name']}")
        if tex is not None:
            out[key] = (tex, _texture_class(info))
    log.info(f"textures: {len(tasks)} imported, {skipped} unchanged")
    return out


READABLE_EXT = {".png", ".jpg", ".jpeg", ".tga", ".bmp", ".tif", ".tiff", ".exr", ".hdr", ".psd", ".dds"}


def unreadable_texture(path):
    """Why Unreal's importer would refuse this file (None if it should be fine). Checked before the
    import, because every refused file makes Unreal pile up error pop-ups."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in READABLE_EXT:
        return f"{ext} files"
    if ext != ".dds":
        return None
    try:
        with open(path, "rb") as f:
            head = f.read(148)
    except OSError:
        return "file can't be read"
    if len(head) < 128 or head[:4] != b"DDS ":
        return "not a valid .dds"
    import struct
    height, width = struct.unpack_from("<II", head, 12)
    mips = struct.unpack_from("<I", head, 28)[0]
    fourcc = head[84:88]
    if fourcc == b"DX10" and len(head) >= 148:
        dxgi = struct.unpack_from("<I", head, 128)[0]
        if dxgi in (94, 95, 96, 97, 98, 99):           # BC6H / BC7
            return "BC6H/BC7 .dds"
    full = int(math.floor(math.log2(max(width, height, 1)))) + 1
    if mips not in (0, 1, full):
        return ".dds with a partial mipmap chain"
    return None


# --------------------------------------------------------------------------- materials
def _color(v, default=(0.8, 0.8, 0.8, 1.0)):
    if not isinstance(v, (list, tuple)) or len(v) < 3:
        v = default
    return unreal.LinearColor(float(v[0]), float(v[1]), float(v[2]), float(v[3]) if len(v) > 3 else 1.0)


def _num(v, default=0.0):
    return float(v) if isinstance(v, (int, float)) else default


def _switch(mi, name, value, log):
    fn = getattr(mel, "set_material_instance_static_switch_parameter_value", None)
    if fn is None:
        log.warn("this engine version cannot set static switches from Python; textures will not show")
        return
    fn(mi, name, bool(value))


SWITCHES = ("UseBaseColorTex", "UseColorAdjust", "UseAOTex", "UseMetallicTex", "UseRoughnessTex",
            "UseNormalTex", "UseEmissiveTex", "UseAlphaTex", "AlphaFromBaseColorTex", "GlassFresnel")
MI_TAG = "BlenderBridgeMI"      # the parameters the import wrote last time (to spot edits made in Unreal)


def _pkg(obj):
    """'/Game/A/T_x.T_x' -> '/Game/A/T_x'"""
    return str(obj.get_path_name()).split(".")[0] if obj is not None else None


def _r(v):
    v = round(float(v), 4)
    return 0.0 if v == 0 else v


def normalize_params(params):
    """Same rounding for parameters built here and parameters read back from Unreal."""
    out = {}
    for k, v in params.items():
        if k.startswith("S:"):
            out[k] = _r(v)
        elif k.startswith("V:"):
            out[k] = [_r(x) for x in v]
        else:
            out[k] = v
    return out


def texture_lookup(man, dest):
    """image key -> (asset path, class) for every texture of the export (as it will be imported)."""
    return {key: (f"{dest}/{info['asset_name']}", _texture_class(info)) for key, info in man["textures"].items()}


def material_images(entry):
    """Image keys a material uses."""
    if entry.get("graph"):
        return {i for i in entry["graph"].get("textures", {}).values() if i}
    keys = set()
    for c in (entry.get("channels") or {}).values():
        if not isinstance(c, dict):
            continue
        t = c.get("texture")
        if isinstance(t, dict) and t.get("image"):
            keys.add(t["image"])
        ao = c.get("ao")
        if isinstance(ao, dict) and isinstance(ao.get("texture"), dict):
            keys.add(ao["texture"].get("image"))
    keys.discard(None)
    return keys


def material_params(key, entry, textures, master_path, log):
    """Every parameter the Blender material asks for, as plain values:
    'parent', 'S:<scalar>', 'V:<vector rgba>', 'T:<texture path>', 'W:<switch on>', 'O:<override>'."""
    kind = entry.get("blend_mode", "opaque")
    p = {"parent": master_path}
    ch = entry.get("channels", {})
    mapping = [None]

    def texture(channel, want):
        c = ch.get(channel) or {}
        t = c.get("texture")
        if not t:
            return None, None
        found = textures.get(t["image"])
        if found is None:
            log.warn(f"material '{key}': texture '{t['image']}' for {channel} was not imported")
            return None, None
        path, cls = found
        if cls != want:
            log.warn(f"material '{key}': texture '{t['image']}' on {channel} is a {cls} texture, "
                     f"expected {want}; plain value used")
            return None, None
        m = t.get("mapping") or {}
        sig = (tuple(m.get("scale", [1, 1])), tuple(m.get("offset", [0, 0])))
        if mapping[0] is None:
            mapping[0] = sig
        elif mapping[0] != sig:
            log.warn(f"material '{key}': textures use different UV mappings; the first one is used for all")
        return path, t

    def scalar(name, v):
        p["S:" + name] = float(v)

    def vector(name, v):
        p["V:" + name] = [float(x) for x in v]

    def color(v, default=(0.8, 0.8, 0.8, 1.0)):
        if not isinstance(v, (list, tuple)) or len(v) < 3:
            v = default
        return [float(v[0]), float(v[1]), float(v[2]), float(v[3]) if len(v) > 3 else 1.0]

    def switch(name):
        p["W:" + name] = True

    # base colour
    base = ch.get("base_color") or {}
    base_tex, _ = texture("base_color", "color")
    if base_tex:
        p["T:BaseColorTex"] = base_tex
        switch("UseBaseColorTex")
        tint = base.get("tint") or [1.0, 1.0, 1.0]
        vector("BaseColor", (tint[0], tint[1], tint[2], 1.0))
        adj = base.get("adjust")
        if adj:
            contrast, bright = _num(adj.get("contrast"), 0.0), _num(adj.get("bright"), 0.0)
            switch("UseColorAdjust")
            scalar("ColorGain", 1.0 + contrast)                 # Blender: max((1+c)*col + (b - c/2), 0)
            scalar("ColorLift", bright - contrast * 0.5)
            scalar("HueShift", _num(adj.get("hue"), 0.5) - 0.5)  # Blender 0.5 = no shift
            scalar("Saturation", _num(adj.get("saturation"), 1.0))
            scalar("ColorValue", _num(adj.get("value"), 1.0))
        ao = base.get("ao")
        if ao:
            found = textures.get(ao["texture"]["image"])
            if found and found[1] == "data":
                p["T:AOTex"] = found[0]
                vector("AOChannel", CHANNEL_MASK.get(ao["texture"]["channel"], (1, 0, 0, 0)))
                scalar("AOStrength", _num(ao.get("strength"), 1.0))
                switch("UseAOTex")
            else:
                log.warn(f"material '{key}': AO texture '{ao['texture']['image']}' could not be used")
    else:
        vector("BaseColor", color(base.get("value")))

    # metallic / roughness
    for channel, param, default in (("metallic", "Metallic", 0.0), ("roughness", "Roughness", 0.5)):
        c = ch.get(channel) or {}
        tex, t = texture(channel, "data")
        if tex:
            p["T:" + param + "Tex"] = tex
            vector(param + "Channel", CHANNEL_MASK.get(t["channel"], (1, 0, 0, 0)))
            switch("Use" + param + "Tex")
            scalar(param, _num(c.get("scale"), 1.0))
            scalar(param + "Invert", 1.0 if c.get("invert") else 0.0)
        else:
            scalar(param, _num(c.get("value"), default))
    if "specular" in ch:
        scalar("Specular", _num(ch["specular"].get("value"), 0.5))

    # normal
    n_tex, _ = texture("normal", "normal")
    if n_tex:
        p["T:NormalTex"] = n_tex
        switch("UseNormalTex")
        scalar("NormalStrength", _num((ch.get("normal") or {}).get("strength"), 1.0))

    # emission
    em = ch.get("emission_color")
    if em:
        strength = _num((ch.get("emission_strength") or {}).get("value"), 1.0)
        em_tex, _ = texture("emission_color", "color")
        if em_tex:
            p["T:EmissiveTex"] = em_tex
            switch("UseEmissiveTex")
        else:
            vector("EmissiveColor", color(em.get("value"), (0, 0, 0, 1)))
        scalar("EmissiveStrength", strength)

    # opacity
    if kind != "opaque":
        alpha = ch.get("alpha") or {}
        a_tex = alpha.get("texture")
        base_t = base.get("texture")
        if a_tex and base_tex and base_t and a_tex["image"] == base_t["image"] and a_tex["channel"] == "a":
            switch("AlphaFromBaseColorTex")
        elif a_tex:
            tex, t = texture("alpha", "data")
            if tex:
                p["T:AlphaTex"] = tex
                vector("AlphaChannel", CHANNEL_MASK.get(t["channel"], (1, 0, 0, 0)))
                switch("UseAlphaTex")
                scalar("Alpha", _num(alpha.get("scale"), 1.0))
                scalar("AlphaInvert", 1.0 if alpha.get("invert") else 0.0)
        else:
            scalar("Alpha", _num(alpha.get("value"), 1.0))

    extra = entry.get("extra") or {}
    transmission = _num(extra.get("Transmission Weight"), 0.0)
    coat = _num(extra.get("Coat Weight"), 0.0)
    sss = _num(extra.get("Subsurface Weight"), 0.0)
    shading = None

    # glass: Glass BSDF, or Principled with transmission
    if kind == "translucent" and (entry.get("shader") == "glass" or transmission > 0.5):
        switch("GlassFresnel")
        scalar("IOR", _num(extra.get("IOR"), 1.45))
        scalar("GlassOpacity", max(0.03, 0.1 + 0.6 * _num((ch.get("roughness") or {}).get("value"), 0.0)))
        if entry.get("shader") == "glass":
            scalar("Metallic", 0.0)
            scalar("Specular", 0.5)

    # clear coat
    if coat > 0.01:
        scalar("Coat", coat)
        scalar("CoatRoughness", _num(extra.get("Coat Roughness"), 0.03))
        shading = "MSM_CLEAR_COAT"

    # subsurface (an approximation: Blender scatters by radius, Unreal by colour + opacity)
    if sss > 0.01 and kind != "translucent":
        radius = extra.get("Subsurface Radius")
        if isinstance(radius, (list, tuple)) and len(radius) >= 3 and max(radius[:3]) > 0:
            top = max(radius[:3])
            vector("SubsurfaceColor", (radius[0] / top, radius[1] / top, radius[2] / top, 1.0))
        scalar("SubsurfaceOpacity", max(0.1, 1.0 - 0.7 * sss))
        if shading:
            log.warn(f"material '{key}': has both clear coat and subsurface; Unreal can only do one, clear coat kept")
        else:
            shading = "MSM_SUBSURFACE"
    if shading:
        p["O:shading_model"] = shading

    # UV mapping (Blender V axis points up, Unreal's points down)
    if mapping[0]:
        (sx, sy), (ox, oy) = mapping[0]
        vector("UVTiling", (sx, sy, 0, 0))
        vector("UVOffset", (ox, 1.0 - sy - oy, 0, 0))

    if entry.get("two_sided"):
        p["O:two_sided"] = True
    return p


def _enum_name(v):
    return getattr(v, "name", None) or str(v).split(".")[-1].split(":")[0].strip("<> ")


def read_params(mi):
    """The parameters an instance has now, in the same form as material_params."""
    out = {"parent": _pkg(get_prop(mi, "parent"))}
    for v in get_prop(mi, "scalar_parameter_values") or []:
        out["S:" + str(v.parameter_info.name)] = float(v.parameter_value)
    for v in get_prop(mi, "vector_parameter_values") or []:
        c = v.parameter_value
        out["V:" + str(v.parameter_info.name)] = [c.r, c.g, c.b, c.a]
    for v in get_prop(mi, "texture_parameter_values") or []:
        if v.parameter_value is not None:
            out["T:" + str(v.parameter_info.name)] = _pkg(v.parameter_value)
    fn = getattr(mel, "get_material_instance_static_switch_parameter_value", None)
    if fn is not None:
        for name in SWITCHES:
            try:
                if fn(mi, name):
                    out["W:" + name] = True
            except Exception:
                pass
    ov = get_prop(mi, "base_property_overrides")
    if ov is not None:
        if get_prop(ov, "override_shading_model"):
            out["O:shading_model"] = _enum_name(get_prop(ov, "shading_model"))
        if get_prop(ov, "override_two_sided") and get_prop(ov, "two_sided"):
            out["O:two_sided"] = True
    return out


def recorded_params(mi):
    try:
        raw = str(unreal.EditorAssetLibrary.get_metadata_tag(mi, MI_TAG) or "")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def merge_params(blender, current, recorded):
    """Blender's values, except the ones changed in Unreal since the last import (compared with
    what was written then; with no record, everything that differs from Blender counts as yours)."""
    base = recorded if recorded is not None else normalize_params(blender)
    now = normalize_params(current)
    out = dict(blender)
    for k in set(now) | set(base):
        if now.get(k) != base.get(k):
            if k in current:
                out[k] = current[k]
            else:
                out.pop(k, None)
    return out


def params_differ(a, b):
    return normalize_params(a) != normalize_params(b)


def apply_params(mi, params, key, log, objects=None):
    """objects: asset path -> already loaded asset (textures, master), to skip a lookup."""
    objects = objects or {}

    def get(path):
        return objects.get(path) or load(path)

    mel.clear_all_material_instance_parameters(mi)
    parent = get(params["parent"]) if params.get("parent") else None
    if parent is not None:
        mel.set_material_instance_parent(mi, parent)
    for k, v in params.items():
        kind, name = k[:2], k[2:]
        try:
            if kind == "S:":
                mel.set_material_instance_scalar_parameter_value(mi, name, float(v))
            elif kind == "V:":
                mel.set_material_instance_vector_parameter_value(mi, name, unreal.LinearColor(*v))
            elif kind == "T:":
                tex = get(v)
                if tex is None:
                    log.warn(f"material '{key}': texture {v} not found")
                    continue
                mel.set_material_instance_texture_parameter_value(mi, name, tex)
            elif kind == "W:":
                _switch(mi, name, bool(v), log)
        except Exception as exc:
            log.warn(f"material '{key}': could not set {name} ({exc})")
    ov = get_prop(mi, "base_property_overrides")
    if ov is not None:
        model = params.get("O:shading_model")
        if model:
            enum = getattr(unreal.MaterialShadingModel, model, None)
            if not (enum is not None and set_prop(ov, "override_shading_model", True) and set_prop(ov, "shading_model", enum)):
                log.warn(f"material '{key}': could not switch the shading model to {model}")
        else:
            set_prop(ov, "override_shading_model", False)
        if params.get("O:two_sided"):
            if not (set_prop(ov, "override_two_sided", True) and set_prop(ov, "two_sided", True)):
                log.warn(f"material '{key}': could not enable two-sided on the instance")
        else:
            set_prop(ov, "override_two_sided", False)
        set_prop(mi, "base_property_overrides", ov)
    mel.update_material_instance(mi)


def _record(mi, params):
    try:
        unreal.EditorAssetLibrary.set_metadata_tag(mi, MI_TAG, json.dumps(normalize_params(params), sort_keys=True))
    except Exception:
        pass


def _build_materials(man, dest, tex_assets, log, task, options=None, bases=None):
    """options: {'skip': set of keys to leave alone, 'choice': {key: 'blender'|'unreal'|'merge'}}.
    None = the Quick Import: every material is rebuilt from Blender.
    bases: family id -> base Material (materials rebuilt from Blender node setups)."""
    bases = bases or {}
    opts = options or {}
    skip, choice = opts.get("skip", set()), opts.get("choice", {})
    # Only textures that really exist are offered, so a missing one falls back to a plain value.
    textures = {k: (_pkg(tex), cls) for k, (tex, cls) in tex_assets.items()}
    objects = {_pkg(tex): tex for tex, _ in tex_assets.values()}
    out = {}
    for key, entry in man["materials"].items():
        task.enter_progress_frame(1, f"Material {entry['asset_name']}")
        path = f"{dest}/{entry['asset_name']}"
        how = choice.get(key, "blender")
        if key in skip or how == "unreal":
            existing = load(path)
            if existing is not None:
                out[key] = existing
            continue
        try:
            if entry.get("graph"):
                master = bases.get(entry["graph"]["family"])
                if master is None:
                    raise RuntimeError("its base material is missing")
                objects[_pkg(master)] = master
                wanted = graphs.instance_params(entry, textures, _pkg(master))
            else:
                master = masters.ensure_master(entry.get("blend_mode", "opaque"), log)
                objects[_pkg(master)] = master
                wanted = material_params(key, entry, textures, _pkg(master), log)
            mi = load(path)
            final = wanted
            if mi is None:
                mi = asset_tools().create_asset(entry["asset_name"], dest, unreal.MaterialInstanceConstant,
                                                unreal.MaterialInstanceConstantFactoryNew())
            elif how == "merge":
                final = merge_params(wanted, read_params(mi), recorded_params(mi))
            apply_params(mi, final, key, log, objects)
            _record(mi, wanted)
            out[key] = mi
        except Exception as exc:
            log.warn(f"material '{key}' could not be built fully ({exc}); a plain grey "
                     f"{entry['asset_name']} is used so the slot still has the right material")
            try:
                out[key] = _plain_instance(entry, dest, log)
            except Exception as exc2:
                log.warn(f"material '{key}' failed completely: {exc2}")
    return out


def _plain_instance(entry, dest, log):
    """Grey instance with the right name: the fallback when a full instance can't be built."""
    mi = load(f"{dest}/{entry['asset_name']}")
    if mi is None:
        mi = asset_tools().create_asset(entry["asset_name"], dest, unreal.MaterialInstanceConstant,
                                        unreal.MaterialInstanceConstantFactoryNew())
    else:
        mel.clear_all_material_instance_parameters(mi)
    mel.set_material_instance_parent(mi, masters.ensure_master("opaque", log))
    mel.set_material_instance_vector_parameter_value(mi, "BaseColor", unreal.LinearColor(0.8, 0.8, 0.8, 1.0))
    mel.update_material_instance(mi)
    return mi


# --------------------------------------------------------------------------- meshes
def _interchange_options(log, custom_normals=False):
    """Pipeline override: static mesh only, no new materials or textures.

    Each material slot in the FBX carries the name of the Material Instance we already built,
    and the search setting lets Interchange assign that existing asset by name. We assign
    them again ourselves afterwards, so this is only a head start."""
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
            set_prop(mesh, "import_static_meshes", True)
            set_prop(mesh, "combine_static_meshes", True)
            set_prop(mesh, "import_skeletal_meshes", False)
        common = get_prop(pipe, "common_meshes_properties")
        force = getattr(getattr(unreal, "InterchangeForceMeshType", None), "IFMT_STATIC_MESH", None)
        if common is not None and force is not None:
            set_prop(common, "force_all_mesh_as_type", force)
        if common is not None:
            # Custom normals: keep the normals and tangents from the FBX exactly as Blender wrote them.
            set_prop(common, "recompute_normals", not custom_normals)
            set_prop(common, "recompute_tangents", not custom_normals)
            set_prop(common, "use_mikk_t_space", True)
            set_prop(common, "compute_weighted_normals", False)
        anim = get_prop(pipe, "animation_pipeline")
        if anim is not None:
            set_prop(anim, "import_animations", False)
        override = unreal.InterchangePipelineStackOverride()
        override.add_pipeline(pipe)
        return override, pipe
    except Exception as exc:
        log.warn(f"Interchange pipeline override unavailable ({exc}); using the engine's default FBX import")
        return None, None


def _check_build_settings(mesh, name, custom_normals, log):
    """After import: make sure Unreal kept (or recomputes) normals and tangents as the export intends.
    Only touches a mesh whose settings differ, since a change makes Unreal rebuild it."""
    sms = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
    try:
        build = sms.get_lod_build_settings(mesh, 0)
    except Exception as exc:
        log.warn(f"could not read the build settings of '{name}': {exc}")
        return
    want = {"recompute_normals": not custom_normals, "recompute_tangents": not custom_normals,
            "use_mikk_t_space": True}
    if custom_normals:
        want["compute_weighted_normals"] = False
    changed = [k for k, v in want.items() if get_prop(build, k) is not None and get_prop(build, k) != v]
    if not changed:
        return
    for k in changed:
        set_prop(build, k, want[k], log)
    try:
        sms.set_lod_build_settings(mesh, 0, build)
        log.info(f"'{name}': corrected build settings ({', '.join(changed)})")
    except Exception as exc:
        log.warn(f"could not correct the build settings of '{name}': {exc}")


def _find_static_mesh(dest, name, task_obj):
    mesh = load(f"{dest}/{name}")
    if isinstance(mesh, unreal.StaticMesh):
        return mesh
    for p in list(getattr(task_obj, "imported_object_paths", []) or []):
        obj = unreal.EditorAssetLibrary.load_asset(str(p).split(".")[0])
        if isinstance(obj, unreal.StaticMesh):
            return obj
    return None


def _norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _assign_materials(mesh, info, man, mat_assets, log):
    """Put each Blender slot's material on the matching Unreal slot.
    The FBX slot names are unique per mesh, so slots are matched by name; only when no names
    match at all and the counts agree is the (unchanged) slot order used."""
    keys = info.get("material_slots", [])
    names = info.get("slot_names") or []
    mesh_name = info["asset_name"]
    statics = list(get_prop(mesh, "static_materials") or [])
    by_name = {}
    for index, sm in enumerate(statics):
        for attr in ("material_slot_name", "imported_material_slot_name"):
            n = _norm(get_prop(sm, attr) or "")
            if n:
                by_name.setdefault(n, index)
    matched = {}
    for i, key in enumerate(keys):
        if i < len(names) and names[i] and _norm(names[i]) in by_name:
            matched[i] = by_name[_norm(names[i])]
    if not matched and len(statics) == len(keys):
        matched = {i: i for i in range(len(keys))}
        log.info(f"mesh '{mesh_name}': slot names not found, slots matched by their order")
    elif len(matched) < len(keys):
        # Unreal never keeps a slot that no face uses; only a missing slot WITH faces is a problem.
        faces = info.get("slot_faces")
        unused = [i for i in range(len(keys)) if i not in matched and faces is not None
                  and i < len(faces) and faces[i] == 0]
        missing = [(names[i] if i < len(names) else None) or f"slot {i + 1}" for i in range(len(keys))
                   if i not in matched and i not in unused]
        log.unused_slots = getattr(log, "unused_slots", 0) + len(unused)
        if missing:
            log.warn(f"mesh '{mesh_name}': used material slot(s) missing in Unreal: {', '.join(missing)}")
    for i, index in matched.items():
        mi = mat_assets.get(keys[i]) if keys[i] else None
        if mi is None:
            log.warn(f"mesh '{mesh_name}': slot {i + 1} ({(names[i] if i < len(names) else None) or '?'}) "
                     f"has no material to assign")
            continue
        if mesh.get_material(index) != mi:
            mesh.set_material(index, mi)


def _remove_stray_materials(dest, before, keep, log):
    """Delete materials Interchange created next to the meshes (ours live in /Materials)."""
    keep_paths = {m.get_path_name().split(".")[0] for m in keep}
    removed = 0
    for path in unreal.EditorAssetLibrary.list_assets(dest, recursive=True):
        base = str(path).split(".")[0]
        if str(path) in before or base in keep_paths:
            continue
        obj = unreal.EditorAssetLibrary.load_asset(base)
        if isinstance(obj, unreal.MaterialInterface):
            if unreal.EditorAssetLibrary.delete_asset(base):
                removed += 1
    if removed:
        log.info(f"removed {removed} placeholder material(s) created by the FBX import")


def _import_meshes(man, base_dir, dest, mat_assets, log, task, skip=()):
    """skip: mesh keys left as they are in Unreal (still placed if the asset exists)."""
    out, tasks, skipped = {}, {}, 0
    kept = set()
    custom_normals = bool(man.get("custom_normals"))
    override, _keep_alive = _interchange_options(log, custom_normals)
    for key, info in man["meshes"].items():
        name = info["asset_name"]
        existing = load(f"{dest}/{name}")
        if key in skip:
            if isinstance(existing, unreal.StaticMesh):
                out[key] = existing
                kept.add(key)
            continue
        if isinstance(existing, unreal.StaticMesh) and _unchanged(existing, info.get("sha1")):
            out[key] = existing
            skipped += 1
            continue
        src = os.path.join(base_dir, info["file"])
        if not os.path.isfile(src):
            log.warn(f"mesh file missing: {info['file']}")
            continue
        t = unreal.AssetImportTask()
        t.filename, t.destination_path, t.destination_name = src, dest, name
        t.automated, t.replace_existing, t.save = True, True, False
        if override is not None:
            t.options = override
        tasks[key] = t
    task.enter_progress_frame(len(man["meshes"]), f"Importing {len(tasks)} meshes ({skipped} unchanged)")
    before = set()
    if unreal.EditorAssetLibrary.does_directory_exist(dest):
        before = {str(p) for p in unreal.EditorAssetLibrary.list_assets(dest, recursive=True)}
    if tasks:
        asset_tools().import_asset_tasks(list(tasks.values()))
    for key, t in tasks.items():
        mesh = _find_static_mesh(dest, t.destination_name, t)
        if mesh is None:
            log.warn(f"mesh '{t.destination_name}' did not import as a static mesh")
            continue
        _check_build_settings(mesh, man["meshes"][key]["asset_name"], custom_normals, log)
        _stamp(mesh, man["meshes"][key].get("sha1"))
        out[key] = mesh
    for key, mesh in out.items():
        if key not in kept:
            _assign_materials(mesh, man["meshes"][key], man, mat_assets, log)
    if getattr(log, "unused_slots", 0):
        log.notes.append(f"{log.unused_slots} unused material slot(s) (no faces) not kept by Unreal - normal")
        log.info(log.notes[-1])
    if tasks:
        try:
            _remove_stray_materials(dest, before, list(mat_assets.values()), log)
        except Exception as exc:
            log.warn(f"could not clean up placeholder materials: {exc}")
    log.info(f"meshes: {len(tasks)} imported, {skipped} unchanged")
    return out


# --------------------------------------------------------------------------- placement
def _open_or_create_map(path, log):
    """Returns True if the map already existed."""
    les = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    if exists(path):
        les.load_level(path)
        return True
    ok = False
    if exists(TEMPLATE_MAP):
        ok = les.new_level_from_template(path, TEMPLATE_MAP)
    if not ok:
        ok = les.new_level(path)
        if ok:
            log.warn("created an empty map (no template found); add a light to see the assets lit")
    if not ok:
        raise RuntimeError(f"could not create map {path}")
    return False


def _tagged_actors():
    eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    return [a for a in eas.get_all_level_actors() if a.actor_has_tag(TAG)]


def _finish_actor(actor, label, folder):
    actor.set_actor_label(label)
    actor.set_folder_path(folder)
    set_prop(actor, "tags", [unreal.Name(TAG)])


def _aim(tr):
    """Location + rotation from the forward / up vectors the exporter wrote."""
    loc = unreal.Vector(*tr["location"])
    rot = unreal.MathLibrary.make_rot_from_xz(unreal.Vector(*tr["forward"]), unreal.Vector(*tr["up"]))
    return loc, rot


def _folder(entry):
    coll = entry.get("collection")
    return "Blender" if coll == "" else "Blender/" + (coll or "Scene Collection")


LIGHT_ACTORS = {"SUN": "DirectionalLight", "POINT": "PointLight", "SPOT": "SpotLight", "AREA": "RectLight"}


def configure_light(comp, light, log, template=False):
    """Light settings on a component: a placed actor's, or a Blueprint component template."""
    set_prop(comp, "mobility", unreal.ComponentMobility.MOVABLE)
    if light["type"] != "SUN":
        set_prop(comp, "intensity_units", unreal.LightUnits.CANDELAS, log)   # before the intensity
    c = light.get("color", [1, 1, 1])
    if template:
        set_prop(comp, "intensity", float(light["intensity"]), log)
        try:
            comp.set_light_color(unreal.LinearColor(c[0], c[1], c[2], 1.0), True)
        except Exception:
            srgb = [int(round(255 * (v * 12.92 if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055)))
                    for v in (max(0.0, min(1.0, x)) for x in c[:3])]
            set_prop(comp, "light_color", unreal.Color(srgb[2], srgb[1], srgb[0], 255), log)
        set_prop(comp, "cast_shadows", bool(light.get("cast_shadow", True)), log)
    else:
        comp.set_mobility(unreal.ComponentMobility.MOVABLE)
        comp.set_intensity(float(light["intensity"]))
        comp.set_light_color(unreal.LinearColor(c[0], c[1], c[2], 1.0), True)
        comp.set_cast_shadows(bool(light.get("cast_shadow", True)))
    if light.get("temperature"):
        set_prop(comp, "use_temperature", True)
        set_prop(comp, "temperature", float(light["temperature"]))
    if light["type"] == "SUN":
        set_prop(comp, "light_source_angle", float(light.get("angle", 0.5)))
    else:
        # Blender lights never cut off; keep going until they are too dim to matter.
        reach = math.sqrt(max(light["intensity"], 0.0) / 0.01) * 100.0
        set_prop(comp, "attenuation_radius", min(max(reach, 1000.0), 30000.0))
    if light["type"] in ("POINT", "SPOT"):
        set_prop(comp, "source_radius", float(light.get("radius", 0.0)))
    if light["type"] == "SPOT":
        set_prop(comp, "outer_cone_angle", float(light.get("outer_cone", 44.0)))
        set_prop(comp, "inner_cone_angle", float(light.get("inner_cone", 0.0)))
    if light["type"] == "AREA":
        set_prop(comp, "source_width", float(light.get("width", 64.0)))
        set_prop(comp, "source_height", float(light.get("height", 64.0)))
        if light.get("shape") in ("DISK", "ELLIPSE"):
            log.warn(f"light '{light['name']}': round area lights become rectangular in Unreal")


def configure_camera(comp, cam, log):
    if cam.get("type") != "PERSP":
        log.warn(f"camera '{cam['name']}': only perspective cameras are converted; lens settings left at default")
        return
    fb = get_prop(comp, "filmback")
    if fb is not None:
        set_prop(fb, "sensor_width", float(cam["sensor_width"]))
        set_prop(fb, "sensor_height", float(cam["sensor_height"]))
        set_prop(comp, "filmback", fb, log)
    set_prop(comp, "current_focal_length", float(cam["lens"]), log)
    focus = get_prop(comp, "focus_settings")
    if focus is not None:
        if cam.get("use_dof"):
            set_prop(focus, "focus_method", unreal.CameraFocusMethod.MANUAL)
            set_prop(focus, "manual_focus_distance", float(cam.get("focus_distance", 1000.0)))
            set_prop(comp, "current_aperture", float(cam.get("fstop", 2.8)))
        else:
            set_prop(focus, "focus_method", unreal.CameraFocusMethod.DISABLE)
        set_prop(comp, "focus_settings", focus, log)


def _spawn_light(eas, light, log):
    cls = getattr(unreal, LIGHT_ACTORS.get(light["type"], ""), None)
    if cls is None:
        log.warn(f"light '{light['name']}': type {light['type']} is not supported")
        return None
    loc, rot = _aim(light["unreal"])
    actor = eas.spawn_actor_from_class(cls, loc, rot)
    if actor is None:
        return None
    configure_light(actor.get_component_by_class(unreal.LightComponent), light, log)
    return actor


def _spawn_camera(eas, cam, log):
    loc, rot = _aim(cam["unreal"])
    actor = eas.spawn_actor_from_class(unreal.CineCameraActor, loc, rot)
    if actor is None:
        return None
    configure_camera(actor.get_cine_camera_component(), cam, log)
    return actor


def _spawn_world(eas, man, base_dir, root, log):
    """Sky dome (visible background) + a sky light that captures it."""
    world = man.get("world") or {}
    if world.get("type", "none") == "none":
        return 0
    cubemap = None
    if world.get("type") == "hdri":
        dest, name = root + "/Textures", world["asset_name"]
        cubemap = load(f"{dest}/{name}")
        if not _unchanged(cubemap, world.get("sha1")):
            t = unreal.AssetImportTask()
            t.filename, t.destination_path, t.destination_name = os.path.join(base_dir, world["file"]), dest, name
            t.automated, t.replace_existing, t.save = True, True, False
            asset_tools().import_asset_tasks([t])
            cubemap = load(f"{dest}/{name}")
            if cubemap is not None:
                _stamp(cubemap, world.get("sha1"))
        if not isinstance(cubemap, unreal.TextureCube):
            log.warn("the world HDRI did not import as a cubemap; a flat sky colour is used instead")
            cubemap = None
    # Blender's image centre faces -X, Unreal's is assumed to face +X: half a turn, plus the Mapping rotation.
    rotation = (0.5 - float(world.get("rotation_z", 0.0)) / (2.0 * math.pi)) % 1.0
    mat = masters.build_sky_material(f"{root}/Materials/M_{man['name']}_Sky", cubemap, world.get("color"),
                                     world.get("strength", 1.0), rotation, log)
    count = 0
    sphere = unreal.load_asset("/Engine/BasicShapes/Sphere")
    if sphere is not None:
        dome = eas.spawn_actor_from_object(sphere, unreal.Vector(0, 0, 0), unreal.Rotator(0, 0, 0))
        if dome is not None:
            dome.set_actor_scale3d(unreal.Vector(40000, 40000, 40000))      # 20 km radius
            comp = dome.static_mesh_component
            comp.set_material(0, mat)
            comp.set_cast_shadow(False)
            comp.set_collision_enabled(unreal.CollisionEnabled.NO_COLLISION)
            _finish_actor(dome, "BB_SkyDome", "Blender/World")
            count += 1
    sky = eas.spawn_actor_from_class(unreal.SkyLight, unreal.Vector(0, 0, 0), unreal.Rotator(0, 0, 0))
    if sky is not None:
        comp = sky.get_component_by_class(unreal.SkyLightComponent)
        comp.set_mobility(unreal.ComponentMobility.MOVABLE)
        set_prop(comp, "real_time_capture", True, log)
        _finish_actor(sky, "BB_SkyLight", "Blender/World")
        count += 1
    return count


WORLD_LABELS = ("BB_SkyDome", "BB_SkyLight")


def _label(item):
    return item.get("label") or item["name"]


def _place_scene(man, base_dir, root, mesh_assets, log, options=None):
    """Scene mode: one map per export; meshes, lights, cameras and the world rebuilt from Blender.
    Advanced Import (options): unticked lights / cameras / world keep their actors as they are,
    and cameras that are re-imported keep their actor, so Level Sequence bindings stay valid."""
    eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    les = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    path = f"{root}/Maps/{man['name']}"
    opts = options or {}
    skip_lights = opts.get("lights", {}).get("skip", set())
    skip_cams = opts.get("cameras", {}).get("skip", set())
    skip_world = bool(opts.get("world", {}).get("skip"))
    skip_scatters = opts.get("scatters", {}).get("skip", set())
    scatter_labels = {_label(s) for s in man.get("scatters", [])}
    man["_skip_lights"] = skip_lights          # lights inside Blueprints / groups too
    reuse = {}                                   # camera label -> existing actor
    if exists(path):
        les.load_level(path)
        cam_labels = {_label(c) for c in man.get("cameras", [])}
        light_labels = {_label(l) for l in man.get("lights", [])}
        for actor in _tagged_actors():  # re-import: replace what we placed last time
            label = str(actor.get_actor_label())
            if options is not None:
                if isinstance(actor, unreal.CineCameraActor) and label in cam_labels:
                    if label not in skip_cams:
                        reuse[label] = actor
                    continue
                if label in skip_lights and label in light_labels and not isinstance(actor, unreal.StaticMeshActor):
                    continue
                if skip_world and label in WORLD_LABELS:
                    continue
                if label in skip_scatters and label in scatter_labels:
                    continue
            eas.destroy_actor(actor)
        leftovers = [a for a in eas.get_all_level_actors()
                     if isinstance(a, (unreal.DirectionalLight, unreal.SkyLight))]
        if leftovers:
            log.warn("this map still has its own sun / sky light (from an older import or added by hand), "
                     "so it is lit twice. Delete them, or delete the map asset and import again.")
    elif not les.new_level(path):
        raise RuntimeError(f"could not create map {path}")
    groups = man.get("hierarchy") or {}
    grouped = groups.get("mode") in ("GROUPED", "BLUEPRINT") and groups.get("units")

    def member(entry):
        return grouped and entry.get("unit") is not None

    count = 0
    placed = {"objects": {}, "lights": {}, "cameras": {}, "scatters": {}}     # Grouped mode: index -> actor
    for i, obj in enumerate(man["objects"]):
        mesh = mesh_assets.get(obj["mesh"])
        if mesh is None or (member(obj) and groups["mode"] == "BLUEPRINT"):
            continue
        tr = obj["unreal"]
        q = tr["rotation_quat"]
        loc = unreal.Vector(*tr["location"])
        rot = unreal.Quat(q[0], q[1], q[2], q[3]).rotator()
        actor = eas.spawn_actor_from_object(mesh, loc, rot)
        if actor is None:
            log.warn(f"could not place '{obj['name']}'")
            continue
        actor.set_actor_scale3d(unreal.Vector(*tr["scale"]))
        _finish_actor(actor, obj.get("label") or obj["name"], _folder(obj))
        placed["objects"][i] = actor
        count += 1
    for kind, items, spawn, skip in (("light", man.get("lights", []), _spawn_light, skip_lights),
                                     ("camera", man.get("cameras", []), _spawn_camera, skip_cams)):
        for i, item in enumerate(items):
            if member(item) and groups["mode"] == "BLUEPRINT":
                continue
            if _label(item) in skip:
                continue
            try:
                if kind == "camera" and _label(item) in reuse:
                    actor = _update_camera(reuse[_label(item)], item, log)
                else:
                    actor = spawn(eas, item, log)
            except Exception as exc:
                actor = None
                log.warn(f"{kind} '{item.get('name')}' failed: {exc}")
            if actor is not None:
                _finish_actor(actor, item.get("label") or item["name"], _folder(item))
                placed[kind + "s"][i] = actor
                count += 1
    try:
        n, placed["scatters"] = scatter.place(eas, man, base_dir, root, mesh_assets, _finish_actor, _folder, log, options)
        count += n
    except Exception as exc:
        log.warn(f"scatters failed: {exc}")
    char_assets = man.get("_char_assets") or {}
    placed_chars = {}
    if char_assets:
        try:
            placed_chars = characters.place(man, eas, char_assets, _finish_actor, _folder, log)
            count += len(placed_chars)
            characters.attach_props(man, placed["objects"], placed_chars, log)
        except Exception as exc:
            log.warn(f"placing characters failed: {exc}")
    try:
        anim = None
        if options is not None:
            anim = dict(opts.get("camera_anim", {}))
            anim["skip"] = set(anim.get("skip", set())) | skip_cams
        count += sequence.build_sequence(man, root, placed["cameras"], eas, _finish_actor, log, anim,
                                         placed_chars=placed_chars, char_assets=char_assets)
        seq, to_bake = man.pop("_bake_to_rig", (None, []))
        if seq is not None and to_bake and man.get("control_rig") == "FK":
            controlrig.bake_sequence(seq, to_bake, log)
    except Exception as exc:
        log.warn(f"camera animation (Level Sequence) failed: {exc}")
    if grouped:
        try:
            if groups["mode"] == "GROUPED":
                count += _attach_groups(eas, man, placed, log)
            else:
                count += blueprints.place_blueprints(eas, man, root, mesh_assets, log, base_dir)
        except Exception as exc:
            log.warn(f"{groups['mode'].lower()} placement failed: {exc}")
    try:
        if not skip_world:
            count += _spawn_world(eas, man, base_dir, root, log)
    except Exception as exc:
        log.warn(f"world / sky failed: {exc}")
    if not man.get("lights") and (man.get("world") or {}).get("type", "none") == "none":
        log.warn("the scene has no lights and no world, so the map will be dark")
    return count


def _update_camera(actor, cam, log):
    """Advanced Import: move and re-set an existing camera instead of replacing it."""
    loc, rot = _aim(cam["unreal"])
    actor.set_actor_location(loc, False, False)
    actor.set_actor_rotation(rot, False)
    configure_camera(actor.get_cine_camera_component(), cam, log)
    return actor


def _delete_assets(paths, log):
    gone, failed = 0, []
    for path in paths:
        try:
            if exists(path) and unreal.EditorAssetLibrary.delete_asset(path):
                gone += 1
            elif exists(path):
                failed.append(path)
        except Exception:
            failed.append(path)
    if gone:
        log.notes.append(f"{gone} asset(s) no longer in Blender deleted")
    if failed:
        log.warn(f"could not delete {len(failed)} asset(s): " + ", ".join(p.split("/")[-1] for p in failed[:10]))


def spawn_group_root(eas, transform, label, folder):
    """An invisible actor with a movable root, standing in for a Blender empty."""
    q = transform["rotation_quat"]
    actor = eas.spawn_actor_from_class(unreal.StaticMeshActor, unreal.Vector(*transform["location"]),
                                       unreal.Quat(q[0], q[1], q[2], q[3]).rotator())
    if actor is None:
        return None
    actor.set_actor_scale3d(unreal.Vector(*transform["scale"]))
    # Static, like the pieces: Unreal won't attach a Static actor to a Movable one.
    # (Movable lights and cameras can still attach to it.)
    actor.static_mesh_component.set_mobility(unreal.ComponentMobility.STATIC)
    _finish_actor(actor, label, folder)
    return actor


def _attach_groups(eas, man, placed, log):
    """Grouped mode: empties become actors and every piece is attached to its parent, keeping
    its exact world position (Unreal works out the relative transform)."""
    kinds = {"mesh": "objects", "light": "lights", "camera": "cameras", "scatter": "scatters"}
    rule = unreal.AttachmentRule.KEEP_WORLD
    made = 0
    for unit in man["hierarchy"]["units"]:
        folder = _folder(unit)
        actors = {}
        for node in unit["nodes"]:
            actor = None
            if node["ref"] is not None and node["kind"] in kinds:
                actor = placed[kinds[node["kind"]]].get(node["ref"])
            if actor is None and node["kind"] == "scatter":
                continue        # left out in Advanced Import
            if actor is None:   # an empty (or a piece that failed to place): stand-in actor
                actor = spawn_group_root(eas, node["world"], node["label"], folder)
                if actor is None:
                    log.warn(f"group '{unit['label']}': could not create '{node['label']}'")
                    continue
                made += 1
            actor.set_folder_path(folder)
            actors[node["id"]] = actor
            if node["parent"] is not None and node["parent"] in actors:
                if not actor.attach_to_actor(actors[node["parent"]], "", rule, rule, rule, False):
                    log.warn(f"group '{unit['label']}': could not attach '{node['label']}'")
    return made


def _place_overview(man, mesh_assets, log):
    """Asset mode: one shared map, each asset placed once on a grid."""
    eas = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    _open_or_create_map(OVERVIEW_MAP, log)
    gap, row_width = 100.0, 4000.0
    present, start_y = set(), 0.0
    for actor in _tagged_actors():
        present.add(str(actor.get_actor_label()))
        origin, extent = actor.get_actor_bounds(False)
        start_y = max(start_y, origin.y + extent.y + gap)
    x, y, row_depth, count = 0.0, start_y, 0.0, 0
    items = [(k, i, mesh_assets.get(k)) for k, i in man["meshes"].items()]
    items += [(k, i, (man.get("_char_assets") or {}).get(k, {}).get("mesh"))
              for k, i in (man.get("characters") or {}).items()]
    for key, info, mesh in items:
        if mesh is None or info["asset_name"] in present:
            continue  # already in the map; the mesh asset itself was updated in place
        b = mesh.get_bounds()
        o, e = b.origin, b.box_extent
        if x > 0 and x + 2 * e.x > row_width:
            x, y, row_depth = 0.0, y + row_depth + gap, 0.0
        loc = unreal.Vector(x + e.x - o.x, y + e.y - o.y, e.z - o.z)
        actor = eas.spawn_actor_from_object(mesh, loc, unreal.Rotator(0, 0, 0))
        if actor is None:
            log.warn(f"could not place '{info['asset_name']}'")
            continue
        _finish_actor(actor, info["asset_name"], "Blender/" + man["name"])
        x += 2 * e.x + gap
        row_depth = max(row_depth, 2 * e.y)
        count += 1
    return count
