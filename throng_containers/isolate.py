# docker-py has no type information compatible with the project's strict mypy settings.
# mypy: disallow-any-expr=False

import shlex
import tarfile
from io import BytesIO
from threading import Lock, Thread
from time import monotonic, sleep
from typing import List, Optional, Protocol, Type, Union, cast
from uuid import uuid4

import docker  # type: ignore[import-untyped]
import pathspec
from cantok import AbstractToken, DefaultToken
from throng.abstracts.abstract_isolate import AbstractIsolate
from throng.abstracts.meta import Benchmarks, IsolateResourcesDescription
from throng.errors import CannotInstallDependencyError, InterruptedInstallationError

from throng_containers.config import ConteinersConfig
from throng_containers.errors import ContainerIsolateDestroyedError
from throng_containers.results import ContainersResult

WORK_DIRECTORY = '/work'
_KEEP_ALIVE_COMMAND = ['sleep', 'infinity']
_POLL_INTERVAL = 0.01
_EXIT_POLL_INTERVAL = 0.05
_EXIT_TIMEOUT = 5.0


class _Closable(Protocol):
    def close(self) -> None:
        ...  # pragma: no cover


class ContainersIsolate(AbstractIsolate):
    def __init__(self, state: bytes, exclude: Optional[List[str]], config: ConteinersConfig, token: AbstractToken = DefaultToken()) -> None:  # noqa: B008
        self.id = uuid4().hex
        self.exclude = exclude
        self.config = config
        self.lock = Lock()
        self.used = False
        self._container_id: Optional[str] = None
        self._client = docker.from_env()
        self._api = self._client.api
        try:
            token.check()
            self._create_container()
            token.check()
            self._restore_state(state)
        except BaseException:
            self.kill()
            raise

    def _create_container(self) -> None:
        container = self._client.containers.run(
            self.config.image,
            command=_KEEP_ALIVE_COMMAND,
            detach=True,
            working_dir=WORK_DIRECTORY,
            labels={'throng-containers-isolate': self.id},
        )
        self._container_id = container.id

    def _restore_state(self, state: bytes) -> None:
        if state:
            self._api.put_archive(self._container_id, WORK_DIRECTORY, state)

    def _run(self, command: str, token: AbstractToken = DefaultToken()) -> ContainersResult:  # noqa: B008
        with self.lock:
            self._check_alive('You cannot reuse a destroyed isolate.')
            return self._execute(command, token)

    def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> ContainersResult:  # noqa: B008
        return cast(ContainersResult, super().run(command, token=token, exception=exception))

    def _execute(self, command: str, token: AbstractToken) -> ContainersResult:
        if not token:
            return ContainersResult(success=False, killed_by_token=True)

        marker = f'/tmp/.throng-containers-{uuid4().hex}.pid'
        wrapped = f'echo $$ > {marker}; exec bash -c {shlex.quote(command)}'
        exec_info = self._api.exec_create(self._container_id, cmd=['bash', '-c', wrapped], workdir=WORK_DIRECTORY)
        exec_id = exec_info['Id']
        stream = self._api.exec_start(exec_id, stream=True, demux=True)
        stdout = bytearray()
        stderr = bytearray()
        errors: List[BaseException] = []

        def read_stream() -> None:
            try:
                for chunk in stream:
                    out, err = chunk
                    if out:
                        stdout.extend(out)
                    if err:
                        stderr.extend(err)
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        reader = Thread(target=read_stream, name=f'throng-containers-{self.id}', daemon=True)
        reader.start()
        cancelled = False
        try:
            while reader.is_alive():
                if not token:
                    cancelled = True
                    self._kill_command(marker)
                    self._close_stream(stream)
                    break
                sleep(_POLL_INTERVAL)
        finally:
            reader.join()
            self._close_stream(stream)

        if errors and not cancelled:
            raise errors[0]

        returncode = self._wait_for_exit(exec_id)
        return ContainersResult(
            success=returncode == 0,
            returncode=returncode,
            stdout=bytes(stdout).decode('utf-8', errors='replace'),
            stderr=bytes(stderr).decode('utf-8', errors='replace'),
            killed_by_token=cancelled and returncode != 0,
        )

    def _kill_command(self, marker: str) -> None:
        # The command's process group is killed so that orphaned children do not keep the
        # cancelled command's output stream alive. The group is only targeted when the
        # recorded process leads it, so the container's own processes are never touched.
        # The kill command is started detached: its output is not needed, and an attached
        # start would stall while the cancelled command's stream is still being served.
        kill = f'pid=$(cat {marker} 2>/dev/null); pgid=$(cut -d" " -f5 /proc/$pid/stat 2>/dev/null); if [ -n "$pid" ] && [ "$pgid" = "$pid" ]; then kill -9 -"$pid" 2>/dev/null; else [ -n "$pid" ] && kill -9 "$pid" 2>/dev/null; fi; true'
        try:
            exec_info = self._api.exec_create(self._container_id, cmd=['bash', '-c', kill])
            self._api.exec_start(exec_info['Id'], detach=True)
        except Exception:  # noqa: BLE001
            pass

    def _close_stream(self, stream: _Closable) -> None:
        try:
            stream.close()
        except OSError:
            pass

    def _wait_for_exit(self, exec_id: str) -> Optional[int]:
        deadline = monotonic() + _EXIT_TIMEOUT
        while True:
            inspection = self._api.exec_inspect(exec_id)
            if not inspection['Running']:
                returncode: Optional[int] = inspection['ExitCode']
                return returncode
            if monotonic() >= deadline:
                return None
            sleep(_EXIT_POLL_INTERVAL)

    def read(self) -> bytes:
        with self.lock:
            self._check_alive('You cannot re-read the state of a destroyed isolate.')
            stream, _stat = self._api.get_archive(self._container_id, WORK_DIRECTORY)
            data = b''.join(stream)
        return self._filter_state(data)

    def _filter_state(self, data: bytes) -> bytes:
        if not data:
            return data
        specification = pathspec.PathSpec.from_lines('gitwildmatch', self.exclude) if self.exclude else None
        prefix = WORK_DIRECTORY.lstrip('/') + '/'
        buffer = BytesIO()
        with tarfile.open(fileobj=BytesIO(data), mode='r:') as source, tarfile.open(fileobj=buffer, mode='w') as target:
            for member in source.getmembers():
                if not (member.isfile() or member.issym() or member.islnk()):
                    continue
                name = member.name[len(prefix):] if member.name.startswith(prefix) else member.name
                if specification is not None and specification.match_file(name):
                    continue
                member.name = name
                target.addfile(member, source.extractfile(member))
        return buffer.getvalue()

    def kill(self) -> None:
        with self.lock:
            if self.used:
                return
            container_id = self._container_id
            if container_id is not None:
                try:
                    self._client.containers.get(container_id).remove(force=True)
                except docker.errors.NotFound:
                    pass
            self._client.close()
            self._container_id = None
            self.used = True

    def _check_alive(self, message: str) -> None:
        if self.used:
            raise ContainerIsolateDestroyedError(message)

    def install(self, *packages: str, token: AbstractToken = DefaultToken()) -> None:  # noqa: B008
        for package in packages:
            if not token:
                raise InterruptedInstallationError(f'The installation of package {package!r} has been cancelled.')
            install_result = self.run(f'{self.config.python} -m pip install {shlex.quote(package)}', token=token)
            if not install_result.success:
                raise CannotInstallDependencyError(f'The installation of package {package!r} failed.', install_result)

    def get_resources_description(self) -> IsolateResourcesDescription:
        return IsolateResourcesDescription(
            shared=True,
            shared_with=None,
            internet=True,
        )

    def get_benchmarks(self) -> Benchmarks:
        return Benchmarks(None, None)

    def get_id(self) -> str:
        return self.id
