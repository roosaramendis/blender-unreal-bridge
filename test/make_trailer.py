"""A small .blend that copies the Zoe trailer material setups (from his inspector report):
the main game shader (3 packed maps, ColorNodeGroup tint, AO node, clamps, alpha test),
copies with different textures, an emission variant, a Hue/Saturation variant, the glass
Light Path trick, a volume-only material, a real node group used by several materials, and a
colour ramp. Plus armatures used as plain parents (sockets)."""
import bpy, sys, os, random
import numpy as np

out = sys.argv[sys.argv.index("--") + 1] if "--" in sys.argv else "/tmp/trailer/trailer.blend"
os.makedirs(os.path.dirname(out), exist_ok=True)
bpy.ops.wm.read_factory_settings(use_empty=True)
rng = np.random.default_rng(3)


def image(name, cs, alpha_pattern=False, mode="CHANNEL_PACKED"):
    w = h = 32
    px = rng.random((h, w, 4)).astype(np.float32)
    if alpha_pattern:
        px[..., 0] = (np.arange(w)[None, :] / w > 0.4).astype(np.float32) * 0.9 + 0.05   # alpha test source
    px[..., 3] = rng.random((h, w))
    im = bpy.data.images.new(name, w, h, alpha=True, float_buffer=False)
    im.colorspace_settings.name = cs
    im.alpha_mode = mode                       # his file uses Channel Packed
    im.pixels.foreach_set(px.ravel())
    im.pack()
    return im


color_groups = {}


def color_group(i):
    """ColorNodeGroup: Group Input -> Group Output pass-through, like his file (several copies)."""
    name = "ColorNodeGroup" if i == 0 else f"ColorNodeGroup.{i:03d}"
    if name in color_groups:
        return color_groups[name]
    g = bpy.data.node_groups.new(name, "ShaderNodeTree")
    g.interface.new_socket("Color", in_out="OUTPUT", socket_type="NodeSocketColor")
    g.interface.new_socket("Alpha", in_out="OUTPUT", socket_type="NodeSocketFloat")
    g.interface.new_socket("Color", in_out="INPUT", socket_type="NodeSocketColor")
    g.interface.new_socket("Alpha", in_out="INPUT", socket_type="NodeSocketFloat")
    gi, go = g.nodes.new("NodeGroupInput"), g.nodes.new("NodeGroupOutput")
    g.links.new(gi.outputs[0], go.inputs[0])
    g.links.new(gi.outputs[1], go.inputs[1])
    color_groups[name] = g
    return g


def game_material(name, maps, tint=(1, 1, 1, 1), group_copy=0, emission=False, huesat=False, glass=False,
                  roughness=1.0, metallic=1.0, ref=0.5):
    m = bpy.data.materials.new(name)
    m.use_fake_user = True
    m.surface_render_method = "BLENDED" if glass else "DITHERED"
    nt = m.node_tree
    nt.nodes.clear()
    N, L = nt.nodes.new, nt.links.new
    out = N("ShaderNodeOutputMaterial")
    p = N("ShaderNodeBsdfPrincipled")
    base = N("ShaderNodeTexImage"); base.name = base.label = "BaseMetalMap"; base.image = maps[0]
    nrm = N("ShaderNodeTexImage"); nrm.name = nrm.label = "NormalRoughnessMap"; nrm.image = maps[1]
    atos = N("ShaderNodeTexImage"); atos.name = atos.label = "AlphaTranslucentOcclusionSSSMap"; atos.image = maps[2]
    for uvn, uvname in (("UVMap1Node", "UVMap0"), ("UVMap2Node", "UVMap1")):
        u = N("ShaderNodeUVMap"); u.name = uvn; u.uv_map = uvname
    sep = N("ShaderNodeSeparateColor")
    rv = N("ShaderNodeValue"); rv.name = rv.label = "Roughness"; rv.outputs[0].default_value = roughness
    mv = N("ShaderNodeValue"); mv.name = mv.label = "Metallic"; mv.outputs[0].default_value = metallic
    av = N("ShaderNodeValue"); av.name = av.label = "AlphaTestRef"; av.outputs[0].default_value = ref
    mix_r = N("ShaderNodeMixRGB"); mix_r.blend_type = "MULTIPLY"; mix_r.inputs[0].default_value = 1
    grp = N("ShaderNodeGroup"); grp.name = grp.label = "BaseColor"; grp.node_tree = color_group(group_copy)
    grp.inputs[0].default_value = tint; grp.inputs[1].default_value = 1.0
    mix_b = N("ShaderNodeMixRGB"); mix_b.blend_type = "MULTIPLY"; mix_b.inputs[0].default_value = 1
    nmap = N("ShaderNodeNormalMap")
    ao = N("ShaderNodeAmbientOcclusion")
    mix_ao = N("ShaderNodeMixRGB"); mix_ao.blend_type = "MULTIPLY"
    cl_r = N("ShaderNodeClamp"); cl_m = N("ShaderNodeClamp")
    mul_m = N("ShaderNodeMath"); mul_m.operation = "MULTIPLY"
    gt = N("ShaderNodeMath"); gt.operation = "GREATER_THAN"
    L(atos.outputs["Color"], sep.inputs[0])
    L(nrm.outputs["Alpha"], mix_r.inputs[1]); L(rv.outputs[0], mix_r.inputs[2])
    L(base.outputs["Color"], mix_b.inputs[1]); L(grp.outputs[0], mix_b.inputs[2])
    L(nrm.outputs["Color"], nmap.inputs["Color"]); L(nmap.outputs[0], p.inputs["Normal"])
    L(sep.outputs[2], ao.inputs["Color"]); L(nmap.outputs[0], ao.inputs["Normal"])
    L(mix_b.outputs[0], mix_ao.inputs[1]); L(ao.outputs["Color"], mix_ao.inputs[2]); L(ao.outputs["AO"], mix_ao.inputs[0])
    last = mix_ao.outputs[0]
    if huesat:
        hs = N("ShaderNodeHueSaturation"); hs.inputs["Hue"].default_value = 0.6; hs.inputs["Saturation"].default_value = 1.3
        L(last, hs.inputs["Color"]); last = hs.outputs[0]
    L(last, p.inputs["Base Color"])
    L(mix_r.outputs[0], cl_r.inputs[0]); L(cl_r.outputs[0], p.inputs["Roughness"])
    L(base.outputs["Alpha"], mul_m.inputs[0]); L(mv.outputs[0], mul_m.inputs[1]); L(mul_m.outputs[0], cl_m.inputs[0])
    L(cl_m.outputs[0], p.inputs["Metallic"])
    L(sep.outputs[0], gt.inputs[0]); L(av.outputs[0], gt.inputs[1]); L(gt.outputs[0], p.inputs["Alpha"])
    if emission:
        L(atos.outputs["Color"], p.inputs["Emission Color"]); p.inputs["Emission Strength"].default_value = 2.0
    shader = p.outputs[0]
    if glass:
        lp = N("ShaderNodeLightPath"); tr = N("ShaderNodeBsdfTransparent"); ms = N("ShaderNodeMixShader")
        L(lp.outputs["Is Shadow Ray"], ms.inputs[0]); L(shader, ms.inputs[1]); L(tr.outputs[0], ms.inputs[2])
        shader = ms.outputs[0]
    L(shader, out.inputs["Surface"])
    return m


mats = []
for i in range(6):                                   # main family: same setup, different textures
    maps = (image(f"sm{i:04d}_ALBM", "sRGB"), image(f"sm{i:04d}_NRMR", "Non-Color"),
            image(f"sm{i:04d}_ATOS", "Non-Color", alpha_pattern=True))
    mats.append(game_material(f"sm{i:04d}_Mat", maps, group_copy=i % 3))
dup = game_material("sm0000_Mat.001", (bpy.data.images["sm0000_ALBM"], bpy.data.images["sm0000_NRMR"],
                                       bpy.data.images["sm0000_ATOS"]))               # exact copy
mats.append(dup)
lamp_maps = (image("lamp_ALBM", "sRGB", mode="STRAIGHT"), image("lamp_NRMR", "Non-Color", mode="STRAIGHT"),
             image("lamp_ATOS", "Non-Color", True))
mats.append(game_material("Light01_ON_TH", lamp_maps, emission=True))
mats.append(game_material("sm0143_LampStand01A_B", lamp_maps, huesat=True, tint=(0.9, 0.7, 0.5, 1)))
glass_maps = (image("glass_ALBM", "sRGB"), image("glass_NRMR", "Non-Color"), image("glass_ATOS", "Non-Color", True))
mats.append(game_material("c03_trailerHouseGlass01", glass_maps, glass=True))
mats.append(game_material("grass", glass_maps, glass=True, roughness=0.7))

# volume-only material (falls back)
vol = bpy.data.materials.new("Material"); vol.use_fake_user = True
vn = vol.node_tree; vn.nodes.clear()
vo = vn.nodes.new("ShaderNodeOutputMaterial"); vp = vn.nodes.new("ShaderNodeVolumePrincipled")
vn.links.new(vp.outputs[0], vo.inputs["Volume"])

# a real node group (wear mask: 4 nodes) used by two materials -> Material Function
wear = bpy.data.node_groups.new("WearMask", "ShaderNodeTree")
wear.interface.new_socket("Mask", in_out="OUTPUT", socket_type="NodeSocketFloat")
wear.interface.new_socket("Height", in_out="INPUT", socket_type="NodeSocketFloat")
wear.interface.new_socket("Amount", in_out="INPUT", socket_type="NodeSocketFloat")
gi, go = wear.nodes.new("NodeGroupInput"), wear.nodes.new("NodeGroupOutput")
m1 = wear.nodes.new("ShaderNodeMath"); m1.operation = "MULTIPLY"
m2 = wear.nodes.new("ShaderNodeMath"); m2.operation = "POWER"; m2.inputs[1].default_value = 2.0
m3 = wear.nodes.new("ShaderNodeClamp")
wear.links.new(gi.outputs["Height"], m1.inputs[0]); wear.links.new(gi.outputs["Amount"], m1.inputs[1])
wear.links.new(m1.outputs[0], m2.inputs[0]); wear.links.new(m2.outputs[0], m3.inputs[0])
wear.links.new(m3.outputs[0], go.inputs["Mask"])
for i, amount in enumerate((1.5, 0.8)):
    m = bpy.data.materials.new(f"worn_metal_{i}"); m.use_fake_user = True
    nt = m.node_tree; nt.nodes.clear()
    o = nt.nodes.new("ShaderNodeOutputMaterial"); p = nt.nodes.new("ShaderNodeBsdfPrincipled")
    t = nt.nodes.new("ShaderNodeTexImage"); t.label = "Height"; t.image = image(f"worn_h{i}", "Non-Color")
    g = nt.nodes.new("ShaderNodeGroup"); g.node_tree = wear; g.inputs["Amount"].default_value = amount
    r = nt.nodes.new("ShaderNodeValToRGB"); r.color_ramp.elements[0].color = (0.2, 0.1, 0.05, 1)
    r.color_ramp.elements[1].color = (0.9, 0.85, 0.8, 1); r.color_ramp.elements[1].position = 0.7
    nt.links.new(t.outputs["Color"], g.inputs["Height"]); nt.links.new(g.outputs[0], r.inputs[0])
    nt.links.new(r.outputs[0], p.inputs["Base Color"]); nt.links.new(g.outputs[0], p.inputs["Metallic"])
    nt.links.new(p.outputs[0], o.inputs[0])
    mats.append(m)

# geometry: one plane per material (UVMap0 + UVMap1), parented to armatures used as sockets
arm_data = bpy.data.armatures.new("Rig")
arm = bpy.data.objects.new("Trailer_Rig", arm_data); bpy.context.scene.collection.objects.link(arm)
bpy.context.view_layer.objects.active = arm
bpy.ops.object.mode_set(mode="EDIT")
b = arm_data.edit_bones.new("socket_door"); b.head = (0, 0, 0); b.tail = (0, 0, 1)
bpy.ops.object.mode_set(mode="OBJECT")
for i, m in enumerate(mats + [vol]):
    me = bpy.data.meshes.new(f"plane_{i}")
    me.from_pydata([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)], [], [(0, 1, 2, 3)])
    for uvname in ("UVMap0", "UVMap1"):
        uv = me.uv_layers.new(name=uvname)
        for li, (u, v) in enumerate(((0, 0), (1, 0), (1, 1), (0, 1))):
            uv.data[li].uv = (u, v)
    me.materials.append(m)
    ob = bpy.data.objects.new(f"obj_{m.name}", me)
    ob.location = (i * 1.5, 0, 0)
    bpy.context.scene.collection.objects.link(ob)
    if i % 3 == 0:                       # some pieces hang off the armature, one off a bone
        ob.parent = arm
        if i % 2 == 0:
            ob.parent_type = "BONE"; ob.parent_bone = "socket_door"
bpy.ops.wm.save_as_mainfile(filepath=out)
print("saved", out, len(mats) + 1, "materials")
