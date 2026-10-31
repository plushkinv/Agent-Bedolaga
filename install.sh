#!/usr/bin/env bash
# Bootstrap only the independent agent. Managed Bedolaga is never modified.
set -euo pipefail
umask 077

check_system_python() {
  /usr/bin/python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) and sys.version_info.releaselevel == "final" else 1)'
}

prepare_dependencies() {
  local os_file=${1:-/etc/os-release}
  local ID=unknown
  if [[ -f "$os_file" ]]; then . "$os_file"; fi
  case "$ID" in
    debian|ubuntu)
      command -v apt-get >/dev/null || { echo 'Не найден apt-get.' >&2; return 1; }
      echo 'Подготавливаю официальные системные пакеты…'
      DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get update || return 1
      DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y --no-install-recommends \
        python3 python3-venv git ca-certificates curl util-linux || return 1
      ;;
    *) echo 'Для этой ОС зависимости должны быть установлены заранее.' ;;
  esac
  local tool
  for tool in python3 git systemctl install flock; do
    command -v "$tool" >/dev/null || { echo "Не найдена команда: $tool" >&2; return 1; }
  done
  check_system_python || {
    echo 'Нужен стабильный Python 3.11+ с venv из официальных пакетов ОС. Системный Python не заменялся; используйте подходящую версию ОС.' >&2
    return 1
  }
  /usr/bin/python3 -c 'import venv, ensurepip' || { echo 'Нужен пакет venv для системного Python.' >&2; return 1; }
}

install_agent() {
[[ $(id -u) -eq 0 ]] || { echo 'Запустите установщик от root.' >&2; return 1; }
local code state configuration repository sha release
code=/opt/bedolaga-agent
state=/var/lib/bedolaga-agent
configuration=/etc/bedolaga-agent
repository=https://github.com/plushkinv/Agent-Bedolaga.git
if [[ -e "$code/current" || -L "$code/current" ]]; then
  echo 'Агент уже установлен. Используйте update-check и update-install либо Telegram.' >&2
  return 1
fi
[[ -d /run/systemd/system ]] || { echo 'Для установки нужен работающий Linux/systemd.' >&2; return 1; }
prepare_dependencies
install -d -m 700 "$code" "$code/releases" "$code/tmp" "$state" "$configuration"
exec 9>"$state/update.lock"
flock -n 9 || { echo 'Установка или обновление уже выполняется.' >&2; return 1; }
[[ ! -e "$code/current" && ! -L "$code/current" ]] || { echo 'Агент уже установлен.' >&2; return 1; }
if [[ ! -d "$code/repository" ]]; then
  git clone --no-checkout --branch main "$repository" "$code/repository"
fi
[[ $(git -C "$code/repository" remote get-url origin) == "$repository" ]] || { echo 'Неверный origin.' >&2; exit 1; }
git -C "$code/repository" fetch --prune origin main
# The initial installation selects the newest non-beta commit on public main.
sha=$(git -C "$code/repository" log --format='%H %s' origin/main | /usr/bin/python3 -c 'import sys; rows=[x.split(" ",1) for x in sys.stdin.read().splitlines()]; print(next((sha for sha,subject in rows if not subject.startswith("?")), ""))')
[[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo 'Не найдена стабильная версия.' >&2; exit 1; }
release="$code/releases/$sha"
if [[ ! -d "$release" ]]; then
  git -C "$code/repository" worktree add --detach "$release" "$sha"
fi
[[ $(git -C "$release" rev-parse HEAD) == "$sha" ]] || exit 1
[[ -z $(git -C "$release" status --porcelain --untracked-files=no) ]] || { echo 'Файлы кандидата изменены.' >&2; exit 1; }
/usr/bin/python3 -m venv "$release/venv"
"$release/venv/bin/python" -m pip install --require-hashes -r "$release/requirements.lock"
cd "$release"
if [[ ! -f "$configuration/config.py" && ! -f "$configuration/agent.json" ]]; then
  "$release/venv/bin/python" -B -m bedolaga_agent --config "$configuration/config.py" configure
fi
"$release/venv/bin/python" -B -m bedolaga_agent --config "$configuration/config.py" status >/dev/null
ln -s "$release" "$code/current"
install -m 600 deploy/bedolaga-agent.service deploy/bedolaga-agent-updater@.service deploy/bedolaga-agent-update-recovery.service /etc/systemd/system/
install -m 700 deploy/recover-updates.py "$code/recover-updates.py"
rm -f "$state/startup-ready.json"
systemctl daemon-reload
systemctl enable bedolaga-agent-update-recovery.service bedolaga-agent.service
systemctl start bedolaga-agent.service
if ! "$release/venv/bin/python" -B -c 'from pathlib import Path; from bedolaga_agent.update_worker import wait_ready; wait_ready(Path("/var/lib/bedolaga-agent"), None)'; then
  systemctl stop bedolaga-agent.service
  [[ $(readlink "$code/current") != "$release" ]] || rm "$code/current"
  echo 'Локальный запуск не подтверждён. Настройки и данные сохранены; проверьте journalctl -u bedolaga-agent.service и повторите установку.' >&2
  return 1
fi
echo "Агент установлен: $sha. Конфигурация: $configuration/config.py"
echo 'Проверка: systemctl status bedolaga-agent.service'
}

if [[ ${BASH_SOURCE[0]:-$0} == "$0" ]]; then install_agent; fi
