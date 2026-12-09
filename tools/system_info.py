import logging
import os
import platform
import subprocess
import time
from typing import Any

import psutil

from registry import tool

log = logging.getLogger(__name__)

_GIB = 1024**3


def _gib(n: float) -> float:
    return round(n / _GIB, 1)


def _in_container() -> bool:
    return os.path.exists("/.dockerenv")


def _cpu_model() -> str:
    """Best-effort CPU model; never raises."""
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            ).stdout.strip()
            if out:
                return out
        elif platform.system() == "Linux":
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.startswith("model name"):
                        return line.split(":", 1)[1].strip()
    except Exception as e:  # noqa: BLE001 - lookup must never fail the tool
        log.debug("cpu model lookup failed: %s", e)
    return platform.processor() or platform.machine()


@tool(
    description=(
        "Describe the machine this assistant is running on: hostname, OS, CPU, "
        "core counts, load average, memory (total/available), disk space, uptime, "
        "Python version and whether it runs in a container. Use for questions like "
        "'what machine are you running on', 'how much memory is free', 'how long "
        "has the server been up'."
    ),
    parallel_safe=True,
)
def system_info() -> dict[str, Any]:
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    containerised = _in_container()
    info: dict[str, Any] = {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "os_version": platform.version(),
        "architecture": platform.machine(),
        "cpu_model": _cpu_model(),
        "cpu_cores_physical": psutil.cpu_count(logical=False),
        "cpu_cores_logical": psutil.cpu_count(logical=True),
        "load_average_1_5_15min": [round(x, 2) for x in os.getloadavg()],
        "memory_total_gib": _gib(mem.total),
        "memory_available_gib": _gib(mem.available),
        "memory_used_percent": mem.percent,
        "disk_root_total_gib": _gib(disk.total),
        "disk_root_free_gib": _gib(disk.free),
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
        "python_version": platform.python_version(),
        "in_container": containerised,
    }
    if containerised:
        info["note"] = (
            "Running in a container: hostname is the container's; CPU and memory "
            "may reflect the Docker host or VM."
        )
    log.info(
        "system_info host=%s os=%s cpu=%r mem_avail=%.1fGiB container=%s",
        info["hostname"],
        info["os"],
        info["cpu_model"],
        info["memory_available_gib"],
        containerised,
    )
    return info
