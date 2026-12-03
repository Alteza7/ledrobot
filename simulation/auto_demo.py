#!/usr/bin/env python3
"""
auto_demo.py - Orkestrator demo otomatis untuk eksperimen penjadwalan Linux
(ledcontrol.sh + iteration.sh + sched_experiment.py).

Fitur utama:
  1. Preflight & setup otomatis (cek root, port STM32, schedstat, RT throttling,
     hentikan ledcontrol.service & iteration@*.service sementara, backup CSV lama).
  2. Eksekusi skenario beruntun otomatis (preset 'demo' atau 'full', atau custom).
  3. Pencatatan 4 file CSV lengkap ke folder result/ (default: simulation/result/,
     bisa diubah lewat --out-dir, tetap kompatibel dengan skema results_raw.csv
     dan results_summary.csv):
       - simulation/result/results_raw.csv
       - simulation/result/results_summary.csv
       - simulation/result/results_sched_timeseries.csv
       - simulation/result/results_iter_rounds.csv
  4. Pembersihan proses & restore penjadwalan otomatis (try/finally + Ctrl+C safe),
     mengembalikan ownership folder & file ke user non-root (SUDO_USER), serta
     menyalakan kembali ledcontrol.service setelah demo selesai.

Contoh penggunaan (dari folder utama ledrobot/):
  # Demo inti (4 skenario): other/0, other/2, fifo-50/2, rr-hi/2 -> simpan di simulation/result/
  sudo python3 simulation/auto_demo.py

  # Simpan ke folder lain (misal ledrobot/result atau /result)
  sudo python3 simulation/auto_demo.py --out-dir result

  # Demo full (semua kebijakan: other, nice-10, rr-50, fifo-50, rr-hi pada load 0, 2, 4)
  sudo python3 simulation/auto_demo.py --suite full --samples 15

  # Custom port atau jumlah sampel lebih cepat (misal 8 laporan blink ~20 detik/skenario)
  sudo python3 simulation/auto_demo.py --port /dev/ttyUSB0 --samples 8 --cpu 1
"""

import argparse
import csv
import datetime
import math
import os
import queue
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Definisi Kondisi Penjadwalan (selaras dengan results_summary.csv)
# ---------------------------------------------------------------------------
CONDITION_SPECS = {
    "other": {
        "led_policy": "other",
        "led_prio": 0,
        "led_nice": 0,
        "iter_policy": "other",
        "iter_prio": 0,
        "desc": "Default CFS (SCHED_OTHER) tanpa prioritas khusus",
    },
    "nice-10": {
        "led_policy": "other",
        "led_prio": 0,
        "led_nice": -10,
        "iter_policy": "other",
        "iter_prio": 0,
        "desc": "CFS dengan nice -10 untuk ledcontrol",
    },
    "rr-50": {
        "led_policy": "rr",
        "led_prio": 50,
        "led_nice": 0,
        "iter_policy": "other",
        "iter_prio": 0,
        "desc": "Real-time SCHED_RR prio 50 untuk ledcontrol vs iteration normal",
    },
    "fifo-50": {
        "led_policy": "fifo",
        "led_prio": 50,
        "led_nice": 0,
        "iter_policy": "other",
        "iter_prio": 0,
        "desc": "Real-time SCHED_FIFO prio 50 untuk ledcontrol vs iteration normal",
    },
    "rr-hi": {
        "led_policy": "rr",
        "led_prio": 60,
        "led_nice": 0,
        "iter_policy": "rr",
        "iter_prio": 50,
        "desc": "RT vs RT: ledcontrol SCHED_RR/60 lebih tinggi dari iteration SCHED_RR/50",
    },
    "rr-eq": {
        "led_policy": "rr",
        "led_prio": 50,
        "led_nice": 0,
        "iter_policy": "rr",
        "iter_prio": 50,
        "desc": "RT vs RT prioritas setara (SCHED_RR/50 vs 50) - rawan starvation",
    },
}

POLICY_NAME = {
    os.SCHED_OTHER: "other",
    os.SCHED_FIFO: "fifo",
    os.SCHED_RR: "rr",
    getattr(os, "SCHED_BATCH", 3): "batch",
    getattr(os, "SCHED_IDLE", 5): "idle",
    6: "deadline",
}
SHELLS = {"bash", "sh", "dash"}

# Regex parser untuk stdout ledcontrol.sh & iteration.sh
RE_BLINK = re.compile(
    r"\[BLINK\]\s+terlambat bangun:\s+rata2\s+([0-9]+(?:\.[0-9]+)?)\s+ms,\s+maks\s+([0-9]+(?:\.[0-9]+)?)\s+ms"
    r"\s*\|\s*kirim frame:\s+rata2\s+([0-9]+(?:\.[0-9]+)?)\s+ms,\s+maks\s+([0-9]+(?:\.[0-9]+)?)\s+ms"
)
RE_ITER = re.compile(
    r"\[(\d+)\]\s+round\s+(\d+):\s+counted\s+0\.\.\d+\s+in\s+(\d+)\s+ms\s*\|\s*dipreempt\s+(\d+)x\s*\|\s*CPU\s+(\d+)"
)

STOP_REQUESTED = False


def now_iso():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def now_hms():
    return datetime.datetime.now().strftime("%H:%M:%S")


def log(msg):
    print(f"[{now_hms()}] {msg}", flush=True)


def percentile(values, p):
    """Linear-interpolated percentile (selaras dengan numpy.percentile / pandas quantile)."""
    if not values:
        return float("nan")
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(s[int(k)])
    return float(s[f] * (c - k) + s[c] * (k - f))


# ---------------------------------------------------------------------------
# Utilitas /proc (selaras dengan sched_experiment.py)
# ---------------------------------------------------------------------------
def online_cpus():
    try:
        with open("/sys/devices/system/cpu/online") as f:
            text = f.read().strip()
        cpus = set()
        for part in text.split(","):
            a, _, b = part.partition("-")
            cpus.update(range(int(a), int(b or a) + 1))
        return cpus
    except (OSError, ValueError):
        return set(os.sched_getaffinity(0))


def read_sysctl(name):
    try:
        with open(f"/proc/sys/kernel/{name}") as f:
            return f.read().strip()
    except OSError:
        return "n/a"


def read_proc_table():
    table = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        pid = int(d)
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            comm = stat[stat.index("(") + 1 : stat.rindex(")")]
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except (OSError, IndexError, ValueError):
            continue
        table[pid] = (ppid, argv, comm)
    return table


def is_script(argv, script):
    if not argv or os.path.basename(argv[0]) not in SHELLS:
        return False
    rest = [a for a in argv[1:] if not a.startswith("-")]
    return bool(rest) and os.path.basename(rest[0]) == script


def descendants(table, roots):
    kids = {}
    for pid, (ppid, _, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out, stack = set(roots), list(roots)
    while stack:
        for c in kids.get(stack.pop(), []):
            if c not in out:
                out.add(c)
                stack.append(c)
    return out


def find_services(table):
    me = os.getpid()
    found = {}
    for name, script in (("ledcontrol", "ledcontrol.sh"), ("iteration", "iteration.sh")):
        roots = {pid for pid, (_, argv, _) in table.items() if pid != me and is_script(argv, script)}
        found[name] = (roots, descendants(table, roots))
    return found


def read_policy_str(pid):
    pol = os.sched_getscheduler(pid)
    prio = os.sched_getparam(pid).sched_priority
    return f"{POLICY_NAME.get(pol, pol)}/{prio}"


def read_psr(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[36])


def read_proc_stats(pid):
    with open(f"/proc/{pid}/schedstat") as f:
        run_ns, wait_ns, slices = (int(x) for x in f.read().split()[:3])
    vol = nvol = 0
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("voluntary_ctxt_switches:"):
                vol = int(line.split()[1])
            elif line.startswith("nonvoluntary_ctxt_switches:"):
                nvol = int(line.split()[1])
    return run_ns, wait_ns, slices, vol, nvol, read_psr(pid)


def apply_nice_to_tree(script_name, nice_val):
    if nice_val == 0:
        return
    table = read_proc_table()
    me = os.getpid()
    roots = {pid for pid, (_, argv, _) in table.items() if pid != me and is_script(argv, script_name)}
    for pid in descendants(table, roots):
        try:
            os.setpriority(os.PRIO_PROCESS, pid, nice_val)
        except OSError:
            continue


# ---------------------------------------------------------------------------
# Manajemen Service & Proses
# ---------------------------------------------------------------------------
def run_cmd(cmd, check=False):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=check)


def stop_conflicting_services():
    log("Menghentikan sementara ledcontrol.service dan iteration@*.service (jika aktif)...")
    run_cmd(["systemctl", "stop", "ledcontrol.service"])
    res = run_cmd(["systemctl", "list-units", "--type=service", "--state=running", "--no-legend", "iteration@*.service"])
    for line in res.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("iteration@"):
            log(f"  Menghentikan {parts[0]}...")
            run_cmd(["systemctl", "stop", parts[0]])


def start_ledcontrol_service():
    log("Menyalakan kembali ledcontrol.service...")
    res = run_cmd(["systemctl", "start", "ledcontrol.service"])
    time.sleep(0.5)
    active = run_cmd(["systemctl", "is-active", "ledcontrol.service"]).stdout.strip()
    if active == "active":
        log("ledcontrol.service status: ACTIVE (berjalan normal).")
    else:
        log(f"PERINGATAN: ledcontrol.service status = '{active}'. stderr: {res.stderr.strip()}")
        log("Cek dengan: systemctl status ledcontrol && journalctl -u ledcontrol -n 20")


def kill_proc_group(proc, label=""):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                os.killpg(pgid, signal.SIGKILL)
                proc.wait(timeout=2.0)
    except (ProcessLookupError, OSError):
        pass


def restore_ownership(paths):
    sudo_uid = os.environ.get("SUDO_UID")
    sudo_gid = os.environ.get("SUDO_GID")
    if not (sudo_uid and sudo_gid):
        return
    uid, gid = int(sudo_uid), int(sudo_gid)
    for p in paths:
        try:
            if p.exists():
                os.chown(p, uid, gid)
        except OSError:
            pass


def backup_existing_csvs(out_dir, filenames):
    existing = [out_dir / fn for fn in filenames if (out_dir / fn).exists() and (out_dir / fn).stat().st_size > 0]
    if not existing:
        return None
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bdir = out_dir / "backups" / f"backup_{ts}"
    bdir.mkdir(parents=True, exist_ok=True)
    for src in existing:
        shutil.copy2(src, bdir / src.name)
    restore_ownership([out_dir, out_dir / "backups", bdir] + [bdir / s.name for s in existing])
    log(f"Backup file CSV lama disimpan di: {bdir}")
    return bdir


# ---------------------------------------------------------------------------
# Thread Pembaca Output & Sampler Kernel
# ---------------------------------------------------------------------------
def reader_thread(stream, out_queue, tag):
    try:
        for line in iter(stream.readline, ""):
            if not line:
                break
            out_queue.put((tag, time.monotonic(), now_iso(), line.rstrip("\r\n")))
    except (ValueError, OSError):
        pass


class KernelSampler(threading.Thread):
    def __init__(self, condition, load, rep, t_start, interval, led_nice=0):
        super().__init__(daemon=True)
        self.condition = condition
        self.load = load
        self.rep = rep
        self.t_start = t_start
        self.interval = interval
        self.led_nice = led_nice
        self.stop_event = threading.Event()
        self.rows = []

    def _sample(self):
        table = read_proc_table()
        out = {}
        for name, (roots, pids) in find_services(table).items():
            for pid in pids:
                try:
                    out[pid] = (name, "main" if pid in roots else "child", read_policy_str(pid), read_proc_stats(pid))
                except OSError:
                    continue
        return out

    def run(self):
        prev = self._sample()
        t_prev = time.monotonic()
        while not self.stop_event.wait(self.interval):
            if self.led_nice != 0:
                apply_nice_to_tree("ledcontrol.sh", self.led_nice)
            cur = self._sample()
            now = time.monotonic()
            dt = max(now - t_prev, 1e-6)
            ts = now_iso()
            elapsed = round(now - self.t_start, 3)

            for pid, (name, role, pol, stats) in cur.items():
                if pid not in prev:
                    continue
                run_ns, wait_ns, sl, vol, nvol, psr = stats
                prun, pwait, psl, pvol, pnvol, _ = prev[pid][3]
                d_run = max(0, run_ns - prun)
                d_wait = max(0, wait_ns - pwait)
                d_sl = max(0, sl - psl)
                d_vol = max(0, vol - pvol)
                d_nvol = max(0, nvol - pnvol)

                run_pct = d_run / dt / 1e7
                wait_ms = d_wait / 1e6
                wait_per_slice = (d_wait / d_sl / 1e6) if d_sl > 0 else 0.0

                self.rows.append({
                    "condition": self.condition,
                    "load": self.load,
                    "rep": self.rep,
                    "timestamp": ts,
                    "elapsed_s": elapsed,
                    "service": name,
                    "pid": pid,
                    "role": role,
                    "policy_prio": pol,
                    "on_cpu": psr,
                    "run_pct": round(run_pct, 2),
                    "wait_ms": round(wait_ms, 3),
                    "wait_per_slice_ms": round(wait_per_slice, 4),
                    "preempted_delta": d_nvol,
                    "sleeps_delta": d_vol,
                })
            prev, t_prev = cur, now


# ---------------------------------------------------------------------------
# Eksekusi 1 Skenario
# ---------------------------------------------------------------------------
def run_single_scenario(
    repo_root,
    sched_script,
    condition,
    load,
    rep,
    args,
):
    spec = CONDITION_SPECS[condition]
    led_script = repo_root / "ledcontrol.sh"
    iter_script = repo_root / "iteration.sh"

    log("=" * 72)
    log(
        f"SKENARIO: condition={condition} | load={load} | rep={rep}/{args.reps} | "
        f"cpu={args.cpu} | target={args.samples} sampel blink"
    )
    log(f"  Detail: {spec['desc']}")

    procs = []
    watch_proc = None
    led_proc = None
    iter_procs = []
    ev_queue = queue.Queue()
    sampler = None

    blink_rows = []
    iter_rows = []
    aborted = False

    try:
        # 1. Jalankan beban iteration.sh (0 = loop tanpa henti)
        for i in range(load):
            p = subprocess.Popen(
                ["bash", str(iter_script), "0", str(args.iter_limit)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            iter_procs.append(p)
            procs.append((f"iteration#{i+1}", p))
            threading.Thread(target=reader_thread, args=(p.stdout, ev_queue, "iter"), daemon=True).start()

        # 2. Jalankan ledcontrol.sh dalam mode blink
        led_proc = subprocess.Popen(
            ["bash", str(led_script), args.port, str(args.baud), "blink", str(args.period_ms)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        procs.append(("ledcontrol", led_proc))
        threading.Thread(target=reader_thread, args=(led_proc.stdout, ev_queue, "led"), daemon=True).start()

        # Beri waktu singkat agar shell ledcontrol & iteration terbentuk
        time.sleep(0.8)
        if led_proc.poll() is not None:
            raise RuntimeError(f"ledcontrol.sh berhenti prematur (exit code {led_proc.returncode}). Cek port {args.port}.")

        # 3. Jalankan sched_experiment.py watch untuk menerapkan kebijakan & CPU pinning
        watch_cmd = [
            sys.executable,
            str(sched_script),
            "watch",
            "--cpu",
            str(args.cpu),
            "--led-policy",
            spec["led_policy"],
            "--iter-policy",
            spec["iter_policy"],
            "--interval",
            "0.5",
        ]
        if spec["led_policy"] in ("fifo", "rr"):
            watch_cmd += ["--led-prio", str(spec["led_prio"])]
        if spec["iter_policy"] in ("fifo", "rr"):
            watch_cmd += ["--iter-prio", str(spec["iter_prio"])]
        if args.force:
            watch_cmd.append("--force")

        watch_proc = subprocess.Popen(
            watch_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        procs.append(("sched_watch", watch_proc))
        threading.Thread(target=reader_thread, args=(watch_proc.stdout, ev_queue, "watch"), daemon=True).start()

        if spec["led_nice"] != 0:
            time.sleep(0.3)
            apply_nice_to_tree("ledcontrol.sh", spec["led_nice"])

        # 4. Warm-up singkat agar kebijakan & pinning stabil sebelum perekaman
        warmup_end = time.monotonic() + args.warmup_s
        while time.monotonic() < warmup_end and not STOP_REQUESTED:
            try:
                tag, _, _, line = ev_queue.get(timeout=0.2)
                if tag == "watch" and ("REFUSED" in line or "error" in line.lower()):
                    log(f"  [watch] {line}")
            except queue.Empty:
                pass

        # 5. Mulai perekaman metrik kernel + aplikasi
        t_start = time.monotonic()
        sampler = KernelSampler(
            condition=condition,
            load=load,
            rep=rep,
            t_start=t_start,
            interval=args.sample_interval,
            led_nice=spec["led_nice"],
        )
        sampler.start()

        # Timeout otomatis: estimasi waktu normal * 3 + buffer 20 detik
        expected_s = args.samples * (25 * args.period_ms / 1000.0)
        timeout_s = max(args.timeout_s, expected_s * 3.0 + 20.0)
        deadline_t = t_start + timeout_s

        seq = 0
        while seq < args.samples and not STOP_REQUESTED:
            if time.monotonic() > deadline_t:
                log(f"  TIMEOUT ({timeout_s:.0f}s) tercapai dengan {seq}/{args.samples} sampel blink (indikasi starvation).")
                aborted = True
                break
            if led_proc.poll() is not None:
                log(f"  ledcontrol.sh keluar tak terduga (code={led_proc.returncode}).")
                aborted = True
                break

            try:
                tag, ev_t, ev_ts, line = ev_queue.get(timeout=0.25)
            except queue.Empty:
                continue

            elapsed = round(max(0.0, ev_t - t_start), 3)

            if tag == "led":
                m = RE_BLINK.search(line)
                if m:
                    seq += 1
                    late_avg = float(m.group(1))
                    late_max = float(m.group(2))
                    send_avg = float(m.group(3))
                    send_max = float(m.group(4))
                    blink_rows.append({
                        "condition": condition,
                        "load": load,
                        "rep": rep,
                        "seq": seq,
                        "latency_ms": late_avg,
                        "late_max_ms": late_max,
                        "send_avg_ms": send_avg,
                        "send_max_ms": send_max,
                        "timestamp": ev_ts,
                        "elapsed_s": elapsed,
                        "pinned_cpu": args.cpu,
                    })
                    log(
                        f"  [{seq:02d}/{args.samples}] late avg={late_avg:5.1f} ms | "
                        f"late max={late_max:5.1f} ms | send avg={send_avg:4.1f} ms"
                    )
            elif tag == "iter":
                m = RE_ITER.search(line)
                if m:
                    iter_rows.append({
                        "condition": condition,
                        "load": load,
                        "rep": rep,
                        "timestamp": ev_ts,
                        "elapsed_s": elapsed,
                        "pid": int(m.group(1)),
                        "round": int(m.group(2)),
                        "duration_ms": int(m.group(3)),
                        "preempted": int(m.group(4)),
                        "cpu": int(m.group(5)),
                    })
            elif tag == "watch":
                if "REFUSED" in line or "warning" in line.lower():
                    log(f"  [watch] {line}")

    finally:
        if sampler is not None:
            sampler.stop_event.set()
            sampler.join(timeout=2.0)

        # Hentikan watch lebih dulu, lalu ledcontrol & iteration
        kill_proc_group(watch_proc, "watch")
        kill_proc_group(led_proc, "ledcontrol")
        for idx, p in enumerate(iter_procs):
            kill_proc_group(p, f"iteration#{idx+1}")

        # Cooldown singkat antar skenario
        if not STOP_REQUESTED and args.cooldown_s > 0:
            time.sleep(args.cooldown_s)

    sched_rows = sampler.rows if sampler is not None else []
    return blink_rows, sched_rows, iter_rows, aborted


# ---------------------------------------------------------------------------
# Agregasi Ringkasan Statistik (Kompatibel + Diperluas)
# ---------------------------------------------------------------------------
def build_summary_rows(all_raw, all_sched, all_iter, run_meta, args):
    summary = []
    # Pertahankan urutan eksekusi (condition, load)
    seen_keys = []
    for k in run_meta.keys():
        if k not in seen_keys:
            seen_keys.append(k)

    for cond, load in seen_keys:
        meta = run_meta[(cond, load)]
        runs = meta["runs"]
        aborted_runs = meta["aborted_runs"]

        sub_raw = [r for r in all_raw if r["condition"] == cond and r["load"] == load]
        sub_sched = [r for r in all_sched if r["condition"] == cond and r["load"] == load]
        sub_iter = [r for r in all_iter if r["condition"] == cond and r["load"] == load]

        lats = [r["latency_ms"] for r in sub_raw]
        late_maxes = [r["late_max_ms"] for r in sub_raw]
        send_avgs = [r["send_avg_ms"] for r in sub_raw]
        send_maxes = [r["send_max_ms"] for r in sub_raw]

        n = len(lats)
        mean_ms = statistics.mean(lats) if n else float("nan")
        median_ms = statistics.median(lats) if n else float("nan")
        p95_ms = percentile(lats, 95) if n else float("nan")
        p99_ms = percentile(lats, 99) if n else float("nan")
        max_ms = max(lats) if n else float("nan")
        stdev_ms = statistics.stdev(lats) if n >= 2 else float("nan")

        over_dl = (sum(1 for x in lats if x > args.deadline_ms) / n * 100.0) if n else float("nan")
        over_5 = (sum(1 for x in lats if x > 5.0) / n * 100.0) if n else float("nan")
        over_10 = (sum(1 for x in lats if x > 10.0) / n * 100.0) if n else float("nan")
        over_50 = (sum(1 for x in lats if x > 50.0) / n * 100.0) if n else float("nan")

        # Metrik kernel ledcontrol (agregat seluruh thread/proses ledcontrol per run)
        led_sched = [r for r in sub_sched if r["service"] == "ledcontrol"]
        iter_sched = [r for r in sub_sched if r["service"] == "iteration"]

        denom = max(1, runs)
        invol_ctxt_per_run = sum(r["preempted_delta"] for r in led_sched) / denom
        rq_wait_ms_per_run = sum(r["wait_ms"] for r in led_sched) / denom
        led_sleeps_per_run = sum(r["sleeps_delta"] for r in led_sched) / denom

        led_main_sched = [r for r in led_sched if r["role"] == "main"]
        led_run_pct_mean = statistics.mean([r["run_pct"] for r in led_main_sched]) if led_main_sched else 0.0
        led_wps_list = [r["wait_per_slice_ms"] for r in led_main_sched if r["wait_per_slice_ms"] > 0]
        led_wait_per_slice_ms = statistics.mean(led_wps_list) if led_wps_list else 0.0

        iter_run_pct_mean = statistics.mean([r["run_pct"] for r in iter_sched]) if iter_sched else 0.0
        iter_wait_ms_per_run = sum(r["wait_ms"] for r in iter_sched) / denom
        iter_invol_ctxt_per_run = sum(r["preempted_delta"] for r in iter_sched) / denom

        iter_rounds_total = len(sub_iter)
        iter_round_ms_mean = statistics.mean([r["duration_ms"] for r in sub_iter]) if sub_iter else float("nan")
        iter_round_ms_max = max([r["duration_ms"] for r in sub_iter]) if sub_iter else float("nan")
        iter_preempt_per_round_mean = statistics.mean([r["preempted"] for r in sub_iter]) if sub_iter else float("nan")

        def fmt_num(v, digits=4):
            if isinstance(v, float) and math.isnan(v):
                return ""
            return round(v, digits)

        summary.append({
            # --- 14 kolom identik dengan results_summary.csv asli ---
            "condition": cond,
            "load": load,
            "runs": runs,
            "aborted_runs": aborted_runs,
            "n": n,
            "mean_ms": fmt_num(mean_ms, 4),
            "median_ms": fmt_num(median_ms, 4),
            "p95_ms": fmt_num(p95_ms, 4),
            "p99_ms": fmt_num(p99_ms, 4),
            "max_ms": fmt_num(max_ms, 4),
            "stdev_ms": fmt_num(stdev_ms, 4),
            "over_deadline_pct": fmt_num(over_dl, 2),
            "invol_ctxt_per_run": fmt_num(invol_ctxt_per_run, 2),
            "rq_wait_ms_per_run": fmt_num(rq_wait_ms_per_run, 4),
            # --- Kolom tambahan untuk analisis mendalam ---
            "late_max_peak_ms": fmt_num(max(late_maxes) if late_maxes else float("nan"), 2),
            "send_avg_ms": fmt_num(statistics.mean(send_avgs) if send_avgs else float("nan"), 3),
            "send_max_ms": fmt_num(max(send_maxes) if send_maxes else float("nan"), 2),
            "led_run_pct_mean": fmt_num(led_run_pct_mean, 2),
            "led_wait_per_slice_ms": fmt_num(led_wait_per_slice_ms, 4),
            "led_sleeps_per_run": fmt_num(led_sleeps_per_run, 2),
            "iter_run_pct_mean": fmt_num(iter_run_pct_mean, 2),
            "iter_wait_ms_per_run": fmt_num(iter_wait_ms_per_run, 3),
            "iter_invol_ctxt_per_run": fmt_num(iter_invol_ctxt_per_run, 2),
            "iter_rounds_total": iter_rounds_total,
            "iter_round_ms_mean": fmt_num(iter_round_ms_mean, 2),
            "iter_round_ms_max": fmt_num(iter_round_ms_max, 2),
            "iter_preempt_per_round_mean": fmt_num(iter_preempt_per_round_mean, 2),
            "over_5ms_pct": fmt_num(over_5, 2),
            "over_10ms_pct": fmt_num(over_10, 2),
            "over_50ms_pct": fmt_num(over_50, 2),
            "deadline_ms": args.deadline_ms,
            "pinned_cpu": args.cpu,
            "period_ms": args.period_ms,
        })
    return summary


def write_csv(path, fieldnames, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)


def print_summary_table(summary_rows):
    print("\n" + "=" * 100)
    print("RINGKASAN HASIL EKSPERIMEN (results_summary.csv)")
    print("=" * 100)
    hdr = (
        f"{'cond':<9} {'load':>4} {'n':>3} {'mean_ms':>8} {'p95_ms':>8} {'max_ms':>8} "
        f"{'peak_ms':>8} {'led_rq_ms':>10} {'led_pre':>8} {'iter_pre':>9} {'iter_ms':>9}"
    )
    print(hdr)
    print("-" * 100)
    for r in summary_rows:
        print(
            f"{r['condition']:<9} {r['load']:>4} {r['n']:>3} "
            f"{str(r['mean_ms']):>8} {str(r['p95_ms']):>8} {str(r['max_ms']):>8} "
            f"{str(r['late_max_peak_ms']):>8} {str(r['rq_wait_ms_per_run']):>10} "
            f"{str(r['invol_ctxt_per_run']):>8} {str(r['iter_invol_ctxt_per_run']):>9} "
            f"{str(r['iter_round_ms_mean']):>9}"
        )
    print("=" * 100 + "\n")


# ---------------------------------------------------------------------------
# Preflight & Main
# ---------------------------------------------------------------------------
def build_plan(args):
    if args.conditions:
        conds = [c.strip() for c in args.conditions.split(",") if c.strip()]
        for c in conds:
            if c not in CONDITION_SPECS:
                sys.exit(f"Kondisi tidak dikenal: '{c}'. Pilihan: {', '.join(CONDITION_SPECS)}")
        loads = [int(x.strip()) for x in args.loads.split(",") if x.strip()]
        plan = []
        for c in conds:
            for ld in loads:
                if c in ("rr-hi", "rr-eq") and ld == 0:
                    continue
                plan.append((c, ld))
        return plan

    if args.suite == "demo":
        # 4 skenario inti: baseline + other/2 + fifo-50/2 + round robin high prio (rr-hi/2)
        return [
            ("other", 0),
            ("other", 2),
            ("fifo-50", 2),
            ("rr-hi", 2),
        ]

    # suite == "full": matriks lengkap setara results_summary.csv
    plan = []
    for c in ("other", "nice-10", "rr-50", "fifo-50"):
        for ld in (0, 2, 4):
            plan.append((c, ld))
    for ld in (2, 4):
        plan.append(("rr-hi", ld))
    if args.include_rr_eq:
        for ld in (2, 4):
            plan.append(("rr-eq", ld))
    return plan


def preflight(repo_root, sched_script, args):
    if os.geteuid() != 0:
        sys.exit("Harus dijalankan dengan sudo (mengubah scheduling policy & systemctl butuh root).")

    for p in (repo_root / "ledcontrol.sh", repo_root / "iteration.sh", sched_script):
        if not p.exists():
            sys.exit(f"File wajib tidak ditemukan: {p}")

    if not os.path.exists("/proc/self/schedstat"):
        sys.exit("Kernel tidak menyediakan /proc/self/schedstat (CONFIG_SCHED_INFO). Monitoring tidak bisa jalan.")

    if read_sysctl("sched_rt_runtime_us") == "-1" and not args.force:
        sys.exit("RT throttling mati (sched_rt_runtime_us = -1). Aktifkan kembali (950000) atau pakai --force.")

    cpus = online_cpus()
    if args.cpu not in cpus:
        sys.exit(f"CPU {args.cpu} tidak online. CPU tersedia: {sorted(cpus)}")

    if not os.path.exists(args.port):
        sys.exit(
            f"Port serial {args.port} tidak ditemukan.\n"
            f"Pastikan STM32 sudah dicolok, atau jalankan 'ls /dev/ttyUSB*' lalu gunakan --port /dev/ttyUSB0."
        )


def main():
    global STOP_REQUESTED

    ap = argparse.ArgumentParser(
        description="Orkestrator otomatis eksperimen penjadwalan ledcontrol.sh + iteration.sh",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--suite",
        choices=["demo", "full"],
        default="demo",
        help="demo = 4 skenario inti (other/0, other/2, fifo-50/2, rr-hi/2); full = matriks lengkap (default: demo)",
    )
    ap.add_argument(
        "--out-dir",
        help="Folder penyimpanan hasil CSV (default: <folder_skrip>/result, misal simulation/result)",
    )
    ap.add_argument("--conditions", help="Daftar kondisi custom dipisah koma, misal: other,fifo-50,rr-50")
    ap.add_argument("--loads", default="0,2", help="Daftar jumlah beban iteration untuk --conditions (default: 0,2)")
    ap.add_argument("--include-rr-eq", action="store_true", help="Sertakan rr-eq pada --suite full (rawan starvation)")
    ap.add_argument("--reps", type=int, default=1, help="Jumlah pengulangan tiap skenario (default: 1)")
    ap.add_argument("--samples", type=int, default=15, help="Jumlah laporan [BLINK] per run (default: 15, ~38 detik)")
    ap.add_argument("--period-ms", type=int, default=100, help="Periode blink LED dalam ms (default: 100)")
    ap.add_argument("--deadline-ms", type=float, default=10.0, help="Batas deadline untuk over_deadline_pct (default: 10.0 ms)")
    ap.add_argument("--cpu", type=int, default=1, help="Core CPU tempat pinning semua proses (default: 1)")
    ap.add_argument("--port", default="/dev/stm32", help="Port serial STM32 (default: /dev/stm32)")
    ap.add_argument("--baud", type=int, default=115200, help="Baud rate UART (default: 115200)")
    ap.add_argument("--iter-limit", type=int, default=1000000, help="Batas hitungan iteration.sh (default: 1000000)")
    ap.add_argument("--sample-interval", type=float, default=1.0, help="Interval sampling /proc dalam detik (default: 1.0)")
    ap.add_argument("--warmup-s", type=float, default=2.0, help="Waktu warm-up sebelum merekam (default: 2.0 detik)")
    ap.add_argument("--cooldown-s", type=float, default=2.0, help="Jeda pembersihan antar skenario (default: 2.0 detik)")
    ap.add_argument("--timeout-s", type=float, default=60.0, help="Timeout minimum per skenario (default: 60 detik)")
    ap.add_argument("--no-backup", action="store_true", help="Jangan backup CSV lama sebelum menimpa")
    ap.add_argument("--no-restart-service", action="store_true", help="Jangan nyalakan ulang ledcontrol.service di akhir")
    ap.add_argument("--force", action="store_true", help="Teruskan flag --force ke sched_experiment.py")
    args = ap.parse_args()

    script_path = Path(__file__).resolve()
    sim_dir = script_path.parent
    repo_root = sim_dir.parent if (sim_dir.parent / "ledcontrol.sh").exists() else sim_dir
    sched_script = sim_dir / "sched_experiment.py"
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (sim_dir / "result")

    preflight(repo_root, sched_script, args)
    plan = build_plan(args)

    def handle_sig(signum, _frame):
        global STOP_REQUESTED
        if not STOP_REQUESTED:
            STOP_REQUESTED = True
            log(f"Sinyal {signum} diterima. Menghentikan skenario dengan aman & menjalankan cleanup...")

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    out_files = [
        "results_raw.csv",
        "results_summary.csv",
        "results_sched_timeseries.csv",
        "results_iter_rounds.csv",
    ]

    all_raw = []
    all_sched = []
    all_iter = []
    run_meta = {}

    log(f"Folder output CSV: {out_dir}")
    log(f"Rencana pengujian ({len(plan)} skenario x {args.reps} rep): {plan}")
    est_per_run = args.samples * (25 * args.period_ms / 1000.0) + args.warmup_s + args.cooldown_s
    log(f"Estimasi total durasi: ~{(est_per_run * len(plan) * args.reps) / 60.0:.1f} menit.")

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        restore_ownership([out_dir])

        if not args.no_backup:
            backup_existing_csvs(out_dir, out_files)

        stop_conflicting_services()
        time.sleep(0.5)

        for cond, load in plan:
            if STOP_REQUESTED:
                break
            run_meta.setdefault((cond, load), {"runs": 0, "aborted_runs": 0})
            for rep in range(1, args.reps + 1):
                if STOP_REQUESTED:
                    break
                b_rows, s_rows, i_rows, aborted = run_single_scenario(
                    repo_root=repo_root,
                    sched_script=sched_script,
                    condition=cond,
                    load=load,
                    rep=rep,
                    args=args,
                )
                all_raw.extend(b_rows)
                all_sched.extend(s_rows)
                all_iter.extend(i_rows)
                run_meta[(cond, load)]["runs"] += 1
                if aborted:
                    run_meta[(cond, load)]["aborted_runs"] += 1

        # Simpan semua hasil CSV (meskipun dihentikan di tengah jalan, data yang terkumpul tetap tersimpan)
        if all_raw or all_sched:
            raw_fields = [
                "condition", "load", "rep", "seq", "latency_ms",
                "late_max_ms", "send_avg_ms", "send_max_ms", "timestamp", "elapsed_s", "pinned_cpu",
            ]
            sched_fields = [
                "condition", "load", "rep", "timestamp", "elapsed_s",
                "service", "pid", "role", "policy_prio", "on_cpu",
                "run_pct", "wait_ms", "wait_per_slice_ms", "preempted_delta", "sleeps_delta",
            ]
            iter_fields = [
                "condition", "load", "rep", "timestamp", "elapsed_s",
                "pid", "round", "duration_ms", "preempted", "cpu",
            ]
            summary_rows = build_summary_rows(all_raw, all_sched, all_iter, run_meta, args)
            summary_fields = list(summary_rows[0].keys()) if summary_rows else []

            out_dir.mkdir(parents=True, exist_ok=True)
            p_raw = out_dir / "results_raw.csv"
            p_sum = out_dir / "results_summary.csv"
            p_sch = out_dir / "results_sched_timeseries.csv"
            p_itr = out_dir / "results_iter_rounds.csv"

            write_csv(p_raw, raw_fields, all_raw)
            if summary_rows:
                write_csv(p_sum, summary_fields, summary_rows)
            write_csv(p_sch, sched_fields, all_sched)
            write_csv(p_itr, iter_fields, all_iter)

            restore_ownership([out_dir, p_raw, p_sum, p_sch, p_itr])

            log("Semua data CSV berhasil disimpan:")
            log(f"  1. {p_raw} ({len(all_raw)} baris)")
            log(f"  2. {p_sum} ({len(summary_rows)} baris)")
            log(f"  3. {p_sch} ({len(all_sched)} baris)")
            log(f"  4. {p_itr} ({len(all_iter)} baris)")

            if summary_rows:
                print_summary_table(summary_rows)
        else:
            log("Tidak ada data yang sempat terekam.")

    finally:
        log("Tahap Pembersihan Otomatis...")
        # Sapu bersih sisa proses manual jika masih ada yang tertinggal
        run_cmd(["pkill", "-f", "iteration.sh"])
        run_cmd(["pkill", "-f", "ledcontrol.sh.*blink"])
        # Pastikan scheduling policy & CPU affinity kembali normal
        run_cmd([sys.executable, str(sched_script), "restore"])
        time.sleep(0.5)
        if not args.no_restart_service:
            start_ledcontrol_service()
        log("Selesai.")


if __name__ == "__main__":
    main()
