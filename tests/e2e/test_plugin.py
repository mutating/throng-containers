"""E2E tests for the plugin as it is discovered and used through the throng slot."""

from pathlib import Path

from throng import throng

import throng_containers.plugin  # noqa: F401  (registers the plugin in this process)
from throng_containers.manager import ContainersManager


def test_slot_provides_the_containers_manager(tmp_path: Path):
    managers = throng(str(tmp_path))
    manager = managers['containers']
    assert isinstance(manager, ContainersManager)
    assert manager.path == tmp_path

    result = manager.run('echo from-the-slot')
    assert result.stdout == 'from-the-slot\n'


def test_slot_manager_carries_exclusions_and_preparation(tmp_path: Path):
    (tmp_path / 'keep.txt').write_bytes(b'keep')
    (tmp_path / 'drop.tmp').write_bytes(b'drop')
    manager = throng(str(tmp_path), exclude=['*.tmp'], prepare=['echo prepared > prepare.txt'])['containers']
    assert manager.exclude == ['*.tmp']

    with manager.scope() as isolate:
        stdout = isolate.run('ls').stdout
        assert stdout is not None
        listing = stdout.split()
        assert 'keep.txt' in listing
        assert 'prepare.txt' in listing
        assert 'drop.tmp' not in listing
