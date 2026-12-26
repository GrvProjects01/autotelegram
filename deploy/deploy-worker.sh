#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/ubuntu/autotelegram/autotelegram}"
DEPLOY_BRANCH="${DEPLOY_BRANCH:-production}"
DEPLOY_USER="${DEPLOY_USER:-ubuntu}"
VENV_DIR="${VENV_DIR:-$PROJECT_DIR/venv}"
SERVICE_TEMPLATE_SRC="$PROJECT_DIR/deploy/telegram-worker@.service"
SERVICE_TEMPLATE_DST="/etc/systemd/system/telegram-worker@.service"

log() { printf '[Deploy] %s\n' "$*"; }
fail() { printf '[Deploy] ERRO: %s\n' "$*" >&2; exit 1; }

run_as_deploy_user() {
  if [[ "$(id -un)" == "$DEPLOY_USER" ]]; then "$@"; else sudo -u "$DEPLOY_USER" "$@"; fi
}

require_root_or_sudo() {
  if [[ "$(id -u)" -ne 0 ]] && ! sudo -n true 2>/dev/null; then
    fail "o deploy precisa rodar como root ou com sudo sem prompt"
  fi
}

require_root_or_sudo
SYSTEMCTL=(systemctl)
if [[ "$(id -u)" -ne 0 ]]; then
  SYSTEMCTL=(sudo systemctl)
fi

WORKER_SERVICES=(telegram-worker@primary)
if "${SYSTEMCTL[@]}" is-active --quiet telegram-worker@conta2; then
  WORKER_SERVICES+=(telegram-worker@conta2)
fi

[[ -d "$PROJECT_DIR/.git" ]] || fail "repositorio nao encontrado em $PROJECT_DIR"
[[ -f "$SERVICE_TEMPLATE_SRC" ]] || fail "template systemd ausente: $SERVICE_TEMPLATE_SRC"

log "repositorio: $PROJECT_DIR"
log "branch alvo: $DEPLOY_BRANCH"

DIRTY_TRACKED="$(run_as_deploy_user git -C "$PROJECT_DIR" status --porcelain --untracked-files=no)"
if [[ -n "$DIRTY_TRACKED" ]]; then
  printf '%s\n' "$DIRTY_TRACKED" >&2
  fail "existem alteracoes locais rastreadas; revise antes do deploy"
fi

log "buscando origin/$DEPLOY_BRANCH"
run_as_deploy_user git -C "$PROJECT_DIR" fetch --prune origin "$DEPLOY_BRANCH"
CURRENT_BRANCH="$(run_as_deploy_user git -C "$PROJECT_DIR" branch --show-current)"
if [[ "$CURRENT_BRANCH" != "$DEPLOY_BRANCH" ]]; then
  log "trocando branch $CURRENT_BRANCH -> $DEPLOY_BRANCH"
  run_as_deploy_user git -C "$PROJECT_DIR" checkout "$DEPLOY_BRANCH"
fi

log "aplicando fast-forward"
run_as_deploy_user git -C "$PROJECT_DIR" pull --ff-only origin "$DEPLOY_BRANCH"
DEPLOY_SHA="$(run_as_deploy_user git -C "$PROJECT_DIR" rev-parse HEAD)"
log "commit em deploy: $DEPLOY_SHA"

log "workers selecionados para restart: ${WORKER_SERVICES[*]}"
log "resumo das recorrencias antes do restart"
journalctl -u 'telegram-worker@*' --since '72 hours ago' --no-pager -o cat \
  | "$VENV_DIR/bin/python" -c '
import collections
import re
import sys

counts = collections.Counter()
unconfirmed = collections.defaultdict(set)
latest_errors = collections.defaultdict(collections.deque)
for line in sys.stdin:
    match = re.search(r"\[Recurring(?: Media| Session)?:([^\]]+)\] (SEND|DELETE) (OK|FAIL|WAIT)\b", line)
    if not match:
        continue
    session, operation, status = match.groups()
    counts[session, operation, status] += 1
    if session != "conta2":
        continue
    ids = re.search(r"\bdest=(-?\d+) msg=(\d+)", line)
    if ids and status == "OK":
        chat, message = ids.groups()
        if operation == "SEND":
            unconfirmed[chat].add(int(message))
        else:
            unconfirmed[chat].discard(int(message))
    if status in {"FAIL", "WAIT"}:
        details = re.findall(r"(?:dest=-?\d+|msg=\d+|\b[A-Za-z]+Error\b)", line)
        queue = latest_errors[operation]
        queue.append(" ".join(details))
        if len(queue) > 4:
            queue.popleft()

for (session, operation, status), count in sorted(counts.items()):
    print(f"[RecurringAudit] {session} {operation} {status}: {count}")
for chat, messages in sorted(unconfirmed.items()):
    if messages:
        print(f"[RecurringAudit] conta2 dest={chat} sends_without_delete={len(messages)} sample={sorted(messages)[-4:]}")
for operation, details in sorted(latest_errors.items()):
    print(f"[RecurringAudit] conta2 {operation} errors={list(details)}")
' || true

if [[ -f "$PROJECT_DIR/requirements.txt" ]]; then
  [[ -x "$VENV_DIR/bin/python" ]] || fail "venv nao encontrada em $VENV_DIR"
  log "sincronizando dependencias Python"
  run_as_deploy_user "$VENV_DIR/bin/python" -m pip install -r "$PROJECT_DIR/requirements.txt" --disable-pip-version-check
fi

log "validando sintaxe Python critica"
run_as_deploy_user "$VENV_DIR/bin/python" -m py_compile \
  "$PROJECT_DIR/session_worker_history.py" \
  "$PROJECT_DIR/session_worker.py" \
  "$PROJECT_DIR/worker.py" \
  "$PROJECT_DIR/http_resilience_addon.py" \
  "$PROJECT_DIR/pool_watchdog.py" \
  "$PROJECT_DIR/api_address.py" \
  "$PROJECT_DIR/media_transport_hardening.py" \
  "$PROJECT_DIR/video_preview_addon.py" \
  "$PROJECT_DIR/recurring_messages_addon.py" \
  "$PROJECT_DIR/recurring_session_transport_addon.py" \
  "$PROJECT_DIR/recurring_media_addon.py" \
  "$PROJECT_DIR/telegram_rich_text.py" \
  "$PROJECT_DIR/recurring_rich_text_addon.py" \
  "$PROJECT_DIR/recurring_rotation_addon.py" \
  "$PROJECT_DIR/telegram_message_import_addon.py"

if [[ -x "$VENV_DIR/bin/pytest" ]]; then
  TEST_FILES=()
  [[ -f "$PROJECT_DIR/tests/test_recurring_messages_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_recurring_messages_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_recurring_session_transport_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_recurring_session_transport_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_recurring_media_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_recurring_media_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_telegram_rich_text.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_telegram_rich_text.py")
  [[ -f "$PROJECT_DIR/tests/test_telegram_message_import_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_telegram_message_import_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_video_preview_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_video_preview_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_recurring_rotation_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_recurring_rotation_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_http_resilience_addon.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_http_resilience_addon.py")
  [[ -f "$PROJECT_DIR/tests/test_media_transport_hardening.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_media_transport_hardening.py")
  [[ -f "$PROJECT_DIR/tests/test_pool_watchdog.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_pool_watchdog.py")
  [[ -f "$PROJECT_DIR/tests/test_api_address.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_api_address.py")
  [[ -f "$PROJECT_DIR/tests/test_publication_reactions.py" ]] && TEST_FILES+=("$PROJECT_DIR/tests/test_publication_reactions.py")
  if [[ ${#TEST_FILES[@]} -gt 0 ]]; then
    log "testando scheduler recorrente/importacao/preview/resiliencia HTTP"
    run_as_deploy_user "$VENV_DIR/bin/pytest" -q "${TEST_FILES[@]}"
  fi
fi

log "diagnostico pre-restart dos workers"
for service in "${WORKER_SERVICES[@]}"; do
  log "pre-restart $service"
  if [[ "$(id -u)" -eq 0 ]]; then
    systemctl show "$service" -p ActiveState -p SubState -p NRestarts -p ExecMainStatus -p ExecMainStartTimestamp -p ActiveEnterTimestamp --no-pager 2>/dev/null || true
    journalctl -u "$service" --since "90 minutes ago" --no-pager 2>/dev/null \
      | grep -Ei 'heartbeat|http resilience|timeout|connect|disconnect|error|exception|traceback|killed|oom|failed|reconnect|flood|server|network' \
      | tail -n 25 || true
  else
    sudo systemctl show "$service" -p ActiveState -p SubState -p NRestarts -p ExecMainStatus -p ExecMainStartTimestamp -p ActiveEnterTimestamp --no-pager 2>/dev/null || true
    sudo journalctl -u "$service" --since "90 minutes ago" --no-pager 2>/dev/null \
      | grep -Ei 'heartbeat|http resilience|timeout|connect|disconnect|error|exception|traceback|killed|oom|failed|reconnect|flood|server|network' \
      | tail -n 25 || true
  fi
done

log "diagnostico kernel/oom pre-restart"
if [[ "$(id -u)" -eq 0 ]]; then
  journalctl -k --since "90 minutes ago" --no-pager 2>/dev/null \
    | grep -Ei 'oom|out of memory|killed process|segfault|network|eth0|nvme|ext4' \
    | tail -n 120 || true
else
  sudo journalctl -k --since "90 minutes ago" --no-pager 2>/dev/null \
    | grep -Ei 'oom|out of memory|killed process|segfault|network|eth0|nvme|ext4' \
    | tail -n 120 || true
fi

log "instalando template systemd"
if [[ "$(id -u)" -eq 0 ]]; then
  cp "$SERVICE_TEMPLATE_SRC" "$SERVICE_TEMPLATE_DST"
  systemctl daemon-reload
  systemctl disable --now telegram-worker 2>/dev/null || true
  systemctl disable --now telegram-worker@marca_b 2>/dev/null || true
else
  sudo cp "$SERVICE_TEMPLATE_SRC" "$SERVICE_TEMPLATE_DST"
  sudo systemctl daemon-reload
  sudo systemctl disable --now telegram-worker 2>/dev/null || true
  sudo systemctl disable --now telegram-worker@marca_b 2>/dev/null || true
fi

for service in "${WORKER_SERVICES[@]}"; do
  log "reiniciando $service com sha=$DEPLOY_SHA"
  "${SYSTEMCTL[@]}" reset-failed "$service" 2>/dev/null || true
  "${SYSTEMCTL[@]}" restart "$service"
done

log "aguardando workers estabilizarem"
sleep 8

check_service() {
  local service="$1" state
  if [[ "$(id -u)" -eq 0 ]]; then state="$(systemctl is-active "$service" || true)"; else state="$(sudo systemctl is-active "$service" || true)"; fi
  if [[ "$state" != "active" ]]; then
    if [[ "$(id -u)" -eq 0 ]]; then
      systemctl status "$service" --no-pager || true
      journalctl -u "$service" -n 80 --no-pager || true
    else
      sudo systemctl status "$service" --no-pager || true
      sudo journalctl -u "$service" -n 80 --no-pager || true
    fi
    fail "$service nao ficou active"
  fi
  log "$service: active"
}

for service in "${WORKER_SERVICES[@]}"; do
  check_service "$service"
done

log "probe de cutover ROCFORT API v2"
run_as_deploy_user "$VENV_DIR/bin/python" - <<'PY'
from pathlib import Path
import sys
from dotenv import dotenv_values
import httpx

project = Path("/home/ubuntu/autotelegram/autotelegram")
sys.path.insert(0, str(project))
from api_address import resolve_api_url

config = {}
for env_path in [project / ".env", project / "sessions" / "primary.env"]:
    if env_path.exists():
        config.update({k: v for k, v in dotenv_values(env_path).items() if v is not None})

secret = config.get("LOVABLE_WORKER_SECRET")
# Mesmo endereco que o robo usa.
url = resolve_api_url(config.get("WORKER_API_URL")) + "/api/public/worker/diagnostics"

if not secret:
    raise SystemExit("[Probe] LOVABLE_WORKER_SECRET ausente nos arquivos de ambiente")

response = httpx.get(
    url,
    headers={"x-worker-secret": secret, "accept": "application/json"},
    timeout=20.0,
)
print(f"[Probe] ROCFORT API status={response.status_code}")
print(f"[Probe] ROCFORT API body={response.text[:1200]}")
response.raise_for_status()
PY

log "diagnostico pos-restart da API v2 - primary"
if [[ "$(id -u)" -eq 0 ]]; then
  journalctl -u telegram-worker@primary --since "3 minutes ago" --no-pager 2>/dev/null \
    | grep -Ei '\[Config\]|\[Heartbeat\]|\[Lovable\]|HTTP|conexão|erro|exception|traceback' \
    | tail -n 120 || true
else
  sudo journalctl -u telegram-worker@primary --since "3 minutes ago" --no-pager 2>/dev/null \
    | grep -Ei '\[Config\]|\[Heartbeat\]|\[Lovable\]|HTTP|conexão|erro|exception|traceback' \
    | tail -n 120 || true
fi

log "processos ativos"
pgrep -af 'session_worker_history.py|session_worker.py|worker.py' || true

log "snapshot de recursos"
df -h "$PROJECT_DIR" || true
free -m || true
du -sh "$PROJECT_DIR/../tmp" 2>/dev/null || true

log "ultimos eventos de midia - primary"
if [[ "$(id -u)" -eq 0 ]]; then
  journalctl -u telegram-worker@primary -n 250 --no-pager 2>/dev/null \
    | grep -Ei 'media|preview|download|upload|integrity|fail|error|exception|killed|oom' \
    | tail -n 120 || true
else
  sudo journalctl -u telegram-worker@primary -n 250 --no-pager 2>/dev/null \
    | grep -Ei 'media|preview|download|upload|integrity|fail|error|exception|killed|oom' \
    | tail -n 120 || true
fi

log "DEPLOY OK sha=$DEPLOY_SHA"
