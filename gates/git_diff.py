"""Git patch collection shared by working-tree review and harness hooks."""

import os
from pathlib import Path
import subprocess


def git_output(root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], cwd=root, input=input_bytes, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def head_or_empty_tree(root: Path) -> str:
    head = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, capture_output=True)
    if head.returncode == 0:
        return head.stdout.decode().strip()
    # An unborn branch has no commit; Git can diff against its canonical empty tree.
    if head.returncode != 1:
        raise ValueError("Unable to resolve Git HEAD")
    return git_output(root, "hash-object", "-t", "tree", "--stdin", input_bytes=b"").decode().strip()


def working_tree_diff(
    repo_root: Path, *, staged_only: bool = False, baseline: str | None = None, include_untracked: bool = True,
) -> str:
    """Compare the working tree to a revision, including nonignored untracked files by default."""
    options = ["--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/"]
    if staged_only:
        return git_output(repo_root, "diff", "--cached", *options).decode(errors="replace")
    base = baseline or head_or_empty_tree(repo_root)
    chunks = [git_output(repo_root, "diff", *options, base, "--")]
    if not include_untracked:
        return chunks[0].decode(errors="replace")
    untracked = git_output(repo_root, "ls-files", "--others", "--exclude-standard", "-z")
    for raw_path in untracked.split(b"\0"):
        if not raw_path:
            continue
        path = os.fsdecode(raw_path)
        # An embedded untracked Git repo is reported as one directory, like a submodule.
        if path.endswith("/"):
            chunks.append(f"diff --git a/{path} b/{path}\n".encode())
            continue
        proc = subprocess.run(
            ["git", "diff", "--no-index", *options, "--", os.devnull, path],
            capture_output=True, cwd=repo_root,
        )
        if proc.returncode not in (0, 1):
            raise ValueError(proc.stderr.decode(errors="replace") or f"Cannot diff untracked file {path}")
        chunks.append(proc.stdout)
    return b"".join(chunks).decode(errors="replace")
