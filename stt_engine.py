"""音声認識（STT）のエンジンとモデルの表、使えるかの判定、speech.cpp の起動コマンド（標準ライブラリのみ。
setup.py / ctl.py / supervisor.py / 設定画面 / app/run.py が共有する）。

エンジン:
  speechcpp       speech.cpp（MIT）の `speech serve`。Vulkan の GPU か CPU で動く。Python も CUDA も不要。既定
  faster-whisper  従来の faster-whisper small（CPU）。Vulkan が使えない PC のための予備
  haas-ternary    Haas-ja v1.0 を三値に圧縮した非公式のモデル（StudioYebisu-ship-it/Haas-ja-v1.0-Ternary、Apache-2.0）を、
                  PyTorch（CPU）の小さなサーバー（stt/haas_server.py）で動かす。重みは 166MB と小さいが、speech.cpp では動かない独自の形式で、
                  よく使う言葉（keywords）も使えない。setup.bat --stt-haas-ternary で入れたときだけ選べる。自動では選ばない

設定（config/settings.json の "stt"）の engine は "auto" が既定: speech.cpp が使えれば speech.cpp、
使えない（vulkan-1.dll が無い・speech.exe やモデルが未導入）ときは faster-whisper（導入済みなら）。
モデルや版の差し替えはこの表を直す。
"""
import ctypes
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
GIB = 1024 ** 3

# テスト用: 1 にすると「vulkan-1.dll が見つからない PC」として振る舞う（faster-whisper への切り替えを試すため）
ENV_NO_VULKAN = "KOEMADO_SIMULATE_NO_VULKAN"

# ---- speech.cpp（動作確認した版。公式の install.ps1 は PATH を変えるので使わない）----
SPEECHCPP = {
    "version": "0.19.0",
    "asset": "speech-0.19.0-windows-x64-vulkan.zip",
    "url": "https://github.com/nyosegawa/speech.cpp/releases/download/v0.19.0/speech-0.19.0-windows-x64-vulkan.zip",
    "sums_url": "https://github.com/nyosegawa/speech.cpp/releases/download/v0.19.0/SHA256SUMS",
    # リリースの SHA256SUMS と同じ値（コードにも固定する。SHA256SUMS の改ざんにも気づけるように、両方を照合する）
    "sha256": "b9f5b6f25525c8cf1573e786a306d90568cae4e5e4518726a5474e55705f358b",
    "size_bytes": 21048629,
    "disk_bytes": 59 * 1024 * 1024,        # 展開後（speech.dll・speech.exe・speech.h・speech.lib と、ggml-*.dll の 12 個。16 ファイル、61,451,610 バイト）の実測
    "license": "MIT",
    "home": "https://github.com/nyosegawa/speech.cpp",
}

# ---- 認識モデル（speech.cpp の v0.19.0 のカタログと同じ。Q8_0。revision / sha256 は speech models --json の値）----
# id: speech serve の /v1/models が返す id（カタログの名前とは違い、GGUF が持つモデル名 general.name）。
# cer: 既定は Common Voice 8.0 日本語の test（4,483 発話）の CER（speech.cpp の docs による。Q8_0）。haas-ja は、Common Voice 26.0 で学習していて
#   CV8 の数字が公表されていないので、FLEURS 日本語 test（650 発話）の値を、データセット名つきで入れている（CV8 の値と並べて比べないこと）。
# hint: 「よく使う言葉」を渡せるか。hint_kind: prompt（qwen3-asr。prompt として渡す）/ keywords（haas。keywords[] として渡す）
MODELS = {
    "parakeet-ja": {
        "id": "parakeet-tdt_ctc-0.6b-ja",
        "label": "parakeet-ja（速い・かな書きになりやすい）",
        "short": "parakeet-tdt_ctc-0.6b-ja",
        "repo": "sakasegawa/parakeet-tdt_ctc-0.6b-ja-GGUF", "revision": "a9bbd064d7bfb57804f5a919bb0446292e600e0d",
        "file": "parakeet-tdt_ctc-0.6B-ja-Q8_0.gguf", "size_bytes": 661012416,
        "sha256": "6ff90c5240f0778dfb44816916eb3c8e634645e120170d6ae43c0f50a11d79d0",
        "hint": False, "hint_kind": None, "cer": "7.9%", "cer_set": "Common Voice 8.0",
        "license": "CC-BY-4.0", "upstream": "nvidia/parakeet-tdt_ctc-0.6b-ja", "credit": "NVIDIA",
    },
    "haas-ja": {
        "id": "Haas-ja-v1.0",
        "label": "haas-ja（高精度・日本語専用・固有名詞のキーワード可・既定）",
        "short": "Haas-ja v1.0",
        "repo": "sakasegawa/Haas-ja-v1.0-GGUF", "revision": "8cd7a68b89e6e602a8dbad980d0e048cdd998169",
        "file": "Haas-616M-ja-v1.0-Q8_0.gguf", "size_bytes": 656381472,
        "sha256": "cd5f60b2f1c411404b83fca4a65e3ce30a26d9e951b6a346529e65f22758afeb",
        "hint": True, "hint_kind": "keywords", "cer": "4.39%", "cer_set": "FLEURS ja",
        "license": "Apache-2.0", "upstream": "third-intelligence/Haas-ja-v1.0", "credit": "Third Intelligence",
    },
    "qwen3-asr-0.6b": {
        "id": "Qwen3-ASR-0.6B",
        "label": "qwen3-asr-0.6b（軽い）",
        "short": "Qwen3-ASR 0.6B",
        "repo": "sakasegawa/Qwen3-ASR-0.6B-GGUF", "revision": "e6744a19008a6296a361d58868077101e85d210b",
        "file": "Qwen3-ASR-0.6B-Q8_0.gguf", "size_bytes": 841502336,
        "sha256": "416e10c15b4a3d9002bd337d18fc450233fdf68502b6e10d1379d2789838afd0",
        "hint": True, "hint_kind": "prompt", "cer": "11.9%", "cer_set": "Common Voice 8.0",
        "license": "Apache-2.0", "upstream": "Qwen/Qwen3-ASR-0.6B", "credit": "Alibaba Qwen",
    },
    "qwen3-asr-1.7b": {
        "id": "Qwen3-ASR-1.7B",
        "label": "qwen3-asr-1.7b（高精度・固有名詞のヒント可）",
        "short": "Qwen3-ASR 1.7B",
        "repo": "sakasegawa/Qwen3-ASR-1.7B-GGUF", "revision": "0403ffb5f8dd48f1e8b8dfc21544a9f4ae98dee5",
        "file": "Qwen3-ASR-1.7B-Q8_0.gguf", "size_bytes": 2176109216,
        "sha256": "5f219b78a1d9c3b9e97da27708b36f8a0bc1bfc1650b541c0a6dbaf87c9a62d0",
        "hint": True, "hint_kind": "prompt", "cer": "9.5%", "cer_set": "Common Voice 8.0",
        "license": "Apache-2.0", "upstream": "Qwen/Qwen3-ASR-1.7B", "credit": "Alibaba Qwen",
    },
}
DEFAULT_MODEL = "haas-ja"
# 既定のモデルのファイルが無い（既定を parakeet-ja から haas-ja に変える前に導入した PC。setup.bat をもう一度実行すると入る）ときの代わり
LEGACY_DEFAULT_MODEL = "parakeet-ja"
ENGINES = {"auto": "自動（speech.cpp が使えれば speech.cpp、使えなければ faster-whisper）",
           "speechcpp": "speech.cpp", "faster-whisper": "faster-whisper（従来。CPU）",
           "haas-ternary": "Haas-ja Ternary（PyTorch・CPU。重み 166MB。setup.bat --stt-haas-ternary で導入）"}

# ---- Haas-ja v1.0 Ternary（engine = haas-ternary。speech.cpp のモデルの表 MODELS とは別）----
# 非公式の三値圧縮（Third Intelligence とは関係ない）。重みはトークナイザー込みの独自の safetensors で、読み込みに同梱の haas.py・packing.py が要る。
# 第三者のコードを動かすので、revision と各ファイルの SHA-256 を固定し、取得時（setup.py）と起動時（stt/haas_server.py）の両方で照合する。
# CER は FLEURS 日本語 test（650 発話）の作者の公表値（元の Haas-ja v1.0 の .nemo は 4.16%、speech.cpp の Q8_0 は 4.39%）。
# CPU（FP32。AVX-512 BF16 / AMX がある CPU は BF16）で動き、RAM をモデルに約 2.3GiB（BF16 なら約 1.2GiB）使う。GPU は使わない
HAAS_TERNARY = {
    "id": "haas-ja-ternary",
    "label": "Haas-ja v1.0 Ternary（非公式の三値圧縮・166MB・CPU）",
    "short": "Haas-ja v1.0 Ternary",
    "repo": "StudioYebisu-ship-it/Haas-ja-v1.0-Ternary", "revision": "ca524571ffb88d048abf3fba3211e2e2d1fad9e4",
    "files": [
        {"path": "haas-ja-ternary.safetensors", "size": 174627045, "sha256": "d213d05ce39b86a345ed165eec036d3620b040c0945ca66508297b98d3b5d84f"},
        {"path": "haas.py", "size": 11912, "sha256": "5733df2da5ab9d17ba96c24b6e0ab60792af1ff45ae40d6231712cbc4d01b4ef"},
        {"path": "packing.py", "size": 1478, "sha256": "df43988f09d8e2f092c3a9b2cce4a05914744e0753bc2861e7ec15ca56b77b63"},
        {"path": "LICENSE", "size": 11358, "sha256": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"},
    ],
    # PyTorch は CPU 版（CUDA を使わないので小さい）。その他の依存は stt/haas_requirements.txt
    "torch": "torch==2.16.0+cpu", "torch_index": "https://download.pytorch.org/whl/cpu",
    "hint": False, "hint_kind": None, "cer": "5.68%", "cer_set": "FLEURS ja",
    "license": "Apache-2.0", "upstream": "third-intelligence/Haas-ja-v1.0",
    "credit": "StudioYebisu-ship-it（非公式の三値圧縮。元のモデルは Third Intelligence の Haas-ja v1.0）",
}
DEVICES = {"auto": "自動（プロファイルの既定）", "gpu": "GPU（Vulkan）", "cpu": "CPU"}
# STT を GPU に載せたときの VRAM のピーク（MiB）。mid の構成（LLM + TTS + STT をすべて起動。VRAM 8GB の模擬）で、GPU Process Memory の
# 専有メモリを STT のプロセスだけ測った最大値（parakeet 705 / qwen3-asr-0.6b 1041 / qwen3-asr-1.7b 2321）。余裕を少し足して丸めている。
# haas-ja は RTX 4090（speech.cpp v0.11.0、Vulkan）で、読み込み後 +678 / ピーク +721MiB（同じ測り方で parakeet は +685 / +722）。parakeet と同じ丸め方で 730
STT_VRAM_MIB = {"parakeet-ja": 710, "haas-ja": 730, "qwen3-asr-0.6b": 1050, "qwen3-asr-1.7b": 2330}
# デバイスが「自動」のとき GPU を使ってよいモデル（プロファイルごと）。根拠（mid の実測、VRAM 8GB 模擬）:
#   LLM 3518 + TTS 2410 = 5929MiB（STT が CPU）。これに STT を足した合計が 7GB（7168MiB）以下になるものだけを GPU にする
#   （parakeet 6647、qwen3-asr-0.6b 6967 は収まる。qwen3-asr-1.7b は 8281 で 8GB のカードに収まらない）。
#   high は VRAM が 20GB 以上あり、LLM が --fit-target の余白（STT の分を足す）を残すので、どれも GPU でよい。
#   low は VRAM 6GB 級で、LLM + TTS でほぼ埋まるので、CPU（parakeet・haas-ja は CPU でも 0.3〜1 秒）。
#   external / strata（LLM を別に動かす）は、Strata の余白（TTS 用）に収まる parakeet・haas-ja だけ GPU。
# mid: TTS が既定の Python 版のとき、0.6B を GPU にすると合計 7,057MiB で 7GB すれすれなので、自動では parakeet-ja・haas-ja だけ GPU（設定画面で選べるが警告が出る）。
#   haas-ja は parakeet-ja と VRAM がほぼ同じ（ピーク +721 と +722MiB）なので、同じ扱い
_SMALL_GPU = {"parakeet-ja", "haas-ja"}
AUTO_GPU = {"high": set(STT_VRAM_MIB), "mid": set(_SMALL_GPU), "low": set(), "external": set(STT_VRAM_MIB), "strata": set(_SMALL_GPU)}
AUTO_GPU_OTHER = set(_SMALL_GPU)


def auto_device(profile: str, model_key: str) -> str:
    return "gpu" if model_key in AUTO_GPU.get(profile, AUTO_GPU_OTHER) else "cpu"


HINT_MAX_CHARS = 400

FW_DEFAULT_MODEL = "small"
FW_REPO = "Systran/faster-whisper-small"


# ---------------------------------------------------------------- パス ----

def speech_dir(root) -> Path:
    return Path(root) / "stt" / "speechcpp"


def speech_exe(root) -> Path:
    return speech_dir(root) / "speech.exe"


def models_dir(root) -> Path:
    return Path(root) / "models" / "stt"


def model_path(root, key: str) -> Path:
    return models_dir(root) / MODELS[key]["file"]


def model_present(root, key: str) -> bool:
    p = model_path(root, key)
    return p.is_file() and p.stat().st_size == MODELS[key]["size_bytes"]


def fw_installed(root) -> bool:
    return (Path(root) / "stt" / ".venv" / ".setup_ok").exists()


def haas_dir(root) -> Path:
    """Haas-ja Ternary の重みと、同梱の haas.py・packing.py・LICENSE の置き場所"""
    return models_dir(root) / "haas-ja-ternary"


def haas_venv_python(root) -> Path:
    return Path(root) / "stt" / "haas" / ".venv" / "Scripts" / "python.exe"


def haas_installed(root) -> bool:
    """setup.bat --stt-haas-ternary で入れたか（環境ができていて、固定したファイルがすべてそろっている）"""
    if not (Path(root) / "stt" / "haas" / ".venv" / ".setup_ok").exists():
        return False
    d = haas_dir(root)
    return all((d / f["path"]).is_file() and (d / f["path"]).stat().st_size == f["size"] for f in HAAS_TERNARY["files"])


def speechcpp_installed(root) -> bool:
    return speech_exe(root).is_file() and (speech_dir(root) / "speech.dll").is_file()


# ---------------------------------------------------------------- Vulkan とデバイス ----

def vulkan_loader_found() -> tuple[bool, str]:
    """Vulkan のローダー（vulkan-1.dll。GPU のドライバが入れる）を読み込めるか"""
    if os.environ.get(ENV_NO_VULKAN) == "1":
        return False, f"vulkan-1.dll を見つけられない PC として動かしています（テスト用の環境変数 {ENV_NO_VULKAN}=1）。"
    if sys.platform != "win32":
        return False, "Windows 以外です。"
    try:
        ctypes.WinDLL("vulkan-1.dll")
        return True, ""
    except OSError:
        return False, "Vulkan のローダー（vulkan-1.dll）が見つかりません。GPU のドライバを入れ直すと入ります。"


_devices_cache: dict = {}


def devices(root, force: bool = False) -> tuple[list[dict] | None, str]:
    """`speech devices --json` の devices。失敗したら (None, 理由)。30 秒は結果を使い回す"""
    key = str(Path(root))
    hit = _devices_cache.get(key)
    if hit and not force and time.time() - hit[0] < 30:
        return hit[1], hit[2]
    exe = speech_exe(root)
    if not exe.is_file():
        return None, "speech.exe がありません。"
    try:
        r = subprocess.run([str(exe), "devices", "--json"], capture_output=True, text=True, timeout=60, errors="replace",
                           stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW, cwd=str(exe.parent))
        data = json.loads(r.stdout)
        out, why = list(data.get("devices") or []), ""
    except Exception as e:  # noqa: BLE001
        out, why = None, f"speech devices が失敗しました: {type(e).__name__}: {e}"
    _devices_cache[key] = (time.time(), out, why)
    return out, why


def pick_gpu(devs: list[dict], gpu_name: str = "") -> dict | None:
    """使う GPU。NVIDIA など discrete（kind=gpu）を優先し、config の GPU 名に近いものを先に。無ければ None（CPU）"""
    gpus = [d for d in devs if d.get("kind") == "gpu"]
    if not gpus:
        return None
    want = (gpu_name or "").lower().replace("nvidia", "").replace("geforce", "").strip()
    for d in gpus:
        desc = (d.get("description") or "").lower()
        if want and want in desc:
            return d
    return gpus[0]


def speechcpp_current(root) -> bool:
    """導入済みの speech.cpp が、この版（SPEECHCPP）か。setup.bat は展開のあとで .setup_ok に zip の SHA-256 を書く。
    setup.bat が入れ替えるかどうかの判定に使う。モデルが動くかは、版の数字で見る（speechcpp_installed_version と tts_engine.speechcpp_new_enough）。
    固定の版は自動更新でよく上がるので、「固定の版と同じ」をモデルの条件にすると、動く版が入っている PC でも止めてしまう"""
    mark = speech_dir(root) / ".setup_ok"
    try:
        return speechcpp_installed(root) and mark.read_text().strip() == SPEECHCPP["sha256"]
    except OSError:
        return False


_version_cache: dict = {}


def speechcpp_installed_version(root) -> tuple | None:
    """導入済みの speech.exe の版（例: (0, 19, 0)）。`speech --version` の「speech.cpp 0.19.0, C API 4.7」から読む。
    読めなければ None。exe の大きさと更新時刻が同じなら、前に読んだ値を使う"""
    exe = speech_exe(root)
    try:
        st = exe.stat()
    except OSError:
        return None
    key = (str(exe), st.st_size, st.st_mtime_ns)
    if key not in _version_cache:
        ver = None
        try:
            r = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=30, errors="replace",
                               stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW, cwd=str(exe.parent))
            m = re.search(r"speech\.cpp (\d+)\.(\d+)\.(\d+)", r.stdout)
            ver = tuple(int(x) for x in m.groups()) if m else None
        except (OSError, subprocess.SubprocessError):
            ver = None
        _version_cache[key] = ver
    return _version_cache[key]


def speechcpp_usable(root) -> tuple[bool, str]:
    """speech.cpp を起動できる PC か（vulkan-1.dll と speech.exe と、モデルが 1 つ以上）"""
    ok, why = vulkan_loader_found()
    if not ok:
        return False, why
    if not speechcpp_installed(root):
        return False, "speech.cpp（stt\\speechcpp\\speech.exe）が導入されていません。setup.bat を実行してください。"
    return True, ""


# ---------------------------------------------------------------- 設定の解決 ----

def default_stt_settings() -> dict:
    return {"engine": "auto", "model": DEFAULT_MODEL, "device": "auto", "hints": ""}


def split_hints(text: str) -> list[str]:
    out = []
    for part in (text or "").replace("、", ",").replace("，", ",").replace("\n", ",").replace("\r", ",").split(","):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def build_prompt(char_name: str, hints: str) -> str:
    """qwen3-asr の prompt（名前や言葉のヒント。モデルは背景として使い、指示としては扱わない）"""
    terms = []
    for t in [char_name] + split_hints(hints):
        t = (t or "").strip()
        if t and t not in terms:
            terms.append(t)
    return "、".join(terms)[:HINT_MAX_CHARS]


_KEYWORD_SEP = re.compile(r"[\n\r、，;；]+")
KEYWORDS_MAX = 50


def build_keywords(char_name: str, hints: str) -> list[str]:
    """haas の keywords[]（話し言葉の固有名詞など。1 語が 1 項目）。キャラクターの名前を先頭に、「よく使う言葉」を足す。
    区切りは読点・改行・セミコロン。「表記=読み,読み」（例: Haas=ハース,ハウス）の形も書ける（読みの区切りの半角カンマは、= があるときだけ残す）。
    1 項目に改行は入れられない（speech.cpp が拒否する）。多く並べるほど、言っていない言葉を書く可能性が増えるので、50 項目まで"""
    out: list[str] = []
    parts = [(char_name or "").strip()]
    for part in _KEYWORD_SEP.split(hints or ""):
        part = part.strip()
        if "=" in part:
            parts.append(part)
        else:
            parts.extend(x.strip() for x in part.replace("，", ",").split(","))
    for t in parts:
        t = " ".join(t.split())              # 空白・改行をそろえる
        if t and t.split("=", 1)[0].strip() and t not in out:
            out.append(t)
    return out[:KEYWORDS_MAX]


def hint_form(model: dict, char_name: str, hints: str) -> dict:
    """文字起こしの要求（multipart）に足す「よく使う言葉」。qwen3-asr は prompt、haas は keywords[]、parakeet は受け付けないので何も足さない"""
    kind = model.get("hint_kind")
    if kind == "prompt":
        p = build_prompt(char_name, hints)
        return {"prompt": p} if p else {}
    if kind == "keywords":
        k = build_keywords(char_name, hints)
        return {"keywords[]": k} if k else {}
    return {}


def hint_preview(kind: str, char_name: str, hints: str) -> str:
    """設定画面に見せる、いま渡る「よく使う言葉」（kind: prompt / keywords）"""
    if kind == "prompt":
        return build_prompt(char_name, hints)
    if kind == "keywords":
        return "、".join(build_keywords(char_name, hints))
    return ""


def resolve(cfg: dict, settings: dict, root, probe: bool = True) -> dict:
    """STT の実際の動かし方。戻り値:
    engine (speechcpp / faster-whisper / haas-ternary)、model_key、model（MODELS の項目。haas-ternary は HAAS_TERNARY）、device（gpu / cpu）、device_name（speech の --device の値）、
    fallback（予備に切り替えたときの理由。無ければ ""）、label（ログ・管理画面の名前）"""
    root = Path(root)
    st = {**default_stt_settings(), **(settings.get("stt") or {})}
    key = st["model"] if st["model"] in MODELS else DEFAULT_MODEL
    want = st["engine"] if st["engine"] in ENGINES else "auto"
    fallback = ""
    if want == "haas-ternary":
        if haas_installed(root):
            return {"engine": "haas-ternary", "model_key": HAAS_TERNARY["id"], "model": HAAS_TERNARY, "want": want, "fallback": "",
                    "device": "cpu", "device_name": "cpu", "label": "STT (Haas-ja Ternary, CPU)"}
        # 導入されていない（設定だけ別の PC から持ってきたなど）: 自動と同じに動かし、理由を出す
        fallback = "Haas-ja Ternary が導入されていません（setup.bat --stt-haas-ternary で入ります）。"
        want = "auto"
    if (want != "faster-whisper" and key == DEFAULT_MODEL and not model_present(root, key)
            and model_present(root, LEGACY_DEFAULT_MODEL) and speechcpp_usable(root)[0]):
        # 既定が parakeet-ja だった版で導入した PC（モデルを選んでいない設定）。haas-ja が入るまでは、入っている parakeet-ja で動かす
        fallback += f"既定の認識モデル（{MODELS[key]['file']}）が未取得なので、導入済みの {LEGACY_DEFAULT_MODEL} で動かします（setup.bat をもう一度実行すると取得します）。"
        key = LEGACY_DEFAULT_MODEL
    engine = "speechcpp"
    if want == "faster-whisper":
        engine = "faster-whisper"
    else:
        ok, why = speechcpp_usable(root)
        if ok and not model_present(root, key):
            ok, why = False, f"認識モデル（{MODELS[key]['file']}）が未取得です。"
        if not ok:
            if fw_installed(root):
                engine, fallback = "faster-whisper", fallback + why + "faster-whisper で動かします。"
            else:
                fallback += why
    out = {"engine": engine, "model_key": key, "model": MODELS[key], "want": want, "fallback": fallback}
    if engine == "faster-whisper":
        out.update(device="cpu", device_name="cpu", label="STT (faster-whisper)")
        return out
    device = st["device"] if st["device"] in ("gpu", "cpu") else auto_device(cfg.get("profile"), key)
    dev_name = "cpu"
    if device == "gpu" and probe:
        devs, _ = devices(root)
        g = pick_gpu(devs or [], (cfg.get("gpu") or {}).get("name", ""))
        if g:
            dev_name = g["name"]
        else:
            device = "cpu"
            out["fallback"] = (out["fallback"] + " " if out["fallback"] else "") + "Vulkan の GPU が見つからないため、CPU で動かします。"
    out.update(device=device, device_name=dev_name, label=f"STT (speech.cpp {key}, {device.upper()})")
    return out


def speechcpp_command(cfg: dict, r: dict, root) -> list[str]:
    root = Path(root)
    threads = int((cfg.get("stt") or {}).get("cpu_threads") or 8)
    return [str(speech_exe(root)), "serve", str(model_path(root, r["model_key"])),
            "--host", "127.0.0.1", "--port", str(cfg["ports"]["stt"]),
            "--device", r["device_name"], "--threads", str(threads), "--language", "ja"]


def health(cfg: dict, settings: dict, root) -> tuple[str, str | None]:
    """(URL, 本文に含まれるべき文字列)。speech.cpp は /v1/models で準備完了を見る（モデルを読み込んでから待ち受ける）"""
    port = cfg["ports"]["stt"]
    r = resolve(cfg, settings, root, probe=False)
    if r["engine"] == "speechcpp":
        return f"http://127.0.0.1:{port}/v1/models", r["model"]["id"]
    if r["engine"] == "haas-ternary":
        return f"http://127.0.0.1:{port}/v1/models", HAAS_TERNARY["id"]
    return f"http://127.0.0.1:{port}/health", None


def haas_command(cfg: dict, root) -> tuple[list[str], dict]:
    """Haas-ja Ternary のサーバー（stt/haas_server.py。作業フォルダは stt）の起動コマンドと、足す環境変数"""
    root = Path(root)
    threads = int((cfg.get("stt") or {}).get("cpu_threads") or 8)
    cmd = [str(haas_venv_python(root)), "-m", "uvicorn", "haas_server:app", "--host", "127.0.0.1", "--port", str(cfg["ports"]["stt"])]
    return cmd, {"HAAS_DIR": str(haas_dir(root)), "STT_CPU_THREADS": str(threads)}
