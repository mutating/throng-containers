# docker-py has no type information compatible with the project's strict mypy settings.
# mypy: disallow-any-expr=False

import shlex
import sys
import tarfile
from io import BytesIO
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, sleep
from typing import List, Optional, Protocol, Set, Type, Union, cast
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
        try:
            self._client = docker.from_env()
            self._api = self._client.api
            token.check()
            self._create_container()
            token.check()
            self._restore_state(state)
        except BaseException:
            self.kill()
            raise

    def _create_container(self) -> None:
        # containers.create() does not auto-pull a missing image the way containers.run()
        # does, so pull it once and retry; the id is recorded before start() so a start
        # failure cannot orphan the created container.
        create_options = {
            'command': _KEEP_ALIVE_COMMAND,
            'working_dir': WORK_DIRECTORY,
            'labels': {'throng-containers-isolate': self.id},
            'init': True,
        }
        try:
            container = self._client.containers.create(self.config.image, **create_options)
        except docker.errors.ImageNotFound:
            self._client.images.pull(self.config.image)
            container = self._client.containers.create(self.config.image, **create_options)
        self._container_id = container.id
        container.start()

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
        # mkdir keeps the marker writable even if an earlier command removed /tmp, so the
        # cancellation kill handshake below does not silently no-op.
        wrapped = f'mkdir -p /tmp 2>/dev/null; echo $$ > {marker}; exec bash -c {shlex.quote(command)}'
        exec_info = self._api.exec_create(self._container_id, cmd=['bash', '-c', wrapped], workdir=WORK_DIRECTORY)
        exec_id = exec_info['Id']
        stream = self._api.exec_start(exec_id, stream=True, demux=True)
        stdout = bytearray()
        stderr = bytearray()
        errors: List[BaseException] = []
        # Serializes buffer access between the reader thread (extend) and this thread's
        # snapshot (bytes()): on free-threaded builds bytes(bytearray) holds a buffer export
        # that makes a concurrent resizing extend() raise BufferError, silently killing the
        # reader and truncating the output.
        buffer_lock = Lock()

        def read_stream() -> None:
            try:
                for chunk in stream:
                    out, err = chunk
                    with buffer_lock:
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
                    break
                sleep(_POLL_INTERVAL)
        finally:
            # Close the stream before joining: a KeyboardInterrupt (bare Ctrl-C) must not
            # block here until the still-running command finishes on its own. This is the
            # only close, so a transport that errors on a second close (Windows npipe raises
            # RuntimeError) is never hit. The join is bounded because a close that fails
            # (for example over SSH, where close() raises before shutting the socket down)
            # leaves the reader blocked until the command's own stream ends.
            self._close_stream(stream)
            reader.join(timeout=_EXIT_TIMEOUT)

        if errors and not cancelled:
            raise errors[0]

        returncode = self._wait_for_exit(exec_id)
        with buffer_lock:
            stdout_text = bytes(stdout).decode('utf-8', errors='replace')
            stderr_text = bytes(stderr).decode('utf-8', errors='replace')
        return ContainersResult(
            success=returncode == 0,
            returncode=returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            killed_by_token=cancelled and returncode != 0,
        )

    def _kill_command(self, marker: str) -> None:
        # The command's process group is killed so that orphaned children do not keep the
        # cancelled command's output stream alive. The group is targeted when the recorded
        # process leads it, or when its /proc entry is already gone: the leader exiting frees
        # its pid (so it cannot have been reused) while the group outlives it, so a group kill
        # there still reaps the children. A surviving process whose pgid differs is left to a
        # single-process kill, so the container's own processes are never touched.
        # The marker is polled briefly, because cancellation can arrive before the command
        # has written it. The kill command is started detached: its output is not needed,
        # and an attached start would stall while the cancelled command's stream is served.
        # The process group is read after the last ") " of /proc/<pid>/stat, because the
        # command name (field 2) may contain spaces, shifting a fixed field count, or
        # newlines, splitting the file into lines (flattened into spaces first).
        kill = f'for i in {{1..10}}; do pid=$(cat {marker} 2>/dev/null); [ -n "$pid" ] && break; sleep 0.05; done; pgid=$(cat /proc/$pid/stat 2>/dev/null | tr "\\n" " " | sed "s/.*) //" | cut -d" " -f3); if [ -n "$pid" ] && {{ [ "$pgid" = "$pid" ] || [ -z "$pgid" ]; }}; then kill -9 -"$pid" 2>/dev/null; elif [ -n "$pid" ]; then kill -9 "$pid" 2>/dev/null; fi; true'
        try:
            exec_info = self._api.exec_create(self._container_id, cmd=['bash', '-c', kill])
            self._api.exec_start(exec_info['Id'], detach=True)
        except Exception:  # noqa: BLE001
            pass

    def _close_stream(self, stream: _Closable) -> None:
        try:
            stream.close()
        except (OSError, docker.errors.DockerException):
            # Closing an exec stream over an SSH transport raises DockerException, not OSError.
            # A cleanup failure must not mask the cancellation result or an interrupt.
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
        kept_names: Set[str] = set()
        with tarfile.open(fileobj=BytesIO(data), mode='r:') as source, tarfile.open(fileobj=buffer, mode='w') as target:
            for member in source.getmembers():
                if not (member.isfile() or member.issym() or member.islnk()):
                    continue
                name = member.name[len(prefix):] if member.name.startswith(prefix) else member.name
                if specification is not None and specification.match_file(name):
                    continue
                # A fresh TarInfo is required: renaming a member read from the archive in
                # place leaves a stale PAX "path" record (non-ASCII names would keep the
                # prefix) and would corrupt tarfile's own link resolution.
                copied = tarfile.TarInfo(name)
                copied.type = member.type
                copied.mode = member.mode
                copied.mtime = member.mtime
                copied.uid = member.uid
                copied.gid = member.gid
                if member.isfile():
                    copied.size = member.size
                    target.addfile(copied, source.extractfile(member))
                elif member.issym():
                    # A symlink's target is a raw path, not an archive member, so it is kept as is.
                    copied.linkname = member.linkname
                    target.addfile(copied)
                else:
                    # A hardlink's target is an archive-internal member name, so it loses the
                    # prefix. The engine emits a target before its hardlinks, so the target was
                    # kept only if its name is among those collected so far; if it was dropped —
                    # excluded, a special file, or a directory — this hardlink would dangle and
                    # fail the whole restore, so it is dropped too.
                    link_target = member.linkname[len(prefix):] if member.linkname.startswith(prefix) else member.linkname
                    if link_target not in kept_names:
                        continue
                    copied.linkname = link_target
                    target.addfile(copied)
                kept_names.add(name)
        return buffer.getvalue()

    def kill(self) -> None:
        # __del__ can run kill() on an object whose __init__ failed before the lock was
        # assigned (for example, an argument-binding error); there is nothing to clean up.
        lock = getattr(self, 'lock', None)
        if lock is None:
            return
        with lock:
            # getattr, because an interrupt can land between assigning the lock and the used
            # flag; nothing exists yet to clean up.
            if getattr(self, 'used', False):
                return
            # getattr, because __init__ can fail before docker.from_env() assigns the client.
            # During interpreter shutdown the module globals (sys, docker) are torn down, so
            # skip the cleanup rather than risk an exception escaping from __del__. A late
            # shutdown can clear sys to None, making the check itself raise AttributeError;
            # treat that as finalizing too.
            client = getattr(self, '_client', None)
            try:
                finalizing = sys.is_finalizing()
            except AttributeError:
                finalizing = True
            if client is not None and not finalizing:
                container_id = self._container_id
                if container_id is not None:
                    try:
                        client.containers.get(container_id).remove(force=True)
                    except docker.errors.NotFound:
                        pass
                    except docker.errors.APIError as error:
                        # 409 means the removal is already in progress: the container is on its
                        # way out, the same "already handled" end state as NotFound. Any other
                        # API error is a real failure and is left for the caller to handle.
                        if error.status_code != 409:
                            raise
                client.close()
            self._container_id = None
            self.used = True

    def _check_alive(self, message: str) -> None:
        if self.used:
            raise ContainerIsolateDestroyedError(message)

    def install(self, *packages: str, token: AbstractToken = DefaultToken()) -> None:  # noqa: B008
        python = self.config.python
        # The interpreter runs inside the container, so a Path must be rendered POSIX-style
        # and quoted: it may contain spaces, and an unquoted value would be parsed by bash.
        interpreter = shlex.quote(python.as_posix() if isinstance(python, Path) else str(python))
        for package in packages:
            if not token:
                raise InterruptedInstallationError(f'The installation of package {package!r} has been cancelled.')
            install_result = self.run(f'{interpreter} -m pip install {shlex.quote(package)}', token=token)
            if install_result.killed_by_token:
                raise InterruptedInstallationError(f'The installation of package {package!r} has been cancelled.')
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
