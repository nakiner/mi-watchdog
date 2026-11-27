#!/usr/bin/env python3
"""
mi-plug-watchdog — monitor a host; if it stays down, power-cycle a Xiaomi (Mi Home) smart plug.

Intended for a server that sometimes hangs so hard that only pulling AC power
helps: plug OFF, wait until the PSUs are fully drained, plug ON, then
(optionally) an IPMI 'chassis power on' in case the BIOS does not auto-start.

Safety rules:
  - the host counts as UP if ANY probe answers (ICMP, or one of --tcp-ports),
  - with --guard-host, nothing is cut while that host is also unreachable,
  - the plug is always switched back ON (retried until it confirms),
  - the cooldown is persisted (--state-file) so a container restart cannot
    cause an immediate second cut, and it doubles while the host keeps failing.

Local LAN control via python-miio (no cloud needed). You need:
  - the plug's IP (make it a static DHCP lease on the router)
  - the plug's 32-hex-char miio token (extract once with xiaomi-cloud-tokens-extractor)

Examples:
  python3 mi-plug-watchdog.py --host 192.0.2.10 --tcp-ports 22,8006 \
      --guard-host 192.0.2.30 --plug-ip 192.0.2.20 --token <32hex> \
      --ipmi-host 192.0.2.9 --ipmi-user <user> --ipmi-pass <pass>

  # single check, for cron or testing:
  python3 mi-plug-watchdog.py --host 192.0.2.10 --plug-ip 192.0.2.20 --token <32hex> \
      --once --failures 1 --dry-run
"""
import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import time

log = logging.getLogger("watchdog")


# --------------------------------------------------------------------------- probes

def ping(host: str, count: int = 2, timeout_s: int = 3) -> bool:
    # macOS ping: -t = overall timeout (s). Linux/busybox ping: -W = per-reply timeout (s).
    if sys.platform == "darwin":
        cmd = ["ping", "-c", str(count), "-t", str(timeout_s), host]
    else:
        cmd = ["ping", "-c", str(count), "-W", str(timeout_s), host]
    try:
        return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=count * timeout_s + 5).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def tcp_open(host: str, port: int, timeout_s: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def host_up(host: str, tcp_ports: list) -> bool:
    """UP if any probe answers: a busy host may drop ICMP but still accept TCP."""
    if ping(host):
        return True
    return any(tcp_open(host, p) for p in tcp_ports)


# --------------------------------------------------------------------------- plug

class MiPlug:
    def __init__(self, ip: str, token: str, dry_run: bool = False):
        self.ip, self.token, self.dry_run = ip, token, dry_run

    def _send(self, on: bool):
        from miio import Device, DeviceException  # lazy: dry-run works without python-miio
        dev = Device(self.ip, self.token)
        try:
            # MIoT-spec plugs (e.g. cuco.plug.v2eur): service 2 (switch), property 1 (power)
            dev.send("set_properties",
                     [{"did": "power", "siid": 2, "piid": 1, "value": on}])
        except DeviceException:
            dev.send("set_power", ["on" if on else "off"])  # legacy miio plugs

    def set_power(self, on: bool, attempts: int = 1, retry_delay: int = 10) -> bool:
        state = "ON" if on else "OFF"
        if self.dry_run:
            log.info("[dry-run] would set plug %s -> %s", self.ip, state)
            return True
        for i in range(1, attempts + 1):
            try:
                self._send(on)
                log.info("plug %s -> %s", self.ip, state)
                return True
            except Exception as e:
                log.warning("plug %s -> %s failed (%d/%d): %s",
                            self.ip, state, i, attempts, e)
                if i < attempts:
                    time.sleep(retry_delay)
        return False

    def cycle(self, off_delay: int) -> bool:
        """OFF, drain, ON. Returns False only if OFF never succeeded (nothing changed)."""
        if not self.set_power(False, attempts=3):
            # The plug may have switched OFF even though its reply was lost:
            # make sure it is ON again before giving up.
            log.error("could not confirm plug OFF; forcing it back ON")
            while not self.set_power(True, attempts=5):
                time.sleep(30)
            return False
        log.info("power cut; waiting %ds for the PSUs to drain", off_delay)
        time.sleep(off_delay)
        # Never leave the server without power: retry ON until the plug confirms.
        n = 0
        while not self.set_power(True, attempts=5):
            n += 1
            log.error("plug still OFF after %d retry rounds; retrying in 30s", n)
            time.sleep(30)
        return True


# --------------------------------------------------------------------------- IPMI

_IPMI_PROBE = r"""
import json, sys
from pyghmi.ipmi.command import Command
host, user, pw, power_on = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "1"
bmc = Command(bmc=host, userid=user, password=pw)
state = bmc.get_power().get("powerstate", "unknown")
if power_on and state == "off":
    bmc.set_power("on")
    state = "on-sent"
print(json.dumps({"state": state}))
"""


def ipmi_power_on(host: str, user: str, password: str, dry_run: bool = False,
                  attempts: int = 20, retry_delay: int = 15) -> bool:
    """IPMI 'chassis power on' if the BMC reports the chassis off.

    Each attempt runs in a fresh Python process: pyghmi caches IPMI sessions
    per process, so after one failure every retry in the same process reuses
    the dead session ("Session no longer connected").
    """
    if dry_run:
        log.info("[dry-run] would send IPMI chassis power on to %s", host)
        return True
    for i in range(1, attempts + 1):
        try:
            r = subprocess.run([sys.executable, "-c", _IPMI_PROBE, host, user, password, "1"],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                state = json.loads(r.stdout.strip().splitlines()[-1])["state"]
                if state == "on-sent":
                    log.info("IPMI: power on sent to %s", host)
                else:
                    log.info("IPMI: %s powerstate=%r — nothing to do", host, state)
                return True
            err = (r.stderr.strip().splitlines() or ["no output"])[-1]
        except (subprocess.TimeoutExpired, ValueError, KeyError, IndexError) as e:
            err = repr(e)
        log.warning("IPMI probe %d/%d failed (%s) — BMC still booting? retry in %ds",
                    i, attempts, err, retry_delay)
        time.sleep(retry_delay)
    log.error("IPMI unreachable after %d attempts; relying on BIOS AC-restore", attempts)
    return False


# --------------------------------------------------------------------------- state

class State:
    """Last cycle time and current cooldown, persisted across restarts (wall clock)."""

    def __init__(self, path, base_cooldown: int, max_cooldown: int):
        self.path, self.base, self.max = path, base_cooldown, max_cooldown
        self.last_cycle, self.cooldown = 0.0, base_cooldown
        if path:
            try:
                with open(path) as f:
                    d = json.load(f)
                self.last_cycle = float(d.get("last_cycle", 0))
                self.cooldown = int(d.get("cooldown", base_cooldown))
                log.info("state: last cycle %.0fs ago, cooldown %ds",
                         time.time() - self.last_cycle, self.cooldown)
            except FileNotFoundError:
                pass
            except Exception as e:
                log.warning("state file %s unreadable (%s); starting fresh", path, e)

    def save(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"last_cycle": self.last_cycle, "cooldown": self.cooldown}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("cannot write state file %s: %s", self.path, e)

    def remaining(self) -> float:
        return self.last_cycle + self.cooldown - time.time()

    def record_cycle(self, recovered_since_last: bool):
        # If the host never came back since the previous cut, cutting again sooner
        # will not help: back off exponentially instead of looping power cuts.
        if self.last_cycle and not recovered_since_last:
            self.cooldown = min(self.cooldown * 2, self.max)
        else:
            self.cooldown = self.base
        self.last_cycle = time.time()
        self.save()

    def healthy(self):
        if self.cooldown != self.base:
            self.cooldown = self.base
            self.save()


# --------------------------------------------------------------------------- config

def _env(key: str, default=None):
    """WATCHDOG_<key> env var; empty string counts as unset."""
    v = os.environ.get(f"WATCHDOG_{key}")
    return v if v not in (None, "") else default


def _env_int(key: str, default: int) -> int:
    try:
        return int(_env(key, default))
    except (TypeError, ValueError):
        return default


def _env_bool(key: str) -> bool:
    return str(_env(key, "")).lower() in ("1", "true", "yes", "on")


def _ports(value) -> list:
    if not value:
        return []
    return [int(p) for p in str(value).replace(" ", "").split(",") if p]


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Every option can also be set via env: WATCHDOG_HOST, WATCHDOG_TCP_PORTS,\n"
               "WATCHDOG_PLUG_IP, WATCHDOG_PLUG_TOKEN, WATCHDOG_GUARD_HOST,\n"
               "WATCHDOG_IPMI_HOST, WATCHDOG_IPMI_USER, WATCHDOG_IPMI_PASS,\n"
               "WATCHDOG_IPMI_DELAY, WATCHDOG_INTERVAL, WATCHDOG_FAILURES,\n"
               "WATCHDOG_OFF_DELAY, WATCHDOG_COOLDOWN, WATCHDOG_MAX_COOLDOWN,\n"
               "WATCHDOG_STATE_FILE, WATCHDOG_ONCE=1, WATCHDOG_DRY_RUN=1.\n"
               "CLI args take precedence over env vars.")
    p.add_argument("--host", default=_env("HOST"), required=_env("HOST") is None,
                   help="IP/hostname to monitor")
    p.add_argument("--tcp-ports", type=_ports, default=_ports(_env("TCP_PORTS")),
                   help="comma-separated TCP ports; the host counts as up if ping OR any "
                        "port answers (e.g. 22,8006 for Proxmox)")
    p.add_argument("--plug-ip", default=_env("PLUG_IP"),
                   required=_env("PLUG_IP") is None)
    p.add_argument("--token", default=_env("PLUG_TOKEN"),
                   required=_env("PLUG_TOKEN") is None,
                   help="32-hex-char miio device token")
    p.add_argument("--guard-host", default=_env("GUARD_HOST"),
                   help="another machine on the SAME LAN segment as --host: never cut "
                        "power while it is unreachable too (network problem, not a hang)")
    p.add_argument("--ipmi-host", default=_env("IPMI_HOST"),
                   help="BMC address for an IPMI 'chassis power on' after the socket "
                        "is restored (only needed if the BIOS does not auto-power-on)")
    p.add_argument("--ipmi-user", default=_env("IPMI_USER", "ADMIN"))
    p.add_argument("--ipmi-pass", default=_env("IPMI_PASS", ""))
    p.add_argument("--ipmi-delay", type=int, default=_env_int("IPMI_DELAY", 60),
                   help="seconds to wait after socket power-on before the IPMI power on")
    p.add_argument("--interval", type=int, default=_env_int("INTERVAL", 30),
                   help="seconds between checks")
    p.add_argument("--failures", type=int, default=_env_int("FAILURES", 10),
                   help="consecutive failed checks before cycling (10 x 30s = 5 min)")
    p.add_argument("--off-delay", type=int, default=_env_int("OFF_DELAY", 60),
                   help="seconds the plug stays off (let the PSUs fully drain)")
    p.add_argument("--cooldown", type=int, default=_env_int("COOLDOWN", 1200),
                   help="minimum seconds between power cycles (doubles while the host "
                        "keeps failing)")
    p.add_argument("--max-cooldown", type=int, default=_env_int("MAX_COOLDOWN", 4 * 3600),
                   help="upper bound for the growing cooldown")
    p.add_argument("--state-file", default=_env("STATE_FILE", "/data/watchdog-state.json"),
                   help="where the last cycle time is persisted; '' disables")
    p.add_argument("--once", action="store_true", default=_env_bool("ONCE"),
                   help="single check then exit (for cron); exit 0=up, 1=down")
    p.add_argument("--dry-run", action="store_true", default=_env_bool("DRY_RUN"),
                   help="log what would happen, never touch the plug")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    plug = MiPlug(args.plug_ip, args.token, args.dry_run)
    state = State(args.state_file or None, args.cooldown, args.max_cooldown)
    fails, up = 0, True
    recovered = True  # host seen up since the last power cycle

    log.info("watching %s (tcp %s), %d x %ds before cutting, guard=%s, dry_run=%s",
             args.host, args.tcp_ports or "-", args.failures, args.interval,
             args.guard_host or "-", args.dry_run)

    try:
        while True:
            up = host_up(args.host, args.tcp_ports)
            if up:
                if fails:
                    log.info("%s recovered after %d failed check(s)", args.host, fails)
                fails = 0
                if not recovered:
                    log.info("%s is back after the power cycle", args.host)
                recovered = True
                state.healthy()
            else:
                fails += 1
                log.warning("%s DOWN (%d/%d)", args.host, fails, args.failures)

            if fails >= args.failures:
                left = state.remaining()
                if left > 0:
                    log.warning("still down, but in cooldown (%.0fs left)", left)
                elif args.guard_host and not host_up(args.guard_host, []):
                    log.error("guard host %s also unreachable — network problem, "
                              "NOT cutting power", args.guard_host)
                    fails = 0
                else:
                    log.error("%s unreachable for %ds — power-cycling plug %s",
                              args.host, fails * args.interval, args.plug_ip)
                    if plug.cycle(args.off_delay):
                        state.record_cycle(recovered)
                        recovered = False
                        if args.ipmi_host:
                            log.info("waiting %ds, then IPMI power on via %s",
                                     args.ipmi_delay, args.ipmi_host)
                            time.sleep(args.ipmi_delay)
                            ipmi_power_on(args.ipmi_host, args.ipmi_user,
                                          args.ipmi_pass, args.dry_run)
                        log.info("next power cycle allowed in %ds at the earliest",
                                 state.cooldown)
                    fails = 0

            if args.once:
                return 0 if up else 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log.info("stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
