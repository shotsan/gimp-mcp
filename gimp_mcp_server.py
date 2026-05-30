#!/usr/bin/env python3
"""
gimp_mcp_server.py — MCP server for GIMP 3.x via Script-Fu server.

NO plugin needed. In GIMP: Filters → Script-Fu → Start Server... (port 9876)

GIMP 3 Script-Fu server protocol:
  Request:  'G'(1) + length(uint16-BE) + script(utf-8)
  Response: magic(1) + error(1) + length(uint16-BE) + body(utf-8)

All PDB calls verified against GIMP 3.2.4.
"""

from __future__ import annotations
import json, logging, socket, struct, sys, threading
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stderr)
log = logging.getLogger("gimp-mcp")

GIMP_HOST, GIMP_PORT = "localhost", 9876

# ─── Script-Fu client (persistent connection with auto-reconnect) ─────────────

class ScriptFuClient:
    """Thread-safe persistent TCP connection to GIMP's Script-Fu server."""

    def __init__(self, host=GIMP_HOST, port=GIMP_PORT):
        self._host = host
        self._port = port
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None

    def _connect(self):
        """Establish connection if not already connected."""
        if self._sock is not None:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(30.0)
        try:
            s.connect((self._host, self._port))
            self._sock = s
            log.info("Connected to GIMP Script-Fu on %s:%d", self._host, self._port)
        except OSError as exc:
            self._sock = None
            raise ConnectionError(
                f"Cannot reach GIMP Script-Fu server on {self._host}:{self._port}. "
                "Open GIMP → Filters → Script-Fu → Start Server... (port 9876)"
            ) from exc

    def _disconnect(self):
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def call(self, script: str) -> str:
        """Send script, return result. Retries once on broken connection."""
        with self._lock:
            for attempt in range(2):
                try:
                    self._connect()
                    data = script.encode("utf-8")
                    self._sock.sendall(b"G" + struct.pack(">H", len(data)) + data)
                    header = self._recv(4)
                    is_error = header[1]
                    length = struct.unpack(">H", header[2:4])[0]
                    body = self._recv(length).decode("utf-8")
                    if is_error:
                        raise RuntimeError(body)
                    return body
                except (OSError, ConnectionError) as exc:
                    log.warning("Connection error (attempt %d): %s", attempt + 1, exc)
                    self._disconnect()
                    if attempt == 1:
                        raise ConnectionError(
                            f"Lost connection to GIMP: {exc}. "
                            "Is Script-Fu server still running?"
                        ) from exc
        return ""  # unreachable

    def _recv(self, n: int) -> bytes:
        """Receive exactly n bytes with timeout protection."""
        assert self._sock
        buf = b""
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("GIMP closed connection unexpectedly")
            buf += chunk
        return buf


_sf = ScriptFuClient()


def _escape_sf_string(s: str) -> str:
    """Escape a string for safe embedding in a Script-Fu double-quoted string."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def sf(script: str) -> str:
    """Run Script-Fu, return raw result."""
    return _sf.call(script)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _get_active_drawable(image_id: int) -> int:
    """Get first selected drawable from an image."""
    raw = sf(f"(car (gimp-image-get-selected-drawables {image_id}))")
    raw = raw.strip()
    if raw.startswith("#(") and raw.endswith(")"):
        inner = raw[2:-1].strip()
        if inner:
            return int(inner.split()[0])
    raise RuntimeError(f"No active drawable on image {image_id}. Select a layer first.")


def _parse_vector(raw: str) -> list[int]:
    """Parse Script-Fu vector result like '(#(1 2 3))' or '(#())' into list of ints."""
    raw = raw.strip()
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1].strip()
    if raw.startswith("#(") and raw.endswith(")"):
        inner = raw[2:-1].strip()
        if not inner:
            return []
        return [int(x) for x in inner.split()]
    return []


# ─── MCP Server ──────────────────────────────────────────────────────────────

mcp = FastMCP("gimp")


@mcp.tool()
def list_images() -> str:
    """List all open images in GIMP. Returns JSON array with id and filename."""
    ids = _parse_vector(sf("(gimp-get-images)"))
    images = []
    for img_id in ids:
        name = sf(f"(car (gimp-image-get-file {img_id}))").strip('"')
        images.append({"id": img_id, "filename": name})
    return json.dumps(images, indent=2)


@mcp.tool()
def get_image_info(image_id: int) -> str:
    """Get width, height, layers of an image.

    Args:
        image_id: GIMP image ID from list_images.
    """
    w = int(sf(f"(car (gimp-image-get-width {image_id}))"))
    h = int(sf(f"(car (gimp-image-get-height {image_id}))"))
    layer_ids = _parse_vector(sf(f"(gimp-image-get-layers {image_id})"))
    layers = []
    for lid in layer_ids:
        name = sf(f"(car (gimp-item-get-name {lid}))").strip('"')
        layers.append({"id": lid, "name": name})
    return json.dumps({"id": image_id, "width": w, "height": h, "layers": layers}, indent=2)


@mcp.tool()
def create_image(width: int, height: int) -> str:
    """Create a new blank RGB image with a white background.

    Args:
        width:  Width in pixels.
        height: Height in pixels.
    """
    img = int(sf(f"(car (gimp-image-new {width} {height} RGB))"))
    lyr = int(sf(f'(car (gimp-layer-new {img} "Background" {width} {height} RGB-IMAGE 100 LAYER-MODE-NORMAL))'))
    sf(f"(gimp-image-insert-layer {img} {lyr} 0 -1)")
    sf('(gimp-context-set-foreground "white")')
    sf(f"(gimp-drawable-edit-fill {lyr} FILL-FOREGROUND)")
    sf(f"(gimp-display-new {img})")
    sf("(gimp-displays-flush)")
    return json.dumps({"id": img, "width": width, "height": height})


@mcp.tool()
def load_image(path: str) -> str:
    """Load an image from disk into GIMP.

    Args:
        path: Absolute path to image file.
    """
    safe_path = _escape_sf_string(path)
    img = int(sf(f'(car (gimp-file-load RUN-NONINTERACTIVE "{safe_path}"))'))
    sf(f"(gimp-display-new {img})")
    sf("(gimp-displays-flush)")
    name = sf(f"(car (gimp-image-get-file {img}))").strip('"')
    return json.dumps({"id": img, "filename": name})


@mcp.tool()
def save_image(image_id: int, path: str) -> str:
    """Save/export an image to disk. Format from extension (.png, .jpg, .xcf).

    Args:
        image_id: GIMP image ID.
        path:     Absolute destination path.
    """
    safe_path = _escape_sf_string(path)
    sf(f'(gimp-file-save RUN-NONINTERACTIVE {image_id} "{safe_path}")')
    return json.dumps({"saved": path})


@mcp.tool()
def flatten_image(image_id: int) -> str:
    """Flatten all layers into one.

    Args:
        image_id: GIMP image ID.
    """
    lyr = int(sf(f"(car (gimp-image-flatten {image_id}))"))
    sf("(gimp-displays-flush)")
    return json.dumps({"layer_id": lyr})


@mcp.tool()
def resize_image(image_id: int, width: int, height: int) -> str:
    """Scale image to new dimensions.

    Args:
        image_id: GIMP image ID.
        width:    New width in pixels.
        height:   New height in pixels.
    """
    sf(f"(gimp-image-scale {image_id} {width} {height})")
    sf("(gimp-displays-flush)")
    return json.dumps({"width": width, "height": height})


@mcp.tool()
def crop_image(image_id: int, width: int, height: int, x: int = 0, y: int = 0) -> str:
    """Crop image to a rectangle.

    Args:
        image_id: GIMP image ID.
        width:    Crop width.
        height:   Crop height.
        x:        Left offset (default 0).
        y:        Top offset (default 0).
    """
    sf(f"(gimp-image-crop {image_id} {width} {height} {x} {y})")
    sf("(gimp-displays-flush)")
    return json.dumps({"width": width, "height": height, "x": x, "y": y})


@mcp.tool()
def flip_image(image_id: int, orientation: str = "horizontal") -> str:
    """Flip image horizontally or vertically.

    Args:
        image_id:    GIMP image ID.
        orientation: "horizontal" or "vertical".
    """
    orient = 0 if orientation == "horizontal" else 1
    sf(f"(gimp-image-flip {image_id} {orient})")
    sf("(gimp-displays-flush)")
    return json.dumps({"flipped": orientation})


@mcp.tool()
def rotate_image(image_id: int, angle: int = 90) -> str:
    """Rotate image by 90, 180, or 270 degrees clockwise.

    Args:
        image_id: GIMP image ID.
        angle:    90, 180, or 270.
    """
    rot_map = {90: 0, 180: 1, 270: 2}
    rot = rot_map.get(angle, 0)
    sf(f"(gimp-image-rotate {image_id} {rot})")
    sf("(gimp-displays-flush)")
    return json.dumps({"rotated": angle})


@mcp.tool()
def add_layer(image_id: int, name: str = "New Layer") -> str:
    """Add a new transparent layer on top.

    Args:
        image_id: GIMP image ID.
        name:     Layer name.
    """
    safe_name = _escape_sf_string(name)
    w = int(sf(f"(car (gimp-image-get-width {image_id}))"))
    h = int(sf(f"(car (gimp-image-get-height {image_id}))"))
    lyr = int(sf(f'(car (gimp-layer-new {image_id} "{safe_name}" {w} {h} RGBA-IMAGE 100 LAYER-MODE-NORMAL))'))
    sf(f"(gimp-image-insert-layer {image_id} {lyr} 0 -1)")
    sf("(gimp-displays-flush)")
    return json.dumps({"id": lyr, "name": name})


@mcp.tool()
def delete_layer(image_id: int, layer_id: int) -> str:
    """Remove a layer from an image.

    Args:
        image_id: GIMP image ID.
        layer_id: Layer ID to remove.
    """
    sf(f"(gimp-image-remove-layer {image_id} {layer_id})")
    sf("(gimp-displays-flush)")
    return json.dumps({"deleted": layer_id})


@mcp.tool()
def set_foreground_color(red: int, green: int, blue: int) -> str:
    """Set foreground color for painting/filling.

    Args:
        red:   0-255.
        green: 0-255.
        blue:  0-255.
    """
    sf(f"(gimp-context-set-foreground '({red} {green} {blue}))")
    return json.dumps({"color": [red, green, blue]})


@mcp.tool()
def fill_active_drawable(image_id: int) -> str:
    """Fill the active drawable with the current foreground color.

    Args:
        image_id: GIMP image ID.
    """
    d = _get_active_drawable(image_id)
    sf(f"(gimp-drawable-edit-fill {d} FILL-FOREGROUND)")
    sf("(gimp-displays-flush)")
    return json.dumps({"filled": image_id})


@mcp.tool()
def brightness_contrast(image_id: int, brightness: float = 0.0, contrast: float = 0.0) -> str:
    """Adjust brightness/contrast on active drawable.

    Args:
        image_id:   GIMP image ID.
        brightness: -1.0 to 1.0 (default 0).
        contrast:   -1.0 to 1.0 (default 0).
    """
    d = _get_active_drawable(image_id)
    sf(f"(gimp-drawable-brightness-contrast {d} {brightness} {contrast})")
    sf("(gimp-displays-flush)")
    return json.dumps({"brightness": brightness, "contrast": contrast})


@mcp.tool()
def hue_saturation(image_id: int, hue_offset: float = 0.0, lightness: float = 0.0, saturation: float = 0.0) -> str:
    """Adjust hue/lightness/saturation on active drawable.

    Args:
        image_id:   GIMP image ID.
        hue_offset: -180 to 180 (default 0).
        lightness:  -100 to 100 (default 0).
        saturation: -100 to 100 (default 0).
    """
    d = _get_active_drawable(image_id)
    sf(f"(gimp-drawable-hue-saturation {d} HUE-RANGE-ALL {hue_offset} {lightness} {saturation} 0)")
    sf("(gimp-displays-flush)")
    return json.dumps({"hue_offset": hue_offset, "lightness": lightness, "saturation": saturation})


@mcp.tool()
def add_text(image_id: int, text: str, x: int = 0, y: int = 0, size: int = 24) -> str:
    """Add a text layer.

    Args:
        image_id: GIMP image ID.
        text:     Text to add.
        x:        X position (default 0).
        y:        Y position (default 0).
        size:     Font size in pixels (default 24).
    """
    safe_text = _escape_sf_string(text)
    font_id = int(sf('(vector-ref (car (gimp-fonts-get-list "Sans")) 0)'))
    layer_id = int(sf(f'(car (gimp-text-font {image_id} -1 {x} {y} "{safe_text}" {size} {font_id}))'))
    sf("(gimp-displays-flush)")
    return json.dumps({"text_layer_id": layer_id, "text": text})


@mcp.tool()
def run_scriptfu(script: str) -> str:
    """Run any Script-Fu/Scheme expression directly in GIMP.

    Args:
        script: Valid Script-Fu expression e.g. '(car (gimp-version))'
    """
    return sf(script)


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("Starting GIMP MCP server — Script-Fu on %s:%d", GIMP_HOST, GIMP_PORT)
    mcp.run(transport="stdio")
