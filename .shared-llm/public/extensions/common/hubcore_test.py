from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "hubcore_tested", Path(__file__).with_name("hubcore.py")
)
assert _spec and _spec.loader
core = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = core
_spec.loader.exec_module(core)


def fake_timeout(bin_dir: Path, name: str, flavor: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\necho 'timeout ({flavor} coreutils) 1.0'\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PATH", str(tmp_path))
    core.gnu_timeout.cache_clear()
    yield tmp_path
    core.gnu_timeout.cache_clear()


@pytest.mark.parametrize("gnu_name", ["gnutimeout", "gtimeout", "timeout"])
def test_gnu_timeout_prefers_gnu_build(bin_dir: Path, gnu_name: str) -> None:
    if gnu_name != "timeout":
        fake_timeout(bin_dir, "timeout", "uutils")
    gnu = fake_timeout(bin_dir, gnu_name, "GNU")
    assert core.gnu_timeout() == str(gnu)


def test_gnu_timeout_rejects_uutils_only(bin_dir: Path) -> None:
    fake_timeout(bin_dir, "timeout", "uutils")
    with pytest.raises(core.HubError, match="GNU timeout not found"):
        core.gnu_timeout()
