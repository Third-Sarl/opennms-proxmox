# opennms-proxmox

🇬🇧 [English](README.md) · 🇫🇷 **Français**

![opennms-proxmox : import Proxmox VE dans OpenNMS](docs/images/opennms-proxmox-social.png)

Importe automatiquement les **VM, conteneurs LXC et hyperviseurs Proxmox VE** dans **OpenNMS** (Horizon / Meridian), comme le fait le handler `vmware://` pour vCenter.

```
Proxmox VE API ──(token lecture seule)──▶ proxmox2opennms.py ──(REST)──▶ OpenNMS Provisiond
   VM / LXC / noeuds                         requisition XML                 noeuds + détecteurs
```

- **Sans dépendance** : Python 3.10+ et la bibliothèque standard.
- **IP fiables** : l'adresse vient du QEMU Guest Agent ou des interfaces LXC. À défaut, le script prend la configuration cloud-init ou `netX`, puis la dernière IP connue. Il ignore `lo`, `docker*`, `veth*` et les adresses link-local, et peut limiter le choix aux réseaux de management indiqués.
- **Sélection par tag** : seules les VM taguées `opennms` sont importées. Les autres tags Proxmox deviennent des catégories OpenNMS.
- **Données enrichies** : assets (CPU, RAM, description), métadonnées `requisition:pve-vmid`, `pve-node`, `pve-type`, `pve-pool` et `pve-tags`, et location Minion configurable pour chaque cluster.
- **Multi-clusters** : chaque cluster correspond à une requisition, avec sa propre location.
- **Garde-fous** : une requisition vide n'est jamais envoyée, une chute brutale du nombre de nœuds bloque l'envoi (`max_removal_pct`), et une VM qui perd son IP un moment n'est pas supprimée.

## Installation rapide

### 1. Côté Proxmox (sur un nœud du cluster)

```bash
./scripts/pve-create-token.sh            # utilisateur opennms@pve + rôle lecture seule + token
./scripts/pve-tag-vms.sh 101 102 105     # tag "opennms" + option guest agent activée
```

Le script choisit lui-même les privilèges selon la version de Proxmox :

| Proxmox VE | Privilèges du rôle `OpenNMS-Import` |
|---|---|
| 7.x / 8.x | `VM.Audit, Sys.Audit, VM.Monitor` |
| 9.x | `VM.Audit, Sys.Audit, VM.GuestAgent.Audit` |

Dans chaque VM, installez `qemu-guest-agent`, puis faites **Shutdown puis Start depuis Proxmox**. Un reboot lancé depuis la VM ne suffit pas.

### 2. Côté OpenNMS

1. Créez un utilisateur `provision-proxmox` avec les rôles `ROLE_REST` et `ROLE_PROVISION` (Admin → Configure Users).
2. Installez :

```bash
sudo ./install.sh                                   # script, config, timer systemd horaire
sudo vi /opt/opennms/etc/proxmox2opennms.ini        # host, token, mot de passe, networks, location
sudo -u opennms /opt/opennms/bin/proxmox2opennms.py -c /opt/opennms/etc/proxmox2opennms.ini --dry-run -v
sudo ./install.sh --init                            # foreign sources + 1re synchronisation
```

Vérification :

```bash
sudo -u postgres psql opennms -c "select nodeid,nodelabel,foreignid from node where foreignsource like 'Proxmox-%';"
```

## Fonctionnement

À chaque passage (toutes les heures par défaut), le script :

1. lit `/cluster/resources` et `/cluster/status` via l'API Proxmox ;
2. écarte les templates, les VM sans le tag requis et, par défaut, les VM arrêtées ;
3. cherche les IP (agent → cloud-init / `netX` → dernière IP connue) ;
4. envoie la requisition par `POST /rest/requisitions`, puis lance l'import avec `PUT /rest/requisitions/<nom>/import?rescanExisting=dbonly`.

Les identifiants (`foreign-id`) sont de la forme `qemu-<vmid>`, `lxc-<vmid>` et `host-<nœud>`. Une VM restaurée sous un autre VMID est donc vue comme un nouveau nœud.

## Configuration

Toutes les options sont commentées dans [`etc/proxmox2opennms.ini.example`](etc/proxmox2opennms.ini.example). Les principales :

| Option | Défaut | Rôle |
|---|---|---|
| `mode` | `rest` | `rest` : envoi + import ; `file` : écriture du XML seulement |
| `require_tag` | `opennms` | tag obligatoire (vide = toutes les VM) |
| `networks` | tous | réseaux autorisés pour l'IP primaire |
| `location` | Default | location Minion des nœuds |
| `include_hosts` | `false` | importer aussi les hyperviseurs |
| `max_removal_pct` | `50` | bloque si le nombre de nœuds baisse de plus de X % (`--force` pour passer outre) |

La foreign source créée par `--init-foreign-source` contient les détecteurs ICMP, SNMP, SSH, HTTP(S), RDP et l'API Proxmox (TCP 8006). Elle contient aussi une politique qui ne garde que les IP de la requisition. Pour la personnaliser, utilisez `foreign_source_template` ou l'interface OpenNMS.

## Commandes utiles

```bash
proxmox2opennms.py -c <ini> --dry-run -v          # voir ce qui serait importé et pourquoi
proxmox2opennms.py -c <ini> --only DLA            # un seul cluster
proxmox2opennms.py -c <ini> --force               # forcer malgré max_removal_pct
proxmox2opennms.py -c <ini> --init-foreign-source # (re)créer les foreign sources
journalctl -u proxmox2opennms                     # journaux (timer systemd)
```

## Dépannage

Voir [docs/depannage.md](docs/depannage.md).

## Tests

```bash
python3 -m unittest discover -s tests -v
shellcheck install.sh uninstall.sh scripts/*.sh
```

Les tests utilisent une API Proxmox simulée et un faux serveur REST OpenNMS : aucun accès réseau n'est nécessaire.

## Désinstallation

```bash
sudo ./uninstall.sh          # garde la configuration
sudo ./uninstall.sh --purge  # supprime aussi la configuration et l'état
```

Les nœuds déjà importés restent dans OpenNMS. Pour les retirer, supprimez la requisition dans Admin → Manage Provisioning Requisitions.

## Licence

MIT, voir [LICENSE](LICENSE). © 2026 THIRD SARL.
