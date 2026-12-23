"""movie-lab: yt-dlp 라이브러리를 감싼 로컬 전용 다운로드 웹 서버.

실행:  cd app && uv run python server.py   →  http://127.0.0.1:8765
"""
from __future__ import annotations

import asyncio
import gc
import glob
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
MOVIES = (ROOT.parent / "movies").resolve()
WORK = MOVIES / ".work"  # 변환 전 원본을 잠시 두는 곳
MOVIES.mkdir(exist_ok=True)

HOST, PORT = "127.0.0.1", 8765
MEDIA_EXT = {".mp4", ".mkv", ".webm", ".mov", ".mp3", ".m4a", ".opus", ".ogg", ".wav"}
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# ffmpeg/ffprobe 출력은 UTF-8. Windows 기본(cp949)으로 읽으면 한글·특수문자 경로가 깨진다
UTF8 = {"text": True, "encoding": "utf-8", "errors": "replace"}
# 화질 단계 (짧은 변 기준 픽셀). 중화질 = 원본보다 한 단계 아래, 저화질 = 두 단계 아래
TIERS = [2160, 1440, 1080, 720, 480, 360, 240, 144]
PRESETS = {"medium": (1, "중화질"), "low": (2, "저화질")}

app = FastAPI(title="movie-lab")
executor = ThreadPoolExecutor(max_workers=2)  # 동시에 받는 작업 수


# ---------------------------------------------------------------- 공통 ----

def base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "no_color": True,
        "noprogress": True,
    }


def clean_error(e: Exception) -> str:
    msg = ANSI.sub("", str(e))
    return msg.removeprefix("ERROR: ").strip()


def extract(url: str) -> dict:
    with yt_dlp.YoutubeDL(base_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist":
        raise HTTPException(400, "재생목록 주소입니다. 영상 하나의 주소를 넣어 주세요.")
    tidy_generic(info)
    fill_resolutions(info)
    return info


MEDIA_SUFFIX = re.compile(r"\.(m3u8|mpd|mp4|m4v|webm|ts)$", re.I)


def is_generic(info: dict) -> bool:
    return (info.get("extractor_key") or info.get("extractor") or "").lower() == "generic"


def page_url(info: dict) -> str:
    return info.get("webpage_url") or info.get("original_url") or ""


def tidy_generic(info: dict):
    """Generic 추출기는 주소 끝에서 마지막 점 앞까지를 ID·제목으로 쓴다.
    `master.m3u8?jwt=aaa.bbb.ccc`처럼 토큰에 점이 있으면 토큰이 통째로 ID·제목에 들어가므로 쿼리를 뗀다.
    주소에서 나온 값만 고친다: 페이지 제목("What is Python?")은 `?`가 있어도 그대로 둔다."""
    if not is_generic(info):
        return
    # yt-dlp의 _generic_id와 같은 방식으로 주소 끝부분을 만든다
    tail = urllib.parse.unquote(page_url(info).rstrip("/").split("/")[-1])
    if "?" not in tail:
        return
    for key in ("id", "title"):
        v = info.get(key)
        if isinstance(v, str) and "?" in v and tail.startswith(v):
            info[key] = MEDIA_SUFFIX.sub("", v.split("?")[0]) or "video"


# ------------------------------------------------- 해상도 정보 채우기 ----
# m3u8 조각 목록을 직접 넣으면 yt-dlp는 해상도·코덱을 모른다 (마스터 목록에만 적혀 있으므로).
# 그럴 때 ffprobe로 스트림 앞부분을 읽어 채운다. 조회가 1~2초 늘어나는 대신 화질 표시가 정확해진다.

probe_cache: dict[str, dict | None] = {}


def ff_headers(headers: dict | None) -> list[str]:
    if not headers:
        return []
    return ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]


def probe_stream(url: str, headers: dict | None) -> dict | None:
    if url in probe_cache:
        return probe_cache[url]
    cmd = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height",
           "-of", "json", *ff_headers(headers), url]
    try:
        d = json.loads(subprocess.run(cmd, capture_output=True, timeout=20, **UTF8).stdout or "{}")
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    streams = d.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    result = None
    if v or a:
        result = {"width": (v or {}).get("width"), "height": (v or {}).get("height"),
                  "vcodec": v["codec_name"] if v else "none", "acodec": a["codec_name"] if a else "none"}
    probe_cache[url] = result
    return result


def fill_resolutions(info: dict):
    fmts = info.get("formats") or []
    if any(f.get("height") for f in fmts):
        return  # 사이트가 이미 알려 줌
    cands = [f for f in fmts if f.get("url") and f.get("vcodec") != "none"][-4:]
    if not cands:
        return
    with ThreadPoolExecutor(max_workers=len(cands)) as ex:
        results = list(ex.map(lambda f: probe_stream(f["url"], f.get("http_headers")), cands))
    for f, r in zip(cands, results):
        if not r:
            continue
        f["vcodec"], f["acodec"] = r["vcodec"], r["acodec"]
        if r["height"]:
            f["width"], f["height"] = r["width"], r["height"]
            f["resolution"] = f"{r['width']}x{r['height']}"


# ------------------------------------------------------------ 화질 계획 ----

def short_side(f: dict) -> int | None:
    w, h = f.get("width"), f.get("height")
    return min(w, h) if w and h else h


def video_levels(info: dict) -> list[dict]:
    """해상도(높이)별로 비트레이트가 가장 높은 영상 포맷 하나씩, 높은 화질 순."""
    by_height: dict[int, dict] = {}
    for f in info.get("formats") or []:
        h = f.get("height")
        if not h or f.get("vcodec") == "none":
            continue
        cur = by_height.get(h)
        if cur is None or (f.get("tbr") or 0) > (cur.get("tbr") or 0):
            by_height[h] = f
    return [by_height[h] for h in sorted(by_height, reverse=True)]


def tier_down(s: int, steps: int) -> int | None:
    """짧은 변 s에서 표준 단계로 steps만큼 내려간 값 (576 → 1단계 480, 2단계 360)."""
    lower = [t for t in TIERS if t < s * 0.95]
    return lower[steps - 1] if len(lower) >= steps else None


def fmt_for(f: dict) -> str:
    """포맷 하나를 고르는 선택식. 소리가 없는 영상 포맷이면 가장 좋은 소리를 붙인다."""
    fid = f["format_id"]
    if f.get("acodec") and f["acodec"] != "none":
        return fid
    return f"{fid}+ba/{fid}"


def res_label(f: dict) -> str:
    return f"{f['width']}×{f['height']}" if f.get("width") else f"{f['height']}p"


def size_label(f: dict, duration) -> str | None:
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:  # HLS는 비트레이트×길이로 추정
        size = f["tbr"] * 1000 / 8 * duration
    return f"~{size / 1048576:.1f}MB" if size else None


def plan(info: dict, option: str) -> dict:
    """옵션 → 받는 방법.

    format: yt-dlp 포맷 선택식
    target: 받은 뒤 ffmpeg로 줄일 짧은 변 픽셀 (None이면 변환 없음)
    steps:  원본 해상도를 몰라서 받은 뒤 확인하고 steps 단계 내려 변환
    """
    if option == "audio":
        return {"format": "ba/b", "audio": True, "detail": "mp3"}
    if option == "best":
        levels = video_levels(info)
        return {"format": "bv*+ba/b", "detail": res_label(levels[0]) if levels else "원본 그대로"}

    m = re.fullmatch(r"h(\d{2,5})", option)
    if m:
        f = next((f for f in video_levels(info) if f["height"] == int(m.group(1))), None)
        if not f:
            raise HTTPException(400, f"{m.group(1)}p 포맷이 없습니다.")
        return {"format": fmt_for(f), "detail": res_label(f)}

    if option not in PRESETS:
        raise HTTPException(400, f"알 수 없는 옵션: {option}")
    steps, _ = PRESETS[option]
    levels = video_levels(info)
    if not levels:  # 해상도 정보가 없는 주소 (m3u8 직접 입력 등)
        return {"format": "bv*+ba/b", "steps": steps,
                "detail": f"원본보다 {'한' if steps == 1 else '두'} 단계 낮게 변환"}

    target = tier_down(short_side(levels[0]), steps)
    if target is None:
        return {"format": None, "detail": "원본이 이미 낮은 화질"}
    # 사이트가 그 단계에 가까운 화질을 주면 그대로 받는다
    for f in levels:
        s = short_side(f)
        if target * 0.75 <= s <= target * 1.05:
            return {"format": fmt_for(f), "detail": res_label(f)}
    # 없으면 목표보다 크면서 가장 작은 화질을 받아 줄인다
    src = min((f for f in levels if short_side(f) >= target), key=short_side, default=levels[0])
    return {"format": fmt_for(src), "target": target, "detail": f"{target}p로 변환"}


# ------------------------------------------------------------ 미리보기 ----

previews: dict[str, dict] = {}  # 썸네일이 없는 영상: 토큰 → 프레임을 뽑을 스트림 정보


def preview_token(info: dict) -> str | None:
    cands = [f for f in info.get("formats") or [] if f.get("url") and f.get("vcodec") != "none"]
    if not cands:
        return None
    token = uuid.uuid4().hex[:12]
    dur = info.get("duration") or 0
    previews[token] = {
        "url": cands[-1]["url"],  # yt-dlp는 포맷을 낮은→높은 화질 순으로 정렬해 둔다
        "headers": cands[-1].get("http_headers") or {},
        "seek": min(10.0, dur / 10) if dur else 0,
    }
    return token


@app.get("/api/preview/{token}")
def preview(token: str):
    p = previews.get(token)
    if not p:
        raise HTTPException(404)
    if "jpg" not in p:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(p["seek"]),
               *ff_headers(p["headers"]), "-i", p["url"], "-frames:v", "1", "-vf", "scale=480:-2", "-f", "image2", "-c:v", "mjpeg", "pipe:1"]
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=40).stdout
        except subprocess.TimeoutExpired:
            out = b""
        if not out:
            raise HTTPException(404, "미리보기를 만들 수 없습니다.")
        p["jpg"] = out
    return Response(p["jpg"], media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


# ------------------------------------------------------------ 정보 조회 ----

class InfoReq(BaseModel):
    url: str


@app.post("/api/info")
def info(req: InfoReq):
    try:
        data = extract(req.url.strip())
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(400, clean_error(e))

    dur = data.get("duration")
    options = []
    for key, label in [("best", "최고 화질"), ("medium", "중화질"), ("low", "저화질"), ("audio", "소리만")]:
        p = plan(data, key)
        options.append({"key": key, "label": label, "detail": p["detail"], "disabled": p["format"] is None})

    levels = video_levels(data)
    resolutions = [{
        "key": f"h{f['height']}",
        "label": res_label(f),
        "detail": " · ".join(x for x in [
            f.get("ext"),
            f"{round(f['tbr'])}kbps" if f.get("tbr") else None,
            size_label(f, dur),
        ] if x),
    } for f in levels] if len(levels) >= 2 else []

    thumb = data.get("thumbnail")
    if not thumb and (tok := preview_token(data)):
        thumb = f"/api/preview/{tok}"

    return {
        "id": data.get("id"),
        "title": data.get("title"),
        "uploader": data.get("uploader") or data.get("channel"),
        "duration": dur,
        "thumbnail": thumb,
        "extractor": data.get("extractor_key") or data.get("extractor"),
        "webpage_url": data.get("webpage_url") or req.url,
        "options": options,
        "resolutions": resolutions,
    }


# -------------------------------------------------------------- 작업 큐 ----

@dataclass
class Job:
    id: str
    url: str
    option: str
    title: str = ""
    name: str = ""  # 사용자가 고친 제목 → 파일 이름에 사용
    file_id: str = ""  # 파일 이름에 넣을 짧은 영상 ID (short_id)
    file_title: str = ""  # 파일 이름에 넣을 정리된 제목
    status: str = "queued"  # queued | downloading | processing | done | error | cancelled
    stage: str = ""
    downloaded: int = 0
    total: int | None = None
    percent: float | None = None
    speed: float | None = None
    eta: int | None = None
    fragments: str | None = None
    filename: str | None = None
    error: str | None = None
    video_id: str | None = None
    created: float = field(default_factory=time.time)
    cancel: bool = False
    targets: set[str] = field(default_factory=set)  # 이 작업이 쓰는 파일 이름들
    proc: subprocess.Popen | None = None  # 변환 중인 ffmpeg

    def public(self) -> dict:
        d = dict(self.__dict__)
        for k in ("cancel", "targets", "proc"):
            d.pop(k)
        return d


jobs: dict[str, Job] = {}
state_lock = threading.Lock()
state_version = 0


def touch(job: Job | None = None, **kw):
    """작업 필드를 바꾸고 상태 버전을 올린다 (SSE가 버전 변화를 보고 전송)."""
    global state_version
    with state_lock:
        for k, v in kw.items():
            setattr(job, k, v)
        state_version += 1


def cleanup_partials(folder: Path, targets: set[str], tries: int = 5):
    """취소한 작업이 쓰던 임시 파일(<대상>.part, .part-FragN.part, .ytdl)만 정리.

    같은 영상을 다른 옵션으로 받는 작업이 동시에 돌 수 있으므로 영상 ID가 아니라
    이 작업의 대상 파일 이름으로 범위를 좁힌다. 윈도우에서는 취소 직후 yt-dlp가
    .part 파일을 아직 열고 있어 PermissionError가 나므로 잠시 뒤 다시 시도한다.
    """
    gc.collect()  # 예외 추적 정보에 묶인 파일 핸들 해제 유도
    left = False
    for name in targets:
        for p in folder.iterdir() if folder.exists() else []:
            if p.name.startswith(name) and (".part" in p.name[len(name):] or p.name == name + ".ytdl"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    left = True
    if left and tries > 1:
        threading.Timer(2.0, cleanup_partials, (folder, targets, tries - 1)).start()


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, check=True, **UTF8,
    ).stdout
    d = json.loads(out)
    s = (d.get("streams") or [{}])[0]
    return {"width": s.get("width"), "height": s.get("height"),
            "duration": float(d.get("format", {}).get("duration") or 0)}


def transcode(job: Job, src: Path, dst: Path, target: int, meta: dict):
    """ffmpeg로 짧은 변을 target 픽셀로 줄인다. 진행률은 -progress 출력으로 계산."""
    vf = f"scale={target}:-2" if meta["width"] < meta["height"] else f"scale=-2:{target}"
    tmp = dst.with_name(dst.stem + ".converting.mp4")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vf", vf,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
           "-progress", "pipe:1", "-nostats", str(tmp)]
    touch(job, status="processing", stage=f"{target}p로 변환", percent=0, speed=None, eta=None, fragments=None)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **UTF8)
    job.proc = proc
    for line in proc.stdout:
        if line.startswith("out_time_us=") and meta["duration"]:
            try:
                sec = int(line.split("=", 1)[1]) / 1e6
            except ValueError:
                continue
            touch(job, percent=min(100.0, sec / meta["duration"] * 100))
    proc.wait()
    job.proc = None
    if job.cancel:
        tmp.unlink(missing_ok=True)
        raise yt_dlp.utils.DownloadCancelled()
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg 변환 실패: " + proc.stderr.read().strip()[-500:])
    tmp.replace(dst)


def run_job(job: Job):
    try:
        _run_job(job)
    except Exception as e:  # noqa: BLE001 - 스레드풀이 예외를 삼키지 않도록
        touch(job, status="error", stage="", error=f"내부 오류: {e!r}", speed=None, eta=None)


def _run_job(job: Job):
    if job.cancel:  # 대기 중에 취소됨
        return
    touch(job, status="downloading", stage="정보 가져오는 중")
    work_dir: Path | None = None
    try:
        info = extract(job.url)
        job.file_id = short_id(info)
        job.file_title = file_title(info)
        if not job.name:  # 화면에는 원래 제목(정리 전)을 보여 준다. 다운로드용 재추출 결과에는 토큰이 다시 들어 있어 쓰지 않는다
            touch(job, title=info.get("title") or job.title)
        p = plan(info, job.option)
        if p["format"] is None:
            raise RuntimeError(p["detail"])
        converts = "target" in p or "steps" in p
        work_dir = WORK / job.id if converts else None

        def on_progress(d: dict):
            if job.cancel:
                raise yt_dlp.utils.DownloadCancelled()
            inf = d.get("info_dict") or {}
            if d.get("filename"):
                job.targets.add(Path(d["filename"]).name)
            if d["status"] == "downloading":
                done, total = d.get("downloaded_bytes") or 0, d.get("total_bytes") or d.get("total_bytes_estimate")
                fi, fc = d.get("fragment_index"), d.get("fragment_count")
                touch(
                    job,
                    status="downloading",
                    video_id=inf.get("id") or job.video_id,
                    stage=inf.get("format_id") or "",
                    downloaded=done,
                    total=total,
                    percent=done / total * 100 if total else None,
                    speed=d.get("speed"),
                    eta=d.get("eta"),
                    fragments=f"{fi}/{fc}" if fc else None,
                )
            elif d["status"] == "finished":
                touch(job, stage=f"{inf.get('format_id', '')} 받기 완료", speed=None, eta=None)

        def on_postprocess(d: dict):
            if d["status"] == "started":
                touch(job, status="processing", stage=d.get("postprocessor") or "후처리", percent=None)

        if p.get("audio"):
            outtmpl = name_tmpl(job, "audio") + ".%(ext)s"
        elif converts:
            outtmpl = "source.%(ext)s"
        else:
            outtmpl = name_tmpl(job, "%(resolution|source)s") + ".%(ext)s"
        opts = base_opts() | {
            "format": p["format"],
            "paths": {"home": str(work_dir or MOVIES)},
            "outtmpl": outtmpl,
            "merge_output_format": "mp4",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}] if p.get("audio") else [],
            "progress_hooks": [on_progress],
            "postprocessor_hooks": [on_postprocess],
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(job.url, download=True)
            path = None
            for rd in info.get("requested_downloads") or []:
                if rd.get("filepath"):
                    path = Path(rd["filepath"])
            if not path or not path.exists():  # 후처리로 확장자가 바뀐 경우 대비
                pattern = ("source.*" if converts
                           else f"{glob.escape(job.name)} [[]*" if job.name
                           else f"*[[]{glob.escape(job.file_id)}[]]*")
                found = sorted(
                    (f for f in (work_dir or MOVIES).glob(pattern) if f.suffix in MEDIA_EXT),
                    key=lambda f: f.stat().st_mtime,
                )
                path = found[-1] if found else None
            if not path:
                raise RuntimeError("받은 파일을 찾지 못했습니다.")

            if converts:
                meta = probe(path)
                target = p.get("target") or tier_down(min(meta["width"], meta["height"]), p["steps"])
                if target is None:  # 원본이 이미 충분히 작음 → 그대로 저장
                    res = f"{meta['width']}x{meta['height']}" if meta["width"] else "source"
                    final = MOVIES / Path(ydl.prepare_filename(info, outtmpl=name_tmpl(job, res) + path.suffix)).name
                    path.replace(final)
                else:
                    final = MOVIES / Path(ydl.prepare_filename(info, outtmpl=name_tmpl(job, f"{target}p") + ".mp4")).name
                    transcode(job, path, final, target, meta)
                path = final
            elif not p.get("audio") and not info.get("height"):
                # yt-dlp가 해상도를 몰라 이름 끝에 source/NA가 들어간 경우 → 실제 해상도로 바꾼다
                meta = probe(path)
                stem = re.sub(r"(?:source|unknown|NA)(\]?)$", f"{meta['width']}x{meta['height']}\\1", path.stem)
                if meta["width"] and stem != path.stem:
                    path = path.replace(path.with_name(stem + path.suffix))

        touch(job, status="done", stage="", percent=100, filename=path.name, speed=None, eta=None)
    except yt_dlp.utils.DownloadCancelled:
        touch(job, status="cancelled", stage="", speed=None, eta=None, fragments=None, percent=None)
        cleanup_partials(MOVIES, job.targets)
    except HTTPException as e:
        touch(job, status="error", stage="", error=e.detail, speed=None, eta=None)
    except yt_dlp.utils.DownloadError as e:
        touch(job, status="error", stage="", error=clean_error(e), speed=None, eta=None)
    finally:
        if work_dir:
            remove_dir(work_dir)


def remove_dir(folder: Path, tries: int = 5):
    """작업 폴더 삭제. 취소 직후에는 .part 파일이 잠겨 있을 수 있어 잠시 뒤 다시 시도한다."""
    gc.collect()
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists() and tries > 1:
        threading.Timer(2.0, remove_dir, (folder, tries - 1)).start()


def name_tmpl(job: Job, res: str) -> str:
    """파일 이름 템플릿(확장자 제외).

    사용자가 제목을 고쳤으면 '<고친 제목> [해상도]', 아니면 '<원래 제목> [ID] 해상도'.
    """
    if job.name:
        return f"{job.name.replace('%', '%%')} [{res}]"
    # 제목·ID는 다운로드 전에 정리해 둔 값을 글자 그대로 넣는다 (다운로드용 재추출 결과에는 토큰이 다시 들어 있음)
    esc = lambda s: s.replace("%", "%%")  # noqa: E731
    return f"{esc(job.file_title)} [{esc(job.file_id)}] {res}"


def file_title(info: dict) -> str:
    """파일 이름에 넣을 정리된 제목 (name_tmpl에서 사용)."""
    return clean_name(info.get("title") or "video")[:80].rstrip(" .") or "video"


# 요청마다 바뀌는 서명·만료 파라미터. 영상 ID 해시에서 빼서 토큰만 바뀐 같은 영상은 같은 ID가 되게 한다
TOKEN_KEYS = {
    "jwt", "token", "access_token", "auth", "sig", "signature", "hmac", "h", "hash", "md5",
    "e", "exp", "expire", "expires", "expiry", "ttl", "st", "sec", "nonce", "policy",
    "key-pair-id", "hdnts", "hdnea", "x-amz-signature", "x-amz-credential", "x-amz-date",
    "x-amz-expires", "x-amz-security-token", "x-amz-signedheaders", "x-amz-algorithm",
}


def short_id(info: dict) -> str:
    """파일 이름에 넣을 짧은 영상 ID.

    Generic 추출기(사이트 전용 추출기가 없는 주소)는 주소 끝부분을 ID로 쓰므로
    `master.m3u8?jwt=…`처럼 토큰이 통째로 들어가 Windows 경로 길이(260자)를 넘는다.
    → 쿼리를 떼고, 강의마다 이름이 같아지지 않게(`master`, `index` …) 주소의 짧은 해시를 붙인다.
    해시에는 호스트·경로와 토큰이 아닌 쿼리(`?v=1` 등)를 넣는다.
    40자가 넘는 ID는 자르지 않고 앞부분 + 전체 ID의 해시로 줄인다 (앞이 같은 다른 영상과 겹치지 않게).
    """
    sha = lambda s: hashlib.sha1(s.encode()).hexdigest()[:8]  # noqa: E731
    vid = str(info.get("id") or "video")
    if is_generic(info):
        u = urllib.parse.urlsplit(page_url(info))
        keep = sorted((k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True)
                      if k.lower() not in TOKEN_KEYS)
        key = u.netloc + u.path + ("?" + urllib.parse.urlencode(keep) if keep else "")
        base = MEDIA_SUFFIX.sub("", vid.split("?")[0]) or "video"
        vid = f"{base[:30]}-{sha(key)}"
    vid = yt_dlp.utils.sanitize_filename(vid)
    return vid if len(vid) <= 40 else f"{vid[:31]}-{sha(vid)}"


def clean_name(name: str) -> str:
    """파일 이름으로 쓸 수 없는 문자(\\ / : * ? \" < > | 등)를 바꾸고 길이를 제한한다."""
    name = yt_dlp.utils.sanitize_filename(name.strip()).strip(" .")
    return name[:120].rstrip(" .")


class JobReq(BaseModel):
    url: str
    option: str = "best"
    title: str = ""
    name: str = ""  # 사용자가 고친 제목 (비어 있으면 원래 제목 사용)


@app.post("/api/jobs")
def create_job(req: JobReq):
    if not (req.option in {"best", "audio"} | set(PRESETS) or re.fullmatch(r"h\d{2,5}", req.option)):
        raise HTTPException(400, f"알 수 없는 옵션: {req.option}")
    name = clean_name(req.name)
    job = Job(id=uuid.uuid4().hex[:10], url=req.url.strip(), option=req.option,
              title=name or req.title, name=name)
    touch(job)
    with state_lock:
        jobs[job.id] = job
    executor.submit(run_job, job)
    return job.public()


@app.get("/api/jobs")
def list_jobs():
    with state_lock:
        return [j.public() for j in sorted(jobs.values(), key=lambda j: j.created, reverse=True)]


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "작업이 없습니다.")
    if job.status == "queued":
        touch(job, status="cancelled")
    job.cancel = True
    if job.proc and job.proc.poll() is None:  # 변환 중이면 ffmpeg 종료
        job.proc.kill()
    return job.public()


@app.delete("/api/jobs")
def clear_finished():
    with state_lock:
        for k in [k for k, j in jobs.items() if j.status in {"done", "error", "cancelled"}]:
            del jobs[k]
    touch()
    return {"ok": True}


@app.get("/api/events")
async def events(request: Request):
    """작업 상태가 바뀔 때마다 전체 목록을 SSE로 보낸다."""

    async def gen():
        last, idle = -1, 0.0
        while not await request.is_disconnected():
            if state_version != last:
                last = state_version
                yield f"data: {json.dumps(list_jobs(), ensure_ascii=False)}\n\n"
                idle = 0.0
            elif idle > 15:
                yield ": keepalive\n\n"
                idle = 0.0
            await asyncio.sleep(0.3)
            idle += 0.3

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


# --------------------------------------------------------------- 파일 ----

def safe_path(name: str) -> Path:
    p = (MOVIES / name).resolve()
    if p.parent != MOVIES or not p.is_file():
        raise HTTPException(404, "파일이 없습니다.")
    return p


@app.get("/api/files")
def list_files():
    items = [
        {"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime,
         "kind": "audio" if p.suffix in {".mp3", ".m4a", ".opus", ".ogg", ".wav"} else "video"}
        for p in MOVIES.iterdir()
        if p.is_file() and p.suffix.lower() in MEDIA_EXT and ".converting." not in p.name
    ]
    return sorted(items, key=lambda x: x["mtime"], reverse=True)


@app.get("/files/{name}")
def get_file(name: str, download: bool = False):
    p = safe_path(name)
    return FileResponse(p, filename=p.name if download else None,
                        content_disposition_type="attachment" if download else "inline")


@app.delete("/api/files/{name}")
def delete_file(name: str):
    safe_path(name).unlink()
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


if __name__ == "__main__":
    import uvicorn

    shutil.rmtree(WORK, ignore_errors=True)  # 지난 실행에서 남은 변환 작업 폴더
    print(f"movie-lab → http://{HOST}:{PORT}  (저장 위치: {MOVIES})")
    uvicorn.run(app, host=HOST, port=PORT)
