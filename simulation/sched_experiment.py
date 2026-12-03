#!/usr/bin/env python3
"""
sched_experiment.py - control and observe how ledcontrol.sh and iteration.sh are scheduled

THE IDEA
  ledcontrol = the shell running ledcontrol.sh (+ children: rx subshell, dd, od, sleep ...)
  iteration  = the shells running iteration.sh (+ children), one per instance
  Default: ledcontrol -> SCHED_FIFO 50, iteration -> SCHED_OTHER (normal).
  A SCHED_FIFO task that wakes up preempts any SCHED_OTHER task on its CPU immediately, so
  ledcontrol never waits behind iteration. iteration is a CPU hog that never blocks, so it stays
  a normal task and cannot starve the rest of the system (use --iter-policy fifo/rr only to study
  RT-vs-RT preemption). Children inherit policy and CPU affinity at fork().

  On a multi-core laptop the two services usually land on different cores and never compete.
  --cpu N pins both services to core N so the load (and the preemption) really happens.

COMMANDS
  status    policy / priority / CPU of every service process (read-only, the default)
  monitor   live view every --interval s: CPU share, run-queue wait, preemptions (read-only)
  apply     set the policies (and --cpu pinning) once
  watch     apply, then keep re-applying to new instances / a restarted service (Ctrl+C stops)
  restore   SCHED_OTHER and all CPUs again for every service process

SAFETY
  * refuses real-time policies when RT throttling is off (sched_rt_runtime_us = -1)
  * refuses FIFO/RR for iteration when no CPU would be left for normal programs (--force overrides)
  * in watch mode the manager runs above the priorities it hands out, so it can always react

Examples:
  python3 sched_experiment.py status
  python3 sched_experiment.py monitor
  sudo python3 sched_experiment.py apply --cpu 1 --led-policy other    # load, no preemption
  sudo python3 sched_experiment.py apply --cpu 1                       # ledcontrol FIFO 50 preempts
  sudo python3 sched_experiment.py watch --cpu 1 --restore-on-exit
  sudo python3 sched_experiment.py restore
"""
import argparse
import datetime
import os
import signal
import sys
import time

POLICY = {"other": os.SCHED_OTHER, "fifo": os.SCHED_FIFO, "rr": os.SCHED_RR}
POLICY_NAME = {os.SCHED_OTHER: "other", os.SCHED_FIFO: "fifo", os.SCHED_RR: "rr",
               os.SCHED_BATCH: "batch", os.SCHED_IDLE: "idle", 6: "deadline"}
SHELLS = {"bash", "sh", "dash"}
RT = ("fifo", "rr")


def stamp():
    return datetime.datetime.now().strftime("%H:%M:%S")


def fmt(pol_prio):
    pol, prio = pol_prio
    return f"{POLICY_NAME.get(pol, pol)}/{prio}"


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


def fmt_cpus(cpus):
    cpus, out, i = sorted(cpus), [], 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        out.append(str(cpus[i]) if i == j else f"{cpus[i]}-{cpus[j]}")
        i = j + 1
    return ",".join(out)


# ----------------------------------------------------------------------------
# Finding the services: by the script they run (works for systemd services and manual runs)
# ----------------------------------------------------------------------------
def read_proc_table():
    """pid -> (ppid, argv, comm)"""
    table = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        pid = int(d)
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            comm = stat[stat.index("(") + 1: stat.rindex(")")]
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except (OSError, IndexError, ValueError):
            continue
        table[pid] = (ppid, argv, comm)
    return table


def is_script(argv, script):
    """True for 'bash [-x] /path/to/<script> args...'. Deliberately NOT true for editors,
    journalctl, or tools that merely have the script's name as an argument."""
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


def find_services(table, args):
    """name -> (main processes, main processes + all their descendants)"""
    me = os.getpid()
    found = {}
    for name, script in (("ledcontrol", args.led_match), ("iteration", args.iter_match)):
        roots = {pid for pid, (_, argv, _) in table.items() if pid != me and is_script(argv, script)}
        found[name] = (roots, descendants(table, roots))
    return found


# ----------------------------------------------------------------------------
# Reading / setting the policy
# ----------------------------------------------------------------------------
def current(tid):
    return os.sched_getscheduler(tid), os.sched_getparam(tid).sched_priority


def read_psr(pid):
    """CPU the task last ran on (field 39 of /proc/<pid>/stat)."""
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[36])


def read_stats(pid):
    """(run_ns, runqueue_wait_ns, timeslices, voluntary, involuntary switches, cpu)"""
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


def set_sched(pid, policy, prio, cpus=None):
    """Set policy (and affinity) on every thread of the process. Returns change text or None."""
    want = (POLICY[policy], 0 if policy == "other" else prio)
    change = None
    try:
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return None
    for tid in tids:
        try:
            parts = []
            cur = current(tid)
            if cur != want:
                os.sched_setscheduler(tid, want[0], os.sched_param(want[1]))
                parts.append(f"{fmt(cur)} -> {fmt(want)}")
            if cpus is not None:
                aff = os.sched_getaffinity(tid)
                if aff != cpus:
                    os.sched_setaffinity(tid, cpus)
                    parts.append(f"cpu {fmt_cpus(aff)} -> {fmt_cpus(cpus)}")
            change = change or (", ".join(parts) or None)
        except ProcessLookupError:       # exited in the meantime (dd/od live for milliseconds)
            continue
    return change


def read_sysctl(name):
    try:
        with open(f"/proc/sys/kernel/{name}") as f:
            return f.read().strip()
    except OSError:
        return "n/a"


def wanted(args):
    return {"ledcontrol": (args.led_policy, args.led_prio),
            "iteration": (args.iter_policy, args.iter_prio)}


def global_safety_check(args):
    """Returns an error text or None."""
    if any(p in RT for p, _ in wanted(args).values()) and read_sysctl("sched_rt_runtime_us") == "-1" \
            and not args.force:
        return ("RT throttling is switched off (sched_rt_runtime_us = -1): a SCHED_FIFO program that never "
                "blocks could freeze the whole machine. Re-enable it (950000) or use --force.")
    if args.led_policy in RT and args.iter_policy in RT and args.iter_prio >= args.led_prio:
        print(f"note: iteration priority ({args.iter_prio}) is not lower than ledcontrol's ({args.led_prio}); "
              "ledcontrol will NOT preempt iteration.")
    if args.iter_policy in RT and args.cpus:
        print(f"note: iteration under {args.iter_policy} on CPU {fmt_cpus(args.cpus)}: normal tasks and kernel "
              "threads bound to that core only get the RT-throttling leftovers (~5%).")
    return None


_warned = set()


def organize(args):
    """One pass: adjust every service process that is not yet as wanted. Returns (main, children) counts."""
    table = read_proc_table()
    services = find_services(table, args)
    total = len(online_cpus())
    n_main = n_child = 0
    for name, (roots, pids) in services.items():
        policy, prio = wanted(args)[name]
        if name == "iteration" and policy in RT and roots and not args.force:
            spread = len(args.cpus) if args.cpus else total
            if total - min(len(roots), spread) < 1:
                if name not in _warned:
                    print(f"[{stamp()}] REFUSED: {len(roots)} iteration instances under {policy} would leave "
                          f"no free CPU core for normal programs. Use --cpu, fewer instances, or --force.")
                    _warned.add(name)
                continue
        for pid in sorted(pids):
            ch = set_sched(pid, policy, prio, args.cpus)
            if ch is None:
                continue
            if pid in roots:
                n_main += 1
                print(f"[{stamp()}] {name:<10} pid {pid:<7} {table[pid][2]:<8} {ch}")
            else:
                n_child += 1
    return n_main, n_child


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------
def cmd_status(args):
    table = read_proc_table()
    services = find_services(table, args)
    print(f"RT throttle: {read_sysctl('sched_rt_runtime_us')} us per {read_sysctl('sched_rt_period_us')} us, "
          f"RR time slice: {read_sysctl('sched_rr_timeslice_ms')} ms, CPUs online: {fmt_cpus(online_cpus())}")
    print(f"\n{'service':<11} {'pid':>7} {'role':<6} {'comm':<10} {'policy/prio':<12} {'on cpu':>6}  allowed cpus")
    print("-" * 70)
    for name, (roots, pids) in services.items():
        for pid in sorted(pids):
            try:
                pp, psr, aff = fmt(current(pid)), read_psr(pid), fmt_cpus(os.sched_getaffinity(pid))
            except OSError:
                continue
            print(f"{name:<11} {pid:>7} {'main' if pid in roots else 'child':<6} {table[pid][2]:<10} "
                  f"{pp:<12} {psr:>6}  {aff}")
        if not pids:
            print(f"{name:<11} (not running)")


def cmd_monitor(args):
    if not os.path.exists("/proc/self/schedstat"):
        sys.exit("This kernel has no /proc/<pid>/schedstat (CONFIG_SCHED_INFO), monitor cannot work.")
    interval = args.interval or 1.0
    stop = []
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    print("run%       = share of one CPU the process used\n"
          "wait_ms    = time it was READY to run but had to queue for the CPU  -> the 'load' it suffers\n"
          "wait/slice = average queueing each time it got the CPU (ms)\n"
          "preempted  = involuntary switches: CPU taken away while it still wanted to run\n"
          "sleeps     = voluntary switches: it blocked by itself (sleep, read, wait)\n"
          "Only processes alive across two samples are shown (dd/od/sleep live for milliseconds).")

    def sample():
        table = read_proc_table()
        out = {}
        for name, (roots, pids) in find_services(table, args).items():
            for pid in pids:
                try:
                    out[pid] = (name, "main" if pid in roots else "child", fmt(current(pid)), read_stats(pid))
                except OSError:
                    continue
        return out

    prev, t_prev = sample(), time.monotonic()
    while not stop:
        time.sleep(interval)
        if stop:
            break
        cur, now = sample(), time.monotonic()
        dt = now - t_prev
        print(f"\n[{stamp()}]  {'service':<11}{'pid':>7} {'role':<6}{'policy':<9}{'cpu':>4}{'run%':>7}"
              f"{'wait_ms':>9}{'wait/slice':>11}{'preempted':>10}{'sleeps':>7}")
        rows = sorted((v[0], pid) for pid, v in cur.items() if pid in prev)
        if not rows:
            print(f"{'':12}(no service process seen in two samples - are they running?)")
        for name, pid in rows:
            _, role, pol, (run, wait, sl, vol, nvol, psr) = cur[pid]
            prun, pwait, psl, pvol, pnvol, _ = prev[pid][3]
            d_sl = sl - psl
            per_slice = (wait - pwait) / d_sl / 1e6 if d_sl else 0.0
            print(f"{'':12}{name:<11}{pid:>7} {role:<6}{pol:<9}{psr:>4}{(run - prun) / dt / 1e7:>7.1f}"
                  f"{(wait - pwait) / 1e6:>9.2f}{per_slice:>11.3f}{nvol - pnvol:>10}{vol - pvol:>7}")
        prev, t_prev = cur, now


def cmd_apply(args):
    n_main, n_child = organize(args)
    print(f"adjusted {n_main} main process(es) and {n_child} child process(es)" if n_main or n_child
          else "nothing to change (already as wanted, or services not running)")


def cmd_restore(args):
    args.led_policy = args.iter_policy = "other"
    args.cpus = online_cpus()
    cmd_apply(args)


def cmd_watch(args):
    interval = args.interval or 0.5
    top = max((prio for pol, prio in wanted(args).values() if pol in RT), default=0)
    if top:                                          # the supervisor must outrank what it supervises
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(min(99, top + 10)))
        except OSError as e:
            print(f"warning: could not raise the manager's own priority ({e})")
    stop = []
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    pin = f", pinned to CPU {fmt_cpus(args.cpus)}" if args.cpus else ""
    print(f"[{stamp()}] watching every {interval}s: ledcontrol -> {args.led_policy}/{args.led_prio}, "
          f"iteration -> {args.iter_policy}/{args.iter_prio}{pin}   (Ctrl+C to stop)")
    while not stop:
        organize(args)
        time.sleep(interval)
    if args.restore_on_exit:
        print(f"\n[{stamp()}] restoring SCHED_OTHER and all CPUs")
        args.led_policy = args.iter_policy = "other"
        args.cpus = online_cpus()
        organize(args)
    else:
        print(f"\n[{stamp()}] stopped; policies stay as they are (run 'restore' to undo)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="status",
                    choices=["status", "monitor", "apply", "watch", "restore"])
    ap.add_argument("--led-policy", choices=list(POLICY), default="fifo")
    ap.add_argument("--led-prio", type=int, default=50, help="1-99 (higher wins), used for fifo/rr")
    ap.add_argument("--iter-policy", choices=list(POLICY), default="other")
    ap.add_argument("--iter-prio", type=int, default=10, help="1-99, used for fifo/rr")
    ap.add_argument("--cpu", type=int, help="pin both services (and their children) to this core")
    ap.add_argument("--led-match", default="ledcontrol.sh", help="script name of the LED service")
    ap.add_argument("--iter-match", default="iteration.sh", help="script name of the iteration service")
    ap.add_argument("--interval", type=float,
                    help="watch: seconds between checks (default 0.5); monitor: seconds per sample (default 1)")
    ap.add_argument("--restore-on-exit", action="store_true", help="watch: SCHED_OTHER + all CPUs on Ctrl+C")
    ap.add_argument("--force", action="store_true", help="skip the safety checks")
    args = ap.parse_args()

    for pol, prio in wanted(args).values():
        if pol in RT and not 1 <= prio <= 99:
            sys.exit("Real-time priorities must be between 1 and 99.")
    if args.cpu is not None and args.cpu not in online_cpus():
        sys.exit(f"CPU {args.cpu} is not online (online: {fmt_cpus(online_cpus())}).")
    args.cpus = {args.cpu} if args.cpu is not None else None

    if args.command in ("status", "monitor"):
        {"status": cmd_status, "monitor": cmd_monitor}[args.command](args)
        return
    if os.geteuid() != 0:
        sys.exit("Run with sudo (changing scheduling policies needs root).")
    if args.command != "restore":
        err = global_safety_check(args)
        if err:
            sys.exit(err)
    {"apply": cmd_apply, "watch": cmd_watch, "restore": cmd_restore}[args.command](args)


if __name__ == "__main__":
    main()