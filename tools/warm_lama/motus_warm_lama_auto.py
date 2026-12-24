#!/usr/bin/env python3
"""Warm + LaMa with a selective, reference-free mask on aligned face crops."""
import argparse
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageDraw, ImageOps
from scipy.ndimage import binary_dilation, binary_erosion, gaussian_filter
import torch

if __package__:
    from .model import RetouchUNet
    from .motus_warm_lama_eval import DEFAULT_CASES, blur, inpaint, panel
else:
    from model import RetouchUNet
    from motus_warm_lama_eval import DEFAULT_CASES, blur, inpaint, panel


def skin_region(parser, original):
    pixel = np.asarray(panel(original).resize((512, 512), Image.Resampling.BILINEAR),
                       dtype=np.float32) / 255
    mean = np.array([.485, .456, .406], dtype=np.float32)
    std = np.array([.229, .224, .225], dtype=np.float32)
    tensor = ((pixel - mean) / std).transpose(2, 0, 1)[None]
    logits = parser.run(None, {parser.get_inputs()[0].name: tensor})[0]
    labels = Image.fromarray(logits[0].argmax(axis=0).astype(np.uint8))
    height, width = original.shape[:2]
    labels = np.asarray(labels.resize((width, height), Image.Resampling.NEAREST))
    # Keep a small margin at feature boundaries such as eyebrows, lips and glasses.
    return binary_erosion(labels == 1, iterations=max(1, round(6 * height / 768)))


def leftover_mask(original, warm, confidence, skin):
    scale = original.shape[0] / 768
    warm_detail = blur(warm, 1.4 * scale) - blur(warm, 8 * scale)
    original_detail = blur(original, 1.4 * scale) - blur(original, 8 * scale)
    # A remaining spot should retain local contrast in the same direction,
    # and have nearby evidence that Warm tried to retouch it.
    residual = np.where(warm_detail * original_detail > 0, np.abs(warm_detail), 0).max(axis=2)
    correction = warm - original
    local_correction = blur(correction, 1.4 * scale) - blur(correction, 8 * scale)
    local_edit = np.abs(local_correction).max(axis=2)
    edit_evidence = gaussian_filter(local_edit, max(1, 2.5 * scale))
    fit = skin & (confidence >= .48) & (residual >= 4.5) & (edit_evidence >= 1.2)
    score = residual * confidence * np.sqrt(np.minimum(edit_evidence, 10))
    if not fit.any():
        return fit
    cutoff = np.quantile(score[fit], max(.55, 1 - .012 / fit.mean()))
    seeds = fit & (score >= cutoff)
    return binary_dilation(seeds, iterations=max(1, round(3 * scale))) & skin


@torch.inference_mode()
def repair(original, warm_model, lama, parser, device):
    tensor = torch.from_numpy(original).permute(2, 0, 1)[None].to(device) / 127.5 - 1
    edited, confidence = warm_model(tensor)
    warm = ((edited[0].permute(1, 2, 0).cpu().numpy() + 1) * 127.5).clip(0, 255)
    skin = skin_region(parser, original)
    mask = leftover_mask(original, warm, confidence[0, 0].cpu().numpy(), skin)
    return warm, mask, inpaint(lama, warm, mask, device)


def load_models(warm_path, lama_path, parser_path, device):
    torch.set_num_threads(min(4, torch.get_num_threads()))
    warm_model = RetouchUNet()
    state = torch.load(warm_path, map_location="cpu", weights_only=True)
    warm_model.load_state_dict(state["net"], strict=True)
    del state
    warm_model.to(device).eval()
    lama = torch.jit.load(str(lama_path), map_location=device).eval()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    face_parser = ort.InferenceSession(str(parser_path), options,
                                       providers=["CPUExecutionProvider"])
    return warm_model, lama, face_parser


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--strips", type=Path, help="Existing Original | Evoto | Warm strips")
    sources.add_argument("--image", type=Path, help="One aligned square face crop")
    parser.add_argument("--warm", type=Path, required=True)
    parser.add_argument("--weights", type=Path, required=True, help="Big-LaMa TorchScript weights")
    parser.add_argument("--face-parser", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cases", nargs="+", default=DEFAULT_CASES)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output folder")
    device = torch.device(args.device)
    warm_model, lama, face_parser = load_models(args.warm, args.weights, args.face_parser, device)
    args.output.mkdir(parents=True)

    if args.image:
        with Image.open(args.image) as photo:
            photo = ImageOps.exif_transpose(photo).convert("RGB")
        width, height = photo.size
        if width != height or width % 64:
            parser.error("Use an aligned square portrait crop with a side divisible by 64")
        original = np.asarray(photo, dtype=np.float32)
        warm, mask, result = repair(original, warm_model, lama, face_parser, device)
        panel(warm).save(args.output / "warm.png")
        Image.fromarray(mask.astype(np.uint8) * 255).save(args.output / "mask.png")
        panel(result).save(args.output / "warm-lama.png")
        return

    side = 260
    sheet = Image.new("RGB", (side * 5, 25 + (side + 19) * len(args.cases)), "white")
    draw = ImageDraw.Draw(sheet)
    for index, title in enumerate(("Original", "Evoto reference", "Warm", "Automatic mask", "Warm + LaMa")):
        draw.text((index * side + 8, 5), title, fill="black")

    for row, name in enumerate(args.cases):
        with Image.open(args.strips / f"{name}.jpg") as source:
            strip = source.convert("RGB")
        size = strip.height
        if strip.width < size * 2 or size % 64:
            raise ValueError(f"{name}: expected aligned input and target panels")
        original = np.asarray(strip.crop((0, 0, size, size)), dtype=np.float32)
        warm, mask, result = repair(original, warm_model, lama, face_parser, device)
        # Evoto is first consulted after inference and is used only for scoring.
        target = np.asarray(strip.crop((size, 0, 2 * size, size)), dtype=np.float32)
        edited = np.abs(blur(original - target, 1.5)).max(axis=2) > 8
        before, after = np.abs(warm - target), np.abs(result - target)
        region_before = before[edited].mean() if edited.any() else float("nan")
        region_after = after[edited].mean() if edited.any() else float("nan")
        outside_before, outside_after = before[~edited].mean(), after[~edited].mean()
        masked_delta = (after[mask] - before[mask]).mean() if mask.any() else 0
        print(f"{name}: mask {mask.mean():.2%}, edit {region_before:.3f} → {region_after:.3f}, "
              f"outside {outside_before:.3f} → {outside_after:.3f}, masked Δ {masked_delta:+.3f}", flush=True)
        mask_image = Image.fromarray(mask.astype(np.uint8) * 255)
        mask_image.save(args.output / f"{name}-mask.png")
        panel(result).save(args.output / f"{name}-warm-lama.png")
        y = 25 + row * (side + 19)
        draw.text((8, y + 1), name, fill="black")
        images = (panel(original), panel(target), panel(warm), mask_image, panel(result))
        for index, image in enumerate(images):
            sheet.paste(image.resize((side, side), Image.Resampling.LANCZOS), (index * side, y + 19))
    sheet.save(args.output / "warm-lama-auto-comparison.jpg", quality=95)


if __name__ == "__main__":
    main()
