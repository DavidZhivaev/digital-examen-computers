#!/bin/sh
set -eu

here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
repo=/opt/digital-examen-computers
config=/etc/digital-examen/computers.conf
state=/var/lib/digital-examen

[ "$(id -u)" = 0 ] || { echo "Запустите sudo sh setup.sh" >&2; exit 1; }
case "${1:-}" in
    ""|--update|--no-reboot) ;;
    *) echo "Использование: sudo sh run.sh [--no-reboot]" >&2; exit 2 ;;
esac


if [ -e /etc/sddm.conf.d/90-digital-examen.conf ] ||
   [ -e /etc/systemd/system/de-secure.service ] ||
   [ -e "$state/secure.img" ]; then
    echo "Обнаружена прежняя установка. Запустите sudo sh resetup.sh." >&2
    exit 1
fi

if [ "$here" != "$repo" ]; then
    key="$(dirname -- "$here")/de-key.txt"
    if [ -f "$key" ] && [ ! -L "$key" ]; then
        export DE_INSTALL_KEY="$key"
    fi
    if [ ! -d "$repo/.git" ]; then
        [ ! -e "$repo" ] || { echo "Каталог $repo уже занят" >&2; exit 1; }
        git -c safe.directory="$here" clone --no-local -- "$here" "$repo"
        git -C "$repo" remote set-url origin https://github.com/DavidZhivaev/digital-examen-computers.git
    elif [ "${1:-}" != --update ] || [ ! -f "$state/installed-revision" ]; then
        usb_revision=$(git -c safe.directory="$here" -C "$here" rev-parse --verify HEAD)
        git -c safe.directory="$here" -C "$repo" fetch --no-tags --no-write-fetch-head "$here" "$usb_revision"
        if ! git -C "$repo" merge-base --is-ancestor "$usb_revision" HEAD; then
            git -C "$repo" merge --ff-only "$usb_revision"
        fi
    fi
    exec sh "$repo/setup.sh" "$@"
fi

if [ "${1:-}" = --update ]; then
    /usr/bin/python3 - <<'PY'
from pathlib import Path
import re
import shutil
import time

work = Path('/run/digital-examen/screen')
if (work.is_dir() and not work.is_symlink() and not work.parent.is_symlink()
        and work.stat().st_uid == 0 and work.parent.stat().st_uid == 0):
    before = time.time() - 60
    for path in work.iterdir():
        if re.fullmatch(r'(spectacle-[0-9]+|tmp[a-z0-9_]{8})', path.name) and not path.is_symlink():
            try:
                if path.is_dir() and path.stat().st_mtime < before:
                    shutil.rmtree(path)
            except FileNotFoundError:
                pass
PY
fi

sh "$here/bin/de-deps"
sh "$here/bin/de-inspect-install" "$here/config/inspection-requirements.txt"
install -d -m 0755 /etc/digital-examen /usr/local/lib/digital-examen
install -d -m 0700 "$state" "$state/screen-queue"
pipewire_log=$(mktemp "$state/.pipewire-deps.XXXXXX")
if sh "$here/bin/de-pipewire-install" "$here/config/pipewire-rpms" >"$pipewire_log" 2>&1; then
    rm -f "$state/pipewire-deps-error" "$state/pipewire-deps.log" "$pipewire_log"
else
    mv -f "$pipewire_log" "$state/pipewire-deps.log"
    touch "$state/pipewire-deps-error"
    echo "[deps] PipeWire не установлен, агент продолжает установку. Диагностика: $state/pipewire-deps.log" >&2
fi
for asset in block.html error.html direct-sites.txt screen-lock.svg; do
    install -m 0644 "$here/config/$asset" "/etc/digital-examen/$asset"
done
manifest=$(mktemp "$state/.installed-files.XXXXXX")
trap 'unlink "$manifest" 2>/dev/null || true' EXIT
put() {
    install -m "$1" "$2" "$3"
    printf '%s\n' "$3" >> "$manifest"
}

for module in "$here"/pylib/de_*.py; do
    put 0644 "$module" "/usr/local/lib/digital-examen/${module##*/}"
done
for script in "$here"/bin/de "$here"/bin/de-*; do
    name=${script##*/}
    case "$name" in
        de-deps|de-inspect-install|de-pipewire-install) ;;
        de|de-note-command|de-tabs-native) put 0755 "$script" "/usr/local/bin/$name" ;;
        *) put 0750 "$script" "/usr/local/sbin/$name" ;;
    esac
done
if [ ! -e /usr/bin/de ] || [ "$(readlink /usr/bin/de)" = /usr/local/bin/de ]; then
    ln -sfn /usr/local/bin/de /usr/bin/de
    printf '%s\n' /usr/bin/de >> "$manifest"
fi
put 0644 "$here/config/de-history.sh" /etc/profile.d/de-history.sh
for native in /etc/chromium/native-messaging-hosts /etc/chromium-browser/native-messaging-hosts \
    /etc/opt/chrome/native-messaging-hosts /etc/opt/edge/native-messaging-hosts; do
    install -d -m 0755 "$native"
    put 0644 "$here/browser/tabs/native-chromium.json" "$native/ru.digital_examen.tabs.json"
done
for managed in /etc/chromium/policies/managed /etc/chromium-browser/policies/managed \
    /etc/opt/chrome/policies/managed /etc/opt/edge/policies/managed; do
    install -d -m 0755 "$managed"
    put 0644 "$here/browser/tabs/managed-chromium.json" "$managed/digital-examen-tabs.json"
done
for native in /usr/lib/mozilla/native-messaging-hosts /usr/lib64/mozilla/native-messaging-hosts; do
    install -d -m 0755 "$native"
    put 0644 "$here/browser/tabs/native-firefox.json" "$native/ru.digital_examen.tabs.json"
done

if [ ! -f "$config" ]; then
    install -m 0640 "$here/config/computers.conf.example" "$config"
fi

if ! grep -Eq '^DE_COMPUTER_ID="?[^"]+"?$' "$config"; then
    [ "${1:-}" != --update ] || { echo "Компьютер не зарегистрирован" >&2; exit 1; }
    /usr/local/sbin/de-init "${DE_INSTALL_KEY:-}"
fi

enabled=
for definition in "$here"/systemd/de-*; do
    unit=${definition##*/}
    put 0644 "$definition" "/etc/systemd/system/$unit"
    if grep -qxF '[Install]' "$definition"; then enabled="$enabled $unit"; fi
done

if [ -f "$state/installed-files" ]; then
    while IFS= read -r path; do
        grep -qxF -- "$path" "$manifest" && continue
        case "$path" in
            /etc/systemd/system/de-*.service|/etc/systemd/system/de-*.timer|/etc/systemd/system/de-*.socket)
                [ -e "$path" ] || continue
                systemctl disable --now "${path##*/}"
                unlink "$path"
                ;;
            /usr/local/sbin/de-*|/usr/local/bin/de|/usr/local/bin/de-note-command|/usr/local/bin/de-tabs-native|/etc/*/native-messaging-hosts/ru.digital_examen.tabs.json|/etc/*/policies/managed/digital-examen-tabs.json|/usr/lib*/mozilla/native-messaging-hosts/ru.digital_examen.tabs.json|/usr/local/lib/digital-examen/de_*.py|/etc/profile.d/de-history.sh)
                [ ! -f "$path" ] || unlink "$path"
                ;;
        esac
    done < "$state/installed-files"
fi

if [ "${1:-}" != --update ]; then
    PYTHONPATH=/usr/local/lib/digital-examen /usr/bin/python3 -c 'import sys, de_migrations; de_migrations.initialize(sys.argv[1])' "$repo"
fi
PYTHONPATH=/usr/local/lib/digital-examen /usr/bin/python3 -m de_firefox_policy install
systemctl daemon-reload
systemctl enable $enabled
for unit in $enabled; do
    case "$unit" in
        *.service) systemctl restart "$unit" ;;
        de-update.timer)
            if [ "${1:-}" = --update ]; then systemctl restart "$unit"; fi
            ;;
        *.timer|*.socket) systemctl start "$unit" ;;
    esac
done
mv -f "$manifest" "$state/installed-files"
git -C "$repo" rev-parse HEAD > "$state/installed-revision.new"
mv -f "$state/installed-revision.new" "$state/installed-revision"

if [ "${1:-}" = --no-reboot ] || [ "${DE_INSTALL_REBOOT:-1}" = 0 ]; then
    echo "Установка завершена. Автоматическая перезагрузка отключена."
elif [ "${1:-}" != --update ]; then
    echo "Установка завершена. Перезагрузка компьютера."
    systemctl --no-block reboot
fi
