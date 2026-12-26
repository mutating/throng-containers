"""E2E tests for the container manager: state transfers, preparation, and pools."""

import tarfile
from io import BytesIO
from pathlib import Path
from typing import Dict

import pytest
from throng.errors import NotSuccessfulRunError

from throng_containers.manager import ContainersManager


def tar_members(state: bytes) -> Dict[str, bytes]:
    members: Dict[str, bytes] = {}
    with tarfile.open(fileobj=BytesIO(state), mode='r:') as archive:
        for member in archive.getmembers():
            extracted = archive.extractfile(member)
            if extracted is not None:
                members[member.name] = extracted.read()
    return members


def test_read_snapshots_the_source_directory(tmp_path: Path):
    (tmp_path / 'a.txt').write_bytes(b'aaa')
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'nested' / 'b.txt').write_bytes(b'bbb')
    manager = ContainersManager(tmp_path)
    assert tar_members(manager.read()) == {'a.txt': b'aaa', 'nested/b.txt': b'bbb'}


def test_read_applies_exclusions(tmp_path: Path):
    (tmp_path / 'keep.txt').write_bytes(b'keep')
    (tmp_path / 'drop.tmp').write_bytes(b'drop')
    manager = ContainersManager(tmp_path, exclude=['*.tmp'])
    assert tar_members(manager.read()) == {'keep.txt': b'keep'}


def test_scope_runs_commands_with_the_source_state(tmp_path: Path):
    (tmp_path / 'a.txt').write_bytes(b'aaa')
    manager = ContainersManager(tmp_path)
    with manager.scope() as isolate:
        result = isolate.run('cat a.txt')
        assert result.stdout == 'aaa'


def test_state_round_trip_through_the_manager(tmp_path: Path):
    (tmp_path / 'a.txt').write_bytes(b'original')
    manager = ContainersManager(tmp_path)
    with manager.scope() as isolate:
        result = isolate.run('echo modified > a.txt; echo fresh > new.txt')
        assert result.success is True
        state = isolate.read()
    with manager.scope(state=state) as second:
        result = second.run('cat a.txt new.txt')
        assert result.stdout == 'modified\nfresh\n'


def test_prepare_commands_run_before_the_command(tmp_path: Path):
    (tmp_path / 'a.txt').write_bytes(b'aaa')
    manager = ContainersManager(tmp_path, prepare=['echo prepared > prepare.txt'])
    result = manager.run('cat prepare.txt')
    assert result.stdout == 'prepared\n'


def test_manager_run_and_chain(tmp_path: Path):
    manager = ContainersManager(tmp_path)
    single = manager.run('echo single')
    assert single.stdout == 'single\n'
    results = manager.chain('echo one', 'echo two')
    assert [result.stdout for result in results] == ['one\n', 'two\n']


def test_manager_run_can_raise_on_failure(tmp_path: Path):
    manager = ContainersManager(tmp_path)
    with pytest.raises(NotSuccessfulRunError):
        manager.run('exit 1', exception=True)


def test_pool_executes_commands_in_isolates(tmp_path: Path):
    (tmp_path / 'a.txt').write_bytes(b'aaa')
    manager = ContainersManager(tmp_path)
    with manager.pool(size=2, reuse=False) as pool:
        futures = [pool.run('cat a.txt') for _ in range(4)]
        results = [future.wait() for future in futures]
    assert [result[0].stdout for result in results] == ['aaa'] * 4
