# mi-plug-watchdog

Pings a host and, if it stays down, **power-cycles a Xiaomi (Mi Home) smart plug** over the LAN — then optionally sends an **IPMI `chassis power on`** to a server BMC (e.g. Supermicro) once the power is back. Designed to run as a small Docker container, including as a [RouterOS container](https://help.mikrotik.com/docs/spaces/ROS/pages/84902929/Container) on ARM64 MikroTik devices (RB5009 etc.).

## Behavior

```
host down for FAILURES x INTERVAL seconds
  -> plug OFF -> OFF_DELAY seconds -> plug ON
  -> IPMI_DELAY seconds -> IPMI 'chassis power on' (skipped if BMC reports already on)
  -> COOLDOWN before the next cycle is allowed
```

- Legacy (`set_power`) and MIoT (`set_properties`, siid 2 / piid 1) plug protocols are both tried automatically — works with old and new plugs.
- `--guard-host` (or `WATCHDOG_GUARD_HOST`): if this host is *also* dead, your own network is the problem and the plug is left alone.
- `--dry-run` / `WATCHDOG_DRY_RUN=1`: logs what it would do, never touches the plug.

## Configuration (environment variables)

| Env var | Default | Required | Meaning |
|---|---|---|---|
| `WATCHDOG_HOST` | — | **yes** | IP/hostname to monitor |
| `WATCHDOG_PLUG_IP` | — | **yes** | smart plug IP (static DHCP lease recommended) |
| `WATCHDOG_PLUG_TOKEN` | — | **yes** | 32-hex miio device token (see below) |
| `WATCHDOG_IPMI_HOST` | — | no | BMC address for IPMI power-on |
| `WATCHDOG_IPMI_USER` | `ADMIN` | no | IPMI user |
| `WATCHDOG_IPMI_PASS` | — | no | IPMI password |
| `WATCHDOG_GUARD_HOST` | — | no | don't cycle if this is also unreachable |
| `WATCHDOG_INTERVAL` | `30` | no | seconds between checks |
| `WATCHDOG_FAILURES` | `3` | no | consecutive failures before cycling (4 x 30 s = 120 s) |
| `WATCHDOG_OFF_DELAY` | `10` | no | seconds the plug stays off |
| `WATCHDOG_IPMI_DELAY` | `30` | no | wait after plug-on before IPMI (BMC needs time to boot; the probe retries for ~2 min) |
| `WATCHDOG_COOLDOWN` | `600` | no | minimum seconds between cycles |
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
/container env add name=watchdog key=WATCHDOG_FAILURES   value=4
/container env add name=watchdog key=WATCHDOG_OFF_DELAY  value=30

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
