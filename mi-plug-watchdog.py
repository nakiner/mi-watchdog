#!/usr/bin/env python3
"""
mi-plug-watchdog — monitor a host; if it stays down, power-cycle a Xiaomi (Mi Home) smart plug.

Local LAN control via python-miio (no cloud needed). You need:
  - the plug's IP (make it a static DHCP lease on the router)
  - the plug's 32-hex-char miio token (extract once with xiaomi-cloud-tokens-extractor)

Examples:
  # server watchdog: 120s down -> socket off 30s -> on -> wait 30s -> IPMI power on:
  python3 mi-plug-watchdog.py --host 192.0.2.10 \
      --plug-ip 192.0.2.20 --token <32hex> \
      --ipmi-host 192.0.2.9 --ipmi-user <user> --ipmi-pass <pass> \
      --interval 30 --failures 4 --off-delay 30 --ipmi-delay 30 --cooldown 300

  # single check, for cron or testing (note: --failures 1 in this mode):
  python3 mi-plug-watchdog.py --host 192.0.2.10 --plug-ip 192.0.2.20 --token <32hex> \
      --once --failures 1 --dry-run
"""
import argparse
import logging
import os
import subprocess
import sys
import time

log = logging.getLogger("watchdog")


def ping(host: str, count: int = 2, timeout_s: int = 3) -> bool:
    # macOS ping: -t = overall timeout (s). Linux ping: -W = per-reply timeout (s).
    if sys.platform == "darwin":
        cmd = ["ping", "-c", str(count), "-t", str(timeout_s), host]
    else:
        cmd = ["ping", "-c", str(count), "-W", str(timeout_s), host]
    return subprocess.run(cmd, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


class MiPlug:
    def __init__(self, ip: str, token: str, dry_run: bool = False):
        self.ip, self.token, self.dry_run = ip, token, dry_run

    def set_power(self, on: bool):
        state = "ON" if on else "OFF"
        if self.dry_run:
            log.info("[dry-run] would set plug %s -> %s", self.ip, state)
            return
        from miio import Device, DeviceException  # lazy: dry-run works without python-miio
        dev = Device(self.ip, self.token)
        try:
            # MIoT-spec plugs (e.g. cuco.plug.v2eur): service 2 (switch), property 1 (power)
            dev.send("set_properties",
                     [{"did": "power", "siid": 2, "piid": 1, "value": on}])
        except DeviceException:
            dev.send("set_power", ["on" if on else "off"])  # legacy miio plugs
        log.info("plug %s -> %s", self.ip, state)

    def cycle(self, off_delay: int = 10):
        self.set_power(False)
        time.sleep(off_delay)
        self.set_power(True)


def ipmi_power_on(host: str, user: str, password: str, dry_run: bool = False,
                  attempts: int = 8, retry_delay: int = 15) -> None:
    """Send 'chassis power on' via pyghmi (IPMI 2.0 / RMCP+). No-op if already on.

    After a real power cut the BMC itself needs a while to boot before it answers
    IPMI at all, so the status probe is retried for attempts*retry_delay seconds.
    """
    if dry_run:
        log.info("[dry-run] would send IPMI chassis power on to %s", host)
        return
    from pyghmi.ipmi.command import Command  # lazy: dry-run works without pyghmi

    bmc, state = None, None
    for i in range(attempts):
        try:
            bmc = Command(bmc=host, userid=user, password=password)
            state = bmc.get_power().get("powerstate", "unknown")
            break
        except Exception as e:
            log.warning("IPMI probe %d/%d failed (%s) — BMC still booting? retry in %ds",
                        i + 1, attempts, e, retry_delay)
            time.sleep(retry_delay)
    else:
        raise RuntimeError(f"IPMI unreachable after {attempts} attempts")

    if state == "off":
        bmc.set_power("on")
        log.info("IPMI: power on sent to %s", host)
    else:
        log.info("IPMI: %s powerstate=%r — already on, nothing to do", host, state)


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


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Every option can also be set via env: WATCHDOG_HOST, WATCHDOG_PLUG_IP,\n"
               "WATCHDOG_PLUG_TOKEN, WATCHDOG_GUARD_HOST, WATCHDOG_IPMI_HOST,\n"
               "WATCHDOG_IPMI_USER, WATCHDOG_IPMI_PASS, WATCHDOG_IPMI_DELAY,\n"
               "WATCHDOG_INTERVAL, WATCHDOG_FAILURES, WATCHDOG_OFF_DELAY,\n"
               "WATCHDOG_COOLDOWN, WATCHDOG_ONCE=1, WATCHDOG_DRY_RUN=1.\n"
               "CLI args take precedence over env vars.")
    p.add_argument("--host", default=_env("HOST"), required=_env("HOST") is None,
                   help="IP/hostname to monitor")
    p.add_argument("--plug-ip", default=_env("PLUG_IP"),
                   required=_env("PLUG_IP") is None)
    p.add_argument("--token", default=_env("PLUG_TOKEN"),
                   required=_env("PLUG_TOKEN") is None,
                   help="32-hex-char miio device token")
    p.add_argument("--guard-host", default=_env("GUARD_HOST"),
                   help="only power-cycle if this host (e.g. your gateway) still answers — "
                        "avoids cycling when YOUR network is the problem")
    p.add_argument("--ipmi-host", default=_env("IPMI_HOST"),
                   help="BMC address for an IPMI 'chassis power on' after the socket "
                        "is restored (e.g. a Supermicro BMC)")
    p.add_argument("--ipmi-user", default=_env("IPMI_USER", "ADMIN"))
    p.add_argument("--ipmi-pass", default=_env("IPMI_PASS", ""))
    p.add_argument("--ipmi-delay", type=int, default=_env_int("IPMI_DELAY", 30),
                   help="seconds to wait after socket power-on before the IPMI power on")
    p.add_argument("--interval", type=int, default=_env_int("INTERVAL", 30),
                   help="seconds between checks")
    p.add_argument("--failures", type=int, default=_env_int("FAILURES", 3),
                   help="consecutive failed checks before cycling")
    p.add_argument("--off-delay", type=int, default=_env_int("OFF_DELAY", 10),
                   help="seconds the plug stays off")
    p.add_argument("--cooldown", type=int, default=_env_int("COOLDOWN", 600),
                   help="minimum seconds between power cycles")
    p.add_argument("--once", action="store_true", default=_env_bool("ONCE"),
                   help="single check then exit (for cron); exit 0=up, 1=down")
    p.add_argument("--dry-run", action="store_true", default=_env_bool("DRY_RUN"),
                   help="log what would happen, never touch the plug")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    plug = MiPlug(args.plug_ip, args.token, args.dry_run)
    fails, last_cycle, up = 0, 0.0, True

    try:
        while True:
            up = ping(args.host)
            if up:
                if fails:
                    log.info("%s recovered after %d failed check(s)", args.host, fails)
                fails = 0
            else:
                fails += 1
                log.warning("%s DOWN (%d/%d)", args.host, fails, args.failures)

            if fails >= args.failures:
                now = time.monotonic()
                if now - last_cycle < args.cooldown:
                    log.warning("still down, but in cooldown (%.0fs left)",
                                args.cooldown - (now - last_cycle))
                elif args.guard_host and not ping(args.guard_host, count=1):
                    log.error("guard host %s also down — local network issue, "
                              "NOT cycling the plug", args.guard_host)
                    fails = 0
                else:
                    log.error("%s unreachable — power-cycling plug %s",
                              args.host, args.plug_ip)
                    try:
                        plug.cycle(args.off_delay)
                        if args.ipmi_host:
                            log.info("waiting %ds, then IPMI power on via %s",
                                     args.ipmi_delay, args.ipmi_host)
                            time.sleep(args.ipmi_delay)
                            ipmi_power_on(args.ipmi_host, args.ipmi_user,
                                          args.ipmi_pass, args.dry_run)
                    except Exception:
                        log.exception("recovery action failed")
                    last_cycle = time.monotonic()
                    fails = 0  # the cooldown gives the host time to boot

            if args.once:
                return 0 if up else 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log.info("stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
