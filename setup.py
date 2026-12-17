# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""koemado セットアップ。

PC のスペック（GPU / VRAM / RAM / 空き容量 / ポート）を調べ、合うモデルを選んで、
必要なものをすべてインストール先フォルダの中に導入する。途中で止まっても、
もう一度実行すれば続きから再開する（ダウンロード済みのものは取り直さない）。

  setup.bat                                  通常の導入
  setup.bat --dry-run                        調べて計画を表示するだけ（何も入れない）
  setup.bat --profile mid --yes              プロファイルを指定し、確認なしで進める
  setup.bat --install-dir D:\\aiavatar       インストール先（既定: このフォルダ）
  setup.bat --dry-run --simulate "vram=8,ram=32,disk=60"   別の PC を想定した判定（テスト用）
"""

import argparse
import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC_DIR))
import ctl  # noqa: E402  （起動・設定の共通処理）
import hf_dl  # noqa: E402  （Hugging Face からの取得は hf download にそろえる）
import hf_hub  # noqa: E402
import model_picker  # noqa: E402
import settings_store  # noqa: E402  （ユーザー設定・キャラクター）
import stt_engine  # noqa: E402  （音声認識: speech.cpp / faster-whisper）
import tts_engine  # noqa: E402  （音声合成: speech.cpp の Irodori-TTS / Python 版）

# =====================================================================
# 設定データ: モデルやバージョンの差し替えはこの 1 か所を直す
# =====================================================================

GIB = 1024 ** 3

# ---- 固定するバージョン（動作確認したもの） ----
PINNED = {
    # llama.cpp: 動作確認したリリースタグ。アセットは名前のパターンで選ぶ（CUDA 12 系の x64 ビルド）
    "llama_tag": "b12487",
    "llama_asset_patterns": [
        r"^llama-{tag}-bin-win-cuda-12\.\d+-x64\.zip$",
        r"^cudart-llama-bin-win-cuda-12\.\d+-x64\.zip$",
    ],
    # Irodori-TTS-Server: 動作確認したコミット（uv.lock も同じコミットのものを使う）
    "tts_repo": "https://github.com/Aratako/Irodori-TTS-Server.git",
    "tts_commit": "ce06bebd0ed243cc0fb6999ef7827b6e45d0d9d2",
    # 公式の int8 量子化チェックポイント（MIT）
    "tts_hf_checkpoint": "Aratako/Irodori-TTS-v4.1-Small-Quantized/int8-weight-only",
    # AIAvatarKit: ブラウザ UI（examples/websocket/html）を、この版のタグから取る
    "aiavatar_ui_tarball": "https://github.com/uezo/aiavatarkit/archive/refs/tags/v0.9.2.tar.gz",
    "aiavatar_ui_prefix": "aiavatarkit-0.9.2/examples/websocket/html",
    # サンプルキャラクター（ミオ）の画像: 同じタグの examples/websocket/html/images/（AIAvatarKit は Apache-2.0）。
    # koemado のリポジトリには入れず、導入時にここから取得する。環境変数 KOEMADO_SAMPLE_TARBALL_URL で取得先を差し替えられる（取得失敗のテスト用）
    "aiavatar_sample_tarball": "https://github.com/uezo/aiavatarkit/archive/refs/tags/v0.9.2.tar.gz",
    "aiavatar_sample_prefix": "aiavatarkit-0.9.2/examples/websocket/html/images",
    # git が無い PC 向けの持ち運べる Git（uv が git 依存の取得に使う）
    "mingit_url": "https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.1/MinGit-2.56.1-64-bit.zip",
    "mingit_sha256": "4a92850b6e917da4fd010669b614b55dccf5b0ec333a534cc4be4700dfefdafd",   # リリースに載っている digest
    "stt_model": "small",       # faster-whisper（予備）のモデル
    "python": "3.12",
    "tts_python": "3.10",   # Irodori-TTS-Server の uv.lock は 3.10/3.11 の wheel を前提にしている（sentencepiece 0.1.99 は 3.12 の wheel が無い）
}

# ---- 動作要件 ----
# PyTorch cu128 は CUDA 12.8 用。NVIDIA のドライバ要件（Windows）は 570.65 以上。
MIN_DRIVER = 570
MIN_COMPUTE_CAPABILITY = 7.5          # Turing（RTX 20 系）以降。bf16 と torchao の int8 が使える世代
RAM_VRAM_TOLERANCE = 0.93             # 搭載 32GB でも OS 側の表示は 31.x GiB になるので、少し余裕を持って判定する

import profiles  # noqa: E402
from profiles import (PROFILES, PROFILE_ORDER, TTS_VRAM_MIB, DESKTOP_HEADROOM_MIB, llm_settings as _llm_settings)  # noqa: E402

# ---- 容量の見積もり（GB。インストール先のドライブに必要な分） ----
# 環境の構築中は、ダウンロードのキャッシュと展開後のファイルが両方ある（キャッシュは終わりに消す）
SIZE_LABELS = {
    "llama.cpp": "llama.cpp（LLM エンジン）",
    "tts_gguf": "TTS のモデル（Irodori-TTS v4.1 Small、GGUF Q8_0。speech.cpp 用）",
    "tts_env": "TTS の実行環境（PyTorch CUDA 12.8 など。Python 版）",
    "tts_models": "TTS のモデル（Irodori int8・codec。Python 版）",
    "speechcpp": "STT: speech.cpp v" + stt_engine.SPEECHCPP["version"] + "（Vulkan。Python・CUDA 不要）",
    "stt_asr": "STT のモデル（" + stt_engine.MODELS[stt_engine.DEFAULT_MODEL]["short"] + " Q8_0）",
    "stt_env": "STT の実行環境（faster-whisper）",
    "stt_model": "STT のモデル（Whisper small）",
    "stt_haas": "STT: Haas-ja Ternary（PyTorch の CPU 版と、重み 166MB。--stt-haas-ternary のとき）",
    "app_env": "AIAvatarKit の実行環境（デスクトップのキャラ用の Qt WebEngine を含む）",
    "ui": "ブラウザ UI",
    "sample_images": "サンプルキャラの画像（AIAvatarKit の公式サンプルから取得）",
}
# (ダウンロード量, ディスク使用量) の概算 GiB。ディスクは展開後で、導入中のキャッシュ分を含む
SIZES_GB = {
    "llama.cpp": (0.67, 2.0),    # zip 2 本（321,604,361 + 391,443,627 バイト）→ 展開後 約 1.3GB（推定。zip は展開後に消す）
    "tts_gguf": (1.12, 1.12),    # 1,199,474,528 バイト
    "tts_env": (3.2, 6.0),       # PyTorch cu128 + 依存（展開後の実測 5.2GB）+ Python 3.10
    "tts_models": (1.3, 1.4),
    "speechcpp": (0.03, 0.1),    # zip 29.7MB → 展開後 約 93MB（zip は展開後に消す）
    "stt_asr": (0.61, 0.61),     # 既定モデル（haas-ja）656,381,472 バイト
    "stt_env": (0.1, 0.3),
    "stt_model": (0.5, 0.5),
    "stt_haas": (0.35, 0.9),     # PyTorch の CPU 版と依存（環境の実測 約 0.7GB）+ 重み 174,627,045 バイト
    "app_env": (0.7, 1.9),       # Python 3.12 + fastmcp・ddgs などを含む。PySide6（Qt WebEngine）が約 0.3GB / 0.7GB
    "ui": (0.04, 0.05),
    "sample_images": (0.04, 0.002),   # UI と同じアーカイブを使うので、UI も未導入のときはダウンロードを数えない
}

# サンプルキャラクターの画像（AIAvatarKit の examples の名前 → koemado の素材の名前）。
# 表情はそのまま。口の差分は、AIAvatarKit のものがすでに顔画像と同じキャンバス（512x512）の透過 PNG なので、名前を変えるだけでよい。
# 口を閉じた画像（closed）は無い。closed は「口なし」（顔画像に描かれた口のまま）として扱われる
SAMPLE_CHARACTER = "mio"
SAMPLE_EXPRESSIONS = ["neutral", "joy", "angry", "sorrow", "fun", "surprised", "eyes_closed"]
SAMPLE_MOUTHS = {"mouth_e": "e", "mouth_half": "half", "mouth_open": "open", "mouth_u": "u"}
SAMPLE_MARK = ".sample_images"
SAMPLE_MAX_BYTES = 5 * 1024 * 1024

# 会話画面（AIAvatarKit の examples/websocket/html）の英語表示を日本語にする。取得した HTML / JS をインストール先で書き換える
# （AIAvatarKit のファイルはリポジトリに入れない）。(ファイル, 元の文字列, 新しい文字列)
BARGE_IN_TIP = "オンにすると、アバターが話している途中でも話しかけて止められます。スピーカーで使うと、アバター自身の声を拾って止まることがあるので、ヘッドホンでの利用がおすすめです。オフ（既定）のときは、アバターが話し終わるまでマイクを受け付けません。"
JA_UI_STYLE = """    <style>
        .koemado-tip { position: relative; display: inline-block; width: 18px; height: 18px; line-height: 18px; text-align: center; font-size: 12px; color: #fff; background: #8e8e93; border-radius: 50%; cursor: help; outline: none; }
        .koemado-tip::after { content: attr(data-tip); position: absolute; left: 50%; bottom: 140%; transform: translateX(-50%); width: min(300px, 80vw); padding: 8px 10px; border-radius: 8px; background: #333; color: #fff; font-size: 12px; line-height: 1.5; text-align: left; opacity: 0; pointer-events: none; transition: opacity 0.15s; z-index: 300; }
        .koemado-tip:hover::after, .koemado-tip:focus::after { opacity: 1; }
    </style>
</head>"""
JA_UI_PATCHES = [
    ("index.html", "</head>", JA_UI_STYLE),
    ("index.html", '<button id="chatBtn">Start</button>', '<button id="chatBtn">開始</button>'),
    ("index.html", '<div class="toggle-container">',
     '<div class="toggle-container" title="' + BARGE_IN_TIP + '">'),
    ("index.html", '<span class="toggle-label">Barge-in</span>',
     '<span class="toggle-label">割り込み</span>\n            <span class="koemado-tip" tabindex="0" role="note" aria-label="割り込みの説明" data-tip="' + BARGE_IN_TIP + '">?</span>'),
    ("index.html", "<span>Input: </span>", "<span>入力: </span>"),
    ("index.html", 'alt="Avatar Face"', 'alt="アバター"'),
    ("index.html", 'aria-label="Camera: Off" title="Camera: Off"', 'aria-label="カメラ: オフ" title="カメラ: オフ"'),
    ("index.html", '["Camera: Off", "Camera: On-demand", "Camera: Stream"]', '["カメラ: オフ", "カメラ: 必要なときだけ", "カメラ: 常時"]'),
    ("index.html", '"send_query_to_openclaw": "Asking OpenClaw🦞",',
     '"send_query_to_openclaw": "OpenClaw に頼んでいます🦞",\n                "get_weather": "天気を調べています",\n                "web_search": "検索しています",\n                "web_fetch": "ページを読んでいます",\n                "remember": "覚えています",\n                "recall": "思い出しています",\n                "ask_agent": "エージェントに頼んでいます",\n                "check_agent_tasks": "作業の進み具合を確認しています",'),
    ("ui.js", 'this.chatBtn.textContent = "Start";', 'this.chatBtn.textContent = "開始";'),
    ("ui.js", 'this.chatBtn.textContent = "Stop";', 'this.chatBtn.textContent = "停止";'),
    ("ui.js", 'this.speakerLabelUser = "User";', 'this.speakerLabelUser = "あなた";'),
    ("ui.js", "`Tool Call: ${name}`", "`ツールを使っています: ${name}`"),
]
JA_UI_MARK = ".koemado_ja"


def localize_ui(html: Path) -> list[str]:
    """会話画面の英語表示を日本語にする。書き換えた項目の一覧を返す（元の文字列が見つからないものは飛ばす）"""
    done = []
    for fname, old, new in JA_UI_PATCHES:
        f = html / fname
        if not f.exists():
            continue
        text = f.read_text(encoding="utf-8")
        if old in text and new not in text:
            f.write_text(text.replace(old, new, 1), encoding="utf-8")
            done.append(f"{fname}: {old[:40]}")
    (html / JA_UI_MARK).write_text("ok")
    return done
DISK_MARGIN_GB = 3.0

STATE_FILE = "config.json"

# ---- 既定のキャラクターの声（voices/ に同梱。Voice Design で作った成人女性の声） ----
DEFAULT_VOICE = "mio_bright"
DEFAULT_TTS_NUM_STEPS = 24
DEFAULT_TTS_SEED = 42

# =====================================================================


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def say(*a, **k):
    print(*a, **k, flush=True)


def die(msg: str, code: int = 1):
    say(f"\n[中止] {msg}")
    sys.exit(code)


# ---------------------------------------------------------------- ハード検出 ----

def ram_gib() -> tuple[float, float]:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    return st.ullTotalPhys / GIB, st.ullAvailPhys / GIB


def physical_cores() -> int:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum"],
            capture_output=True, text=True, timeout=30).stdout.strip()
        return int(out)
    except Exception:
        return max(1, (os.cpu_count() or 2) // 2)


def cpu_name() -> str:
    try:
        return subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor | Select-Object -First 1).Name"],
            capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:
        return "不明"


def detect_gpus() -> list[dict]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.free,driver_version,compute_cap", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return []
    if out.returncode != 0:
        return []
    gpus = []
    for line in out.stdout.strip().splitlines():
        idx, name, total, free, driver, cc = [x.strip() for x in line.split(",")]
        gpus.append({"index": int(idx), "name": name, "vram_mib": int(total), "vram_free_mib": int(free),
                     "driver": driver, "driver_major": int(driver.split(".")[0]), "cc": float(cc)})
    return gpus


def parse_simulate(text: str | None) -> dict:
    sim = {}
    if not text:
        return sim
    for part in text.split(","):
        if not part.strip():
            continue
        k, _, v = part.partition("=")
        sim[k.strip().lower()] = v.strip()
    return sim


def detect_hardware(install_dir: Path, sim: dict) -> dict:
    gpus = detect_gpus()
    hw = {"simulated": sorted(sim)}
    if gpus:
        g = max(gpus, key=lambda x: x["vram_mib"])
        hw["gpu"] = dict(g)
    else:
        hw["gpu"] = None
    total, avail = ram_gib()
    probe = install_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    disk_free = shutil.disk_usage(probe).free / GIB
    hw.update({
        "ram_total_gib": total, "ram_free_gib": avail,
        "cores": physical_cores(), "cpu": cpu_name(),
        "disk_free_gib": disk_free, "drive": probe.drive or str(probe),
    })
    hw["vulkan_ok"], hw["vulkan_why"] = stt_engine.vulkan_loader_found()
    # 模擬入力で上書き（テスト用）
    if sim:
        if "vulkan" in sim:
            hw["vulkan_ok"] = sim["vulkan"] not in ("0", "no", "false")
            if not hw["vulkan_ok"]:
                os.environ[stt_engine.ENV_NO_VULKAN] = "1"      # 以降の判定（speech.cpp が使えるか）もこの模擬に従う
                hw["vulkan_why"] = stt_engine.vulkan_loader_found()[1]
        if hw["gpu"] is None and ("vram" in sim):
            hw["gpu"] = {"index": 0, "name": "(模擬 GPU)", "vram_mib": 0, "vram_free_mib": 0,
                         "driver": "999.0", "driver_major": 999, "cc": 8.9}
        if hw["gpu"] is not None:
            if "vram" in sim:
                hw["gpu"]["vram_mib"] = int(float(sim["vram"]) * 1024)
                hw["gpu"]["vram_free_mib"] = hw["gpu"]["vram_mib"]
            if "vram_free" in sim:
                hw["gpu"]["vram_free_mib"] = int(float(sim["vram_free"]) * 1024)
            if "driver" in sim:
                hw["gpu"]["driver_major"] = int(float(sim["driver"]))
                hw["gpu"]["driver"] = sim["driver"]
            if "cc" in sim:
                hw["gpu"]["cc"] = float(sim["cc"])
        if "ram" in sim:
            hw["ram_total_gib"] = float(sim["ram"])
            hw["ram_free_gib"] = float(sim["ram"]) * 0.7
        if "disk" in sim:
            hw["disk_free_gib"] = float(sim["disk"])
        if "cores" in sim:
            hw["cores"] = int(sim["cores"])
    return hw


def print_hardware(hw: dict):
    g = hw["gpu"]
    say("=== 検出した環境 " + ("（模擬入力あり: " + ", ".join(hw["simulated"]) + "）" if hw["simulated"] else "") + " ===")
    if g:
        say(f"  GPU        : {g['name']}  VRAM {g['vram_mib'] / 1024:.1f} GiB（空き {g['vram_free_mib'] / 1024:.1f} GiB）")
        say(f"  ドライバ   : {g['driver']}   Compute Capability: {g['cc']}")
    else:
        say("  GPU        : NVIDIA GPU が見つかりません")
    say(f"  CPU        : {hw['cpu']}（物理コア {hw['cores']}）")
    say(f"  メモリ     : {hw['ram_total_gib']:.1f} GiB（空き {hw['ram_free_gib']:.1f} GiB）")
    say(f"  空き容量   : {hw['disk_free_gib']:.1f} GiB（{hw['drive']}）")
    say("  Vulkan     : " + ("vulkan-1.dll あり（speech.cpp を使えます）" if hw.get("vulkan_ok") else "vulkan-1.dll が見つかりません（speech.cpp は使えません）"))


def check_requirements(hw: dict, external: bool = False):
    g = hw["gpu"]
    if not g:
        die("NVIDIA GPU が見つかりません（nvidia-smi が動きません）。\n"
            "  このソフトは音声合成（TTS）に NVIDIA GPU を使います。CPU だけでは 1 文の生成に十数秒かかり、会話になりません。\n"
            "  GPU があるのに出る場合は、NVIDIA ドライバを入れ直してください。")
    if g["driver_major"] < MIN_DRIVER:
        die(f"NVIDIA ドライバが古すぎます（{g['driver']}）。{MIN_DRIVER} 以上が必要です。\n"
            "  PyTorch（CUDA 12.8 版）の要件です。https://www.nvidia.com/Download/index.aspx から最新のドライバに更新して、もう一度実行してください。\n"
            "  （このスクリプトはドライバを更新しません）")
    if g["cc"] < MIN_COMPUTE_CAPABILITY:
        die(f"GPU（{g['name']}、Compute Capability {g['cc']}）が古すぎます。{MIN_COMPUTE_CAPABILITY} 以上（RTX 20 シリーズ以降）が必要です。")
    if external:
        if g["vram_mib"] / 1024 < 4 * RAM_VRAM_TOLERANCE or hw["ram_total_gib"] < 8 * RAM_VRAM_TOLERANCE:
            die("外部の LLM を使う場合でも、TTS 用に VRAM 4GB 以上・メモリ 8GB 以上が必要です。")


# ---------------------------------------------------------------- プロファイル選択 ----

def meets(hw: dict, name: str) -> bool:
    p = PROFILES[name]
    vram_gib = hw["gpu"]["vram_mib"] / 1024
    return vram_gib >= p["min_vram_gib"] * RAM_VRAM_TOLERANCE and hw["ram_total_gib"] >= p["min_ram_gib"] * RAM_VRAM_TOLERANCE


def sample_images_done(install: Path) -> bool:
    """サンプルキャラの画像を取得済み（または、サンプルキャラのフォルダが無い）"""
    d = install / "characters" / SAMPLE_CHARACTER
    if (d / SAMPLE_MARK).exists():
        return True
    return (install / "characters").exists() and not d.exists()


# 音声認識の導入方針。auto = Vulkan が使えれば speech.cpp、使えなければ faster-whisper。both = 両方（設定画面で切り替えて試せる）
# haas = Haas-ja Ternary（PyTorch・CPU）も入れるか（--stt-haas-ternary。mode とは別に、追加で入れる）
STT_PLAN = {"mode": "speechcpp", "haas": False}
# 音声合成の導入方針。auto = python（既定）。speechcpp = speech.cpp の Irodori-TTS（Vulkan が使えるとき）。both = 両方（設定画面で切り替えられる）
TTS_PLAN = {"mode": "python"}
STT_KEYS = {"speechcpp": ("speechcpp", "stt_asr"), "faster-whisper": ("stt_env", "stt_model"),
            "both": ("speechcpp", "stt_asr", "stt_env", "stt_model")}
TTS_KEYS = {"speechcpp": ("speechcpp", "tts_gguf"), "python": ("tts_env", "tts_models"),
            "both": ("speechcpp", "tts_gguf", "tts_env", "tts_models")}
OPTIONAL_KEYS = ("speechcpp", "stt_asr", "stt_env", "stt_model", "stt_haas", "tts_gguf", "tts_env", "tts_models")


def needed_keys() -> set:
    return set(STT_KEYS[STT_PLAN["mode"]]) | set(TTS_KEYS[TTS_PLAN["mode"]]) | ({"stt_haas"} if STT_PLAN.get("haas") else set())


def speechcpp_done(install: Path) -> bool:
    return stt_engine.speechcpp_current(install)


def decide_stt(requested: str, hw: dict) -> tuple[str, str]:
    """(導入方針, 案内)。requested: auto / speechcpp / faster-whisper / both"""
    ok, why = hw["vulkan_ok"], hw["vulkan_why"]
    if requested == "auto":
        if ok:
            return "speechcpp", ""
        return "faster-whisper", (why + " 従来の faster-whisper（CPU）を入れて使います。"
                                  "Vulkan が使えるようになったら、`setup.bat --stt both` で speech.cpp も追加できます。")
    if requested in ("speechcpp", "both") and not ok:
        return "faster-whisper", why + " speech.cpp は動かせないので、faster-whisper（CPU）だけを入れます。"
    return requested, ""


def decide_tts(requested: str, hw: dict) -> tuple[str, str]:
    """(導入方針, 案内)。requested: auto / python / speechcpp / both。auto は Python 版（既定）"""
    ok, why = hw["vulkan_ok"], hw["vulkan_why"]
    if requested == "auto":
        return "python", ""
    if requested in ("speechcpp", "both") and not ok:
        return "python", why + " speech.cpp の TTS は動かせないので、Python 版の Irodori-TTS-Server だけを入れます。"
    return requested, ""


def tts_summary() -> str:
    m = {"python": "Irodori-TTS v4.1 Small（Python 版、int8、PyTorch CUDA）", "speechcpp": "Irodori-TTS v4.1 Small（speech.cpp、GGUF Q8_0。Python・PyTorch 不要）",
         "both": "Python 版 + speech.cpp（設定画面で切り替え）"}
    return m[TTS_PLAN["mode"]]


def stt_summary() -> str:
    m = {"speechcpp": "speech.cpp（Vulkan。GPU か CPU）+ " + stt_engine.MODELS[stt_engine.DEFAULT_MODEL]["short"],
         "faster-whisper": "faster-whisper small（CPU）", "both": "speech.cpp + faster-whisper（切り替え可）"}
    return m[STT_PLAN["mode"]] + (" + Haas-ja Ternary（PyTorch・CPU。設定画面で切り替え）" if STT_PLAN.get("haas") else "")


def component_state(install: Path, name: str) -> bool:
    """その部品がすでに導入済みか（容量の見積もりから差し引く）"""
    return {
        "llama.cpp": (install / "llama.cpp" / "llama-server.exe").exists(),
        "tts_gguf": tts_engine.model_present(install, tts_engine.DEFAULT_MODEL),
        "tts_env": (install / "tts" / ".venv" / ".setup_ok").exists(),
        "tts_models": (install / "hf-home" / ".tts_prefetched").exists(),
        "speechcpp": speechcpp_done(install),
        "stt_asr": stt_engine.model_present(install, stt_engine.DEFAULT_MODEL),
        "stt_env": (install / "stt" / ".venv" / ".setup_ok").exists(),
        "stt_model": (install / "hf-home" / ".stt_prefetched").exists(),
        "stt_haas": stt_engine.haas_installed(install),
        "app_env": (install / "app" / ".venv" / ".setup_ok").exists(),
        "ui": (install / "app" / "html" / ".portable_overlay").exists(),
        "sample_images": sample_images_done(install),
    }[name]


def model_present(install: Path, name: str) -> bool:
    m = PROFILES[name]["model"]
    f = install / "models" / m["file"]
    return f.exists() and f.stat().st_size >= m["size_bytes"]


def _item(label: str, dl: float, disk: float, done: bool = False, partial_gb: float = 0.0) -> dict:
    """done: 導入済み。partial_gb: 取りかけのダウンロード済みの量（残りから差し引く）"""
    if done:
        return {"label": label, "dl": 0.0, "disk": 0.0, "done": True, "partial": 0.0}
    got = min(partial_gb, dl)
    return {"label": label, "dl": dl - got, "disk": max(0.0, disk - got), "done": False, "partial": got}


def model_partial_gb(install: Path, size_bytes: int, local_dir: Path | None = None) -> float:
    """hf download の途中ファイル（<local-dir>/.cache/huggingface/download/*.incomplete）の合計（同じファイルの重複は最大の 1 つ）"""
    inc = hf_dl.incomplete_map(local_dir or (install / "models"))
    return min(sum(inc.values()), size_bytes) / GIB


def choice_dir(install: Path, choice: dict) -> Path:
    return install / "models" / choice["repo"].replace("/", "--")


def choice_present(install: Path, choice: dict) -> bool:
    d = choice_dir(install, choice)
    return all((d / f["path"]).exists() and (not f.get("size") or (d / f["path"]).stat().st_size == f["size"]) for f in choice["files"])


def _components(install: Path, skip: tuple = ()) -> list[dict]:
    out = []
    for key, (dl, disk) in SIZES_GB.items():
        if key in skip:
            continue
        if key in OPTIONAL_KEYS and key not in needed_keys():
            continue
        if key == "sample_images" and not component_state(install, "ui"):
            dl = 0.0
        out.append(_item(SIZE_LABELS[key], dl, disk, component_state(install, key)))
    return out


def _finish_plan(items: list[dict]) -> dict:
    dl = sum(i["dl"] for i in items)
    disk = sum(i["disk"] for i in items)
    return {"items": items, "download_gb": dl, "disk_gb": disk, "need_gb": disk + DISK_MARGIN_GB}


def plan_for(install: Path, name: str, choice: dict | None = None) -> dict:
    if choice:
        gb = choice["size_bytes"] / GIB
        first = sorted(f["path"] for f in choice["files"])[0]
        items = [_item(f"LLM モデル {choice['repo']}:{Path(first).name}", gb, gb, choice_present(install, choice),
                       model_partial_gb(install, choice["size_bytes"], choice_dir(install, choice)))]
        items += _components(install)
        return _finish_plan(items)
    m = PROFILES[name]["model"]
    gb = m["size_bytes"] / GIB
    items = [_item(f"LLM モデル {m['file']}", gb, gb, model_present(install, name), model_partial_gb(install, m["size_bytes"]))]
    items += _components(install)
    plan = _finish_plan(items)
    plan["model_gb"] = gb
    return plan


def plan_external(install: Path) -> dict:
    """外部の推論サーバーを使うとき: llama.cpp と GGUF は不要"""
    return _finish_plan(_components(install, skip=("llama.cpp",)))


def strata_installer_args(install: Path, port: int, vision: str) -> list[str]:
    """Strata のインストーラー（START-HERE.bat）に渡す引数。モデルの選択は Strata 側の画面に任せる"""
    reserve = ctl.STRATA_RESERVE_MIB + (ctl.STRATA_VISION_GPU_MIB if vision == "gpu" else 0)
    return ["--setup", "--port", str(port), "--data-dir", str(install / "strata-data"),
            "--vram-reserve-mib", str(reserve), "--vision", vision or "no"]


def strata_installed(install: Path) -> bool:
    info = ctl.strata_info(install)
    return bool(info and info.get("bat"))


def strata_partial_gb(install: Path) -> float:
    d = install / "strata-data"
    total = 0
    if d.is_dir():
        for f in d.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                pass
    return total / GIB


def plan_strata(install: Path, vision: str = "no") -> dict:
    """Strata を入れるとき: GGUF と llama.cpp は不要。Strata 本体とモデルは Strata のインストーラーが取得する"""
    st = profiles.STRATA
    items = [_item("Strata（別途、Strata のインストーラーで最大約 90GB）", st["download_gb"], st["disk_gb"],
                   strata_installed(install), strata_partial_gb(install))]
    if vision in ("gpu", "cpu") and not strata_installed(install):
        items.append(_item("Strata の画像認識（エンコーダ約 0.9GB + 補助ツール）", 1.0, 1.2))
    items += _components(install, skip=("llama.cpp",))
    return _finish_plan(items)


def strata_eligible(hw: dict, profile: str | None, install: Path) -> bool:
    """Strata の要件（VRAM 12GB 以上・RAM 48GB 以上・ディスクは Strata 込みで足りる）を満たすとき。プロファイルは問わない"""
    st = profiles.STRATA
    if hw["gpu"]["vram_mib"] / 1024 < st["min_vram_gib"] * RAM_VRAM_TOLERANCE or hw["ram_total_gib"] < st["min_ram_gib"] * RAM_VRAM_TOLERANCE:
        return False
    return hw["disk_free_gib"] >= plan_strata(install)["need_gb"]


def choose_profile(hw: dict, install: Path, forced: str | None) -> tuple[str, list[str]]:
    notes = []
    if forced:
        if not meets(hw, forced):
            p = PROFILES[forced]
            notes.append(f"指定された {forced} は推奨要件（VRAM {p['min_vram_gib']}GB 以上・メモリ {p['min_ram_gib']}GB 以上）に届いていません。動かない可能性があります。")
        plan = plan_for(install, forced)
        if hw["disk_free_gib"] < plan["need_gb"]:
            die(f"空き容量が足りません。{forced} には約 {plan['need_gb']:.0f} GiB 必要ですが、{hw['drive']} の空きは {hw['disk_free_gib']:.1f} GiB です。")
        return forced, notes

    natural = next((n for n in PROFILE_ORDER if meets(hw, n)), None)
    if natural is None:
        low = PROFILES["low"]
        die(f"この PC では動かせません。最低でも VRAM {low['min_vram_gib']}GB・メモリ {low['min_ram_gib']}GB が必要です。\n"
            f"  検出: VRAM {hw['gpu']['vram_mib'] / 1024:.1f} GiB / メモリ {hw['ram_total_gib']:.1f} GiB")
    start = PROFILE_ORDER.index(natural)
    for name in PROFILE_ORDER[start:]:
        plan = plan_for(install, name)
        if hw["disk_free_gib"] >= plan["need_gb"]:
            if name != natural:
                notes.append(f"スペック上は {natural} ですが、空き容量が足りないため {name} に下げました。")
            return name, notes
        notes.append(f"{name}: 約 {plan['need_gb']:.0f} GiB 必要 > 空き {hw['disk_free_gib']:.1f} GiB")
    low_plan = plan_for(install, "low")
    die(f"空き容量が足りません。最小の構成（low）でも約 {low_plan['need_gb']:.0f} GiB 必要です（{hw['drive']} の空き: {hw['disk_free_gib']:.1f} GiB）。\n"
        "  別のドライブを --install-dir で指定するか、空きを増やしてください。")


def llm_settings(name: str, hw: dict) -> dict:
    return _llm_settings(name, hw["gpu"]["vram_mib"])


def show_plan(hw: dict, name: str, notes: list[str], plan: dict, llm: dict, install: Path, ports: dict, args=None, choice: dict | None = None):
    if name in ("external", "strata"):
        say("\n=== 選んだ構成 ===")
        if name == "strata":
            say("  LLM : Strata（Qwen3.8-Flash-Next）を導入して使う。llama.cpp と同梱のモデルは入れません")
        else:
            say(f"  LLM : 外部の推論サーバーを使う（{args.llm_url}）。llama.cpp とモデルは入れません")
            if settings_store.is_cloud_url(args.llm_url):
                say("  ※ 会話の内容が外部のサービスに送られます。")
        say("  TTS : " + tts_summary() + "\n  STT : " + stt_summary())
        for n in notes:
            say(f"  ※ {n}")
        _show_items(hw, plan, install, ports)
        return
    p = PROFILES[name]
    say("\n=== 選んだプロファイル ===")
    say(f"  {name}: {p['label']}")
    if choice:
        first = sorted(f["path"] for f in choice["files"])[0]
        say(f"  LLM : {choice['repo']} / {first}（{choice['size_bytes'] / GIB:.1f} GiB{'、' + str(len(choice['files'])) + ' 分割' if len(choice['files']) > 1 else ''}）  ← 自分で選んだモデル")
        say(f"        種類: {'MoE' if choice['kind'] == 'moe' else 'dense'}。プロファイルの既定（{p['model']['repo']}）の代わりに、こちらを入れます")
        if llm["info"].get("n_cpu_moe") is not None:
            say(f"        専門家（MoE）のうち {llm['info']['n_cpu_moe']}/{choice['moe_layers']} 層を CPU 側に置く（サイズからの推定。LLM の VRAM 見込み 約 {llm['info']['llm_vram_estimate_mib'] / 1024:.1f} GiB）")
        else:
            say(f"        VRAM に収まる分だけ GPU に載せる（--fit。TTS 用に約 {llm['fit_target_mib'] / 1024:.1f} GiB の余白を残す）")
    else:
        say(f"  LLM : {p['model']['repo']} / {p['model']['file']}（{p['model']['size_bytes'] / GIB:.1f} GiB）")
    if choice:
        pass
    elif p["llm_mode"] == "moe_layers":
        say(f"        専門家（MoE）のうち {llm['info']['n_cpu_moe']}/{p['moe_layers']} 層を CPU 側に置く（LLM の VRAM 見込み 約 {llm['info']['llm_vram_estimate_mib'] / 1024:.1f} GiB）")
    else:
        say(f"        VRAM に収まる分だけ GPU に載せる（TTS 用に約 {llm['fit_target_mib'] / 1024:.1f} GiB の余白を残す）")
    say("  TTS : " + tts_summary() + "\n  STT : " + stt_summary())
    for n in notes:
        say(f"  ※ {n}")
    g = hw["gpu"]
    if g["vram_free_mib"] < (TTS_VRAM_MIB + 2500):
        say(f"  ※ GPU の空きメモリが {g['vram_free_mib'] / 1024:.1f} GiB しかありません。他のアプリ（ゲームや 3D ソフト等）を閉じると安定します。")
    _show_items(hw, plan, install, ports)


def _minutes(gb: float, mbps: float) -> str:
    """回線の実効速度を公称の 80% として、ダウンロードだけの概算時間"""
    m = gb * 1024 * 8 / (mbps * 0.8) / 60
    if m < 1:
        return "1 分未満"
    if m >= 120:
        return f"約 {m / 60:.1f} 時間"
    return f"約 {m:.0f} 分"


def _show_items(hw: dict, plan: dict, install: Path, ports: dict):
    resumed = any(i["partial"] > 0 for i in plan["items"]) or any(i["done"] for i in plan["items"])
    say("\n=== インストール内容（" + ("途中まで済んでいる分を差し引いた、残りの量" if resumed else "これから必要な分") + "） ===")
    say(f"  {'項目':<46}{'ダウンロード':>12}{'ディスク':>10}")
    for i in plan["items"]:
        if i["done"]:
            say(f"  {i['label']:<44}  導入済み")
        else:
            extra = f"（取得済み {i['partial']:.1f} GiB を差し引き）" if i["partial"] > 0 else ""
            say(f"  {i['label']:<44}{i['dl']:>8.1f} GiB{i['disk']:>7.1f} GiB {extra}")
    free = hw["disk_free_gib"]
    say(f"  {'ダウンロード量の合計':<44}{plan['download_gb']:>8.1f} GiB")
    say(f"  {'ディスク使用量の合計（展開後。余裕 ' + format(DISK_MARGIN_GB, '.0f') + ' GiB を除く）':<40}{'':>8}{plan['disk_gb']:>7.1f} GiB")
    say(f"  インストール先の空き容量: {free:.1f} GiB（{hw['drive']}）→ 導入後の残り 約 {free - plan['need_gb']:.1f} GiB（余裕 {DISK_MARGIN_GB:.0f} GiB を含めて計算）")
    dl = plan["download_gb"]
    say(f"  ダウンロードの目安: 100Mbps で{_minutes(dl, 100)}、1Gbps で{_minutes(dl, 1000)}"
        "（回線の実効速度を公称の 80% として計算。展開・環境構築の時間は別にかかります）")
    say(f"  インストール先: {install}")
    say(f"  ポート: LLM {ports['llm']} / TTS {ports['tts']} / STT {ports['stt']} / アプリ {ports['app']}（すべて 127.0.0.1 のみ）")


def strata_box(hw: dict, install: Path, profile: str | None = None):
    st = profiles.STRATA
    line = "=" * 70
    vram = hw["gpu"]["vram_mib"] / 1024
    pname = f"{profile}: {PROFILES[profile]['label']}" if profile in PROFILES else "同梱"
    better = {"high": "同梱の high（Qwen3.6-35B-A3B）より返答の質が上がります", "mid": "同梱の mid（Gemma 4 26B-A4B）より大幅に高性能です",
              "low": "同梱の low（Gemma 4 E4B）より大幅に高性能です"}.get(profile, "同梱の LLM より大幅に高性能です")
    say("\n" + line)
    say("  おすすめ: この PC なら Strata（Qwen3.8-Flash-Next）が動きます")
    say(f"  {better}。こちらを推奨します。")
    say(line)
    say(f"  ・ダウンロード量: 最大約 {st['download_gb']} GB（選ぶモデルによる。ディスクは約 {st['disk_gb']} GB 必要）。初回の導入は時間がかかります")
    if vram < 20:
        say(f"  ・この PC の VRAM は {vram:.0f}GB です。VRAM が小さいほど専門家のキャッシュが小さくなり、速度が下がります。")
        say("    目安（Strata の README、RTX 5070 12GB・RAM 64GB の実測）: IQ2_XS で約 79 tokens/s、IQ3_S で約 53 tokens/s")
    say("  ・Strata は 1 リクエストずつしか処理しません（会話が重なると順番待ちになります）")
    say("  ・起動時に 1〜3 分、PC が重くなります（モデルを RAM に読み込むため。初回はさらに長い）")
    say("  ・Strata は別のソフトウェアです（ライセンスは Strata 側。MIT + モデルごとのライセンス）")
    say(f"  ・要件: VRAM {st['min_vram_gib']}GB 以上 / RAM {st['min_ram_gib']}GB 以上 / ディスク約 {st['disk_gb']}GB。RAM 32GB では Coder 版（コード向け）しか載らず、日本語の雑談に弱いので案内しません")
    say("  ・Strata が VRAM を埋めすぎないよう、TTS 用に約 3.5GB の余白を設定します")
    say("")
    say("  [1] Strata を導入して使う（推奨）")
    say("      → インストール先の strata\\ に取得し、Strata のインストーラーを別ウィンドウで起動します。")
    say("        モデルの選択とダウンロードは Strata 側の画面で行います。")
    say("  [2] Strata はもう入っている（URL を入力して使う）")
    say(f"  [3] 同梱の LLM（{pname}）で続ける")
    say(line)


# ---------------------------------------------------------------- ダウンロード部品 ----

download = ctl.download


def run(cmd, cwd=None, env=None, check=True, quiet=False) -> subprocess.CompletedProcess:
    shown = " ".join(str(c) for c in cmd)
    say(f"  $ {shown[:200]}")
    proc = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env)
    if check and proc.returncode != 0:
        die(f"コマンドが失敗しました（コード {proc.returncode}）: {shown[:200]}")
    return proc


class Installer:
    def __init__(self, install: Path, cfg: dict, hw: dict):
        self.root = install
        self.cfg = cfg
        self.hw = hw
        self.uv = None
        self.env = None
        self.speechcpp_failed = False

    # ---- 準備 ----
    def prepare_env(self):
        r = self.root
        self.env = ctl.base_env(self.cfg, r)
        self.env.update({
            "UV_CACHE_DIR": str(r / ".uv" / "cache"),
            "UV_PYTHON_INSTALL_DIR": str(r / ".uv" / "python"),
            "UV_PYTHON_PREFERENCE": "only-managed",   # PC にある別の Python を使わず、uv の Python をインストール先に入れる
            "UV_HTTP_TIMEOUT": "300",
        })
        self.env.pop("UV_PROJECT_ENVIRONMENT", None)
        uv = shutil.which("uv")
        local = SRC_DIR / "tools" / "uv.exe"
        self.uv = str(local) if local.exists() else uv
        if not self.uv:
            die("uv が見つかりません。setup.bat から実行してください。")
        # git: 無ければ持ち運べる MinGit を入れる
        if not shutil.which("git"):
            mingit = r / ".tools" / "mingit"
            if not (mingit / "cmd" / "git.exe").exists():
                say("\n[準備] git が見つからないので、持ち運べる Git（MinGit）を入れます。")
                zpath = r / ".tools" / "mingit.zip"
                download(PINNED["mingit_url"], zpath, "MinGit")
                got = sha256_file(zpath)
                if got != PINNED["mingit_sha256"]:
                    zpath.unlink(missing_ok=True)
                    die(f"MinGit の SHA-256 が一致しません（{got}）。ダウンロードが壊れたか、配布物が差し替えられた可能性があります。zip は削除しました。もう一度 setup.bat を実行してください。")
                with zipfile.ZipFile(zpath) as z:
                    z.extractall(mingit)
                zpath.unlink()
            self.env["PATH"] = str(mingit / "cmd") + os.pathsep + self.env["PATH"]

    def uv_run(self, args, cwd=None):
        return run([self.uv] + args, cwd=cwd, env=self.env)

    # ---- ファイルの配置（インストール先がこのフォルダ以外のとき） ----
    def deploy_files(self):
        if self.root == SRC_DIR:
            return
        say("\n[配置] プログラムのファイルをインストール先にコピーします。")
        ignore = shutil.ignore_patterns(".venv", "__pycache__", ".env", ".env.local", "data", "html", "*.db", "*.db-*",
                                        "recorded_voices", "logs")
        for name in ["ctl.py", "supervisor.py", "profiles.py", "stt_engine.py", "tts_engine.py", "voice_emotion.py", "hf_hub.py", "hf_dl.py", "model_picker.py", "settings_store.py", "tools_store.py", "configure.py", "setup.py",
                     "start.bat", "debug-start.bat", "stop.bat", "setup.bat", "configure.bat", "koemado.ico", "koemado.vbs", "display_env.py", "display.py", "display.bat", "start-mascot.bat", "start-browser.bat", "mascot.py", "README.md", "LICENSE"]:
            if (SRC_DIR / name).exists():
                shutil.copy2(SRC_DIR / name, self.root / name)
        for d in ["app", "stt", "voices", "html-overrides", "tools", "console_ui"]:
            shutil.copytree(SRC_DIR / d, self.root / d, dirs_exist_ok=True, ignore=ignore)
        # キャラクターとスキルはユーザーが編集するので、無いファイルだけコピーする
        for sub in ("characters", "skills"):
            if not (SRC_DIR / sub).exists():
                continue
            for f in (SRC_DIR / sub).rglob("*"):
                if f.is_file():
                    dst = self.root / sub / f.relative_to(SRC_DIR / sub)
                    if not dst.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(f, dst)

    # ---- llama.cpp ----
    def install_llama(self):
        dest = self.root / "llama.cpp"
        if (dest / "llama-server.exe").exists():
            say("\n[llama.cpp] 導入済み")
            return
        tag = PINNED["llama_tag"]
        say(f"\n[llama.cpp] {tag}（CUDA 12 ビルド）を入れます。")
        req = urllib.request.Request(f"https://api.github.com/repos/ggml-org/llama.cpp/releases/tags/{tag}",
                                     headers={"User-Agent": "koemado"})
        assets = json.load(urllib.request.urlopen(req, timeout=60))["assets"]
        dl = self.root / ".downloads"
        for pattern in PINNED["llama_asset_patterns"]:
            rx = re.compile(pattern.format(tag=tag))
            hit = sorted(a for a in assets if rx.match(a["name"]))
            if not hit:
                die(f"llama.cpp {tag} に {pattern} に合うファイルがありません。")
            asset = hit[-1]
            zpath = dl / asset["name"]
            download(asset["browser_download_url"], zpath)
            # GitHub の API が返すアセットの digest（"sha256:…"）と照合する。digest が無いリリースでは検証を省く
            want = str(asset.get("digest") or "")
            if want.lower().startswith("sha256:"):
                got = sha256_file(zpath)
                if got != want[7:].lower():
                    zpath.unlink(missing_ok=True)
                    die(f"{asset['name']} の SHA-256 が一致しません。\n  取得したファイル: {got}\n  GitHub の digest: {want[7:]}\n"
                        "  ダウンロードが壊れたか、配布物が差し替えられた可能性があります。zip は削除しました。もう一度 setup.bat を実行してください。")
                say(f"  SHA-256 の検証: 一致（{got[:16]}…）")
            else:
                say("  （GitHub が digest を返さないので、SHA-256 の検証は省きます）")
            with zipfile.ZipFile(zpath) as z:
                z.extractall(dest)
            zpath.unlink()
        if not (dest / "llama-server.exe").exists():
            die("llama-server.exe が展開されませんでした。")

    # ---- Hugging Face の CLI（hf。モデルの取得はすべて hf download）----
    def install_hf_cli(self):
        # 入っていても、固定バージョン（HF_PINS）と違えば入れ直す（ensure_hf_cli が .pins で見分ける）
        say("\n[準備] Hugging Face の CLI（hf download。hf_xet 入り）を入れます。")
        hf_dl.ensure_hf_cli(self.root, self.uv, env=self.env, python=PINNED["python"], log=say)

    def run_download(self, repo: str, files: list[dict], local_dir: Path, label: str, revision: str = ""):
        """hf download（遅いときは並列の Range 取得に切り替わる）。進捗を 1 行で出す。Ctrl+C で中断（続きから再開できる）"""
        status = {}
        job = hf_dl.Job(self.root, repo, files, local_dir, getattr(self, "hf_token", ""), status=status, log=lambda line: None,
                        uv=self.uv, base_env=self.env, revision=revision)
        t = threading.Thread(target=job.run, daemon=True)
        t.start()
        last = ""
        try:
            while t.is_alive():
                time.sleep(1.0)
                if status.get("status") == "running":
                    d, tot = status.get("done", 0), status.get("total", 0)
                    line = f"  {label}: {d / 1e9:6.2f} / {tot / 1e9:.2f} GB" + (f" ({d * 100 / tot:5.1f}%)" if tot else "") \
                           + f"  {status.get('speed', 0) / 1e6:6.1f} MB/s" + ("  [並列の Range 取得]" if status.get("engine") == "range" else "")
                    if line != last:
                        print("\r" + line + " " * 6, end="", flush=True)
                        last = line
        except KeyboardInterrupt:
            job.cancel()
            t.join(timeout=15)
            die("中断しました。もう一度 setup.bat を実行すると、続きから再開します。")
        print()
        if status.get("status") != "done":
            if status.get("link"):
                say(f"  {status.get('error')}\n  {status['link']}")
            die(f"{label} のダウンロードに失敗しました: {status.get('error') or status.get('status')}\n  もう一度 setup.bat を実行すると、続きから再開します。")
        if status.get("message"):
            say("  " + status["message"])

    # ---- GGUF ----
    def install_model(self, name: str, choice: dict | None = None):
        token = getattr(self, "hf_token", "") or settings_store.hf_token(self.root)
        self.hf_token = token
        if choice:
            if choice_present(self.root, choice):
                say("\n[LLM モデル] 導入済み")
                return
            say(f"\n[LLM モデル] {choice['repo']}（{choice['size_bytes'] / GIB:.1f} GiB、{len(choice['files'])} ファイル）をダウンロードします（hf download）。")
            self.run_download(choice["repo"], choice["files"], choice_dir(self.root, choice), "LLM モデル")
            if not choice_present(self.root, choice):
                die("モデルのダウンロードが完了していません。もう一度 setup.bat を実行してください（続きから再開します）。")
            return
        m = PROFILES[name]["model"]
        if model_present(self.root, name):
            say("\n[LLM モデル] 導入済み")
            return
        say(f"\n[LLM モデル] {m['repo']} / {m['file']}（{m['size_bytes'] / GIB:.1f} GiB）をダウンロードします（hf download）。")
        entry = {"path": m["file"], "size": m["size_bytes"]}
        try:
            entry = next((f for f in hf_hub.list_files(m["repo"], token) if f["path"] == m["file"]), entry)   # SHA256（遅いときの予備の検証用）
        except hf_hub.HFError:
            pass
        self.run_download(m["repo"], [entry], self.root / "models", "LLM モデル")
        if not model_present(self.root, name):
            die("モデルのダウンロードが完了していません。もう一度 setup.bat を実行してください（続きから再開します）。")

    # ---- TTS ----
    def install_tts(self):
        """TTS_PLAN に従って、speech.cpp の Irodori-TTS（既定。GGUF だけ）と Python 版 Irodori-TTS-Server（予備）を入れる。
        speech.cpp が動かなかったとき（speech devices が失敗）は、Python 版に切り替えて案内する"""
        mode = TTS_PLAN["mode"]
        self.install_voices()
        if mode in ("speechcpp", "both"):
            if STT_PLAN["mode"] == "faster-whisper" and self.speechcpp_failed:
                ok = False
            else:
                ok = self.install_speechcpp()
            if ok:
                self.install_tts_gguf(tts_engine.DEFAULT_MODEL)
            else:
                say("\n[TTS] speech.cpp を動かせなかったので、従来の Python 版 Irodori-TTS-Server（PyTorch）を入れて使います。")
                TTS_PLAN["mode"] = "python"
                self.install_tts_python()
                return
        if mode in ("python", "both"):
            self.install_tts_python()

    def install_tts_gguf(self, key: str):
        m = tts_engine.TTS_MODELS[key]
        f = tts_engine.model_file(key)
        if tts_engine.model_present(self.root, key):
            say(f"[TTS] Irodori の GGUF {f['file']} は導入済み")
            return
        say(f"[TTS] Irodori-TTS の GGUF {m['repo']} / {f['file']}（{f['size_bytes'] / GIB:.2f} GiB、MIT）をダウンロードします（hf download）。")
        d = tts_engine.models_dir(self.root)
        self.run_download(m["repo"], [{"path": f["file"], "size": f["size_bytes"], "sha256": f["sha256"]}], d, "TTS モデル", revision=m["revision"])
        got = sha256_file(d / f["file"])
        if got != f["sha256"]:
            (d / f["file"]).unlink(missing_ok=True)
            die(f"{f['file']} の SHA-256 が一致しません（{got}）。ファイルを削除しました。もう一度 setup.bat を実行してください。")
        say("  SHA-256 の検証: 一致")

    def install_voices(self):
        tts = self.root / "tts"
        # 声（参照音声）。speech.cpp は起動時にここから --add-voice で読み、Python 版はここを直接読む
        (tts / "voices").mkdir(parents=True, exist_ok=True)
        for f in (SRC_DIR / "voices").iterdir():
            if f.is_file() and f.suffix.lower() in settings_store.AUDIO_EXTS:
                shutil.copy2(f, tts / "voices" / f.name)
        shipped = SRC_DIR / "voices" / "voices_meta.json"
        if shipped.exists() and not settings_store.voices_meta_path(self.root).exists():
            settings_store.voices_meta_path(self.root).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(shipped, settings_store.voices_meta_path(self.root))

    def install_tts_python(self):
        tts = self.root / "tts"
        commit = PINNED["tts_commit"]
        marker = tts / ".venv" / ".setup_ok"
        if marker.exists() and marker.read_text().strip() == commit:
            say("\n[TTS] Python 版は導入済み")
        else:
            say("\n[TTS] Irodori-TTS-Server（Python 版）を取得して環境を作ります（PyTorch が大きいので時間がかかります）。")
            fresh = not (tts / ".git").exists()
            if fresh:
                # tts\voices（install_voices）や tts\models（speech.cpp の GGUF）が先にできているので、git clone は使えない
                # （空でないフォルダには clone できない）。その場で init して取得する
                tts.mkdir(parents=True, exist_ok=True)
                run(["git", "init", "--quiet"], cwd=tts, env=self.env)
                run(["git", "remote", "add", "origin", PINNED["tts_repo"]], cwd=tts, env=self.env)
            # まだ 1 つもコミットが無い（HEAD が未作成）= 前回、init のあとで取得か checkout まで進めなかった。新規と同じに扱う
            # （そうしないと、再実行のとき tts\voices とぶつかって checkout が止まり、tts\.git を手で消すまで進めない）
            unborn = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=tts, env=self.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0
            first = fresh or unborn
            # 初回は取得が必須（失敗したら止める）。2 回目以降は、コミットがすでに手元にあればオフラインでも進める
            run(["git", "fetch", "origin"], cwd=tts, env=self.env, check=first)
            # 初回は、リポジトリにも voices\ があって同名のファイルとぶつかる（-f で上書きする）。同梱の声はあとで置き直す
            run(["git", "checkout", "--quiet"] + (["-f"] if first else []) + [commit], cwd=tts, env=self.env)
            if first:
                self.install_voices()
            self.uv_run(["sync", "--frozen", "--extra", "cu128", "--python", PINNED["tts_python"]], cwd=tts)
            marker.write_text(commit)
        # 重みのダウンロードと動作確認（サーバーを一度起動して、読み込めたら止める）
        pre = self.root / "hf-home" / ".tts_prefetched"
        if not pre.exists():
            say("\n[TTS] モデルの重みを取得し（hf download）、GPU で読み込めるか確認します。")
            cache = self.root / "hf-home" / "hub"
            tok = getattr(self, "hf_token", "") or settings_store.hf_token(self.root)
            for repo, include in (("Aratako/Irodori-TTS-v4.1-Small-Quantized", ["int8-weight-only/*", "tokenizer/*"]),
                                  ("Aratako/Semantic-DACVAE-Japanese-32dim", None), ("sony/silentcipher", None)):
                hf_dl.hf_fetch(self.root, repo, include, cache, tok, log=say, uv=self.uv, base_env=self.env)
            port = ctl.pick_ports({"llm": 1, "tts": 18088, "stt": 1, "app": 1})["tts"]
            cmd, cwd, env = ctl.service_command({**self.cfg, "ports": {**self.cfg["ports"], "tts": port}}, "tts", self.root)
            env["HF_HUB_DISABLE_PROGRESS_BARS"] = "0"
            proc = subprocess.Popen(cmd, cwd=cwd, env=env)
            try:
                deadline = time.time() + 1800
                while time.time() < deadline:
                    if proc.poll() is not None:
                        die("TTS サーバーが起動中に終了しました。上のメッセージを確認してください（VRAM 不足・ドライバの可能性があります）。")
                    if ctl.http_ok(f"http://127.0.0.1:{port}/health", must_contain='"loaded":true') or \
                            ctl.http_ok(f"http://127.0.0.1:{port}/health", must_contain='"loaded": true'):
                        break
                    time.sleep(3)
                else:
                    die("TTS の読み込みが時間内に終わりませんでした。")
            finally:
                ctl.kill_tree(proc.pid)
            pre.write_text("ok")
            say("  TTS の読み込みを確認しました。")

    # ---- STT ----
    def install_stt(self):
        """STT_PLAN に従って、speech.cpp（既定）と faster-whisper（予備）を入れる。
        speech.cpp が動かなかったとき（speech devices が失敗）は、faster-whisper に切り替えて案内する"""
        mode = STT_PLAN["mode"]
        self.speechcpp_failed = False
        if mode in ("speechcpp", "both"):
            if self.install_speechcpp():
                self.install_asr_model(stt_engine.DEFAULT_MODEL)
            else:
                self.speechcpp_failed = True
                say("\n[STT] speech.cpp を動かせなかったので、従来の faster-whisper（CPU）を入れて使います。")
                STT_PLAN["mode"] = "faster-whisper"
                self.install_faster_whisper()
                return
        if mode in ("faster-whisper", "both"):
            self.install_faster_whisper()

    def install_speechcpp(self) -> bool:
        """speech.cpp のリリース zip（版を固定）を SHA256SUMS と固定値で検証してから、stt\\speechcpp\\ に展開する。
        公式の install.ps1 は PATH を書き換えるので使わない。戻り値: 動くか（speech devices が通るか）"""
        pin = stt_engine.SPEECHCPP
        dest = stt_engine.speech_dir(self.root)
        if speechcpp_done(self.root):
            say(f"\n[STT] speech.cpp {pin['version']} は導入済み")
        else:
            say(f"\n[STT] speech.cpp {pin['version']}（Vulkan ビルド、MIT）を入れます。")
            zdir = self.root / ".downloads" / "speechcpp"
            zdir.mkdir(parents=True, exist_ok=True)
            zpath = zdir / pin["asset"]
            if not zpath.exists() or sha256_file(zpath) != pin["sha256"]:
                zpath.unlink(missing_ok=True)
                download(pin["url"], zpath, "speech.cpp")
            # 検証: リリースの SHA256SUMS と、このスクリプトに固定した値の両方に合うこと
            try:
                with urllib.request.urlopen(pin["sums_url"], timeout=60) as r:
                    sums = r.read().decode("utf-8", "replace")
            except Exception as e:  # noqa: BLE001
                zpath.unlink(missing_ok=True)
                die(f"speech.cpp の SHA256SUMS を取得できません: {e}")
            listed = {line.split()[-1].lstrip("*"): line.split()[0].lower() for line in sums.splitlines() if len(line.split()) >= 2}
            actual = sha256_file(zpath)
            if listed.get(pin["asset"]) != actual or actual != pin["sha256"]:
                zpath.unlink(missing_ok=True)
                die(f"speech.cpp の zip の SHA-256 が一致しません。\n  取得したファイル: {actual}\n  SHA256SUMS      : {listed.get(pin['asset'])}\n  固定した値      : {pin['sha256']}\n"
                    "  ダウンロードが壊れたか、配布物が差し替えられた可能性があります。zip は削除しました。もう一度 setup.bat を実行してください。")
            say(f"  SHA-256 の検証: 一致（{actual[:16]}…）")
            tmp = dest.with_name(dest.name + ".new")
            shutil.rmtree(tmp, ignore_errors=True)
            with zipfile.ZipFile(zpath) as z:
                z.extractall(tmp)
            if not (tmp / "speech.exe").exists():
                die("speech.exe が展開されませんでした。")
            ver = subprocess.run([str(tmp / "speech.exe"), "--version"], capture_output=True, text=True, errors="replace", cwd=str(tmp),
                                 creationflags=0x08000000).stdout.strip()
            if pin["version"] not in ver:
                say(f"  [警告] speech.exe を起動できないか、バージョンが想定と違います: {ver!r}（Vulkan のローダーが無い可能性があります）")
            # 入れ替え: 先に旧版を .old へ退避する（起動中の speech.exe があると Windows は改名を拒むので、そのときは旧版を残したまま中止する）
            old = dest.with_name(dest.name + ".old")
            shutil.rmtree(old, ignore_errors=True)
            if dest.exists():
                try:
                    dest.replace(old)
                except OSError as e:
                    shutil.rmtree(tmp, ignore_errors=True)
                    die(f"stt\\speechcpp を入れ替えられません（{e}）。speech.cpp が起動中の可能性があります。\n"
                        "  stop.bat で止めてから、もう一度 setup.bat を実行してください（今の版はそのまま残っています）。")
            tmp.replace(dest)
            shutil.rmtree(old, ignore_errors=True)
            (dest / ".setup_ok").write_text(pin["sha256"])
            zpath.unlink(missing_ok=True)
            say(f"  展開しました: {dest}（{ver}）")
        # 動作確認: speech devices が通ること
        devs, why = stt_engine.devices(self.root, force=True)
        if devs is None:
            say("  [警告] " + why)
            return False
        say("  使えるデバイス（speech devices）: " + " / ".join(f"{d['name']}={d['description'].strip()}（{d['kind']}）" for d in devs))
        return True

    def install_asr_model(self, key: str):
        m = stt_engine.MODELS[key]
        if stt_engine.model_present(self.root, key):
            say(f"[STT] 認識モデル {m['file']} は導入済み")
            return
        say(f"[STT] 認識モデル {m['repo']} / {m['file']}（{m['size_bytes'] / GIB:.2f} GiB、{m['license']}）をダウンロードします（hf download）。")
        d = stt_engine.models_dir(self.root)
        self.run_download(m["repo"], [{"path": m["file"], "size": m["size_bytes"], "sha256": m["sha256"]}], d, "STT モデル", revision=m["revision"])
        got = sha256_file(d / m["file"])
        if got != m["sha256"]:
            (d / m["file"]).unlink(missing_ok=True)
            die(f"{m['file']} の SHA-256 が一致しません（{got}）。ファイルを削除しました。もう一度 setup.bat を実行してください。")
        say("  SHA-256 の検証: 一致")

    def install_faster_whisper(self):
        stt = self.root / "stt"
        req = stt / "requirements.txt"
        digest = hashlib.sha256(req.read_bytes()).hexdigest()
        marker = stt / ".venv" / ".setup_ok"
        if not (marker.exists() and marker.read_text().strip() == digest):
            say("\n[STT] faster-whisper の環境を作ります。")
            self.uv_run(["venv", stt / ".venv", "--python", PINNED["python"], "--allow-existing"])
            self.uv_run(["pip", "install", "--python", stt / ".venv" / "Scripts" / "python.exe", "-r", req])
            marker.write_text(digest)
        else:
            say("\n[STT] faster-whisper は導入済み")
        pre = self.root / "hf-home" / ".stt_prefetched"
        if not pre.exists():
            say(f"[STT] Whisper {PINNED['stt_model']} のモデルを取得します（hf download）。")
            hf_dl.hf_fetch(self.root, f"Systran/faster-whisper-{PINNED['stt_model']}", None, self.root / "hf-home" / "hub",
                           getattr(self, "hf_token", "") or settings_store.hf_token(self.root), log=say, uv=self.uv, base_env=self.env)
            code = ("from faster_whisper import WhisperModel; "
                    f"WhisperModel('{PINNED['stt_model']}', device='cpu', compute_type='int8'); print('ok')")
            run([stt / ".venv" / "Scripts" / "python.exe", "-c", code], env=self.env)
            pre.write_text("ok")

    def install_haas_ternary(self):
        """Haas-ja v1.0 Ternary（engine = haas-ternary）: PyTorch（CPU 版）の環境（stt\\haas\\.venv）と、固定した revision の
        重み・haas.py・packing.py・LICENSE（models\\stt\\haas-ja-ternary）。haas.py・packing.py は第三者のコードなので、SHA-256 を照合する"""
        pin = stt_engine.HAAS_TERNARY
        stt = self.root / "stt"
        venv = stt / "haas" / ".venv"
        py = venv / "Scripts" / "python.exe"
        req = stt / "haas_requirements.txt"
        digest = hashlib.sha256(req.read_bytes() + pin["torch"].encode()).hexdigest()
        marker = venv / ".setup_ok"
        if not (marker.exists() and marker.read_text().strip() == digest):
            say(f"\n[STT] Haas-ja Ternary の環境を作ります（PyTorch の CPU 版 {pin['torch']}。約 0.7GB）。")
            self.uv_run(["venv", venv, "--python", PINNED["python"], "--allow-existing"])
            self.uv_run(["pip", "install", "--python", py, "-r", req])
            # PyTorch の依存（sympy・networkx など）は haas_requirements.txt で固定しているので、torch だけを CPU 版の配布元から入れる
            self.uv_run(["pip", "install", "--python", py, "--no-deps", "--index-url", pin["torch_index"], pin["torch"]])
            marker.write_text(digest)
        else:
            say("\n[STT] Haas-ja Ternary の環境は導入済み")
        d = stt_engine.haas_dir(self.root)
        todo = [f for f in pin["files"] if not ((d / f["path"]).is_file() and sha256_file(d / f["path"]) == f["sha256"])]
        if todo:
            say(f"[STT] {pin['repo']}（revision {pin['revision'][:7]}、{pin['license']}。非公式の三値圧縮）から "
                f"{', '.join(f['path'] for f in todo)} をダウンロードします。")
            d.mkdir(parents=True, exist_ok=True)
            self.run_download(pin["repo"], todo, d, "Haas-ja Ternary", revision=pin["revision"])
            for f in todo:
                got = sha256_file(d / f["path"])
                if got != f["sha256"]:
                    (d / f["path"]).unlink(missing_ok=True)
                    die(f"{f['path']} の SHA-256 が一致しません（{got}）。ファイルを削除しました。もう一度 setup.bat を実行してください。")
            say("  SHA-256 の検証: 一致")
        else:
            say("[STT] Haas-ja Ternary のモデルは導入済み")
        # 動作確認: サーバーのモジュールを読み込む（SHA-256 の照合とモデルの読み込みまで。待ち受けはしない）
        run([py, "-c", "import haas_server; print('ok')"], cwd=stt, env={**self.env, "HAAS_DIR": str(d), "STT_CPU_THREADS": "4"})

    # ---- AIAvatarKit ----
    def install_app(self):
        app = self.root / "app"
        req = app / "requirements.txt"
        digest = hashlib.sha256(req.read_bytes()).hexdigest()
        marker = app / ".venv" / ".setup_ok"
        py = app / ".venv" / "Scripts" / "python.exe"
        if not (marker.exists() and marker.read_text().strip() == digest):
            say("\n[AIAvatarKit] 環境を作ります。")
            self.uv_run(["venv", app / ".venv", "--python", PINNED["python"], "--allow-existing"])
            self.uv_run(["pip", "install", "--python", py, "-r", req])
            marker.write_text(digest)
        else:
            say("\n[AIAvatarKit] 導入済み")
        # silero-vad は初回に GitHub から torch.hub で取得し、信頼確認で止まる。先に確認済みの状態で保存しておく
        hub = self.root / "torch-home" / "hub" / "snakers4_silero-vad_master"
        if not hub.exists():
            say("[AIAvatarKit] 音声区間検出（silero-vad）のモデルを取得します。")
            # skip_validation=True: 既定だと api.github.com に問い合わせる（認証なしは 1 時間 60 回まで。同じ回線の
            # 他の利用で使い切っていると KeyError で失敗する）。取得は github.com のアーカイブからなので、問い合わせは要らない
            code = ("import torch; torch.hub.load('snakers4/silero-vad', 'silero_vad', onnx=True, "
                    "force_onnx_cpu=True, trust_repo=True, skip_validation=True); print('ok')")
            run([py, "-c", code], env=self.env)
        # ブラウザ UI
        html = app / "html"
        overlay_mark = html / ".portable_overlay"
        tarball = self.root / ".downloads" / "aiavatarkit-ui.tar.gz"
        if not overlay_mark.exists():
            say("[AIAvatarKit] ブラウザ UI を取得します。")
            download(PINNED["aiavatar_ui_tarball"], tarball, "AIAvatarKit UI")
            tmp = self.root / ".downloads" / "ui-extract"
            shutil.rmtree(tmp, ignore_errors=True)
            prefix = PINNED["aiavatar_ui_prefix"]
            with tarfile.open(tarball) as t:
                members = [m for m in t.getmembers() if m.name == prefix or m.name.startswith(prefix + "/")]
                if not members:
                    die("UI のアーカイブに html/ が見つかりません。")
                t.extractall(tmp, members=members)
            shutil.rmtree(html, ignore_errors=True)
            shutil.copytree(tmp / prefix, html)
            shutil.rmtree(tmp, ignore_errors=True)
            # tarball は、サンプル画像の取り出しにも使うので、あとで消す
            # 同梱のプレースホルダ画像で、サンプルのキャラクター画像を差し替える
            ov = self.root / "html-overrides"
            if ov.exists():
                shutil.copytree(ov, html, dirs_exist_ok=True)
            # 立ち絵: 画像は設定画面で選んだキャラクターのものを /character-image/ から配信する
            index = html / "index.html"
            text = index.read_text(encoding="utf-8")
            text = re.sub(r"images/(neutral|joy|angry|sorrow|fun|surprised|eyes_closed)\.png", r"../character-image/\1", text)
            if "image-panel.js" not in text:
                text = text.replace("</body>", '    <script src="image-panel.js"></script>\n</body>', 1)
            index.write_text(text, encoding="utf-8")
            overlay_mark.write_text("ok")
        if html.exists() and not (html / JA_UI_MARK).exists():
            n = len(localize_ui(html))
            say(f"[AIAvatarKit] 会話画面の表示を日本語にしました（{n} か所）。")
        try:
            self.install_sample_images(tarball)
        finally:
            tarball.unlink(missing_ok=True)

    def install_sample_images(self, ui_tarball: Path):
        """サンプルキャラ（ミオ）の画像を、AIAvatarKit の公式サンプル（同じタグの examples/websocket/html/images/）から取り出して置く。
        失敗しても導入は止めない（シルエットのまま進み、警告を出す）。すでにある画像は上書きしない"""
        char = self.root / "characters" / SAMPLE_CHARACTER
        if not char.exists() or (char / SAMPLE_MARK).exists():
            return
        say("[サンプルキャラ] 画像を AIAvatarKit の公式サンプルから取得します。")
        url = os.environ.get("KOEMADO_SAMPLE_TARBALL_URL") or PINNED["aiavatar_sample_tarball"]
        own = None
        try:
            if ui_tarball.exists() and url == PINNED["aiavatar_ui_tarball"]:
                src = ui_tarball
            else:
                own = self.root / ".downloads" / "aiavatarkit-sample.tar.gz"
                download(url, own, "サンプル画像")
                src = own
            prefix = PINNED["aiavatar_sample_prefix"]
            want = {f"{n}.png": (n, "face") for n in SAMPLE_EXPRESSIONS}
            want.update({f"{n}.png": (m, "mouth") for n, m in SAMPLE_MOUTHS.items()})
            got = {}
            with tarfile.open(src) as t:
                for m in t.getmembers():
                    if not m.isfile() or not m.name.startswith(prefix + "/"):
                        continue
                    name = m.name[len(prefix) + 1:]
                    if name in want and m.size <= SAMPLE_MAX_BYTES:
                        data = t.extractfile(m).read()
                        if data.startswith(b"\x89PNG\r\n\x1a\n"):
                            got[name] = data
            missing = sorted(set(want) - set(got))
            if missing:
                raise RuntimeError("アーカイブに画像が足りません: " + ", ".join(missing))
            (char / "mouth").mkdir(exist_ok=True)

            def put(dst: Path, data: bytes):
                if not dst.exists():
                    dst.write_bytes(data)
            for fn, (n, kind) in want.items():
                if kind == "face":
                    put(char / f"image_{n}.png", got[fn])
                    if n == "neutral":
                        put(char / "image.png", got[fn])
                else:
                    put(char / "mouth" / f"{n}.png", got[fn])
            (char / SAMPLE_MARK).write_text("ok")
            say(f"  サンプルキャラの画像 {len(want)} 枚を置きました。")
        except Exception as e:
            say(f"\n[警告] サンプルキャラの画像を取得できませんでした（{type(e).__name__}: {e}）。")
            say("  シルエットのまま進みます。あとから setup.bat を再実行すると、もう一度取得します。")
        finally:
            if own:
                own.unlink(missing_ok=True)
                own.with_suffix(own.suffix + ".part").unlink(missing_ok=True)

    # ---- Strata（別ソフトウェア。インストール先の strata\\ に取得し、Strata 自身のインストーラーを起動する） ----
    def clone_strata(self):
        st = profiles.STRATA
        d = self.root / "strata"
        if not (d / ".git").exists():
            say("\n[Strata] Strata を取得します（別ソフトウェア。ライセンスは Strata 側）。")
            run(["git", "clone", st["repo"], d], env=self.env)
        run(["git", "fetch", "origin"], cwd=d, env=self.env, check=False)
        run(["git", "checkout", "--quiet", st["commit"]], cwd=d, env=self.env)

    def launch_strata_installer(self, port: int):
        """Strata の START-HERE.bat を別ウィンドウで起動する。モデルの選択とダウンロードは Strata 側の画面で行う"""
        d = self.root / "strata"
        if ctl.strata_info(self.root) and ctl.strata_info(self.root).get("bat"):
            say("\n[Strata] 導入済み（起動は start.bat が行います）")
            return
        data = self.root / "strata-data"
        vision = getattr(self, "vision", "no") or "no"
        cmd = ["cmd", "/c", str(d / "START-HERE.bat")] + strata_installer_args(self.root, port, vision)
        say("\n[Strata] Strata のインストーラーを別ウィンドウで起動します。")
        say("  ・モデルの選択（RAM に合わせた推奨が出ます。迷ったら Enter）とダウンロード（選ぶモデルで約 70〜90GB）は、そのウィンドウで行います。")
        say("  ・ダウンロードが終わるとモデルが起動します（PC が 1〜3 分重くなります）。そのあとは start.bat から使えます。")
        say(f"  ・ポートは {port}、モデルの保存先は {data} です。画像認識: {vision}")
        say("  ・Strata のモデルがダウンロードできる RAM に合っているかは、Strata の画面の推奨に従ってください。")
        env = dict(self.env)
        subprocess.Popen(cmd, cwd=str(d), env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)

    # ---- 設定の書き出し ----
    def write_config(self, settings: dict):
        ctl.save_config(self.cfg, self.root)
        ctl.write_env(self.cfg, self.root)
        settings_store.save_settings(settings, self.root)

    def cleanup(self):
        """ダウンロードのキャッシュを消して容量を戻す（再実行時に必要になれば取り直す）"""
        for d in [self.root / ".downloads", self.root / ".uv" / "cache"]:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- main ----

def build_config(name: str, hw: dict, ports: dict, args) -> dict:
    """config.json: 導入時に決まる低レベルの値。声・LLM・キャラクターは config/settings.json に分ける"""
    return {
        "profile": name,
        "gpu": {"index": hw["gpu"]["index"], "name": hw["gpu"]["name"], "vram_mib": hw["gpu"]["vram_mib"],
                "simulated": bool(hw["simulated"])},
        # モデルブラウザの上限の計算用（--simulate で ram を指定したときは、その値を使う）
        "ram_total_gib": round(hw["ram_total_gib"], 1),
        "ram_simulated": "ram" in hw["simulated"],
        "ports": ports,
        "tts": {"hf_checkpoint": PINNED["tts_hf_checkpoint"]},
        "stt": {"model": PINNED["stt_model"], "cpu_threads": max(2, min(8, hw["cores"]))},   # model は faster-whisper（予備）用。speech.cpp のモデルは設定画面（config/settings.json の stt）
        "start_timeout_sec": {"llm": 900, "tts": 900, "stt": 600, "app": 180},
        "external_wait_sec": 120,
        "pinned": {**{k: PINNED[k] for k in ("llama_tag", "tts_commit", "tts_hf_checkpoint")}, "speechcpp": stt_engine.SPEECHCPP["version"]},
    }


def initial_settings(args, name: str, choice: dict | None = None) -> dict:
    """config/settings.json の初期値。すでにあれば、指定された項目だけ更新する"""
    s = settings_store.load_settings(Path(args.install_dir).resolve())
    if settings_store.settings_path(Path(args.install_dir).resolve()).exists() and not args.llm_explicit:
        return s   # 再実行では、設定画面で変えた内容を上書きしない
    s["weather_location"] = args.weather_location
    if args.llm == "strata":
        s["llm"]["mode"] = "external"
        ext = s["llm"]["external"]
        pr = settings_store.EXTERNAL_PRESETS["strata"]
        ext.update({"preset": "strata", "base_url": args.llm_url.rstrip("/"), "model": "", "reasoning": pr["reasoning"],
                    "serialize": True, "tools": True, "managed": "strata"})
        s["llm"]["temperature"] = 0.8
        s["llm"]["esp"] = {"enabled": False}
        s["llm"]["vision"] = {"enabled": (args.vision in ("gpu", "cpu")), "store_images": False}
    elif args.llm == "external":
        s["llm"]["mode"] = "external"
        ext = s["llm"]["external"]
        ext["base_url"] = args.llm_url.rstrip("/")
        ext["model"] = args.llm_model or ext.get("model", "")
        if args.llm_api_key:
            ext["api_key"] = args.llm_api_key
        ext["managed"] = ""
        preset = next((k for k, v in settings_store.EXTERNAL_PRESETS.items() if v["base_url"].rstrip("/") == ext["base_url"]), "")
        ext["preset"] = preset
        if preset:
            for k in ("reasoning", "serialize", "tools"):
                ext[k] = settings_store.EXTERNAL_PRESETS[preset][k]
    else:
        s["llm"]["mode"] = "bundled"
        if choice:
            s["llm"]["profile"] = "custom"
            s["llm"]["custom"] = model_picker.custom_settings(choice)
        else:
            s["llm"]["profile"] = name
    return s


def ask_text(prompt: str, default: str = "") -> str:
    try:
        ans = input(prompt).strip()
    except EOFError:
        return default
    return ans or default


def ask_vision(args) -> str:
    """Strata の画像認識。--yes / --dry-run では聞かず「使わない」"""
    if args.yes or args.dry_run:
        return "no"
    say("\n画像認識（カメラや写真について話せるようにする）を有効にしますか？")
    say("  [1] 使わない（既定）")
    say("  [2] GPU（推奨）: 1 枚 0.1〜0.5 秒。VRAM を約 1.4GB 使う（TTS 用の余白に上乗せします）")
    say("  [3] CPU: 1 枚 10〜30 秒。VRAM を使わない")
    say("  ※ Strata のインストーラー側でも、同じ内容を聞かれることがあります（その場合はこの選択に合わせてください）。")
    ans = ask_text("番号を入力 [1]: ", "1")
    return {"2": "gpu", "3": "cpu"}.get(ans, "no")


def ask_display(args, install: Path) -> str:
    """表示方法（デスクトップのキャラ / ブラウザ / 両方）。--display、または最後に質問する。既定はデスクトップのキャラ。
    デスクトップのキャラを使えない PC（Qt WebEngine が入っていない・古い Windows）では、ブラウザ版にして理由を案内する"""
    import display_env
    ok, why = display_env.mascot_available(install)
    mode = args.display
    if mode is None or mode == "ask":
        if args.yes or args.dry_run:
            mode = "mascot"
        else:
            say("\n画面の出し方を選んでください。")
            say("  [1] デスクトップのキャラ（既定）: 枠のない透明なウィンドウにキャラクターが浮かびます（イルカのカイル君のように）。ブラウザは開きません")
            say("  [2] ブラウザ（従来どおり）: ブラウザのタブで話します")
            say("  [3] 両方")
            say("  ※ あとから、設定画面の「表示」タブ、または configure.bat で変えられます。")
            mode = {"2": "browser", "3": "both"}.get(ask_text("番号を入力 [1]: ", "1"), "mascot")
    if mode != "browser" and not ok:
        say(f"  ※ この PC ではデスクトップのキャラを使えないため、起動時はブラウザ版になります: {why}")
    if not args.dry_run:
        settings_store.update_settings({"display": {"mode": mode}}, install)
    say(f"  表示方法: {display_env.MODES[mode]}")
    return mode


def ask_llm_kind(args, offer_strata: bool, hw: dict, install: Path, profile: str | None = None) -> str:
    """LLM の方式を決める。戻り値: bundled / external / strata

    --yes や --dry-run では質問せず、同梱の LLM で続ける（Strata の最大約 90GB を勝手に入れない）。
    """
    if args.llm:
        return args.llm
    if offer_strata:
        strata_box(hw, install, profile)
        if args.yes or args.dry_run:
            say("  （--yes / --dry-run では質問しません。同梱の LLM で続けます。Strata を使うには --llm strata を付けて実行してください）")
            return "bundled"
        ans = ask_text("番号を入力 [1]: ", "1")
        if ans == "2":
            args.llm_url = ask_text(f"Strata の base_url（/v1 まで） [http://127.0.0.1:{profiles.STRATA['default_port']}/v1]: ",
                                    f"http://127.0.0.1:{profiles.STRATA['default_port']}/v1")
            args.llm_model = ""
            return "external"
        return "strata" if ans == "1" else "bundled"
    if args.yes or args.dry_run:
        return "bundled"
    say("LLM（返答を考えるモデル）をどうしますか？")
    say("  1) 同梱の LLM を使う（llama.cpp とモデルを自動で入れる。おすすめ）")
    say("  2) 自分で用意した推論サーバーを使う（LM Studio / Ollama / vLLM / 別 PC / クラウド API など）")
    ans = ask_text("番号を入力 [1]: ", "1")
    if ans != "2":
        return "bundled"
    say("\nプリセット: " + " / ".join(f"{k}={v['label']}" for k, v in settings_store.EXTERNAL_PRESETS.items()))
    preset = ask_text("プリセット名（空なら URL を直接入力）: ")
    default_url = settings_store.EXTERNAL_PRESETS.get(preset, {}).get("base_url", "")
    url = ask_text(f"base_url（/v1 まで） [{default_url}]: ", default_url)
    if not url:
        die("URL が必要です。")
    args.llm_url = url
    args.llm_model = ask_text("モデル名（空なら後で設定画面で選ぶ）: ")
    if settings_store.is_cloud_url(url):
        say("※ 会話の内容が外部のサービスに送られます。")
        args.llm_api_key = ask_text("API キー（任意）: ")
    return "external"


def dev_browse_without_token() -> bool:
    """テスト専用: KOEMADO_DEV_BROWSE_NO_TOKEN=1 のときだけ、トークン無しでも一覧を使える（公開 API のみ）"""
    return os.environ.get("KOEMADO_DEV_BROWSE_NO_TOKEN") == "1"


def ask_model_choice(args, hw: dict, install: Path, name: str) -> dict | None:
    """LLM モデルの選び方（プロファイルを決めたあと）。戻り値: 選んだモデル（None = プロファイルの既定）。
    --model <repo>:<file> なら質問せずに解決する。--yes は既定。--dry-run は、端末（または --ask-model）のときだけ聞く"""
    rng = profiles.model_range(name, hw["gpu"]["vram_mib"], hw["ram_total_gib"], hw["disk_free_gib"])
    mode = PROFILES[name]["llm_mode"]
    if args.model:
        tok = settings_store.hf_token(install)
        if args.hf_token_env:
            tok = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
            if not hf_hub.valid_token(tok):
                die("--hf-token-env が指定されていますが、環境変数 HF_TOKEN が無い、または形式が違います。")
            args.hf_token = tok
        try:
            return model_picker.resolve_spec(args.model, tok, rng, mode)
        except ValueError as e:
            die(str(e))
    if args.yes or (args.dry_run and not (sys.stdin.isatty() or args.ask_model)):
        return None
    m = PROFILES[name]["model"]
    while True:
        say(f"\nLLM のモデルを選びます（プロファイル {name} で選べるサイズ: {rng['min_gib']:.0f}〜{rng['max_gib']:.0f} GiB）。")
        say(f"  [1] おすすめ（プロファイルの既定）: {m['repo']} / {m['file']}（{m['size_bytes'] / GIB:.1f} GiB）  ← 既定")
        say("  [2] Hugging Face の一覧から選ぶ（トークンが必要。Read 権限で足ります）")
        say("  [3] リポジトリとファイル名を手入力する（トークンは任意）")
        ans = ask_text("番号を入力 [1]: ", "1")
        if ans == "1":
            return None
        if ans == "2":
            tok, save = model_picker.ask_token(say, env_ok=args.hf_token_env, allow_save=not args.dry_run)
            if not tok and not dev_browse_without_token():
                say("  トークンが無いので、一覧からは選べません。")
                continue
            choice = model_picker.pick_interactive(tok, rng, mode, say, allow_no_token=dev_browse_without_token())
            if choice:
                args.hf_token = tok
                args.hf_save = bool(save and tok and not args.dry_run)
                return choice
        elif ans == "3":
            tok = settings_store.hf_token(install)
            choice = model_picker.manual_interactive(tok, rng, mode, say)
            if choice:
                return choice
        else:
            return None


def offer_shortcuts(install: Path, args):
    """デスクトップとスタートメニューに、ウィンドウを出さずに起動する「koemado」のショートカットを作るか聞く"""
    mode = args.shortcuts or ("no" if args.yes else "ask")
    if mode == "ask":
        try:
            ans = input("\nデスクトップとスタートメニューに「koemado」のショートカットを作りますか？（ウィンドウを出さずに起動します）[y/N]: ").strip().lower()
        except EOFError:
            ans = ""
        mode = "yes" if ans in ("y", "yes") else "no"
    if mode != "yes":
        say("  ショートカットは作りません（あとから `app\\.venv\\Scripts\\python.exe ctl.py shortcuts` で作れます）。")
        return
    made = ctl.create_shortcuts(install)
    if made:
        for m in made:
            say(f"  ショートカットを作りました: {m}")
    else:
        say("  ショートカットを作れませんでした。start.bat から起動してください。")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="koemado セットアップ")
    ap.add_argument("--profile", choices=PROFILE_ORDER, help="プロファイルを指定（既定: PC のスペックから自動）")
    ap.add_argument("--yes", "-y", action="store_true", help="確認せずに進める")
    ap.add_argument("--dry-run", action="store_true", help="検出と計画の表示だけ行い、何も入れない")
    ap.add_argument("--install-dir", default=str(SRC_DIR), help="インストール先（既定: このフォルダ）")
    ap.add_argument("--simulate", help='模擬入力（テスト用）例: "vram=8,ram=32,disk=60,cores=8,driver=555"')
    ap.add_argument("--weather-location", default="東京", help="天気ツールの既定の地名（既定: 東京）")
    ap.add_argument("--llm", choices=["bundled", "external", "strata"], help="bundled=同梱の llama-server（既定） / external=自分で用意した OpenAI 互換サーバー / strata=Strata を導入して使う（VRAM 12GB・RAM 48GB 以上の PC 向け。最大約 90GB）")
    ap.add_argument("--vision", choices=["gpu", "cpu", "no"], help="--llm strata のときの画像認識: gpu（推奨。1 枚 0.1〜0.5 秒、VRAM 約 1.4GB）/ cpu（1 枚 10〜30 秒、VRAM を使わない）/ no（使わない。既定）")
    ap.add_argument("--llm-url", default="", help="external のときの base_url（/v1 まで）")
    ap.add_argument("--llm-model", default="", help="external のときのモデル名")
    ap.add_argument("--shortcuts", choices=["yes", "no", "ask"], default=None,
                    help="デスクトップとスタートメニューに koemado のショートカットを作る（既定: 聞く。--yes のときは作らない）")
    ap.add_argument("--model", default="", metavar="REPO:FILE", help="同梱の LLM のモデルを指定する（例: unsloth/Qwen3-8B-GGUF:Qwen3-8B-Q4_K_M.gguf）。プロファイルの範囲を超えるものは選べない")
    ap.add_argument("--hf-token-env", action="store_true", help="環境変数 HF_TOKEN の Hugging Face トークンを使う（トークンをコマンドラインに書かないための指定。保存はしない）")
    ap.add_argument("--ask-model", action="store_true", help="--dry-run でも、モデルの選び方を質問する（テスト用）")
    ap.add_argument("--llm-api-key", default="", help="external のときの API キー（任意。config/settings.json に保存される）")
    ap.add_argument("--stt", choices=["auto", "speechcpp", "faster-whisper", "both"], default="auto",
                    help="音声認識: auto=speech.cpp（Vulkan が使えない PC では faster-whisper）/ speechcpp / faster-whisper（従来。CPU）/ both=両方（設定画面で切り替えられる）")
    ap.add_argument("--stt-haas-ternary", action="store_true",
                    help="音声認識の選択肢として Haas-ja v1.0 Ternary（非公式の三値圧縮。重み 166MB、PyTorch の CPU 版で動く。約 0.9GB）も入れる。"
                         "設定画面の「音声認識」でエンジンを切り替えて使う（自動では選ばれない）")
    ap.add_argument("--tts", choices=["auto", "speechcpp", "python", "both"], default="auto",
                    help="音声合成: auto=python（既定。Python 版 Irodori-TTS-Server、PyTorch、約 5GB）/ speechcpp（speech.cpp の Irodori-TTS。Vulkan。速く VRAM が少ない）/ both=両方（設定画面で切り替えられる）")
    ap.add_argument("--display", choices=["mascot", "browser", "both", "ask"], default=None,
                    help="表示方法: mascot=デスクトップのキャラ（既定）/ browser=ブラウザのタブ / both=両方 / ask=最後に聞く（--yes のときは mascot）")
    args = ap.parse_args()

    install = Path(args.install_dir).resolve()
    args.install_dir = str(install)
    sim = parse_simulate(args.simulate)
    say("koemado セットアップ\n")
    hw = detect_hardware(install, sim)
    print_hardware(hw)
    args.llm_explicit = bool(args.llm) or bool(args.model)
    args.hf_token, args.hf_save = "", False
    STT_PLAN["mode"], stt_note = decide_stt(args.stt, hw)
    STT_PLAN["haas"] = bool(args.stt_haas_ternary)
    if stt_note:
        say(f"\n※ 音声認識: {stt_note}")
    TTS_PLAN["mode"], tts_note = decide_tts(args.tts, hw)
    if tts_note:
        say(f"\n※ 音声合成: {tts_note}")
    choice = None
    # 先にプロファイルを決める（Strata の案内は、選ばれたプロファイルが high のときだけ）
    name, notes, llm = None, [], None
    if args.llm in (None, "bundled"):
        check_requirements(hw)
        name, notes = choose_profile(hw, install, args.profile)
    offer = args.llm is None and strata_eligible(hw, name, install)
    kind = ask_llm_kind(args, offer, hw, install, name)
    args.llm_explicit = args.llm_explicit or kind in ("external", "strata")
    args.llm = kind
    external = kind in ("external", "strata")
    if kind == "external" and not args.llm_url:
        die("--llm external には --llm-url（例: http://127.0.0.1:8081/v1）が必要です。")
    if external:
        check_requirements(hw, external=True)

    if kind == "strata":
        if not strata_eligible(hw, None, install) and not args.yes:
            say("※ この PC は Strata の要件（VRAM 12GB・RAM 48GB・ディスク約 100GB）を満たしていません。続けると動かない可能性があります。")
        name, notes = "strata", []
        if args.vision is None:
            args.vision = ask_vision(args)
        reserve = ctl.STRATA_RESERVE_MIB + (ctl.STRATA_VISION_GPU_MIB if args.vision == "gpu" else 0)
        notes.append(f"Strata が専門家のキャッシュで VRAM を埋めないよう、TTS 用に {reserve} MiB の余白を設定します"
                     + ("（TTS 3500 + 画像エンコーダ（GPU）1400）" if args.vision == "gpu" else "（TTS 用）"))
        notes.append("画像認識: " + {"gpu": "GPU（1 枚 0.1〜0.5 秒、VRAM を約 1.4GB 使う）", "cpu": "CPU（1 枚 10〜30 秒、VRAM を使わない）", "no": "使わない"}[args.vision])
        plan = plan_strata(install, args.vision)
        if hw["disk_free_gib"] < plan["need_gb"]:
            die(f"空き容量が足りません。Strata を含めて約 {plan['need_gb']:.0f} GiB 必要ですが、{hw['drive']} の空きは {hw['disk_free_gib']:.1f} GiB です。")
    elif kind == "external":
        name, notes = "external", []
        plan = plan_external(install)
        if hw["disk_free_gib"] < plan["need_gb"]:
            die(f"空き容量が足りません。約 {plan['need_gb']:.0f} GiB 必要ですが、{hw['drive']} の空きは {hw['disk_free_gib']:.1f} GiB です。")
    else:
        choice = ask_model_choice(args, hw, install, name)
        args.llm_explicit = args.llm_explicit or bool(choice)
        plan = plan_for(install, name, choice)
        if choice:
            llm = profiles.custom_llm_settings(hw["gpu"]["vram_mib"], choice["size_bytes"], choice["kind"], choice["moe_layers"] or None, PROFILES[name]["llm_mode"])
            if hw["disk_free_gib"] < plan["need_gb"]:
                die(f"空き容量が足りません。選んだモデルを含めて約 {plan['need_gb']:.0f} GiB 必要ですが、{hw['drive']} の空きは {hw['disk_free_gib']:.1f} GiB です。")
        else:
            llm = llm_settings(name, hw)

    # ポート: 前回の設定があれば引き継ぎ、使用中なら空きに付け替える
    old_cfg = None
    if (install / STATE_FILE).exists():
        try:
            old_cfg = ctl.load_config(install)
        except Exception:
            old_cfg = None
    preferred = dict(old_cfg["ports"]) if old_cfg else dict(ctl.DEFAULT_PORTS)
    ours = {preferred[n] for n in ctl.SERVICES if old_cfg and ctl.check_health(old_cfg, n)}
    ports = ctl.pick_ports(preferred, taken_by_us=ours)
    if ports != ctl.DEFAULT_PORTS and not old_cfg:
        notes.append("既定のポートが使用中だったため、空きポートに変更しました: " + ", ".join(f"{k}={v}" for k, v in ports.items()))

    if kind == "strata":
        args.llm_url = f"http://127.0.0.1:{ports['llm']}/v1"
    show_plan(hw, name, notes, plan, llm, install, ports, args, choice)
    if kind == "strata":
        say("  Strata のインストーラーに渡す引数: START-HERE.bat " + " ".join(strata_installer_args(install, ports["llm"], args.vision or "no")))
    if args.dry_run:
        say(f"\n[dry-run] 選ばれた構成: {name}  （何も変更していません）")
        return 0
    if not args.yes:
        # 明示的な同意（y / yes）以外はすべて中止。空の Enter も中止
        try:
            ans = input("\nこの内容でインストールしますか？ [y/N]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            ans = ""
        if ans not in ("y", "yes"):
            say("中止しました（何も変更していません）。")
            return 1

    install.mkdir(parents=True, exist_ok=True)
    cfg = build_config(name, hw, ports, args)
    inst = Installer(install, cfg, hw)
    started = time.time()
    inst.prepare_env()
    inst.deploy_files()
    inst.hf_token = args.hf_token
    inst.install_hf_cli()
    if not external:
        inst.install_llama()
        inst.install_model(name, choice)
    if kind == "strata":
        inst.clone_strata()
    inst.install_stt()
    if STT_PLAN.get("haas"):
        inst.install_haas_ternary()
    inst.install_app()
    inst.install_tts()
    inst.write_config(initial_settings(args, name, choice))
    if args.hf_save and args.hf_token:
        settings_store.update_settings({"hf": {"token": args.hf_token}}, install)    # 設定画面と共通（config/settings.json）
    inst.cleanup()
    if kind == "strata":
        inst.vision = args.vision or "no"
        inst.launch_strata_installer(ports["llm"])
    say(f"\n=== 導入が完了しました（{(time.time() - started) / 60:.1f} 分）===")
    if kind == "strata":
        say("  ※ Strata のインストーラー（別ウィンドウ）が終わってから start.bat を実行してください。")
    display = ask_display(args, install)
    say("\n  次からは start.bat（またはデスクトップのショートカット）で起動します。黒い画面は出ません。")
    if display != "browser":
        say("  デスクトップのキャラは、右クリックのメニューで操作できます（隠す・終了・大きさ・設定など）。キャラのウィンドウが隠れたときは、タスクトレイのアイコンから表示できます。")
    say("  起動中の様子やログは、ブラウザの管理画面（状態・ログ）で見られます（トレイの「ログ・状態」、キャラの右クリックメニューからも開けます）。")
    say("  止めるときは、タスクトレイのアイコン、キャラの右クリックメニューの「終了」、管理画面の「終了」、または stop.bat です。")
    say(f"  起動: {install / 'start.bat'} をダブルクリック")
    say(f"  停止: {install / 'stop.bat'}")
    say(f"  うまく動かないとき: {install / 'debug-start.bat'}（従来どおり、各サービスをコンソールで起動します）")
    offer_shortcuts(install, args)
    say(f"  設定（声・LLM・キャラクター）: 起動後に http://127.0.0.1:{ports['app']}/settings、または {install / 'configure.bat'}")
    say("  あとから、設定画面（LLM タブ）でもモデルを変えられます（Hugging Face のトークンを登録すると、一覧から選べます）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
