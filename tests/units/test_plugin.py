"""Unit tests for the plugin entry point and its registration in the throng slot."""

from pathlib import Path

import pytest
from throng import throng

import throng_containers.plugin
from throng_containers.config import ConteinersConfig
from throng_containers.manager import ContainersManager


def test_plugin_is_registered_under_the_containers_name():
    assert 'containers' in throng.plugins


def test_plugin_returns_a_manager_with_the_requested_settings(tmp_path: Path):
    path = tmp_path / 'source'
    exclude = ['*.tmp']
    prepare = ['first', 'second']
    packages = ['requests']
    manager = throng_containers.plugin.containers(path, exclude, prepare, packages)
    assert isinstance(manager, ContainersManager)
    assert manager.path == path
    assert manager.exclude == exclude
    assert manager.prepare == prepare
    assert manager.packages == packages
    assert isinstance(manager.config, ConteinersConfig)


@pytest.mark.parametrize(
    ('args', 'kwargs', 'expected_path', 'expected_exclude'),
    [
        ((), {}, Path(), None),
        (('source',), {}, Path('source'), None),
        ((), {'path': 'source'}, Path('source'), None),
        (('source', ['*.tmp']), {}, Path('source'), ['*.tmp']),
        ((), {'path': 'source', 'exclude': ['*.tmp']}, Path('source'), ['*.tmp']),
        (('source', None), {}, Path('source'), None),
    ],
)
def test_plugin_forwards_call_forms(args, kwargs, expected_path, expected_exclude):
    manager = throng_containers.plugin.containers(*args, **kwargs)
    assert manager.path == expected_path
    assert manager.exclude == expected_exclude


def test_plugin_is_available_through_the_slot(tmp_path: Path):
    managers = throng(str(tmp_path))
    manager = managers['containers']
    assert isinstance(manager, ContainersManager)
    assert manager.path == tmp_path
