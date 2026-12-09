import platform
import sys

import tools
from registry import TOOLS

si = sys.modules["tools.system_info"]  # `tools.system_info` is the function


def test_registered_and_sane():
    assert "system_info" in TOOLS
    info = tools.system_info()
    assert info["hostname"]
    assert info["cpu_cores_logical"] >= 1
    assert 0 < info["memory_available_gib"] <= info["memory_total_gib"]
    assert 0 <= info["memory_used_percent"] <= 100
    assert info["uptime_hours"] >= 0


def test_cpu_model_falls_back(monkeypatch):
    def boom(*a, **k):
        raise OSError("nope")

    monkeypatch.setattr(si.subprocess, "run", boom)
    monkeypatch.setattr("builtins.open", boom)
    monkeypatch.setattr(platform, "processor", lambda: "")
    assert si._cpu_model() == platform.machine()


def test_container_note_only_in_container(monkeypatch):
    monkeypatch.setattr(si, "_in_container", lambda: False)
    assert "note" not in tools.system_info()
    monkeypatch.setattr(si, "_in_container", lambda: True)
    info = tools.system_info()
    assert info["in_container"] and "container" in info["note"]
