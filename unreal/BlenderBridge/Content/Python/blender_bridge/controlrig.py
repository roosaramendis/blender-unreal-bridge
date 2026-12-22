"""Control Rig for characters (the export's "Control Rig: FK" setting).

1. CR_<character>: a Control Rig asset with one FK control per bone (circle shapes, same
   hierarchy as the skeleton), for animating the character from scratch in Sequencer.
2. The character's Blender animation in the Level Sequence is baked onto Unreal's FK Control Rig,
   so it can be edited with controls right away (the original animation track is kept, disabled).

Every step is best effort: if this Unreal version's Control Rig API differs, the import goes on
and says what could not be done."""
import unreal

from .util import load

GET = "/Script/ControlRig.RigUnit_GetTransform"
SET = "/Script/ControlRig.RigUnit_SetTransform"


def _first(obj, names, *args):
    for n in names:
        fn = getattr(obj, n, None)
        if fn is not None:
            return fn(*args)
    raise AttributeError(f"none of {names}")


def _key(kind, name):
    k = unreal.RigElementKey()
    k.set_editor_property("type", kind)
    k.set_editor_property("name", name)
    return k


def build_rig(mesh, folder, name, log):
    """CR_<name> next to the character: FK controls driving every bone. Returns the asset or None."""
    path = f"{folder}/{name}"
    existing = load(path)
    if existing is not None:
        return existing
    try:
        bp = unreal.ControlRigBlueprintFactory.create_control_rig_from_skeletal_mesh_or_skeleton(mesh)
    except Exception as exc:
        log.warn(f"Control Rig for '{mesh.get_name()}' could not be created ({exc})")
        return None
    if bp is None:
        log.warn(f"Control Rig for '{mesh.get_name()}' could not be created")
        return None
    try:
        made = bp.get_path_name().split(".")[0]
        if made != path:
            unreal.EditorAssetLibrary.rename_asset(made, path)
            bp = load(path) or bp
    except Exception as exc:
        log.info(f"Control Rig: could not rename {bp.get_name()} ({exc})")
    try:
        hierarchy = _first(bp, ("get_hierarchy", "hierarchy"))
        hc = bp.get_hierarchy_controller()
        bones = list(hierarchy.get_bones())
        controls = {}
        for b in bones:                                   # get_bones lists parents before children
            bname = str(b.name)
            parent = hierarchy.get_first_parent(b)
            pkey = controls.get(str(parent.name)) if parent is not None and str(parent.name) else None
            settings = unreal.RigControlSettings()
            settings.set_editor_property("control_type", unreal.RigControlType.EULER_TRANSFORM)
            settings.set_editor_property("shape_name", "Circle_Thin")
            settings.set_editor_property("shape_color", unreal.LinearColor(0.1, 0.6, 1.0, 1.0))
            value = hierarchy.make_control_value_from_euler_transform(
                unreal.EulerTransform(scale=unreal.Vector(1.0, 1.0, 1.0)))
            # controls copy the bone hierarchy, so each one's offset is its bone's local rest transform
            offset = hierarchy.get_local_transform(b, True) if pkey is not None else hierarchy.get_global_transform(b, True)
            parent_key = pkey or unreal.RigElementKey()
            try:
                ctrl = hc.add_control(f"{bname}_ctrl", parent_key, settings, value,
                                      offset_transform=offset, setup_undo=False)
            except TypeError:
                ctrl = hc.add_control(f"{bname}_ctrl", parent_key, settings, value)
                hierarchy.set_control_offset_transform(ctrl, offset, True, True)
            controls[bname] = ctrl
        _wire(bp, [str(b.name) for b in bones], log)
        for compile_it in (lambda: bp.recompile_vm(), lambda: unreal.BlueprintEditorLibrary.compile_blueprint(bp)):
            try:
                compile_it()
                break
            except Exception:
                continue
        unreal.EditorAssetLibrary.save_loaded_asset(bp, False)
        log.info(f"Control Rig {path}: {len(controls)} FK controls")
    except Exception as exc:
        log.warn(f"Control Rig {path}: the controls could not be set up ({exc}); the asset has the bones only")
    return bp


def _wire(bp, bones, log):
    """Forward Solve: for every bone (parents first) Get Transform of its control -> Set Transform."""
    ctl = bp.get_controller_by_name("RigVMModel") if hasattr(bp, "get_controller_by_name") else None
    if ctl is None:
        ctl = bp.get_controller()
    begin = None
    for node in ctl.get_graph().get_nodes():
        if "BeginExecution" in str(node.get_node_title()) or "BeginExecution" in str(node.get_name()):
            begin = node.get_name()
    prev = f"{begin}.ExecuteContext" if begin else None
    for i, b in enumerate(bones):
        g = ctl.add_unit_node_from_struct_path(GET, "Execute", unreal.Vector2D(200, 150 * i), f"Get_{b}")
        s = ctl.add_unit_node_from_struct_path(SET, "Execute", unreal.Vector2D(600, 150 * i), f"Set_{b}")
        gn, sn = g.get_name(), s.get_name()
        ctl.set_pin_default_value(f"{gn}.Item", f'(Type=Control,Name="{b}_ctrl")', True)
        ctl.set_pin_default_value(f"{gn}.Space", "GlobalSpace", True)
        ctl.set_pin_default_value(f"{sn}.Item", f'(Type=Bone,Name="{b}")', True)
        ctl.set_pin_default_value(f"{sn}.Space", "GlobalSpace", True)
        ctl.set_pin_default_value(f"{sn}.bPropagateToChildren", "True", True)
        ctl.add_link(f"{gn}.Transform", f"{sn}.Value")
        if prev:
            ctl.add_link(prev, f"{sn}.ExecuteContext")
        prev = f"{sn}.ExecuteContext"


def bake_sequence(seq, bindings, log):
    """bindings: [(label, MovieSceneBindingProxy of the character's skeletal mesh)]. Bakes each
    one's animation onto Unreal's FK Control Rig in the open sequence. Returns how many worked."""
    if not bindings:
        return 0
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    try:
        unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(seq)     # the bake needs it open
    except Exception as exc:
        log.warn(f"FK Control Rig: could not open the sequence in Sequencer ({exc})")
        return 0
    rig_class = unreal.FKControlRig.static_class()
    done = 0
    for label, binding in bindings:
        try:
            ok = unreal.ControlRigSequencerLibrary.bake_to_control_rig(
                world, seq, rig_class, unreal.AnimSeqExportOption(), False, 0.001, binding)
        except TypeError:
            ok = unreal.ControlRigSequencerLibrary.bake_to_control_rig(
                world, seq, rig_class, unreal.AnimSeqExportOption(), False, 0.001, binding, True)
        except Exception as exc:
            log.warn(f"character '{label}': baking to the FK Control Rig failed ({exc})")
            continue
        if ok:
            done += 1
        else:
            log.warn(f"character '{label}': Unreal could not bake its animation to the FK Control Rig")
    try:
        unreal.EditorAssetLibrary.save_loaded_asset(seq, False)
    except Exception:
        pass
    if done:
        log.notes.append(f"{done} character animation(s) baked onto FK Control Rig tracks in the Level Sequence "
                         f"(the original animation tracks are kept, switched off)")
    return done
