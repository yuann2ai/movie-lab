@common/SESSION_RULES.md

# claude_pjt

프로젝트마다 브랜치·워크트리 하나 (`number-lab`, `self-lab`, ...). `master`는 공통 파일(`common/`)만 갖는다.
새 프로젝트를 시작하면 이 아래에 프로젝트 설명과 규칙을 적는다. 공통 사용법은 `common/README.md`.

## movie-lab

yt-dlp를 라이브러리로 감싼 **로컬 개인용** 영상 다운로드 웹 도구 (FastAPI + 단일 HTML).

- 실행: `cd app; uv run python server.py` → http://127.0.0.1:8765 (127.0.0.1에만 바인딩, 외부 공개 안 함)
- 구조: `app/server.py`(API·작업 큐·SSE), `app/static/index.html`(화면), 받은 파일은 `movies/`(git 제외)
- 필요 도구: uv, ffmpeg(PATH에 있어야 병합·mp3 변환 가능)
- 결정
  - 추출은 직접 구현하지 않고 yt-dlp에 맡긴다 (사이트별 추출기 유지보수 비용 때문).
  - 인터넷 공개 서비스로 만들지 않는다 (저작권·약관·서버 IP 차단 위험).
  - 파일 이름에 해상도를 넣는다: 같은 영상을 다른 화질로 받을 때 "이미 받음"으로 건너뛰지 않게.
    이름 규칙은 `name_tmpl()` 한 곳에서 정한다: 사용자가 제목을 고치면 `<제목> [해상도]`, 아니면 `<제목> [ID] 해상도`.
    고친 제목은 `clean_name()`(yt-dlp `sanitize_filename`)으로 정리하고, outtmpl에 넣을 때 `%`를 `%%`로 바꾼다.
  - Generic 추출기는 주소 끝의 **마지막 점** 앞까지를 ID·제목으로 쓴다. 토큰 주소(`master.m3u8?jwt=aaa.bbb.ccc`)면
    토큰 전체(수백 자)가 들어가 Windows 경로 260자를 넘어 다운로드가 실패했다.
    → `tidy_generic()`이 쿼리를 떼고(주소에서 나온 값만. 페이지 제목의 `?`는 그대로),
    `short_id()`가 `<이름>-<sha1 8자>`로 만든다. 해시 = 호스트 + 경로 + 토큰이 아닌 쿼리(`TOKEN_KEYS` 제외).
    (강의마다 `master`로 같아지거나 `watch?v=1`·`?v=2`가 겹쳐 "이미 받음"으로 건너뛰는 것 방지,
    `TOKEN_KEYS`에 든 서명·만료 값만 바뀐 같은 영상은 같은 ID. 토큰이 경로나 호스트에 있는 CDN이면 매번 ID가 달라진다.)
    40자 넘는 ID는 자르지 않고 `앞 31자-전체 해시`로 줄인다 (앞부분이 같은 다른 영상과 겹치지 않게).
    파일 이름의 제목·ID는 다운로드 전에 정리한 값(`job.file_title`=`file_title()`, `job.file_id`)을 글자 그대로 쓴다.
    화면에 보이는 제목은 정리 전 원래 제목이다.
  - ffmpeg/ffprobe 출력은 `UTF8`(encoding="utf-8")로 읽는다. Windows 기본 cp949로 읽으면 오류 메시지가 깨진다.
  - 로그인이 필요한 유료 강의 사이트(패스트캠퍼스 등)용 전용 추출기는 만들지 않는다 (약관·계정 제한 위험).
    사용자가 개발자도구에서 찾은 m3u8을 넣고 제목을 고쳐 저장하는 흐름으로 쓴다.
  - 화질 프리셋: 최고(기본)/중/저. 중·저 = 원본 짧은 변 기준 표준 단계(`TIERS`)에서 한·두 단계 아래.
    사이트가 가까운 화질을 주면 그대로 받고, 없거나 해상도를 모르면(m3u8 직접 입력) 받은 뒤 ffmpeg로 줄인다 (`plan()`).
  - 썸네일이 없으면 ffmpeg로 프레임을 뽑아 `/api/preview/{token}`으로 보여 준다.
  - 어떤 포맷에도 높이 정보가 없으면(m3u8 조각 목록 직접 입력) `fill_resolutions()`가 ffprobe로 해상도·코덱을 채운다.
    사이트가 해상도를 주는 경우(Dailymotion 등)에는 건너뛴다. 받은 파일 이름의 `source`/`NA`도 실제 해상도로 바꾼다.
- 사용자 파일: `movies/`에 사용자가 실제로 받은 영상이 있다. 테스트는 `movielab-test`처럼 겹치지 않는 이름으로,
  사용자가 띄운 8765 서버와 겹치지 않게 다른 포트(`uv run uvicorn server:app --port 8766`)에서 한다.
- 테스트: 토큰 주소는 `<폴더>/master.m3u8?jwt=<점이 2개 든 긴 문자열>`로 흉내 낸다 (점이 없으면 버그가 재현되지 않음).
  해상도 정보 없는 단일 화질 HLS는 ffmpeg `testsrc2` + `-f hls`로 만들어 `python -m http.server`로 띄워서 확인했다.
  테스트 결과물을 `movies/`에 남기지 말 것 (사용자 파일과 이름이 겹칠 수 있음).
  Windows에서 파이썬으로 한글 JSON을 만들어 curl에 넘길 때는 `ensure_ascii=True`(기본값)로 — 아니면 cp949로 나가 422가 난다.
- 주의 (윈도우): 취소 직후 yt-dlp가 `.part` 파일을 열고 있어 바로 지울 수 없다 → `cleanup_partials`가 재시도한다.
  정리 범위는 영상 ID가 아니라 그 작업의 대상 파일 이름으로 좁힌다 (같은 영상을 동시에 받는 다른 작업 보호).
