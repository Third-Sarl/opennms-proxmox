# Changelog

## Non publié
- **Rupture** : Python 3.10 minimum (au lieu de 3.6).

## 1.0.0 - 2026-12-16
- Mode `rest` par défaut : envoi de la requisition par l'API REST, puis import.
- Garde-fou `max_removal_pct` (et option `--force`) contre les suppressions massives.
- Conservation de la dernière IP connue quand l'agent ne renvoie plus d'adresse.
- `--init-foreign-source` : foreign source avec détecteurs adaptés et politique qui écarte les IP découvertes.
- Timer systemd (cron en repli), `install.sh --init`, `uninstall.sh`.
- `scripts/pve-create-token.sh` : rôle lecture seule adapté à PVE 7/8/9.
- `scripts/pve-tag-vms.sh` : tags sans écraser les tags existants, activation du guest agent.
- Tests unitaires et d'intégration, CI GitHub Actions et GitLab CI.

## 0.x
- Première version : génération de la requisition et import `file://` par Provisiond.
