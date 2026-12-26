"""Settings resolution through skelet sources."""

from pathlib import Path

import pytest

from throng_containers.config import ConteinersConfig


def test_defaults_without_any_source():
    config = ConteinersConfig()
    assert config.image == 'ubuntu'
    assert config.python == 'python3'


def test_environment_overrides_fields(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('THRONG_CONTAINERS_IMAGE', 'alpine')
    monkeypatch.setenv('THRONG_CONTAINERS_PYTHON', '/usr/local/bin/python')
    config = ConteinersConfig()
    assert config.image == 'alpine'
    assert config.python == '/usr/local/bin/python'


def test_environment_python_is_accepted_as_union_field(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('THRONG_CONTAINERS_PYTHON', 'python3.12')
    config = ConteinersConfig()
    assert config.python == 'python3.12'


def test_explicit_values_take_precedence_over_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('THRONG_CONTAINERS_IMAGE', 'alpine')
    monkeypatch.setenv('THRONG_CONTAINERS_PYTHON', 'python3.12')
    config = ConteinersConfig(image='debian', python=Path('/opt/python'))
    assert config.image == 'debian'
    assert config.python == Path('/opt/python')


def test_python_path_value_is_preserved():
    config = ConteinersConfig(python=Path('/usr/bin/python'))
    assert config.python == Path('/usr/bin/python')
    assert isinstance(config.python, Path)


def test_toml_file_source_is_consulted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / 'throng_containers.toml').write_text('image = "toml-image"\n')
    monkeypatch.chdir(tmp_path)
    config = ConteinersConfig()
    assert config.image == 'toml-image'


def test_pyproject_source_is_consulted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / 'pyproject.toml').write_text('[tool.throng_containers]\nimage = "pyproject-image"\n')
    monkeypatch.chdir(tmp_path)
    config = ConteinersConfig()
    assert config.image == 'pyproject-image'


def test_environment_takes_precedence_over_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    (tmp_path / 'throng_containers.toml').write_text('image = "toml-image"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('THRONG_CONTAINERS_IMAGE', 'env-image')
    config = ConteinersConfig()
    assert config.image == 'env-image'


@pytest.mark.parametrize('field', ['image', 'python'])
def test_unknown_fields_are_rejected(field: str):
    with pytest.raises(KeyError):
        ConteinersConfig(**{field: 'x', 'nonexistent_field': 'y'})
