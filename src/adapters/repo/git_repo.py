from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src.shared.utils import _normalize_git_origin, _try_run_git


@dataclass(frozen=True)
class RepoInfo:
    root: Path
    origin_normalized: str | None

    @property
    def name(self) -> str:
        return self.root.name


def _detect_repo_info(cwd: str) -> RepoInfo:
    cwd_path = Path(cwd)
    root_str = _try_run_git(["rev-parse", "--show-toplevel"], cwd=cwd_path)
    root = Path(root_str) if root_str else cwd_path

    origin = _try_run_git(["config", "--get", "remote.origin.url"], cwd=root)
    origin_normalized = _normalize_git_origin(origin) if origin else None
    return RepoInfo(root=root, origin_normalized=origin_normalized)


