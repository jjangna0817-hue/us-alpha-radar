# 🇺🇸 우분투 노트북 병행 설치 가이드 (`UBUNTU_US_GUIDE.md`)

현재 주간에 가동 중인 한국판(`~/news-alpha-radar`, 포트 `8787`)을 **단 한 줄도 건드리지 않고** 같은 우분투 노트북에 미국판(`~/us-alpha-radar`, 포트 `8788`)을 나란히 설치·운영하는 안내서입니다.

---

## 1. 설치 전 필수 준비물 3가지 (충돌 방지 핵심)

> [!CAUTION]
> **Gemini 무료 할당량(RPD) 시간대 충돌 주의**
> Gemini 무료 일일 한도는 **태평양 자정(`00:00 PT` = 한국 `17:00 KST` / 서머타임 `16:00 KST`)**에 리셋됩니다.
> 미국장이 먼저(`23:30~06:00 KST`) 돌고 한국장이 이어서(`08:00~15:30 KST`) 열리므로, 한국판과 같은 GCP 프로젝트 키를 넣으면 아침 한국장 피크타임에 한국봇이 `HTTP 429`로 멈춥니다.

1. **미국봇 전용 Gemini API 키**: 한국판과 **다른 구글 계정(별도 GCP 프로젝트)**에서 무료 발급 (`https://aistudio.google.com/apikey`)
2. **미국봇 전용 텔레그램 봇 토큰 & Chat ID**: 텔레그램 `@BotFather`에서 `/newbot`으로 신규 발급 (예: `US Alpha Radar Bot`) 후 봇에게 아무 메시지나 1번 전송
3. **SEC EDGAR 연락처 이메일**: 본인 이메일 주소 (예: `myemail@gmail.com` — SEC 공식 정책상 `User-Agent` 헤더 기재 필수)
4. *(선택)* **비공개 성적표 백업 토큰**: GitHub `Fine-grained Personal Access Token` (`us-alpha-radar-logs` 저장소에 대해 `Contents: Read and write` 권한만 부여)

---

## 2. 원클릭 설치 명령어 (우분투 터미널 복사·붙여넣기)

```bash
git clone https://github.com/jjangna0817-hue/us-alpha-radar.git ~/us-alpha-radar
bash ~/us-alpha-radar/deploy/ubuntu/install.sh
```

설치 완료 후 `.env`에 준비한 3가지 필수 항목을 입력하고 재시작합니다:

```bash
nano ~/us-alpha-radar/.env
# GEMINI_API_KEY, SEC_USER_AGENT_EMAIL, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 입력 후 저장(Ctrl+O, Enter, Ctrl+X)

systemctl --user restart us-alpha-radar.service us-alpha-dashboard.service us-alpha-tunnel.service
```

---

## 3. 한국판 vs 미국판 완전 격리 대조표

| 구분 | 한국판 (주간 가동 유지) | 미국판 (야간 신규 가동) |
|---|---|---|
| 설치 경로 | `~/news-alpha-radar` | `~/us-alpha-radar` |
| 업데이터 락 | `/tmp/news-alpha-radar-update.lock` | `/tmp/us-alpha-radar-update.lock` |
| 웹 대시보드 포트 | `8787` | **`8788`** |
| systemd 서비스 | `news-alpha-*.service` | **`us-alpha-*.service`** |
| 터널 바이너리 / 메트릭 | `~/.local/bin/cloudflared` | `~/us-alpha-radar/data/bin/cloudflared` (`--metrics 127.0.0.1:0`) |

---

## 4. 자주 쓰는 점검 명령어 & 텔레그램 명령어

### 우분투 터미널
```bash
# 미국판 서비스 상태 확인
systemctl --user status us-alpha-radar us-alpha-dashboard us-alpha-tunnel us-alpha-updater.timer

# 실시간 데몬 로그 확인
journalctl --user -u us-alpha-radar -f
```

### 미국 전용 텔레그램 봇 채팅창 명령어
- `/link` 또는 `대시보드`: 외부 HTTPS 보안 접속 링크 즉시 안내
- `/pw` 또는 `비밀번호`: 자동 생성된 12자리 대시보드 접속 비밀번호 확인
- `/report` 또는 `성적표`: 현재 USD 자산·보유 포지션·당일 청산 요약 즉시 수신
- `/reconnect` 또는 `새링크`: Cloudflare 외부 터널 즉시 재발급
