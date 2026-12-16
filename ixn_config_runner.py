#!/usr/bin/env python3
"""
Find every IxNetwork config matching "config.*.ixncfg" under a root folder and,
for each one:

  1. load the config into an IxNetwork session
  2. map the config's vports to the test ports given on the command line
  3. start all protocols and wait for the sessions to come up
  4. generate + apply traffic and verify the apply succeeded
  5. start traffic, let it run, stop it
  6. print the warnings/errors from the IxNetwork error/warning window
  7. stop protocols, delete the chassis from the config
  8. save the config into the output directory

Requires:  pip install -U ixnetwork-restpy

Examples
--------
  # Two ports, mapped to the config's vports in order
  python ixn_config_runner.py --api-server 10.36.74.213 \
      --root C:/configs --output-dir C:/configs_out \
      --ports "10.36.74.213;1;9" "10.36.74.213;1;10"

  # Map by vport name instead of order
  python ixn_config_runner.py --api-server 10.36.74.213 \
      --root C:/configs --output-dir C:/configs_out \
      --port-map '{"Ethernet - 001": "10.36.74.213;1;9", "Ethernet - 002": "10.36.74.213;1;10"}'
"""

import argparse
import fnmatch
import json
import os
import sys
import time
import traceback

try:
    from ixnetwork_restpy import Files, SessionAssistant, StatViewAssistant
except ImportError:
    sys.exit("ixnetwork_restpy is missing or incomplete: run  pip install -U ixnetwork-restpy")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def log(msg, level="INFO"):
    print(f"{time.strftime('%H:%M:%S')} [{level:5}] {msg}", flush=True)


def find_configs(root, pattern):
    """Walk root recursively and return every file whose name matches pattern."""
    matches = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if fnmatch.fnmatch(name, pattern):
                matches.append(os.path.join(dirpath, name))
    return sorted(matches)


def normalise_location(loc):
    """Accept 'ip;card;port', 'ip/card/port' or 'ip:card:port' -> 'ip;card;port'."""
    loc = loc.strip()
    for sep in ("/", ":"):
        if loc.count(sep) == 2 and ";" not in loc:
            loc = loc.replace(sep, ";")
    parts = loc.split(";")
    if len(parts) != 3:
        raise ValueError(f"Bad port location '{loc}', expected ip;card;port")
    return loc


def build_port_assignment(vports, args):
    """Return a list of (vport_name, location) pairs for this config."""
    names = [v.Name for v in vports]
    if args.port_map:
        mapping = {k: normalise_location(v) for k, v in args.port_map.items()}
        missing = [n for n in names if n not in mapping]
        if missing:
            raise ValueError(f"--port-map has no entry for vport(s): {missing}")
        return [(n, mapping[n]) for n in names]

    ports = [normalise_location(p) for p in args.ports]
    if len(ports) < len(names):
        raise ValueError(
            f"Config has {len(names)} vports {names} but only {len(ports)} port(s) were given"
        )
    return list(zip(names, ports))


def print_app_errors(ixnetwork, levels):
    """Print entries from the IxNetwork error/warning window (Globals.AppErrors)."""
    found = 0
    try:
        for app_err in ixnetwork.Globals.AppErrors.find():
            for err in app_err.Error.find():
                level = (err.ErrorLevel or "").replace("k", "", 1).upper()  # kError -> ERROR
                if levels and level not in levels:
                    continue
                found += 1
                log(
                    f"{err.Name} (x{err.InstanceCount}): {(err.Description or '').strip()}",
                    level=level[:5] or "?",
                )
    except Exception as exc:  # error window must never abort the run
        log(f"Could not read the error/warning window: {exc}", "WARN")
        return -1
    if not found:
        log("Error/warning window: no " + "/".join(sorted(levels)).lower() + " entries")
    return found


def wait_for_protocols(ixnetwork, timeout):
    """Wait until no protocol session is 'not started' or 'down'."""
    if not ixnetwork.Topology.find():
        log("Config has no topologies - skipping protocol wait")
        return True
    try:
        view = StatViewAssistant(ixnetwork, "Protocols Summary", Timeout=timeout)
        view.CheckCondition("Sessions Not Started", StatViewAssistant.EQUAL, 0, Timeout=timeout)
        view.CheckCondition("Sessions Down", StatViewAssistant.EQUAL, 0, Timeout=timeout)
        log("All protocol sessions are up")
        return True
    except Exception as exc:
        log(f"Protocols did not all come up within {timeout}s: {exc}", "WARN")
        return False


def apply_traffic(ixnetwork):
    """Generate and apply traffic. Returns True when apply succeeded."""
    traffic = ixnetwork.Traffic
    items = traffic.TrafficItem.find()
    if not items:
        log("Config has no traffic items - skipping traffic")
        return None
    log(f"Generating {len(items)} traffic item(s)")
    items.Generate()
    log("Applying traffic")
    traffic.Apply()
    state = traffic.refresh().State
    if state in ("unapplied", "error", "locked"):
        log(f"Traffic apply FAILED - traffic state is '{state}'", "ERROR")
        return False
    log(f"Traffic applied successfully (state='{state}')")
    return True


# --------------------------------------------------------------------------- #
# per-config work
# --------------------------------------------------------------------------- #
def run_config(session, cfg_path, args):
    ixnetwork = session.Ixnetwork
    result = {"config": cfg_path, "ports": False, "protocols": None,
              "applied": None, "started": None, "saved": None, "errors": None}

    log("=" * 78)
    log(f"Config: {cfg_path}")
    ixnetwork.NewConfig()
    ixnetwork.LoadConfig(Files(cfg_path, local_file=True))

    # --- only configs with exactly --required-ports vports are run ---------
    vports = ixnetwork.Vport.find()
    if len(vports) != args.required_ports:
        reason = f"config has {len(vports)} port(s), {args.required_ports} required"
        log(f"SKIP: {reason}", "WARN")
        result["skipped"] = reason
        return result

    # --- ports -------------------------------------------------------------
    for v in vports:
        log(f"  vport '{v.Name}' was assigned to '{v.AssignedTo or '-'}' in the config")
    assignment = build_port_assignment(vports, args)

    port_map = session.PortMapAssistant()
    for name, loc in assignment:
        log(f"  map vport '{name}' -> {loc}")
        port_map.Map(Location=loc, Name=name)
    port_map.Connect(ForceOwnership=True, IgnoreLinkUp=args.ignore_link_up,
                     LinkUpTimeout=args.link_up_timeout)
    result["ports"] = True
    log("Ports connected")

    try:
        # --- protocols -----------------------------------------------------
        log("Starting all protocols")
        ixnetwork.StartAllProtocols(Arg1="sync")
        result["protocols"] = wait_for_protocols(ixnetwork, args.protocol_timeout)

        # --- traffic -------------------------------------------------------
        result["applied"] = apply_traffic(ixnetwork)
        if result["applied"]:
            log("Starting traffic")
            ixnetwork.Traffic.StartStatelessTrafficBlocking()
            state = ixnetwork.Traffic.refresh().State
            result["started"] = state.startswith("started")
            log(f"Traffic state after start: '{state}'",
                "INFO" if result["started"] else "ERROR")
            if result["started"] and args.traffic_duration > 0:
                log(f"Letting traffic run for {args.traffic_duration}s")
                time.sleep(args.traffic_duration)
            log("Stopping traffic")
            ixnetwork.Traffic.StopStatelessTrafficBlocking()
    finally:
        # --- error/warning window (always, even if a step above failed) ----
        log("IxNetwork error/warning window:")
        result["errors"] = print_app_errors(ixnetwork, set(args.levels))

        log("Stopping all protocols")
        try:
            ixnetwork.StopAllProtocols(Arg1="sync")
        except Exception as exc:
            log(f"StopAllProtocols failed: {exc}", "WARN")

        # --- delete chassis and save -----------------------------------------
        chassis = ixnetwork.AvailableHardware.Chassis.find()
        log(f"Deleting {len(chassis)} chassis from the config")
        if chassis:
            chassis.remove()

        rel = os.path.relpath(cfg_path, args.root)
        out_path = os.path.join(args.output_dir, rel)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        remote_name = os.path.basename(cfg_path)
        ixnetwork.SaveConfig(Files(remote_name, local_file=False))
        session.Session.DownloadFile(remote_name, out_path)
        result["saved"] = out_path
        log(f"Saved config -> {out_path}")

    return result


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api-server", required=True, help="IxNetwork API server / IxNetwork Web IP")
    p.add_argument("--rest-port", type=int, default=443,
                   help="443 for IxNetwork Web (Linux), 11009 for a Windows API server")
    p.add_argument("--user", default="admin")
    p.add_argument("--password", default=os.environ.get("IXN_PASSWORD", "admin"),
                   help="default: $IXN_PASSWORD or 'admin'")
    p.add_argument("--session-id", type=int, help="reuse an existing session instead of creating one")
    p.add_argument("--keep-session", action="store_true",
                   help="do not delete the session the script created")

    p.add_argument("--root", required=True, help="folder to search recursively")
    p.add_argument("--pattern", default="config.*.ixncfg", help="file name pattern")
    p.add_argument("--output-dir", required=True, help="where the saved configs go")

    ports = p.add_mutually_exclusive_group(required=True)
    ports.add_argument("--ports", nargs="+",
                       help="test ports 'ip;card;port', mapped to the config's vports in order")
    ports.add_argument("--port-map", type=json.loads,
                       help='JSON {"vportName": "ip;card;port", ...}')

    p.add_argument("--required-ports", type=int, default=2,
                   help="skip any config whose vport count is not exactly this (default 2)")
    p.add_argument("--ignore-link-up", action="store_true", help="don't wait for link up")
    p.add_argument("--link-up-timeout", type=int, default=300)
    p.add_argument("--protocol-timeout", type=int, default=120)
    p.add_argument("--traffic-duration", type=int, default=30, help="seconds to run traffic")
    p.add_argument("--levels", nargs="+", default=["ERROR", "WARNING"],
                   type=str.upper, help="error-window levels to print (ERROR WARNING INFO)")
    p.add_argument("--dry-run", action="store_true", help="only list the configs found")
    return p.parse_args()


def main():
    args = parse_args()
    args.root = os.path.abspath(args.root)
    args.output_dir = os.path.abspath(args.output_dir)

    configs = find_configs(args.root, args.pattern)
    log(f"Found {len(configs)} config(s) matching '{args.pattern}' under {args.root}")
    for c in configs:
        log(f"  {c}")
    if not configs or args.dry_run:
        return 0 if configs else 1

    if args.ports and len(args.ports) < args.required_ports:
        log(f"Only {len(args.ports)} port(s) given but configs need {args.required_ports}", "ERROR")
        return 1

    if os.path.commonpath([args.root, args.output_dir]) == args.root:
        log("Output dir is inside the search root: a later run will pick up the saved copies too", "WARN")

    session = SessionAssistant(
        IpAddress=args.api_server, RestPort=args.rest_port,
        UserName=args.user, Password=args.password,
        SessionId=args.session_id, ClearConfig=False,
        LogLevel=SessionAssistant.LOGLEVEL_INFO,
    )
    log(f"Using IxNetwork session {session.Session.Id} on {args.api_server}")

    results = []
    try:
        for cfg in configs:
            try:
                results.append(run_config(session, cfg, args))
            except Exception as exc:
                log(f"FAILED {cfg}: {exc}", "ERROR")
                traceback.print_exc()
                results.append({"config": cfg, "failed": str(exc)})
    finally:
        if args.session_id is None and not args.keep_session:
            log("Removing the session this script created")
            try:
                session.Session.remove()
            except Exception as exc:
                log(f"Could not remove session: {exc}", "WARN")

    # --- summary -------------------------------------------------------------
    log("=" * 78)
    log("SUMMARY")
    bad = 0
    for r in results:
        if r.get("skipped"):
            log(f"SKIP  {r['config']}  ({r['skipped']})", "WARN")
            continue
        if "failed" in r:
            bad += 1
            log(f"FAIL  {r['config']}  ({r['failed']})", "ERROR")
            continue
        ok = r["applied"] is not False and r["started"] is not False
        bad += 0 if ok else 1
        log(f"{'PASS' if ok else 'FAIL'}  {r['config']}  protocols_up={r['protocols']} "
            f"applied={r['applied']} started={r['started']} "
            f"error_window_entries={r['errors']}  saved={r['saved']}",
            "INFO" if ok else "ERROR")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
