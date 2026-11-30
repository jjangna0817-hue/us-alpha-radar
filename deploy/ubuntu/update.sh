#!/usr/bin/env bash
# US Alpha Radar — 2분 주기 GitHub main 자동 동기화 및 클린 환경(env -i) 단위 테스트 안전 게이트
# 한국판(news-alpha-radar)과 파일락·유닛·임시로그 100% 격리!
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
LOCK_FILE="/tmp/us-alpha-radar-update.lock"
UNIT_DIR="${HOME}/.config/systemd/user"

_is_py311_plus() {
  local bin="${1:-}"
  [ -n "${bin}" ] && [ -x "${bin}" ] || return 1
  "${bin}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

_resolve_python_bin() {
  local cand=""
  if _is_py311_plus "${PYTHON_BIN:-}"; then
    printf '%s\n' "${PYTHON_BIN}"
    return 0
  fi

  if [ -f "${UNIT_DIR}/us-alpha-radar.service" ]; then
    cand="$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "${UNIT_DIR}/us-alpha-radar.service" | head -n 1 || true)"
    if _is_py311_plus "${cand}"; then
      printf '%s\n' "${cand}"
      return 0
    fi
  fi

  local name=""
  for name in python3 python3.13 python3.12 python3.11; do
    cand="$(command -v "${name}" 2>/dev/null || true)"
    if _is_py311_plus "${cand}"; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done

  for cand in \
    "${HOME}/.py312-bin/python3" \
    "${HOME}/.local/bin/python3" \
    "/usr/local/bin/python3"; do
    if _is_py311_plus "${cand}"; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(_resolve_python_bin || true)"

DEFER_DASHBOARD=0
for arg in "$@"; do
  case "$arg" in
    --defer-dashboard) DEFER_DASHBOARD=1 ;;
  esac
done

exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  echo "STATUS=BUSY"
  exit 0
fi

cd "${REPO_DIR}"

if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null || true)" ]; then
  echo "STATUS=DIRTY_SKIP"
  echo "[경고] 로컬 수정 사항이 있어 자동 업데이트를 건너뜁니다."
  exit 0
fi

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [ "${BRANCH}" != "main" ]; then
  echo "STATUS=NON_MAIN_SKIP"
  exit 0
fi

git fetch --quiet origin main

BEFORE="$(git rev-parse --short HEAD)"
BEFORE_FULL="$(git rev-parse HEAD)"
REMOTE_FULL="$(git rev-parse origin/main)"

if [ "${BEFORE_FULL}" = "${REMOTE_FULL}" ]; then
  echo "STATUS=UP_TO_DATE"
  echo "COMMIT=${BEFORE}"
  exit 0
fi

if [ -z "${PYTHON_BIN}" ]; then
  echo "STATUS=ERROR"
  echo "[오류] Python 3.11+ 실행 파일을 찾을 수 없습니다." >&2
  exit 1
fi

echo "[US Alpha 업데이트] 새 커밋 감지: ${BEFORE} -> $(git rev-parse --short origin/main)"
git pull --ff-only origin main
AFTER="$(git rev-parse --short HEAD)"

# 안전 게이트: 클린 환경(env -i) 오프라인 단위 테스트 통과 시에만 서비스 반영
PY_DIR="$(dirname "${PYTHON_BIN}")"
TEST_LOG="$(mktemp /tmp/us-alpha-radar-test.XXXXXX)"
if ! env -i PATH="${PY_DIR}:${PATH}" HOME="${HOME}" "${PYTHON_BIN}" -m unittest discover -s tests >"${TEST_LOG}" 2>&1; then
  echo "[오류] 단위 테스트 실패 — 직전 정상 버전(${BEFORE})으로 즉시 롤백합니다!" >&2
  tail -n 20 "${TEST_LOG}" >&2 || true
  rm -f "${TEST_LOG}"
  git reset --hard "${BEFORE_FULL}"
  echo "STATUS=ROLLBACK"
  exit 1
fi
rm -f "${TEST_LOG}"

# systemd 유저 유닛 템플릿 최신화 (오직 us-alpha-* 만 갱신)
if [ -d "${UNIT_DIR}" ]; then
  for svc in us-alpha-radar.service us-alpha-dashboard.service us-alpha-tunnel.service us-alpha-updater.service us-alpha-updater.timer; do
    if [ -f "${SCRIPT_DIR}/${svc}" ]; then
      sed \
        -e "s|__WORKDIR__|${REPO_DIR}|g" \
        -e "s|__PYTHON__|${PYTHON_BIN}|g" \
        "${SCRIPT_DIR}/${svc}" > "${UNIT_DIR}/${svc}"
    fi
  done
  systemctl --user daemon-reload || true
fi

if command -v systemctl >/dev/null 2>&1; then
  if systemctl --user is-active --quiet us-alpha-radar.service || systemctl --user is-enabled --quiet us-alpha-radar.service 2>/dev/null; then
    systemctl --user restart us-alpha-radar.service || true
  fi

  TUNNEL_RAW="$(grep -E '^DASHBOARD_TUNNEL_ENABLED=' "${REPO_DIR}/.env" 2>/dev/null | tail -n 1 | cut -d= -f2- | tr -d ' "\r' | tr '[:upper:]' '[:lower:]' || true)"
  if [ "${TUNNEL_RAW}" != "0" ] && [ "${TUNNEL_RAW}" != "false" ] && [ "${TUNNEL_RAW}" != "no" ] && [ "${TUNNEL_RAW}" != "off" ]; then
    "${PYTHON_BIN}" "${REPO_DIR}/us_tunnel_manager.py" --data-dir "${REPO_DIR}/data" --ensure-password >/dev/null 2>&1 || true
    if ! systemctl --user is-active --quiet us-alpha-tunnel.service; then
      systemctl --user enable --now us-alpha-tunnel.service || true
    elif git diff --name-only "${BEFORE_FULL}" HEAD 2>/dev/null | grep -qE '^(us_tunnel_manager\.py|deploy/ubuntu/us-alpha-tunnel\.service)$'; then
      systemctl --user restart us-alpha-tunnel.service || true
    fi
  fi

  if systemctl --user is-active --quiet us-alpha-dashboard.service || systemctl --user is-enabled --quiet us-alpha-dashboard.service 2>/dev/null; then
    if [ "${DEFER_DASHBOARD}" = "1" ]; then
      nohup bash -c 'sleep 1; systemctl --user restart us-alpha-dashboard.service' </dev/null >/dev/null 2>&1 9>&- &
    else
      systemctl --user restart us-alpha-dashboard.service || true
    fi
  fi
fi

echo "STATUS=UPDATED"
echo "BEFORE=${BEFORE}"
echo "AFTER=${AFTER}"
echo "[완료] US Alpha Radar 최신 코드(${AFTER}) 반영 및 서비스 재시작 완료!"
