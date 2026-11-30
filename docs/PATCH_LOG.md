# US Alpha Radar — 버전별 패치 & 안전 롤백 기록부 (`PATCH_LOG`)

비공개 성적표 저장소 `jjangna0817-hue/us-alpha-radar-logs`의 `PATCH_HISTORY.md` 및 `reports/YYYY-MM-DD.md`(`## 5. Version (git_commit) Cumulative Scorecard`)와 1:1로 연동됩니다.

---

## 안전 배포 & 롤백 원칙 (필독)

> **절대 원칙**: 우분투 서버의 `deploy/ubuntu/update.sh`는 2분마다 `git pull --ff-only origin main`을 실행합니다.
> **`main` 브랜치에 `git reset --hard` 또는 `git push --force`를 절대 수행하지 마세요.**

1. **방법 A — 0초 설정 롤백 (코드 배포 불필요)**
   - 웹 대시보드(`:8788`)의 `0초 전략 파라미터 토글` 또는 `.env` 수정만으로 모든 전략 수치·트랙 ON/OFF를 즉시 원복할 수 있습니다.
2. **방법 B — 원자적 `git revert` 롤백 (2분 내 서버 자동 반영)**
   - 기능별 원자적 커밋 → PR `--merge` 원칙을 유지하므로, 특정 기능이 기대값을 깎는 것으로 확인되면 해당 커밋 SHA만 `git revert <SHA>` 하여 PR 머지합니다.
3. **데이터 기반 변경 규율**
   - 최소 **5~10거래일(체결 20~30건 이상)** 표본이 쌓이기 전까지 승률 착시용 조건 추가나 파라미터 과최적화(Overfitting)를 금지합니다.

---

## 버전 타임라인 요약

| 버전 태그 | 날짜 | 기준 커밋 | 상태 | 핵심 설계 요약 | 실전 모의 성적 |
|---|---|---|---|---|---|
| `v2026.11.30-baseline` | 2026-11-30 | 초기 기준선 | 가동 시작 (Baseline) | 한국판 7중 격리 · SEC `8-K` 본문 추출+희석공시 하드차단 · 메가캡 직접매수 차단 · `2nd_core`(`diffusion` 단독 차단) + `direct_8k` · `09:40 ET` 확인 매수 · `T+1` USD 가상계좌 + `paper-api` 하드락 · 무결성 3일 백필 | 측정 예정 |

---

## 상세 내역

### `v2026.11.30-baseline` — US Alpha Radar v1 초기 기준선 구축

- **핵심 반영 사항**:
  1. **한국판(`news-alpha-radar`) 7중 완전 격리**: 포트 `8788`, `/tmp/us-alpha-radar-update.lock`, `us-alpha-*.service`, `data/bin/cloudflared` + `--metrics 127.0.0.1:0`, 별도 GCP Gemini 키 및 별도 텔레그램 봇 검증(`install.sh`).
  2. **SEC `Form 8-K` + US RSS 수집 정제**: `Item 1.01 / 2.02 / 7.01 / 8.01` 본문 핵심 스니펫 추출 및 유상증자(`ATM`·공모·전환사채)·상장폐지 경고 하드 배제.
  3. **확인 매수 & PEAD 3거래일 스윙**: `09:40~15:30 ET` 진입창, 당일 시가 `+0.4%` & 기준가 `+0.3%` 돌파 확인, 본전보호(`+3.5% → +0.4%`), 고점 트레일링(`+6.0% / -2.2%p`), 실적발표 도박 회피 가드.
  4. **백필 불변성 보장**: `us_report_sync.merge_backfill_returns_only`로 `ret_15m / ret_close / ret_next_close / ret_3d_close` 병합 시 과거 `account`·`open_positions`·`today_funnel`·`config_snapshot`·`skip_reason_hint` 100% 보존.
