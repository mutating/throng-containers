"""E2E tests for the container isolate: real commands in real containers."""

import tarfile
import time
from io import BytesIO
from typing import Dict, List, Optional

import docker  # type: ignore[import-untyped]
import docker.errors  # type: ignore[import-untyped]
import pytest
from cantok import SimpleToken, TimeoutToken
from full_match import match
from throng.errors import CannotInstallDependencyError
from throng.extensions.directories.read import read_directory

from throng_containers.config import ConteinersConfig
from throng_containers.errors import ContainerIsolateDestroyedError
from throng_containers.isolate import WORK_DIRECTORY, ContainersIsolate
from throng_containers.results import ContainersResult


def make_isolate(state: bytes = b'', exclude: Optional[List[str]] = None, config: Optional[ConteinersConfig] = None) -> ContainersIsolate:
    return ContainersIsolate(state, exclude, config if config is not None else ConteinersConfig())


def tar_members(state: bytes) -> Dict[str, bytes]:
    members: Dict[str, bytes] = {}
    with tarfile.open(fileobj=BytesIO(state), mode='r:') as archive:
        for member in archive.getmembers():
            extracted = archive.extractfile(member)
            if extracted is not None:
                members[member.name] = extracted.read()
    return members


def test_run_executes_commands_in_the_container():
    isolate = make_isolate()
    try:
        result = isolate.run('echo hello-from-container')
        assert isinstance(result, ContainersResult)
        assert result.success is True
        assert result.returncode == 0
        assert result.stdout == 'hello-from-container\n'
        assert result.stderr == ''
        assert result.killed_by_token is False

        pwd = isolate.run('pwd')
        assert pwd.stdout == WORK_DIRECTORY + '\n'
    finally:
        isolate.kill()


def test_run_reports_exit_codes_and_both_streams():
    isolate = make_isolate()
    try:
        result = isolate.run('echo to-out; echo to-err >&2; exit 3')
        assert result.success is False
        assert result.returncode == 3
        assert result.stdout == 'to-out\n'
        assert result.stderr == 'to-err\n'
    finally:
        isolate.kill()


def test_run_handles_bash_features():
    isolate = make_isolate()
    try:
        result = isolate.run('for i in 1 2 3; do echo "item $i"; done | sort -r')
        assert result.stdout == 'item 3\nitem 2\nitem 1\n'
        chained = isolate.run('echo $((2 + 2)) && echo done')
        assert chained.stdout == '4\ndone\n'
    finally:
        isolate.kill()


def test_state_is_restored_and_changes_can_be_read_back(tmp_path):
    (tmp_path / 'a.txt').write_bytes(b'aaa')
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'nested' / 'b.txt').write_bytes(b'bbb')
    state = read_directory(tmp_path, None)
    isolate = make_isolate(state=state)
    try:
        result = isolate.run('cat a.txt nested/b.txt')
        assert result.stdout == 'aaabbb'

        write = isolate.run('echo changed > a.txt; mkdir -p fresh; echo new > fresh/c.txt')
        assert write.success is True

        members = tar_members(isolate.read())
        assert members['a.txt'] == b'changed\n'
        assert members['fresh/c.txt'] == b'new\n'
        assert members['nested/b.txt'] == b'bbb'
    finally:
        isolate.kill()


def test_read_applies_exclusions(tmp_path):
    (tmp_path / 'keep.txt').write_bytes(b'keep')
    (tmp_path / 'drop.tmp').write_bytes(b'drop')
    state = read_directory(tmp_path, None)
    isolate = make_isolate(state=state, exclude=['*.tmp'])
    try:
        members = tar_members(isolate.read())
        assert 'keep.txt' in members
        assert 'drop.tmp' not in members
    finally:
        isolate.kill()


def test_changes_persist_between_commands(tmp_path):
    (tmp_path / 'marker.txt').write_bytes(b'marked')
    state = read_directory(tmp_path, None)
    isolate = make_isolate(state=state)
    try:
        first = isolate.run('echo step1 > progress.txt')
        assert first.success is True
        second = isolate.run('cat progress.txt marker.txt')
        assert second.stdout == 'step1\nmarked'
    finally:
        isolate.kill()


def test_a_cancelled_command_is_killed_and_the_isolate_survives():
    isolate = make_isolate()
    try:
        token = TimeoutToken(0.5)
        result = isolate.run('echo started; sleep 30; echo never', token=token)
        assert result.success is False
        assert result.killed_by_token is True
        assert result.returncode == 137
        assert result.stdout == 'started\n'

        alive = isolate.run('echo still-alive')
        assert alive.success is True
        assert alive.stdout == 'still-alive\n'
    finally:
        isolate.kill()


def test_a_pre_cancelled_token_does_not_execute_anything():
    isolate = make_isolate()
    try:
        result = isolate.run('echo never', token=SimpleToken(cancelled=True))
        assert result.success is False
        assert result.killed_by_token is True
        assert result.returncode is None
    finally:
        isolate.kill()


def test_cancellation_kills_children_of_a_command_whose_name_has_a_space():
    # The process group is read from /proc/<pid>/stat after the last ") ", because the
    # command name may contain spaces; a fixed field position would misread the group and
    # leave the command's children orphaned after a "successful" cancellation.
    isolate = make_isolate()
    try:
        isolate.run('cp /bin/bash "/tmp/my sh"')
        token = TimeoutToken(0.7)
        result = isolate.run('exec "/tmp/my sh" -c \'sleep 30 & sleep 31; wait\'', token=token)
        assert result.killed_by_token is True
        time.sleep(0.5)
        check = isolate.run('ps -eo args | grep "[s]leep 3" || echo NO-ORPHANS')
        assert 'NO-ORPHANS' in check.stdout
    finally:
        isolate.kill()


def test_cancellation_kills_children_of_a_command_whose_name_has_a_newline():
    # The kernel writes the command name raw into /proc/<pid>/stat, so a newline in it
    # splits the file into lines; the group parse flattens them first, or the fallback
    # would kill only the group leader and orphan the command's children.
    isolate = make_isolate()
    try:
        isolate.run("cp /bin/bash '/tmp/my\nsh'")
        token = TimeoutToken(0.7)
        result = isolate.run("exec '/tmp/my\nsh' -c 'sleep 30 & sleep 31; wait'", token=token)
        assert result.killed_by_token is True
        time.sleep(0.5)
        check = isolate.run('ps -eo args | grep "[s]leep 3" || echo NO-ORPHANS')
        assert 'NO-ORPHANS' in check.stdout
    finally:
        isolate.kill()


def test_cancellation_kills_a_command_when_a_previous_command_wiped_tmp():
    # The kill handshake writes its marker under /tmp. If an earlier command removed /tmp,
    # the wrapper recreates it, so the marker stays writable and cancellation still kills
    # the command instead of silently reporting killed_by_token while it survives.
    isolate = make_isolate()
    try:
        isolate.run('rm -rf /tmp')
        token = TimeoutToken(0.5)
        result = isolate.run('sleep 30', token=token)
        assert result.killed_by_token is True
        assert result.returncode == 137
        time.sleep(0.5)
        check = isolate.run('ps -eo args | grep "[s]leep 3" || echo NO-ORPHANS')
        assert 'NO-ORPHANS' in check.stdout
    finally:
        isolate.kill()


def test_cancellation_kills_children_when_the_command_leader_already_exited(podman_runtime: bool):
    # A command that backgrounds a child and exits right away leaves the marker's pid dead
    # at cancel time. The process group outlives its leader, so the kill falls back to a
    # group kill and still reaps the children instead of silently no-op-ing.
    if podman_runtime:
        # Podman ends the exec stream as soon as the command's own process exits, even
        # though the backgrounded child still holds the output descriptors. The command
        # then looks finished, cancellation never fires, and the child survives - a
        # stream-lifetime difference of the runtime, not of the plugin.
        pytest.skip('Podman closes the exec stream when the command exits, so cancellation never fires for a backgrounded child')
    isolate = make_isolate()
    try:
        isolate.run('sleep 30 & echo leader-done', token=TimeoutToken(0.7))
        time.sleep(0.5)
        check = isolate.run('ps -eo args | grep "[s]leep 3" || echo NO-ORPHANS')
        assert check.stdout is not None
        assert 'NO-ORPHANS' in check.stdout
    finally:
        isolate.kill()


def test_install_reports_a_missing_interpreter():
    isolate = make_isolate()
    try:
        with pytest.raises(CannotInstallDependencyError):
            isolate.install('requests')
    finally:
        isolate.kill()


def test_destroyed_isolate_rejects_further_work():
    isolate = make_isolate()
    isolate.kill()
    with pytest.raises(ContainerIsolateDestroyedError, match=match('You cannot reuse a destroyed isolate.')):
        isolate.run('echo never')
    with pytest.raises(ContainerIsolateDestroyedError, match=match('You cannot re-read the state of a destroyed isolate.')):
        isolate.read()
    isolate.kill()


def test_kill_is_idempotent_and_removes_the_container():
    isolate = make_isolate()
    container_id = isolate._container_id
    assert container_id is not None
    isolate.kill()
    isolate.kill()
    client = docker.from_env()
    try:
        with pytest.raises(docker.errors.NotFound):
            client.containers.get(container_id)
    finally:
        client.close()


def test_isolates_are_independent():
    first = make_isolate()
    second = make_isolate()
    try:
        assert first.get_id() != second.get_id()
        first.run('echo only-first > first.txt')
        members = tar_members(second.read())
        assert 'first.txt' not in members
    finally:
        first.kill()
        second.kill()


def test_chain_runs_commands_in_order():
    isolate = make_isolate()
    try:
        results = isolate.chain('echo one', 'echo two', 'echo three')
        assert [result.stdout for result in results] == ['one\n', 'two\n', 'three\n']
    finally:
        isolate.kill()
