from pathlib import Path
from typing import List, Optional, Union

from cantok import AbstractToken, DefaultToken
from throng import AbstractManager
from throng.extensions.directories.read import read_directory

from throng_containers.config import ConteinersConfig
from throng_containers.isolate import ContainersIsolate


class ContainersManager(AbstractManager):
    def __init__(self, path: Union[str, Path] = '.', exclude: Optional[List[str]] = None, prepare: Optional[List[str]] = None, packages: Optional[List[str]] = None, *, config: Optional[ConteinersConfig] = None) -> None:
        super().__init__(path, exclude, prepare, packages)
        self.config = config if config is not None else ConteinersConfig()

    def _get(self, state: bytes, token: AbstractToken = DefaultToken()) -> ContainersIsolate:  # noqa: B008
        return ContainersIsolate(state, self.exclude, self.config, token=token)

    def read(self) -> bytes:
        return read_directory(self.path, self.exclude)
