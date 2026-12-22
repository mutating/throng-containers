"""E2E tests execute real commands in real containers; they skip when Docker is unavailable."""

import os
from pathlib import Path

import docker  # type: ignore[import-untyped]
import pytest


@pytest.fixture(autouse=True, scope='session')
def require_docker() -> None:
    """Skip the whole suite when no Docker daemon can be reached."""
    try:
        client = docker.from_env()
    except Exception as error:  # noqa: BLE001
        pytest.skip(f'Docker is unavailable: {error}')
    try:
        client.ping()
    except Exception as error:  # noqa: BLE001
        pytest.skip(f'Docker daemon cannot be reached: {error}')
    finally:
        client.close()


@pytest.fixture(autouse=True)
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test an isolated working directory without plugin environment variables."""
    for name in list(os.environ):
        if name.startswith('THRONG_CONTAINERS_'):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
