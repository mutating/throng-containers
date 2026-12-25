"""Unit tests for the container isolate: every Docker interaction is faked."""

import shlex
import sys
import tarfile
import threading
from io import BytesIO
from pathlib import Path
from time import sleep
from typing import List, Optional, Tuple
from unittest.mock import Mock

import docker  # type: ignore[import-untyped]
import pytest
from cantok import AbstractToken, CancellationError, DefaultToken, SimpleToken
from full_match import match
from throng.abstracts.meta import Benchmarks, IsolateMeta, Resources
from throng.errors import (
    CannotInstallDependencyError,
    InterruptedChainError,
    InterruptedInstallationError,
    NotSuccessfulRunError,
)

from tests.units.conftest import FakeClient
from throng_containers.config import ConteinersConfig
from throng_containers.errors import ContainerIsolateDestroyedError
from throng_containers.isolate import WORK_DIRECTORY, ContainersIsolate
from throng_containers.results import ContainersResult


def make_isolate(state: bytes = b'', exclude: Optional[List[str]] = None, config: Optional[ConteinersConfig] = None, token: AbstractToken = DefaultToken()) -> ContainersIsolate:  # noqa: B008
    return ContainersIsolate(state, exclude, config if config is not None else ConteinersConfig(), token=token)


def build_tar(members: List[Tuple[str, str, bytes]]) -> bytes:
    """Build a tar archive; each member is (name, kind, payload) with kind in {'file', 'dir', 'sym', 'lnk', 'fifo'}."""
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        for name, kind, payload in members:
            info = tarfile.TarInfo(name)
            if kind == 'dir':
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            elif kind == 'sym':
                info.type = tarfile.SYMTYPE
                info.linkname = payload.decode('utf-8')
                archive.addfile(info)
            elif kind == 'lnk':
                info.type = tarfile.LNKTYPE
                info.linkname = payload.decode('utf-8')
                archive.addfile(info)
            elif kind == 'fifo':
                info.type = tarfile.FIFOTYPE
                archive.addfile(info)
            else:
                info.size = len(payload)
                archive.addfile(info, BytesIO(payload))
    return buffer.getvalue()


def read_tar(data: bytes) -> dict:
    result = {}
    with tarfile.open(fileobj=BytesIO(data), mode='r:') as archive:
        for member in archive.getmembers():
            extracted = archive.extractfile(member)
            result[member.name] = (member.type, extracted.read() if extracted is not None else None)
    return result


def read_tar_metadata(data: bytes) -> dict:
    """Return {name: (type, linkname)} without resolving links, so dangling targets are safe."""
    result = {}
    with tarfile.open(fileobj=BytesIO(data), mode='r:') as archive:
        for member in archive.getmembers():
            result[member.name] = (member.type, member.linkname)
    return result


# --- construction ---


def test_constructor_creates_container_and_restores_state(client: FakeClient):
    state = build_tar([('work/a.txt', 'file', b'a')])
    isolate = make_isolate(state=state)
    try:
        assert isolate.used is False
        assert isolate.exclude is None
        create_call = client.containers.create_calls[0]
        assert create_call['image'] == 'ubuntu'
        assert create_call['command'] == ['sleep', 'infinity']
        assert create_call['working_dir'] == WORK_DIRECTORY
        assert create_call['labels'] == {'throng-containers-isolate': isolate.get_id()}
        assert create_call['init'] is True
        assert client.api.put_archive_calls == [(isolate._container_id, WORK_DIRECTORY, state)]
    finally:
        isolate.kill()


def test_constructor_skips_put_archive_for_empty_state(client: FakeClient):
    isolate = make_isolate(state=b'')
    try:
        assert client.api.put_archive_calls == []
    finally:
        isolate.kill()


def test_constructor_respects_custom_config(client: FakeClient):
    config = ConteinersConfig(image='alpine', python='/opt/python')
    isolate = make_isolate(config=config)
    try:
        assert client.containers.create_calls[0]['image'] == 'alpine'
        assert isolate.config is config
    finally:
        isolate.kill()


def test_constructor_cleans_up_when_container_creation_fails(client: FakeClient):
    error = OSError('cannot create')
    client.containers.create_error = error
    with pytest.raises(OSError, match='cannot create') as caught:
        make_isolate()
    assert caught.value is error
    assert client.close_calls == 1


def test_constructor_cleans_up_when_state_restore_fails(client: FakeClient):
    error = OSError('cannot restore')
    client.api.put_archive_error = error
    with pytest.raises(OSError, match='cannot restore') as caught:
        make_isolate(state=b'opaque state')
    assert caught.value is error
    container = client.containers.containers['fake-container-1']
    assert container.remove_calls == [True]
    assert client.close_calls == 1


def test_constructor_refuses_a_cancelled_token_before_creating_anything(client: FakeClient):
    with pytest.raises(CancellationError):
        make_isolate(token=SimpleToken(cancelled=True))
    assert client.containers.create_calls == []
    assert client.close_calls == 1


def test_constructor_cleans_up_when_token_is_cancelled_after_container_creation(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    token = SimpleToken()
    original_create = client.containers.create

    def cancel_during_creation(*args, **kwargs):
        container = original_create(*args, **kwargs)
        token.cancel()
        return container

    monkeypatch.setattr(client.containers, 'create', cancel_during_creation)
    with pytest.raises(CancellationError):
        make_isolate(state=b'opaque', token=token)
    assert client.api.put_archive_calls == []
    container = client.containers.containers['fake-container-1']
    assert container.remove_calls == [True]
    assert client.close_calls == 1


def test_constructor_cleans_up_when_the_container_fails_to_start(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    # The id is recorded right after create() and before start(); if start() fails the
    # container is still removed by the cleanup instead of being orphaned.
    error = docker.errors.APIError('start failed after create')
    original_create = client.containers.create

    def create_with_failing_start(*args, **kwargs):
        container = original_create(*args, **kwargs)
        container.start_error = error
        return container

    monkeypatch.setattr(client.containers, 'create', create_with_failing_start)
    with pytest.raises(docker.errors.APIError) as caught:
        make_isolate()
    assert caught.value is error
    container = client.containers.containers['fake-container-1']
    assert container.remove_calls == [True]
    assert client.close_calls == 1


def test_constructor_pulls_a_missing_image_before_creating(client: FakeClient):
    # containers.create() does not auto-pull a missing image the way containers.run() did;
    # the plugin pulls it once and retries the create.
    client.containers.image_not_found_once = True
    isolate = make_isolate()
    try:
        assert client.images.pull_calls == ['ubuntu']
        assert len(client.containers.create_calls) == 2
        assert isolate.used is False
    finally:
        isolate.kill()


def test_isolates_have_unique_ids():
    first = make_isolate()
    second = make_isolate()
    try:
        assert first.get_id() != second.get_id()
        assert first.get_id() == first.meta.id
    finally:
        first.kill()
        second.kill()


# --- running commands ---


def test_run_wraps_the_command_with_a_pid_marker(client: FakeClient):
    isolate = make_isolate()
    command = 'echo hi && echo bye'
    try:
        client.api.on_stream_start = lambda stream: stream.finish()
        result = isolate.run(command)
        assert isinstance(result, ContainersResult)
        assert result.success is True
        assert result.returncode == 0
        create_call = client.api.exec_create_calls[0]
        assert create_call['workdir'] == WORK_DIRECTORY
        cmd = create_call['cmd']
        assert cmd[0] == 'bash'
        assert cmd[1] == '-c'
        assert cmd[2].startswith('mkdir -p /tmp 2>/dev/null; echo $$ > /tmp/.throng-containers-')
        assert '.pid; exec bash -c ' in cmd[2]
        assert cmd[2].endswith(shlex.quote(command))
        assert client.api.exec_start_calls[0] == {'exec_id': 'fake-exec-1', 'stream': True, 'demux': True, 'detach': False}
    finally:
        isolate.kill()


def test_run_quotes_commands_with_special_characters(client: FakeClient):
    isolate = make_isolate()
    command = "echo 'hello world' && echo done"
    try:
        client.api.on_stream_start = lambda stream: stream.finish()
        isolate.run(command)
        cmd = client.api.exec_create_calls[0]['cmd'][2]
        assert cmd.endswith('exec bash -c ' + shlex.quote(command))
    finally:
        isolate.kill()


def test_run_collects_stdout_and_stderr_separately(client: FakeClient):
    isolate = make_isolate()
    try:
        def script(stream):
            stream.push(b'out1', None)
            stream.push(None, b'err1')
            stream.push(b'out2', b'err2')
            stream.finish()

        client.api.on_stream_start = script
        result = isolate.run('command')
        assert result.stdout == 'out1out2'
        assert result.stderr == 'err1err2'
        assert result.success is True
        assert result.killed_by_token is False
    finally:
        isolate.kill()


def test_run_reports_a_non_zero_exit_code(client: FakeClient):
    isolate = make_isolate()
    try:
        client.api.default_exit_code = 3
        client.api.on_stream_start = lambda stream: stream.finish()
        result = isolate.run('false')
        assert result.success is False
        assert result.returncode == 3
    finally:
        isolate.kill()


def test_run_raises_not_successful_run_error_when_asked(client: FakeClient):
    isolate = make_isolate()
    try:
        client.api.default_exit_code = 2
        client.api.on_stream_start = lambda stream: stream.finish()
        with pytest.raises(NotSuccessfulRunError) as caught:
            isolate.run('false', exception=True)
        assert caught.value.result.returncode == 2
    finally:
        isolate.kill()


def test_run_with_a_cancelled_token_does_not_execute_anything(client: FakeClient):
    isolate = make_isolate()
    try:
        result = isolate.run('echo never', token=SimpleToken(cancelled=True))
        assert result == ContainersResult(success=False, killed_by_token=True)
        assert client.api.exec_create_calls == []
        assert client.api.exec_start_calls == []
    finally:
        isolate.kill()


def test_run_kills_the_command_when_the_token_is_cancelled(client: FakeClient):
    isolate = make_isolate()
    try:
        token = SimpleToken()
        client.api.default_exit_code = 137
        client.api.on_stream_start = lambda stream: stream.push(b'started\n')

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('echo started; sleep 60', token=token)
        assert result.success is False
        assert result.returncode == 137
        assert result.killed_by_token is True
        assert result.stdout == 'started\n'
        kill_calls = [call for call in client.api.exec_start_calls if call['detach'] is True]
        assert len(kill_calls) == 1
        kill_cmd = client.api.exec_create_calls[1]['cmd'][2]
        assert 'kill -9' in kill_cmd
        stream = client.api.streams['fake-exec-1']
        assert stream.close_calls >= 1
    finally:
        isolate.kill()


def test_run_stays_usable_after_a_cancelled_command(client: FakeClient):
    isolate = make_isolate()
    try:
        token = SimpleToken()
        client.api.default_exit_code = 137
        client.api.on_stream_start = lambda stream: stream.push(b'partial')

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        isolate.run('sleep 60', token=token)
        client.api.default_exit_code = 0
        def push_and_finish(stream):
            stream.push(b'alive\n')
            stream.finish()

        client.api.on_stream_start = push_and_finish
        result = isolate.run('echo alive')
        assert result.success is True
        assert result.stdout == 'alive\n'
        assert isolate.used is False
    finally:
        isolate.kill()


def test_run_survives_failures_during_cancellation(client: FakeClient):
    isolate = make_isolate()
    try:
        token = SimpleToken()
        client.api.default_exit_code = 137

        def break_follow_up_calls(stream):
            stream.push(b'partial')
            stream.close_error = OSError('socket is not connected')
            client.api.exec_create_error = OSError('cannot create exec')

        client.api.on_stream_start = break_follow_up_calls

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.returncode == 137
    finally:
        isolate.kill()


def test_run_survives_a_close_failure_over_ssh(client: FakeClient):
    # docker-py raises DockerException (not OSError) when closing a cancellable stream over
    # an SSH transport; the cancellation contract must still hold.
    isolate = make_isolate()
    try:
        token = SimpleToken()
        client.api.default_exit_code = 137

        def break_follow_up_calls(stream):
            stream.push(b'partial')
            stream.close_error = docker.errors.DockerException('Cancellable streams not supported for the SSH protocol')
            client.api.exec_create_error = OSError('cannot create exec')

        client.api.on_stream_start = break_follow_up_calls

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.returncode == 137
    finally:
        isolate.kill()


def test_run_returns_when_the_reader_stays_blocked_after_a_failed_close(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    # Over an SSH transport, close() raises before shutting the socket down, so the reader
    # stays blocked; the bounded join must let run() return instead of waiting forever.
    # The reader thread is therefore still alive when run() returns.
    isolate = make_isolate()
    try:
        monkeypatch.setattr('throng_containers.isolate._EXIT_TIMEOUT', 0.1)
        token = SimpleToken()
        client.api.default_exit_code = 137

        def block_and_break_close(stream):
            stream.close_error = docker.errors.DockerException('Cancellable streams not supported for the SSH protocol')
            stream.close_unblocks = False

        client.api.on_stream_start = block_and_break_close

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.returncode == 137
        assert any(thread.name == f'throng-containers-{isolate.id}' and thread.is_alive() for thread in threading.enumerate())
    finally:
        isolate.kill()


def test_run_survives_a_transport_that_errors_on_a_second_close(client: FakeClient):
    # On Windows/npipe, closing an already-closed socket raises a RuntimeError (neither an
    # OSError nor a DockerException). The cancel path closes the stream exactly once, so the
    # cancellation contract holds instead of the error escaping run().
    isolate = make_isolate()
    try:
        token = SimpleToken()
        client.api.default_exit_code = 137

        def npipe_style(stream):
            stream.push(b'partial')
            stream.second_close_error = RuntimeError('Can not reuse socket after connection was closed.')

        client.api.on_stream_start = npipe_style

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.returncode == 137
        assert client.api.streams['fake-exec-1'].close_calls == 1
    finally:
        isolate.kill()


def test_run_propagates_a_stream_error_when_not_cancelled(client: FakeClient):
    isolate = make_isolate()
    try:
        error = OSError('stream broken')
        client.api.on_stream_start = lambda stream: stream.fail(error)
        with pytest.raises(OSError, match='stream broken') as caught:
            isolate.run('command')
        assert caught.value is error
    finally:
        isolate.kill()


def test_run_propagates_an_exec_start_error(client: FakeClient):
    # exec_start failing (before the reader starts) propagates instead of being swallowed.
    isolate = make_isolate()
    try:
        error = OSError('exec start failed')
        client.api.exec_start_error = error
        with pytest.raises(OSError, match='exec start failed') as caught:
            isolate.run('command')
        assert caught.value is error
    finally:
        isolate.kill()


def test_run_propagates_an_exec_inspect_error(client: FakeClient):
    # exec_inspect failing inside _wait_for_exit propagates instead of being swallowed.
    isolate = make_isolate()
    try:
        client.api.on_stream_start = lambda stream: stream.finish()
        error = OSError('inspect failed')
        client.api.exec_inspect_error = error
        with pytest.raises(OSError, match='inspect failed') as caught:
            isolate.run('command')
        assert caught.value is error
    finally:
        isolate.kill()


def test_run_swallows_a_stream_error_when_cancelled(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        token = SimpleToken()
        client.api.default_exit_code = 137
        client.api.on_stream_start = lambda stream: stream.push(b'partial')
        error = OSError('stream broken')

        def kill_and_fail(isolate_self, marker):
            # Simulate the stream breaking at the same moment the token is cancelled.
            if isolate_self is isolate and marker:
                for stream in client.api.streams.values():
                    stream.fail(error)

        monkeypatch.setattr(ContainersIsolate, '_kill_command', kill_and_fail)

        def cancel_soon():
            sleep(0.05)
            token.cancel()

        threading.Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.success is False
    finally:
        isolate.kill()


def test_run_closes_the_stream_on_keyboard_interrupt(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    # A bare Ctrl-C raises KeyboardInterrupt inside the poll loop. The finally block must
    # close the stream (unblocking the reader) before joining it, or the interrupt would hang
    # until the still-running command finished on its own.
    isolate = make_isolate()
    try:
        # With no on_stream_start hook the fake stream stays empty, so the reader blocks
        # and the poll loop reaches the patched sleep that raises the interrupt.
        def interrupt(_interval):
            raise KeyboardInterrupt

        monkeypatch.setattr('throng_containers.isolate.sleep', interrupt)
        with pytest.raises(KeyboardInterrupt):
            isolate.run('sleep 60')
        assert client.api.streams['fake-exec-1'].closed is True
    finally:
        isolate.kill()


def test_the_keyboard_interrupt_survives_a_failing_stream_close(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    # If closing the stream fails (for example over an SSH transport), the interrupt must
    # still propagate as a KeyboardInterrupt, not be replaced by the close failure.
    isolate = make_isolate()
    try:
        def fail_close(stream):
            stream.close_error = docker.errors.DockerException('Cancellable streams not supported for the SSH protocol')

        client.api.on_stream_start = fail_close

        def interrupt(_interval):
            raise KeyboardInterrupt

        monkeypatch.setattr('throng_containers.isolate.sleep', interrupt)
        with pytest.raises(KeyboardInterrupt):
            isolate.run('sleep 60')
        assert client.api.streams['fake-exec-1'].closed is True
    finally:
        isolate.kill()


def test_run_waits_for_the_exit_code_to_become_visible(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        client.api.default_running = True
        client.api.on_stream_start = lambda stream: stream.finish()
        inspect_count = 0
        original_inspect = client.api.exec_inspect

        def flip_after_first_call(exec_id: str):
            nonlocal inspect_count
            inspect_count += 1
            if inspect_count > 1:
                client.api.executions[exec_id] = {'Running': False, 'ExitCode': 0}
            return original_inspect(exec_id)

        monkeypatch.setattr(client.api, 'exec_inspect', flip_after_first_call)
        monkeypatch.setattr('throng_containers.isolate._EXIT_POLL_INTERVAL', 0.01)
        result = isolate.run('command')
        assert result.success is True
        assert inspect_count >= 2
    finally:
        isolate.kill()


def test_run_reports_a_failure_when_the_exit_code_never_becomes_visible(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        client.api.default_running = True
        client.api.default_exit_code = None
        client.api.on_stream_start = lambda stream: stream.finish()
        monkeypatch.setattr('throng_containers.isolate._EXIT_TIMEOUT', 0.05)
        monkeypatch.setattr('throng_containers.isolate._EXIT_POLL_INTERVAL', 0.01)
        result = isolate.run('command')
        assert result.success is False
        assert result.returncode is None
    finally:
        isolate.kill()


def test_chain_runs_commands_in_order(client: FakeClient):
    isolate = make_isolate()
    try:
        client.api.on_stream_start = lambda stream: stream.finish()
        results = isolate.chain('first', 'second')
        assert [result.success for result in results] == [True, True]
        assert len(client.api.exec_create_calls) == 2
    finally:
        isolate.kill()


def test_chain_stops_after_token_cancellation(client: FakeClient):
    isolate = make_isolate()
    try:
        with pytest.raises(InterruptedChainError) as caught:
            isolate.chain('first', 'second', token=SimpleToken(cancelled=True), exception=True)
        assert 'first' in str(caught.value)
        assert client.api.exec_create_calls == []
    finally:
        isolate.kill()


def test_destroyed_isolate_refuses_to_run(client: FakeClient):
    isolate = make_isolate()
    isolate.kill()
    with pytest.raises(ContainerIsolateDestroyedError, match=match('You cannot reuse a destroyed isolate.')):
        isolate.run('command')
    assert client.api.exec_create_calls == []


# --- reading the state ---


def test_read_returns_a_filtered_archive(client: FakeClient):
    isolate = make_isolate(exclude=['*.tmp', '!keep.tmp', 'cache/'])
    try:
        archive = build_tar([
            ('work', 'dir', b''),
            ('work/keep.txt', 'file', b'keep'),
            ('work/drop.tmp', 'file', b'drop'),
            ('work/keep.tmp', 'file', b'kept'),
            ('work/cache/inside.txt', 'file', b'cache'),
            ('work/link', 'sym', b'keep.txt'),
            ('work/hard', 'lnk', b'keep.txt'),
            ('work/fifo', 'fifo', b''),
        ])
        client.api.archive_chunks = [archive[:10], archive[10:]]
        state = isolate.read()
        members = read_tar(state)
        assert set(members) == {'keep.txt', 'keep.tmp', 'link', 'hard'}
        assert members['keep.txt'] == (tarfile.REGTYPE, b'keep')
        assert members['link'][0] == tarfile.SYMTYPE
        assert members['hard'][0] == tarfile.LNKTYPE
        assert client.api.get_archive_calls == [(isolate._container_id, WORK_DIRECTORY)]
    finally:
        isolate.kill()


def test_read_without_exclusions_keeps_all_files(client: FakeClient):
    isolate = make_isolate(exclude=None)
    try:
        archive = build_tar([('work', 'dir', b''), ('work/a.txt', 'file', b'a'), ('work/nested/b.txt', 'file', b'b')])
        client.api.archive_chunks = [archive]
        assert set(read_tar(isolate.read())) == {'a.txt', 'nested/b.txt'}
    finally:
        isolate.kill()


def test_read_preserves_links_with_targets_absent_from_the_archive(client: FakeClient):
    # Absolute and dangling symlinks have no member to resolve to; a hardlink points at an
    # archive-internal name that must lose the prefix. None of these may raise while reading.
    isolate = make_isolate()
    try:
        archive = build_tar([
            ('work', 'dir', b''),
            ('work/file.txt', 'file', b'data'),
            ('work/abs', 'sym', b'/etc/hosts'),
            ('work/dangling', 'sym', b'nowhere'),
            ('work/hard-reg.bin', 'file', b'abc'),
            ('work/hard-lnk.bin', 'lnk', b'work/hard-reg.bin'),
        ])
        client.api.archive_chunks = [archive]
        assert read_tar_metadata(isolate.read()) == {
            'file.txt': (tarfile.REGTYPE, ''),
            'abs': (tarfile.SYMTYPE, '/etc/hosts'),
            'dangling': (tarfile.SYMTYPE, 'nowhere'),
            'hard-reg.bin': (tarfile.REGTYPE, ''),
            'hard-lnk.bin': (tarfile.LNKTYPE, 'hard-reg.bin'),
        }
    finally:
        isolate.kill()


def test_read_drops_a_hardlink_whose_target_is_excluded(client: FakeClient):
    # A hardlink whose target member is excluded would be left dangling, and docker's
    # put_archive rejects the whole archive; such a hardlink must be dropped as well.
    isolate = make_isolate(exclude=['a.txt'])
    try:
        archive = build_tar([
            ('work', 'dir', b''),
            ('work/a.txt', 'file', b'data'),
            ('work/hard', 'lnk', b'work/a.txt'),
            ('work/keep.txt', 'file', b'keep'),
            ('work/keep-link', 'lnk', b'work/keep.txt'),
        ])
        client.api.archive_chunks = [archive]
        assert read_tar_metadata(isolate.read()) == {
            'keep.txt': (tarfile.REGTYPE, ''),
            'keep-link': (tarfile.LNKTYPE, 'keep.txt'),
        }
    finally:
        isolate.kill()


def test_read_drops_a_hardlink_whose_target_is_a_special_file(client: FakeClient):
    # A hardlink whose target is a special file (dropped by the filter, like an excluded
    # target) would be left dangling and fail the whole restore, so it must be dropped too.
    isolate = make_isolate()
    try:
        archive = build_tar([
            ('work', 'dir', b''),
            ('work/pipe', 'fifo', b''),
            ('work/hard', 'lnk', b'work/pipe'),
            ('work/keep.txt', 'file', b'keep'),
        ])
        client.api.archive_chunks = [archive]
        assert read_tar_metadata(isolate.read()) == {
            'keep.txt': (tarfile.REGTYPE, ''),
        }
    finally:
        isolate.kill()


def test_read_strips_the_prefix_from_non_ascii_names(client: FakeClient):
    # Non-ASCII names are stored as PAX records; a rename leaving a stale pax "path" behind
    # would keep the prefix and make a re-restore nest the file under /work/work/.
    isolate = make_isolate()
    try:
        archive = build_tar([('work', 'dir', b''), ('work/plain.txt', 'file', b'p'), ('work/данные.txt', 'file', b'd')])
        client.api.archive_chunks = [archive]
        assert set(read_tar_metadata(isolate.read())) == {'plain.txt', 'данные.txt'}
    finally:
        isolate.kill()


def test_read_of_an_empty_workdir_returns_an_empty_archive(client: FakeClient):
    # A real engine returns an archive holding the work/ directory entry even when /work
    # is empty; _filter_state drops the directory, leaving an archive without members.
    isolate = make_isolate()
    try:
        client.api.archive_chunks = [build_tar([('work', 'dir', b'')])]
        assert set(read_tar_metadata(isolate.read())) == set()
    finally:
        isolate.kill()


def test_read_of_an_empty_stream_returns_it_unchanged(client: FakeClient):
    isolate = make_isolate()
    try:
        client.api.archive_chunks = [b'']
        assert isolate.read() == b''
    finally:
        isolate.kill()


def test_read_keeps_members_outside_the_work_prefix(client: FakeClient):
    isolate = make_isolate()
    try:
        archive = build_tar([('work/a.txt', 'file', b'a'), ('strange.txt', 'file', b's')])
        client.api.archive_chunks = [archive]
        assert set(read_tar(isolate.read())) == {'a.txt', 'strange.txt'}
    finally:
        isolate.kill()


def test_read_propagates_archive_errors(client: FakeClient):
    isolate = make_isolate()
    try:
        error = OSError('archive broken')
        client.api.get_archive_error = error
        with pytest.raises(OSError, match='archive broken') as caught:
            isolate.read()
        assert caught.value is error
    finally:
        isolate.kill()


def test_destroyed_isolate_refuses_to_read(client: FakeClient):
    isolate = make_isolate()
    isolate.kill()
    with pytest.raises(ContainerIsolateDestroyedError, match=match('You cannot re-read the state of a destroyed isolate.')):
        isolate.read()
    assert client.api.get_archive_calls == []


# --- destroying isolates ---


def test_kill_removes_the_container_and_closes_the_client(client: FakeClient):
    isolate = make_isolate()
    container_id = isolate._container_id
    assert container_id is not None
    isolate.kill()
    assert isolate.used is True
    assert isolate._container_id is None
    assert client.containers.get_calls == [container_id]
    assert client.containers.containers[container_id].remove_calls == [True]
    assert client.close_calls == 1


def test_kill_is_idempotent(client: FakeClient):
    isolate = make_isolate()
    isolate.kill()
    isolate.kill()
    isolate.__del__()
    assert client.close_calls == 1
    assert len(client.containers.get_calls) == 1


def test_kill_tolerates_an_already_removed_container(client: FakeClient):
    isolate = make_isolate()
    container_id = isolate._container_id
    assert container_id is not None
    del client.containers.containers[container_id]
    isolate.kill()
    assert isolate.used is True
    assert client.close_calls == 1


def test_kill_reports_and_retries_removal_failures(client: FakeClient):
    isolate = make_isolate()
    container_id = isolate._container_id
    assert container_id is not None
    container = client.containers.containers[container_id]
    error = OSError('cannot remove')
    container.remove_error = error
    with pytest.raises(OSError, match='cannot remove') as caught:
        isolate.kill()
    assert caught.value is error
    assert isolate.used is False
    assert client.close_calls == 0
    container.remove_error = None
    isolate.kill()
    assert isolate.used is True
    assert client.close_calls == 1
    assert container.remove_calls == [True, True]


def test_kill_propagates_an_unexpected_container_get_error(client: FakeClient):
    # kill() tolerates NotFound and a 409, but any other get() error is a real failure.
    isolate = make_isolate()
    error = OSError('get failed')
    client.containers.get_error = error
    with pytest.raises(OSError, match='get failed') as caught:
        isolate.kill()
    assert caught.value is error
    assert isolate.used is False
    # Clear the error and kill cleanly so the isolate's eventual __del__ -> kill() does not
    # re-raise (which would surface as an "Exception ignored in __del__" warning at GC time).
    client.containers.get_error = None
    isolate.kill()
    assert isolate.used is True


def test_kill_propagates_a_client_close_error(client: FakeClient):
    # A failing client.close() propagates; the isolate is not marked used, so a retry can run.
    isolate = make_isolate()
    error = OSError('close failed')
    client.close_error = error
    with pytest.raises(OSError, match='close failed') as caught:
        isolate.kill()
    assert caught.value is error
    assert isolate.used is False
    # Clear the error and kill cleanly so the isolate's eventual __del__ -> kill() does not
    # re-raise (which would surface as an "Exception ignored in __del__" warning at GC time).
    client.close_error = None
    isolate.kill()
    assert isolate.used is True


def test_kill_tolerates_a_removal_already_in_progress(client: FakeClient):
    # A 409 means another actor is already removing the container (for example the README's
    # leaked-container cleanup loop racing the isolate); that is the desired end state, so
    # kill() treats it like NotFound instead of raising.
    isolate = make_isolate()
    container_id = isolate._container_id
    assert container_id is not None
    container = client.containers.containers[container_id]
    container.remove_error = docker.errors.APIError('conflict', response=Mock(status_code=409))
    isolate.kill()
    assert isolate.used is True
    assert client.close_calls == 1


def test_kill_propagates_a_removal_error_that_is_not_a_conflict(client: FakeClient):
    isolate = make_isolate()
    container_id = isolate._container_id
    assert container_id is not None
    container = client.containers.containers[container_id]
    error = docker.errors.APIError('server error', response=Mock(status_code=500))
    container.remove_error = error
    with pytest.raises(docker.errors.APIError) as caught:
        isolate.kill()
    assert caught.value is error
    assert isolate.used is False
    # Clear the error and kill cleanly so the isolate's eventual __del__ -> kill() does not
    # re-raise (which would surface as an "Exception ignored in __del__" warning at GC time).
    container.remove_error = None
    isolate.kill()
    assert isolate.used is True


def test_kill_without_a_container_only_closes_the_client(client: FakeClient):
    isolate = make_isolate()
    isolate._container_id = None
    isolate.kill()
    assert isolate.used is True
    assert client.containers.get_calls == []
    assert client.close_calls == 1


def test_a_client_that_cannot_be_created_does_not_break_destruction(monkeypatch: pytest.MonkeyPatch):
    def broken_from_env():
        raise docker.errors.DockerException('daemon unreachable')

    monkeypatch.setattr(docker, 'from_env', broken_from_env)
    with pytest.raises(docker.errors.DockerException, match='daemon unreachable'):
        make_isolate()


def test_kill_skips_docker_cleanup_during_interpreter_shutdown(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    # The docker module is torn down during interpreter shutdown; cleanup is skipped there
    # rather than risking an exception escaping from __del__.
    isolate = make_isolate()
    monkeypatch.setattr(sys, 'is_finalizing', lambda: True)
    isolate.kill()
    assert isolate.used is True
    assert client.containers.get_calls == []
    assert client.close_calls == 0


def test_kill_skips_cleanup_when_the_shutdown_check_itself_fails(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    # Late in interpreter shutdown the sys module global can be cleared to None, so the
    # is_finalizing() check itself raises; kill() must treat that as finalizing (skip the
    # cleanup) instead of letting the error escape from __del__.
    isolate = make_isolate()
    monkeypatch.setattr('throng_containers.isolate.sys', None)
    isolate.kill()
    assert isolate.used is True
    assert client.containers.get_calls == []
    assert client.close_calls == 0


def test_kill_tolerates_an_isolate_that_was_never_initialized():
    # __init__ can fail before assigning the lock (for example, an argument-binding error);
    # __del__ then calls kill() on a bare object, which must not raise.
    isolate = ContainersIsolate.__new__(ContainersIsolate)
    assert isolate.kill() is None


def test_kill_tolerates_an_isolate_interrupted_mid_construction():
    # An interrupt can land between assigning the lock and the used flag; __del__ then calls
    # kill() on an object with a lock but no used flag, which must not raise.
    isolate = ContainersIsolate.__new__(ContainersIsolate)
    isolate.lock = threading.Lock()
    assert isolate.kill() is None
    assert isolate.used is True


# --- installing packages ---


def test_install_without_packages_does_nothing(monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        run = Mock()
        monkeypatch.setattr(isolate, 'run', run)
        isolate.install()
        run.assert_not_called()
    finally:
        isolate.kill()


def test_install_preserves_package_order_and_quotes_packages(monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate(config=ConteinersConfig(python='python3.12'))
    try:
        run = Mock(return_value=ContainersResult(True, 0))
        monkeypatch.setattr(isolate, 'run', run)
        isolate.install('one', 'my package', 'two==1.0')
        commands = [entry.args[0] for entry in run.call_args_list]
        assert commands == ['python3.12 -m pip install one', "python3.12 -m pip install 'my package'", 'python3.12 -m pip install two==1.0']
        token = run.call_args_list[0].kwargs['token']
        assert all(entry.kwargs['token'] is token for entry in run.call_args_list)
    finally:
        isolate.kill()


@pytest.mark.parametrize('position', [0, 1])
def test_install_stops_at_a_cancelled_token(client: FakeClient, position: int):
    isolate = make_isolate()
    try:
        token = SimpleToken(cancelled=position == 0)
        if position == 1:
            # Cancel the token right after the first package's command finishes.
            cancelled = False

            def cancel_after_first_command(stream):
                nonlocal cancelled
                stream.finish()
                if not cancelled:
                    cancelled = True
                    token.cancel()

            client.api.on_stream_start = cancel_after_first_command
        skipped = 'first' if position == 0 else 'second'
        with pytest.raises(InterruptedInstallationError, match=match(f'The installation of package {skipped!r} has been cancelled.')):
            isolate.install('first', 'second', token=token)
        commands = [str(create_call['cmd']) for create_call in client.api.exec_create_calls]
        assert any('first' in command for command in commands) == (position == 1)
        assert not any('second' in command for command in commands)
    finally:
        isolate.kill()


def test_install_reports_a_failed_package(monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        failure = ContainersResult(False, 1, None, 'no matching distribution')
        run = Mock(return_value=failure)
        monkeypatch.setattr(isolate, 'run', run)
        with pytest.raises(CannotInstallDependencyError) as caught:
            isolate.install('broken')
        assert caught.value.result is failure
        assert "installation of package 'broken' failed" in str(caught.value)
    finally:
        isolate.kill()


def test_install_raises_interrupted_when_a_package_command_is_cancelled(monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        # A command killed by the token reports success=False; the cancellation must be
        # classified as an interruption, not as a broken package.
        killed = ContainersResult(False, 137, None, None, True)
        run = Mock(return_value=killed)
        monkeypatch.setattr(isolate, 'run', run)
        with pytest.raises(InterruptedInstallationError, match=match("The installation of package 'mypkg' has been cancelled.")):
            isolate.install('mypkg')
        run.assert_called_once()
    finally:
        isolate.kill()


def test_install_quotes_a_python_path_containing_spaces(monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate(config=ConteinersConfig(python=Path('/opt/my python')))
    try:
        run = Mock(return_value=ContainersResult(True, 0))
        monkeypatch.setattr(isolate, 'run', run)
        isolate.install('six')
        assert run.call_args.args[0] == "'/opt/my python' -m pip install six"
    finally:
        isolate.kill()


def test_install_propagates_execution_exceptions(monkeypatch: pytest.MonkeyPatch):
    isolate = make_isolate()
    try:
        error = OSError('install exploded')
        run = Mock(side_effect=error)
        monkeypatch.setattr(isolate, 'run', run)
        with pytest.raises(OSError, match='install exploded') as caught:
            isolate.install('one', 'two')
        assert caught.value is error
        assert run.call_count == 1
    finally:
        isolate.kill()


# --- metadata ---


def test_metadata_describes_a_shared_internet_connected_isolate():
    isolate = make_isolate()
    try:
        assert isolate.get_benchmarks() == Benchmarks(None, None)
        assert isolate.get_resources_description().shared is True
        assert isolate.meta == IsolateMeta(
            id=isolate.get_id(),
            resources=Resources(
                benchmarks=Benchmarks(None, None),
                shared=True,
                shared_with=None,
                internet=True,
            ),
        )
    finally:
        isolate.kill()
