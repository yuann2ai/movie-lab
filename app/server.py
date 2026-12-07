"""movie-lab: yt-dlp 라이브러리를 감싼 로컬 전용 다운로드 웹 서버.

실행:  cd app && uv run python server.py   →  http://127.0.0.1:8765
"""
from __future__ import annotations

import asyncio
import gc
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
MOVIES = (ROOT.parent / "movies").resolve()
MOVIES.mkdir(exist_ok=True)

HOST, PORT = "127.0.0.1", 8765
MEDIA_EXT = {".mp4", ".mkv", ".webm", ".mov", ".mp3", ".m4a", ".opus", ".ogg", ".wav"}
# 해상도를 넣어야 같은 영상을 다른 화질로 받을 때 "이미 받음"으로 건너뛰지 않는다
OUT_TEMPLATE = "%(title).80B [%(id)s] %(resolution)s.%(ext)s"
ANSI = re.compile(r"\x1b\[[0-9;]*m")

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


def selector_for(option: str) -> tuple[str, list[dict]]:
    """화면에서 고른 옵션 → (yt-dlp 포맷 선택식, 후처리기 목록)."""
    if option == "best":
        return "bv*+ba/b", []
    if option == "audio":
        return "ba/b", [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}]
    m = re.fullmatch(r"h(\d{2,5})", option)
    if m:
        h = m.group(1)
        return f"bv*[height<={h}]+ba/b[height<={h}]/b", []
    raise HTTPException(400, f"알 수 없는 옵션: {option}")


# ------------------------------------------------------------ 정보 조회 ----

class InfoReq(BaseModel):
    url: str


@app.post("/api/info")
def info(req: InfoReq):
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            data = ydl.extract_info(req.url.strip(), download=False)
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(400, clean_error(e))

    if data.get("_type") == "playlist":
        raise HTTPException(400, "재생목록 주소입니다. 영상 하나의 주소를 넣어 주세요.")

    # 화질(세로 픽셀)별로 가장 비트레이트가 높은 포맷 하나씩
    by_height: dict[int, dict] = {}
    for f in data.get("formats") or []:
        h = f.get("height")
        if not h or f.get("vcodec") == "none":
            continue
        cur = by_height.get(h)
        if cur is None or (f.get("tbr") or 0) > (cur.get("tbr") or 0):
            by_height[h] = f

    options = [{"key": "best", "label": "최고 화질", "detail": "자동 선택"}]
    for h, f in sorted(by_height.items(), reverse=True):
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and f.get("tbr") and data.get("duration"):  # HLS는 비트레이트×길이로 추정
            size = f["tbr"] * 1000 / 8 * data["duration"]
        options.append({
            "key": f"h{h}",
            "label": f"{f.get('width') or '?'}×{h}",
            "detail": " · ".join(x for x in [
                f.get("ext"),
                f"{round(f['tbr'])}kbps" if f.get("tbr") else None,
                f"~{size / 1048576:.1f}MB" if size else None,
            ] if x),
        })
    options.append({"key": "audio", "label": "소리만", "detail": "mp3"})

    return {
        "id": data.get("id"),
        "title": data.get("title"),
        "uploader": data.get("uploader") or data.get("channel"),
        "duration": data.get("duration"),
        "thumbnail": data.get("thumbnail"),
        "extractor": data.get("extractor_key") or data.get("extractor"),
        "webpage_url": data.get("webpage_url") or req.url,
        "options": options,
    }


# -------------------------------------------------------------- 작업 큐 ----

@dataclass
class Job:
    id: str
    url: str
    option: str
    title: str = ""
    status: str = "queued"  # queued | downloading | processing | done | error | cancelled
    stage: str = ""
    downloaded: int = 0
    total: int | None = None
    speed: float | None = None
    eta: int | None = None
    fragments: str | None = None
    filename: str | None = None
    error: str | None = None
    video_id: str | None = None
    created: float = field(default_factory=time.time)
    cancel: bool = False
    targets: set[str] = field(default_factory=set)  # 이 작업이 쓰는 파일 이름들

    def public(self) -> dict:
        d = dict(self.__dict__)
        d.pop("cancel")
        d.pop("targets")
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


def cleanup_partials(targets: set[str], tries: int = 5):
    """취소한 작업이 쓰던 임시 파일(<대상>.part, .part-FragN.part, .ytdl)만 정리.

    같은 영상을 다른 옵션으로 받는 작업이 동시에 돌 수 있으므로 영상 ID가 아니라
    이 작업의 대상 파일 이름으로 범위를 좁힌다. 윈도우에서는 취소 직후 yt-dlp가
    .part 파일을 아직 열고 있어 PermissionError가 나므로 잠시 뒤 다시 시도한다.
    """
    gc.collect()  # 예외 추적 정보에 묶인 파일 핸들 해제 유도
    left = False
    for name in targets:
        for p in MOVIES.iterdir():
            if p.name.startswith(name) and (".part" in p.name[len(name):] or p.name == name + ".ytdl"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    left = True
    if left and tries > 1:
        threading.Timer(2.0, cleanup_partials, (targets, tries - 1)).start()


def run_job(job: Job):
    try:
        _run_job(job)
    except Exception as e:  # noqa: BLE001 - 스레드풀이 예외를 삼키지 않도록
        touch(job, status="error", stage="", error=f"내부 오류: {e!r}", speed=None, eta=None)


def _run_job(job: Job):
    if job.cancel:  # 대기 중에 취소됨
        return
    fmt, pps = selector_for(job.option)

    def on_progress(d: dict):
        if job.cancel:
            raise yt_dlp.utils.DownloadCancelled()
        info = d.get("info_dict") or {}
        if d.get("filename"):
            job.targets.add(Path(d["filename"]).name)
        if d["status"] == "downloading":
            fi, fc = d.get("fragment_index"), d.get("fragment_count")
            touch(
                job,
                status="downloading",
                video_id=info.get("id") or job.video_id,
                title=info.get("title") or job.title,
                stage=info.get("format_id") or "",
                downloaded=d.get("downloaded_bytes") or 0,
                total=d.get("total_bytes") or d.get("total_bytes_estimate"),
                speed=d.get("speed"),
                eta=d.get("eta"),
                fragments=f"{fi}/{fc}" if fc else None,
            )
        elif d["status"] == "finished":
            touch(job, stage=f"{info.get('format_id', '')} 받기 완료", speed=None, eta=None)

    def on_postprocess(d: dict):
        if d["status"] == "started":
            touch(job, status="processing", stage=d.get("postprocessor") or "후처리")

    opts = base_opts() | {
        "format": fmt,
        "paths": {"home": str(MOVIES)},
        "outtmpl": OUT_TEMPLATE.replace("%(resolution)s", "audio") if job.option == "audio" else OUT_TEMPLATE,
        "merge_output_format": "mp4",
        "postprocessors": pps,
        "progress_hooks": [on_progress],
        "postprocessor_hooks": [on_postprocess],
    }

    touch(job, status="downloading", stage="정보 가져오는 중")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(job.url, download=True)
        path = None
        for rd in info.get("requested_downloads") or []:
            if rd.get("filepath"):
                path = Path(rd["filepath"])
        if not path or not path.exists():  # 후처리로 확장자가 바뀐 경우 대비
            found = sorted(
                (p for p in MOVIES.glob(f"*[[]{info['id']}[]]*") if p.suffix in MEDIA_EXT),
                key=lambda p: p.stat().st_mtime,
            )
            path = found[-1] if found else None
        touch(job, status="done", stage="", title=info.get("title") or job.title,
              filename=path.name if path else None, speed=None, eta=None)
    except yt_dlp.utils.DownloadCancelled:
        touch(job, status="cancelled", stage="", speed=None, eta=None, fragments=None)
        cleanup_partials(job.targets)
    except Exception as e:  # noqa: BLE001 - 어떤 오류든 화면에 보여 준다
        touch(job, status="error", stage="", error=clean_error(e), speed=None, eta=None)


class JobReq(BaseModel):
    url: str
    option: str = "best"
    title: str = ""


@app.post("/api/jobs")
def create_job(req: JobReq):
    selector_for(req.option)  # 잘못된 옵션은 여기서 400
    job = Job(id=uuid.uuid4().hex[:10], url=req.url.strip(), option=req.option, title=req.title)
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
        for p in MOVIES.iterdir() if p.is_file() and p.suffix.lower() in MEDIA_EXT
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

    print(f"movie-lab → http://{HOST}:{PORT}  (저장 위치: {MOVIES})")
    uvicorn.run(app, host=HOST, port=PORT)
