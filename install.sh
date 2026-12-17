#!/usr/bin/env bash
# Installe proxmox2opennms sur un serveur OpenNMS Horizon/Meridian.
#
#   sudo ./install.sh              installe script + config + planification (timer systemd, sinon cron)
#   sudo ./install.sh --init       idem, puis cree les foreign sources et lance une 1re synchronisation
#   sudo ./install.sh --cron       force l'utilisation de cron au lieu du timer systemd
#
# Variables : OPENNMS_HOME (defaut /opt/opennms), OPENNMS_USER (defaut opennms)
set -euo pipefail
OPENNMS_HOME="${OPENNMS_HOME:-/opt/opennms}"
OPENNMS_USER="${OPENNMS_USER:-opennms}"
ETC="$OPENNMS_HOME/etc"
INI="$ETC/proxmox2opennms.ini"
BIN="$OPENNMS_HOME/bin/proxmox2opennms.py"
PROV="$ETC/provisiond-configuration.xml"
HERE="$(cd "$(dirname "$0")" && pwd)"
INIT=0; FORCE_CRON=0
for arg in "$@"; do
  case "$arg" in
    --init) INIT=1 ;;
    --cron) FORCE_CRON=1 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "Option inconnue : $arg"; exit 1 ;;
  esac
done

info() { printf '\033[1;34m==\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "A lancer en root"; exit 1; }
[ -d "$ETC" ] || { echo "Introuvable : $ETC (definir OPENNMS_HOME)"; exit 1; }
id "$OPENNMS_USER" >/dev/null 2>&1 || { echo "Utilisateur $OPENNMS_USER introuvable"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || { echo "python3 >= 3.10 requis"; exit 1; }

info "Script -> $BIN"
install -o root -g root -m 755 "$HERE/bin/proxmox2opennms.py" "$BIN"

info "Configuration -> $INI"
if [ -f "$INI" ]; then
  install -o "$OPENNMS_USER" -g "$OPENNMS_USER" -m 600 "$HERE/etc/proxmox2opennms.ini.example" "$INI.example"
  echo "   existante : conservee (nouveau modele : $INI.example)"
  if grep -qE '^\s*mode\s*=\s*file' "$INI"; then
    warn "mode = file dans $INI : mode = rest est recommande (voir README)"
  fi
else
  install -o "$OPENNMS_USER" -g "$OPENNMS_USER" -m 600 "$HERE/etc/proxmox2opennms.ini.example" "$INI"
  echo "   creee depuis le modele : A COMPLETER (host, token, mot de passe OpenNMS)"
fi

# Migration : ancienne requisition-def file:// ajoutee par la v0.x
if [ -f "$PROV" ] && grep -q 'Import Proxmox VE (proxmox2opennms.py)' "$PROV"; then
  info "Retrait de l'ancien import file:// de provisiond-configuration.xml"
  cp -p "$PROV" "$PROV.bak-$(date +%Y%m%d-%H%M%S)"
  sed -i '/<!-- Import Proxmox VE (proxmox2opennms.py) -->/,/<\/requisition-def>/d' "$PROV"
  "$OPENNMS_HOME/bin/send-event.pl" -p 'daemonName Provisiond' uei.opennms.org/internal/reloadDaemonConfig \
    || warn "Rechargement de Provisiond impossible : redemarrer OpenNMS"
fi

LOG=/var/log/opennms/proxmox2opennms.log
if [ "$FORCE_CRON" -eq 0 ] && command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
  info "Planification : timer systemd (horaire)"
  sed -e "s#/opt/opennms#$OPENNMS_HOME#g" -e "s#^User=.*#User=$OPENNMS_USER#" -e "s#^Group=.*#Group=$OPENNMS_USER#" \
    "$HERE/systemd/proxmox2opennms.service" > /etc/systemd/system/proxmox2opennms.service
  install -m 644 "$HERE/systemd/proxmox2opennms.timer" /etc/systemd/system/proxmox2opennms.timer
  rm -f /etc/cron.d/proxmox2opennms
  systemctl daemon-reload
  systemctl enable --now proxmox2opennms.timer
  echo "   journaux : journalctl -u proxmox2opennms"
else
  info "Planification : cron (horaire) -> $LOG"
  mkdir -p "$(dirname "$LOG")"; touch "$LOG"; chown "$OPENNMS_USER": "$LOG"
  echo "0 * * * * $OPENNMS_USER $BIN -c $INI >> $LOG 2>&1" > /etc/cron.d/proxmox2opennms
  chmod 644 /etc/cron.d/proxmox2opennms
fi

if [ "$INIT" -eq 1 ]; then
  if grep -qE 'CHANGER_MOI|00000000-0000-0000-0000-000000000000' "$INI"; then
    warn "$INI contient encore des valeurs d'exemple : --init ignore. Completer puis relancer."
    exit 1
  fi
  info "Foreign sources"
  sudo -u "$OPENNMS_USER" "$BIN" -c "$INI" --init-foreign-source
  info "Verification (dry-run)"
  sudo -u "$OPENNMS_USER" "$BIN" -c "$INI" --dry-run -v 2>&1 | grep -vE '^\s*<|^\s*$' || true
  info "Premiere synchronisation"
  sudo -u "$OPENNMS_USER" "$BIN" -c "$INI" -v
fi

cat <<MSG

Installation terminee.
  1. Completer $INI (host, token_id, token_secret, mot de passe OpenNMS, networks, location)
  2. Proxmox : scripts/pve-create-token.sh puis scripts/pve-tag-vms.sh <vmid...>
  3. Tester  : sudo -u $OPENNMS_USER $BIN -c $INI --dry-run -v
  4. Lancer  : sudo ./install.sh --init
MSG
