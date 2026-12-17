"""本机唱歌服务：搜歌 → 下载 → 截取片段 → 分离人声 → RVC 换声 → 混音。

跑在有显卡的这台机器上，AstrBot 插件通过 SSH 反向隧道调它。
"""

from __future__ import annotations

import array
import ast
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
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

# gdstudio 接口目前只认 netease / joox；kuwo、kugou、汽水走各自的公开接口
SOURCES = ("netease", "joox", "kuwo", "kugou", "qishui")
GDSTUDIO_SOURCES = {"netease": "netease", "joox": "joox"}
CACHE_LIMIT = 200
SERVICE_VERSION = "1.5.0"

# 副歌（高潮）自动检测：按音频能量找最像副歌的一整段，长度跟着它走
CHORUS_MIN_SECONDS = 8.0
CHORUS_MAX_SECONDS = 120.0
CHORUS_HARD_MAX = 180.0
CHORUS_FALLBACK_SECONDS = 40.0
# 唱整首时的最长时长；超长歌只唱前 10 分钟，避免换声/分离跑太久
FULL_MAX_SECONDS = 600.0

try:  # 有 numpy 时快得多；没有也能用纯 Python 跑
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None

app = FastAPI(title="sing-service", version=SERVICE_VERSION)
_job_lock = threading.Lock()

# 第三方音乐接口对突发请求很敏感（429 Too Many Requests），这里做两层缓冲：
# 1) 搜索/直链结果在内存里缓存，插件的 /search 与随后的 /sing 共用一次结果；
# 2) 出口请求遇到 429/5xx 自动退避重试，仍失败才返回可读的中文提示。
SEARCH_TTL = 600.0
URL_TTL = 300.0
_search_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
_url_cache: dict[tuple[str, str, int], tuple[float, str]] = {}
_cache_lock = threading.Lock()
_dead_sources: set[str] = set()


class UpstreamBusy(RuntimeError):
    """音乐接口 / CDN 限流，重试几次仍失败。"""


def _retry_delay(exc: urllib.error.HTTPError, attempt: int) -> float:
    header = ""
    try:
        header = str(exc.headers.get("Retry-After") or "").strip()
    except Exception:
        header = ""
    try:
        return max(0.0, min(20.0, float(header)))
    except ValueError:
        return min(20.0, 1.5 * (2 ** attempt))


def _with_retry(fn, what: str, attempts: int = 3):
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable:
                # 不重试的 4xx：保留响应体给上层判断（例如 400 not supported）
                print(f"[music] {what} -> HTTP {exc.code}（不重试）", flush=True)
                raise
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:160]
            except Exception:
                pass
            print(f"[music] {what} -> HTTP {exc.code}（第 {attempt + 1}/{attempts} 次）{body}", flush=True)
            last = exc
            if attempt + 1 < attempts:
                time.sleep(_retry_delay(exc, attempt))
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            print(f"[music] {what} -> {type(exc).__name__}: {exc}（第 {attempt + 1}/{attempts} 次）", flush=True)
            last = exc
            if attempt + 1 < attempts:
                time.sleep(min(20.0, 1.5 * (2 ** attempt)))
    raise UpstreamBusy(f"{what} 被限流：{last}") from last


def _forget_url(song: dict[str, str], br: int = 320) -> None:
    with _cache_lock:
        _url_cache.pop((str(song.get("source") or ""), str(song.get("id") or ""), br), None)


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


def _http_json(url: str, timeout: int = 25, what: str = "音乐接口") -> Any:
    def fetch() -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    return _with_retry(fetch, what)


def _http_text(url: str, timeout: int = 25, what: str = "音乐接口") -> str:
    def fetch() -> str:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    return _with_retry(fetch, what)


def _clean_text(value: Any) -> str:
    text = str(value or "").replace("\\u0026", "&").replace("\\u0027", "'")
    return html.unescape(text).replace("\xa0", " ").strip()


def _http_download(url: str, dest: Path, timeout: int = 180) -> int:
    def fetch() -> int:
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

    return _with_retry(fetch, f"音源下载 {urllib.parse.urlsplit(url).netloc}")


def _duration(path: Path) -> float:
    out = _run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], timeout=60)
    try:
        return float(out.strip().splitlines()[0])
    except Exception:
        return 0.0


def _decode_pcm(src: Path, sr: int = 8000) -> bytes:
    proc = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(src), "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        capture_output=True,
        timeout=120,
        env=_env(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()[-400:]
        raise RuntimeError(f"解码音频失败：{detail}")
    return proc.stdout or b""


def _rms_frames(pcm_bytes: bytes, sr: int = 8000, frame_s: float = 0.25, hop_s: float = 0.125) -> tuple[list[float], float]:
    frame = max(1, int(sr * frame_s))
    hop = max(1, int(sr * hop_s))
    if _np is not None:
        samples = _np.frombuffer(pcm_bytes, dtype=_np.int16).astype(_np.float32) / 32768.0
        if len(samples) < frame:
            return [], hop_s
        prefix = _np.concatenate(([0.0], _np.cumsum(samples * samples, dtype=_np.float64)))
        starts = _np.arange(0, len(samples) - frame + 1, hop, dtype=_np.int64)
        rms = _np.sqrt((prefix[starts + frame] - prefix[starts]) / frame)
        return rms.astype(float).tolist(), hop_s
    pcm = array.array("h")
    pcm.frombytes(pcm_bytes[: len(pcm_bytes) // 2 * 2])
    if len(pcm) < frame:
        return [], hop_s
    out: list[float] = []
    for start in range(0, len(pcm) - frame + 1, hop):
        chunk = pcm[start:start + frame]
        acc = sum(v * v for v in chunk)
        out.append(math.sqrt(acc / frame) / 32768.0)
    return out, hop_s


def _percentile(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    pos = (len(sorted_values) - 1) * max(0.0, min(1.0, q))
    lo = int(math.floor(pos))
    hi = min(len(sorted_values) - 1, lo + 1)
    if lo == hi:
        return float(sorted_values[lo])
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo))


def _moving_avg(values: list[float], win: int) -> list[float]:
    n = len(values)
    if n == 0:
        return []
    win = max(1, win)
    if win <= 1:
        return list(values)
    half = win // 2
    prefix = [0.0]
    for value in values:
        prefix.append(prefix[-1] + value)
    out: list[float] = []
    for i in range(n):
        a = max(0, i - half)
        b = min(n, i + half + 1)
        out.append((prefix[b] - prefix[a]) / (b - a))
    return out


def detect_chorus(src: Path, max_seconds: float = CHORUS_MAX_SECONDS) -> dict[str, float]:
    """用响度包络找全曲最像副歌（高潮）的连续段，长度跟着副歌走。

    返回 {"start": 秒, "seconds": 秒, "end": 秒}；找不到就退回固定片段。
    """
    duration = _duration(src)
    max_seconds = max(10.0, min(CHORUS_HARD_MAX, float(max_seconds or CHORUS_MAX_SECONDS)))

    def fallback() -> dict[str, float]:
        if duration <= 0:
            return {"start": 0.0, "seconds": min(CHORUS_FALLBACK_SECONDS, max_seconds), "end": min(CHORUS_FALLBACK_SECONDS, max_seconds)}
        want = min(duration, max_seconds, max(5.0, min(CHORUS_FALLBACK_SECONDS, duration * 0.5)))
        start_at = min(max(0.0, duration * 0.3), max(0.0, duration - want))
        return {"start": round(start_at, 2), "seconds": round(want, 2), "end": round(start_at + want, 2)}

    if duration <= 0:
        return fallback()
    try:
        pcm = _decode_pcm(src)
        rms, hop = _rms_frames(pcm)
    except Exception as exc:  # noqa: BLE001
        print(f"[music] 副歌检测解码失败，退回固定片段：{type(exc).__name__}: {exc}", flush=True)
        return fallback()
    n = len(rms)
    if n < int(8.0 / max(hop, 1e-6)):
        return fallback()

    smooth = _moving_avg(rms, max(1, int(round(2.0 / hop))))
    ordered = sorted(smooth)
    p50 = _percentile(ordered, 0.50)
    p95 = _percentile(ordered, 0.95)
    span = max(p95 - p50, 1e-6)
    high = p50 + 0.45 * span
    low = p50 + 0.15 * span

    runs: list[list[int]] = []
    i = 0
    while i < n:
        if smooth[i] >= high:
            j = i + 1
            while j < n and smooth[j] >= high:
                j += 1
            runs.append([i, j])
            i = j
        else:
            i += 1
    if not runs:
        peak = max(range(n), key=lambda k: smooth[k])
        runs = [[peak, peak + 1]]

    gap = max(1, int(round(2.5 / hop)))
    merged: list[list[int]] = []
    for a, b in runs:
        if merged and a - merged[-1][1] <= gap:
            merged[-1][1] = b
        else:
            merged.append([a, b])

    max_expand = max(1, int(round(8.0 / hop)))
    segments: list[list[int]] = []
    for a, b in merged:
        left, right = a, b
        while left > 0 and (a - left) < max_expand and smooth[left - 1] >= low:
            left -= 1
        while right < n and (right - b) < max_expand and smooth[right] >= low:
            right += 1
        if (right - left) * hop >= CHORUS_MIN_SECONDS:
            segments.append([left, right])
    if not segments:
        peak = max(range(n), key=lambda k: smooth[k])
        half = max(1, int(round(min(20.0, max_seconds / 2) / hop)))
        segments = [[max(0, peak - half), min(n, peak + half + 1)]]

    def excess(a: int, b: int) -> float:
        total = 0.0
        for k in range(a, b):
            value = smooth[k] - p50
            if value > 0:
                total += value
        return total * hop

    def fit(a: int, b: int) -> tuple[int, int]:
        max_len = max(1, int(max_seconds / hop))
        if b - a <= max_len:
            return a, b
        best_a = a
        best_score = sum(max(0.0, smooth[k] - p50) for k in range(a, a + max_len))
        cur = best_score
        for k in range(a + 1, b - max_len + 1):
            cur += max(0.0, smooth[k + max_len - 1] - p50) - max(0.0, smooth[k - 1] - p50)
            if cur > best_score:
                best_score = cur
                best_a = k
        return best_a, best_a + max_len

    best = max(segments, key=lambda seg: excess(seg[0], seg[1]))
    a, b = fit(best[0], best[1])
    start_at = max(0.0, a * hop)
    seconds = min(max_seconds, max(0.0, (b - a) * hop), max(0.0, duration - start_at))
    if seconds < 5.0:
        return fallback()
    print(f"[music] 副歌检测 {src.name}: start={start_at:.1f}s seconds={seconds:.1f}s", flush=True)
    return {"start": round(start_at, 2), "seconds": round(seconds, 2), "end": round(start_at + seconds, 2)}


def _norm(text: str) -> str:
    return re.sub(r"[\s()（）\[\]【】\-_·.,，。!！?？]+", "", text or "").lower()


def _search_gdstudio(src: str, name: str, limit: int) -> list[dict[str, str]]:
    source = GDSTUDIO_SOURCES[src]
    query = urllib.parse.urlencode(
        {"types": "search", "source": source, "name": name, "count": max(limit, 10), "pages": 1}
    )
    try:
        rows = _http_json(f"{API}?{query}", what=f"搜索 {src}") or []
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            try:
                detail = exc.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            if "not supported" in detail.lower():
                _dead_sources.add(src)
                print(f"[music] 音源 {src} 已不支持，本次运行内跳过", flush=True)
                return []
        raise
    if not isinstance(rows, list):
        return []
    out: list[dict[str, str]] = []
    for row in rows:
        sid = str(row.get("id") or "")
        if not sid:
            continue
        artists = row.get("artist") or []
        if isinstance(artists, str):
            artists = [artists]
        out.append(
            {
                "id": sid,
                "name": str(row.get("name") or ""),
                "artist": "/".join(str(a) for a in artists),
                "album": str(row.get("album") or ""),
                "source": src,
            }
        )
    return out[:limit]


def _search_kuwo(name: str, limit: int) -> list[dict[str, str]]:
    query = urllib.parse.urlencode(
        {
            "all": name,
            "ft": "music",
            "itemset": "web_2013",
            "client": "kt",
            "pn": 0,
            "rn": max(limit, 10),
            "rformat": "json",
            "encoding": "utf8",
        }
    )
    text = _http_text(f"http://search.kuwo.cn/r.s?{query}", what="搜索 kuwo")
    data: Any = None
    try:
        data = json.loads(text)
    except Exception:
        try:
            data = ast.literal_eval(text)
        except Exception:
            return []
    rows = data.get("abslist") if isinstance(data, dict) else None
    out: list[dict[str, str]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("MUSICRID") or "").strip()
        song_name = _clean_text(row.get("SONGNAME"))
        if not rid or not song_name:
            continue
        out.append(
            {
                "id": rid,
                "name": song_name,
                "artist": _clean_text(row.get("ARTIST")),
                "album": _clean_text(row.get("ALBUM")),
                "source": "kuwo",
            }
        )
    return out[:limit]


def _search_kugou(name: str, limit: int) -> list[dict[str, str]]:
    # 酷狗的搜索接口必须走 http，https 证书域名对不上
    query = urllib.parse.urlencode(
        {"format": "json", "keyword": name, "page": 1, "pagesize": max(limit, 10)}
    )
    data = _http_json(f"http://mobilecdn.kugou.com/api/v3/search/song?{query}", what="搜索 kugou") or {}
    rows = ((data.get("data") or {}).get("info")) if isinstance(data, dict) else None
    out: list[dict[str, str]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        song_hash = str(row.get("hash") or "").strip()
        song_name = _clean_text(row.get("songname") or row.get("filename"))
        if not song_hash or not song_name:
            continue
        out.append(
            {
                "id": song_hash,
                "name": song_name,
                "artist": _clean_text(row.get("singername")),
                "album": _clean_text(row.get("album_name")),
                "source": "kugou",
            }
        )
    return out[:limit]


def _search_qishui(name: str, limit: int) -> list[dict[str, str]]:
    # 汽水音乐官方 /luna/* 需要签名，这里走公开目录搜索接口
    query = urllib.parse.urlencode(
        {
            "keyword": name,
            "search_type": "music",
            "limit": max(limit, 10),
            "real_offset": 0,
            "search_source": "qishui",
        }
    )

    def fetch() -> Any:
        req = urllib.request.Request(
            f"https://api-vehicle.volcengine.com/v2/search/type?{query}",
            headers={
                "Accept": "application/json,text/plain,*/*",
                "User-Agent": "Mineradio/2.1.0 (Qishui public catalog bridge)",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    data = _with_retry(fetch, "搜索 qishui") or {}
    rows = ((data.get("data") or {}).get("list")) if isinstance(data, dict) else None
    out: list[dict[str, str]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("item_id") or "").strip()
        song_name = _clean_text(row.get("title"))
        if not tid or not song_name:
            continue
        author = row.get("author_info") or {}
        artist = _clean_text(author.get("name")) if isinstance(author, dict) else _clean_text(author)
        out.append(
            {
                "id": tid,
                "name": song_name,
                "artist": artist,
                "album": _clean_text(row.get("collection_name")),
                "source": "qishui",
            }
        )
    return out[:limit]


def _search_one(src: str, name: str, limit: int) -> list[dict[str, str]]:
    if src in GDSTUDIO_SOURCES:
        return _search_gdstudio(src, name, limit)
    if src == "kuwo":
        return _search_kuwo(name, limit)
    if src == "kugou":
        return _search_kugou(name, limit)
    if src == "qishui":
        return _search_qishui(name, limit)
    return []


def search_songs(name: str, limit: int = 12) -> list[dict[str, str]]:
    cache_key = name.strip()
    now = time.time()
    with _cache_lock:
        hit = _search_cache.get(cache_key)
        if hit and now - hit[0] < SEARCH_TTL:
            return [dict(c) for c in hit[1]][:limit]

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    busy: UpstreamBusy | None = None
    results: dict[str, list[dict[str, str]]] = {}
    active = [src for src in SOURCES if src not in _dead_sources]
    if active:
        with ThreadPoolExecutor(max_workers=len(active)) as pool:
            future_map = {pool.submit(_search_one, src, name, max(limit, 10)): src for src in active}
            for future, src in future_map.items():
                try:
                    results[src] = future.result()
                except UpstreamBusy as exc:
                    busy = exc
                except Exception as exc:  # noqa: BLE001
                    print(f"[music] 搜索 {src} 失败：{type(exc).__name__}: {exc}", flush=True)
                    continue

    for src in SOURCES:
        for item in results.get(src, []):
            sid = item.get("id") or ""
            key = f"{src}:{sid}"
            if not sid or key in seen:
                continue
            seen.add(key)
            out.append(dict(item))

    # 各平台轮流露脸，避免排在前面的平台把名额占满
    per_source: dict[str, list[dict[str, str]]] = {}
    for item in out:
        per_source.setdefault(item["source"], []).append(item)
    ranked_out: list[dict[str, str]] = []
    seen_key: set[str] = set()
    round_idx = 0
    while len(ranked_out) < len(out):
        added = False
        for src in SOURCES:
            bucket = per_source.get(src) or []
            if round_idx < len(bucket):
                item = bucket[round_idx]
                key = f"{item['source']}:{item['id']}"
                if key not in seen_key:
                    seen_key.add(key)
                    ranked_out.append(item)
                    added = True
        if not added:
            break
        round_idx += 1
    out = ranked_out

    if out:
        with _cache_lock:
            _search_cache[cache_key] = (time.time(), [dict(c) for c in out])
        return out[:limit]
    if busy is not None:
        raise busy
    return out


def rank_candidates(cands: list[dict[str, str]], query: str) -> list[dict[str, str]]:
    """按歌名/歌手匹配度排序，最像的排前面。"""
    if not cands:
        return []
    q = _norm(query)
    if not q:
        return list(cands)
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
    return [cand for _, cand in scored]


def pick_song(cands: list[dict[str, str]], query: str) -> dict[str, str] | None:
    ranked = rank_candidates(cands, query)
    return ranked[0] if ranked else None


def _url_gdstudio(song: dict[str, str], br: int) -> str:
    source = song["source"]
    query = urllib.parse.urlencode({"types": "url", "source": source, "id": song["id"], "br": br})
    data = _http_json(f"{API}?{query}", what=f"直链 {source}:{song['id']}") or {}
    return str(data.get("url") or "") if isinstance(data, dict) else ""


def _url_kuwo(song: dict[str, str]) -> str:
    rid = str(song.get("id") or "").strip()
    if not rid:
        return ""
    query = urllib.parse.urlencode(
        {"type": "convert_url", "format": "mp3", "response": "url", "rid": rid}
    )
    text = _http_text(f"https://antiserver.kuwo.cn/anti.s?{query}", what=f"直链 kuwo:{rid}").strip()
    return text if text.startswith("http") else ""


def _url_kugou(song: dict[str, str]) -> str:
    song_hash = str(song.get("id") or "").strip()
    if not song_hash:
        return ""
    query = urllib.parse.urlencode({"cmd": "playInfo", "hash": song_hash})
    data = _http_json(
        f"https://m.kugou.com/app/i/getSongInfo.php?{query}", what=f"直链 kugou:{song_hash}"
    ) or {}
    url = str(data.get("url") or "") if isinstance(data, dict) else ""
    return url if url.startswith("http") else ""


def _url_qishui(song: dict[str, str]) -> str:
    # 汽水音乐公开 H5 SEO 接口直接给音频地址，失败时退回分享页的试听地址
    track_id = str(song.get("id") or "").strip()
    if not track_id:
        return ""
    query = urllib.parse.urlencode({"track_id": track_id, "device_platform": "web"})

    def fetch() -> Any:
        req = urllib.request.Request(
            f"https://beta-luna.douyin.com/luna/h5/seo_track?{query}",
            headers={"User-Agent": UA, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    data = _with_retry(fetch, f"直链 qishui:{track_id}") or {}
    player = data.get("track_player") if isinstance(data, dict) else None
    model = player.get("video_model") if isinstance(player, dict) else None
    if isinstance(model, str) and model.strip():
        try:
            model = json.loads(model)
        except Exception:
            model = None
    urls: list[str] = []
    if isinstance(model, dict):
        for item in model.get("video_list") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("main_url") or item.get("backup_url") or "").strip()
            if url.startswith("http"):
                urls.append(url)
    if not urls:
        # 分享页兜底：非会员/版权限制下通常只给试听片段
        def fetch_share() -> str:
            req = urllib.request.Request(
                f"https://music.douyin.com/qishui/share/track?track_id={track_id}",
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
                        "Mobile/15E148 Safari/604.1"
                    )
                },
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", "replace")

        try:
            text = _with_retry(fetch_share, f"分享页 qishui:{track_id}")
            m = re.search(r"_ROUTER_DATA\s*=\s*(\{.*?\});", text, re.S)
            if m:
                router = json.loads(m.group(1))
                found: list[str] = []

                def walk(node: Any) -> None:
                    if isinstance(node, dict):
                        option = node.get("audioWithLyricsOption")
                        if isinstance(option, dict):
                            url = str(option.get("url") or "").strip()
                            if url.startswith("http"):
                                found.append(url)
                        for value in node.values():
                            walk(value)
                    elif isinstance(node, list):
                        for value in node:
                            walk(value)

                walk(router)
                urls.extend(found)
        except Exception as exc:  # noqa: BLE001
            print(f"[music] 汽水分享页解析失败 {track_id}: {type(exc).__name__}: {exc}", flush=True)
    return urls[0] if urls else ""


def song_url(song: dict[str, str], br: int = 320) -> str:
    key = (str(song.get("source") or ""), str(song.get("id") or ""), int(br))
    now = time.time()
    with _cache_lock:
        hit = _url_cache.get(key)
        if hit and now - hit[0] < URL_TTL:
            return hit[1]
    source = key[0]
    if source in GDSTUDIO_SOURCES:
        url = _url_gdstudio(song, br)
    elif source == "kuwo":
        url = _url_kuwo(song)
    elif source == "kugou":
        url = _url_kugou(song)
    elif source == "qishui":
        url = _url_qishui(song)
    else:
        url = ""
    if url:
        with _cache_lock:
            _url_cache[key] = (time.time(), url)
    return url


def cut_clip(src: Path, dest: Path, seconds: float, ratio: float, start: float | None = None) -> float:
    duration = _duration(src)
    if duration <= 0:
        raise RuntimeError("读不出这首歌的时长")
    want = max(5.0, min(seconds, duration))
    if start is not None:
        start_at = max(0.0, float(start))
    elif ratio <= 0:
        start_at = 0.0
    else:
        start_at = duration * max(0.0, min(0.95, ratio))
    start_at = min(start_at, max(0.0, duration - want))
    _run(
        [
            FFMPEG, "-y", "-v", "error",
            "-ss", f"{start_at:.2f}", "-t", f"{want:.2f}", "-i", str(src),
            "-ac", "1", "-ar", "44100", "-vn", str(dest),
        ],
        timeout=180,
    )
    return start_at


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


def _cache_key(
    song: dict[str, str],
    seconds: float,
    ratio: float,
    pitch: float,
    voice: str,
    start: float | None = None,
    chorus: bool = False,
    max_seconds: float = CHORUS_MAX_SECONDS,
    full: bool = False,
) -> str:
    if full:
        raw = f"{song['source']}|{song['id']}|full|{FULL_MAX_SECONDS:g}|{pitch}|{voice}"
    elif chorus and start is None:
        raw = f"{song['source']}|{song['id']}|chorus|{round(float(max_seconds), 1)}|{pitch}|{voice}"
    else:
        start_part = "" if start is None else f"{round(float(start), 3)}"
        raw = f"{song['source']}|{song['id']}|{seconds}|{ratio}|{pitch}|{voice}|{start_part}"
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


def produce(
    name: str,
    seconds: float,
    ratio: float,
    pitch: float,
    voice: str,
    refresh: bool = False,
    start: float | None = None,
    chorus: bool = False,
    max_seconds: float = CHORUS_MAX_SECONDS,
    full: bool = False,
) -> dict[str, Any]:
    WORK.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    full = bool(full)
    auto_chorus = bool(chorus) and start is None and not full
    max_seconds = max(10.0, min(CHORUS_HARD_MAX, float(max_seconds or CHORUS_MAX_SECONDS)))

    cands = search_songs(name)
    ranked = rank_candidates(cands, name)
    if not ranked:
        raise HTTPException(status_code=404, detail=f"没搜到《{name}》")

    song: dict[str, str] | None = None
    url = ""
    for cand in ranked[:6]:
        cand_key = _cache_key(cand, seconds, ratio, pitch, voice, start, chorus=chorus, max_seconds=max_seconds, full=full)
        cand_final = CACHE / f"{cand_key}.mp3"
        cand_meta_path = CACHE / f"{cand_key}.json"
        if cand_final.exists() and not refresh:
            meta = {}
            if cand_meta_path.exists():
                try:
                    meta = json.loads(cand_meta_path.read_text("utf-8"))
                except Exception:
                    meta = {}
            meta.update({"cached": True, "size": cand_final.stat().st_size})
            return meta
        try:
            cand_url = song_url(cand)
        except UpstreamBusy:
            raise
        except Exception:  # noqa: BLE001
            cand_url = ""
        if cand_url:
            song, url = cand, cand_url
            break
    if song is None:
        raise HTTPException(status_code=502, detail=f"《{name}》拿不到播放地址，换个歌名试试")

    key = _cache_key(song, seconds, ratio, pitch, voice, start, chorus=chorus, max_seconds=max_seconds, full=full)
    final = CACHE / f"{key}.mp3"
    meta_path = CACHE / f"{key}.json"

    job = WORK / key
    if job.exists():
        shutil.rmtree(job, ignore_errors=True)
    job.mkdir(parents=True, exist_ok=True)

    started = time.time()
    raw = job / "source.mp3"
    try:
        _http_download(url, raw)
    except urllib.error.HTTPError as exc:
        # 直链过期或被 CDN 拒绝：丢掉缓存，重新解析一次再下
        _forget_url(song)
        if exc.code not in (401, 403, 404, 410):
            raise
        try:
            fresh = song_url(song)
            if not fresh:
                raise exc
            _http_download(fresh, raw)
        except UpstreamBusy:
            raise
        except Exception:
            raise HTTPException(status_code=502, detail=f"《{song['name']}》音源链接失效了，再点一次就好") from exc
    if raw.stat().st_size < 20000:
        _forget_url(song)
        raise HTTPException(status_code=502, detail="下载到的音频太小，可能被限流了")

    if full:
        duration = _duration(raw)
        if duration <= 0:
            raise RuntimeError("读不出这首歌的时长")
        clip_start = 0.0
        clip_seconds = min(duration, FULL_MAX_SECONDS)
        mode = "full"
    else:
        clip_seconds = max(5.0, min(180.0, float(seconds)))
        mode = "fixed"
        clip_start = start
        if auto_chorus:
            found = detect_chorus(raw, max_seconds=max_seconds)
            if found:
                clip_start = found["start"]
                clip_seconds = found["seconds"]
                mode = "chorus"
            else:
                clip_start = None
    start_at = cut_clip(raw, job / "clip.wav", clip_seconds, ratio, start=clip_start)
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
        "clip_start": round(start_at, 2),
        "clip_seconds": round(clip_seconds, 2),
        "mode": mode,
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
        "version": SERVICE_VERSION,
        "sources": [src for src in SOURCES if src not in _dead_sources],
        "rvc": RVC_EXE.exists(),
        "ffmpeg": shutil.which(FFMPEG) is not None,
        "auto_chorus": True,
        "chorus_max_seconds": CHORUS_MAX_SECONDS,
        "full_max_seconds": FULL_MAX_SECONDS,
        "voices_dir": str(RVC_DATA / "models" / "voices"),
        "cache_files": len(list(CACHE.glob("*.mp3"))) if CACHE.exists() else 0,
    }


@app.get("/search")
def search_api(name: str, limit: int = 8) -> dict[str, Any]:
    try:
        cands = search_songs(name, limit=limit)
    except UpstreamBusy:
        raise HTTPException(status_code=503, detail="音乐接口被限流了，过一会儿再试") from None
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
    start: float | None = None,
    chorus: bool = False,
    max_seconds: float = CHORUS_MAX_SECONDS,
    full: bool = False,
) -> FileResponse:
    if not name.strip():
        raise HTTPException(status_code=400, detail="歌名不能为空")
    seconds = max(5.0, min(180.0, float(seconds)))
    ratio = max(0.0, min(0.95, float(ratio)))
    pitch = max(-24.0, min(24.0, float(pitch)))
    max_seconds = max(10.0, min(CHORUS_HARD_MAX, float(max_seconds)))
    if start is not None:
        start = max(0.0, float(start))
    full = bool(full)
    if not _job_lock.acquire(timeout=600):
        raise HTTPException(status_code=429, detail="上一首还在录，稍等一下")
    try:
        meta = produce(name.strip(), seconds, ratio, pitch, voice or "xilian", refresh, start=start, chorus=chorus, max_seconds=max_seconds, full=full)
        target = CACHE / f"{_cache_key({'source': meta['source'], 'id': meta['id']}, seconds, ratio, pitch, voice, start, chorus=chorus, max_seconds=max_seconds, full=full)}.mp3"
        if not target.exists():
            raise HTTPException(status_code=500, detail="生成完了但文件不见了")
        safe = re.sub(r'[\\/:*?"<>|]', "_", f"{meta['name']}-{voice}.mp3")
        headers = {
            "X-Clip-Start": f"{float(meta.get('clip_start', meta.get('start_at', 0.0)) or 0.0):.2f}",
            "X-Clip-Seconds": f"{float(meta.get('clip_seconds', meta.get('seconds', seconds)) or seconds):.2f}",
            "X-Clip-Mode": str(meta.get("mode") or ("chorus" if chorus else "fixed")),
        }
        return FileResponse(target, media_type="audio/mpeg", filename=safe, headers=headers)
    except UpstreamBusy:
        raise HTTPException(status_code=503, detail="音乐接口被限流了，过一会儿再点一次（歌名不用换）") from None
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"唱歌失败：{exc}") from exc
    finally:
        _job_lock.release()
