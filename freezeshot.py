#!/usr/bin/env python3
"""freezeshot: a fast screenshot tool for Hyprland. Freeze the screen, drag an area or click a window, done.

  drag          that area                 click     the window under the mouse
  Space         whole screen              Esc       cancel (right click too)
  hold Shift    when letting go: draw on it first

The result is copied and saved. Clicking the popup opens it for drawing.
Runs as a D-Bus service (dev.freezeshot) so it opens instantly; the freezeshot command triggers it.
The first use asks where to save. Settings: `freezeshot settings` or ~/.config/freezeshot/config.ini
"""
import configparser
import ctypes
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time

ctypes.CDLL("libgtk4-layer-shell.so")  # has to be loaded before GTK

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Graphene, Gsk, Gtk, Pango  # noqa: E402
from gi.repository import Gtk4LayerShell as Layer  # noqa: E402

CONFIG = os.path.join(GLib.get_user_config_dir(), "freezeshot", "config.ini")
PICTURES = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) or os.path.expanduser("~/Pictures")
# An empty save_dir means: only copy
DEFAULTS = {"save_dir": os.path.join(PICTURES, "Screenshots"), "accent": "#7aa2f7", "accent2": "#bb9af7"}
COLORS = ["#f7768e", "#e0af68", "#9ece6a", "#7aa2f7", "#ffffff"]
TOOLS = [("pen", "✎", "Pen (P)"), ("arrow", "↗", "Arrow (A)"), ("box", "▢", "Box (B)"), ("hide", "▦", "Hide (H)")]
DIM = 0.45
CLICK_DISTANCE = 5

CSS = """
window.freezeshot { background: transparent; }
.pill, .tools {
  background-color: rgba(26, 27, 38, 0.95);
  border: 2px solid alpha(ACCENT_1, 0.60);
  border-radius: 14px;
  color: #c0caf5;
}
.pill { padding: 8px 18px; font-size: 14px; }
.tools { padding: 6px; }
window.setup { background: #1a1b26; color: #c0caf5; }
.setup .title { font-size: 24px; font-weight: 800; }
.setup .dim { color: #7a84ad; font-size: 13px; }
.setup .error { color: #f7768e; font-size: 13px; }
.setup button { border: none; box-shadow: none; background: #24283b; color: #c0caf5; border-radius: 12px; }
.setup button:hover { background: #2c3149; }
.setup button.choice { padding: 14px 18px; border: 2px solid transparent; }
.setup button.choice:checked { border-color: ACCENT_1; background: #2c3149; }
.setup button.choice .name { font-size: 15px; font-weight: 700; }
.setup button.go { background: ACCENT_1; color: #1a1b26; font-weight: 700; padding: 10px 26px; }
.setup button.go:hover { background: ACCENT_2; }
.tools button {
  min-width: 38px; min-height: 38px; padding: 0; border: none; box-shadow: none;
  border-radius: 9px; background: transparent; color: #c0caf5;
  font-size: 19px;
}
.tools button:hover { background: rgba(255, 255, 255, 0.10); }
.tools button.on { background: ACCENT_1; color: #1a1b26; }
.tools button.color.on { background: rgba(255, 255, 255, 0.22); }
.tools button.done { background: ACCENT_2; color: #1a1b26; padding: 0 14px; font-size: 15px; }
"""


def settings():
    """Read on every screenshot, so changes apply right away."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_dict({"freezeshot": DEFAULTS})
    try:
        parser.read(CONFIG)
    except configparser.Error as e:
        print(f"ignoring {CONFIG}: {e}", file=sys.stderr)
    return parser["freezeshot"]


def save_settings(**changes):
    config = settings()
    config.update(changes)
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG, "w") as f:
        config.parser.write(f)


def tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def notify(*args):
    """Show a popup. Returns the action that was clicked, if any."""
    return subprocess.run(["notify-send", "-a", "freezeshot", *args], capture_output=True, text=True).stdout.strip()


def rgba(text, alpha=1.0):
    color = Gdk.RGBA()
    color.parse(text)
    color.alpha = alpha
    return color


def rect(x, y, w, h):
    return Graphene.Rect().init(x, y, w, h)


def hyprctl(what):
    return json.loads(subprocess.run(["hyprctl", what, "-j"], capture_output=True, text=True, check=True).stdout)


def grab():
    """Capture the focused monitor and the window positions on it."""
    monitor = next(m for m in hyprctl("monitors") if m["focused"])
    shot = subprocess.Popen(["grim", "-t", "ppm", "-o", monitor["name"], "-"], stdout=subprocess.PIPE)
    clients = hyprctl("clients")
    ppm = shot.communicate()[0]
    if shot.returncode:
        raise RuntimeError("grim could not capture the screen")
    _magic, size, _depth, _ = ppm.split(b"\n", 3)
    width, height = map(int, size.split())

    # Names, because special workspaces have no id
    special = monitor["specialWorkspace"]["name"]
    shown = {monitor["activeWorkspace"]["name"], special} - {""}
    windows = [c for c in clients if c["mapped"] and not c["hidden"] and c["monitor"] == monitor["id"]
               and (c["workspace"]["name"] in shown or c["pinned"])]
    # Topmost first
    windows.sort(key=lambda c: (c["workspace"]["name"] != special, not c["pinned"], not c["fullscreen"],
                                not c["floating"], c["focusHistoryID"]))
    return {
        "monitor": monitor["name"],
        "pixels": GLib.Bytes.new(ppm[-width * height * 3:]),
        "size": (width, height),
        "scale": monitor["scale"],
        "windows": [(c["at"][0] - monitor["x"], c["at"][1] - monitor["y"], *c["size"]) for c in windows],
    }


class View(Gtk.Widget):
    """Draws the frozen screen, the selection and the drawings.

    Coordinates are logical, like the mouse. Only cropping and exporting use real pixels (see pixels_of).
    """

    def __init__(self, app):
        super().__init__(hexpand=True, vexpand=True, focusable=True)
        self.app = app
        self.set_cursor_from_name("crosshair")
        self.texture = None

        drag = Gtk.GestureDrag(button=1)
        drag.connect("drag-begin", lambda g, x, y: self.press(x, y))
        drag.connect("drag-update", lambda g, dx, dy: self.drag(dx, dy))
        drag.connect("drag-end", lambda g, dx, dy: self.release(
            dx, dy, bool(g.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK)))
        self.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: self.hover(x, y))
        motion.connect("enter", lambda _c, x, y: self.hover(x, y))
        self.add_controller(motion)
        self.add_tick_callback(self.tick)

    def load(self, frame, accent):
        self.frame = frame
        self.scale = frame["scale"]
        self.windows = frame["windows"]
        self.pw, self.ph = frame["size"]
        self.w, self.h = round(self.pw / self.scale), round(self.ph / self.scale)
        self.texture = Gdk.MemoryTexture.new(self.pw, self.ph, Gdk.MemoryFormat.R8G8B8, frame["pixels"], self.pw * 3)
        self.pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
            frame["pixels"], GdkPixbuf.Colorspace.RGB, False, 8, self.pw, self.ph, self.pw * 3)
        self.drawing = False       # drawing on a finished selection?
        self.start = None          # where the mouse went down
        self.selection = None      # (x, y, w, h)
        self.target = None         # window under the mouse
        self.shown = None          # highlight rectangle, glides towards the target
        self.fade = 0.0
        self.last = 0
        self.shapes = []
        self.shape = None
        self.tool, self.color = "pen", COLORS[0]
        self.accent = rgba(accent)

    # --- input

    def hover(self, x, y):
        if self.texture is None or self.drawing or self.start:
            return
        self.target = next((w for w in self.windows if w[0] <= x < w[0] + w[2] and w[1] <= y < w[1] + w[3]),
                           (0, 0, self.w, self.h))

    def press(self, x, y):
        self.start = (x, y)
        if self.drawing:
            self.shape = {"tool": self.tool, "color": self.color, "points": [(x, y), (x, y)]}

    def drag(self, dx, dy):
        if not self.start:
            return
        x0, y0 = self.start
        x, y = x0 + dx, y0 + dy
        if self.drawing:
            if self.shape["tool"] == "pen":
                self.shape["points"].append((x, y))
            else:
                self.shape["points"][1] = (x, y)
        elif self.selection or max(abs(dx), abs(dy)) >= CLICK_DISTANCE:
            self.selection = self.between((x0, y0), (x, y))
        self.queue_draw()

    def release(self, dx, dy, draw):
        if not self.start:
            return
        self.drag(dx, dy)
        x0, y0 = self.start
        self.start = None
        if self.drawing:
            if self.shape["tool"] == "pen" or max(abs(dx), abs(dy)) >= CLICK_DISTANCE:
                if self.shape["tool"] == "hide":
                    self.shape["mosaic"] = self.mosaic(self.between(*self.shape["points"]))
                self.shapes.append(self.shape)
            self.shape = None
            self.queue_draw()
            return
        if not self.selection:
            self.hover(x0, y0)
            self.selection = self.clamp(self.target)
        if self.selection[2] < 2 or self.selection[3] < 2:
            self.selection = None
        elif draw:
            self.app.start_drawing()
        else:
            self.app.finish()

    def clamp(self, r):
        x, y = max(0, round(r[0])), max(0, round(r[1]))
        return x, y, min(self.w, round(r[0] + r[2])) - x, min(self.h, round(r[1] + r[3])) - y

    def between(self, a, b):
        return self.clamp((min(a[0], b[0]), min(a[1], b[1]), abs(a[0] - b[0]), abs(a[1] - b[1])))

    def pixels_of(self, r):
        """Logical rectangle to image pixels, kept inside the image."""
        x, y = round(r[0] * self.scale), round(r[1] * self.scale)
        right, bottom = round((r[0] + r[2]) * self.scale), round((r[1] + r[3]) * self.scale)
        return x, y, min(self.pw, right) - x, min(self.ph, bottom) - y

    def mosaic(self, r):
        """Big averaged blocks, so hidden text can't be read back."""
        x, y, w, h = self.pixels_of(r)
        if w < 1 or h < 1:
            return None
        block = round(28 * self.scale)
        small = self.pixbuf.new_subpixbuf(x, y, w, h).scale_simple(
            max(1, w // block), max(1, h // block), GdkPixbuf.InterpType.BILINEAR)
        return Gdk.MemoryTexture.new(small.get_width(), small.get_height(), Gdk.MemoryFormat.R8G8B8,
                                     small.read_pixel_bytes(), small.get_rowstride())

    # --- drawing

    def tick(self, _widget, clock):
        if self.texture is None:
            return True
        now = clock.get_frame_time()
        dt = min(0.05, (now - self.last) / 1e6) if self.last else 0
        self.last = now
        if self.fade < 1:
            self.fade = min(1.0, self.fade + dt / 0.12)
            self.queue_draw()
        if not self.selection and self.target:
            if self.shown is None:
                self.shown = self.target
                self.queue_draw()
            elif self.shown != self.target:
                k = 1 - math.exp(-dt * 28)
                self.shown = tuple(a + (b - a) * k for a, b in zip(self.shown, self.target))
                if all(abs(a - b) < 0.5 for a, b in zip(self.shown, self.target)):
                    self.shown = self.target
                self.queue_draw()
        return True

    def do_snapshot(self, s):
        if self.texture is None:
            return
        W, H = self.w, self.h
        s.append_texture(self.texture, rect(0, 0, W, H))
        dim = rgba("#0b0c12", DIM * self.fade)
        r = self.selection or self.shown
        if not r:
            s.append_color(dim, rect(0, 0, W, H))
            return
        x, y, w, h = r
        if self.shapes or self.shape:
            s.push_clip(rect(x, y, w, h))
            self.draw_shapes(s, self.shapes + ([self.shape] if self.shape else []))
            s.pop()
        for part in ((0, 0, W, y), (0, y + h, W, H - y - h), (0, y, x, h), (x + w, y, W - x - w, h)):
            if part[2] > 0 and part[3] > 0:
                s.append_color(dim, rect(*part))
        outline = Gsk.RoundedRect()
        outline.init_from_rect(rect(x - 2, y - 2, w + 4, h + 4), 3)
        s.append_border(outline, [2] * 4, [self.accent] * 4)
        if self.selection and not self.drawing:
            self.draw_size(s, x, y, w, h)

    def draw_size(self, s, x, y, w, h):
        pw, ph = self.pixels_of((x, y, w, h))[2:]
        layout = self.create_pango_layout(f"{pw} × {ph}")
        layout.set_font_description(Pango.FontDescription("monospace 11"))
        tw, th = layout.get_pixel_size()
        px = min(max(x, 0), self.w - tw - 16)
        py = y - th - 16 if y > th + 20 else y + 8
        box = Gsk.RoundedRect()
        box.init_from_rect(rect(px, py, tw + 16, th + 8), 7)
        s.push_rounded_clip(box)
        s.append_color(rgba("#1a1b26", 0.95), box.bounds)
        s.pop()
        s.save()
        s.translate(Graphene.Point().init(px + 8, py + 4))
        s.append_layout(layout, rgba("#c0caf5"))
        s.restore()

    def draw_shapes(self, s, shapes):
        stroke = Gsk.Stroke.new(4)
        stroke.set_line_cap(Gsk.LineCap.ROUND)
        stroke.set_line_join(Gsk.LineJoin.ROUND)
        for shape in shapes:
            points, color = shape["points"], rgba(shape["color"])
            a, b = points[0], points[-1]
            path = Gsk.PathBuilder.new()
            if shape["tool"] == "hide":
                x, y, w, h = self.between(a, b)
                if shape.get("mosaic"):
                    s.append_scaled_texture(shape["mosaic"], Gsk.ScalingFilter.NEAREST, rect(x, y, w, h))
                elif w and h:
                    s.append_color(rgba("#1a1b26", 0.8), rect(x, y, w, h))
                continue
            if shape["tool"] == "box":
                x, y, w, h = self.between(a, b)
                path.add_rect(rect(x, y, w, h))
            elif shape["tool"] == "arrow":
                length = math.dist(a, b)
                if length < 1:
                    continue
                ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
                head = min(22, length)
                base = (b[0] - ux * head, b[1] - uy * head)
                tip = Gsk.PathBuilder.new()
                tip.move_to(*b)
                tip.line_to(base[0] - uy * head * 0.45, base[1] + ux * head * 0.45)
                tip.line_to(base[0] + uy * head * 0.45, base[1] - ux * head * 0.45)
                tip.close()
                s.append_fill(tip.to_path(), Gsk.FillRule.WINDING, color)
                path.move_to(*a)
                path.line_to(*base)
            else:  # pen: curve through the midpoints, so fast strokes stay round
                path.move_to(*a)
                for p, q in zip(points, points[1:]):
                    path.quad_to(*p, (p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
                path.line_to(*b)
            s.append_stroke(path.to_path(), stroke, color)

    def export(self):
        """Return a function that writes the result to a path (safe to run in a thread)."""
        x, y, w, h = self.pixels_of(self.selection)
        if not self.shapes:
            part = self.pixbuf.new_subpixbuf(x, y, w, h)
            return lambda path: part.savev(path, "png", ["compression"], ["3"])
        s = Gtk.Snapshot()
        s.scale(self.scale, self.scale)
        s.append_texture(self.texture, rect(0, 0, self.w, self.h))
        self.draw_shapes(s, self.shapes)
        data = self.get_native().get_renderer().render_texture(s.to_node(), rect(x, y, w, h)).save_to_png_bytes()

        def write(path):
            with open(path, "wb") as f:
                f.write(data.get_data())
        return write


class Setup(Gtk.Window):
    """Asks where screenshots should go. Shown on first use and by `freezeshot settings`."""

    def __init__(self, app, first, done):
        super().__init__(application=app, title="freezeshot", resizable=False)  # fixed size: Hyprland floats it
        self.add_css_class("setup")
        self.done = done
        saved = settings()["save_dir"]
        standard = DEFAULTS["save_dir"]
        self.folder = os.path.expanduser(saved) if saved else standard

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, width_request=500,
                      margin_top=30, margin_bottom=26, margin_start=32, margin_end=32)
        box.append(self.text("Where should your screenshots go?", "title"))
        box.append(self.text("They are always copied, so you can paste them right away.", "dim"))
        spacer = Gtk.Box(height_request=6)
        box.append(spacer)

        custom = bool(saved) and self.folder != standard
        self.standard = self.choice(box, "Screenshots folder", tilde(standard))
        self.other = self.choice(box, "Another folder…", tilde(self.folder) if custom else "Pick one yourself")
        self.nowhere = self.choice(box, "Nowhere", "Only copy, don't save a file")
        (self.nowhere if not saved else self.other if custom else self.standard).set_active(True)
        self.other.connect("clicked", lambda *_: self.browse())

        self.error = self.text("", "error")
        self.error.set_visible(False)
        box.append(self.error)
        row = Gtk.Box(spacing=12, margin_top=10)
        tip = self.text("Change it later with: freezeshot settings" if first else "", "dim")
        tip.set_hexpand(True)
        row.append(tip)
        go = Gtk.Button(label="Take a screenshot" if first else "Save")
        go.add_css_class("go")
        go.connect("clicked", lambda *_: self.accept())
        row.append(go)
        box.append(row)
        self.set_child(box)
        self.set_default_widget(go)
        go.grab_focus()

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, key, *_: key == Gdk.KEY_Escape and (self.close() or True))
        self.add_controller(keys)

    @staticmethod
    def text(label, css):
        widget = Gtk.Label(label=label, xalign=0, wrap=True, max_width_chars=50)
        widget.add_css_class(css)
        return widget

    def choice(self, box, name, detail):
        lines = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        lines.append(self.text(name, "name"))
        button = Gtk.ToggleButton(child=lines, group=getattr(self, "standard", None))
        button.detail = self.text(detail, "dim")
        lines.append(button.detail)
        button.add_css_class("choice")
        box.append(button)
        return button

    def browse(self):
        start = self.folder
        while not os.path.isdir(start):
            start = os.path.dirname(start)
        dialog = Gtk.FileDialog(title="Save screenshots in", initial_folder=Gio.File.new_for_path(start))
        dialog.select_folder(self, None, self.picked)

    def picked(self, dialog, result):
        try:
            self.pick(dialog.select_folder_finish(result).get_path())
        except GLib.Error:  # cancelled
            if self.other.detail.get_label() == "Pick one yourself":
                self.standard.set_active(True)

    def pick(self, path):
        self.folder = path
        self.other.detail.set_label(tilde(path))
        self.error.set_visible(False)

    def accept(self):
        folder = "" if self.nowhere.get_active() else self.folder if self.other.get_active() else DEFAULTS["save_dir"]
        if folder:
            try:
                os.makedirs(folder, exist_ok=True)
                with tempfile.TemporaryFile(dir=folder):
                    pass
            except OSError as e:
                self.error.set_label(f"Can't save there: {e.strerror}")
                self.error.set_visible(True)
                return
        save_settings(save_dir=tilde(folder))
        self.close()
        self.done()


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="dev.freezeshot")
        self.win = None
        self.busy = False

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.hold()  # stay loaded, so the next screenshot opens instantly
        self.css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.setup = None
        action = Gio.SimpleAction(name="settings")
        action.connect("activate", lambda *_: self.show_setup())
        self.add_action(action)
        self.build()

    def load_css(self):
        config = settings()
        css = CSS.replace("ACCENT_1", config["accent"]).replace("ACCENT_2", config["accent2"])
        self.css.load_from_data(css.encode())
        return config

    def show_setup(self, first=False):
        if self.win.get_visible():
            return
        if not self.setup:
            self.load_css()
            # Leave the window time to disappear before the first screenshot
            self.setup = Setup(self, first, lambda: first and GLib.timeout_add(350, self.capture))
            self.setup.connect("close-request", lambda *_: setattr(self, "setup", None))
        self.setup.present()

    def build(self):
        self.win = win = Gtk.Window(application=self, decorated=False)
        win.add_css_class("freezeshot")
        Layer.init_for_window(win)
        Layer.set_namespace(win, "freezeshot")
        Layer.set_layer(win, Layer.Layer.OVERLAY)
        Layer.set_exclusive_zone(win, -1)
        Layer.set_keyboard_mode(win, Layer.KeyboardMode.EXCLUSIVE)
        for edge in (Layer.Edge.TOP, Layer.Edge.BOTTOM, Layer.Edge.LEFT, Layer.Edge.RIGHT):
            Layer.set_anchor(win, edge, True)

        self.view = View(self)
        self.hint = Gtk.Label(label="Drag an area  ·  Click a window  ·  Space: whole screen  ·  Hold Shift: draw on it",
                              halign=Gtk.Align.CENTER, valign=Gtk.Align.START, margin_top=24, can_target=False)
        self.hint.add_css_class("pill")
        self.tools = self.build_tools()
        overlay = Gtk.Overlay(child=self.view)
        overlay.add_overlay(self.hint)
        overlay.add_overlay(self.tools)
        win.set_child(overlay)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.key)
        win.add_controller(keys)
        cancel = Gtk.GestureClick(button=3)
        cancel.connect("pressed", lambda *_: self.close())
        win.add_controller(cancel)

    def build_tools(self):
        box = Gtk.Box(spacing=4, halign=Gtk.Align.START, valign=Gtk.Align.START, visible=False)
        box.add_css_class("tools")
        box.set_cursor_from_name("default")
        self.tool_buttons, self.color_buttons = {}, {}

        def button(label, tip, action, css=None):
            b = Gtk.Button(label=label, tooltip_text=tip, focusable=False)
            if css:
                b.add_css_class(css)
            b.connect("clicked", lambda *_: action())
            box.append(b)
            return b

        for name, icon, tip in TOOLS:
            self.tool_buttons[name] = button(icon, tip, lambda n=name: self.choose(tool=n))
        for n, color in enumerate(COLORS, 1):
            b = button("", f"Colour {n}", lambda c=color: self.choose(color=c), "color")
            b.get_child().set_markup(f'<span foreground="{color}">●</span>')
            self.color_buttons[color] = b
        button("↶", "Undo (Ctrl+Z)", self.undo)
        button("Copy", "Copy and save (Enter)", self.finish, "done")
        return box

    def choose(self, tool=None, color=None):
        self.view.tool = tool or self.view.tool
        self.view.color = color or self.view.color
        for chosen, buttons in ((self.view.tool, self.tool_buttons), (self.view.color, self.color_buttons)):
            for name, b in buttons.items():
                (b.add_css_class if name == chosen else b.remove_css_class)("on")

    def undo(self):
        if self.view.shapes:
            self.view.shapes.pop()
            self.view.queue_draw()

    # --- life cycle

    def do_activate(self):
        if not os.path.exists(CONFIG):
            self.show_setup(first=True)
        else:
            self.capture()

    def capture(self):
        if self.busy or self.win.get_visible():
            return
        self.busy = True

        def work():
            try:
                frame = grab()
            except Exception as e:  # nothing to freeze; tell the user instead of failing silently
                notify("-u", "critical", "Screenshot failed", str(e) or type(e).__name__)
                frame = None
            GLib.idle_add(self.open, frame)

        threading.Thread(target=work, daemon=True).start()

    def open(self, frame):
        self.busy = False
        if frame:
            config = self.load_css()
            self.view.load(frame, config["accent"])
            for monitor in Gdk.Display.get_default().get_monitors():
                if monitor.get_connector() == frame["monitor"]:
                    Layer.set_monitor(self.win, monitor)
            self.tools.set_visible(False)
            self.hint.set_visible(True)
            self.win.present()
            self.view.grab_focus()

    def close(self):
        self.win.set_visible(False)
        self.view.texture = self.view.frame = self.view.pixbuf = None  # free the frozen screen

    def start_drawing(self):
        view = self.view
        view.drawing = True
        self.hint.set_visible(False)
        self.choose()
        self.tools.set_visible(True)
        width, height = (self.tools.measure(o, -1).natural for o in (Gtk.Orientation.HORIZONTAL, Gtk.Orientation.VERTICAL))
        x, y, w, h = view.selection
        below, above = y + h + 12, y - height - 12
        self.tools.set_margin_start(int(min(max(8, x + w / 2 - width / 2), view.w - width - 8)))
        self.tools.set_margin_top(int(below if below + height < view.h else above if above > 0 else y + h - height - 16))
        view.queue_draw()

    def finish(self):
        view = self.view
        frame, selection, shapes = view.frame, view.selection, view.shapes
        width, height = view.pixels_of(selection)[2:]
        write = view.export()
        self.close()

        def work():
            save_dir = settings()["save_dir"]
            # Only copying? The popup still needs a file for its preview, so keep one until it closes.
            folder = os.path.expanduser(save_dir) if save_dir else GLib.get_user_runtime_dir()
            stem = path = os.path.join(folder, time.strftime("%Y-%m-%d_%H-%M-%S"))
            n = 1
            while os.path.exists(path + ".png"):
                n += 1
                path = f"{stem}_{n}"
            path += ".png"
            try:
                os.makedirs(folder, exist_ok=True)
                write(path)
                with open(path, "rb") as f:
                    subprocess.run(["wl-copy", "-t", "image/png"], stdin=f, check=True)
            except Exception as e:
                notify("-u", "critical", "Screenshot failed", str(e) or type(e).__name__)
                if not save_dir and os.path.exists(path):
                    os.remove(path)
                return
            clicked = notify("-t", "4000", "-i", path, "-h", "string:x-dunst-stack-tag:freezeshot",
                             "-A", "default=Draw", "Copied and saved" if save_dir else "Copied", f"{width} × {height}\nClick to draw on it")
            if not save_dir:
                os.remove(path)
            if clicked == "default":
                GLib.idle_add(self.reopen, frame, selection, shapes)

        threading.Thread(target=work, daemon=True).start()

    def reopen(self, frame, selection, shapes):
        if not self.busy and not self.win.get_visible():
            self.open(frame)
            self.view.selection = selection
            self.view.shapes = shapes
            self.start_drawing()

    def key(self, _controller, keyval, _code, state):
        view = self.view
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        name = (Gdk.keyval_name(keyval) or "").lower()
        if name == "escape":
            self.close()
        elif not view.drawing:
            if name == "space" and not view.start:
                view.selection = (0, 0, view.w, view.h)
                self.start_drawing() if state & Gdk.ModifierType.SHIFT_MASK else self.finish()
        elif name in ("return", "kp_enter") or (ctrl and name == "c"):
            self.finish()
        elif ctrl and name == "z":
            self.undo()
        elif name in ("p", "a", "b", "h"):
            self.choose(tool={"p": "pen", "a": "arrow", "b": "box", "h": "hide"}[name])
        elif name in ("1", "2", "3", "4", "5"):
            self.choose(color=COLORS[int(name) - 1])
        return True


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
