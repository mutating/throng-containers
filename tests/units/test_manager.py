"""Unit tests for the container manager."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from cantok import DefaultToken, SimpleToken

from throng_containers.config import ConteinersConfig
from throng_containers.isolate import ContainersIsolate
from throng_containers.manager import ContainersManager


@pytest.mark.parametrize('exclude', [None, [], ['cache/', '*.tmp', '!keep.tmp']])
def test_read_delegates_source_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exclude):
    expected_exclude = None if exclude is None else exclude.copy()
    manager = ContainersManager(tmp_path, exclude)
    read = Mock(return_value=b'\x00\xffstate')
    monkeypatch.setattr('throng_containers.manager.read_directory', read)
    assert manager.read() is read.return_value
    read.assert_called_once_with(tmp_path, expected_exclude)


def test_read_accepts_a_string_path(monkeypatch: pytest.MonkeyPatch):
    manager = ContainersManager('source')
    assert isinstance(manager.path, Path)
    read = Mock(return_value=b'')
    monkeypatch.setattr('throng_containers.manager.read_directory', read)
    manager.read()
    read.assert_called_once_with(Path('source'), None)


def test_manager_creates_its_own_config_by_default():
    manager = ContainersManager('.')
    assert isinstance(manager.config, ConteinersConfig)


def test_manager_accepts_an_explicit_config():
    config = ConteinersConfig(image='alpine')
    manager = ContainersManager('.', config=config)
    assert manager.config is config


def test_get_creates_an_isolate_with_the_manager_settings(monkeypatch: pytest.MonkeyPatch):
    exclude = ['*.tmp']
    config = ConteinersConfig(image='alpine')
    manager = ContainersManager('.', exclude, ['prepare me'], config=config)
    constructor = Mock(return_value=Mock(spec=ContainersIsolate))
    monkeypatch.setattr('throng_containers.manager.ContainersIsolate', constructor)
    token = SimpleToken()
    isolate = manager.get(b'state', token=token)
    assert isolate is constructor.return_value
    constructor.assert_called_once_with(b'state', exclude, config, token=token)


def test_get_installs_packages_before_using_the_isolate(monkeypatch: pytest.MonkeyPatch):
    manager = ContainersManager('.', packages=['one', 'two'])
    isolate = Mock(spec=ContainersIsolate)
    constructor = Mock(return_value=isolate)
    monkeypatch.setattr('throng_containers.manager.ContainersIsolate', constructor)
    token = SimpleToken()
    assert manager.get(b'state', token=token) is isolate
    isolate.install.assert_called_once_with('one', 'two', token=token)


def test_get_runs_prepare_commands_before_using_the_isolate(monkeypatch: pytest.MonkeyPatch):
    manager = ContainersManager('.', prepare=['first', 'second'])
    isolate = Mock(spec=ContainersIsolate)
    isolate.chain.return_value = [True, True]
    constructor = Mock(return_value=isolate)
    monkeypatch.setattr('throng_containers.manager.ContainersIsolate', constructor)
    token = SimpleToken()
    assert manager.get(b'state', token=token) is isolate
    isolate.chain.assert_called_once_with('first', 'second', exception=True, token=token)


def test_get_without_packages_or_prepare_does_not_touch_the_isolate(monkeypatch: pytest.MonkeyPatch):
    manager = ContainersManager('.')
    isolate = Mock(spec=ContainersIsolate)
    constructor = Mock(return_value=isolate)
    monkeypatch.setattr('throng_containers.manager.ContainersIsolate', constructor)
    assert manager.get(b'state') is isolate
    isolate.install.assert_not_called()
    isolate.chain.assert_not_called()
    constructor.assert_called_once()
    assert constructor.call_args.args == (b'state', None, manager.config)
    assert isinstance(constructor.call_args.kwargs['token'], DefaultToken)


def test_manager_repr_shows_the_source_path():
    assert repr(ContainersManager('source', ['*.tmp'])) == "ContainersManager('source', exclude=['*.tmp'])"
    assert repr(ContainersManager('.')) == "ContainersManager('.')"
