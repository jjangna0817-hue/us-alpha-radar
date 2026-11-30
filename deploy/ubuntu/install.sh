#!/usr/bin/env bash
# US Alpha Radar — 우분투 상시 서버 원클릭 설치 스크립트
# 기존 한국판(~/news-alpha-radar, 포트 8787)을 단 1바이트도 건드리지 않고 나란히 설치합니다.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
UNIT_DIR="${HOME}/.config/systemd/user"
KR_ENV="${HOME}/news-alpha-radar/.env"

if [[ "${REPO_DIR}" == *"news-alpha-radar"* ]]; then
  echo "[치명적 오류] 한국판(news-alpha-radar) 경로 안에서 실행되었습니다! 반드시 ~/us-alpha-radar 에서 실행하세요." >&2
  exit 1
fi

echo "===================================================================="
echo " 🇺🇸 US Alpha Radar 우분투 설치 시작 (한국판 news-alpha-radar 완전 격리)"
echo "===================================================================="
echo " ⚠️  [필독: Gemini 무료 RPD 시간대 충돌 안내]"
echo "   Gemini 일일 무료 한도(RPD)는 태평양 자정(00:00 PT = 한국 17:00 KST / 서머타임 16:00 KST)에 초기화됩니다."
echo "   미국장이 먼저(23:30~06:00 KST) 열리고 한국장이 그 뒤(08:00~15:30 KST)에 열리므로,"
echo "   반드시 한국판과 다른 [별도 구글 계정 / 별도 GCP 프로젝트] Gemini API 키와"
echo "   [@BotFather에서 새로 발급한 미국 전용 텔레그램 봇]을 사용해야 합니다!"
echo "===================================================================="

_is_py311_plus() {
  local bin="${1:-}"
  [ -n "${bin}" ] && [ -x "${bin}" ] || return 1
  "${bin}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

PYTHON_BIN=""
for cand in "${PYTHON_BIN:-}" "$(command -v python3 2>/dev/null || true)" "$(command -v python3.12 2>/dev/null || true)" "$(command -v python3.11 2>/dev/null || true)" "${HOME}/.py312-bin/python3" "${HOME}/.local/bin/python3"; do
  if _is_py311_plus "${cand}"; then
    PYTHON_BIN="${cand}"
    break
  fi
done

if [ -z "${PYTHON_BIN}" ]; then
  echo "[오류] Python 3.11 이상이 필요합니다. (sudo apt-get install -y python3 또는 python3.12 설치 후 재실행)" >&2
  exit 1
fi
echo "[확인] Python 실행 경로: ${PYTHON_BIN} ($("${PYTHON_BIN}" --version))"

mkdir -p "${REPO_DIR}/data" "${UNIT_DIR}"

if [ ! -f "${REPO_DIR}/.env" ]; then
  cp "${REPO_DIR}/.env.example" "${REPO_DIR}/.env"
  chmod 600 "${REPO_DIR}/.env"
  echo "[생성] .env 파일이 생성되었습니다 (${REPO_DIR}/.env)."
fi

# 포트 8787 오입력 방지 (한국판 보호)
CUR_PORT="$(grep -E '^DASHBOARD_PORT=' "${REPO_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' || true)"
if [ -z "${CUR_PORT}" ] || [ "${CUR_PORT}" = "8787" ]; then
  sed -i 's/^DASHBOARD_PORT=.*/DASHBOARD_PORT=8788/' "${REPO_DIR}/.env" 2>/dev/null || echo "DASHBOARD_PORT=8788" >> "${REPO_DIR}/.env"
  CUR_PORT="8788"
fi

# 한국판(.env)과 Gemini 키 / 텔레그램 봇 토큰 중복 사용 여부 자동 감사 (키 원문 출력 없음)
if [ -f "${KR_ENV}" ]; then
  KR_GEM="$(grep -E '^GEMINI_API_KEY=' "${KR_ENV}" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' || true)"
  US_GEM="$(grep -E '^GEMINI_API_KEY=' "${REPO_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' || true)"
  if [ -n "${KR_GEM}" ] && [ -n "${US_GEM}" ] && [ "${KR_GEM}" = "${US_GEM}" ]; then
    echo "🚨 [경고] ~/news-alpha-radar/.env 와 동일한 GEMINI_API_KEY가 감지되었습니다!"
    echo "   아침 한국장 429 에러 방지를 위해 ~/us-alpha-radar/.env 에 별도 구글 계정 키를 넣어주세요."
  fi

  KR_TG="$(grep -E '^TELEGRAM_BOT_TOKEN=' "${KR_ENV}" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' || true)"
  US_TG="$(grep -E '^TELEGRAM_BOT_TOKEN=' "${REPO_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' || true)"
  if [ -n "${KR_TG}" ] && [ -n "${US_TG}" ] && [ "${KR_TG}" = "${US_TG}" ]; then
    echo "🚨 [경고] ~/news-alpha-radar/.env 와 동일한 TELEGRAM_BOT_TOKEN이 감지되었습니다!"
    echo "   명령어 폴링 충돌 및 새벽 알림 분리를 위해 별도 텔레그램 봇 토큰을 설정해 주세요."
  fi
fi

# 클린 환경(env -i) 오프라인 단위 테스트 사전 검증
echo "[검증] 클린 환경(env -i) 단위 테스트 실행 중..."
PY_DIR="$(dirname "${PYTHON_BIN}")"
env -i PATH="${PY_DIR}:${PATH}" HOME="${HOME}" "${PYTHON_BIN}" -m unittest discover -s "${REPO_DIR}/tests"

# 대시보드 12자리 보안 비밀번호 자동 보장
"${PYTHON_BIN}" "${REPO_DIR}/us_tunnel_manager.py" --data-dir "${REPO_DIR}/data" --ensure-password >/dev/null
PW_VAL="$(grep -E '^DASHBOARD_PASSWORD=' "${REPO_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' || true)"

# systemd 유저 유닛 등록 (us-alpha-* 전용)
for svc in us-alpha-radar.service us-alpha-dashboard.service us-alpha-tunnel.service us-alpha-updater.service us-alpha-updater.timer; do
  sed \
    -e "s|__WORKDIR__|${REPO_DIR}|g" \
    -e "s|__PYTHON__|${PYTHON_BIN}|g" \
    "${SCRIPT_DIR}/${svc}" > "${UNIT_DIR}/${svc}"
done

systemctl --user daemon-reload
systemctl --user enable --now us-alpha-radar.service us-alpha-dashboard.service us-alpha-updater.timer
systemctl --user restart us-alpha-radar.service us-alpha-dashboard.service

TUNNEL_RAW="$(grep -E '^DASHBOARD_TUNNEL_ENABLED=' "${REPO_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d ' "\r' | tr '[:upper:]' '[:lower:]' || true)"
TUNNEL_MSG="비활성화됨 (DASHBOARD_TUNNEL_ENABLED=false)"
if [ "${TUNNEL_RAW}" != "0" ] && [ "${TUNNEL_RAW}" != "false" ] && [ "${TUNNEL_RAW}" != "no" ] && [ "${TUNNEL_RAW}" != "off" ]; then
  systemctl --user enable --now us-alpha-tunnel.service
  systemctl --user restart us-alpha-tunnel.service
  TUNNEL_MSG="발급 중... (수 초 내 미국 전용 텔레그램으로 자동 전송)"
  for _ in $(seq 1 16); do
    if [ -f "${REPO_DIR}/data/tunnel_status.json" ]; then
      FOUND_URL="$("${PYTHON_BIN}" -c "import json, pathlib; p=pathlib.Path('${REPO_DIR}/data/tunnel_status.json'); d=json.loads(p.read_text()) if p.exists() else {}; print(d.get('url') or '')" 2>/dev/null || true)"
      if [ -n "${FOUND_URL}" ]; then
        TUNNEL_MSG="${FOUND_URL}"
        break
      fi
    fi
    sleep 0.5
  done
fi

if command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "${USER}" 2>/dev/null || true
fi

LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo '127.0.0.1')"

echo ""
echo "===================================================================="
echo " 🇺🇸 US Alpha Radar 상시 서버 + 포트 8788 대시보드 설치 완료!"
echo "===================================================================="
echo " • 내부 와이파이 접속 : http://${LAN_IP}:${CUR_PORT}  (한국판 8787과 독립)"
echo " • 외부 HTTPS 접속    : ${TUNNEL_MSG}"
echo " • 대시보드 비밀번호  : ${PW_VAL}"
echo " • 자동 배포 타이머   : 2분마다 main 체크 (us-alpha-updater.timer)"
echo ""
echo " [필수 확인: .env 설정 편집]"
echo "   nano ${REPO_DIR}/.env"
echo "   1) GEMINI_API_KEY      (한국판과 다른 별도 구글 계정 키)"
echo "   2) SEC_USER_AGENT_EMAIL (본인 이메일 주소)"
echo "   3) TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID (미국 전용 신규 봇)"
echo "   입력 후: systemctl --user restart us-alpha-radar us-alpha-tunnel"
echo "===================================================================="
