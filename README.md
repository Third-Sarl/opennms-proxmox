# opennms-proxmox

🇬🇧 **English** · 🇫🇷 [Français](README.fr.md)

![opennms-proxmox: import Proxmox VE into OpenNMS](docs/images/opennms-proxmox-social.png)

Automatically imports **Proxmox VE virtual machines, LXC containers and hypervisor nodes** into **OpenNMS** (Horizon / Meridian), the same way the built-in `vmware://` handler does for vCenter.

```
Proxmox VE API ──(read-only token)──▶ proxmox2opennms.py ──(REST)──▶ OpenNMS Provisiond
   VMs / LXC / nodes                     requisition XML                nodes + detectors
```

- **No dependencies**: Python 3.10+ standard library only.
- **Reliable IPs**: taken from the QEMU Guest Agent or LXC interfaces, falling back to cloud-init / `netX` config, then to the last known IP. `lo`, `docker*`, `veth*` and link-local addresses are ignored, and you can restrict the primary IP to your management networks.
- **Tag-based selection**: only VMs tagged `opennms` are imported. Other Proxmox tags become OpenNMS surveillance categories.
- **Rich data**: assets (CPU, RAM, description), metadata `requisition:pve-vmid`, `pve-node`, `pve-type`, `pve-pool`, `pve-tags`, and a configurable Minion location per cluster.
- **Multi-cluster**: one requisition per cluster, each with its own location.
- **Safeguards**: never pushes an empty requisition, blocks the push when the node count drops sharply (`max_removal_pct`), and keeps a VM whose IP is temporarily unavailable instead of deleting it.

## Quick start

### 1. On Proxmox (any node of the cluster)

```bash
./scripts/pve-create-token.sh            # opennms@pve user + read-only role + API token
./scripts/pve-tag-vms.sh 101 102 105     # adds the "opennms" tag + enables the guest agent option
```

The script picks the privileges matching your Proxmox version:

| Proxmox VE | `OpenNMS-Import` role privileges |
|---|---|
| 7.x / 8.x | `VM.Audit, Sys.Audit, VM.Monitor` |
| 9.x | `VM.Audit, Sys.Audit, VM.GuestAgent.Audit` |

Inside each VM, install `qemu-guest-agent`, then **Shutdown and Start the VM from Proxmox**. A reboot from inside the guest is not enough.

### 2. On OpenNMS

1. Create a `provision-proxmox` user with the `ROLE_REST` and `ROLE_PROVISION` roles (Admin → Configure Users).
2. Install:

```bash
sudo ./install.sh                                   # script, config, hourly systemd timer
sudo vi /opt/opennms/etc/proxmox2opennms.ini        # host, token, password, networks, location
sudo -u opennms /opt/opennms/bin/proxmox2opennms.py -c /opt/opennms/etc/proxmox2opennms.ini --dry-run -v
sudo ./install.sh --init                            # foreign sources + first sync
```

Check:

```bash
sudo -u postgres psql opennms -c "select nodeid,nodelabel,foreignid from node where foreignsource like 'Proxmox-%';"
```

## How it works

On each run (hourly by default), the script:

1. reads `/cluster/resources` and `/cluster/status` from the Proxmox API;
2. skips templates, VMs without the required tag and, by default, stopped VMs;
3. resolves IPs (guest agent → cloud-init / `netX` → last known IP);
4. pushes the requisition with `POST /rest/requisitions`, then triggers the import with `PUT /rest/requisitions/<name>/import?rescanExisting=dbonly`.

Foreign IDs are `qemu-<vmid>`, `lxc-<vmid>` and `host-<node>`. A VM restored under a different VMID therefore shows up as a new node.

## Configuration

All options are documented in [`etc/proxmox2opennms.ini.example`](etc/proxmox2opennms.ini.example) (comments in French). The main ones:

| Option | Default | Purpose |
|---|---|---|
| `mode` | `rest` | `rest`: push + import; `file`: only write the XML |
| `require_tag` | `opennms` | required tag (empty = all VMs) |
| `networks` | all | networks allowed for the primary IP |
| `location` | Default | Minion location of the nodes |
| `include_hosts` | `false` | also import the hypervisor nodes |
| `max_removal_pct` | `50` | block the push if the node count drops by more than X % (`--force` to override) |

The foreign source created by `--init-foreign-source` includes ICMP, SNMP, SSH, HTTP(S), RDP and Proxmox API (TCP 8006) detectors, plus a policy that only keeps the requisition IPs. Customize it with `foreign_source_template` or in the OpenNMS UI.

## Useful commands

```bash
proxmox2opennms.py -c <ini> --dry-run -v          # show what would be imported, and why
proxmox2opennms.py -c <ini> --only DLA            # a single cluster
proxmox2opennms.py -c <ini> --force               # push despite max_removal_pct
proxmox2opennms.py -c <ini> --init-foreign-source # (re)create the foreign sources
journalctl -u proxmox2opennms                     # logs (systemd timer)
```

## Troubleshooting

Always start with a dry run and read the summary line `VM/CT vues=… retenues=… ignorees(tag)=… ignorees(etat)=… sans IP=…` (seen / kept / skipped by tag / skipped by state / no IP):

| Symptom | Cause | Fix |
|---|---|---|
| High `ignorees(tag)` | VMs are not tagged | `scripts/pve-tag-vms.sh <vmid…>`, or leave `require_tag` empty |
| High `ignorees(etat)` | VMs are stopped | start them, or `only_running = false` |
| `sans IP`, API says `No QEMU guest agent configured` | agent option disabled on the VM | `qm set <vmid> --agent enabled=1`, then Shutdown/Start |
| `sans IP`, HTTP 500 on `agent/network-get-interfaces` | agent not installed / not running in the guest | install and enable `qemu-guest-agent` |
| `sans IP` while candidates are listed | IP outside `networks` | adjust `networks` |
| `invalid privilege 'VM.GuestAgent.Audit'` | Proxmox 8.x | use `VM.Monitor` (the token script does it) |
| `-bash: !import=…: event not found` | the `!` of the token inside double quotes | use **single** quotes |
| `push bloque` | sharp drop in node count | check tags/VMs, then rerun with `--force` if intended |
| HTTP 401/403 from OpenNMS | wrong account or roles | `ROLE_REST` + `ROLE_PROVISION` |

Full guide (French): [docs/depannage.md](docs/depannage.md).

Note: `provisiond.log` logs at WARN level by default, so new nodes do not appear there; check the database instead. `mode = file` (a Provisiond `file://` requisition-def) is no longer recommended: in testing, Provisiond imported a 2-node file with `NodeCount: 1`, while the same XML worked through the REST API.

## Tests

```bash
python3 -m unittest discover -s tests -v
shellcheck install.sh uninstall.sh scripts/*.sh
```

Tests use a simulated Proxmox API and a fake OpenNMS REST server: no network access needed.

## Uninstall

```bash
sudo ./uninstall.sh          # keeps the configuration
sudo ./uninstall.sh --purge  # also removes configuration and state
```

Already imported nodes stay in OpenNMS. To remove them, delete the requisition in Admin → Manage Provisioning Requisitions.

## Contributing

Issues and pull requests are welcome. Please run the tests and ShellCheck before submitting.

## License

MIT, see [LICENSE](LICENSE). © 2026 THIRD SARL.
