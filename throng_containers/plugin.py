from typing import Union, List, Optional
from pathlib import Path

from throng import throng


@throng.plugin
def containers(path: Union[str, Path] = '.', exclude: Optional[List[str]] = None, prepare: Optional[List[str]] = None, packages: Optional[List[str]] = None) -> 
