"""Fakes and fixtures that keep the unit tests away from a real Docker daemon."""

import os
import threading
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest.mock import Mock

import docker  # type: ignore[import-untyped]
import docker.errors  # type: ignore[import-untyped]
import pytest

_SAFETY_TIMEOUT = 5.0


class FakeExecStream:
    """Stand-in for docker's CancellableStream: iteration yields (stdout, stderr) chunks."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._chunks: List[Tuple[Optional[bytes], Optional[bytes]]] = []
        self._finished = False
        self._error: Optional[BaseException] = None
        self._started = monotonic()
        self.closed = False
        self.close_error: Optional[BaseException] = None
        self.close_unblocks = True
        self.second_close_error: Optional[BaseException] = None
        self.close_calls = 0

    def push(self, out: Optional[bytes] = None, err: Optional[bytes] = None) -> None:
        with self._condition:
            self._chunks.append((out, err))
            self._condition.notify_all()

    def finish(self) -> None:
        with self._condition:
            self._finished = True
            self._condition.notify_all()

    def fail(self, error: BaseException) -> None:
        with self._condition:
            self._error = error
            self._condition.notify_all()

    def __iter__(self) -> 'FakeExecStream':
        return self

    def __next__(self) -> Tuple[Optional[bytes], Optional[bytes]]:
        with self._condition:
            while not self._chunks:
                if self._error is not None:
                    error = self._error
                    self._error = None
                    raise error
                if self.closed or self._finished:
                    raise StopIteration
                self._condition.wait(0.01)
                if monotonic() - self._started > _SAFETY_TIMEOUT:
                    raise StopIteration
            return self._chunks.pop(0)

    def close(self) -> None:
        self.close_calls += 1
        if self.close_calls > 1 and self.second_close_error is not None:
            # Models a transport (Windows npipe) whose socket raises on a second close.
            raise self.second_close_error
        if self.close_error is not None and not self.close_unblocks:
            # docker-py over an SSH transport raises before shutting the socket down, so a
            # blocked reader stays blocked; model that instead of the lenient default below.
            raise self.close_error
        with self._condition:
            self.closed = True
            self._condition.notify_all()
        if self.close_error is not None:
            raise self.close_error


class FakeContainer:
    def __init__(self, container_id: str, remove_error: Optional[BaseException] = None) -> None:
        self.id = container_id
        self.remove_error = remove_error
        self.remove_calls: List[bool] = []
        self.start_error: Optional[BaseException] = None
        self.started = False

    def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def remove(self, force: bool = False) -> bool:
        self.remove_calls.append(force)
        if self.remove_error is not None:
            raise self.remove_error
        return True


class FakeContainers:
    def __init__(self) -> None:
        self.create_calls: List[Dict[str, Any]] = []
        self.get_calls: List[str] = []
        self.create_error: Optional[BaseException] = None
        self.get_error: Optional[BaseException] = None
        self.image_not_found_once = False
        self.containers: Dict[str, FakeContainer] = {}
        self.counter = 0

    def create(self, image: str, command: Optional[List[str]] = None, working_dir: Optional[str] = None, labels: Optional[Dict[str, str]] = None, init: bool = False) -> FakeContainer:
        self.create_calls.append({'image': image, 'command': command, 'working_dir': working_dir, 'labels': labels, 'init': init})
        if self.create_error is not None:
            raise self.create_error
        if self.image_not_found_once:
            self.image_not_found_once = False
            raise docker.errors.ImageNotFound(f'No such image: {image}')
        self.counter += 1
        container_id = f'fake-container-{self.counter}'
        container = FakeContainer(container_id)
        self.containers[container_id] = container
        return container

    def get(self, container_id: str) -> FakeContainer:
        self.get_calls.append(container_id)
        if self.get_error is not None:
            raise self.get_error
        try:
            return self.containers[container_id]
        except KeyError:
            raise docker.errors.NotFound(f'No such container: {container_id}') from None


class FakeApi:
    def __init__(self) -> None:
        self.exec_create_calls: List[Dict[str, Any]] = []
        self.exec_start_calls: List[Dict[str, Any]] = []
        self.exec_inspect_calls: List[str] = []
        self.get_archive_calls: List[Tuple[str, str]] = []
        self.put_archive_calls: List[Tuple[Optional[str], str, bytes]] = []
        self.exec_create_error: Optional[BaseException] = None
        self.exec_start_error: Optional[BaseException] = None
        self.exec_inspect_error: Optional[BaseException] = None
        self.get_archive_error: Optional[BaseException] = None
        self.put_archive_error: Optional[BaseException] = None
        self.on_stream_start: Optional[Callable[[FakeExecStream], None]] = None
        self.streams: Dict[str, FakeExecStream] = {}
        self.executions: Dict[str, Dict[str, Any]] = {}
        self.archive_chunks: List[bytes] = [b'']
        self.default_running = False
        self.default_exit_code: Optional[int] = 0
        self.exec_counter = 0

    def exec_create(self, container: str, cmd: Optional[List[str]] = None, workdir: Optional[str] = None) -> Dict[str, str]:
        self.exec_create_calls.append({'container': container, 'cmd': cmd, 'workdir': workdir})
        if self.exec_create_error is not None:
            raise self.exec_create_error
        self.exec_counter += 1
        exec_id = f'fake-exec-{self.exec_counter}'
        self.executions[exec_id] = {'Running': self.default_running, 'ExitCode': self.default_exit_code}
        return {'Id': exec_id}

    def exec_start(self, exec_id: str, stream: bool = False, demux: bool = False, detach: bool = False) -> object:
        self.exec_start_calls.append({'exec_id': exec_id, 'stream': stream, 'demux': demux, 'detach': detach})
        if self.exec_start_error:
            raise self.exec_start_error
        if detach:
            return b''
        fake_stream = FakeExecStream()
        self.streams[exec_id] = fake_stream
        if self.on_stream_start is not None:
            self.on_stream_start(fake_stream)
        return fake_stream

    def exec_inspect(self, exec_id: str) -> Dict[str, object]:
        self.exec_inspect_calls.append(exec_id)
        if self.exec_inspect_error is not None:
            raise self.exec_inspect_error
        try:
            return dict(self.executions[exec_id])
        except KeyError:
            raise docker.errors.NotFound(f'No such exec: {exec_id}') from None

    def get_archive(self, container: str, path: str) -> Tuple[Iterator[bytes], Dict[str, object]]:
        self.get_archive_calls.append((container, path))
        if self.get_archive_error is not None:
            raise self.get_archive_error
        return iter(self.archive_chunks), {'name': Path(path).name}

    def put_archive(self, container: str, path: str, data: bytes) -> bool:
        self.put_archive_calls.append((container, path, data))
        if self.put_archive_error is not None:
            raise self.put_archive_error
        return True


class FakeImages:
    def __init__(self) -> None:
        self.pull_calls: List[str] = []

    def pull(self, image: str) -> None:
        self.pull_calls.append(image)


class FakeClient:
    def __init__(self) -> None:
        self.api = FakeApi()
        self.containers = FakeContainers()
        self.images = FakeImages()
        self.close_calls = 0
        self.close_error: Optional[BaseException] = None

    def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture(autouse=True)
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test an isolated working directory without plugin environment variables."""
    for name in list(os.environ):
        if name.startswith('THRONG_CONTAINERS_'):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


@pytest.fixture(autouse=True)
def patched_docker(client: FakeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace docker.from_env so isolates receive the fake client instead of a real daemon."""
    monkeypatch.setattr(docker, 'from_env', Mock(return_value=client))
