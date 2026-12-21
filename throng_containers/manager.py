from cantok import AbstractToken, DefaultToken
from throng import AbstractManager
from throng.extensions.directories.read import read_directory

from throng_containers.isolate import ContainersIsolate


class ContainersManager(AbstractManager):
    def _get(self, state: bytes, token: AbstractToken = DefaultToken()) -> ContainersIsolate:  # noqa: B008, ARG002
        return ContainersIsolate(state, self.exclude)

    def read(self) -> bytes:
        return read_directory(self.path, self.exclude)
