from dataclasses import dataclass
from typing import Optional


@dataclass
class ContainersResult:
    success: bool
    returncode: Optional[int] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    killed_by_token: bool = False
