"""Git worktree lifecycle for teammates."""

from __future__ import annotations

import subprocess
from pathlib import Path


# Teammate worktrees always live here, relative to the main repository root.
WORKTREES_DIR = ".worktrees"


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: str | Path) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def repo_root(cwd: str | Path) -> Path:
    """Main repository root (not the current worktree), so teammates spawned from a
    teammate still land next to the primary checkout."""
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=cwd))
    if common.name == ".git":
        return common.parent
    return Path(git("rev-parse", "--show-toplevel", cwd=cwd))


def worktrees_dir(root: Path) -> Path:
    return root.resolve() / WORKTREES_DIR


def teammate_worktree_path(root: Path, team: str, role: str) -> Path:
    """The one place a teammate's worktree can be: <repo root>/.worktrees/<team>/<role>."""
    return worktrees_dir(root) / team / role


def exclude_worktrees_dir(root: Path) -> None:
    """Keep .worktrees/ out of the main checkout's `git status` (and out of `git add -A`)
    through the repository's local exclude file, which is never committed."""
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=root))
    exclude = common / "info" / "exclude"
    line = f"/{WORKTREES_DIR}/"
    text = exclude.read_text() if exclude.exists() else ""
    if line in text.splitlines():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not text or text.endswith("\n") else "\n"
    exclude.write_text(f"{text}{sep}# copilot-teammates worktrees\n{line}\n")


def _check_location(root: Path, path: Path) -> None:
    home = worktrees_dir(root)
    if home not in path.resolve().parents:
        raise GitError(f"refusing worktree at {path}: teammate worktrees must be inside {home}")


def current_branch(cwd: str | Path) -> str:
    name = git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd) if name == "HEAD" else name


def branch_exists(root: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=root
    )
    return proc.returncode == 0


def list_worktrees(root: Path) -> dict[Path, str | None]:
    """Map of worktree path -> checked-out branch (None if detached)."""
    out = git("worktree", "list", "--porcelain", cwd=root)
    result: dict[Path, str | None] = {}
    path: Path | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):]).resolve()
            result[path] = None
        elif line.startswith("branch ") and path is not None:
            result[path] = line[len("branch "):].removeprefix("refs/heads/")
    return result


def ensure_worktree(root: Path, path: Path, branch: str, base: str | None) -> tuple[Path, bool]:
    """Create (or reuse) a worktree at ``path`` on ``branch``.

    The branch is created from ``base`` (default: the main checkout's HEAD) when it
    doesn't exist. Returns (path, created).
    """
    path = path.resolve()
    _check_location(root, path)
    existing = list_worktrees(root)
    if path in existing:
        if existing[path] != branch:
            raise GitError(
                f"worktree {path} exists on branch {existing[path]!r}, expected {branch!r}"
            )
        return path, False
    for wt, br in existing.items():
        if br == branch:
            raise GitError(f"branch {branch!r} is already checked out at {wt}")
    if path.exists() and any(path.iterdir()):
        raise GitError(f"{path} exists and is not an empty directory")
    path.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists(root, branch):
        git("worktree", "add", str(path), branch, cwd=root)
    else:
        git("worktree", "add", "-b", branch, str(path), base or "HEAD", cwd=root)
    return path, True


def move_worktree(root: Path, old: Path, new: Path) -> None:
    """Move an existing worktree (from an older layout) to ``new`` inside .worktrees/."""
    _check_location(root, new)
    new.resolve().parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "move", str(old), str(new.resolve()), cwd=root)


def remove_worktree(root: Path, path: Path, force: bool = False) -> None:
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    git(*args, str(path), cwd=root)
