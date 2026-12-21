"""One-off: convert the SONICS checkpoint to model.onnx so that slopzart runs without PyTorch.

Needs a throwaway environment:
    pip install torch torchaudio torchvision --index-url https://download.pytorch.org/whl/cpu
    pip install onnx onnxscript einops timm huggingface_hub numpy librosa pyyaml
    pip install --no-deps git+https://github.com/awsaf49/sonics.git
    python export_model.py
"""
from pathlib import Path

import torch
from sonics import HFAudioClassifier

model = HFAudioClassifier.from_pretrained("awsaf49/sonics-spectttra-alpha-120s").eval()
audio = torch.zeros(1, model.config.audio.max_len)
target = Path(__file__).parent / "slopzart" / "model.onnx"
torch.onnx.export(model, (audio,), str(target), input_names=["audio"], output_names=["logit"],
                  dynamo=True, external_data=False)
print(target, f"{target.stat().st_size / 1e6:.0f} MB")
