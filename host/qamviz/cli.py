from __future__ import annotations
import argparse, json, subprocess
from pathlib import Path
from .instruments.scope_rigol import doctor as scope_doctor, capture_channel, riglol, preflight_capture
from .analysis import load_iq, sync_and_sample, compute_evm, ideal_for, symbol_error_count
from .plots import plot_constellation, plot_iq_time
from .session import write_manifest, now_utc, sha256_text
from .config import get_preset, to_dict

DEFAULT_RESOURCE = "usb:0x1AB1:0x04CE"


def _git_head():
    try:
        p = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        return p.stdout.strip() if p.returncode == 0 else None
    except Exception:
        return None


def cmd_doctor(args):
    info = scope_doctor(args.resource)
    info["git_head"] = _git_head()
    print(json.dumps(info, indent=2))
    return 0 if info.get("usb_list_rc", 1) == 0 else 1


def _pre_capture(resource: str):
    results = []
    for command in [":TIM:MODE MAIN", ":RUN"]:
        p = riglol("scpi", "--usb", "--timeout", "10", resource, command, timeout=15)
        results.append({
            "command": command,
            "ok": p.returncode == 0,
            "rc": p.returncode,
            "stdout": p.stdout.strip(),
            "stderr": p.stderr.strip(),
        })
    return results


def _maybe_esp32_configure(port: str | None, preset):
    """Apply the preset to the ESP32 generator, then report its status."""
    if not port:
        return None
    try:
        from .esp32_link import Esp32Link
        with Esp32Link(port=port) as link:
            configure = link.command({
                "cmd": "configure",
                "modulation": preset.modulation,
                "symbol_rate": preset.symbol_rate,
                "sps": preset.sps,
                "gain": preset.gain,
                "shape": preset.shape,
                "seed": preset.seed,
            })
            # configure only stores a pending config; restart applies it.
            restart = link.command({"cmd": "restart"})
            st = link.status()
            # A reply is required and every reply must be ok: status alone can
            # look healthy even when configure/restart were rejected.
            configure_ok = bool(configure) and all(bool(m.get("ok")) for m in configure)
            restart_ok = bool(restart) and all(bool(m.get("ok")) for m in restart)
            return {"port": port, "ok": configure_ok and restart_ok and st.ok,
                    "configure": configure, "restart": restart, "status": st.raw}
    except Exception as e:
        return {"port": port, "ok": False, "error": str(e)}


def cmd_capture(args):
    preset = get_preset(args.preset)
    preset.resource = args.resource
    if args.points is not None:
        if args.points <= 0:
            raise SystemExit(f"error: --points must be > 0, got {args.points}")
        preset.points = args.points
    if args.sps is not None:
        if args.sps < 1:
            raise SystemExit(f"error: --sps must be >= 1, got {args.sps}")
        preset.sps = args.sps
    if args.seed is not None:
        preset.seed = args.seed
    if args.mode:
        preset.mode = args.mode
    if args.shape:
        preset.shape = args.shape

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pre = preflight_capture(args.resource)
    if not pre.get("ok") and not args.force:
        manifest = {
            "schema": "qamviz.session/0.2",
            "created_utc": now_utc(),
            "git_head": _git_head(),
            "resource": args.resource,
            "config": to_dict(preset),
            "config_hash": sha256_text(json.dumps(to_dict(preset), sort_keys=True)),
            "preflight": pre,
            "status": "preflight_failed",
        }
        write_manifest(out, manifest)
        print(json.dumps(manifest, indent=2))
        return 2
    # Apply the preset to the generator before taking data, otherwise the
    # capture reflects the old generator config. configure only stores a
    # pending config, so _maybe_esp32_configure also restarts it.
    esp32 = _maybe_esp32_configure(args.esp32_port, preset)
    if args.esp32_port and esp32 and not esp32.get("ok"):
        manifest = {
            "schema": "qamviz.session/0.2",
            "created_utc": now_utc(),
            "git_head": _git_head(),
            "resource": args.resource,
            "config": to_dict(preset),
            "config_hash": sha256_text(json.dumps(to_dict(preset), sort_keys=True)),
            "preflight": pre,
            "esp32": esp32,
            "status": "esp32_failed",
        }
        write_manifest(out, manifest)
        print(json.dumps(manifest, indent=2))
        return 1
    pre_capture = _pre_capture(args.resource)
    ch1 = out / "ch1.npy"
    ch2 = out / "ch2.npy"
    c1 = capture_channel(args.resource, "CHAN1", ch1, points=preset.points, mode=preset.mode)
    c2 = capture_channel(args.resource, "CHAN2", ch2, points=preset.points, mode=preset.mode)
    manifest = {
        "schema": "qamviz.session/0.2",
        "created_utc": now_utc(),
        "git_head": _git_head(),
        "resource": args.resource,
        "config": to_dict(preset),
        "config_hash": sha256_text(json.dumps(to_dict(preset), sort_keys=True)),
        "preflight": pre,
        "esp32": esp32,
        "pre_capture": pre_capture,
        "captures": [c1, c2],
    }
    raw_mode = str(preset.mode).lower() == "raw"
    stop_failed = raw_mode and (c1.get("stop_ok") is False or c2.get("stop_ok") is False)
    run_failed = raw_mode and (c1.get("run_ok") is False or c2.get("run_ok") is False)
    if c1["rc"] != 0 or c2["rc"] != 0 or stop_failed or run_failed:
        manifest["status"] = "capture_failed"
        write_manifest(out, manifest)
        print(json.dumps(manifest, indent=2))
        return 1

    t, z = load_iq(str(ch1), str(ch2))
    plot_iq_time(t, z, out / "iq-time.png")
    syms, sync_info = sync_and_sample(z, sps=preset.sps, modulation=preset.modulation, seed=preset.seed,
                                     shape=preset.shape, beta=preset.rrc_beta)
    metrics, sym_aligned, _ref = compute_evm(syms, ideal=ideal_for(preset.modulation), modulation=preset.modulation)
    if sync_info.get("sync") in ("training_corr", "sequence_corr"):
        ser = symbol_error_count(sym_aligned, modulation=preset.modulation, seed=preset.seed,
                                 frame_pos0_at=sync_info.get("frame_pos0_at", 0), sps=preset.sps)
        ser["ser_valid"] = True
        metrics.update({k: v for k, v in ser.items()})
    else:
        metrics.update({"symbol_errors": None, "symbol_total": int(len(sym_aligned)), "symbol_error_rate": None,
                        "frame_pos0_at": sync_info.get("frame_pos0_at"), "ser_valid": False, "ser_reason": "blind_sync"})
    evm_pct = metrics.get("evm_percent")
    evm_txt = f"{evm_pct:.2f}%" if evm_pct is not None else "n/a"
    plot_constellation(sym_aligned, out / "constellation.png",
                       title=f"{preset.modulation} EVM={evm_txt} n={metrics['n']}",
                       modulation=preset.modulation)
    manifest["sync"] = sync_info
    manifest["metrics"] = metrics
    manifest["artifacts"] = {"ch1": "ch1.npy", "ch2": "ch2.npy", "iq_time": "iq-time.png", "constellation": "constellation.png"}
    manifest["status"] = "ok" if evm_pct is not None else "ok_no_symbols"
    p = write_manifest(out, manifest)
    print(json.dumps({"ok": True, "out": str(out), "manifest": str(p), "metrics": metrics, "sync": sync_info}, indent=2))
    return 0


def cmd_live(args):
    try:
        from .dashboard.server import run as run_dashboard
    except ModuleNotFoundError as e:
        raise SystemExit(
            "error: the live dashboard needs optional dependencies; "
            "install with: python3 -m pip install fastapi 'uvicorn[standard]'"
        ) from e
    print(json.dumps({"ok": True, "dashboard": True, "host": args.host, "port": args.port, "preset": args.preset, "demo": bool(args.demo), "note": "M6 scaffold: serves dashboard UI; live instrument streaming not yet wired"}))
    run_dashboard(host=args.host, port=args.port, demo=bool(args.demo))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="qamviz")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="Check riglol and instrument identity")
    d.add_argument("--resource", default=DEFAULT_RESOURCE)
    d.set_defaults(func=cmd_doctor)

    c = sub.add_parser("capture", help="Capture CH1/CH2 and generate constellation/EVM artifacts")
    c.add_argument("--resource", default=DEFAULT_RESOURCE)
    c.add_argument("--out", required=True)
    c.add_argument("--points", type=int, default=None, help="Override preset capture points (default: preset)")
    c.add_argument("--sps", type=int, default=None, help="Override preset samples per symbol (default: preset)")
    c.add_argument("--preset", default="lab16qam")
    c.add_argument("--esp32-port", default=None)
    c.add_argument("--seed", type=int, default=None)
    c.add_argument("--mode", default=None, choices=["norm", "raw"], help="Rigol capture mode; overrides preset (default: preset)")
    c.add_argument("--shape", default=None, choices=["rect", "rrc"], help="Pulse shape assumption for matched filtering; overrides preset (default: preset)")
    c.add_argument("--force", action="store_true", help="Attempt capture even if preflight fails")
    c.set_defaults(func=cmd_capture)

    l = sub.add_parser("live", help="Run live dashboard scaffold (M6 partial)")
    l.add_argument("--preset", default="lab16qam")
    l.add_argument("--host", default="127.0.0.1")
    l.add_argument("--port", type=int, default=8765)
    l.add_argument("--dashboard", action="store_true", help="Accepted for CLI compatibility; dashboard is served by default")
    l.add_argument("--demo", action="store_true", help="Publish synthetic frames (no instruments required)")
    l.set_defaults(func=cmd_live)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())