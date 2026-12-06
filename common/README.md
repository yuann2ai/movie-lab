# common/ — 모든 프로젝트 공통

| 파일 | 용도 |
| --- | --- |
| `SESSION_RULES.md` | 모든 세션이 따르는 규칙 (시작 확인, 커밋, HANDOFF 갱신). 루트 `CLAUDE.md`가 `@common/SESSION_RULES.md`로 불러옴 |
| `HANDOFF_TEMPLATE.md` | `docs/HANDOFF.md` 틀과 작성 요령 |

## 새 프로젝트 시작

1. Orca에서 이 저장소(`claude_pjt`)에 **새 워크트리** 만들기 → `master`에서 갈라지므로 `common/`과 `CLAUDE.md`가 이미 들어 있음
2. 그 워크트리에서 세션을 열고 작업
3. 루트 `CLAUDE.md`에 프로젝트 설명·규칙을 덧붙임 (맨 위 `@common/SESSION_RULES.md` 줄은 유지)
4. 세션이 끝나 갈 때 "핸드오프 써줘" → `docs/HANDOFF.md`

## 이어서 작업 (다음 세션)

- Orca 사이드바에서 **기존 워크트리**(예: `number-lab`)를 선택하고 그 안에서 새 에이전트 세션을 연다.
  "새 워크트리"를 만들면 빈 `master`에서 시작해서 이전 작업이 안 보인다.
- 첫 메시지: `docs/HANDOFF.md 보고 이어서 진행해줘`

## 기존 프로젝트 브랜치에 common/ 들여오기

그 프로젝트의 워크트리에서:

```powershell
git merge master
```

`CLAUDE.md`가 이미 있으면 충돌이 난다 → 프로젝트 쪽 내용을 살리고 맨 위에 `@common/SESSION_RULES.md` 한 줄을 넣어 해결.

## 새 PC 환경 설정 (전역 스킬)

저장소 밖(`~/.claude`, `~/.agents`)에 설치되므로 PC마다 한 번 실행. 설치 후 새 세션부터 적용.

```powershell
uv tool install graphifyy; graphify install                  # /graphify 스킬 (전역) + ~/.claude/CLAUDE.md 3줄 생성
npx -y skills add vercel-labs/skills --skill find-skills -g -y   # find-skills (Snyk Med Risk 경고 1건 있음)
npx -y skills add heygen-com/hyperframes -g -y                   # HyperFrames (HTML→MP4) 스킬 묶음 10개
```

- 필요: Python 3.11.5–3.14, `uv`, Node (HyperFrames는 22+), HyperFrames 렌더링에는 FFmpeg
- 그래프는 프로젝트별: 원하는 워크트리에서 `/graphify .` → `graphify-out/` 생성 (커밋 여부는 프로젝트마다 결정)

## 잘못 만든 워크트리 지우기

Orca 사이드바 우클릭으로 안 지워지면 CLI로 (워크트리 안에서 실행 중인 에이전트 세션·터미널을 먼저 닫을 것):

```powershell
$orca = "$env:LOCALAPPDATA\Programs\orca\resources\bin\orca.exe"
& $orca worktree list --json                       # 이름·경로 확인
& $orca worktree rm --worktree "path:C:/Users/omen_yuann/orca/workspaces/claude_pjt/<이름>" --delete-branch --json
```

- `--delete-branch`: 다른 브랜치에 이미 합쳐진 브랜치만 지움 (안 합쳐진 작업은 남겨 둠)
- 세션·터미널이 아직 살아 있다고 거부하면 닫고 다시. 커밋 안 된 변경까지 버려도 될 때만 `--force`
