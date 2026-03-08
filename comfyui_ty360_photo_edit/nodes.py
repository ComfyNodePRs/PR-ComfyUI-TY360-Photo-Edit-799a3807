import json
import logging
from pathlib import Path

import numpy as np
import torch
from comfy_api.latest import io

try:
    import nodes
except ImportError:
    nodes = None

from .core.cutout import cutout_from_erp
from .core.math import calculate_dimensions_from_erp_density, calculate_dimensions_from_megapixels, finite_float
from .core.state import merge_state, parse_roundtrip_state
from .core.stickers import compose_stickers_to_erp


def _save_input_preview(images, key="pano_input_images"):
    if nodes is None or images is None:
        return {}
    try:
        res = nodes.PreviewImage().save_images(images)
        if "ui" in res and "images" in res["ui"]:
            return {key: res["ui"]["images"]}
    except Exception:
        logging.getLogger(__name__).exception("Failed to save preview image for %s", key)
    return {}


def _single_image_to_numpy(image, warnings: list[str]) -> np.ndarray | None:
    if image is None or not hasattr(image, "detach"):
        return None
    try:
        arr = image.detach().cpu().numpy().astype(np.float32)
    except Exception:
        return None
    if arr.ndim == 3:
        arr = arr[None, ...]
    if arr.ndim != 4 or arr.shape[0] <= 0:
        return None
    if arr.shape[0] > 1:
        warnings.append("Multiple images received; using the first image only.")
    img = arr[0]
    if img.ndim != 3 or img.shape[0] <= 0 or img.shape[1] <= 0:
        return None
    if img.shape[-1] < 3:
        img = np.repeat(img[..., :1], 3, axis=-1)
    elif img.shape[-1] > 4:
        img = img[..., :4]
    return np.clip(img.astype(np.float32), 0.0, 1.0)


def _first_image_tensor(image):
    if image is None or not hasattr(image, "shape"):
        return image
    try:
        if len(image.shape) >= 4 and int(image.shape[0]) > 1:
            return image[:1]
    except Exception:
        return image
    return image


def _first_image_numpy_rgb(image, warnings: list[str]) -> np.ndarray | None:
    img_np = _single_image_to_numpy(image, warnings)
    if img_np is None or img_np.shape[-1] < 3:
        return None
    return np.clip(img_np[..., :3].astype(np.float32), 0.0, 1.0)


def _build_roundtrip_state_json(shot: dict, source_w: int, source_h: int, frame_w: int, frame_h: int) -> str:
    width = max(1, int(frame_w))
    height = max(1, int(frame_h))
    payload = {
        "kind": "ty360_roundtrip_state",
        "version": 1,
        "projection_model": "pinhole_rectilinear",
        "source_erp": {
            "width": max(1, int(source_w)),
            "height": max(1, int(source_h)),
        },
        "rect": {
            "width": width,
            "height": height,
        },
        "pose": {
            "yaw_deg": finite_float(shot.get("yaw_deg", 0.0), 0.0),
            "pitch_deg": finite_float(shot.get("pitch_deg", 0.0), 0.0),
            "roll_deg": finite_float(shot.get("roll_deg", 0.0), 0.0),
            "hFOV_deg": float(np.clip(finite_float(shot.get("hFOV_deg", 90.0), 90.0), 0.1, 179.0)),
            "vFOV_deg": float(np.clip(finite_float(shot.get("vFOV_deg", 60.0), 60.0), 0.1, 179.0)),
        },
        "source_aspect": float(width) / float(height),
    }
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


class TY360PreviewNode(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="TY360Preview",
            display_name="TY360 Preview",
            category="TY360",
            inputs=[io.Image.Input("erp_image")],
            outputs=[],
            is_output_node=True,
        )

    @classmethod
    def execute(cls, erp_image):
        ui_ret = {}
        if erp_image is not None:
            ui_ret = _save_input_preview(erp_image)
        return io.NodeOutput(ui=ui_ret)


class TY360RoundtripNode(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="TY360Roundtrip",
            display_name="TY360 Roundtrip",
            category="TY360",
            inputs=[
                io.Image.Input("erp_image"),
                io.String.Input(
                    "state_json",
                    default="",
                    multiline=True,
                    dynamic_prompts=False,
                ),
                io.Combo.Input(
                    "resolution_mode",
                    options=["match_source_density", "manual_megapixels"],
                    default="match_source_density",
                ),
                io.Float.Input("density_scale", default=1.0, min=0.1, step=0.05),
                io.Float.Input("output_megapixels", default=1.0, min=0.01, step=0.05),
            ],
            outputs=[
                io.Image.Output("erp_image", display_name="erp_image"),
                io.Image.Output("rect_image", display_name="rect_image"),
                io.String.Output("roundtrip_state", display_name="roundtrip_state"),
            ],
            hidden=[io.Hidden.unique_id],
            is_output_node=True,
        )

    @classmethod
    def execute(
        cls,
        erp_image,
        state_json,
        resolution_mode="match_source_density",
        density_scale=1.0,
        output_megapixels=1.0,
    ):
        warnings = []
        output_megapixels = max(0.01, finite_float(output_megapixels, 1.0))
        density_scale = max(0.1, finite_float(density_scale, 1.0))
        state = merge_state(state_in=None, internal_state=state_json)
        shots = state.get("shots", []) if isinstance(state, dict) else []
        shot = shots[0] if shots else {
            "yaw_deg": 0.0,
            "pitch_deg": 0.0,
            "hFOV_deg": 90.0,
            "vFOV_deg": 60.0,
            "roll_deg": 0.0,
        }

        yaw = finite_float(shot.get("yaw_deg", 0.0), 0.0)
        pitch = finite_float(shot.get("pitch_deg", 0.0), 0.0)
        hfov = float(np.clip(finite_float(shot.get("hFOV_deg", 90.0), 90.0), 1.0, 179.0))
        vfov = float(np.clip(finite_float(shot.get("vFOV_deg", 60.0), 60.0), 1.0, 179.0))
        roll = finite_float(shot.get("roll_deg", 0.0), 0.0)

        src = _first_image_numpy_rgb(erp_image, warnings)
        if src is None:
            src = np.zeros((512, 1024, 3), dtype=np.float32)
        src_h, src_w = int(src.shape[0]), int(src.shape[1])

        if str(resolution_mode or "").strip() == "manual_megapixels":
            max_side = max(src_w, src_h)
            out_w, out_h = calculate_dimensions_from_megapixels(
                output_megapixels,
                hfov,
                vfov,
                max_side=max_side,
            )
        else:
            out_w, out_h = calculate_dimensions_from_erp_density(
                src_w,
                src_h,
                hfov,
                vfov,
                density_scale=density_scale,
                max_width=src_w,
                max_height=src_h,
            )

        roundtrip_state_json = _build_roundtrip_state_json(shot, src_w, src_h, out_w, out_h)
        rect_np = cutout_from_erp(src, yaw, pitch, hfov, vfov, roll, out_w, out_h)
        if rect_np.ndim != 3 or rect_np.shape[-1] != 3:
            rect_np = np.zeros((out_h, out_w, 3), dtype=np.float32)

        rect_t = torch.from_numpy(rect_np)[None, ...]
        erp_t = _first_image_tensor(erp_image)
        if erp_t is None:
            erp_t = torch.from_numpy(src)[None, ...]

        ui_ret = _save_input_preview(erp_image) if erp_image is not None else {}
        if warnings:
            ui_ret["ty360_roundtrip_warnings"] = [str(w) for w in warnings]
        return io.NodeOutput(erp_t, rect_t, roundtrip_state_json, ui=ui_ret)


class TY360PastebackNode(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="TY360Pasteback",
            display_name="TY360 Pasteback",
            category="TY360",
            inputs=[
                io.Image.Input("erp_image"),
                io.Image.Input("rect_image"),
                io.String.Input(
                    "roundtrip_state",
                    default="",
                    multiline=False,
                    dynamic_prompts=False,
                    force_input=True,
                ),
            ],
            outputs=[io.Image.Output("erp_image", display_name="erp_image")],
            hidden=[io.Hidden.unique_id],
            is_output_node=True,
        )

    @classmethod
    def execute(cls, erp_image, rect_image, roundtrip_state):
        parsed = parse_roundtrip_state(roundtrip_state)
        if parsed is None:
            raise ValueError("TY360Pasteback requires a valid roundtrip_state input.")

        warnings = []
        src = _first_image_numpy_rgb(erp_image, warnings)
        if src is None:
            raise ValueError("TY360Pasteback requires a valid ERP image input.")

        src_h, src_w = int(src.shape[0]), int(src.shape[1])
        if src_w != int(parsed["source_erp_w"]) or src_h != int(parsed["source_erp_h"]):
            raise ValueError(
                f"ERP size {src_w}x{src_h} does not match roundtrip_state source size "
                f"{parsed['source_erp_w']}x{parsed['source_erp_h']}."
            )

        rect_np = _single_image_to_numpy(rect_image, warnings)
        if rect_np is None:
            raise ValueError("TY360Pasteback requires a valid rect_image input.")
        rect_h = int(rect_np.shape[0])
        rect_w = int(rect_np.shape[1])
        actual_aspect = float(rect_w) / float(max(1, rect_h))
        expected_aspect = float(parsed["source_aspect"])
        if abs(actual_aspect - expected_aspect) > 1e-3:
            raise ValueError(
                f"Edited rect_image aspect ratio {actual_aspect:.6f} does not match "
                f"roundtrip_state aspect {expected_aspect:.6f}."
            )

        if rect_np.shape[-1] == 3:
            alpha = np.ones((rect_h, rect_w, 1), dtype=np.float32)
            rect_rgba = np.concatenate([rect_np, alpha], axis=-1)
        else:
            rect_rgba = np.clip(rect_np[..., :4].astype(np.float32), 0.0, 1.0)

        render_state = {
            "bg_color": "#000000",
            "assets": {},
            "stickers": [{
                "id": "ty360_roundtrip_rect",
                "visible": True,
                "z_index": 0,
                "yaw_deg": float(parsed["yaw_deg"]),
                "pitch_deg": float(parsed["pitch_deg"]),
                "hFOV_deg": float(parsed["hFOV_deg"]),
                "vFOV_deg": float(parsed["vFOV_deg"]),
                "rot_deg": float(parsed["roll_deg"]),
                "crop": {"x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0},
                "image_rgba": rect_rgba,
            }],
        }

        out = compose_stickers_to_erp(
            state=render_state,
            output_w=src_w,
            output_h=src_h,
            bg_erp=src,
            base_dir=Path.cwd(),
            quality="export",
        )
        return io.NodeOutput(torch.from_numpy(out)[None, ...])


NODE_CLASS_MAPPINGS = {
    "TY360Preview": TY360PreviewNode,
    "TY360Roundtrip": TY360RoundtripNode,
    "TY360Pasteback": TY360PastebackNode,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "TY360Preview": "TY360 Preview",
    "TY360Roundtrip": "TY360 Roundtrip",
    "TY360Pasteback": "TY360 Pasteback",
}
