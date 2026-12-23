#!/usr/bin/env python3
"""
ptp_histo_tool.py - Live histograms of ptp4l servo statistics.

Runs:   ptp4l -i eth0 -s -m --domainNumber=19
and parses lines such as:
    ptp4l[1234.567]: master offset   -12 s2 freq  +1234 path delay   567

It shows three live histograms (master offset, frequency, path delay) with
the mean and +/-3 sigma below each plot. Samples from the first few seconds
(start-up / servo not locked) are thrown away.

Usage (on the Raspberry Pi 500):
    sudo python3 ptp_histo_tool.py
    sudo python3 ptp_histo_tool.py --iface eth0 --domain 19 --warmup 15

Close the plot window or press Ctrl+C to stop. A final PNG and a CSV of the
samples are saved in the current directory.

Needs:  sudo apt install linuxptp python3-matplotlib python3-numpy python3-tk
"""

import argparse
import csv
import os
import pwd
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime

# Example: "ptp4l[5374.018]: master offset         -9 s2 freq  +14457 path delay       795"
LINE_RE = re.compile(
    r"master offset\s+(?P<offset>[+-]?\d+)\s+"
    r"s(?P<state>\d)\s+"
    r"freq\s+(?P<freq>[+-]?\d+)"
    r"(?:\s+path delay\s+(?P<delay>[+-]?\d+))?"
)

PARAMS = [
    # key,     title,                  units
    ("offset", "Offset from Master",   "ns"),
    ("freq",   "Frequency Adjustment", "ppb"),
    ("delay",  "Path Delay",           "ns"),
]


# --------------------------------------------------------------------------
# Display set-up: when run with sudo, root normally can't see the desktop.
# Borrow the logged-in user's display settings so the plot window appears.
# --------------------------------------------------------------------------
def setup_display_for_sudo():
    user = os.environ.get("SUDO_USER")
    if not user:
        return
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return
    runtime = f"/run/user/{pw.pw_uid}"
    if "XDG_RUNTIME_DIR" not in os.environ and os.path.isdir(runtime):
        os.environ["XDG_RUNTIME_DIR"] = runtime
    if "WAYLAND_DISPLAY" not in os.environ and os.path.exists(f"{runtime}/wayland-0"):
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
    if "DISPLAY" not in os.environ:
        os.environ["DISPLAY"] = ":0"
    xauth = os.path.join(pw.pw_dir, ".Xauthority")
    if "XAUTHORITY" not in os.environ and os.path.exists(xauth):
        os.environ["XAUTHORITY"] = xauth


def pick_backend(force_headless):
    """Use an interactive backend if a display works, else fall back to Agg."""
    import matplotlib
    if force_headless:
        matplotlib.use("Agg")
        return False
    for backend in ("TkAgg", "QtAgg", "GTK3Agg"):
        try:
            matplotlib.use(backend, force=True)
            import matplotlib.pyplot as plt
            fig = plt.figure()   # will raise if the display can't be opened
            plt.close(fig)
            return True
        except Exception:
            continue
    print("WARNING: no usable display found - running headless, "
          "PNG will be updated periodically instead.", file=sys.stderr)
    matplotlib.use("Agg", force=True)
    return False


# --------------------------------------------------------------------------
# ptp4l reader thread
# --------------------------------------------------------------------------
def build_command(args):
    cmd = ["ptp4l", "-i", args.iface, "-s", "-m", f"--domainNumber={args.domain}"]
    cmd += args.extra
    # Force line buffering so lines arrive as they are printed
    if shutil.which("stdbuf"):
        cmd = ["stdbuf", "-oL", "-eL"] + cmd
    return cmd


def reader(proc, out_q, echo):
    for raw in proc.stdout:
        line = raw.rstrip()
        if echo:
            print(line, flush=True)
        out_q.put((time.monotonic(), line))
    out_q.put(None)  # end-of-stream marker


# --------------------------------------------------------------------------
# Statistics / plotting
# --------------------------------------------------------------------------
def stats(values):
    import numpy as np
    a = np.asarray(values, dtype=float)
    mean = a.mean()
    sigma = a.std(ddof=1) if a.size > 1 else 0.0
    return mean, sigma, a.min(), a.max()


def draw(fig, axes, text_boxes, data, args, status):
    import numpy as np
    for ax, tbox, (key, title, units) in zip(axes, text_boxes, PARAMS):
        ax.cla()
        vals = data[key]
        ax.set_title(title)
        ax.set_xlabel(units)
        ax.set_ylabel("Count")
        ax.grid(True, alpha=0.3)
        if not vals:
            ax.text(0.5, 0.5, "waiting for data...", ha="center", va="center",
                    transform=ax.transAxes, color="gray")
            tbox.set_text("")
            continue

        mean, sigma, vmin, vmax = stats(vals)
        a = np.asarray(vals, dtype=float)
        # ptp4l values are integers: use integer-aligned bins so no bin is empty
        # just because it falls between two whole numbers.
        step = max(1, int(np.ceil((vmax - vmin + 1) / args.bins)))
        edges = np.arange(vmin - 0.5, vmax + step + 0.5, step)
        ax.hist(a, bins=edges, color="#4C78A8", edgecolor="white", linewidth=0.5)

        ax.axvline(mean, color="#E45756", linewidth=1.5, label="mean")
        if sigma > 0:
            ax.axvline(mean - 3 * sigma, color="#F58518", linestyle="--",
                       linewidth=1.2, label="±3σ")
            ax.axvline(mean + 3 * sigma, color="#F58518", linestyle="--",
                       linewidth=1.2)
        ax.legend(loc="upper right", fontsize=8)

        tbox.set_text(
            f"Average : {mean:12.2f} {units}\n"
            f"1 sigma : {sigma:12.2f} {units}\n"
            f"3 sigma : {3 * sigma:12.2f} {units}\n"
            f"Mean-3σ : {mean - 3 * sigma:12.2f} {units}\n"
            f"Mean+3σ : {mean + 3 * sigma:12.2f} {units}\n"
            f"Min/Max : {vmin:.0f} / {vmax:.0f}\n"
            f"Samples : {len(vals)}"
        )
    fig.suptitle(
        f"ptp4l  iface={args.iface}  domain={args.domain}   |   {status}",
        fontsize=11)


def main():
    ap = argparse.ArgumentParser(description="Live histograms of ptp4l offset, "
                                             "frequency and path delay.")
    ap.add_argument("-i", "--iface", default="eth0", help="network interface (eth0)")
    ap.add_argument("-d", "--domain", type=int, default=19, help="PTP domain number (19)")
    ap.add_argument("-w", "--warmup", type=float, default=10.0,
                    help="seconds of locked (s2) data to discard at start (10)")
    ap.add_argument("-b", "--bins", type=int, default=50, help="max histogram bins (50)")
    ap.add_argument("-u", "--update", type=float, default=1.0,
                    help="plot refresh interval in seconds (1.0)")
    ap.add_argument("-n", "--max-samples", type=int, default=0,
                    help="keep only the most recent N samples (0 = keep all)")
    ap.add_argument("--echo", action="store_true", help="also print ptp4l output")
    ap.add_argument("--headless", action="store_true",
                    help="no window, just write the PNG periodically")
    ap.add_argument("--prefix", default="ptp_histo",
                    help="file name prefix for saved PNG/CSV (ptp_histo)")
    ap.add_argument("extra", nargs=argparse.REMAINDER,
                    help="extra args passed to ptp4l after '--'")
    args = ap.parse_args()
    if args.extra and args.extra[0] == "--":
        args.extra = args.extra[1:]

    if os.geteuid() != 0:
        sys.exit("ptp4l needs root. Run:  sudo python3 ptp_histo_tool.py")
    if not shutil.which("ptp4l"):
        sys.exit("ptp4l not found. Install with:  sudo apt install linuxptp")

    setup_display_for_sudo()
    interactive = pick_backend(args.headless)
    import matplotlib.pyplot as plt

    cmd = build_command(args)
    print("Starting:", " ".join(cmd))
    print(f"Discarding the first {args.warmup:g} s of locked (s2) samples...")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    q = queue.Queue()
    threading.Thread(target=reader, args=(proc, q, args.echo), daemon=True).start()

    data = {k: [] for k, _, _ in PARAMS}
    rows = []                 # (time, offset, state, freq, delay) for CSV
    t_start = time.monotonic()
    t_lock = None             # time servo first reached s2
    discarded = 0
    last_line = ""
    ended = False

    stop = {"flag": False}

    def on_sigint(*_):
        stop["flag"] = True
    signal.signal(signal.SIGINT, on_sigint)
    signal.signal(signal.SIGTERM, on_sigint)

    fig, axes = plt.subplots(1, 3, figsize=(15, 7.5))
    fig.subplots_adjust(left=0.05, right=0.98, top=0.88, bottom=0.30, wspace=0.25)
    text_boxes = []
    for ax in axes:
        pos = ax.get_position()
        text_boxes.append(fig.text(pos.x0, 0.03, "", family="monospace",
                                   fontsize=10, va="bottom", ha="left"))
    if interactive:
        fig.canvas.mpl_connect("close_event", lambda e: stop.__setitem__("flag", True))
        plt.show(block=False)

    png_name = f"{args.prefix}.png"
    try:
        while not stop["flag"]:
            deadline = time.monotonic() + args.update
            # Drain everything that arrived since the last refresh
            while time.monotonic() < deadline:
                try:
                    item = q.get(timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if item is None:
                    ended = True
                    break
                t, line = item
                m = LINE_RE.search(line)
                if not m:
                    if line:
                        last_line = line
                    continue
                state = int(m["state"])
                if state != 2:              # s0 unlocked / s1 stepping clock
                    t_lock = None
                    discarded += 1
                    continue
                if t_lock is None:
                    t_lock = t
                if t - t_lock < args.warmup:
                    discarded += 1
                    continue
                off, frq = int(m["offset"]), int(m["freq"])
                dly = int(m["delay"]) if m["delay"] is not None else None
                data["offset"].append(off)
                data["freq"].append(frq)
                if dly is not None:
                    data["delay"].append(dly)
                rows.append((round(t - t_start, 3), off, state, frq, dly))
                if args.max_samples:
                    for k in data:
                        del data[k][:-args.max_samples]

            elapsed = time.monotonic() - t_start
            if ended:
                status = f"ptp4l exited: {last_line}"
            elif not data["offset"]:
                if t_lock is None:
                    status = f"waiting for servo lock (s2)...  {elapsed:.0f}s"
                else:
                    status = f"warming up, {max(0, args.warmup - (time.monotonic() - t_lock)):.0f}s left"
            else:
                status = f"running {elapsed:.0f}s, {discarded} start-up samples discarded"

            draw(fig, axes, text_boxes, data, args, status)
            if interactive:
                fig.canvas.draw_idle()
                plt.pause(0.01)
            else:
                fig.savefig(png_name, dpi=100)

            if ended:
                print("ptp4l stopped:", last_line, file=sys.stderr)
                if interactive:
                    print("Close the window to exit.")
                    while plt.fignum_exists(fig.number) and not stop["flag"]:
                        plt.pause(0.5)
                break
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if rows:
            csv_name = f"{args.prefix}_{stamp}.csv"
            with open(csv_name, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["time_s", "offset_ns", "state", "freq_ppb", "path_delay_ns"])
                w.writerows(rows)
            final_png = f"{args.prefix}_{stamp}.png"
            draw(fig, axes, text_boxes, data, args, f"final, {len(rows)} samples")
            fig.savefig(final_png, dpi=120)
            print(f"\nSaved {final_png} and {csv_name}")

            # Make files owned by the real user, not root
            user = os.environ.get("SUDO_USER")
            if user:
                try:
                    pw = pwd.getpwnam(user)
                    for fn in (csv_name, final_png, png_name):
                        if os.path.exists(fn):
                            os.chown(fn, pw.pw_uid, pw.pw_gid)
                except (KeyError, OSError):
                    pass

            print("\nSummary (mean / 3 sigma):")
            for key, title, units in PARAMS:
                if data[key]:
                    mean, sigma, _, _ = stats(data[key])
                    print(f"  {title:22s} {mean:12.2f} {units:3s}   3σ = {3 * sigma:10.2f} {units}")
        else:
            print("\nNo locked samples collected.")


if __name__ == "__main__":
    main()
