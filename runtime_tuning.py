"""
runtime_tuning.py — match thread counts to the CPU the container is actually allowed to use.

OpenCV and PyTorch start one worker thread per CPU core they can SEE. A small hosted container (e.g. 0.1-0.5 vCPU on a free
tier) can see the whole machine but may only use a sliver of it; a pile of busy threads then burns the allowance at once and
the container is frozen for the rest of each scheduling period. Image work that takes ~40 ms on a laptop was taking ~6 s per
photo that way. With a CPU quota below 1.5 cores everything runs on one thread; otherwise nothing changes.
Override with CLARITY_THREADS=<n>.
"""
import os


def cpu_quota():
    """CPU cores this container may use (float), or None when unlimited / unknown."""
    try:                                                       # cgroup v2
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
        if quota != "max":
            return int(quota) / int(period)
    except (OSError, ValueError):
        pass
    try:                                                       # cgroup v1
        quota = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read())
        period = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
        if quota > 0:
            return quota / period
    except (OSError, ValueError):
        pass
    return None


def _threads():
    forced = os.environ.get("CLARITY_THREADS")
    quota = cpu_quota()
    return (int(forced) if forced and forced.isdigit() else (1 if quota is not None and quota < 1.5 else None)), quota


def apply():
    """OpenCV thread count. (PyTorch is handled by apply_torch() once it has been imported in the background.)"""
    n, quota = _threads()
    if n is None:
        return None
    try:
        import cv2
        cv2.setNumThreads(n)
    except Exception:
        pass
    print(f"[runtime] CPU allowance {quota if quota is not None else 'unknown'} cores -> using {n} thread(s) for OpenCV")
    return n


def apply_torch():
    n, _ = _threads()
    if n is None:
        return None
    try:
        import torch
        torch.set_num_threads(n)
        if n == 1:
            torch.set_num_interop_threads(1)
    except Exception:
        pass
    return n
