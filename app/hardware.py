"""Detect this computer's hardware (local, free) and turn it into model advice."""
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

# Local text models by how much GPU memory you have (Ollama names; sizes are the usual 4-bit downloads, in GB).
# Notes come from tests run for this app on a 12 GB card; treat them as guidance, not guarantees.
LOCAL_PICKS = [
    (24, [("qwen3:32b", 20.0, "strong all-rounder"), ("mistral-small3.2:24b", 15.0, "very good prose; follows long prompts well")]),
    (16, [("mistral-small3.2:24b", 15.0, "best quality that fits; keep the context size modest"), ("qwen3:14b", 9.3, "faster; follows rules well")]),
    (12, [("qwen3:14b", 9.3, "best balance on 12 GB in our tests"), ("mistral-nemo", 7.1, "fastest, but weaker at long formatted prompts")]),
    (8, [("qwen3:8b", 5.2, "good for its size"), ("llama3.1:8b", 4.9, "solid and quick")]),
    (4, [("qwen3:4b", 2.6, "small but usable"), ("gemma3:4b", 3.3, "small and fast")]),
]
SDXL_VRAM_GB = 6   # minimum for local SDXL-class image models


def _run(cmd: list[str], timeout: int = 4) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


# Asks the graphics driver itself (CUDA), one line per card: name, total and free megabytes. Run as a process of its own, so that the app never holds video memory.
_CUDA = """
import ctypes, os
os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
c = ctypes.CDLL("nvcuda.dll" if os.name == "nt" else "libcuda.so.1")
n = ctypes.c_int()
if c.cuInit(0) == 0 and c.cuDeviceGetCount(ctypes.byref(n)) == 0:
    for i in range(n.value):
        d, name, total, free, ctx = ctypes.c_int(), ctypes.create_string_buffer(128), ctypes.c_size_t(), ctypes.c_size_t(), ctypes.c_void_p()
        if c.cuDeviceGet(ctypes.byref(d), i) or c.cuDeviceGetName(name, 128, d) or c.cuDeviceTotalMem_v2(ctypes.byref(total), d):
            continue
        if c.cuCtxCreate_v2(ctypes.byref(ctx), 0, d) == 0:
            c.cuMemGetInfo_v2(ctypes.byref(free), ctypes.byref(total))
            c.cuCtxDestroy_v2(ctx)
        print(name.value.decode(errors="replace").replace(",", " "), total.value >> 20, free.value >> 20, sep=",")
"""


def cards() -> tuple[list[dict], bool]:
    """The NVIDIA cards with their memory in MB, and whether the driver was updated without a restart since. nvidia-smi refuses to work then (its version no
    longer matches the running driver), although the card still does: the driver is asked directly instead."""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=4)
    except FileNotFoundError:
        r = None
    except Exception:
        return [], False
    out = []
    for line in (r.stdout if r else "").splitlines():
        try:
            name, total, used, free = [x.strip() for x in line.rsplit(",", 3)]
            out.append({"name": name, "total": int(total), "used": int(used), "free": int(free)})
        except ValueError:
            continue
    if out or r is None:
        return out, False
    stale = "version mismatch" in (r.stdout + r.stderr).lower()
    for line in _run([sys.executable, "-c", _CUDA], timeout=8).splitlines():
        try:
            name, total, free = line.rsplit(",", 2)
            out.append({"name": name, "total": int(total), "used": int(total) - int(free), "free": int(free)})
        except ValueError:
            continue
    return out, stale


def _windows_ram() -> float:
    """Total memory in GB on Windows (0.0 elsewhere or on failure)."""
    try:
        import ctypes

        class MEM(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                        ("tpage", ctypes.c_ulonglong), ("apage", ctypes.c_ulonglong), ("tvirt", ctypes.c_ulonglong), ("avirt", ctypes.c_ulonglong),
                        ("ext", ctypes.c_ulonglong)]
        m = MEM()
        m.length = ctypes.sizeof(MEM)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return round(m.total / 1024**3, 1)
    except Exception:
        pass
    return 0.0


def detect(data_dir: Path | str = ".") -> dict:
    found, stale = cards()
    gpus = [{"name": c["name"], "vram_gb": round(c["total"] / 1024, 1), "used_gb": round(c["used"] / 1024, 1)} for c in found]
    ram = 0.0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                ram = round(int(line.split()[1]) / 1024 / 1024, 1)
                break
    except OSError:
        try:
            ram = round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3, 1)
        except (ValueError, OSError, AttributeError):
            ram = _windows_ram()
    cpu = platform.processor() or ""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    apple = platform.system() == "Darwin" and platform.machine() == "arm64"
    if apple and not gpus and ram:   # Apple Silicon shares memory between CPU and GPU
        gpus.append({"name": "Apple Silicon (shared memory)", "vram_gb": round(ram * 0.65, 1), "used_gb": 0})
    try:
        free = round(shutil.disk_usage(data_dir).free / 1024**3, 1)
    except OSError:
        free = 0.0
    return {"gpus": gpus, "vram_gb": max((g["vram_gb"] for g in gpus), default=0.0), "ram_gb": ram, "cpu": cpu,
            "threads": os.cpu_count() or 0, "disk_free_gb": free, "driver_stale": stale}


def describe(hw: dict) -> str:
    g = hw["gpus"][0] if hw["gpus"] else None
    parts = [f"{g['name']} ({g['vram_gb']:g} GB video memory)" if g else "no dedicated GPU detected (models would run on the CPU, which is slow)"]
    if hw["ram_gb"]:
        parts.append(f"{hw['ram_gb']:g} GB RAM")
    return " · ".join(parts)


def fit(size_gb: float, hw: dict) -> str:
    """How a local model of this download size will run here: fits / partial (spills into RAM, slower) / cpu / too_big."""
    vram, ram = hw["vram_gb"], hw["ram_gb"]
    if vram <= 0:
        return "cpu" if size_gb <= ram * 0.6 else "too_big"
    if size_gb + 1.5 <= vram:
        return "fits"
    if size_gb <= vram + ram * 0.5:
        return "partial"
    return "too_big"


def local_picks(hw: dict) -> list[tuple[str, float, str]]:
    for need, picks in LOCAL_PICKS:
        if hw["vram_gb"] >= need:
            return picks
    return [("qwen3:4b", 2.6, "small; on a CPU-only computer expect slow replies")]
