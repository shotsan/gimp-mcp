#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# gimp_mcp_plugin.py
# GIMP 3.0 plugin — exposes a TCP socket server so an external MCP server
# can drive GIMP from outside the process.
#
# Installation (Linux):
#   mkdir -p ~/.config/GIMP/3.0/plug-ins/gimp_mcp_plugin
#   cp gimp_mcp_plugin.py ~/.config/GIMP/3.0/plug-ins/gimp_mcp_plugin/
#   chmod +x ~/.config/GIMP/3.0/plug-ins/gimp_mcp_plugin/gimp_mcp_plugin.py
#
# Then restart GIMP and run:
#   Filters > Development > Start MCP Bridge
#
# Protocol: newline-delimited JSON over TCP on localhost:9876
#   Request:  {"id": <int>, "command": "<name>", "params": {...}}
#   Response: {"id": <int>, "ok": true,  "result": ...}
#          or {"id": <int>, "ok": false, "error": "<message>"}

import gi
gi.require_version("Gimp", "3.0")
from gi.repository import Gimp
gi.require_version("GimpUi", "3.0")
from gi.repository import GimpUi
from gi.repository import GLib

import json
import socket
import sys
import threading
import traceback

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HOST = "localhost"
PORT = 9877
RECV_BUFFER = 65536  # 64 KB — enough for any reasonable command payload


# ---------------------------------------------------------------------------
# Command registry
# ---------------------------------------------------------------------------

def _serialize(obj):
    """Convert GIMP objects to JSON-safe primitives."""
    if isinstance(obj, Gimp.Image):
        return {"type": "Image", "id": obj.get_id(), "name": obj.get_filename() or ""}
    if isinstance(obj, Gimp.Layer):
        return {"type": "Layer", "id": obj.get_id(), "name": obj.get_name()}
    if isinstance(obj, Gimp.Drawable):
        return {"type": "Drawable", "id": obj.get_id(), "name": obj.get_name()}
    if isinstance(obj, (list, tuple)):
        return [_serialize(i) for i in obj]
    return obj


def cmd_list_images(params):
    """Return all open images."""
    images = Gimp.get_images()
    return [_serialize(img) for img in images]


def cmd_get_image_info(params):
    """Return metadata for a single image by id."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    layers = image.get_layers()
    return {
        "id":       image.get_id(),
        "name":     image.get_filename() or "",
        "width":    image.get_width(),
        "height":   image.get_height(),
        "color_profile": image.get_color_profile().decode("utf-8", errors="replace") if image.get_color_profile() else "",
        "layers":   [_serialize(l) for l in layers],
    }


def cmd_create_image(params):
    """Create a new blank image."""
    width  = int(params["width"])
    height = int(params["height"])
    image  = Gimp.Image.new(width, height, Gimp.ImageBaseType.RGB)
    layer  = Gimp.Layer.new(
        image, "Background", width, height,
        Gimp.ImageType.RGB_IMAGE, 100, Gimp.LayerMode.NORMAL,
    )
    image.insert_layer(layer, None, -1)
    Gimp.displays_flush()
    return _serialize(image)


def cmd_load_image(params):
    """Load an image from disk."""
    path  = params["path"]
    image = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, path)
    if image is None or not image.is_valid():
        raise RuntimeError(f"Failed to load image: {path}")
    Gimp.Display.new(image)
    Gimp.displays_flush()
    return _serialize(image)


def cmd_export_image(params):
    """Export (flatten + save) an image to disk."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    path = params["path"]
    # Export via PDB so GIMP handles format detection from the extension
    pdb = Gimp.get_pdb()
    result = pdb.run_procedure(
        "gimp-file-overwrite-png",
        [
            Gimp.RunMode.NONINTERACTIVE,
            image,
            image.get_active_drawable(),
            path,
            path,
        ],
    )
    # Fall back to generic file-overwrite if the above fails
    if result.index(0) != Gimp.PDBStatusType.SUCCESS:
        result = pdb.run_procedure(
            "file-png-save",
            [
                Gimp.RunMode.NONINTERACTIVE,
                image,
                image.get_active_drawable(),
                path,
                path,
                0, 9, 1, 1, 1, 1, 1,
            ],
        )
    return {"path": path}


def cmd_flatten_image(params):
    """Flatten all layers of an image."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    layer = image.flatten()
    Gimp.displays_flush()
    return _serialize(layer)


def cmd_resize_image(params):
    """Scale an image to new dimensions."""
    image  = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    width  = int(params["width"])
    height = int(params["height"])
    image.scale(width, height)
    Gimp.displays_flush()
    return {"width": width, "height": height}


def cmd_crop_image(params):
    """Crop an image to the given rectangle."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    image.crop(
        int(params["width"]),
        int(params["height"]),
        int(params.get("x", 0)),
        int(params.get("y", 0)),
    )
    Gimp.displays_flush()
    return {"width": params["width"], "height": params["height"]}


def cmd_add_layer(params):
    """Add a new transparent layer to an image."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    name   = params.get("name", "New Layer")
    width  = params.get("width",  image.get_width())
    height = params.get("height", image.get_height())
    layer  = Gimp.Layer.new(
        image, name, width, height,
        Gimp.ImageType.RGBA_IMAGE, 100, Gimp.LayerMode.NORMAL,
    )
    image.insert_layer(layer, None, -1)
    Gimp.displays_flush()
    return _serialize(layer)


def cmd_delete_layer(params):
    """Remove a layer from its image."""
    layer = Gimp.Layer.get_by_id(params["layer_id"])
    if layer is None or not layer.is_valid():
        raise ValueError(f"No valid layer with id={params['layer_id']}")
    image = layer.get_image()
    image.remove_layer(layer)
    Gimp.displays_flush()
    return {"deleted": params["layer_id"]}


def cmd_set_active_layer(params):
    """Set the active layer on an image."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    layer = Gimp.Layer.get_by_id(params["layer_id"])
    if layer is None or not layer.is_valid():
        raise ValueError(f"No valid layer with id={params['layer_id']}")
    image.set_active_layer(layer)
    return {"active_layer": params["layer_id"]}


def cmd_apply_gaussian_blur(params):
    """Apply Gaussian blur to the active drawable of an image."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    drawable = image.get_active_drawable()
    if drawable is None:
        raise RuntimeError("Image has no active drawable")
    radius_x = float(params.get("radius_x", params.get("radius", 5.0)))
    radius_y = float(params.get("radius_y", params.get("radius", 5.0)))
    pdb    = Gimp.get_pdb()
    result = pdb.run_procedure(
        "plug-in-gauss",
        [
            Gimp.RunMode.NONINTERACTIVE,
            image,
            drawable,
            int(radius_x * 2) | 1,   # must be odd
            int(radius_y * 2) | 1,
            0,                        # 0 = IIR method
        ],
    )
    if result.index(0) != Gimp.PDBStatusType.SUCCESS:
        raise RuntimeError("plug-in-gauss failed")
    Gimp.displays_flush()
    return {"radius_x": radius_x, "radius_y": radius_y}


def cmd_brightness_contrast(params):
    """Adjust brightness and contrast on the active drawable."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    drawable   = image.get_active_drawable()
    brightness = int(params.get("brightness", 0))
    contrast   = int(params.get("contrast",   0))
    pdb    = Gimp.get_pdb()
    result = pdb.run_procedure(
        "gimp-brightness-contrast",
        [drawable, brightness, contrast],
    )
    if result.index(0) != Gimp.PDBStatusType.SUCCESS:
        raise RuntimeError("gimp-brightness-contrast failed")
    Gimp.displays_flush()
    return {"brightness": brightness, "contrast": contrast}


def cmd_hue_saturation(params):
    """Adjust hue, lightness, and saturation on the active drawable."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    drawable   = image.get_active_drawable()
    hue_offset = float(params.get("hue_offset",  0.0))
    lightness  = float(params.get("lightness",   0.0))
    saturation = float(params.get("saturation",  0.0))
    pdb    = Gimp.get_pdb()
    result = pdb.run_procedure(
        "gimp-drawable-hue-saturation",
        [
            drawable,
            Gimp.HueRange.ALL,
            hue_offset,
            lightness,
            saturation,
            0.0,  # overlap
        ],
    )
    if result.index(0) != Gimp.PDBStatusType.SUCCESS:
        raise RuntimeError("gimp-drawable-hue-saturation failed")
    Gimp.displays_flush()
    return {"hue_offset": hue_offset, "lightness": lightness, "saturation": saturation}


def cmd_undo(params):
    """Undo the last operation on an image."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    image.undo()
    Gimp.displays_flush()
    return {"undone": True}


def cmd_redo(params):
    """Redo the last undone operation on an image."""
    image = Gimp.Image.get_by_id(params["image_id"])
    if image is None or not image.is_valid():
        raise ValueError(f"No valid image with id={params['image_id']}")
    image.redo()
    Gimp.displays_flush()
    return {"redone": True}


# Map command name → handler function
COMMANDS = {
    "list_images":         cmd_list_images,
    "get_image_info":      cmd_get_image_info,
    "create_image":        cmd_create_image,
    "load_image":          cmd_load_image,
    "export_image":        cmd_export_image,
    "flatten_image":       cmd_flatten_image,
    "resize_image":        cmd_resize_image,
    "crop_image":          cmd_crop_image,
    "add_layer":           cmd_add_layer,
    "delete_layer":        cmd_delete_layer,
    "set_active_layer":    cmd_set_active_layer,
    "apply_gaussian_blur": cmd_apply_gaussian_blur,
    "brightness_contrast": cmd_brightness_contrast,
    "hue_saturation":      cmd_hue_saturation,
    "undo":                cmd_undo,
    "redo":                cmd_redo,
}


# ---------------------------------------------------------------------------
# Socket server
# ---------------------------------------------------------------------------

class _ClientHandler:
    """Handles one persistent client connection."""

    def __init__(self, conn: socket.socket, addr):
        self._conn = conn
        self._addr = addr
        self._buf  = b""

    def run(self):
        sys.stderr.write(f"[gimp-mcp] client connected: {self._addr}\n")
        try:
            while True:
                chunk = self._conn.recv(RECV_BUFFER)
                if not chunk:
                    break
                self._buf += chunk
                # Messages are newline-delimited JSON
                while b"\n" in self._buf:
                    line, self._buf = self._buf.split(b"\n", 1)
                    line = line.strip()
                    if line:
                        self._dispatch(line)
        except OSError:
            pass
        finally:
            self._conn.close()
            sys.stderr.write(f"[gimp-mcp] client disconnected: {self._addr}\n")

    def _dispatch(self, raw: bytes):
        """Parse one JSON line and schedule execution on GIMP's main thread."""
        try:
            request = json.loads(raw)
        except json.JSONDecodeError as exc:
            self._send_error(None, f"JSON parse error: {exc}")
            return
        GLib.idle_add(self._execute, request)

    def _execute(self, request: dict):
        """Run in GIMP's main thread via GLib.idle_add."""
        req_id  = request.get("id")
        command = request.get("command", "")
        params  = request.get("params", {})

        handler = COMMANDS.get(command)
        if handler is None:
            self._send_error(req_id, f"Unknown command: {command!r}")
            return False

        try:
            result = handler(params)
            self._send({"id": req_id, "ok": True, "result": result})
        except Exception as exc:
            sys.stderr.write(traceback.format_exc())
            self._send_error(req_id, str(exc))

        return False  # remove from idle queue

    def _send(self, payload: dict):
        try:
            data = json.dumps(payload, default=str) + "\n"
            self._conn.sendall(data.encode("utf-8"))
        except OSError as exc:
            sys.stderr.write(f"[gimp-mcp] send error: {exc}\n")

    def _send_error(self, req_id, message: str):
        self._send({"id": req_id, "ok": False, "error": message})


def _run_server():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((HOST, PORT))
    except OSError as exc:
        sys.stderr.write(f"[gimp-mcp] bind failed on {HOST}:{PORT} — {exc}\n")
        return
    sock.listen(5)
    sys.stderr.write(f"[gimp-mcp] listening on {HOST}:{PORT}\n")

    while True:
        try:
            conn, addr = sock.accept()
            handler = _ClientHandler(conn, addr)
            t = threading.Thread(target=handler.run, daemon=True)
            t.start()
        except OSError:
            break

    sock.close()


# ---------------------------------------------------------------------------
# GIMP plugin boilerplate
# ---------------------------------------------------------------------------

class GimpMCPPlugin(Gimp.PlugIn):

    def do_query_procedures(self):
        return ["gimp-mcp-bridge"]

    def do_set_i18n(self, name):
        return False

    def do_create_procedure(self, name):
        procedure = Gimp.ImageProcedure.new(
            self, name, Gimp.PDBProcType.PLUGIN, self.run, None
        )
        procedure.set_image_types("*")
        procedure.set_menu_label("Start MCP Bridge")
        procedure.add_menu_path("<Image>/Filters/Development/")
        procedure.set_documentation(
            "Start the MCP socket bridge",
            f"Starts a TCP server on {HOST}:{PORT} that accepts JSON commands "
            "from an external MCP server, executes them inside GIMP, and returns "
            "JSON responses.",
            name,
        )
        procedure.set_attribution("gimp-mcp", "gimp-mcp", "2024")
        return procedure

    def run(self, procedure, run_mode, image, drawables, config, run_data):
        t = threading.Thread(target=_run_server, daemon=True)
        t.start()
        Gimp.message(f"MCP bridge started on {HOST}:{PORT}")
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())


Gimp.main(GimpMCPPlugin.__gtype__, sys.argv)
