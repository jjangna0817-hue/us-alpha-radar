# 🇺🇸 US Alpha Radar (`us-alpha-radar`)

**SEC EDGAR `Form 8-K` 실시간 공시 & 미국 주요 속보 기반 2차 밸류체인(`2nd-Order Core`) · 중소형 하드 촉매 PEAD 모의 자동매매 데몬**

동일 우분투 노트북에서 주간에 가동 중인 한국판(`jjangna0817-hue/news-alpha-radar`, 포트 `8787`)과 **7중 완전 격리(저장소 · 경로/락 · systemd 유닛 · 포트 `8788` · `cloudflared` 바이너리/메트릭 포트 · 별도 GCP Gemini 키 · 별도 텔레그램 봇)** 되어 야간 미국장(`09:30~16:00 ET`)에서 무인 가동됩니다.

---

## 핵심 아키텍처 요약

- **유지비 0원 경량 구조**: Python `3.11+` 표준 라이브러리 전용(외부 `pip` 패키지 **0개**).
- **수집 및 노이즈 원천 차단 ([`us_sec_rss.py`](./us_sec_rss.py))**:
  - SEC EDGAR `Form 8-K` 공식 피드 + 본문 핵심 단락(`<= 2.6KB`) 추출 (`User-Agent` 및 초당 요청 제한 엄수)
  - 유상증자(`ATM / Underwritten Public Offering`), 전환사채, 계속기업 불확실성(`Going Concern`), 상장폐지 경고 등 희석성 악재 하드 필터링
  - 미국 주요 보도자료·속보 RSS(GlobeNewswire, CNBC, MarketWatch, Nasdaq, Yahoo Finance) 헤드라인 유사도 클러스터링
- **타겟 유니버스 & 2-Track 알파 엔진 ([`us_radar.py`](./us_radar.py), [`us_paper_trader.py`](./us_paper_trader.py))**:
  - 메가캡(`> $50B`, NVDA/AAPL/MSFT 등) **직접 매수 100% 금지** → 공급망 촉매 원천으로만 활용
  - 매수 대상: 주가 `>= $5`, 일평균 거래대금 `>= $5M`, 시총 `$300M ~ $15B` 미국 상장 보통주(OTC·워런트·유닛 제외)
  - **Track A (`2nd_core`)**: 빅테크/산업 촉매의 **2차 핵심 수혜주(`role="core"` + 본업직결)** 만 편입 (`diffusion` 단독 후보 기본 차단)
  - **Track B (`direct_8k`)**: 언더커버 중소·중견주의 비희석성 하드 촉매 `8-K` 직접 진입 (대시보드 토글 지원)
- **확인 매수 & PEAD 단기 스윙**:
  - 개장 직후 10분 호가 혼란 회피 → **`09:40 ~ 15:30 ET`** 구간에서 **`당일 시가 +0.4%` & `기준가 +0.3%` 양전환 돌파 확인 시 진입**
  - 본전보호(`+3.5% → +0.4%`) + 고점 트레일링(`+6.0% / -2.2%p`) + **기본 최대 3거래일 PEAD 스윙 보유**(PDT 회피, `T+1` 현금계좌 결제 시뮬레이션 기본 활성, 당일 청산 토글 지원)
  - `AlpacaPaperClient` 연동 시 `https://paper-api.alpaca.markets` 도메인 코드 레벨 하드락으로 실전 오발주 원천 차단
- **아침 1장 감독 UX ([`us_report_sync.py`](./us_report_sync.py), [`us_dashboard.py`](./us_dashboard.py), [`us_tunnel_manager.py`](./us_tunnel_manager.py))**:
  - 한국 심야(`23:00~06:00 KST`) 실시간 알림 무음(`disable_notification=true`) 전송
  - 정규장 마감 직후 `16:20 ET`(`06:20 KST` / 서머타임 `05:20 KST`) 아침 성적표 1장 요약 전송 + 비공개 저장소(`us-alpha-radar-logs`) 자동 백업 (`+15m` / `당일 종가` / `익일 종가` / `+3거래일 종가` 무결성 병합 백필)

---

## 빠른 설치 및 운영 문서

- 우분투 노트북 병행 설치 가이드: [`docs/UBUNTU_US_GUIDE.md`](./docs/UBUNTU_US_GUIDE.md)
- 버전별 패치 & 안전 롤백 기록부: [`docs/PATCH_LOG.md`](./docs/PATCH_LOG.md)
