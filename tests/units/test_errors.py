"""The plugin error hierarchy stays compatible with throng's exception boundary."""

import pytest
from throng.errors import ThrongError

from throng_containers.errors import ContainerIsolateDestroyedError, ContainersError


def test_containers_error_is_a_throng_error():
    assert issubclass(ContainersError, ThrongError)


def test_destroyed_error_is_a_containers_error_and_a_runtime_error():
    assert issubclass(ContainerIsolateDestroyedError, ContainersError)
    assert issubclass(ContainerIsolateDestroyedError, RuntimeError)


def test_error_keeps_its_message_and_is_caught_as_throng_error():
    with pytest.raises(ThrongError) as caught:
        raise ContainerIsolateDestroyedError('destroyed')
    assert str(caught.value) == 'destroyed'
