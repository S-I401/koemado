"""speech.cpp の新しい版に、koemado を自動で上げるための道具（標準ライブラリのみ。GitHub Actions の speechcpp-update.yml が使う）。

  bump   最新（または --version）のリリースが、固定している版（stt_engine.SPEECHCPP）より新しければ、
         zip を SHA256SUMS で確かめてから <root>/stt/speechcpp に展開し、stt_engine.py・tts_engine.py・README.md・README.en.md の
         版・URL・SHA-256・サイズを書き換える。前の版の zip も取り、両方のカタログ（speech models --json）を <root>/catalog_*.json に残す
  check  <root> に入れた speech.cpp で、koemado が実際に使う形のまま動くかを、CPU で確かめる（GPU の無い CI でも動く）
           1. speech.exe の版が、固定した版と同じ
           2. koemado が固定している全モデル（TTS・STT）の repository・revision・ファイル名・サイズ・SHA-256 が、カタログと同じ
           3. 文を合成できる（Irodori v5 PDD 4 step の voice none + voice_caption、その声を --add-voice で渡した参照音声、既定の v4.1 Small）
           4. 合成した音声を haas-ja で文字に戻すと、元の文とほぼ同じ（CER が CER_MAX 以下）
         結果を Markdown で --report に書く。1 つでも落ちたら終了コード 1

新しいモデルへの対応（表に足す・送る項目を合わせる）はしない。前の版のカタログから増えたモデルは、報告に書くだけ。

  python -I tools/speechcpp_update.py bump --root <作業フォルダ> [--version 0.20.0 | --current] [--rewrite-only]
  python -I tools/speechcpp_update.py check --root <作業フォルダ> --report report.md
  python -I tools/speechcpp_update.py models-key        （試験に使うモデルのキャッシュのキー）
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import wave
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import stt_engine  # noqa: E402
import tts_engine  # noqa: E402
import voice_emotion  # noqa: E402

UPSTREAM = "nyosegawa/speech.cpp"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
UA = {"User-Agent": "koemado-speechcpp-update"}

# 合成と聞き取りの試験。数字や読みの揺れる言葉を避けた文（CER は記号と空白を除いて比べる）
TEST_TEXT = "これは音声合成の動作を確かめるための短い文章です。"
CER_MAX = 0.2                 # 元の文にいちばん近い部分の CER（元の文が読めているか）
CER_TOTAL_MAX = 0.5           # 全体の CER（前後に余計な言葉が付きすぎていないか。CPU の違いによる揺れを見て決め直す）
TTS_TEST_MODELS = ["irodori-tts-v5-pdd4", tts_engine.DEFAULT_MODEL]
STT_TEST_MODEL = "haas-ja"
CI_VOICE = "ci_voice"
SERVER_TIMEOUT = 900          # CPU でモデルを読み込んで warmup するまで待つ秒数


# ---------------------------------------------------------------- 共通 ----

def vtuple(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def http_get(url: str, timeout: int = 60) -> bytes:
    headers = dict(UA)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.read()


def download(url: str, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    tmp.replace(dest)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gh_output(**kv):
    """GitHub Actions のステップの出力（GITHUB_OUTPUT が無ければ表示だけ）"""
    out = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"{k}={v}")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"{k}={v}\n")


def release_urls(version: str) -> tuple[str, str, str]:
    asset = f"speech-{version}-windows-x64-vulkan.zip"
    base = f"https://github.com/{UPSTREAM}/releases/download/v{version}/"
    return asset, base + asset, base + "SHA256SUMS"


def parse_sums(text: str) -> dict:
    return {line.split()[-1].lstrip("*"): line.split()[0].lower() for line in text.splitlines() if len(line.split()) >= 2}


def fetch_release(version: str, dest_dir: Path | None, work: Path, pinned_sha: str | None = None) -> dict:
    """リリースの Windows 版 zip を取得し、SHA256SUMS（と、あれば固定した値）で確かめてから dest_dir に展開する。
    dest_dir が None なら展開しない（ファイルの一覧と大きさは zip の目次から読む。中のプログラムは動かさない）"""
    asset, url, sums_url = release_urls(version)
    sums = parse_sums(http_get(sums_url).decode("utf-8", "replace"))
    if asset not in sums:
        raise SystemExit(f"v{version} の SHA256SUMS に {asset} がありません（配布の形が変わった可能性があります）。")
    zpath = work / asset
    download(url, zpath)
    actual = sha256_file(zpath)
    if actual != sums[asset] or (pinned_sha and actual != pinned_sha):
        raise SystemExit(f"{asset} の SHA-256 が一致しません。取得: {actual} / SHA256SUMS: {sums[asset]} / 固定: {pinned_sha}")
    with zipfile.ZipFile(zpath) as z:
        entries = sorted((i for i in z.infolist() if not i.is_dir()), key=lambda i: i.filename)
        if "speech.exe" not in {i.filename for i in entries}:
            raise SystemExit(f"{asset} の中に speech.exe がありません（配布の形が変わった可能性があります）。")
        if dest_dir is not None:
            shutil.rmtree(dest_dir, ignore_errors=True)
            z.extractall(dest_dir)
    info = {"version": version, "asset": asset, "url": url, "sums_url": sums_url, "sha256": actual,
            "size_bytes": zpath.stat().st_size, "files": [i.filename for i in entries],
            "disk_total": sum(i.file_size for i in entries)}
    zpath.unlink()
    return info


def speech_run(exe: Path, *args, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run([str(exe), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, cwd=str(exe.parent), stdin=subprocess.DEVNULL)


def catalog(exe: Path) -> dict:
    r = speech_run(exe, "models", "--json")
    if r.returncode != 0:
        raise SystemExit(f"speech models --json が失敗しました（{r.returncode}）: {r.stderr.strip()[:500]}")
    return json.loads(r.stdout)


# ---------------------------------------------------------------- bump ----

def replace_once(text: str, old: str, new: str, where: str) -> str:
    n = text.count(old)
    if n != 1:
        raise SystemExit(f"{where}: 「{old}」が {n} か所あります（1 か所のはず）。書き方が変わったので、手で直してください。")
    return text.replace(old, new)


def sub_once(text: str, pattern: str, repl, where: str, flags=0) -> str:
    out, n = re.subn(pattern, repl, text, flags=flags)
    if n != 1:
        raise SystemExit(f"{where}: /{pattern}/ が {n} か所に当たりました（1 か所のはず）。書き方が変わったので、手で直してください。")
    return out


def edit_file(path: Path, fn):
    """改行コードを変えずに書き換える（*.py は LF に固定。Windows で write_text を使うと CRLF になる）"""
    raw = path.read_bytes().decode("utf-8")
    new = fn(raw)
    if new != raw:
        path.write_bytes(new.encode("utf-8"))


def disk_comment(info: dict) -> str:
    names = [f for f in info["files"]]
    ggml = [f for f in names if re.fullmatch(r"ggml[^/]*\.dll", f)]
    rest = [f for f in names if f not in ggml]
    parts = "・".join(rest) + (f" と、ggml-*.dll の {len(ggml)} 個" if ggml else "")
    return f"展開後（{parts}。{len(names)} ファイル、{info['disk_total']:,} バイト）の実測"


def rewrite_repo(old: dict, info: dict, repo: Path):
    o, n = old["version"], info["version"]
    osha8, nsha8 = old["sha256"][:8], info["sha256"][:8]
    mib = math.ceil(info["disk_total"] / (1024 * 1024))

    def stt(text: str) -> str:
        start = text.index("SPEECHCPP = {")
        end = text.index("\n}\n", start)
        block = text[start:end]
        block = block.replace(o, n)
        block = sub_once(block, r'"sha256": "[0-9a-f]{64}"', f'"sha256": "{info["sha256"]}"', "stt_engine.SPEECHCPP")
        block = sub_once(block, r'"size_bytes": \d+', f'"size_bytes": {info["size_bytes"]}', "stt_engine.SPEECHCPP")
        block = sub_once(block, r'"disk_bytes": [^\n]*', f'"disk_bytes": {mib} * 1024 * 1024,        # {disk_comment(info)}',
                         "stt_engine.SPEECHCPP")
        text = text[:start] + block + text[end:]
        return replace_once(text, f"speech.cpp の v{o} のカタログ", f"speech.cpp の v{n} のカタログ", "stt_engine.py")

    def tts(text: str) -> str:
        return replace_once(text, f"speech.cpp v{o} のカタログ", f"speech.cpp v{n} のカタログ", "tts_engine.py")

    mb = round(info["size_bytes"] / 1_000_000)

    def readme_ja(text: str) -> str:
        text = replace_once(text, f"speech.cpp v{o}（`speech-{o}-windows-x64-vulkan.zip`、SHA-256 `{osha8}…`）",
                            f"speech.cpp v{n}（`speech-{n}-windows-x64-vulkan.zip`、SHA-256 `{nsha8}…`）", "README.md")
        text = sub_once(text, re.escape(f"`speech-{o}-windows-x64-vulkan.zip`（約 ") + r"\d+MB）",
                        f"`speech-{n}-windows-x64-vulkan.zip`（約 {mb}MB）", "README.md")
        return replace_once(text, f"この版の `setup.bat` は v{o} を入れます", f"この版の `setup.bat` は v{n} を入れます", "README.md")

    def readme_en(text: str) -> str:
        text = replace_once(text, f"speech.cpp v{o} (`speech-{o}-windows-x64-vulkan.zip`, SHA-256 `{osha8}...`)",
                            f"speech.cpp v{n} (`speech-{n}-windows-x64-vulkan.zip`, SHA-256 `{nsha8}...`)", "README.en.md")
        text = sub_once(text, re.escape(f"`speech-{o}-windows-x64-vulkan.zip` (about ") + r"\d+ MB\)",
                        f"`speech-{n}-windows-x64-vulkan.zip` (about {mb} MB)", "README.en.md")
        return replace_once(text, f"this version's `setup.bat` installs v{o}", f"this version's `setup.bat` installs v{n}", "README.en.md")

    edit_file(repo / "stt_engine.py", stt)
    edit_file(repo / "tts_engine.py", tts)
    edit_file(repo / "README.md", readme_ja)
    edit_file(repo / "README.en.md", readme_en)
    for name in ("stt_engine.py", "README.md", "README.en.md"):
        left = (repo / name).read_bytes().decode("utf-8").count(f"speech-{o}-windows")
        if left:
            raise SystemExit(f"{name} に、前の版のファイル名（speech-{o}-windows…）が {left} か所残っています。")


def cmd_bump(a) -> int:
    root = Path(a.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    old = dict(stt_engine.SPEECHCPP)
    if a.current:
        # 今の版で確かめるだけ（PR の確認・手での確認）。固定した版を展開し、表記は書き換えない
        work = root / ".work"
        work.mkdir(exist_ok=True)
        fetch_release(old["version"], stt_engine.speech_dir(root), work, pinned_sha=old["sha256"])
        (stt_engine.speech_dir(root) / ".setup_ok").write_text(old["sha256"])
        shutil.rmtree(work, ignore_errors=True)
        print(f"固定している v{old['version']} を展開しました（書き換えはしません）")
        gh_output(version=old["version"], old_version=old["version"], updated="false")
        return 0
    want = (a.version or "").strip().lstrip("v")
    if want and not VERSION_RE.match(want):
        raise SystemExit(f"版の形が違います: {want!r}（例: 0.20.0）")
    if not want:
        rel = json.loads(http_get(f"https://api.github.com/repos/{UPSTREAM}/releases/latest"))
        want = str(rel.get("tag_name", "")).lstrip("v")
        if not VERSION_RE.match(want):
            raise SystemExit(f"最新のリリースの tag が想定と違います: {rel.get('tag_name')!r}")
    gh_output(version=want, old_version=old["version"])       # 途中で止まっても、Issue の題に版を書けるように先に出す
    if vtuple(want) <= vtuple(old["version"]):
        print(f"新しい版はありません（固定: v{old['version']}、対象: v{want}）")
        gh_output(updated="false")
        return 0
    work = root / ".work"
    work.mkdir(exist_ok=True)
    if a.rewrite_only:
        # マージする側（書き込みの権限がある）: zip を確かめて表記を書き換えるだけ。speech.exe は動かさない
        info = fetch_release(want, None, work)
        shutil.rmtree(work, ignore_errors=True)
        rewrite_repo(old, info, REPO_ROOT)
        print(f"v{old['version']} → v{want} に書き換えました（{len(info['files'])} ファイル、{info['disk_total']:,} バイト）")
        gh_output(updated="true")
        return 0
    print(f"v{old['version']} → v{want}")
    prev = fetch_release(old["version"], work / "speechcpp-old", work, pinned_sha=old["sha256"])
    (root / "catalog_old.json").write_text(json.dumps(catalog(work / "speechcpp-old" / "speech.exe"), ensure_ascii=False), encoding="utf-8")
    info = fetch_release(want, stt_engine.speech_dir(root), work)
    ver = speech_run(stt_engine.speech_exe(root), "--version").stdout.strip()
    print(f"展開しました: {ver}（{len(info['files'])} ファイル、{info['disk_total']:,} バイト）")
    (root / "catalog_new.json").write_text(json.dumps(catalog(stt_engine.speech_exe(root)), ensure_ascii=False), encoding="utf-8")
    (stt_engine.speech_dir(root) / ".setup_ok").write_text(info["sha256"])
    (root / "release.json").write_text(json.dumps({"old": old, "new": info}, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)
    rewrite_repo(old, info, REPO_ROOT)
    gh_output(updated="true")
    return 0


# ---------------------------------------------------------------- check ----

class Report:
    def __init__(self):
        self.rows: list[tuple[str, bool, str]] = []
        self.notes: list[str] = []

    def add(self, name: str, ok: bool, detail: str = ""):
        self.rows.append((name, ok, detail))
        print(f"[{'OK' if ok else 'NG'}] {name}  {detail}", flush=True)

    @property
    def ok(self) -> bool:
        return bool(self.rows) and all(ok for _, ok, _ in self.rows)

    def markdown(self, title: str) -> str:
        lines = [f"### {title}", "", "| 確かめたこと | 結果 | 内容 |", "|---|---|---|"]
        for name, ok, detail in self.rows:
            lines.append(f"| {name} | {'✅' if ok else '❌'} | {detail.replace('|', '／').replace(chr(10), ' ')} |")
        if self.notes:
            lines += [""] + self.notes
        return "\n".join(lines) + "\n"


def pinned_models() -> list[tuple[str, str, str, str, int, str]]:
    """(表, キー, repository, revision, ファイル名, サイズ, SHA-256)。koemado が固定している speech.cpp のモデルすべて"""
    out = []
    for key, m in tts_engine.TTS_MODELS.items():
        for f in m["files"].values():
            out.append(("TTS", key, m["repo"], m["revision"], f["file"], f["size_bytes"], f["sha256"]))
    for key, m in stt_engine.MODELS.items():
        out.append(("STT", key, m["repo"], m["revision"], m["file"], m["size_bytes"], m["sha256"]))
    return out


def check_catalog(cat: dict, rep: Report):
    by_repo = {m.get("repository"): m for m in cat.get("models", [])}
    bad = []
    for kind, key, repo, rev, file, size, sha in pinned_models():
        m = by_repo.get(repo)
        if not m:
            bad.append(f"{kind} {key}: カタログに {repo} がありません")
            continue
        if m.get("revision") != rev:
            bad.append(f"{kind} {key}: revision が {rev[:7]} から {str(m.get('revision'))[:7]} に変わりました")
            continue
        f = next((x for x in m.get("files", []) if x.get("file") == file), None)
        if not f:
            bad.append(f"{kind} {key}: カタログに {file} がありません")
        elif f.get("size") != size or str(f.get("sha256", "")).lower() != sha:
            bad.append(f"{kind} {key}: {file} のサイズか SHA-256 が変わりました")
    n = len(pinned_models())
    rep.add("固定しているモデルがカタログと同じ", not bad, "; ".join(dict.fromkeys(bad)) if bad else f"{n} ファイル（TTS・STT）すべて一致")


def new_models_note(root: Path, rep: Report):
    old_p, new_p = root / "catalog_old.json", root / "catalog_new.json"
    if not (old_p.is_file() and new_p.is_file()):
        return
    old = {m["name"] for m in json.loads(old_p.read_text(encoding="utf-8")).get("models", [])}
    new = json.loads(new_p.read_text(encoding="utf-8")).get("models", [])
    known = {repo for _, _, repo, *_ in pinned_models()}
    added = [m for m in new if m["name"] not in old and m.get("repository") not in known]
    removed = sorted(old - {m["name"] for m in new})
    if added:
        rep.notes.append("**この版のカタログに増えたモデル**（koemado では、まだ選べません。使うなら、表に足す作業が要ります）")
        rep.notes += [f"- `{m['name']}`（{m.get('task', '')}、`{m.get('repository', '')}`）" for m in added]
    if removed:
        rep.notes.append("**この版のカタログから消えたモデル**: " + "、".join(f"`{x}`" for x in removed))


def ensure_model(path: Path, repo: str, rev: str, size: int, sha: str):
    if path.is_file() and path.stat().st_size == size and sha256_file(path) == sha:
        return "キャッシュ"
    path.unlink(missing_ok=True)
    download(f"https://huggingface.co/{repo}/resolve/{rev}/{path.name}", path)
    got = sha256_file(path)
    if got != sha:
        path.unlink(missing_ok=True)
        raise SystemExit(f"{path.name} の SHA-256 が固定した値と違います: {got}")
    return "取得"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """speech serve を起動し、/v1/models が答えるまで待つ。ログは <root>/logs に残す"""

    def __init__(self, cmd: list[str], port: int, log: Path, ready: str):
        self.port, self.log = port, log
        log.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(log, "wb")
        t0 = time.time()
        self.proc = subprocess.Popen(cmd, stdout=self.fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(Path(cmd[0]).parent))
        url = f"http://127.0.0.1:{port}/v1/models"
        while time.time() - t0 < SERVER_TIMEOUT:
            if self.proc.poll() is not None:
                raise RuntimeError(f"speech serve が終了しました（{self.proc.returncode}）。ログ: {log.name}")
            try:
                if ready in http_get(url, timeout=5).decode("utf-8", "replace"):
                    self.load_s = time.time() - t0
                    return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(2)
        raise RuntimeError(f"{SERVER_TIMEOUT} 秒たっても speech serve が準備できません。ログ: {log.name}")

    def post_json(self, path: str, body: dict, timeout: int = 600) -> bytes:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from None

    def post_form(self, path: str, fields: dict, wav: bytes, timeout: int = 600) -> bytes:
        b = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            for x in (v if isinstance(v, list) else [v]):
                parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{x}\r\n'.encode("utf-8"))
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
                     + wav + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from None

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.fh.close()


def wav_seconds(data: bytes, path: Path) -> float:
    path.write_bytes(data)
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate())


_STRIP = re.compile(r"[\s、。，．,.!?！？「」『』…・〜ー\-]")


def cer(ref: str, hyp: str, within: bool = False) -> float:
    """記号と空白を除いた CER。within=True なら、聞き取った文のうち元の文にいちばん近い部分との CER
    （前後に余計な言葉が付いても、元の文が読めていれば小さい。v4.1 は文の後ろに言葉を足すことがあり、CPU が変わると揺れるため）"""
    a, b = _STRIP.sub("", ref), _STRIP.sub("", hyp)
    if not a:
        return 0.0 if not b else 1.0
    prev = [0] * (len(b) + 1) if within else list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return (min(prev) if within else prev[-1]) / len(a)


def cmd_check(a) -> int:
    root = Path(a.root).resolve()
    rep = Report()
    pin = stt_engine.SPEECHCPP
    exe = stt_engine.speech_exe(root)
    title = f"speech.cpp v{pin['version']} の確認（CPU）"
    servers: list[Server] = []
    try:
        if not exe.is_file():
            raise RuntimeError(f"{exe} がありません（先に bump で展開してください）。")
        ver = speech_run(exe, "--version").stdout.strip()
        rep.add("speech.exe の版", f"speech.cpp {pin['version']}," in ver + ",", ver)
        mark = (stt_engine.speech_dir(root) / ".setup_ok")
        rep.add("koemado から見て導入済みの版", stt_engine.speechcpp_current(root), f".setup_ok = {mark.read_text().strip()[:16] if mark.is_file() else 'なし'}…")
        check_catalog(catalog(exe), rep)
        # 自動更新で固定の版が上がっても、コードだけ更新した PC（.setup_ok が前の版）で、min_speechcpp を満たすモデルを止めないこと
        keep = mark.read_bytes() if mark.is_file() else None
        try:
            mark.write_text("0" * 64)
            need = [k for k, m in tts_engine.TTS_MODELS.items() if m.get("min_speechcpp")]
            blocked = [k for k in need if not tts_engine.speechcpp_new_enough(root, k)[0]]
            rep.add("前の版の .setup_ok でも、版の条件を満たすモデルを止めない", not blocked,
                    f"止めてしまう: {'、'.join(blocked)}" if blocked else f"{'、'.join(need) or '対象なし'}")
        finally:
            if keep is None:
                mark.unlink(missing_ok=True)
            else:
                mark.write_bytes(keep)
        new_models_note(root, rep)
        devs, why = stt_engine.devices(root, force=True)
        rep.add("speech devices", bool(devs) and any(d.get("kind") == "cpu" for d in devs),
                why or "、".join(f"{d.get('name')}（{d.get('kind')}）" for d in devs or []))

        # モデル（固定した revision から取得し、SHA-256 を確かめる。CI ではキャッシュから戻す）
        got = []
        for key in TTS_TEST_MODELS:
            m, f = tts_engine.TTS_MODELS[key], tts_engine.model_file(key)
            got.append(f"{key} {ensure_model(tts_engine.model_path(root, key), m['repo'], m['revision'], f['size_bytes'], f['sha256'])}")
        m = stt_engine.MODELS[STT_TEST_MODEL]
        got.append(f"{STT_TEST_MODEL} {ensure_model(stt_engine.model_path(root, STT_TEST_MODEL), m['repo'], m['revision'], m['size_bytes'], m['sha256'])}")
        rep.add("試験に使うモデルの SHA-256", True, "、".join(got))

        threads = os.cpu_count() or 4
        logs, out = root / "logs", root / "out"
        out.mkdir(parents=True, exist_ok=True)
        voices = tts_engine.voices_dir(root)
        shutil.rmtree(voices, ignore_errors=True)
        voices.mkdir(parents=True)
        wavs: list[tuple[str, bytes]] = []

        def tts_server(key: str, tag: str) -> Server:
            port = free_port()
            cfg = {"ports": {"tts": port}, "stt": {"cpu_threads": threads}}
            r = {"model_key": key, "type": tts_engine.DEFAULT_TYPE, "device_name": "cpu", "model": tts_engine.TTS_MODELS[key]}
            s = Server(tts_engine.speechcpp_command(cfg, r, root), port, logs / f"tts-{tag}.log", "owned_by")
            servers.append(s)
            return s

        def synth(s: Server, name: str, key: str, text: str, voice: str, caption: str | None, steps=None):
            body = tts_engine.speech_body(text, voice, steps, seed=42, caption=caption, model_key=key)
            t0 = time.time()
            data = s.post_json("/v1/audio/speech", body)
            sec = wav_seconds(data, out / f"{name}.wav")
            ok = 1.0 <= sec <= 30.0
            rep.add(f"合成: {name}", ok, f"送った項目 {sorted(k for k in body if k not in ('input', 'response_format'))}、"
                                        f"{sec:.1f} 秒の音声を {time.time() - t0:.1f} 秒で")
            wavs.append((name, data))
            return data

        style, vcfg = {"styled_text": f"[face:joy]{TEST_TEXT}"}, voice_emotion.DEFAULT_CONFIG
        tagged = voice_emotion.tts_text_v5(TEST_TEXT, style, vcfg)          # v5: 表情のタグを先頭に付ける
        emoji = voice_emotion.tts_text(TEST_TEXT, style, vcfg)              # v4.1: 表情の絵文字を先頭に付ける
        # 1. v5 PDD 4 step: 参照音声なし（voice none）+ voice_caption（設定画面の Voice Design と同じ形）
        s = tts_server("irodori-tts-v5-pdd4", "pdd4-none")
        rep.add("TTS の起動: irodori-tts-v5-pdd4（声なし）", True, f"{s.load_s:.0f} 秒")
        first = synth(s, "pdd4 voice none + voice_caption", "irodori-tts-v5-pdd4", tagged, "none", "落ち着いた若い女性の声")
        s.stop()
        (voices / f"{CI_VOICE}.wav").write_bytes(first)
        # 2. 同じモデルで、1 の音声を --add-voice で渡した参照音声 + instructions（話し方）。steps は送らない
        s = tts_server("irodori-tts-v5-pdd4", "pdd4-voice")
        rep.add("TTS の起動: irodori-tts-v5-pdd4（--add-voice）", True, f"{s.load_s:.0f} 秒")
        synth(s, "pdd4 参照音声 + instructions", "irodori-tts-v5-pdd4", tagged, CI_VOICE, "ゆっくり話す")
        s.stop()
        # 3. 既定のモデル（v4.1 Small）: 参照音声 + steps（設定の既定）+ instructions（感情は絵文字）
        key = tts_engine.DEFAULT_MODEL
        s = tts_server(key, "default")
        rep.add(f"TTS の起動: {key}（--add-voice）", True, f"{s.load_s:.0f} 秒")
        synth(s, f"{key} 参照音声 + steps", key, emoji, CI_VOICE, "落ち着いて話す", steps=tts_engine.steps_for({}, key))
        s.stop()

        # 4. STT（haas-ja、CPU）で文字に戻す。keywords[] も koemado と同じ形で送る
        port = free_port()
        cfg = {"ports": {"stt": port}, "stt": {"cpu_threads": threads}}
        r = {"model_key": STT_TEST_MODEL, "device_name": "cpu"}
        s = Server(stt_engine.speechcpp_command(cfg, r, root), port, logs / "stt.log", stt_engine.MODELS[STT_TEST_MODEL]["id"])
        servers.append(s)
        rep.add(f"STT の起動: {STT_TEST_MODEL}", True, f"{s.load_s:.0f} 秒")
        form = {"language": "ja", **stt_engine.hint_form(stt_engine.MODELS[STT_TEST_MODEL], "ミオ", "")}
        for name, data in wavs:
            text = json.loads(s.post_form("/v1/audio/transcriptions", form, data)).get("text", "")
            e, whole = cer(TEST_TEXT, text, within=True), cer(TEST_TEXT, text)
            rep.add(f"聞き取り: {name}", e <= CER_MAX and whole <= CER_TOTAL_MAX, f"元の文の部分の CER {e:.1%}、全体 {whole:.1%}「{text}」")
        s.stop()
    except Exception as e:  # noqa: BLE001
        rep.add("途中で止まりました", False, f"{type(e).__name__}: {e}")
    finally:
        for s in servers:
            s.stop()
    rep.notes.append(f"試験の文: 「{TEST_TEXT}」（表情は joy）。聞き取りは、記号と空白を除き、聞き取った文のうち元の文にいちばん近い部分の"
                     f" CER が {CER_MAX:.0%} 以下、全体の CER が {CER_TOTAL_MAX:.0%} 以下なら合格。"
                     "GPU（Vulkan）では試していません（CI に GPU が無いため）。")
    md = rep.markdown(title)
    if a.report:
        Path(a.report).write_text(md, encoding="utf-8")
    print(md)
    return 0 if rep.ok else 1


def cmd_models_key(a) -> int:
    """試験に使うモデルのキャッシュのキー（固定した SHA-256 が変われば変わる）"""
    shas = [tts_engine.model_file(k)["sha256"] for k in TTS_TEST_MODELS] + [stt_engine.MODELS[STT_TEST_MODEL]["sha256"]]
    gh_output(key="speechcpp-ci-models-" + hashlib.sha256("".join(shas).encode()).hexdigest()[:16])
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):           # ✅ や絵文字を、cp932 のコンソールやファイルへの出力でも落とさない
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bump", help="新しい版があれば展開して、版の表記を書き換える")
    b.add_argument("--root", required=True, help="作業フォルダ（koemado と同じ並び。stt/speechcpp・models を置く）")
    b.add_argument("--version", default="", help="試す版（例: 0.20.0。省くと最新のリリース）")
    b.add_argument("--current", action="store_true", help="新しい版を探さず、固定している版を展開するだけ（check の準備）")
    b.add_argument("--rewrite-only", action="store_true", help="展開も実行もせず、zip を確かめて表記を書き換えるだけ（マージする側）")
    c = sub.add_parser("check", help="作業フォルダの speech.cpp で、koemado の使い方のまま動くかを CPU で確かめる")
    c.add_argument("--root", required=True)
    c.add_argument("--report", default="", help="結果（Markdown）を書くファイル")
    sub.add_parser("models-key", help="試験に使うモデルのキャッシュのキー")
    a = p.parse_args()
    return {"bump": cmd_bump, "check": cmd_check, "models-key": cmd_models_key}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
