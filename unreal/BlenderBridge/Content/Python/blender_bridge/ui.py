"""Advanced Import window (PySide6 / Qt).

PySide6 is not part of Unreal, so the first time the window is opened the plugin offers to
install it (one time, into ~/.local/share/blender_bridge, shared by all projects). The Qt event
loop is driven from Unreal's own tick, so the window lives happily next to the editor."""
import json
import os
import subprocess
import sys

import unreal

PYSIDE = "PySide6-Essentials"
_state = {"app": None, "tick": None, "window": None, "busy": False, "throttle": None}


# --------------------------------------------------------------------------- PySide6 install
def _lib_dir():
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "blender_bridge", f"python{sys.version_info.major}.{sys.version_info.minor}")


def _python():
    try:
        path = unreal.get_interpreter_executable_path()
        if path and os.path.isfile(path):
            return path
    except Exception:
        pass
    engine = unreal.Paths.convert_relative_path_to_full(unreal.Paths.engine_dir())
    for rel in ("Binaries/ThirdParty/Python3/Linux/bin/python3", "Binaries/ThirdParty/Python3/Win64/python.exe",
                "Binaries/ThirdParty/Python3/Mac/bin/python3"):
        p = os.path.join(engine, rel)
        if os.path.isfile(p):
            return p
    return None


def _have_pyside():
    lib = _lib_dir()
    if os.path.isdir(lib) and lib not in sys.path:
        sys.path.append(lib)
    try:
        import PySide6.QtWidgets  # noqa: F401
        return True
    except Exception:
        return False


def _ask(title, text):
    r = unreal.EditorDialog.show_message(title, text, unreal.AppMsgType.YES_NO)
    return r == unreal.AppReturnType.YES


def ensure_pyside():
    if _have_pyside():
        return True
    py = _python()
    lib = _lib_dir()
    cmd = [py or "<Unreal's python3>", "-m", "pip", "install", "--upgrade", "--target", lib, PYSIDE]
    if not _ask("Blender Bridge: install PySide6?",
                "The Advanced Import window uses PySide6 (Qt), which Unreal does not include.\n\n"
                f"Install it now? This is a one-time download of about 250 MB into\n{lib}\n"
                "and is shared by all your projects."):
        return False
    if py is None:
        unreal.EditorDialog.show_message("PySide6", "Could not find Unreal's Python to install PySide6 with.",
                                         unreal.AppMsgType.OK)
        return False
    os.makedirs(lib, exist_ok=True)
    with unreal.ScopedSlowTask(1, "Installing PySide6 (one time, about a minute)...") as task:
        task.make_dialog(False)
        task.enter_progress_frame(1)
        env = dict(os.environ, PYTHONNOUSERSITE="1")
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if r.returncode != 0 or not _have_pyside():
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-8:]
        unreal.log_warning("[BlenderBridge] PySide6 install failed:\n" + (r.stderr or r.stdout))
        unreal.EditorDialog.show_message(
            "PySide6 install failed",
            "Installing PySide6 did not work:\n\n" + "\n".join(tail) +
            "\n\nYou can run this yourself in a terminal, then open Advanced Import again:\n\n" + " ".join(
                f'"{c}"' if " " in c else c for c in cmd), unreal.AppMsgType.OK)
        return False
    return True


# --------------------------------------------------------------------------- Qt loop
def _tick(_delta):
    app = _state["app"]
    if app is None or _state["busy"]:
        return
    try:
        app.processEvents()
    except Exception:
        pass
    if _state["window"] is None or not _state["window"].isVisible():
        _stop_loop()


def _start_loop():
    from PySide6 import QtWidgets
    if os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([sys.argv[0] if sys.argv else "unreal"])
    app.setQuitOnLastWindowClosed(False)
    _state["app"] = app
    if _state["tick"] is None:
        _state["tick"] = unreal.register_slate_post_tick_callback(_tick)
    _throttle(False)


def _throttle(on):
    """While the window has focus Unreal is 'in the background' and would slow its ticks down,
    which would make the Qt window sluggish; switch that off while the window is open."""
    try:
        cdo = unreal.get_default_object(unreal.EditorPerformanceSettings)
        if not on:
            if _state["throttle"] is None:
                _state["throttle"] = bool(cdo.get_editor_property("throttle_cpu_when_not_foreground"))
            cdo.set_editor_property("throttle_cpu_when_not_foreground", False)
        elif _state["throttle"] is not None:
            cdo.set_editor_property("throttle_cpu_when_not_foreground", _state["throttle"])
            _state["throttle"] = None
    except Exception:
        pass


def _stop_loop():
    _throttle(True)
    if _state["tick"] is not None:
        try:
            unreal.unregister_slate_post_tick_callback(_state["tick"])
        except Exception:
            pass
        _state["tick"] = None


def _run_later(fn):
    """Run fn on Unreal's next tick, outside Qt (the import shows its own Unreal progress dialog)."""
    handle = {}

    def once(_delta):
        unreal.unregister_slate_post_tick_callback(handle["h"])
        _state["busy"] = True
        try:
            fn()
        finally:
            _state["busy"] = False

    handle["h"] = unreal.register_slate_post_tick_callback(once)


# --------------------------------------------------------------------------- entry point
def open_advanced(manifest_path=None):
    from . import importer
    if manifest_path is None:
        try:
            with open(importer.POINTER_FILE, encoding="utf-8") as f:
                manifest_path = json.load(f).get("manifest", "")
        except (OSError, ValueError):
            manifest_path = ""
    if not ensure_pyside():
        return
    _start_loop()
    from .ui_window import AdvancedImportWindow
    if _state["window"] is not None:
        try:
            _state["window"].close()
        except Exception:
            pass

    def run_import(path, options):
        _run_later(lambda: importer.import_manifest(path, options))

    win = AdvancedImportWindow(manifest_path, run_import)
    _state["window"] = win
    win.show()
    win.raise_()
    win.activateWindow()
