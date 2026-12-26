# skelet dynamically prepares Storage subclasses using Any in __init_subclass__.
# mypy: disallow-any-expr=False

from pathlib import Path
from typing import Dict, Union

from skelet import EnvSource, MemorySource, Storage, for_tool

_LIBRARY_NAME = 'throng_containers'


class ConteinersConfig(Storage):
    image: str = 'ubuntu'
    python: Union[str, Path] = 'python3'

    def __init__(self, **values: object) -> None:
        # skelet 0.0.21 cannot parse Union[str, Path] from strings. Parse the
        # environment field through a plain str source before normal resolution.
        environment_python = EnvSource[str](prefix=f'{_LIBRARY_NAME}_'.upper()).type_awared_get('python', str)
        overrides = MemorySource({'python': environment_python} if environment_python is not None else {})
        explicit: Dict[str, object] = values
        super().__init__(_sources=[MemorySource(explicit), overrides, *for_tool(_LIBRARY_NAME)], **values)
