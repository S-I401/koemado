"""設定画面（/settings）の API とページ。127.0.0.1 からのアクセスだけを受け付ける。

保存先は <インストール先>/config/settings.json と characters/<id>/ 。
声・キャラクター・temperature は次の発話から反映され、LLM の接続先やモデルは再起動で反映される。
"""
import asyncio
import base64
import ctypes
import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ctl  # noqa: E402
import hf_dl  # noqa: E402
import hf_hub  # noqa: E402
import model_picker  # noqa: E402
import profiles  # noqa: E402
import display_env
import settings_store as ss  # noqa: E402
import stt_engine  # noqa: E402
import tts_engine  # noqa: E402
import voice_emotion  # noqa: E402
import tools_store as ts  # noqa: E402

# run.py が起動時に埋める: 実際に登録されたツール・MCP の接続状態（設定画面の表示用。起動中は変わらない）
RUNTIME = {"mcp_status": {}, "mcp_config_error": "", "tools": [], "skills": []}

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
EXPRESSIONS = ["neutral", "joy", "angry", "sorrow", "fun", "surprised", "eyes_closed"]
PREVIEW_TEXT = "こんにちは。今日はゆっくりお話ししましょう。最近あった楽しいことを、ぜひ聞かせてくださいね。"
DESIGN_TEXT = PREVIEW_TEXT
MAX_UPLOAD = 30 * 1024 * 1024
MAX_IMAGE = 10 * 1024 * 1024


# ------------------------------------------------------------------ 127.0.0.1 限定 ----

class LocalOnlyMiddleware:
    """ループバックからの接続で、Host / Origin もループバックのものだけを通す（DNS リバインディングと、
    他のサイトからの不正なリクエストを防ぐ）。HTTP と WebSocket の両方に適用する。"""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _host_ok(value: str) -> bool:
        if not value:
            return False
        value = value.strip()
        if value.startswith("["):
            host = value[1:value.find("]")]
        else:
            host = value.split(":")[0]
        return host.lower() in LOOPBACK

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            client = (scope.get("client") or ("", 0))[0]
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            origin = headers.get("origin")
            ok = client in LOOPBACK and self._host_ok(headers.get("host", ""))
            if ok and origin and origin != "null":
                ok = self._host_ok(urlparse(origin).netloc)
            if not ok:
                if scope["type"] == "http":
                    await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                    await send({"type": "http.response.body", "body": "このサービスは 127.0.0.1 からのみ利用できます。".encode()})
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)


def _apply_display(port: int, mode: str, prev: str):
    """管理プロセス（supervisor）に、保存済みの表示方法をその場で反映してもらう"""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/display", method="POST",
                                 data=json.dumps({"mode": mode, "save": False, "prev": prev}).encode(),
                                 headers={"X-Console-Request": "1", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception:
        pass


def guard_write(request: Request):
    """書き込み系: 設定画面の JS だけが付けるヘッダが必要（他のページからの送信を弾く）"""
    if request.headers.get("x-settings-request") != "1":
        raise HTTPException(403, "不正なリクエストです。")


# ------------------------------------------------------------------ 共通の部品 ----

def cfg() -> dict:
    return ctl.load_config(ROOT)


def tts_base() -> str:
    return f"http://127.0.0.1:{cfg()['ports']['tts']}/v1"


def ram_gib() -> float:
    class M(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("a", ctypes.c_ulonglong), ("b", ctypes.c_ulonglong),
                    ("c", ctypes.c_ulonglong), ("d", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong)]
    m = M()
    m.dwLength = ctypes.sizeof(M)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.ullTotalPhys / profiles.GIB


def hardware() -> dict:
    c = cfg()
    probe = ROOT
    return {
        "gpu": c["gpu"]["name"], "vram_gib": c["gpu"]["vram_mib"] / 1024, "simulated": c["gpu"].get("simulated", False),
        "ram_gib": (c["ram_total_gib"] if c.get("ram_simulated") and c.get("ram_total_gib") else ram_gib()), "ram_simulated": bool(c.get("ram_simulated")),
        "disk_free_gib": shutil.disk_usage(probe).free / profiles.GIB,
    }


def model_warnings(size_bytes: int | None, existing_bytes: int = 0) -> list[dict]:
    """モデルのサイズを、この PC のスペックと比べる"""
    hw = hardware()
    out = []
    if not size_bytes:
        return [{"level": "info", "text": "サイズを取得できませんでした。"}]
    gb = size_bytes / profiles.GIB
    need = max(0.0, gb - existing_bytes / profiles.GIB)
    if need and hw["disk_free_gib"] < need + 1.0:
        out.append({"level": "error", "text": f"容量が足りません: ダウンロードに約 {need:.1f} GiB 必要ですが、空きは {hw['disk_free_gib']:.1f} GiB です。"})
    if gb > hw["ram_gib"] * 0.85 + hw["vram_gib"] * 0.5:
        out.append({"level": "error", "text": f"重すぎます: モデル {gb:.1f} GiB に対して、メモリ {hw['ram_gib']:.0f} GiB・VRAM {hw['vram_gib']:.0f} GiB では載りません（または極端に遅くなります）。"})
    elif gb > hw["ram_gib"] * 0.6 + hw["vram_gib"] * 0.5:
        out.append({"level": "warn", "text": f"重めです: モデル {gb:.1f} GiB は、メモリ {hw['ram_gib']:.0f} GiB・VRAM {hw['vram_gib']:.0f} GiB では余裕がありません。他のアプリを閉じて使ってください。"})
    if gb > hw["vram_gib"] - 2.5 and gb < hw["ram_gib"] * 0.6 + hw["vram_gib"] * 0.5:
        out.append({"level": "info", "text": "VRAM に収まらない分は CPU で処理するため、応答が遅くなります（MoE モデルなら比較的軽く済みます）。"})
    return out


def remote_size(repo: str, file: str) -> int | None:
    return hf_hub.head_size(repo, file, ss.hf_token(ROOT))


async def tts_synth(text: str, voice: str, num_steps: int, caption: str | None = None, seed: int | None = None) -> bytes:
    """設定画面の試聴・Voice Design 用の合成。エンジン（speech.cpp / Python 版）に合わせた本文で TTS に頼む"""
    s = ss.load_settings(ROOT)
    res = tts_engine.resolve(cfg(), s, ROOT)
    if res["engine"] == "speechcpp":
        # MeanFlow は steps が少ない（mf_steps）。画面の num_steps は rf と Python 版のもの。Qwen3-TTS は steps を受け付けない（speech_body が入れない）
        steps = tts_engine.steps_for(s, res["model_key"]) if res["model_key"] == "irodori-tts-mf" else num_steps
        if tts_engine.emotion_mode(res) == "tags" and not text.startswith("["):
            text = voice_emotion.V5_FACE_TAGS["neutral"] + text     # Irodori v5 はタグが無いと平板に読むので、試聴も会話と同じく neutral のタグを付ける
        body = tts_engine.speech_body(text, voice, steps, seed, (caption or "")[:tts_engine.CAPTION_MAX_CHARS * 2] or None, res["model_key"])
    else:
        irodori = {"num_steps": num_steps}
        if caption:
            irodori["caption"] = caption
        if seed is not None:
            irodori["seed"] = seed
        body = {"model": "irodori-tts", "input": text, "voice": voice, "response_format": "wav", "irodori": irodori}
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(tts_base() + "/audio/speech", json=body)
    if r.status_code != 200:
        raise HTTPException(502, f"TTS がエラーを返しました: {r.text[:200]}")
    return r.content


def _red_png() -> bytes:
    """画像認識の確認用: 64x64 の赤い PNG（標準ライブラリだけで作る）"""
    import struct
    import zlib
    w = h = 64
    raw = b"".join(bytes([0]) + bytes([255, 0, 0]) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    sig = bytes([137, 80, 78, 71, 13, 10, 26, 10])
    return sig + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def spawn_detached(args: list[str]):
    """アプリ自身が止まっても続く子プロセスを作る（親子関係を切るため PowerShell を一度挟む）"""
    quoted = ",".join("'" + a.replace("'", "''") + "'" for a in args[1:])
    cmd = f"Start-Process -FilePath '{args[0]}' -ArgumentList {quoted} -WindowStyle Hidden -WorkingDirectory '{ROOT}'"
    subprocess.run(["powershell", "-NoProfile", "-Command", cmd], check=False, creationflags=0x08000000)


def tts_is_speechcpp() -> bool:
    """参照音声を起動時に読む speech.cpp の TTS か（固定の話者の Qwen3-TTS は参照音声を読まないので、含めない）"""
    r = tts_engine.resolve(cfg(), ss.load_settings(ROOT), ROOT)
    return r["engine"] == "speechcpp" and r["voice_kind"] == "reference"


def tts_speakers_only() -> bool:
    """いまの TTS が、固定の話者だけのモデル（Qwen3-TTS）か。参照音声の追加・Voice Design はできない"""
    return tts_engine.resolve(cfg(), ss.load_settings(ROOT), ROOT)["voice_kind"] == "speakers"


NO_CLONE_MSG = "いまの音声合成モデル（Qwen3-TTS）は、固定の話者だけで、参照音声の声は使えません。参照音声を使うときは、設定画面の「声」で Irodori のモデルに切り替えてください。"


def check_voice_wav(data: bytes) -> str | None:
    """speech.cpp の参照音声にできる WAV か（PCM の WAV、120 秒以内）。だめなら理由を返す。壊れた声を渡すと、TTS が起動しなくなるため先に確かめる"""
    import io
    import wave
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            sec = w.getnframes() / max(1, w.getframerate())
            if w.getnchannels() not in (1, 2):
                return "チャンネル数はモノラルかステレオにしてください。"
    except Exception:
        return "PCM の WAV として読めません（16bit の WAV にしてください）。"
    if sec < 1.0:
        return "短すぎます（1 秒以上、10〜30 秒の静かな音声がおすすめです）。"
    if sec > 120:
        return "長すぎます（120 秒以内。10〜30 秒がおすすめです）。"
    return None


async def restart_tts_and_wait(timeout: float = 150) -> bool:
    """TTS だけを再起動して、準備できるまで待つ（speech.cpp は参照音声を起動時に読むので、声を増やしたら再起動する）"""
    spawn_detached([str(ROOT / "app" / ".venv" / "Scripts" / "python.exe"), str(ROOT / "ctl.py"), "restart", "tts"])
    loop = asyncio.get_running_loop()
    await asyncio.sleep(4)
    end = time.time() + timeout
    while time.time() < end:
        if await loop.run_in_executor(None, ctl.check_health, cfg(), "tts"):
            return True
        await asyncio.sleep(2)
    return False


# ------------------------------------------------------------------ アバターの素材（口の差分） ----

def png_info(data: bytes) -> dict | None:
    """PNG の幅・高さ・透過の有無（IHDR と tRNS だけ見る）。PNG でなければ None"""
    import struct
    if not data.startswith(bytes([137, 80, 78, 71, 13, 10, 26, 10])) or len(data) < 33 or data[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", data[16:24])
    color_type = data[25]
    alpha = color_type in (4, 6)
    pos = 33
    while not alpha and pos + 8 <= len(data):
        ln, = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        if kind == b"tRNS":
            alpha = True
        if kind in (b"IDAT", b"IEND"):
            break
        pos += 12 + ln
    return {"w": w, "h": h, "alpha": alpha}


def mouth_status(cid: str) -> dict:
    """キャラクターの口の差分の状況と、顔画像との整合（キャンバスサイズ・透過）の警告"""
    folder = ss.characters_dir(ROOT) / cid
    face = None
    f = folder / "image.png"
    if f.exists():
        face = png_info(f.read_bytes()[:4096 + 1024 * 64])
    shapes = {}
    for sh in ss.MOUTH_SHAPES:
        mf = folder / "mouth" / f"{sh}.png"
        if mf.exists():
            info = png_info(mf.read_bytes()[:4096 + 1024 * 64])
            shapes[sh] = info or {"w": 0, "h": 0, "alpha": False}
    warnings = []
    ref = face
    ref_name = "顔画像（image.png）"
    if ref is None and shapes:
        first = next(iter(shapes))
        ref, ref_name = shapes[first], f"口の差分（{first}.png）"
        warnings.append({"level": "info", "text": "顔画像（image.png）が無いので、口の差分どうしのサイズだけ比べます。"})
    for sh, info in shapes.items():
        if ref and (info["w"], info["h"]) != (ref["w"], ref["h"]):
            warnings.append({"level": "warn", "shape": sh, "text": f"{sh}.png は {info['w']}×{info['h']} です。{ref_name} の {ref['w']}×{ref['h']} と違うので、口の位置がずれます（同じキャンバスサイズで書き出してください）。"})
        if not info["alpha"]:
            warnings.append({"level": "warn", "shape": sh, "text": f"{sh}.png に透過がありません。口以外の部分が顔を覆い隠します（透過 PNG にしてください）。"})
    missing = [sh for sh in ss.MOUTH_SHAPES if sh not in shapes]
    if shapes and missing:
        warnings.append({"level": "info", "text": "無い口の形（" + "・".join(missing) + "）は、近い形で代用します（e・u は half、half は open）。closed が無いときは、閉じた口の画像は重ねません。"})
    return {"shapes": shapes, "face": face, "warnings": warnings}


# ------------------------------------------------------------------ LLM ダウンロード ----

DOWNLOAD = {"status": "idle"}
_download_lock = threading.Lock()
_job = None
# 音声認識（speech.cpp）のモデルの取得。LLM のダウンロードとは別に動く
STT_DL = {"status": "idle"}
_stt_lock = threading.Lock()
_stt_job = None
# 音声合成（speech.cpp の Irodori-TTS）のモデルの取得
TTS_DL = {"status": "idle"}
_tts_job = None


def hf_page(repo: str) -> str:
    return f"https://huggingface.co/{repo}"


def _start_download(repo: str, files: list[dict], layout: str = "flat", extra: dict | None = None):
    """files: [{path, size?, sha256?}]。layout: flat = models/<ファイル>（プロファイルの既定モデル）、repo = models/<owner>--<name>/<ファイル>。
    取得は `hf download`（hf_dl.Job。分割 GGUF は全パーツを 1 回で）。途中で止めても、もう一度始めると続きから再開する。
    トークンは環境変数 HF_TOKEN で子プロセスにだけ渡す。遅いときは hf_dl が並列の Range 取得に切り替える"""
    global _job
    token = ss.hf_token(ROOT)
    local_dir = ROOT / "models" / repo.replace("/", "--") if layout == "repo" else ROOT / "models"
    total = sum(int(f.get("size") or 0) for f in files)
    DOWNLOAD.clear()
    DOWNLOAD.update(status="running", repo=repo, file=Path(files[0]["path"]).name, files=[f["path"] for f in files], done=0, total=total,
                    started=time.time(), engine="hf", speed=0, message="", **(extra or {}))
    _job = hf_dl.Job(ROOT, repo, files, local_dir, token, status=DOWNLOAD, log=lambda line: print(line, flush=True), flags=hf_dl.CREATE_NO_WINDOW)
    threading.Thread(target=_job.run, daemon=True).start()


def models_in_use() -> set[Path]:
    """いま LLM が使っているモデルファイル（分割ファイルは全パーツ）"""
    try:
        res = ss.resolve_llm(cfg(), ss.load_settings(ROOT), ROOT)
    except Exception:
        return set()
    if res["mode"] != "bundled":
        return set()
    mp = Path(res["model_path"])
    mp = mp if mp.is_absolute() else ROOT / mp
    out = {mp.resolve()}
    m = re.match(r"^(.*)-\d{5}-of-(\d{5})\.gguf$", mp.name, re.I)
    if m:
        out |= {p.resolve() for p in mp.parent.glob(f"{m.group(1)}-*-of-{m.group(2)}.gguf")}
    return out


def downloaded_models() -> list[dict]:
    d = ROOT / "models"
    used = models_in_use()
    out = []
    if d.exists():
        for f in sorted(d.rglob("*")):
            if not f.is_file() or f.suffix.lower() != ".gguf" or any(x.startswith(".") for x in f.relative_to(d).parts):
                continue
            rel = f.relative_to(d)
            repo = rel.parts[0].replace("--", "/", 1) if len(rel.parts) > 1 else ""
            out.append({"path": rel.as_posix(), "size_gib": f.stat().st_size / profiles.GIB, "size_bytes": f.stat().st_size, "repo": repo,
                        "partial": False, "in_use": f.resolve() in used})
        # hf download の途中ファイル（.cache/huggingface/download/*.incomplete）と、並列取得の途中ファイル（*.koemado-part）
        for f in sorted(d.rglob("*")):
            if f.is_file() and (f.name.endswith(".incomplete") or f.name.endswith(".koemado-part")) and f.stat().st_size > 0:
                rel = f.relative_to(d)
                out.append({"path": rel.as_posix(), "size_gib": f.stat().st_size / profiles.GIB, "size_bytes": f.stat().st_size,
                            "repo": rel.parts[0].replace("--", "/", 1) if len(rel.parts) > 1 and not rel.parts[0].startswith(".") else "",
                            "partial": True, "in_use": False})
    return out


def local_gguf_meta(path: Path) -> dict | None:
    """ダウンロード済みの GGUF の先頭を読んで、アーキテクチャ・層数・専門家の数を得る"""
    try:
        with open(path, "rb") as fh:
            data = fh.read(8 * 1024 * 1024)
        return hf_hub.parse_gguf_meta(data)
    except Exception:
        return None


def current_profile_id(s: dict | None = None) -> str:
    """範囲の基準にするプロファイル（いまの設定。任意の GGUF や外部のときは、導入時のプロファイル）"""
    s = s or ss.load_settings(ROOT)
    p = s["llm"].get("profile") or cfg()["profile"]
    return p if p in profiles.PROFILES else (cfg()["profile"] if cfg()["profile"] in profiles.PROFILES else "mid")


def range_for(profile: str) -> dict:
    hw = hardware()
    return profiles.model_range(profile, hw["vram_gib"] * 1024, hw["ram_gib"], hw["disk_free_gib"])


def install_mode() -> str:
    return profiles.PROFILES.get(cfg().get("profile"), {}).get("llm_mode", "fit")


def dev_browse_without_token() -> bool:
    """テスト専用: 環境変数 KOEMADO_DEV_BROWSE_NO_TOKEN=1 のときだけ、トークン無しでも一覧を使える（公開 API のみ）"""
    import os
    return os.environ.get("KOEMADO_DEV_BROWSE_NO_TOKEN") == "1"


def strata_state(s: dict) -> dict:
    """設定画面用: Strata（インストール先のもの）の ESP と vision の状態"""
    ext = s["llm"]["external"]
    managed = s["llm"]["mode"] == "external" and ext.get("managed") == "strata"
    info = ctl.strata_info(ROOT) if managed else None
    esp_ok, esp_why = ctl.esp_applicable(info) if managed else (True, "")
    vision_cfg = None
    if info and info.get("json"):
        try:
            vision_cfg = json.loads(info["json"].read_text(encoding="utf-8")).get("vision")
        except Exception:
            vision_cfg = None
    return {
        "managed": managed,
        "is_strata": s["llm"]["mode"] == "external" and (ext.get("preset") == "strata" or managed),
        "esp_available": esp_ok,
        "esp_reason": esp_why,
        "vision_in_install": (None if not managed else (("gpu" if vision_cfg.get("gpu") else "cpu") if vision_cfg else "no")),
    }


async def services_status(c: dict) -> dict:
    """各サービスの稼働状況。自分自身（app）は応答できている時点で起動中。ブロッキングの確認は別スレッドで行う"""
    loop = asyncio.get_running_loop()
    names = [n for n in ctl.SERVICES if n != "app"]
    results = await asyncio.gather(*[loop.run_in_executor(None, ctl.check_health, c, n) for n in names])
    out = dict(zip(names, results))
    out["app"] = True
    return {n: out[n] for n in ctl.SERVICES}


# ------------------------------------------------------------------ ルーター ----

def make_router(page_path: Path) -> APIRouter:
    r = APIRouter()

    @r.get("/settings")
    async def page():
        return FileResponse(page_path, headers={"Cache-Control": "no-store"})

    @r.get("/settings/api/links")
    async def links():
        """会話画面・設定画面から、状態・ログの管理画面（supervisor）へのリンクを作るため"""
        p = cfg()["ports"].get("console")
        return JSONResponse({"console": f"http://127.0.0.1:{p}/" if p else None}, headers={"Cache-Control": "no-store"})

    @r.get("/settings/api/vision")
    async def vision_flag():
        """会話画面が、画像の添付ボタンを出すかどうか"""
        v = ss.load_settings(ROOT)["llm"].get("vision", {})
        return JSONResponse({"enabled": bool(v.get("enabled")), "store_images": bool(v.get("store_images"))}, headers={"Cache-Control": "no-store"})

    def _tts_voice_view(res: dict) -> dict:
        """声のタブの出し分け用。kind = reference（参照音声の一覧）/ speakers（モデルが持つ名前つきの話者の一覧。参照音声は使えない）"""
        out = {"kind": res["voice_kind"], "model": res["model_key"], "label": res["model"]["short"], "speakers": [],
               "emotion": tts_engine.emotion_mode(res), "uses_steps": res["engine"] == "python" or res["model"]["steps_setting"] is not None}
        if res["voice_kind"] == "speakers":
            out["speakers"] = [{"id": k, "lang": v["lang"], "gender": v["gender"], "desc": v["desc"]} for k, v in res["speakers"].items()]
            out["default_speaker"] = res["model"].get("default_speaker")
        return out

    # ---- 状態 ----
    @r.get("/settings/api/state")
    async def state():
        s = ss.load_settings(ROOT)
        c = cfg()
        chars = ss.list_characters(ROOT)
        try:
            active = ss.active_character(s, ROOT)
        except Exception:
            active = {}
        resolved = ss.resolve_llm(c, s, ROOT)
        model_file = Path(resolved["model_path"]) if resolved["mode"] == "bundled" else None
        tts_res = tts_engine.resolve(c, s, ROOT)
        return {
            "settings": ss.masked(s),
            "hardware": hardware(),
            "installed_profile": c["profile"],
            "llama_installed": (ROOT / "llama.cpp" / "llama-server.exe").exists(),
            "active_voice": ss.effective_voice(s, active, ROOT, tts_res),
            "tts_voice": _tts_voice_view(tts_res),
            "active_character": active.get("id"),
            "esp_char_block": ss.esp_character_block(active or None),
            "voices": ss.list_voices(ROOT),
            "characters": chars,
            "profiles": [
                {"id": pid, "label": p["label"], "repo": p["model"]["repo"], "file": p["model"]["file"],
                 "size_gib": p["model"]["size_bytes"] / profiles.GIB,
                 "installed": (ROOT / "models" / p["model"]["file"]).exists(),
                 "warnings": model_warnings(p["model"]["size_bytes"], (ROOT / "models" / p["model"]["file"]).stat().st_size if (ROOT / "models" / p["model"]["file"]).exists() else 0),
                 "min_vram_gib": p["min_vram_gib"], "min_ram_gib": p["min_ram_gib"], "range": range_for(pid)}
                for pid, p in profiles.PROFILES.items()
            ],
            "range_profile": current_profile_id(s),
            "has_previous": bool(s["llm"].get("previous")),
            "dev_browse": dev_browse_without_token(),
            "ja_families": [f["label"] for f in profiles.JA_FAMILIES],
            "presets": ss.EXTERNAL_PRESETS,
            "reasoning_modes": ss.REASONING_MODES,
            "llm_resolved": {k: v for k, v in resolved.items() if k not in ("api_key",)},
            "model_file_exists": (model_file is not None and (model_file if model_file.is_absolute() else ROOT / model_file).exists()),
            "cloud": resolved["mode"] == "external" and ss.is_cloud_url(resolved["base_url"]),
            "strata": strata_state(s),
            "services": await services_status(c),
            "ports": c["ports"],
            "display": dict(zip(("effective", "reason"), display_env.effective_mode(s, ROOT))),
        }

    @r.put("/settings/api/settings")
    async def put_settings(request: Request):
        guard_write(request)
        patch = await request.json()
        before = ss.load_settings(ROOT)["display"]["mode"]
        try:
            new = ss.update_settings(patch, ROOT)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e))
        after = new["display"]["mode"]
        if after != before:        # 表示方法が変わったら、起動中の画面にその場で反映する（管理プロセスが、キャラを出す・止める・ブラウザを開く）
            port = cfg()["ports"].get("console")
            if port:
                threading.Thread(target=_apply_display, args=(port, after, before), daemon=True).start()
        return ss.masked(new)

    # ---- 声 ----
    @r.get("/settings/api/voices/preview")
    async def voice_preview(voice: str, num_steps: int = 0, text: str = ""):
        if not ss.valid_voice_id(voice) and voice != "none":
            raise HTTPException(400, "声の ID が不正です。")
        res = tts_engine.resolve(cfg(), ss.load_settings(ROOT), ROOT)
        if res["voice_kind"] == "speakers" and voice not in res["speakers"]:
            raise HTTPException(400, f"{res['model']['short']} の話者ではありません（{' / '.join(res['speakers'])}）。")
        steps = num_steps or ss.load_settings(ROOT)["tts"]["num_steps"]
        wav = await tts_synth((text or PREVIEW_TEXT)[:200], voice, int(steps), seed=ss.load_settings(ROOT)["tts"]["seed"])
        return Response(wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @r.post("/settings/api/voices/upload")
    async def voice_upload(request: Request, file: UploadFile = File(...), name: str = Form(...), consent: str = Form("")):
        guard_write(request)
        if tts_speakers_only():
            raise HTTPException(400, NO_CLONE_MSG)
        if consent != "yes":
            raise HTTPException(400, "実在の人物の声は、本人の同意がある場合だけ使えます。同意の確認にチェックしてください。")
        if not ss.valid_voice_id(name):
            raise HTTPException(400, "声の ID は半角の英数字・_・- で 40 文字以内にしてください。")
        ext = Path(file.filename or "").suffix.lower()
        sp = tts_is_speechcpp()
        if sp and ext != ".wav":
            raise HTTPException(400, "speech.cpp の TTS は WAV（PCM）だけ読めます。wav に変換してアップロードしてください（Python 版の TTS なら flac / mp3 / ogg / opus も使えます）。")
        if ext in ss.REJECTED_EXTS:
            raise HTTPException(400, f"{ext} はこの環境では読み込めません。wav / flac / mp3 / ogg / opus に変換してください。")
        if ext not in ss.AUDIO_EXTS:
            raise HTTPException(400, "アップロードできる形式は wav / flac / mp3 / ogg / opus です。")
        data = await file.read()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(400, "ファイルが大きすぎます（30MB まで）。")
        d = ss.voices_dir(ROOT)
        d.mkdir(parents=True, exist_ok=True)
        if any(f.stem == name for f in d.iterdir() if f.is_file()):
            raise HTTPException(400, f"「{name}」はすでにあります。別の ID にしてください。")
        if sp:
            why = check_voice_wav(data)
            if why:
                raise HTTPException(400, "この音声は参照音声として使えません: " + why)
        dest = d / f"{name}{ext}"
        dest.write_bytes(data)
        try:  # 実際に読み込めて合成できるか確認する
            if sp and not await restart_tts_and_wait():     # 声は起動時に読むので、TTS を再起動する
                raise HTTPException(500, "TTS が再起動後に起動しませんでした")
            await tts_synth("テストです。", name, 8)
        except HTTPException as e:
            dest.unlink(missing_ok=True)
            if sp:
                await restart_tts_and_wait()      # 元の声の一覧に戻す
            raise HTTPException(400, f"この音声は参照音声として使えませんでした（{e.detail}）")
        meta = ss.load_voices_meta(ROOT)
        meta[name] = {"source": "upload", "original_name": file.filename, "consent_confirmed": True, "created": ss.now()}
        ss.save_voices_meta(meta, ROOT)
        return {"ok": True, "id": name}

    @r.post("/settings/api/voices/design")
    async def voice_design(request: Request):
        guard_write(request)
        if tts_speakers_only():
            raise HTTPException(400, "Voice Design は、Irodori のモデルでだけ使えます（Qwen3-TTS は固定の話者です）。")
        body = await request.json()
        caption = (body.get("caption") or "").strip()
        if not caption:
            raise HTTPException(400, "キャプションを入力してください。")
        seed = int(body.get("seed") if body.get("seed") not in (None, "") else 42)
        steps = int(body.get("num_steps") or 32)
        wav = await tts_synth(DESIGN_TEXT, "none", steps, caption=caption, seed=seed)
        token = uuid.uuid4().hex[:12]
        tmp = ROOT / "app" / "data" / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / f"design_{token}.wav").write_bytes(wav)
        (tmp / f"design_{token}.json").write_text(json.dumps({"caption": caption, "seed": seed, "num_steps": steps}, ensure_ascii=False), encoding="utf-8")
        return {"token": token, "audio": "data:audio/wav;base64," + base64.b64encode(wav).decode()}

    @r.post("/settings/api/voices/design/save")
    async def voice_design_save(request: Request):
        guard_write(request)
        if tts_speakers_only():
            raise HTTPException(400, NO_CLONE_MSG)
        body = await request.json()
        token, name = str(body.get("token", "")), body.get("name", "")
        if not re.fullmatch(r"[0-9a-f]{12}", token):
            raise HTTPException(400, "不正なトークンです。")
        if not ss.valid_voice_id(name):
            raise HTTPException(400, "声の ID は半角の英数字・_・- で 40 文字以内にしてください。")
        tmp = ROOT / "app" / "data" / "tmp"
        src = tmp / f"design_{token}.wav"
        if not src.exists():
            raise HTTPException(404, "候補が見つかりません。もう一度作ってください。")
        dest = ss.voices_dir(ROOT) / f"{name}.wav"
        if dest.exists():
            raise HTTPException(400, f"「{name}」はすでにあります。別の ID にしてください。")
        shutil.copy2(src, dest)
        if tts_is_speechcpp() and not await restart_tts_and_wait():
            dest.unlink(missing_ok=True)
            await restart_tts_and_wait()
            raise HTTPException(500, "声を追加できませんでした（TTS が再起動後に起動しませんでした）。")
        info = json.loads((tmp / f"design_{token}.json").read_text(encoding="utf-8"))
        meta = ss.load_voices_meta(ROOT)
        meta[name] = {"source": "voice-design", **info, "created": ss.now(), "note": "Irodori の Voice Design で作った声（実在の人物の声ではない）"}
        ss.save_voices_meta(meta, ROOT)
        return {"ok": True, "id": name}

    @r.delete("/settings/api/voices/{voice_id}")
    async def voice_delete(voice_id: str, request: Request):
        guard_write(request)
        meta = ss.load_voices_meta(ROOT)
        if meta.get(voice_id, {}).get("source") not in ("upload", "voice-design"):
            raise HTTPException(400, "同梱の声は削除できません。")
        for f in ss.voices_dir(ROOT).glob(f"{voice_id}.*"):
            f.unlink()
        meta.pop(voice_id, None)
        ss.save_voices_meta(meta, ROOT)
        if tts_is_speechcpp():
            await restart_tts_and_wait()
        return {"ok": True}

    # ---- LLM ----
    @r.post("/settings/api/llm/check")
    async def llm_check(request: Request):
        guard_write(request)
        b = await request.json()
        if b.get("source") == "local":
            path = Path(b.get("path", ""))
            if path.suffix.lower() != ".gguf" or not path.is_file():
                raise HTTPException(400, ".gguf のファイルが見つかりません。")
            return {"size_gib": path.stat().st_size / profiles.GIB, "installed": True, "warnings": model_warnings(path.stat().st_size, path.stat().st_size)}
        repo, file = b.get("repo", ""), b.get("file", "")
        if not hf_hub.REPO_RE.match(repo) or not re.fullmatch(r"[\w.\-/]+\.gguf", file):
            raise HTTPException(400, "リポジトリは owner/name、ファイルは .gguf の名前で指定してください。")
        size = await asyncio.get_running_loop().run_in_executor(None, remote_size, repo, file)
        if size is None:
            raise HTTPException(404, "Hugging Face でファイルが見つかりませんでした（非公開、またはゲート付きのモデルは、HF のトークンの登録と、HF のページでの利用条件への同意が必要です）。")
        local = ROOT / ss.hf_model_rel_path(repo, file, ROOT)
        have = local.stat().st_size if local.exists() else 0
        return {"size_gib": size / profiles.GIB, "installed": have >= size, "warnings": model_warnings(size, have)}

    @r.post("/settings/api/llm/download")
    async def llm_download(request: Request):
        """プロファイルの既定モデル、または手入力の「リポジトリ + ファイル名」のダウンロード"""
        guard_write(request)
        b = await request.json()
        repo, file = b.get("repo", ""), b.get("file", "")
        if not hf_hub.REPO_RE.match(repo) or not re.fullmatch(r"[\w.\-/]+\.gguf", file):
            raise HTTPException(400, "リポジトリまたはファイル名が不正です。")
        if b.get("confirmed") is not True:
            raise HTTPException(400, "ダウンロードの確認が必要です。")
        is_profile = any(p["model"]["repo"] == repo and p["model"]["file"] == file for p in profiles.PROFILES.values())
        entry = {"path": file}
        try:
            found = await asyncio.get_running_loop().run_in_executor(None, hf_hub.list_files, repo, ss.hf_token(ROOT))
            entry = next((f for f in found if f["path"] == file), entry)
        except hf_hub.HFError:
            pass    # サイズと SHA256 が分からなくても取得はできる（hf download に任せる）
        with _download_lock:
            if DOWNLOAD.get("status") == "running":
                raise HTTPException(409, "ダウンロード中です。")
            _start_download(repo, [entry], layout="flat" if is_profile else "repo")
        return {"ok": True}

    @r.get("/settings/api/llm/download/status")
    async def llm_download_status():
        return dict(DOWNLOAD)

    @r.post("/settings/api/llm/download/cancel")
    async def llm_download_cancel(request: Request):
        guard_write(request)
        if DOWNLOAD.get("status") != "running":
            raise HTTPException(400, "ダウンロード中ではありません。")
        if _job:
            _job.cancel()
        return {"ok": True}

    # ---- Hugging Face のトークン ----
    @r.post("/settings/api/hf/token")
    async def hf_token_save(request: Request):
        guard_write(request)
        b = await request.json()
        try:
            ss.update_settings({"hf": {"token": b.get("token", "")}}, ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"token_set": bool(ss.load_settings(ROOT)["hf"]["token"])}

    @r.delete("/settings/api/hf/token")
    async def hf_token_delete(request: Request):
        guard_write(request)
        ss.update_settings({"hf": {"clear_token": True}}, ROOT)
        return {"token_set": False}

    @r.post("/settings/api/hf/whoami")
    async def hf_whoami(request: Request):
        """トークンの確認（https://huggingface.co/api/whoami-v2 だけを呼ぶ）。body に token があればそれを、なければ保存済みのものを調べる"""
        guard_write(request)
        b = await request.json()
        tok = (b.get("token") or "").strip()
        if not tok or set(tok) <= {"●", "*"}:
            tok = ss.load_settings(ROOT)["hf"].get("token") or ""
        if not tok:
            raise HTTPException(400, "トークンが登録されていません。")
        return await asyncio.get_running_loop().run_in_executor(None, hf_hub.whoami, tok)

    # ---- モデルブラウザ（Hugging Face の GGUF 一覧から選ぶ） ----
    def browse_token() -> str:
        tok = ss.load_settings(ROOT)["hf"].get("token") or ""
        if not tok and not dev_browse_without_token():
            raise HTTPException(403, "Hugging Face のトークンを登録すると、一覧から選べます。")
        return tok

    def hf_http(e: hf_hub.HFError):
        raise HTTPException({"invalid_token": 401, "gated": 403, "not_found": 404, "rate_limit": 429}.get(e.kind, 502), e.message)

    @r.get("/settings/api/hf/limits")
    async def hf_limits(profile: str = ""):
        """プロファイルごとのサイズの下限・上限（このPCの検出値で補正したもの）"""
        out = {}
        for pid in profiles.PROFILE_ORDER:
            out[pid] = range_for(pid)
        return {"limits": out, "current": profile if profile in profiles.PROFILES else current_profile_id(), "hardware": hardware(),
                "ja_families": [f["label"] for f in profiles.JA_FAMILIES]}

    @r.post("/settings/api/hf/search")
    async def hf_search(request: Request):
        guard_write(request)
        b = await request.json()
        tok = browse_token()
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None, lambda: hf_hub.search(str(b.get("q", ""))[:100], b.get("sort", "downloads"), int(b.get("page") or 0), 12, tok,
                                            bool(b.get("ja")), profiles.JA_FAMILIES))
        except hf_hub.HFError as e:
            hf_http(e)

    @r.post("/settings/api/hf/files")
    async def hf_files(request: Request):
        """リポジトリの GGUF の一覧。量子化の種類・サイズ（分割は合計）・範囲との比較・注意を付ける"""
        guard_write(request)
        b = await request.json()
        repo = str(b.get("repo", ""))
        if not hf_hub.REPO_RE.match(repo):
            raise HTTPException(400, "リポジトリ名が不正です。")
        profile = b.get("profile") if b.get("profile") in profiles.PROFILES else current_profile_id()
        tok = browse_token()
        try:
            return await asyncio.get_running_loop().run_in_executor(None, lambda: model_picker.inspect_repo(repo, tok, range_for(profile), install_mode(), ROOT))
        except hf_hub.HFError as e:
            hf_http(e)

    @r.post("/settings/api/llm/browse/download")
    async def browse_download(request: Request):
        """モデルブラウザで選んだモデルのダウンロード。範囲・空き容量はここでも検査する（画面の灰色表示に頼らない）"""
        guard_write(request)
        b = await request.json()
        repo, key = str(b.get("repo", "")), str(b.get("key", ""))
        if not hf_hub.REPO_RE.match(repo):
            raise HTTPException(400, "リポジトリ名が不正です。")
        if b.get("confirmed") is not True:
            raise HTTPException(400, "ダウンロードの確認が必要です。")
        profile = b.get("profile") if b.get("profile") in profiles.PROFILES else current_profile_id()
        tok = browse_token()
        loop = asyncio.get_running_loop()
        try:
            files = await loop.run_in_executor(None, hf_hub.list_files, repo, tok)
        except hf_hub.HFError as e:
            hf_http(e)
        groups, _ = hf_hub.group_gguf(files)
        g = next((x for x in groups if x["key"] == key), None)
        if g is None or not g["complete"]:
            raise HTTPException(404, "そのファイルは、リポジトリに見つかりませんでした。")
        rng = range_for(profile)
        a = profiles.assess_model(rng, g["size"] / profiles.GIB)
        if a["status"] != "ok":
            raise HTTPException(400, a["reasons"][0] if a["reasons"] else "このモデルは選べません。")
        local_dir = ROOT / "models" / repo.replace("/", "--")
        by_path = {f["path"]: f for f in files}
        items = [by_path[p] for p in g["files"]]
        need = max(0, g["size"] - hf_dl.done_bytes(local_dir, items)) / profiles.GIB
        free = hardware()["disk_free_gib"]
        if free < need + profiles.DISK_MARGIN_GIB:
            raise HTTPException(400, f"容量が足りません: ダウンロードに約 {need:.1f}GiB 必要ですが、空きは {free:.1f}GiB です。")
        with _download_lock:
            if DOWNLOAD.get("status") == "running":
                raise HTTPException(409, "ダウンロード中です。")
            _start_download(repo, items, layout="repo", extra={"browse": True, "key": key})
        return {"ok": True}

    @r.post("/settings/api/llm/browse/activate")
    async def browse_activate(request: Request):
        """ダウンロード済みのモデルに切り替えて、llama-server を再起動する（切り替え前の設定を previous に残す）"""
        guard_write(request)
        b = await request.json()
        repo = str(b.get("repo", ""))
        files = b.get("files")
        if not hf_hub.REPO_RE.match(repo) or not isinstance(files, list) or not files or not all(isinstance(f, str) and re.fullmatch(r"[\w.\-/ ]+\.gguf", f) and ".." not in f for f in files):
            raise HTTPException(400, "リポジトリまたはファイル名が不正です。")
        d = ROOT / "models" / repo.replace("/", "--")
        paths = [d / f for f in sorted(files)]
        if not all(p.is_file() for p in paths):
            raise HTTPException(404, "ダウンロード済みのファイルが見つかりません。")
        size = sum(p.stat().st_size for p in paths)
        meta = local_gguf_meta(paths[0])
        kind = "dense"
        layers = 0
        if meta and meta.get("block_count") is not None:
            kind = "moe" if (meta.get("expert_count") or 0) > 1 else "dense"
            layers = (meta.get("block_count") or 0) if kind == "moe" else 0
        elif hf_hub.guess_moe_from_name(repo):
            kind = "moe"
        profile = b.get("profile") if b.get("profile") in profiles.PROFILES else current_profile_id()
        a = profiles.assess_model(range_for(profile), size / profiles.GIB, kind, layers, install_mode())
        if a["status"] != "ok":
            raise HTTPException(400, a["reasons"][0])
        s = ss.load_settings(ROOT)
        llm = s["llm"]
        patch = {"llm": {"mode": "bundled", "profile": "custom",
                         "custom": {"source": "hf", "repo": repo, "file": sorted(files)[0], "path": "", "files": sorted(files),
                                    "size_bytes": size, "kind": kind, "moe_layers": layers}}}
        already = llm["mode"] == "bundled" and llm.get("profile") == "custom" and llm["custom"].get("repo") == repo and llm["custom"].get("file") == sorted(files)[0]
        if not already:
            patch["llm"]["previous"] = {"mode": llm["mode"], "profile": llm.get("profile", ""), "custom": llm["custom"], "external": {"preset": llm["external"].get("preset", ""), "base_url": llm["external"].get("base_url", "")}}
        try:
            ss.update_settings(patch, ROOT)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e))
        res = ss.resolve_llm(cfg(), ss.load_settings(ROOT), ROOT)
        spawn_detached([str(ROOT / "app" / ".venv" / "Scripts" / "python.exe"), str(ROOT / "ctl.py"), "restart", "all" if llm["mode"] == "external" else "llm"])
        return {"ok": True, "kind": kind, "moe_layers": layers, "ctx": res["ctx"], "args": res["extra_args"], "fit_target_mib": res["fit_target_mib"]}

    @r.post("/settings/api/llm/revert")
    async def llm_revert(request: Request):
        """モデルブラウザで切り替える前の設定に戻して、llama-server を再起動する"""
        guard_write(request)
        s = ss.load_settings(ROOT)
        prev = s["llm"].get("previous")
        if not prev:
            raise HTTPException(400, "戻す先の設定がありません。")
        patch = {"llm": {"mode": prev.get("mode") or "bundled", "profile": prev.get("profile", ""), "custom": prev.get("custom") or {}, "previous": None}}
        try:
            ss.update_settings(patch, ROOT)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e))
        spawn_detached([str(ROOT / "app" / ".venv" / "Scripts" / "python.exe"), str(ROOT / "ctl.py"), "restart", "all" if prev.get("mode") == "external" else "llm"])
        return {"ok": True}

    @r.get("/settings/api/llm/loaded")
    async def llm_loaded():
        """いま llama-server が読み込んでいるモデルのファイル名（/props の model_path）。切り替えの完了待ちに使う"""
        base = f"http://127.0.0.1:{cfg()['ports']['llm']}"
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                pr = await client.get(base + "/props")
            path = pr.json().get("model_path") or ""
        except Exception:
            path = ""
        return {"file": Path(path.replace("\\", "/")).name if path else ""}

    @r.get("/settings/api/llm/downloaded")
    async def llm_downloaded():
        return {"items": downloaded_models(), "disk_free_gib": hardware()["disk_free_gib"]}

    @r.post("/settings/api/llm/downloaded/delete")
    async def llm_downloaded_delete(request: Request):
        guard_write(request)
        b = await request.json()
        rel = str(b.get("path", ""))
        base = (ROOT / "models").resolve()
        target = (base / rel).resolve()
        partial = target.name.endswith((".incomplete", ".koemado-part"))
        if base not in target.parents or not (target.suffix.lower() == ".gguf" or partial) or not target.is_file():
            raise HTTPException(400, "削除できるのは、models フォルダの中の .gguf と、ダウンロードの途中ファイルだけです。")
        if target in models_in_use():
            raise HTTPException(400, "いま使っているモデルは削除できません。先に別のモデルに切り替えてください。")
        if DOWNLOAD.get("status") == "running":
            raise HTTPException(400, "ダウンロード中は削除できません。")
        size = target.stat().st_size
        target.unlink()
        if target.parent != base and not any(target.parent.iterdir()):
            target.parent.rmdir()
        return {"ok": True, "freed_gib": size / profiles.GIB}

    @r.post("/settings/api/llm/models")
    async def llm_models(request: Request):
        """外部サーバーの /v1/models から、使えるモデル名の候補を取る"""
        guard_write(request)
        b = await request.json()
        url, key = b.get("base_url", "").rstrip("/"), b.get("api_key") or ss.load_settings(ROOT)["llm"]["external"].get("api_key") or ""
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "base_url が不正です。")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(url + "/models", headers={"Authorization": f"Bearer {key}"} if key else {})
            resp.raise_for_status()
            ids = [m.get("id") for m in resp.json().get("data", []) if m.get("id")]
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"モデル一覧を取得できませんでした（{type(e).__name__}）。モデル名は手入力してください。")
        return {"models": ids}

    @r.post("/settings/api/llm/test")
    async def llm_test(request: Request):
        """接続テスト: /models、短い chat、思考の混入、ツール呼び出し"""
        guard_write(request)
        b = await request.json()
        s = ss.load_settings(ROOT)
        ext = s["llm"]["external"]
        if b.get("mode", s["llm"]["mode"]) == "bundled":
            res = ss.resolve_llm(cfg(), s, ROOT)
            base, key, model = res["base_url"], "", res["model"]
            effort, extra = res["reasoning_effort"], res["extra_body"]
        else:
            base = (b.get("base_url") or ext["base_url"]).rstrip("/")
            key = b.get("api_key") or ext.get("api_key") or ""
            model = b.get("model") if b.get("model") is not None else ext["model"]
            reasoning = b.get("reasoning") or ext["reasoning"]
            effort, tmpl = {"effort": ("none", False), "template": (None, True), "both": ("none", True), "none": (None, False)}[reasoning]
            extra = {"chat_template_kwargs": {"enable_thinking": False}} if tmpl else None
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        temperature = float(b.get("temperature", s["llm"]["temperature"]))
        report = {"base_url": base, "steps": []}

        def step(name, ok, detail, ms=None):
            report["steps"].append({"name": name, "ok": ok, "detail": detail, "ms": ms})

        async with httpx.AsyncClient(timeout=120) as client:
            t = time.perf_counter()
            try:
                resp = await client.get(base + "/models", headers=headers)
                resp.raise_for_status()
                ids = [m.get("id") for m in resp.json().get("data", [])]
                step("接続（/v1/models）", True, f"モデル {len(ids)} 件: " + ", ".join(ids[:5]), int((time.perf_counter() - t) * 1000))
                if not model and ids:
                    model = ids[0]
                if b.get("mode", s["llm"]["mode"]) == "bundled":
                    try:
                        pr = await client.get(base.rsplit("/v1", 1)[0] + "/props")
                        step("読み込まれているモデル", True, Path((pr.json().get("model_path") or "?").replace("\\", "/")).name)
                    except Exception:
                        pass
            except Exception as e:  # noqa: BLE001
                step("接続（/v1/models）", False, f"{type(e).__name__}: {e}"[:200])
                return report

            body = {"model": model, "messages": [{"role": "user", "content": "短く挨拶してください。"}], "temperature": temperature, "max_tokens": 300}
            if effort:
                body["reasoning_effort"] = effort
            if extra:
                body.update(extra)
            t = time.perf_counter()
            try:
                resp = await client.post(base + "/chat/completions", json=body, headers=headers)
                ms = int((time.perf_counter() - t) * 1000)
                resp.raise_for_status()
                msg = resp.json()["choices"][0]["message"]
                content = (msg.get("content") or "").strip()
                reasoning_text = msg.get("reasoning_content") or msg.get("reasoning") or ""
                leaked = bool(reasoning_text) or bool(re.search(r"<think>|</think>|<\|channel\|>|^\s*\*\s*User", content))
                step("短い応答（chat/completions）", bool(content), f"「{content[:60]}」", ms)
                step("思考が混ざっていないか", not leaked,
                     "思考は出ていません。" if not leaked else "思考らしい出力があります。『思考を止める方法』を変えてみてください。")
            except Exception as e:  # noqa: BLE001
                detail = f"{type(e).__name__}: {e}"
                if isinstance(e, httpx.HTTPStatusError):
                    detail = f"HTTP {e.response.status_code}: {e.response.text[:200]}"
                step("短い応答（chat/completions）", False, detail[:300])
                return report

            tool_body = {
                "model": model, "temperature": 0, "max_tokens": 200,
                "messages": [{"role": "user", "content": "東京の今日の天気を get_weather で調べてください。"}],
                "tools": [{"type": "function", "function": {"name": "get_weather", "description": "天気を調べる",
                           "parameters": {"type": "object", "properties": {"location": {"type": "string"}}, "required": ["location"]}}}],
            }
            if effort:
                tool_body["reasoning_effort"] = effort
            if extra:
                tool_body.update(extra)
            t = time.perf_counter()
            try:
                resp = await client.post(base + "/chat/completions", json=tool_body, headers=headers)
                ms = int((time.perf_counter() - t) * 1000)
                resp.raise_for_status()
                calls = resp.json()["choices"][0]["message"].get("tool_calls") or []
                step("ツール呼び出し", bool(calls), (f"{calls[0]['function']['name']}({calls[0]['function']['arguments'][:60]}) が呼ばれました。" if calls
                     else "ツールが呼ばれませんでした。天気や記憶のツールが使えない可能性があります（モデルか、サーバーの tool calling 設定を確認）。"), ms)
            except Exception as e:  # noqa: BLE001
                step("ツール呼び出し", False, f"{type(e).__name__}: {e}"[:300])
            if (b.get("vision") if b.get("vision") is not None else s["llm"].get("vision", {}).get("enabled")):
                # /props（llama.cpp 系・Strata）に modalities.vision があれば、サーバー側の対応状況も表示する
                try:
                    pr = await client.get(base.rsplit("/v1", 1)[0] + "/props", headers=headers)
                    mv = (pr.json().get("modalities") or {}).get("vision")
                    if mv is not None:
                        step("サーバーの画像対応（/props）", bool(mv), "サーバー側で画像認識が有効です。" if mv else "サーバー側で画像認識が無効です（Strata は --vision で再セットアップ、llama-server は --mmproj が必要）。")
                except Exception:
                    pass
                img = base64.b64encode(_red_png()).decode()
                vbody = {"model": model, "temperature": 0, "max_tokens": 80,
                         "messages": [{"role": "user", "content": [
                             {"type": "image_url", "image_url": {"url": "data:image/png;base64," + img}},
                             {"type": "text", "text": "この画像は何色ですか？一言で答えてください。"}]}]}
                if effort:
                    vbody["reasoning_effort"] = effort
                if extra:
                    vbody.update(extra)
                t = time.perf_counter()
                try:
                    resp = await client.post(base + "/chat/completions", json=vbody, headers=headers)
                    ms = int((time.perf_counter() - t) * 1000)
                    resp.raise_for_status()
                    ans = (resp.json()["choices"][0]["message"].get("content") or "").strip()
                    step("画像認識（赤い小さな画像を送信）", bool(ans), f"「{ans[:60]}」" + ("" if re.search("赤|red|レッド", ans, re.I) else "（色の答えが想定と違います。画像が見えていない可能性があります）"), ms)
                except Exception as e:  # noqa: BLE001
                    detail = f"{type(e).__name__}: {e}"
                    if isinstance(e, httpx.HTTPStatusError):
                        detail = f"HTTP {e.response.status_code}: {e.response.text[:200]}"
                    step("画像認識（赤い小さな画像を送信）", False, detail[:300])
            if ext.get("preset") == "strata" or b.get("preset") == "strata":
                step("ESP（拒否の抑制）", True,
                     f"リクエストに experimental_speed_projection: {str(bool(s['llm'].get('esp', {}).get('enabled'))).lower()} を付けて送っています。"
                     "ベクトルを読み込んで起動した Strata でのみ効きます。効いているかは /props などに出ないため、画面からは判別できません。")
        return report

    # ---- キャラクター ----
    @r.get("/settings/api/characters/{cid}")
    async def get_character(cid: str):
        if not ss.valid_char_id(cid):
            raise HTTPException(400, "ID が不正です。")
        try:
            data = ss.load_character(cid, ROOT)
        except FileNotFoundError:
            raise HTTPException(404, "キャラクターが見つかりません。")
        folder = ss.characters_dir(ROOT) / cid
        data["images"] = sorted(f.stem for f in folder.glob("image*.png"))
        data["mouth"] = mouth_status(cid)
        return data

    @r.put("/settings/api/characters/{cid}")
    async def put_character(cid: str, request: Request):
        guard_write(request)
        body = await request.json()
        try:
            ss.save_character(cid, body, ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "id": cid}

    @r.delete("/settings/api/characters/{cid}")
    async def delete_character(cid: str, request: Request):
        guard_write(request)
        if not ss.valid_char_id(cid):
            raise HTTPException(400, "ID が不正です。")
        if cid == ss.load_settings(ROOT).get("character"):
            raise HTTPException(400, "使用中のキャラクターは削除できません。先に別のキャラクターに切り替えてください。")
        shutil.rmtree(ss.characters_dir(ROOT) / cid, ignore_errors=True)
        return {"ok": True}

    @r.post("/settings/api/characters/{cid}/image")
    async def upload_image(cid: str, request: Request, file: UploadFile = File(...), state: str = Form("")):
        guard_write(request)
        if not ss.valid_char_id(cid) or not (ss.characters_dir(ROOT) / cid).exists():
            raise HTTPException(404, "キャラクターが見つかりません。")
        if state and state not in EXPRESSIONS:
            raise HTTPException(400, "表情の名前が不正です。")
        data = await file.read()
        if len(data) > MAX_IMAGE:
            raise HTTPException(400, "画像が大きすぎます（10MB まで）。")
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(400, "PNG 画像だけアップロードできます（透過 PNG がおすすめです）。")
        name = f"image_{state}.png" if state else "image.png"
        (ss.characters_dir(ROOT) / cid / name).write_bytes(data)
        return {"ok": True, "file": name}

    @r.delete("/settings/api/characters/{cid}/image")
    async def delete_image(cid: str, request: Request, state: str = ""):
        guard_write(request)
        if not ss.valid_char_id(cid) or (state and state not in EXPRESSIONS):
            raise HTTPException(400, "不正です。")
        (ss.characters_dir(ROOT) / cid / (f"image_{state}.png" if state else "image.png")).unlink(missing_ok=True)
        return {"ok": True}

    # ---- ツール（Web 検索・MCP・スキル・外部エージェント） ----
    def _mcp_view() -> dict:
        try:
            cfgs = ts.load_mcp(ROOT)["mcpServers"]
            err = ""
        except ValueError as e:
            cfgs, err = {}, str(e)
        status = RUNTIME["mcp_status"]
        servers = []
        for name, c in cfgs.items():
            st = status.get(name)
            if st is None:
                st = {"state": "disabled" if not c.get("enabled", True) else "pending", "tools": [], "error": ""}
            servers.append({"name": name, "kind": "stdio" if c.get("command") else "http", "enabled": c.get("enabled", True),
                            "allowed_tools": c.get("allowed_tools"), "summary": (c.get("command") or c.get("url")), **st})
        return {"servers": servers, "config_error": err or RUNTIME.get("mcp_config_error", ""),
                "json": json.dumps(ts.mask_secrets({"mcpServers": cfgs}), ensure_ascii=False, indent=2)}

    @r.get("/settings/api/tools")
    async def tools_state():
        s = ss.load_settings(ROOT)
        return {
            "settings": ss.masked(s)["tools"],
            "llm_tools": ss.resolve_llm(cfg(), s, ROOT)["tools"],
            "agent_kinds": ss.AGENT_KINDS,
            "mcp": _mcp_view(),
            "skills": ts.list_skills(ROOT, s["tools"]["skills_disabled"]),
            "running": {"tools": RUNTIME["tools"], "skills": RUNTIME["skills"]},
            "node": bool(shutil.which("node") and shutil.which("npx")),
        }

    @r.put("/settings/api/mcp")
    async def put_mcp(request: Request):
        """JSON 全体を保存する。伏せ字（●●●●）の値は、保存済みの値に戻す"""
        guard_write(request)
        body = await request.json()
        raw = body.get("json")
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            data = ts.unmask_secrets(data, ROOT)
            ts.save_mcp(data, ROOT)
        except json.JSONDecodeError as e:
            raise HTTPException(400, f"JSON として読めません: {e}")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return _mcp_view()

    def _server_cfg(name: str) -> dict:
        try:
            return ts.load_mcp(ROOT)["mcpServers"][name]
        except (KeyError, ValueError):
            raise HTTPException(404, f"サーバー「{name}」が見つかりません。先に保存してください。")

    @r.put("/settings/api/mcp/servers/{name}")
    async def put_mcp_server(name: str, request: Request):
        """サーバー 1 件の追加・更新（enabled / allowed_tools の変更にも使う）"""
        guard_write(request)
        body = await request.json()
        try:
            data = ts.load_mcp(ROOT)
            data["mcpServers"][name] = ts.unmask_secrets({"mcpServers": {name: body}}, ROOT)["mcpServers"][name]
            ts.save_mcp(data, ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return _mcp_view()

    @r.delete("/settings/api/mcp/servers/{name}")
    async def delete_mcp_server(name: str, request: Request):
        guard_write(request)
        try:
            data = ts.load_mcp(ROOT)
            data["mcpServers"].pop(name, None)
            ts.save_mcp(data, ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return _mcp_view()

    @r.post("/settings/api/mcp/test/{name}")
    async def test_mcp(name: str, request: Request):
        """保存済みの設定でサーバーに接続し、ツール一覧を返す（一時的な接続。終わったら閉じる）"""
        guard_write(request)
        from mcp_manager import test_server
        c = _server_cfg(name)
        res = await test_server(name, c, ROOT)
        if res["ok"]:
            allowed = c.get("allowed_tools")
            for t in res["tools"]:
                t["allowed"] = allowed is None or t["name"] in allowed
        return res

    @r.post("/settings/api/agent/test")
    async def test_agent(request: Request):
        """外部エージェントの接続テスト: /health、/v1/models の順に確かめる（キーは画面に出さない）"""
        guard_write(request)
        b = await request.json()
        ag = ss.load_settings(ROOT)["tools"]["agent"]
        base = (b.get("base_url") or ag["base_url"]).rstrip("/")
        key = b.get("api_key") or ag.get("api_key") or ""
        if not base.startswith(("http://", "https://")):
            raise HTTPException(400, "base_url が不正です。")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        steps = []
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            root_url = base[:-3] if base.endswith("/v1") else base
            for name, url, hdr in (("/health", root_url + "/health", {}), ("/v1/models", base + "/models", headers)):
                try:
                    resp = await client.get(url, headers=hdr)
                    ok = resp.status_code == 200
                    detail = f"HTTP {resp.status_code}"
                    if ok and name == "/v1/models":
                        try:
                            detail = "モデル: " + ", ".join(m.get("id", "") for m in resp.json().get("data", [])[:5])
                        except Exception:
                            pass
                    if resp.status_code in (401, 403):
                        detail += "（API キーが違う、または未設定です）"
                    steps.append({"name": name, "ok": ok, "detail": detail})
                except Exception as e:  # noqa: BLE001
                    steps.append({"name": name, "ok": False, "detail": f"{type(e).__name__}（起動しているか、URL を確認してください）"})
        return {"ok": all(x["ok"] for x in steps), "steps": steps, "local": ss.is_local_url(base), "has_key": bool(key)}

    @r.get("/settings/api/skills/{name}")
    async def get_skill(name: str):
        try:
            return ts.read_skill(name, ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except FileNotFoundError:
            raise HTTPException(404, "スキルが見つかりません。")

    @r.put("/settings/api/skills/{name}")
    async def put_skill(name: str, request: Request):
        guard_write(request)
        b = await request.json()
        try:
            ts.save_skill(name, b.get("description", ""), b.get("body", ""), ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @r.delete("/settings/api/skills/{name}")
    async def delete_skill(name: str, request: Request):
        guard_write(request)
        try:
            ts.delete_skill(name, ROOT)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    # ---- 音声認識（STT）----
    def _stt_models_view() -> list[dict]:
        out = []
        for k, m in stt_engine.MODELS.items():
            out.append({"key": k, "label": m["label"], "short": m["short"], "size_bytes": m["size_bytes"], "present": stt_engine.model_present(ROOT, k),
                        "hint": m["hint"], "hint_kind": m.get("hint_kind"), "cer": m["cer"], "cer_set": m.get("cer_set", ""), "license": m["license"], "credit": m["credit"], "upstream": m["upstream"],
                        "repo": m["repo"], "file": m["file"], "vram_mib": stt_engine.STT_VRAM_MIB[k]})
        return out

    def _stt_state_sync() -> dict:
        c = cfg()
        s = ss.load_settings(ROOT)
        res = stt_engine.resolve(c, s, ROOT)
        vk_ok, vk_why = stt_engine.vulkan_loader_found()
        devs, devs_why = (stt_engine.devices(ROOT) if stt_engine.speechcpp_installed(ROOT) and vk_ok else (None, ""))
        try:
            char = ss.active_character(s, ROOT).get("name", "")
        except Exception:
            char = ""
        return {
            "settings": s["stt"],
            "effective": {"engine": res["engine"], "label": res["label"], "device": res["device"], "device_name": res["device_name"],
                          "model": res["model_key"], "fallback": res["fallback"]},
            "healthy": ctl.check_health(c, "stt"),
            "vulkan": {"ok": vk_ok, "why": vk_why},
            "speechcpp": {"installed": stt_engine.speechcpp_installed(ROOT), "version": stt_engine.SPEECHCPP["version"], "license": stt_engine.SPEECHCPP["license"],
                          "home": stt_engine.SPEECHCPP["home"]},
            "faster_whisper_installed": stt_engine.fw_installed(ROOT),
            "haas_ternary": {"installed": stt_engine.haas_installed(ROOT), "label": stt_engine.HAAS_TERNARY["label"], "short": stt_engine.HAAS_TERNARY["short"],
                             "cer": stt_engine.HAAS_TERNARY["cer"], "cer_set": stt_engine.HAAS_TERNARY["cer_set"], "license": stt_engine.HAAS_TERNARY["license"],
                             "credit": stt_engine.HAAS_TERNARY["credit"], "repo": stt_engine.HAAS_TERNARY["repo"], "upstream": stt_engine.HAAS_TERNARY["upstream"],
                             "size_bytes": sum(f["size"] for f in stt_engine.HAAS_TERNARY["files"])},
            "devices": devs, "devices_error": devs_why,
            "profile": c.get("profile"),
            "auto_device": {k: stt_engine.auto_device(c.get("profile"), k) for k in stt_engine.MODELS},
            "models": _stt_models_view(),
            "prompt_preview": stt_engine.build_prompt(char, s["stt"].get("hints", "")),
            "keywords_preview": stt_engine.hint_preview("keywords", char, s["stt"].get("hints", "")),
            "character": char,
            "disk_free_gib": hardware()["disk_free_gib"],
        }

    @r.get("/settings/api/stt")
    async def stt_state():
        return await asyncio.get_running_loop().run_in_executor(None, _stt_state_sync)

    @r.post("/settings/api/stt/apply")
    async def stt_apply(request: Request):
        """音声認識の設定を保存する。モデルが未取得なら保存せず need_download を返す（確認のうえ /stt/download で取得してから、もう一度呼ぶ）。
        エンジン・モデル・デバイスが変わったときは STT を再起動する（LLM の余白が変わるときは LLM も。hints だけの変更は再起動しない）"""
        guard_write(request)
        b = await request.json()
        cur = ss.load_settings(ROOT)["stt"]
        new = {"engine": str(b.get("engine", cur["engine"])), "model": str(b.get("model", cur["model"])),
               "device": str(b.get("device", cur["device"])), "hints": str(b.get("hints", cur["hints"]))}
        if new["engine"] not in stt_engine.ENGINES or new["model"] not in stt_engine.MODELS or new["device"] not in stt_engine.DEVICES:
            raise HTTPException(400, "エンジン・モデル・デバイスの指定が不正です。")
        loop = asyncio.get_running_loop()
        if new["engine"] == "faster-whisper":
            if not stt_engine.fw_installed(ROOT):
                raise HTTPException(400, "faster-whisper が導入されていません。setup.bat --stt both を実行すると追加できます。")
        elif new["engine"] == "haas-ternary":
            if not stt_engine.haas_installed(ROOT):
                raise HTTPException(400, "Haas-ja Ternary が導入されていません。setup.bat --stt-haas-ternary を実行すると追加できます（PyTorch の CPU 版を含めて約 0.9GB）。")
        else:
            ok, why = stt_engine.speechcpp_usable(ROOT)
            if not ok:
                if new["engine"] == "speechcpp" or not stt_engine.fw_installed(ROOT):
                    raise HTTPException(400, why)
            elif not stt_engine.model_present(ROOT, new["model"]):
                m = stt_engine.MODELS[new["model"]]
                return {"ok": False, "need_download": {"model": new["model"], "label": m["label"], "size_bytes": m["size_bytes"], "file": m["file"], "license": m["license"],
                                                      "free_gib": hardware()["disk_free_gib"]}}
        try:
            ss.update_settings({"stt": new}, ROOT)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e))
        changed = any(new[k] != cur[k] for k in ("engine", "model", "device"))
        # LLM が fit モードのとき、--fit-target の余白は GPU に載せた STT の分も含めて llama-server の起動時に決まる。余白が変わるなら LLM も再起動する
        llm_too = False
        if changed:
            def stt_margin(settings: dict) -> int:
                r = stt_engine.resolve(cfg(), settings, ROOT, probe=False)
                return stt_engine.STT_VRAM_MIB.get(r["model_key"], 0) if r["engine"] == "speechcpp" and r["device"] == "gpu" else 0
            try:
                after = ss.load_settings(ROOT)
                if ss.resolve_llm(cfg(), after, ROOT).get("fit_target_mib"):
                    llm_too = stt_margin({**after, "stt": cur}) != stt_margin(after)
            except Exception:
                llm_too = False
            spawn_detached([str(ROOT / "app" / ".venv" / "Scripts" / "python.exe"), str(ROOT / "ctl.py"), "restart", "llm,stt" if llm_too else "stt"])
        return {"ok": True, "restarting": changed, "llm_restarting": llm_too}

    @r.post("/settings/api/stt/download")
    async def stt_download(request: Request):
        guard_write(request)
        b = await request.json()
        key = str(b.get("model", ""))
        if key not in stt_engine.MODELS:
            raise HTTPException(400, "モデルの指定が不正です。")
        if not b.get("confirmed"):
            raise HTTPException(400, "確認が必要です。")
        m = stt_engine.MODELS[key]
        need = max(0, m["size_bytes"] - (stt_engine.model_path(ROOT, key).stat().st_size if stt_engine.model_path(ROOT, key).exists() else 0)) / profiles.GIB
        if hardware()["disk_free_gib"] < need + profiles.DISK_MARGIN_GIB:
            raise HTTPException(400, f"容量が足りません: ダウンロードに約 {need:.1f}GiB 必要ですが、空きは {hardware()['disk_free_gib']:.1f}GiB です。")
        global _stt_job
        with _stt_lock:
            if STT_DL.get("status") == "running":
                raise HTTPException(409, "ダウンロード中です。")
            STT_DL.clear()
            STT_DL.update(status="running", model=key, file=m["file"], done=0, total=m["size_bytes"], started=time.time(), speed=0, message="")
            inner: dict = {}
            _stt_job = hf_dl.Job(ROOT, m["repo"], [{"path": m["file"], "size": m["size_bytes"], "sha256": m["sha256"]}], stt_engine.models_dir(ROOT),
                                 ss.hf_token(ROOT), status=inner, log=lambda line: print(line, flush=True), flags=hf_dl.CREATE_NO_WINDOW, revision=m["revision"])

            def work(job=_stt_job, key=key, m=m, inner=inner):
                t = threading.Thread(target=job.run, daemon=True)
                t.start()
                while t.is_alive():       # 進捗を見せる。完了（done）は、SHA-256 の検証が済むまで見せない
                    time.sleep(0.5)
                    STT_DL.update({k: v for k, v in inner.items() if k != "status"})
                STT_DL.update(inner)
                if inner.get("status") != "done":
                    return
                STT_DL.update(status="running", message="SHA-256 を検証しています…")
                p = stt_engine.model_path(ROOT, key)
                h = hashlib.sha256()
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(8 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != m["sha256"]:
                    p.unlink(missing_ok=True)
                    STT_DL.update(status="error", error="ダウンロードしたファイルの SHA-256 が一致しません（ファイルは削除しました）。もう一度試してください。", message="")
                else:
                    STT_DL.update(status="done", message="")
            threading.Thread(target=work, daemon=True).start()
        return {"ok": True}

    @r.get("/settings/api/stt/download/status")
    async def stt_download_status():
        return dict(STT_DL)

    @r.post("/settings/api/stt/download/cancel")
    async def stt_download_cancel(request: Request):
        guard_write(request)
        if STT_DL.get("status") != "running":
            raise HTTPException(400, "ダウンロード中ではありません。")
        if _stt_job:
            _stt_job.cancel()
        return {"ok": True}

    # ---- 音声合成（TTS）のエンジン・モデル ----
    def _tts_models_view() -> list[dict]:
        out = []
        for k, m in tts_engine.TTS_MODELS.items():
            f = tts_engine.model_file(k)
            out.append({"key": k, "label": m["label"], "short": m["short"], "size_bytes": f["size_bytes"], "file": f["file"], "present": tts_engine.model_present(ROOT, k),
                        "upstream": m["upstream"], "default_steps": m["default_steps"], "license": m["license"], "license_note": m.get("license_note", ""),
                        "credit": m["credit"], "note": m["note"], "voice_kind": m["voice_kind"], "speechcpp_only": m["speechcpp_only"], "vram_mib": m["vram_mib"],
                        "uses_steps": m["steps_setting"] is not None, "emotion": m["emotion"],
                        "repo": m["repo"]})
        return out

    def _tts_state_sync() -> dict:
        c = cfg()
        s = ss.load_settings(ROOT)
        res = tts_engine.resolve(c, s, ROOT)
        vk_ok, vk_why = stt_engine.vulkan_loader_found()
        return {
            "settings": {k: s["tts"].get(k) for k in ("engine", "model", "mf_steps", "num_steps", "seed", "speaker")},
            "effective": {"engine": res["engine"], "label": res["label"], "model": res["model_key"], "fallback": res["fallback"], "voice_kind": res["voice_kind"]},
            "healthy": ctl.check_health(c, "tts"),
            "vulkan": {"ok": vk_ok, "why": vk_why},
            "speechcpp_installed": stt_engine.speechcpp_installed(ROOT),
            "python_installed": tts_engine.python_installed(ROOT),
            "models": _tts_models_view(),
            "voice_formats": ["wav"] if res["engine"] == "speechcpp" else [e.lstrip(".") for e in ss.AUDIO_EXTS],
            "profile": c.get("profile"), "vram_gib": c["gpu"]["vram_mib"] / 1024,
            "disk_free_gib": hardware()["disk_free_gib"],
        }

    @r.get("/settings/api/tts")
    async def tts_state():
        return await asyncio.get_running_loop().run_in_executor(None, _tts_state_sync)

    @r.post("/settings/api/tts/apply")
    async def tts_apply(request: Request):
        """音声合成のエンジン・モデルを保存する。未取得のモデルなら保存せず need_download を返す。変わったときは TTS だけを再起動する"""
        guard_write(request)
        b = await request.json()
        cur = ss.load_settings(ROOT)["tts"]
        new = {"engine": str(b.get("engine", cur["engine"])), "model": str(b.get("model", cur["model"])), "mf_steps": int(b.get("mf_steps", cur["mf_steps"]))}
        if new["engine"] not in tts_engine.ENGINES or new["model"] not in tts_engine.TTS_MODELS:
            raise HTTPException(400, "エンジンかモデルの指定が不正です。")
        if new["engine"] == "python" and tts_engine.TTS_MODELS[new["model"]]["speechcpp_only"]:
            new["model"] = tts_engine.DEFAULT_MODEL      # Python 版は Irodori の Small 専用（モデルの選択は使わない）。speech.cpp 専用のモデルは、選ばれたままにしない
        if new["engine"] == "python":
            if not tts_engine.python_installed(ROOT):
                raise HTTPException(400, "Python 版の Irodori-TTS-Server が導入されていません。setup.bat --tts both を実行すると追加できます。")
        else:
            ok, why = stt_engine.speechcpp_usable(ROOT)
            if not ok:
                if new["engine"] == "speechcpp" or tts_engine.TTS_MODELS[new["model"]]["speechcpp_only"] or not tts_engine.python_installed(ROOT):
                    raise HTTPException(400, why + ("（このモデルは speech.cpp でしか動きません）" if tts_engine.TTS_MODELS[new["model"]]["speechcpp_only"] else ""))
            elif not tts_engine.speechcpp_new_enough(ROOT, new["model"])[0]:
                # 導入済みの speech.cpp が古く、このモデル（v5 PDD など）を動かせない。取得する前に止める
                raise HTTPException(400, tts_engine.speechcpp_new_enough(ROOT, new["model"])[1])
            elif not tts_engine.model_present(ROOT, new["model"]):
                m = tts_engine.TTS_MODELS[new["model"]]
                f = tts_engine.model_file(new["model"])
                return {"ok": False, "need_download": {"model": new["model"], "label": m["label"], "size_bytes": f["size_bytes"], "file": f["file"], "license": m["license"],
                                                      "license_note": m.get("license_note", ""), "vram_mib": m["vram_mib"], "free_gib": hardware()["disk_free_gib"]}}
        try:
            ss.update_settings({"tts": new}, ROOT)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e))
        changed = any(new[k] != cur[k] for k in ("engine", "model"))
        # LLM が fit モードのとき、--fit-target の余白は TTS の分も含めて llama-server の起動時に決まる。余白が変わるなら LLM も再起動する
        llm_too = False
        if changed:
            try:
                after = ss.load_settings(ROOT)
                if ss.resolve_llm(cfg(), after, ROOT).get("fit_target_mib"):
                    llm_too = tts_engine.vram_extra_mib(tts_engine.resolve(cfg(), {**after, "tts": cur}, ROOT)) !=                         tts_engine.vram_extra_mib(tts_engine.resolve(cfg(), after, ROOT))
            except Exception:
                llm_too = False
            spawn_detached([str(ROOT / "app" / ".venv" / "Scripts" / "python.exe"), str(ROOT / "ctl.py"), "restart", "llm,tts" if llm_too else "tts"])
        return {"ok": True, "restarting": changed, "llm_restarting": llm_too}

    @r.post("/settings/api/tts/download")
    async def tts_download(request: Request):
        guard_write(request)
        b = await request.json()
        key = str(b.get("model", ""))
        if key not in tts_engine.TTS_MODELS:
            raise HTTPException(400, "モデルの指定が不正です。")
        if not b.get("confirmed"):
            raise HTTPException(400, "確認が必要です。")
        m, f = tts_engine.TTS_MODELS[key], tts_engine.model_file(key)
        have = tts_engine.model_path(ROOT, key).stat().st_size if tts_engine.model_path(ROOT, key).exists() else 0
        need = max(0, f["size_bytes"] - have) / profiles.GIB
        if hardware()["disk_free_gib"] < need + profiles.DISK_MARGIN_GIB:
            raise HTTPException(400, f"容量が足りません: ダウンロードに約 {need:.1f}GiB 必要ですが、空きは {hardware()['disk_free_gib']:.1f}GiB です。")
        global _tts_job
        with _stt_lock:
            if TTS_DL.get("status") == "running":
                raise HTTPException(409, "ダウンロード中です。")
            TTS_DL.clear()
            TTS_DL.update(status="running", model=key, file=f["file"], done=0, total=f["size_bytes"], started=time.time(), speed=0, message="")
            inner: dict = {}
            _tts_job = hf_dl.Job(ROOT, m["repo"], [{"path": f["file"], "size": f["size_bytes"], "sha256": f["sha256"]}], tts_engine.models_dir(ROOT),
                                 ss.hf_token(ROOT), status=inner, log=lambda line: print(line, flush=True), flags=hf_dl.CREATE_NO_WINDOW, revision=m["revision"])

            def work(job=_tts_job, key=key, f=f, inner=inner):
                t = threading.Thread(target=job.run, daemon=True)
                t.start()
                while t.is_alive():
                    time.sleep(0.5)
                    TTS_DL.update({k: v for k, v in inner.items() if k != "status"})
                TTS_DL.update(inner)
                if inner.get("status") != "done":
                    return
                TTS_DL.update(status="running", message="SHA-256 を検証しています…")
                path = tts_engine.model_path(ROOT, key)
                h = hashlib.sha256()
                with open(path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(8 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != f["sha256"]:
                    path.unlink(missing_ok=True)
                    TTS_DL.update(status="error", error="ダウンロードしたファイルの SHA-256 が一致しません（ファイルは削除しました）。もう一度試してください。", message="")
                else:
                    TTS_DL.update(status="done", message="")
            threading.Thread(target=work, daemon=True).start()
        return {"ok": True}

    @r.get("/settings/api/tts/download/status")
    async def tts_download_status():
        return dict(TTS_DL)

    @r.post("/settings/api/tts/download/cancel")
    async def tts_download_cancel(request: Request):
        guard_write(request)
        if TTS_DL.get("status") != "running":
            raise HTTPException(400, "ダウンロード中ではありません。")
        if _tts_job:
            _tts_job.cancel()
        return {"ok": True}

    # ---- 再起動 ----
    @r.post("/settings/api/restart")
    async def restart(request: Request):
        guard_write(request)
        body = await request.json()
        target = body.get("target", "all")
        if target not in ("llm", "stt", "tts", "all"):
            raise HTTPException(400, "target は llm / stt / tts / all のどれかです。")
        py = str(ROOT / "app" / ".venv" / "Scripts" / "python.exe")
        spawn_detached([py, str(ROOT / "ctl.py"), "restart", target])
        return {"ok": True, "message": "再起動しています。完了まで数十秒〜数分かかります。"}

    # ---- 会話画面用（アバターの素材と動き） ----
    def _active_cid() -> str | None:
        try:
            return ss.active_character(ss.load_settings(ROOT), ROOT)["id"]
        except Exception:
            return None

    @r.get("/settings/api/avatar")
    async def avatar_info():
        """会話画面が、口の差分・表情画像・動きの量を知るため（有効なキャラクターのもの）"""
        s = ss.load_settings(ROOT)
        cid = _active_cid()
        folder = ss.characters_dir(ROOT) / cid if cid else None
        mouth = [sh for sh in ss.MOUTH_SHAPES if folder and (folder / "mouth" / f"{sh}.png").exists()]
        has_image = bool(folder and (folder / "image.png").exists())
        expr = [e for e in ss.EXPRESSION_NAMES if folder and (folder / f"image_{e}.png").exists()]
        return JSONResponse({"motion": s["avatar"]["motion"], "mouth": mouth, "has_image": has_image, "expressions": expr,
                             "eyes_closed": "eyes_closed" in expr, "character": cid}, headers={"Cache-Control": "no-store"})

    @r.get("/character-mouth/{shape}")
    async def character_mouth(shape: str):
        cid = _active_cid()
        if shape not in ss.MOUTH_SHAPES or not cid:
            raise HTTPException(404)
        f = ss.characters_dir(ROOT) / cid / "mouth" / f"{shape}.png"
        if not f.exists():
            raise HTTPException(404)
        return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-store"})

    @r.get("/settings/api/characters/{cid}/asset")
    async def character_asset(cid: str, kind: str = "face", name: str = ""):
        """設定画面のプレビュー用: キャラクターを問わず、顔画像（name = 空 / 表情名）と口の差分（name = 口の形）を返す"""
        if not ss.valid_char_id(cid):
            raise HTTPException(400, "ID が不正です。")
        folder = ss.characters_dir(ROOT) / cid
        if kind == "mouth" and name in ss.MOUTH_SHAPES:
            f = folder / "mouth" / f"{name}.png"
        elif kind == "face" and (name == "" or name in ss.EXPRESSION_NAMES):
            f = folder / (f"image_{name}.png" if name else "image.png")
        else:
            raise HTTPException(400, "指定が不正です。")
        if not f.exists():
            raise HTTPException(404)
        return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-store"})

    @r.post("/settings/api/characters/{cid}/mouth")
    async def upload_mouth(cid: str, request: Request, file: UploadFile = File(...), shape: str = Form(...)):
        guard_write(request)
        if not ss.valid_char_id(cid) or not (ss.characters_dir(ROOT) / cid).exists():
            raise HTTPException(404, "キャラクターが見つかりません。")
        if shape not in ss.MOUTH_SHAPES:
            raise HTTPException(400, "口の形は " + " / ".join(ss.MOUTH_SHAPES) + " のどれかです。")
        data = await file.read()
        if len(data) > MAX_IMAGE:
            raise HTTPException(400, "画像が大きすぎます（10MB まで）。")
        info = png_info(data)
        if info is None:
            raise HTTPException(400, "PNG 画像だけアップロードできます（口の部分だけを描いた透過 PNG）。")
        if info["w"] > 4096 or info["h"] > 4096:
            raise HTTPException(400, "画像が大きすぎます（4096px まで）。")
        d = ss.characters_dir(ROOT) / cid / "mouth"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{shape}.png").write_bytes(data)
        return {"ok": True, **mouth_status(cid)}

    @r.delete("/settings/api/characters/{cid}/mouth")
    async def delete_mouth(cid: str, request: Request, shape: str = ""):
        guard_write(request)
        if not ss.valid_char_id(cid) or (shape != "all" and shape not in ss.MOUTH_SHAPES):
            raise HTTPException(400, "不正です。")
        for sh in (ss.MOUTH_SHAPES if shape == "all" else [shape]):
            (ss.characters_dir(ROOT) / cid / "mouth" / f"{sh}.png").unlink(missing_ok=True)
        return {"ok": True, **mouth_status(cid)}

    # ---- 立ち絵 ----
    @r.get("/character-image/{state}")
    async def character_image(state: str):
        s = ss.load_settings(ROOT)
        try:
            cid = ss.active_character(s, ROOT)["id"]
        except Exception:
            cid = None
        headers = {"Cache-Control": "no-store"}
        if state not in EXPRESSIONS:
            raise HTTPException(404)
        if cid:
            folder = ss.characters_dir(ROOT) / cid
            for name in (f"image_{state}.png", "image.png"):
                if (folder / name).exists():
                    return FileResponse(folder / name, media_type="image/png", headers=headers)
        return FileResponse(Path(__file__).parent / "placeholder" / "silhouette.svg", media_type="image/svg+xml", headers=headers)

    return r
