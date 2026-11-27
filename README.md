# mi-plug-watchdog

Pings a host and, if it stays down, **power-cycles a Xiaomi (Mi Home) smart plug** over the LAN — then optionally sends an **IPMI `chassis power on`** to a server BMC (e.g. Supermicro) once the power is back. Designed to run as a small Docker container, including as a [RouterOS container](https://help.mikrotik.com/docs/spaces/ROS/pages/84902929/Container) on ARM64 MikroTik devices (RB5009 etc.).

## Behavior

```
host down (no ping AND no TCP_PORTS answer) for FAILURES x INTERVAL seconds
  -> guard host still reachable? (otherwise it's the network: do nothing)
  -> plug OFF -> OFF_DELAY seconds (PSUs drain) -> plug ON (retried until confirmed)
  -> IPMI_DELAY seconds -> IPMI 'chassis power on' (skipped if BMC reports already on)
  -> COOLDOWN before the next cycle; doubles (up to MAX_COOLDOWN) while the host
     never comes back, resets once it is seen up
```

- Legacy (`set_power`) and MIoT (`set_properties`, siid 2 / piid 1) plug protocols are both tried automatically — works with old and new plugs.
- **The host counts as up if any probe answers**: ICMP, or any port in `WATCHDOG_TCP_PORTS` (for Proxmox `22,8006`). A busy host that drops ICMP is not cut.
- `--guard-host` (or `WATCHDOG_GUARD_HOST`): use another machine **on the same LAN segment as the host** (not the router the container runs on). If it is *also* unreachable, the problem is the network and the plug is left alone.
- **The plug always ends up ON**: ON is retried until the plug confirms it, and ON is also sent if an OFF could not be confirmed (its reply may just have been lost).
- **The cooldown survives restarts**: it is stored in `WATCHDOG_STATE_FILE` (default `/data/watchdog-state.json`). Keep `/data` on persistent storage.
- **IPMI uses a fresh session per attempt** (a separate process), so one failure no longer poisons every retry. If the BIOS is set to power on after AC loss, you can leave `WATCHDOG_IPMI_HOST` unset.
- `--dry-run` / `WATCHDOG_DRY_RUN=1`: logs what it would do, never touches the plug. Use it during planned maintenance.

## Configuration (environment variables)

| Env var | Default | Required | Meaning |
|---|---|---|---|
| `WATCHDOG_HOST` | — | **yes** | IP/hostname to monitor |
| `WATCHDOG_PLUG_IP` | — | **yes** | smart plug IP (static DHCP lease recommended) |
| `WATCHDOG_PLUG_TOKEN` | — | **yes** | 32-hex miio device token (see below) |
| `WATCHDOG_IPMI_HOST` | — | no | BMC address for IPMI power-on |
| `WATCHDOG_IPMI_USER` | `ADMIN` | no | IPMI user |
| `WATCHDOG_IPMI_PASS` | — | no | IPMI password |
| `WATCHDOG_TCP_PORTS` | — | no | comma-separated ports; host is up if ping **or** any port answers (e.g. `22,8006`) |
| `WATCHDOG_GUARD_HOST` | — | no | another LAN machine; don't cycle if this is also unreachable |
| `WATCHDOG_INTERVAL` | `30` | no | seconds between checks |
| `WATCHDOG_FAILURES` | `10` | no | consecutive failures before cycling (10 x 30 s = 5 min) |
| `WATCHDOG_OFF_DELAY` | `60` | no | seconds the plug stays off (PSU drain) |
| `WATCHDOG_IPMI_DELAY` | `60` | no | wait after plug-on before IPMI (the probe then retries for ~5 min) |
| `WATCHDOG_COOLDOWN` | `1200` | no | minimum seconds between cycles |
| `WATCHDOG_MAX_COOLDOWN` | `14400` | no | cap for the doubling cooldown |
| `WATCHDOG_STATE_FILE` | `/data/watchdog-state.json` | no | persisted cooldown; empty = in-memory only |
| `WATCHDOG_ONCE` | — | no | `1` = single check then exit (exit 0 = up, 1 = down) |
| `WATCHDOG_DRY_RUN` | — | no | `1` = log only, never touch the plug |

Every setting also exists as a CLI flag (`--host`, `--plug-ip`, ...); CLI wins over env. Run `--help` for the list.

## Getting the plug token

The miio token is required for local control. Easiest way to extract it (needs your Mi account credentials; the plug must be paired in Mi Home):

```bash
git clone https://github.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor
cd Xiaomi-cloud-tokens-extractor
pip install -r requirements.txt
python3 token_extractor.py
```

- Use the **same server region** as in Mi Home → *Profile → Settings → Region*.
- It prints every device's name, model, IP and **token**.
- The token **changes if you reset/re-pair** the plug — re-extract and update the env.

## Build & publish

```bash
docker build -t <you>/mi-watchdog:latest .
docker push <you>/mi-watchdog:latest
```

Image is multi-arch friendly (`python:3.13-alpine`); build on ARM64 for a RB5009.

## Running on RouterOS (container)

```routeros
# veth on the docker bridge (adjust names to your setup)
/interface veth add name=veth-watchdog address=10.66.0.3/24 gateway=10.66.0.1
/interface bridge port add bridge=docker interface=veth-watchdog

# env
/container env add name=watchdog key=WATCHDOG_HOST       value=10.0.0.10
/container env add name=watchdog key=WATCHDOG_PLUG_IP    value=10.0.0.20
/container env add name=watchdog key=WATCHDOG_PLUG_TOKEN value=<32hex>
/container env add name=watchdog key=WATCHDOG_IPMI_HOST  value=10.0.0.5
/container env add name=watchdog key=WATCHDOG_IPMI_USER  value=<user>
/container env add name=watchdog key=WATCHDOG_IPMI_PASS  value=<pass>
/container env add name=watchdog key=WATCHDOG_TCP_PORTS  value=22,8006
/container env add name=watchdog key=WATCHDOG_GUARD_HOST value=10.0.0.30

# container (RouterOS 7.20+ remote-image, or upload a docker-save tar and use file=)
/container add remote-image=<you>/mi-watchdog:latest \
    interface=veth-watchdog envlists=watchdog root-dir=mi-watchdog \
    start-on-boot=yes logging=yes
/container start [find]
/log print follow where topics~"container"
```

> **Same-subnet gotcha:** many Xiaomi plugs answer miio **only from their own subnet**.
> If the container sits on another subnet (typical `docker` bridge), masquerade its
> traffic to the router's LAN IP or the plug will stay silent:
> `/ip firewall nat add chain=srcnat src-address=<container-subnet> dst-address=<lan-subnet> action=masquerade`

## Running locally

```bash
python3 -m venv venv && ./venv/bin/pip install python-miio pyghmi
./venv/bin/python mi-plug-watchdog.py --host 10.0.0.10 --plug-ip 10.0.0.20 --token <32hex>
```
