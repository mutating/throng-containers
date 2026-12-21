from typing import Union
from pathlib import Path


from skelet import Storage, Field


class ConteinersConfig(Storage):
    image: str = 'ubuntu'
    python: Union[str, Path] = 'python3'
