"""Scatter test scene -> /tmp/scat/scat.blend. Every object lies 5 m apart along X."""
import math
import os

import bpy

bpy.ops.wm.read_factory_settings(use_empty=True)
C = bpy.context
sc = C.scene


def material(name, color):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    m.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*color, 1)
    return m


def rock(name, x, mat):
    bpy.ops.mesh.primitive_monkey_add(size=.2, location=(x, 20, 0), rotation=(0.3, 0.2, 0.1))   # no symmetry to hide behind
    o = C.active_object
    o.name = o.data.name = name
    o.data.materials.append(mat)
    return o


r1, r2 = rock("RockA", 0, material("RockMat", (.5, .4, .3))), rock("RockB", 1, material("MossMat", (.1, .5, .1)))
blue = material("BlueMat", (0, 0, 1))
rocks = bpy.data.collections.new("Rocks")
sc.collection.children.link(rocks)
for o in (r1, r2):
    sc.collection.objects.unlink(o)
    rocks.objects.link(o)


def plane(name, x, scale=(1, 1, 1), rot=(0, 0, 0)):
    bpy.ops.mesh.primitive_plane_add(size=4, location=(x, 0, 0), rotation=rot)
    o = C.active_object
    o.name = o.data.name = name
    o.scale = scale
    return o


def geo(o, kind, join=True, realize=False, seed=0, flip=False, density=20):
    g = bpy.data.node_groups.new("Scatter_" + o.name, "GeometryNodeTree")
    for d in ("INPUT", "OUTPUT"):
        g.interface.new_socket("Geometry", in_out=d, socket_type="NodeSocketGeometry")
    n, l = g.nodes.new, g.links.new
    i, ou, d = n("NodeGroupInput"), n("NodeGroupOutput"), n("GeometryNodeDistributePointsOnFaces")
    d.inputs["Density"].default_value = density
    d.inputs["Seed"].default_value = seed
    ip, rs = n("GeometryNodeInstanceOnPoints"), n("FunctionNodeRandomValue")
    rs.data_type = 'FLOAT_VECTOR'
    rs.inputs[0].default_value, rs.inputs[1].default_value = (.5, .6, .7), (1.5, 1.4, 1.3)
    er = n("FunctionNodeRandomValue")
    er.data_type = 'FLOAT_VECTOR'
    er.inputs[0].default_value, er.inputs[1].default_value = (-3, -3, -3), (3, 3, 3)
    l(i.outputs[0], d.inputs["Mesh"])
    l(d.outputs["Points"], ip.inputs["Points"])
    l(er.outputs[0], ip.inputs["Rotation"])
    if flip:
        ip.inputs["Scale"].default_value = (-1, 1, 1)
    else:
        l(rs.outputs[0], ip.inputs["Scale"])
    if kind == "collection":
        c = n("GeometryNodeCollectionInfo")
        c.inputs[0].default_value = rocks
        c.inputs["Separate Children"].default_value = c.inputs["Reset Children"].default_value = True
        ip.inputs["Pick Instance"].default_value = True
        l(c.outputs[0], ip.inputs["Instance"])
    elif kind == "object":
        c = n("GeometryNodeObjectInfo")
        c.inputs["Object"].default_value = r1
        c.inputs["As Instance"].default_value = True
        l(c.outputs["Geometry"], ip.inputs["Instance"])
    else:
        c, sm = n("GeometryNodeMeshCube"), n("GeometryNodeSetMaterial")
        c.inputs[0].default_value = (.1, .2, .3)
        sm.inputs["Material"].default_value = blue
        l(c.outputs[0], sm.inputs[0])
        l(sm.outputs[0], ip.inputs["Instance"])
    out = ip.outputs[0]
    if realize:
        r = n("GeometryNodeRealizeInstances")
        l(out, r.inputs[0])
        out = r.outputs[0]
    if join:
        j = n("GeometryNodeJoinGeometry")
        l(i.outputs[0], j.inputs[0])
        l(out, j.inputs[0])
        out = j.outputs[0]
    l(out, ou.inputs[0])
    o.modifiers.new("GN", "NODES").node_group = g
    return o


geo(plane("GN_collection", 0, rot=(.2, .1, .7)), "collection")
geo(plane("GN_object", 5), "object", join=False)
geo(plane("GN_primitive", 10), "primitive")
geo(plane("GN_realized", 15), "object", realize=True)
geo(plane("GN_uneven", 20, scale=(1, .3, 1)), "object")
geo(plane("GN_flipped", 25), "object", flip=True)


def hair(o, rt, count=100, kind='HAIR'):
    o.modifiers.new("PS", "PARTICLE_SYSTEM")
    st = o.particle_systems[-1].settings
    st.type, st.count, st.render_type, st.particle_size = kind, count, rt, 1
    if kind == 'HAIR':
        st.hair_length = 1
    if rt == 'OBJECT':
        st.instance_object = r2
    if rt == 'COLLECTION':
        st.instance_collection = rocks
    st.use_advanced_hair = st.use_rotations = True
    st.rotation_mode, st.phase_factor_random, st.size_random = 'OB_Z', 1, .4
    return st


hair(plane("Hair_collection", 30), 'COLLECTION').display_percentage = 10
o = plane("Hair_children", 35)
st = hair(o, 'OBJECT', 40)
st.child_type, st.child_percent, st.rendered_child_count = 'SIMPLE', 2, 6
o.show_instancer_for_render = False
hair(plane("Hair_strands", 40), 'PATH')
st = hair(plane("Emitter", 45), 'OBJECT', 80, 'EMITTER')
st.frame_start, st.frame_end, st.lifetime = 1, 20, 50

# Two identical houses, each with a scattered garden: one Blueprint used twice.
for k, y in enumerate((-10, -20)):
    root = bpy.data.objects.new(f"House{k}", None)
    sc.collection.objects.link(root)
    root.location, root.rotation_euler = (k * 7, y, 0), (0, 0, k * .9)
    g = geo(plane(f"Garden{k}", 0), "object", join=False, seed=3)
    g.parent = root

# A kit: collection instanced on an empty (its pieces stay separate objects)
kit = bpy.data.collections.new("Kit")
for i in range(3):
    kit.objects.link(bpy.data.objects.new(f"Brick{i}", r1.data))
    kit.objects[-1].location.x = i
e = bpy.data.objects.new("KitCopy", None)
sc.collection.objects.link(e)
e.instance_type, e.instance_collection, e.location = 'COLLECTION', kit, (0, 30, 0)

bpy.ops.object.text_add(location=(0, 35, 0))        # lists itself as an instance; must not become a scatter

sc.frame_set(1)
for f in range(1, 25):
    sc.frame_set(f)
os.makedirs("/tmp/scat", exist_ok=True)
bpy.ops.wm.save_as_mainfile(filepath="/tmp/scat/scat.blend")
