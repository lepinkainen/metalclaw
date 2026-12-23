"""The shipped example configs must load."""

import shutil
from pathlib import Path

import pytest

import config
import heartbeat
import registry
import tools  # noqa: F401 registers the tools

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("name", ["config.example.yaml", "config.butler.example.yaml"])
def test_example_config_loads(cfg_file, name):
    shutil.copy(ROOT / name, cfg_file)
    config.reset_cache()
    assert config.get_config().vault_path


def test_butler_example_is_consistent(cfg_file, monkeypatch):
    shutil.copy(ROOT / "config.butler.example.yaml", cfg_file)
    monkeypatch.setenv("ENTSOE_API_KEY", "k")
    config.reset_cache()
    cfg = config.get_config()
    # Every listed tool exists and is configured, and none reaches private data.
    offered = set(registry.available_tools())
    assert offered == set(cfg.allowed_tools or ())
    assert not {n for n in offered if "email" in n or "wilma" in n or "vault" in n}
    assert [a.pipeline for a in heartbeat.config_pipeline_actions()] == ["brief"]
