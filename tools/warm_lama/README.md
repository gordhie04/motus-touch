# Warm + LaMa

Run the Motus Warm checkpoint on one aligned face crop. A mask built from
Warm's confidence, the remaining local contrast and the bundled face parser
limits where Big-LaMa can fill. The process runs locally and uses no Evoto
credits.

## Setup

Use a Python environment with the packages in `requirements.txt`.
Supply a Motus Warm checkpoint such as `warm-3k-best.pt`. Set
`--weights` to the IOpaint [Big-LaMa TorchScript export](https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt).
The tested export has MD5 `e3aa4aaa15225a33ec84f9f4bc47e500`.
Keep your checkpoints outside the Git checkout.

## Run

From the repository root, use a 768×768 crop of one face and a fresh output
folder. Substitute your own paths for the input image and checkpoints.

```bash
python3 tools/warm_lama/motus_warm_lama_auto.py \
  --image /path/to/face-crop.png \
  --warm /path/to/warm-3k-best.pt \
  --weights /path/to/big-lama.pt \
  --face-parser models/face_parsing_bisenet_resnet18.onnx \
  --output ./warm-lama-preview
```

Compare `warm.png` with `warm-lama.png`. White pixels in `mask.png` mark
the LaMa fill region. Import the preferred result into Motus for further
editing. The tool works independently of the hosted editor.
