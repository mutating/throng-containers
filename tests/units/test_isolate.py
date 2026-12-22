"""Unit tests for the container isolate: every Docker interaction is faked."""

import shlex
import tarfile
from io import BytesIO
from threading import Thread
from time import sleep
from typing import List, Optional, Tuple
from unittest.mock import Mock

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


# --- construction ---


def test_constructor_creates_container_and_restores_state(client: FakeClient):
    state = build_tar([('work/a.txt', 'file', b'a')])
    isolate = make_isolate(state=state)
    try:
        assert isolate.used is False
        assert isolate.exclude is None
        run_call = client.containers.run_calls[0]
        assert run_call['image'] == 'ubuntu'
        assert run_call['command'] == ['sleep', 'infinity']
        assert run_call['detach'] is True
        assert run_call['working_dir'] == WORK_DIRECTORY
        assert run_call['labels'] == {'throng-containers-isolate': isolate.get_id()}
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
        assert client.containers.run_calls[0]['image'] == 'alpine'
        assert isolate.config is config
    finally:
        isolate.kill()


def test_constructor_cleans_up_when_container_creation_fails(client: FakeClient):
    error = OSError('cannot create')
    client.containers.run_error = error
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
    assert client.containers.run_calls == []
    assert client.close_calls == 1


def test_constructor_cleans_up_when_token_is_cancelled_after_container_creation(client: FakeClient, monkeypatch: pytest.MonkeyPatch):
    token = SimpleToken()
    original_run = client.containers.run

    def cancel_during_creation(*args, **kwargs):
        container = original_run(*args, **kwargs)
        token.cancel()
        return container

    monkeypatch.setattr(client.containers, 'run', cancel_during_creation)
    with pytest.raises(CancellationError):
        make_isolate(state=b'opaque', token=token)
    assert client.api.put_archive_calls == []
    container = client.containers.containers['fake-container-1']
    assert container.remove_calls == [True]
    assert client.close_calls == 1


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
        assert cmd[2].startswith('echo $$ > /tmp/.throng-containers-')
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

        Thread(target=cancel_soon, daemon=True).start()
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

        Thread(target=cancel_soon, daemon=True).start()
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

        Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.returncode == 137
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

        Thread(target=cancel_soon, daemon=True).start()
        result = isolate.run('sleep 60', token=token)
        assert result.killed_by_token is True
        assert result.success is False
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


def test_read_of_an_empty_workdir_returns_an_empty_archive(client: FakeClient):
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


def test_kill_without_a_container_only_closes_the_client(client: FakeClient):
    isolate = make_isolate()
    isolate._container_id = None
    isolate.kill()
    assert isolate.used is True
    assert client.containers.get_calls == []
    assert client.close_calls == 1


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
