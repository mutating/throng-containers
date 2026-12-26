"""E2E tests execute real commands in real containers; they skip when Docker is unavailable."""

import os
from pathlib import Path

import docker  # type: ignore[import-untyped]
import pytest


@pytest.fixture(autouse=True, scope='session')
def require_docker() -> None:
    """Skip the whole suite when no usable Docker daemon can be reached."""
    try:
        client = docker.from_env()
    except Exception as error:  # noqa: BLE001
        pytest.skip(f'Docker is unavailable: {error}')
    try:
        client.ping()
        # The e2e isolates run Linux images. Hosted Windows runners ship a
        # Windows-containers-only daemon that cannot pull them, so the suite
        # has to skip there instead of failing every test with ImageNotFound.
        ostype = client.info().get('OSType')
        if ostype != 'linux':
            pytest.skip(f'The Docker daemon cannot run Linux containers (OSType: {ostype})')
    except Exception as error:  # noqa: BLE001
        pytest.skip(f'Docker daemon cannot be reached: {error}')
    finally:
        client.close()


@pytest.fixture(scope='session')
def podman_runtime() -> bool:
    """Tell whether the e2e suite runs against Podman rather than Docker.

    Podman ends an exec's output stream when the exec'd process exits even if
    child processes still hold the output file descriptors, while Docker keeps
    it open for as long as any fd holder lives. Tests that rely on the Docker
    stream lifetime therefore have to skip under Podman.
    """
    try:
        client = docker.from_env()
    except Exception:  # noqa: BLE001
        return False
    try:
        version = client.version()
    except Exception:  # noqa: BLE001
        return False
    finally:
        client.close()
    return 'podman' in str(version).lower()


@pytest.fixture(autouse=True)
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test an isolated working directory without plugin environment variables."""
    for name in list(os.environ):
        if name.startswith('THRONG_CONTAINERS_'):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
