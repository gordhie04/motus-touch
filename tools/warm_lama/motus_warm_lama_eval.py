#!/usr/bin/env python3
"""Offline Warm + Big-LaMa experiment using existing Motus comparison strips.

With no --masks directory, use Evoto-assisted masks for diagnosis. These
masks require target images and are useful only for offline evaluation.
The LaMa TorchScript checkpoint is loaded locally. Photos stay on this machine.
"""
import argparse
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import binary_dilation, distance_transform_edt, gaussian_filter
import torch


DEFAULT_CASES = ("val_032", "val_042", "val_108", "val_111", "val_129", "val_164")


def blur(rgb, radius):
    return gaussian_filter(rgb, (radius, radius, 0), mode="reflect")


def target_mask(original, warm, target):
    """Locate local Warm leftovers where Evoto made a meaningful edit."""
    scale = original.shape[0] / 768
    local_residual = blur(warm - target, 0.9 * scale) - blur(warm - target, 9 * scale)
    local_edit = blur(original - target, 0.9 * scale) - blur(original - target, 9 * scale)
    residual = np.abs(local_residual).max(axis=2)
    target_edit = np.abs(local_edit).max(axis=2)
    candidates = (target_edit > 5) & (residual > 5)
    if not candidates.any():
        return candidates
    # Rank spot centers before dilation. Keep the experiment localized.
    threshold = max(5, np.quantile(residual[candidates], 0.70),
                    np.quantile(residual[candidates], max(0, 1 - 0.01 / candidates.mean())))
    seeds = candidates & (residual >= threshold)
    border = max(1, round(8 * scale))
    seeds[:border] = seeds[-border:] = False
    seeds[:, :border] = seeds[:, -border:] = False
    return binary_dilation(seeds, iterations=max(1, round(3 * scale)))


@torch.inference_mode()
def inpaint(network, warm, mask, device):
    if not mask.any():
        return warm.copy()
    height, width = mask.shape
    pad = ((0, (-height) % 8), (0, (-width) % 8))
    rgb = np.pad(warm / 255, (*pad, (0, 0)), mode="reflect")
    binary = np.pad(mask.astype(np.float32), pad, mode="constant")
    image = torch.from_numpy(rgb).permute(2, 0, 1)[None].to(device)
    holes = torch.from_numpy(binary)[None, None].to(device)
    pred = network(image, holes)[0, :, :height, :width]
    pred = pred.permute(1, 2, 0).cpu().numpy().clip(0, 1) * 255
    if not np.isfinite(pred).all():
        raise RuntimeError("LaMa returned nonfinite pixels")
    feather = (distance_transform_edt(mask) / max(1, 2 * height / 768)).clip(0, 1)
    return np.where(mask[..., None], warm + feather[..., None] * (pred - warm), warm)


def panel(rgb):
    return Image.fromarray(np.rint(rgb).clip(0, 255).astype(np.uint8))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strips", type=Path, required=True)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--masks", type=Path, help="Optional white-on-black masks named e.g. val_032.png")
    parser.add_argument("--cases", nargs="+", default=DEFAULT_CASES)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output folder")
    torch.set_num_threads(min(4, torch.get_num_threads()))
    device = torch.device(args.device)
    network = torch.jit.load(str(args.weights), map_location=device).eval()
    args.output.mkdir(parents=True)
    side = 260
    sheet = Image.new("RGB", (5 * side, 25 + (side + 19) * len(args.cases)), "white")
    draw = ImageDraw.Draw(sheet)
    mask_label = "Evoto-assisted mask" if args.masks is None else "Manual mask"
    for i, title in enumerate(("Original", "Evoto", "Warm", mask_label, "Warm + LaMa")):
        draw.text((i * side + 8, 5), title, fill="black")

    for row, name in enumerate(args.cases):
        with Image.open(args.strips / f"{name}.jpg") as source:
            strip = source.convert("RGB")
        size = strip.height
        if strip.width < 3 * size or strip.width % size:
            raise ValueError(f"{name}: expected aligned square Original, Evoto and Warm panels")
        original, target, warm = [
            np.asarray(strip.crop((i * size, 0, (i + 1) * size, size)), dtype=np.float32)
            for i in range(3)
        ]
        if args.masks is None:
            mask = target_mask(original, warm, target)
        else:
            with Image.open(args.masks / f"{name}.png") as source:
                mask = np.asarray(source.convert("L")) >= 128
            if mask.shape != warm.shape[:2]:
                raise ValueError(f"{name}: manual mask must be {size} × {size}")
        result = inpaint(network, warm, mask, device)
        mask_image = Image.fromarray(mask.astype(np.uint8) * 255)
        mask_image.save(args.output / f"{name}-mask.png")
        panel(result).save(args.output / f"{name}-warm-lama.png")
        if mask.any():
            before = np.abs(warm - target)[mask].mean()
            after = np.abs(result - target)[mask].mean()
            print(f"{name}: {mask.mean():.1%} selected, masked RGB error {before:.2f} → {after:.2f}",
                  flush=True)
        else:
            print(f"{name}: no selected pixels", flush=True)
        y = 25 + row * (side + 19)
        draw.text((8, y + 1), name, fill="black")
        for i, image in enumerate([panel(original), panel(target), panel(warm), mask_image, panel(result)]):
            sheet.paste(image.resize((side, side), Image.Resampling.LANCZOS), (i * side, y + 19))
    sheet.save(args.output / "warm-lama-comparison.jpg", quality=95)


if __name__ == "__main__":
    main()
