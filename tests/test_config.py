from dataclasses import asdict
from pathlib import Path

import pytest

from stingray.config import Config, load_config

EXAMPLE = Path(__file__).parent.parent / "config.example.yaml"


def test_example_config_matches_defaults():
    assert asdict(load_config(EXAMPLE)) == asdict(Config())


def test_unknown_keys_are_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("paper:\n  fixd_usd: 10\n")
    with pytest.raises(ValueError, match="fixd_usd"):
        load_config(p)


def test_env_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("STINGRAY_DB", "/data/x.db")
    monkeypatch.chdir(tmp_path)
    assert load_config().db_path == "/data/x.db"
