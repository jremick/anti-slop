"""Git patch collection shared by working-tree review and harness hooks."""

import codecs
import os
import re
from pathlib import Path
import subprocess
import sys


# Source remains reviewable even when the repository labels it binary.
PATCH_OPTIONS = ("--no-color", "--text", "--no-ext-diff", "--no-textconv", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/")


def git_output(root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], cwd=root, input=input_bytes, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


# Only known binary asset formats qualify. A source file, an SVG or a text
# file with a misleading asset extension must still supply reviewable lines.
_BINARY_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".gif": (b"GIF87a", b"GIF89a"), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",),
    ".bmp": (b"BM",), ".ico": (b"\0\0\x01\0",), ".pdf": (b"%PDF-",),
    ".zip": (b"PK\x03\x04", b"PK\x05\x06"), ".gz": (b"\x1f\x8b\x08",),
    ".woff": (b"wOFF",), ".woff2": (b"wOF2",), ".wasm": (b"\0asm",),
}


def _asset_side(root: Path, raw_name: bytes, oid: bytes) -> bool:
    name = raw_name.split(b"\t", 1)[0]
    if name == b"/dev/null":
        return True
    if name.startswith(b'"') and name.endswith(b'"'):
        name = codecs.escape_decode(name[1:-1])[0]
    if not name.startswith((b"a/", b"b/")):
        return False
    path = Path(os.fsdecode(name[2:]))
    suffix = path.suffix.lower()
    if suffix not in _BINARY_SIGNATURES and suffix not in {".webp", ".bin"}:
        return False
    # A commit or the index has the exact blob. A working-tree blob can have
    # an ID without being stored in Git's object database yet.
    with subprocess.Popen(["git", "cat-file", "blob", oid.decode("ascii")], cwd=root,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        sample = proc.stdout.read(512)
        proc.stdout.close()
    if not sample and proc.returncode:
        candidate = root / path
        try:
            if path.is_absolute() or ".." in path.parts or candidate.resolve() != candidate or not candidate.is_file():
                return False
            with candidate.open("rb") as src:
                sample = src.read(512)
        except OSError:
            return False
    if suffix == ".bin":
        control_bytes = sum(c < 32 and c not in (9, 10, 13) for c in sample)
        return b"\0" in sample and control_bytes * 10 >= len(sample)
    if suffix == ".webp":
        return sample.startswith(b"RIFF") and sample[8:12] == b"WEBP"
    return sample.startswith(_BINARY_SIGNATURES[suffix])


def readable_patch(root: Path, patch: bytes) -> str:
    """Keep binary path/mode/rename metadata but omit confirmed binary asset hunks."""
    root = root.resolve()
    blocks = re.split(rb"(?m)(?=^diff --git )", patch)
    for i, block in enumerate(blocks):
        header, hunk, _ = block.partition(b"\n@@ ")
        if not hunk:
            continue
        paths = re.search(rb"(?m)^--- (.+)\n\+\+\+ (.+)$", header)
        index = re.search(rb"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)(?: |$)", header)
        if paths and index and all(_asset_side(root, name, oid) for name, oid in zip(paths.groups(), index.groups())):
            blocks[i] = header + b"\nBinary asset content omitted.\n"
    data = b"".join(blocks)
    try:
        return data.decode()
    except UnicodeDecodeError:
        # Inspect raw control bytes before replacing invalid UTF-8 for display.
        from gates.diff_check import validate_patch_text
        validate_patch_text(data.decode(errors="surrogateescape"))
        return data.decode(errors="replace")


def read_patch(root: Path, source: str) -> str:
    if source == "-":
        data = getattr(sys.stdin, "buffer", sys.stdin).read()
        if isinstance(data, str):
            data = data.encode("utf-8", errors="surrogateescape")
    else:
        data = Path(source).read_bytes()
    return readable_patch(root, data)


def resolve_commit(root: Path, ref: str) -> str:
    """Return a commit object ID before interpolating an input ref into a Git range."""
    return git_output(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def branch_diff(root: Path, ref: str) -> str:
    base = resolve_commit(root, ref)
    return readable_patch(root, git_output(root, "diff", *PATCH_OPTIONS, f"{base}...HEAD", "--"))


def head_or_empty_tree(root: Path) -> str:
    head = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, capture_output=True)
    if head.returncode == 0:
        return head.stdout.decode().strip()
    # An unborn branch has no commit; Git can diff against its canonical empty tree.
    if head.returncode != 1:
        raise ValueError("Unable to resolve Git HEAD")
    return git_output(root, "hash-object", "-t", "tree", "--stdin", input_bytes=b"").decode().strip()


def _has_remote_refs(root: Path) -> bool:
    proc = subprocess.run(
        ["git", "for-each-ref", "--count=1", "--format=%(objectname)", "refs/remotes"],
        cwd=root,
        capture_output=True,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _is_in_remote_history(root: Path, commit: str) -> bool:
    proc = subprocess.run(
        ["git", "for-each-ref", "--count=1", f"--contains={commit}", "--format=%(objectname)", "refs/remotes"],
        cwd=root,
        capture_output=True,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _advance_remote_prefix(root: Path, baseline: str, entries: list[list[str]]) -> tuple[str, int]:
    """Skip leading first-parent commits already reachable from refs/remotes/*."""
    effective = baseline
    idx = 0
    while idx < len(entries) and _is_in_remote_history(root, entries[idx][0]):
        effective = entries[idx][0]
        idx += 1
    return effective, idx


def _fold_remote_merge_parent(root: Path, effective: str, first_parent: str, merged_parent: str) -> str | None:
    """Fold one remote-tracked merge parent into effective via git merge-tree --write-tree."""
    if not _is_in_remote_history(root, merged_parent):
        return effective
    mb_proc = subprocess.run(["git", "merge-base", first_parent, merged_parent], cwd=root, capture_output=True)
    mb = mb_proc.stdout.decode().strip() if mb_proc.returncode == 0 else ""
    if not mb:
        return effective
    mt_proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", f"--merge-base={mb}", effective, merged_parent],
        cwd=root,
        capture_output=True,
    )
    if mt_proc.returncode not in (0, 1):
        return None
    lines = mt_proc.stdout.decode(errors="replace").splitlines()
    if not lines or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", lines[0].strip()):
        return None
    return lines[0].strip()


def _effective_session_base(root: Path, baseline: str) -> str:
    """Advance session diff base past remote-tracked fast-forwards and merges.

    Keeps local commits and non-remote side-branch merges inside the diff, and
    catches tampered ("evil") merge commits by comparing against Git's own
    mechanical merge-tree result.
    """
    head_proc = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, capture_output=True)
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    if not head or head == baseline:
        return baseline
    anc = subprocess.run(["git", "merge-base", "--is-ancestor", "--", baseline, head], cwd=root, capture_output=True)
    if anc.returncode != 0 or not _has_remote_refs(root):
        return baseline
    rev_proc = subprocess.run(
        ["git", "rev-list", "--first-parent", "--reverse", "--parents", f"{baseline}..{head}"],
        cwd=root,
        capture_output=True,
    )
    entries = [line.split() for line in rev_proc.stdout.decode().splitlines() if line.strip()] if rev_proc.returncode == 0 else []
    if not entries:
        return baseline

    effective, idx = _advance_remote_prefix(root, baseline, entries)
    for fields in entries[idx:]:
        for merged_parent in fields[2:]:
            folded = _fold_remote_merge_parent(root, effective, fields[1], merged_parent)
            if folded is None:
                return baseline
            effective = folded
    return effective


def working_tree_diff(
    repo_root: Path, *, staged_only: bool = False, baseline: str | None = None, include_untracked: bool = True,
) -> str:
    """Compare the working tree to a revision, including nonignored untracked files by default."""
    if staged_only:
        return readable_patch(repo_root, git_output(repo_root, "diff", "--cached", *PATCH_OPTIONS, "--"))
    base = _effective_session_base(repo_root, baseline) if baseline else head_or_empty_tree(repo_root)
    chunks = [git_output(repo_root, "diff", *PATCH_OPTIONS, "--end-of-options", base, "--")]
    if not include_untracked:
        return readable_patch(repo_root, chunks[0])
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
            ["git", "diff", "--no-index", *PATCH_OPTIONS, "--", os.devnull, path],
            capture_output=True, cwd=repo_root,
        )
        if proc.returncode not in (0, 1):
            raise ValueError(proc.stderr.decode(errors="replace") or f"Cannot diff untracked file {path}")
        chunks.append(proc.stdout)
    return readable_patch(repo_root, b"".join(chunks))
