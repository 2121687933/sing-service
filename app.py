"""本机唱歌服务：搜歌 → 下载 → 截取片段 → 分离人声 → RVC 换声 → 混音。

跑在有显卡的这台机器上，AstrBot 插件通过 SSH 反向隧道调它。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

BASE = Path(__file__).resolve().parent
WORK = BASE / "work"
CACHE = BASE / "cache"

RVC_DIR = Path(os.environ.get("SING_RVC_DIR", r"G:\新建文件夹\TTS-RVC-昔涟发布包\TTS-RVC-昔涟发布包"))
RVC_EXE = RVC_DIR / "runtime" / ".venv" / "Scripts" / "rvc-next.exe"
RVC_DATA = RVC_DIR / "runtime" / "rvc-data"
FFMPEG = os.environ.get("SING_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("SING_FFPROBE", "ffprobe")
API = "https://music-api.gdstudio.xyz/api.php"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

SOURCES = ("netease", "tencent", "kugou", "kuwo")
CACHE_LIMIT = 200

app = FastAPI(title="sing-service", version="1.0.0")
_job_lock = threading.Lock()


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(cmd: list[str], timeout: int = 900) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_env(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-900:]
        raise RuntimeError(f"命令失败（{' '.join(cmd[:3])}…）：{detail}")
    return proc.stdout or ""


def _http_json(url: str, timeout: int = 25) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _http_download(url: str, dest: Path, timeout: int = 180) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            total += len(chunk)
    return total


def _duration(path: Path) -> float:
    out = _run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], timeout=60)
    try:
        return float(out.strip().splitlines()[0])
    except Exception:
        return 0.0


def _norm(text: str) -> str:
    return re.sub(r"[\s()（）\[\]【】\-_·.,，。!！?？]+", "", text or "").lower()


def search_songs(name: str, limit: int = 12) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for src in SOURCES:
        try:
            query = urllib.parse.urlencode({"types": "search", "source": src, "name": name, "count": limit, "pages": 1})
            rows = _http_json(f"{API}?{query}") or []
        except Exception:
            continue
        for row in rows:
            sid = str(row.get("id") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            artists = row.get("artist") or []
            out.append(
                {
                    "id": sid,
                    "name": str(row.get("name") or ""),
                    "artist": "/".join(str(a) for a in artists),
                    "album": str(row.get("album") or ""),
                    "source": src,
                }
            )
    return out


def pick_song(cands: list[dict[str, str]], query: str) -> dict[str, str] | None:
    if not cands:
        return None
    q = _norm(query)
    if not q:
        return cands[0]
    scored: list[tuple[float, dict[str, str]]] = []
    for idx, cand in enumerate(cands):
        name = _norm(cand["name"])
        artist = _norm(cand["artist"])
        score = 0.0
        if name == q:
            score += 100
        elif name.startswith(q):
            score += 70
        elif q in name:
            score += 45
        if q and q in artist:
            score += 70
        for word in re.split(r"\s+", query.strip()):
            w = _norm(word)
            if w and w in artist:
                score += 25
        lowered = cand["name"].lower()
        if any(bad in lowered for bad in ("cover", "翻唱", "伴奏", "remix", "dj", "纯音乐", "instrumental")):
            score -= 40
        score -= idx * 0.5
        scored.append((score, cand))
    scored.sort(key=lambda pair: -pair[0])
    best = scored[0]
    if best[0] <= 0:
        return cands[0]
    return best[1]


def song_url(song: dict[str, str], br: int = 320) -> str:
    query = urllib.parse.urlencode({"types": "url", "source": song["source"], "id": song["id"], "br": br})
    data = _http_json(f"{API}?{query}") or {}
    return str(data.get("url") or "")


def cut_clip(src: Path, dest: Path, seconds: float, ratio: float) -> float:
    duration = _duration(src)
    if duration <= 0:
        raise RuntimeError("读不出这首歌的时长")
    want = max(5.0, min(seconds, duration))
    if ratio <= 0:
        start = 0.0
    else:
        start = duration * max(0.0, min(0.95, ratio))
    start = min(start, max(0.0, duration - want))
    _run(
        [
            FFMPEG, "-y", "-v", "error",
            "-ss", f"{start:.2f}", "-t", f"{want:.2f}", "-i", str(src),
            "-ac", "1", "-ar", "44100", "-vn", str(dest),
        ],
        timeout=180,
    )
    return start


def separate_vocals(wav: Path, outdir: Path) -> tuple[Path, Path]:
    _run([str(RVC_EXE), "--data-dir", str(RVC_DATA), "separate", str(wav), "-p", "vocals", "-o", str(outdir), "--format", "wav"])
    vocals = outdir / f"{wav.stem}.vocals.wav"
    inst = outdir / f"{wav.stem}.instrumental.wav"
    if not vocals.exists() or not inst.exists():
        raise RuntimeError("人声分离没有产出文件，检查分离模型是否下载完整")
    return vocals, inst


def convert_voice(vocals: Path, outdir: Path, voice: str, pitch: float) -> Path:
    _run(
        [
            str(RVC_EXE), "--data-dir", str(RVC_DATA), "convert", str(vocals),
            "-v", voice, "--pitch", f"{pitch:g}", "-o", str(outdir),
        ]
    )
    out = outdir / f"{vocals.stem}.{voice}.wav"
    if not out.exists():
        candidates = sorted(outdir.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        if not candidates:
            raise RuntimeError("换声没有产出文件")
        out = candidates[-1]
    return out


def mix_tracks(inst: Path, vocals: Path, dest: Path) -> None:
    _run(
        [
            FFMPEG, "-y", "-v", "error", "-i", str(inst), "-i", str(vocals),
            "-filter_complex",
            "[0:a]volume=1.0[bg];[1:a]volume=1.45[vo];[bg][vo]amix=inputs=2:duration=longest:normalize=0[m]",
            "-map", "[m]", "-ac", "1", "-ar", "44100", "-b:a", "128k", str(dest),
        ],
        timeout=180,
    )


def _cache_key(song: dict[str, str], seconds: float, ratio: float, pitch: float, voice: str) -> str:
    raw = f"{song['source']}|{song['id']}|{seconds}|{ratio}|{pitch}|{voice}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _trim_cache() -> None:
    files = sorted(CACHE.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[CACHE_LIMIT:]:
        for ext in (".mp3", ".json"):
            target = old.with_suffix(ext)
            if target.exists():
                try:
                    target.unlink()
                except OSError:
                    pass


def produce(name: str, seconds: float, ratio: float, pitch: float, voice: str, refresh: bool = False) -> dict[str, Any]:
    WORK.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)

    cands = search_songs(name)
    song = pick_song(cands, name)
    if song is None:
        raise HTTPException(status_code=404, detail=f"没搜到《{name}》")

    key = _cache_key(song, seconds, ratio, pitch, voice)
    final = CACHE / f"{key}.mp3"
    meta_path = CACHE / f"{key}.json"

    if final.exists() and not refresh:
        meta = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text("utf-8"))
            except Exception:
                meta = {}
        meta.update({"cached": True, "size": final.stat().st_size})
        return meta

    url = song_url(song)
    if not url:
        raise HTTPException(status_code=502, detail=f"《{song['name']}》拿不到播放地址，换个歌名试试")

    job = WORK / key
    if job.exists():
        shutil.rmtree(job, ignore_errors=True)
    job.mkdir(parents=True, exist_ok=True)

    started = time.time()
    raw = job / "source.mp3"
    _http_download(url, raw)
    if raw.stat().st_size < 20000:
        raise HTTPException(status_code=502, detail="下载到的音频太小，可能被限流了")

    start_at = cut_clip(raw, job / "clip.wav", seconds, ratio)
    vocals, inst = separate_vocals(job / "clip.wav", job)
    swapped = convert_voice(vocals, job, voice, pitch)
    tmp_out = job / "final.mp3"
    mix_tracks(inst, swapped, tmp_out)
    if not tmp_out.exists() or tmp_out.stat().st_size < 5000:
        raise RuntimeError("混音结果不对，可能分离或换声失败了")
    shutil.move(str(tmp_out), str(final))

    meta = {
        "cached": False,
        "name": song["name"],
        "artist": song["artist"],
        "album": song["album"],
        "source": song["source"],
        "id": song["id"],
        "voices": voice,
        "pitch": pitch,
        "seconds": round(_duration(final), 2),
        "start_at": round(start_at, 2),
        "size": final.stat().st_size,
        "elapsed": round(time.time() - started, 1),
        "from": "sing-service",
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.rmtree(job, ignore_errors=True)
    _trim_cache()
    return meta


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "sing-service",
        "version": "1.0.0",
        "rvc": RVC_EXE.exists(),
        "ffmpeg": shutil.which(FFMPEG) is not None,
        "voices_dir": str(RVC_DATA / "models" / "voices"),
        "cache_files": len(list(CACHE.glob("*.mp3"))) if CACHE.exists() else 0,
    }


@app.get("/search")
def search_api(name: str, limit: int = 8) -> dict[str, Any]:
    cands = search_songs(name, limit=limit)
    picked = pick_song(cands, name)
    return {"ok": True, "count": len(cands), "picked": picked, "list": cands[:limit]}


@app.post("/sing")
def sing(
    name: str,
    seconds: float = 40.0,
    ratio: float = 0.3,
    pitch: float = 0.0,
    voice: str = "xilian",
    refresh: bool = False,
) -> FileResponse:
    if not name.strip():
        raise HTTPException(status_code=400, detail="歌名不能为空")
    seconds = max(5.0, min(180.0, float(seconds)))
    ratio = max(0.0, min(0.95, float(ratio)))
    pitch = max(-24.0, min(24.0, float(pitch)))
    if not _job_lock.acquire(timeout=600):
        raise HTTPException(status_code=429, detail="上一首还在录，稍等一下")
    try:
        meta = produce(name.strip(), seconds, ratio, pitch, voice or "xilian", refresh)
        target = CACHE / f"{_cache_key({'source': meta['source'], 'id': meta['id']}, seconds, ratio, pitch, voice)}.mp3"
        if not target.exists():
            raise HTTPException(status_code=500, detail="生成完了但文件不见了")
        safe = re.sub(r'[\\/:*?"<>|]', "_", f"{meta['name']}-{voice}.mp3")
        return FileResponse(target, media_type="audio/mpeg", filename=safe)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"唱歌失败：{exc}") from exc
    finally:
        _job_lock.release()
