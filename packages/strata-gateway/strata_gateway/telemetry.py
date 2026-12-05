"""Host RAM, dual-GPU thermal/power/VRAM telemetry, and dynamic anti-sleep guard."""
from __future__ import annotations

import ctypes
import dataclasses
import os
import shutil
import subprocess
from typing import Any


@dataclasses.dataclass(frozen=True)
class GpuSnapshot:
    index: int
    name: str
    mem_total_mib: int
    mem_used_mib: int
    mem_free_mib: int
    temp_c: float
    power_w: float


def get_host_memory_status() -> dict[str, Any]:
    """Return Windows physical & commit RAM telemetry (GiB), or /proc/meminfo on Linux."""
    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(ms)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return {"available": False}
            gib = float(1024 ** 3)
            return {
                "available": True,
                "total_phys_gb": round(ms.ullTotalPhys / gib, 2),
                "avail_phys_gb": round(ms.ullAvailPhys / gib, 2),
                "total_commit_gb": round(ms.ullTotalPageFile / gib, 2),
                "avail_commit_gb": round(ms.ullAvailPageFile / gib, 2),
                "memory_load_pct": int(ms.dwMemoryLoad),
            }
        except Exception as exc:
            return {"available": False, "error": str(exc)}

    try:
        vals: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) == 2:
                    toks = parts[1].strip().split()
                    if toks and toks[0].isdigit():
                        vals[parts[0]] = int(toks[0])
        gib_kb = float(1024 * 1024)
        total_phys = vals.get("MemTotal", 0) / gib_kb
        avail_phys = vals.get("MemAvailable", vals.get("MemFree", 0)) / gib_kb
        swap_free = vals.get("SwapFree", 0) / gib_kb
        swap_total = vals.get("SwapTotal", 0) / gib_kb
        return {
            "available": total_phys > 0,
            "total_phys_gb": round(total_phys, 2),
            "avail_phys_gb": round(avail_phys, 2),
            "total_commit_gb": round(total_phys + swap_total, 2),
            "avail_commit_gb": round(avail_phys + swap_free, 2),
            "memory_load_pct": int(100 * (1.0 - avail_phys / total_phys)) if total_phys > 0 else 0,
        }
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def query_gpus(timeout_s: float = 2.0) -> list[GpuSnapshot]:
    """Query all NVIDIA GPUs via nvidia-smi in PCI_BUS_ID order."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return []
    env = dict(os.environ)
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [
                smi,
                "--query-gpu=index,name,memory.total,memory.used,memory.free,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            creationflags=cflags,
        )
        if proc.returncode != 0:
            return []
        snaps: list[GpuSnapshot] = []
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 7:
                continue
            try:
                pwr = float(parts[6]) if parts[6] not in ("", "[N/A]", "N/A") else 0.0
                snaps.append(
                    GpuSnapshot(
                        index=int(parts[0]),
                        name=parts[1],
                        mem_total_mib=int(float(parts[2])),
                        mem_used_mib=int(float(parts[3])),
                        mem_free_mib=int(float(parts[4])),
                        temp_c=float(parts[5]),
                        power_w=round(pwr, 1),
                    )
                )
            except ValueError:
                continue
        return snaps
    except Exception:
        return []


def summarize_gpus(snaps: list[GpuSnapshot]) -> dict[str, Any]:
    by_idx = {g.index: g for g in snaps}
    total_w = round(sum(g.power_w for g in snaps), 1)
    return {
        "count": len(snaps),
        "total_power_w": total_w,
        "gpus": [dataclasses.asdict(g) for g in snaps],
        "gpu0": dataclasses.asdict(by_idx[0]) if 0 in by_idx else None,
        "gpu1": dataclasses.asdict(by_idx[1]) if 1 in by_idx else None,
    }


class AntiSleepGuard:
    """Dynamically holds ES_SYSTEM_REQUIRED on Windows ONLY while an API lease is active."""

    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001

    def __init__(self) -> None:
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    def set_prevent_sleep(self, enable: bool) -> bool:
        if os.name != "nt":
            self._active = bool(enable)
            return True
        try:
            flags = self.ES_CONTINUOUS | (self.ES_SYSTEM_REQUIRED if enable else 0)
            res = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            self._active = bool(enable) if res != 0 else self._active
            return res != 0
        except Exception:
            return False
