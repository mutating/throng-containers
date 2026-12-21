from pathlib import Path
from typing import Union

from skelet import Storage


class ConteinersConfig(Storage):
    image: str = 'ubuntu'
    python: Union[str, Path] = 'python3'
