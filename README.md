# movie-lab

[yt-dlp](https://github.com/yt-dlp/yt-dlp)를 라이브러리로 감싼 **내 PC 전용** 영상 다운로드 웹 도구입니다.
주소를 넣고 화질을 고르면 진행률을 실시간으로 보면서 받고, 받은 파일은 화면에서 바로 재생할 수 있습니다.

> 본인이 올린 영상이나 저작권자가 허락한 영상만 받아 주세요.
> 서버는 `127.0.0.1`에서만 열리며 인터넷 공개용으로 만들지 않았습니다.

## 기능

- **주소 조회:** 제목, 길이, 썸네일, 받을 수 있는 화질을 보여 줍니다. yt-dlp가 지원하는 사이트 전부와 `.m3u8` 주소를 직접 넣는 것까지 됩니다.
- **화질 고르기:** `최고 화질`(기본) · `중화질` · `저화질` · `소리만(mp3)`
  - 중화질은 원본보다 한 단계, 저화질은 두 단계 낮은 표준 해상도입니다 (예: 1080p → 720p / 480p).
  - 사이트가 그 해상도를 따로 주면 그대로 받고, 없으면 받은 뒤 ffmpeg로 줄입니다.
  - 해상도가 여러 개인 사이트는 `해상도 직접 고르기`에서 정확히 고를 수 있습니다.
- **모르는 해상도 채우기:** m3u8 조각 목록(`index-v1-a1.m3u8` 같은)을 직접 넣으면 yt-dlp는 해상도를 `unknown`으로 둡니다.
  해상도는 마스터 목록에만 적혀 있기 때문입니다. 이럴 때 조회 단계에서 ffprobe로 스트림 앞부분을 읽어 해상도·코덱을 채우므로,
  화면에 `1920×1080`, `720p로 변환`처럼 정확히 표시되고 파일 이름에도 실제 해상도가 들어갑니다(조회가 1~2초 늘어남).
- **제목 고쳐 쓰기:** 조회 화면의 제목 칸을 고치면 그 이름으로 저장됩니다. m3u8 직접 입력처럼 제목이 `index-v1-a1`로 나올 때 유용합니다.
  - 고친 제목은 `03강 React 기초 [1280x720].mp4`, 고치지 않으면 `원래 제목 [ID] 1280x720.mp4` 형식입니다.
  - 파일 이름에 쓸 수 없는 문자(`: ? / \ * " < > |`)는 비슷한 전각 문자로 바뀝니다.
- **썸네일 대신 미리보기:** 썸네일이 없는 주소(m3u8 직접 입력 등)는 영상에서 프레임 하나를 뽑아 보여 줍니다.
- **작업 관리:** 두 개까지 동시에 받습니다. 진행률·속도·남은 시간이 실시간으로 표시되고(SSE), 받는 중이든 변환 중이든 취소할 수 있습니다.
- **파일 관리:** `movies/` 폴더의 파일을 재생·저장·삭제할 수 있습니다.

## 준비물

| 도구 | 용도 | 설치 (Windows) |
|---|---|---|
| [uv](https://docs.astral.sh/uv/) | 파이썬 환경과 의존성 관리 | `winget install astral-sh.uv` |
| [ffmpeg](https://ffmpeg.org/) | 영상·소리 합치기, mp3 변환, 화질 변환, 미리보기 | `winget install Gyan.FFmpeg` |

ffmpeg와 ffprobe를 `PATH`에서 찾을 수 있어야 합니다.

## 실행

```powershell
cd app
uv run python server.py
```

브라우저에서 http://127.0.0.1:8765 를 엽니다. 받은 파일은 저장소 루트의 `movies/`에 쌓입니다(git에는 올라가지 않음).

## 구조

```
app/
  server.py          FastAPI 서버: 조회 API, 화질 계획, 작업 큐, SSE, 파일 제공
  static/index.html  화면 (HTML 한 장, 라이트/다크 모드)
  pyproject.toml     의존성: fastapi, uvicorn, yt-dlp[default]
movies/              받은 파일 (git 제외)
```

### 동작 그림

**전체 구조**

```mermaid
flowchart LR
    UI["브라우저 화면<br/>static/index.html"]

    subgraph Server["server.py (FastAPI, 127.0.0.1:8765)"]
        API["조회 · 작업 · 파일 API"]
        Pool["작업 실행기<br/>동시에 2개"]
        Store[("작업 목록<br/>메모리")]
        SSE["실시간 상태 (SSE)"]
    end

    YDL["yt-dlp"]
    FF["ffmpeg / ffprobe"]
    Site["영상 사이트 · m3u8"]
    Disk[("movies/")]

    UI -->|요청| API
    API -->|작업 등록| Pool
    Pool -->|진행률| Store
    Store --> SSE
    SSE -->|상태 전송| UI
    API -->|조회| YDL
    API -->|해상도 확인 · 미리보기| FF
    Pool -->|다운로드| YDL
    Pool -->|변환| FF
    YDL <--> Site
    FF <--> Site
    YDL --> Disk
    FF --> Disk
    API <-->|재생 · 저장 · 삭제| Disk
```

**주소 조회**

```mermaid
flowchart TD
    A["주소 입력"] --> B["yt-dlp로 영상 정보 조회"]
    B --> C{"재생목록인가?"}
    C -->|예| X["오류 안내"]
    C -->|아니오| D["주소에서 나온 제목·ID의 토큰 제거"]
    D --> E{"해상도 정보가 있나?"}
    E -->|없음| F["ffprobe로 해상도·코덱 확인"]
    E -->|있음| G["화질 옵션 계산"]
    F --> G
    G --> H{"썸네일이 있나?"}
    H -->|있음| I["썸네일 표시"]
    H -->|없음| J["ffmpeg로 프레임 하나를 뽑아 표시"]
```

**다운로드**

```mermaid
flowchart TD
    A["작업 시작"] --> B["영상 정보 다시 조회<br/>파일 이름·받는 방법 결정"]
    B --> C{"고른 화질"}
    C -->|"소리만"| D["소리를 받아 mp3로 변환"]
    C -->|"최고 화질, 또는 사이트가<br/>그 화질을 주는 경우"| E["movies/에 바로 받기"]
    C -->|"사이트에 없는 중·저화질"| F["임시 폴더에 원본 받기"]
    E --> G["해상도를 몰랐으면<br/>파일 이름에 실제 해상도 넣기"]
    F --> H{"원본이 이미<br/>충분히 작은가?"}
    H -->|예| I["그대로 movies/로 옮기기"]
    H -->|아니오| J["ffmpeg로 줄여서 movies/에 저장"]
    D --> Z["완료"]
    G --> Z
    I --> Z
    J --> Z
```

**작업 상태**

```mermaid
stateDiagram-v2
    state "대기 (queued)" as queued
    state "받는 중 (downloading)" as downloading
    state "처리 중 (processing)" as processing
    state "완료 (done)" as done
    state "취소 (cancelled)" as cancelled
    state "오류 (error)" as error

    [*] --> queued
    queued --> downloading
    downloading --> processing: 합치기 · 변환
    downloading --> done
    processing --> done
    queued --> cancelled
    downloading --> cancelled
    processing --> cancelled
    downloading --> error
    processing --> error
```

### API

| 메서드 | 경로 | 설명 |
|---|---|---|
| `POST` | `/api/info` | `{url}` → 제목·썸네일·화질 옵션 |
| `POST` | `/api/jobs` | `{url, option, name?}` 작업 시작. option: `best` `medium` `low` `audio` `h<높이>`, name: 저장할 제목(선택) |
| `GET` | `/api/jobs` | 작업 목록 |
| `POST` | `/api/jobs/{id}/cancel` | 작업 취소 |
| `DELETE` | `/api/jobs` | 끝난 작업 지우기 |
| `GET` | `/api/events` | 작업 상태 실시간 스트림 (SSE) |
| `GET` | `/api/files` | 받은 파일 목록 |
| `GET` | `/files/{name}` | 파일 재생 (`?download=true`면 내려받기) |
| `DELETE` | `/api/files/{name}` | 파일 삭제 |
| `GET` | `/api/preview/{token}` | 썸네일이 없는 영상의 미리보기 프레임 |

## yt-dlp는 m3u8 주소를 어떻게 찾을까

Dailymotion 주소를 넣으면 yt-dlp의 Dailymotion 추출기가 플레이어가 하는 일을 똑같이 따라 합니다.

1. 플레이어 스크립트에 공개로 들어 있는 클라이언트 ID로 손님용 **접근 토큰**을 받습니다.
2. 그 토큰으로 영상 **메타데이터**(제목, 길이, 지역 제한 등)를 조회합니다.
3. 플레이어 전용 메타데이터 주소를 부르면 `qualities.auto[].url`에 서명(`?sec=...`)이 붙은 **마스터 m3u8**이 들어 있습니다.
4. 마스터 m3u8에서 화질별 하위 목록을 읽고, 고른 화질의 조각(.ts)들을 받아 하나로 이어 붙입니다.

서명은 요청할 때마다 새로 만들어지고 금방 만료되므로, m3u8 주소를 직접 넣기보다 영상 페이지 주소를 넣는 편이 안정적입니다.
사이트가 내부 API를 바꾸면 추출기가 깨지는데, 그럴 때는 `uv lock --upgrade-package yt-dlp && uv sync`로 yt-dlp를 업데이트합니다.

## 알려진 한계

- 작업 목록은 서버 메모리에만 있어서 서버를 다시 켜면 사라집니다(받은 파일은 남음).
- 화질 변환은 CPU(libx264)로 하므로 긴 영상은 시간이 걸립니다.
- 로그인이 필요한 사이트, YouTube처럼 자바스크립트 실행 환경이 필요한 사이트는 아직 확인하지 않았습니다.
- Windows에서만 확인했습니다.
