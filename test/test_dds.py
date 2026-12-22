"""Packed and on-disk .dds textures are written as PNG holding exactly the pixels Blender decoded;
the Unreal side refuses BC7 / partial-mip .dds up front with one summary line."""
import struct, sys, json, os, types
import numpy as np


def dds_header(w, h, mips, dx10_format=None):
    flags = 0x1 | 0x2 | 0x4 | 0x1000 | (0x20000 if mips > 1 else 0)
    if dx10_format is None:
        pf = struct.pack("<II4sIIIII", 32, 0x41, b"\0\0\0\0", 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
    else:
        pf = struct.pack("<II4sIIIII", 32, 0x4, b"DX10", 0, 0, 0, 0, 0)
    hdr = struct.pack("<4sIIIIIII44s", b"DDS ", 124, flags, h, w, w * 4, 0, mips, b"\0" * 44) + pf + \
        struct.pack("<IIIII", 0x1000, 0, 0, 0, 0)
    if dx10_format is not None:
        hdr += struct.pack("<IIIII", dx10_format, 3, 0, 1, 0)
    return hdr


os.makedirs("/tmp/dds", exist_ok=True)
px = (np.random.default_rng(1).random((16, 16, 4)) * 255).astype(np.uint8)
open("/tmp/dds/plain.dds", "wb").write(dds_header(16, 16, 1) + px[..., [2, 1, 0, 3]][::-1].tobytes())
open("/tmp/dds/bc7.dds", "wb").write(dds_header(16, 16, 1, 98) + b"\0" * 256)
open("/tmp/dds/partial.dds", "wb").write(dds_header(2048, 2048, 9) + b"\0" * 64)
open("/tmp/dds/full.dds", "wb").write(dds_header(2048, 2048, 12) + b"\0" * 64)
open("/tmp/dds/ok.png", "wb").write(b"\x89PNG")

# ---- Unreal side check (no Unreal needed for this function)
sys.modules["unreal"] = types.ModuleType("unreal")
sys.modules["unreal"].__getattr__ = lambda n: (lambda *a, **k: None)
sys.path.insert(0, "/home/claude/bridge/unreal/BlenderBridge/Content/Python")
from blender_bridge.importer import unreadable_texture
for f in ("plain.dds", "bc7.dds", "partial.dds", "full.dds", "ok.png"):
    print(f"{f:12} -> {unreadable_texture('/tmp/dds/' + f)}")
assert unreadable_texture("/tmp/dds/bc7.dds") and unreadable_texture("/tmp/dds/partial.dds")
assert not unreadable_texture("/tmp/dds/plain.dds") and not unreadable_texture("/tmp/dds/full.dds")
del sys.modules["unreal"]

# ---- Blender side: packed and on-disk dds become PNG with the same pixels
sys.path.insert(0, "/home/claude/bridge/blender")
import bpy
bpy.ops.wm.open_mainfile(filepath="/tmp/trailer/trailer.blend")
packed = bpy.data.images.load("/tmp/dds/plain.dds"); packed.pack(); packed.colorspace_settings.name = "sRGB"
disk = bpy.data.images.load("/tmp/dds/plain.dds", check_existing=False); disk.colorspace_settings.name = "Non-Color"
bpy.data.materials["sm0002_Mat"].node_tree.nodes["BaseMetalMap"].image = packed
bpy.data.materials["sm0003_Mat"].node_tree.nodes["NormalRoughnessMap"].image = disk
import unreal_bridge; unreal_bridge.register()
from unreal_bridge import exporter
s = bpy.context.scene.unreal_bridge
print("default material mode:", s.material_mode)
assert s.material_mode == 'REBUILD'
s.export_dir = "/tmp/exp"; s.mode = 'SCENE'; s.export_name = "dds"
path, rep = exporter.run_export(bpy.context, s)
man = json.load(open(path))
for img in (packed, disk):
    t = man["textures"][img.name]
    f = os.path.join(os.path.dirname(path), t["file"])
    back = bpy.data.images.load(f, check_existing=False)
    a = np.empty(16 * 16 * 4, np.float32); img.pixels.foreach_get(a)
    b = np.empty(16 * 16 * 4, np.float32); back.pixels.foreach_get(b)
    print(f"{img.name:14} -> {t['file']:34} max pixel diff {np.abs(a - b).max():.6f}")
    assert t["file"].endswith(".png") and np.abs(a - b).max() < 1e-6
print("dds warnings:", [w for w in rep.warnings if "dds" in w.lower() or "PNG" in w])
print("OK")
