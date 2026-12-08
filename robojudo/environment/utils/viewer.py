"""Viewer for the MuJoCo simulation environments (MujocoEnv, kinematics debug viz).

Two backends, both from the plain ``mujoco`` package (>=4):

- native: a minimal GLFW window rendered with MuJoCo's classic renderer (mouse camera, no built-in shortcuts, so
  every key reaches RoboJuDo; the MuJoCo simulate viewer has no way to disable its hotkeys);
- web: the MuJoCo Studio web viewer, usable headless (open the printed URL in a browser).

Both expose the same small interface: ``render()``, ``is_alive``, ``close()``, ``look_at()``, ``set_camera()``,
``add_marker()`` and a ``key_event_queue`` with the same event dicts as the old GLFW/pynput path, so
``KeyboardCtrl`` and the policies need no change.
"""

import logging
import os
import queue
import threading
import time

import numpy as np

logger = logging.getLogger(__name__)

WEB_DISTANCE_SCALE = 1.5
WEB_ELEVATION_OFFSET = -10.0  # degrees, more negative = looking down from higher

_GLFW_SPECIAL_KEYS = {256: "Key.esc", 257: "Key.enter", 32: "Key.space"}  # GLFW_KEY_ESCAPE / ENTER / SPACE


class _Markers:
    """Thread-safe store of decorative markers (arrows, spheres, ...), keyed by id."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[int, dict] = {}

    def set(self, **params):
        with self._lock:
            self._items[params.get("id", 0)] = params

    def replace(self, items: dict):
        with self._lock:
            self._items = dict(items)

    def fill(self, geoms, start: int = 0, maxgeom: int | None = None) -> int:
        """Write the markers into ``geoms`` (sequence of MjvGeom, or a callable returning the i-th geom).

        Returns the number of geoms written."""
        import mujoco

        with self._lock:
            items = list(self._items.values())
        n = 0
        for p in items:
            if maxgeom is not None and start + n >= maxgeom:
                break
            geom = geoms(start + n)
            size = np.asarray(p.get("size", 0.1), dtype=float)
            size = np.full(3, float(size)) if size.ndim == 0 else size
            pos = np.asarray(p.get("pos", np.zeros(3)), dtype=float)
            mat = np.asarray(p.get("mat", np.eye(3)), dtype=float).flatten()
            rgba = np.asarray(p.get("rgba", np.ones(4)), dtype=np.float32)
            gtype = int(p.get("type", mujoco.mjtGeom.mjGEOM_BOX))
            mujoco.mjv_initGeom(geom, gtype, size, pos, mat, rgba)
            n += 1
        return n


class _ViewerBase:
    def __init__(self):
        self.key_event_queue: queue.Queue = queue.Queue(maxsize=100)
        self._markers = _Markers()
        self._pending: dict[int, dict] = {}  # markers added since the last render()

    # ---- key events ----
    def _emit_key(self, name: str, pressed: bool):
        event = {"type": "keyboard", "name": name, "pressed": pressed, "timestamp": time.time()}
        try:
            self.key_event_queue.put_nowait(event)
        except queue.Full:
            pass

    # ---- markers ----
    def add_marker(self, **marker_params):
        """Set a marker (kwargs of mjv_initGeom: pos, mat, size, rgba, type, id; `label` is ignored).

        Markers live for one frame: render() shows the markers added since the previous render() and drops the older
        ones, so nothing stays behind when the active policy stops drawing them."""
        self._pending[marker_params.get("id", 0)] = marker_params

    def _commit_markers(self):
        """Call at the start of render()."""
        self._markers.replace(self._pending)
        self._pending = {}

    # ---- interface ----
    @property
    def is_alive(self) -> bool:
        raise NotImplementedError

    @property
    def closed_by_user(self) -> bool:
        """True once the user closed the viewer window (not set by close())."""
        return False

    def render(self):
        raise NotImplementedError

    def close(self):
        pass

    def look_at(self, pos):
        """Move the camera focus (camera follow)."""

    def set_camera(self, distance=None, elevation=None, azimuth=None):
        """Initial camera pose."""


class DummyViewer(_ViewerBase):
    """No viewer (viewer="none")."""

    @property
    def is_alive(self) -> bool:
        return False

    def render(self):
        pass


class NativeViewer(_ViewerBase):
    """Minimal native window (GLFW + MuJoCo classic renderer), driven from the calling (main) thread.

    Mouse: left drag rotate, right drag move, middle drag / scroll zoom. Keys: press (incl. OS key repeat) and
    release events; the window has no shortcuts of its own. ``render()`` polls the window events.
    """

    def __init__(self, model, data, width: int = 1200, height: int = 900):
        super().__init__()
        import glfw
        import mujoco

        self._glfw, self._mj = glfw, mujoco
        self._model, self._data = model, data
        if not glfw.init():
            raise RuntimeError("Could not initialize GLFW (no display?)")
        self._window = glfw.create_window(width, height, "RoboJuDo", None, None)
        if not self._window:
            glfw.terminate()
            raise RuntimeError("Could not create the GLFW window (no display?)")
        glfw.make_context_current(self._window)
        glfw.swap_interval(1)

        self._cam = mujoco.MjvCamera()
        self._opt = mujoco.MjvOption()
        self._scn = mujoco.MjvScene(model, maxgeom=20000)
        self._ctx = mujoco.MjrContext(model, mujoco.mjtFontScale.mjFONTSCALE_150)
        mujoco.mjv_defaultFreeCamera(model, self._cam)

        self._closed_by_user = False
        self._mouse = {"left": False, "middle": False, "right": False, "x": 0.0, "y": 0.0}
        glfw.set_key_callback(self._window, self._on_key)
        glfw.set_mouse_button_callback(self._window, self._on_mouse_button)
        glfw.set_cursor_pos_callback(self._window, self._on_cursor)
        glfw.set_scroll_callback(self._window, self._on_scroll)

    # ---- window callbacks ----
    def _on_key(self, window, key, scancode, action, mods):
        name = self._glfw.get_key_name(key, scancode) or _GLFW_SPECIAL_KEYS.get(key)
        if name is not None:
            # key repeat counts as pressed again (held keys, e.g. walking)
            self._emit_key(name, action != self._glfw.RELEASE)

    def _on_mouse_button(self, window, button, action, mods):
        glfw = self._glfw
        down = action == glfw.PRESS
        self._mouse["left"] = down if button == glfw.MOUSE_BUTTON_LEFT else self._mouse["left"]
        self._mouse["middle"] = down if button == glfw.MOUSE_BUTTON_MIDDLE else self._mouse["middle"]
        self._mouse["right"] = down if button == glfw.MOUSE_BUTTON_RIGHT else self._mouse["right"]
        self._mouse["x"], self._mouse["y"] = glfw.get_cursor_pos(window)

    def _on_cursor(self, window, xpos, ypos):
        m = self._mouse
        dx, dy = xpos - m["x"], ypos - m["y"]
        m["x"], m["y"] = xpos, ypos
        if not (m["left"] or m["middle"] or m["right"]):
            return
        glfw, mj = self._glfw, self._mj
        _, height = glfw.get_window_size(window)
        shift = glfw.get_key(window, glfw.KEY_LEFT_SHIFT) == glfw.PRESS or (
            glfw.get_key(window, glfw.KEY_RIGHT_SHIFT) == glfw.PRESS
        )
        if m["right"]:
            action = mj.mjtMouse.mjMOUSE_MOVE_H if shift else mj.mjtMouse.mjMOUSE_MOVE_V
        elif m["left"]:
            action = mj.mjtMouse.mjMOUSE_ROTATE_H if shift else mj.mjtMouse.mjMOUSE_ROTATE_V
        else:
            action = mj.mjtMouse.mjMOUSE_ZOOM
        mj.mjv_moveCamera(self._model, action, dx / height, dy / height, self._cam)

    def _on_scroll(self, window, xoffset, yoffset):
        self._mj.mjv_moveCamera(self._model, self._mj.mjtMouse.mjMOUSE_ZOOM, 0, -0.05 * yoffset, self._cam)

    # ---- interface ----
    @property
    def is_alive(self) -> bool:
        return self._window is not None

    @property
    def closed_by_user(self) -> bool:
        return self._closed_by_user

    def render(self):
        if self._window is None:
            return
        self._commit_markers()
        glfw, mj = self._glfw, self._mj
        glfw.poll_events()
        if glfw.window_should_close(self._window):  # close button
            self._closed_by_user = True
            self.close()
            return
        width, height = glfw.get_framebuffer_size(self._window)
        viewport = mj.MjrRect(0, 0, width, height)
        mj.mjv_updateScene(self._model, self._data, self._opt, None, self._cam, mj.mjtCatBit.mjCAT_ALL, self._scn)
        scn = self._scn

        def next_geom(_i):
            geom = scn.geoms[scn.ngeom]
            scn.ngeom += 1
            return geom

        self._markers.fill(next_geom, maxgeom=scn.maxgeom - scn.ngeom)
        mj.mjr_render(viewport, scn, self._ctx)
        glfw.swap_buffers(self._window)

    def close(self):
        if self._window is not None:
            self._glfw.destroy_window(self._window)
            self._window = None

    def look_at(self, pos):
        self._cam.lookat[:] = np.asarray(pos, dtype=float)

    def set_camera(self, distance=None, elevation=None, azimuth=None):
        for name, value in (("distance", distance), ("elevation", elevation), ("azimuth", azimuth)):
            if value is not None:
                setattr(self._cam, name, value)


def _web_key_table():
    """imgui key -> RoboJuDo key name (same names as the GLFW path)."""
    from mujoco.studio.dear_imgui import dear_imgui as imgui

    table = {getattr(imgui.Key, c.upper()): c for c in "abcdefghijklmnopqrstuvwxyz"}
    table.update({getattr(imgui.Key, f"N{d}"): str(d) for d in range(10)})
    table.update(
        {
            imgui.Key.Escape: "Key.esc",
            imgui.Key.Enter: "Key.enter",
            imgui.Key.Space: "Key.space",
            imgui.Key.LeftBracket: "[",
            imgui.Key.RightBracket: "]",
            imgui.Key.Semicolon: ";",
            imgui.Key.Apostrophe: "'",
            imgui.Key.Comma: ",",
            imgui.Key.Period: ".",
            imgui.Key.Slash: "/",
            imgui.Key.Minus: "-",
            imgui.Key.Equal: "=",
        }
    )
    return table


def _make_web_plugin(markers: _Markers, emit_key, camera: dict):
    """Studio viewer plugin (runs in the viewer thread): draws the markers and forwards browser key events."""
    from mujoco.studio import messages, plugin
    from mujoco.studio.dear_imgui import dear_imgui as imgui

    class RoboJudoPlugin(plugin.ViewerPlugin):
        def __init__(self):
            self._keys = _web_key_table()
            self._down = dict.fromkeys(self._keys.values(), False)
            self._camera_done = False

        @messages.handler
        def on_update(self, _: messages.UpdateEvent) -> None:
            import mujoco

            if not self._camera_done and self.viewer.model is not None and self.viewer.model.nbody > 1:
                # once: camera that follows the first body (the robot base); the browser can still orbit/zoom
                cam = self.viewer.camera
                cam.type = mujoco.mjtCamera.mjCAMERA_TRACKING
                cam.trackbodyid = 1
                for name, value in camera.items():
                    setattr(cam, name, value)
                self._camera_done = True

            extra = self.viewer.extra_geoms
            extra.clear()

            def new_geom(_i):
                geom = mujoco.MjvGeom()
                extra.append(geom)
                return geom

            # mjv_initGeom fills the geom in place; new_geom appends a fresh MjvGeom per marker
            markers.fill(new_geom)

            for key, name in self._keys.items():
                down = bool(imgui.IsKeyDown(key))
                if down != self._down[name]:
                    self._down[name] = down
                    emit_key(name, down)

    return RoboJudoPlugin()


class WebViewer(_ViewerBase):
    """MuJoCo Studio web viewer: works headless, open the printed URL in a browser.

    Keys: real press and release events from the browser (the page needs focus).
    The camera follows the robot base (MuJoCo tracking camera) from the initial pose given by ``set_camera``;
    the mouse in the browser can still orbit and zoom.
    """

    def __init__(self, model, data):
        super().__init__()
        from mujoco.studio import launch_web, viewer_protocol

        self._model, self._data = model, data
        self._camera: dict = {}
        config = viewer_protocol.ViewerConfig(gfx="web", title="RoboJuDo", http_port=0)  # 0: first free port >= 8080
        self._handle = launch_web.launch(
            config, plugins=[_make_web_plugin(self._markers, self._emit_key, self._camera)]
        )
        self._handle.set_model(model, data=data)

    @property
    def is_alive(self) -> bool:
        return self._handle.is_running()

    def set_camera(self, distance=None, elevation=None, azimuth=None):
        """Initial camera (applied once, the camera then follows the robot base).

        The web view starts a bit farther and higher than the native window (WEB_DISTANCE_SCALE, WEB_ELEVATION_OFFSET).
        """
        if distance is not None:
            distance = distance * WEB_DISTANCE_SCALE
        if elevation is not None:
            elevation = elevation + WEB_ELEVATION_OFFSET
        values = {"distance": distance, "elevation": elevation, "azimuth": azimuth}
        self._camera.update({k: v for k, v in values.items() if v is not None})

    def render(self):
        self._commit_markers()
        self._handle.sync(self._model, self._data)

    def close(self):
        self._handle.close()


def make_viewer(model, data, mode: str = "auto") -> _ViewerBase:
    """mode: "auto" (native window if a display is available, else web), "native", "web" or "none"."""
    if mode == "auto":
        mode = "native" if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) else "web"
        logger.info(f"[Viewer] auto mode -> {mode}")
    if mode == "native":
        return NativeViewer(model, data)
    if mode == "web":
        return WebViewer(model, data)
    if mode == "none":
        return DummyViewer()
    raise ValueError(f"Unknown viewer mode: {mode}")
