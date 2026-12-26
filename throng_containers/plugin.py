from pathlib import Path
from typing import List, Optional, Union

from throng import throng

from throng_containers.manager import ContainersManager


@throng.plugin
def containers(path: Union[str, Path] = '.', exclude: Optional[List[str]] = None, prepare: Optional[List[str]] = None, packages: Optional[List[str]] = None) -> ContainersManager:
    return ContainersManager(path, exclude, prepare, packages)
