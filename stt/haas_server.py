"""Haas-ja v1.0 Ternary を OpenAI 互換の /v1/audio/transcriptions で公開する最小サーバー（PyTorch・CPU）。

重みと、読み込みに要る haas.py・packing.py は、StudioYebisu-ship-it/Haas-ja-v1.0-Ternary の固定した revision から
setup.py が HAAS_DIR に取得する。第三者のコードなので、読み込む前に SHA-256 を stt_engine.HAAS_TERNARY と照合する。

環境変数:
  HAAS_DIR         重みと haas.py・packing.py の場所（<インストール先>/models/stt/haas-ja-ternary）
  STT_CPU_THREADS  PyTorch のスレッド数。既定 8

よく使う言葉（keywords / prompt）は、このモデルが受け付けないので、送られても使わない。
"""

import hashlib
import io
import os
import sys
import time
import wave
from pathlib import Path

import numpy as np
import torch
from fastapi import FastAPI, File, Form, UploadFile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import stt_engine  # noqa: E402  （固定した SHA-256 の表。標準ライブラリだけで読める）

PIN = stt_engine.HAAS_TERNARY
HAAS_DIR = Path(os.getenv("HAAS_DIR") or stt_engine.haas_dir(ROOT))
CPU_THREADS = int(os.getenv("STT_CPU_THREADS", "8"))
SAMPLE_RATE = 16000


def verify_files():
    """取得したファイルが、固定した SHA-256 と一致するか（一致しないものがあれば起動しない）"""
    for f in PIN["files"]:
        p = HAAS_DIR / f["path"]
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for blk in iter(lambda: fh.read(8 << 20), b""):
                h.update(blk)
        if h.hexdigest() != f["sha256"]:
            raise SystemExit(f"{p} の SHA-256 が固定した値と一致しません。setup.bat --stt-haas-ternary をもう一度実行してください。")


def read_wav(data: bytes) -> np.ndarray:
    """PCM16 WAV を 16kHz モノラル float32 にする（stt/server.py と同じ）"""
    with wave.open(io.BytesIO(data), "rb") as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"16bit PCM WAV only (sample width: {width})")
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE:
        n = int(len(audio) * SAMPLE_RATE / rate)
        audio = np.interp(np.linspace(0, len(audio), n, endpoint=False), np.arange(len(audio)), audio).astype(np.float32)
    return audio


verify_files()
sys.path.insert(0, str(HAAS_DIR))
from haas import Haas, inference_dtype, segments  # noqa: E402  （SHA-256 を照合した同梱のコード）

torch.set_num_threads(CPU_THREADS)
DTYPE = inference_dtype("cpu")      # AVX-512 BF16 / AMX がある CPU は BF16、ほかは FP32
_t = time.perf_counter()
model = Haas.load(HAAS_DIR / "haas-ja-ternary.safetensors", device="cpu", dtype=DTYPE)
print(f"[stt] Haas-ja Ternary を読み込みました（{time.perf_counter() - _t:.1f}s、{DTYPE}、{CPU_THREADS} スレッド）", flush=True)
app = FastAPI()


@app.get("/health")
async def health():
    return {"status": "ok", "model": PIN["id"], "device": "cpu", "dtype": str(DTYPE)}


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": PIN["id"], "object": "model", "owned_by": "koemado"}]}


@app.post("/v1/audio/transcriptions")
def transcriptions(file: UploadFile = File(...), language: str = Form("ja")):
    # model・prompt・keywords[] などほかの項目は受け取るだけ（このモデルは使えない）。日本語専用。
    # 重い処理なので async にせず、FastAPI のスレッドで動かす（stt/server.py と同じ）
    data = file.file.read()
    started = time.perf_counter()
    wave_ = torch.from_numpy(read_wav(data))
    if len(wave_) < 480:
        return {"text": ""}
    with torch.inference_mode():
        text = "".join(model.transcribe([chunk])[0] for chunk in segments(wave_)).strip()
    print(f"[stt] {time.perf_counter() - started:.2f}s: {text}", flush=True)
    return {"text": text}
