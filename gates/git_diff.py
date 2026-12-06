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


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "--", ancestor, descendant],
        cwd=root,
        capture_output=True,
    )
    return proc.returncode == 0


def _has_remote_refs(root: Path) -> bool:
    proc = subprocess.run(
        ["git", "for-each-ref", "--count=1", "--format=%(objectname)", "refs/remotes"],
        cwd=root,
        capture_output=True,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _is_local_commit_reflog_msg(msg: str) -> bool:
    if msg.startswith(("commit:", "commit (", "cherry-pick:", "revert:", "rebase", "am:")):
        return True
    return msg.startswith("merge ") and not msg.endswith(": Fast-forward")


def _is_fetched_remote_reflog_msg(msg: str) -> bool:
    if not msg or msg == "update by push":
        return False
    return msg.startswith(("fetch", "pull")) and (": " in msg or msg in ("fetch", "pull"))


def _read_head_local_commits(root: Path, head: str) -> set[str] | None:
    """Return locally created commit OIDs from HEAD reflog, or None if reflogs are inactive."""
    cfg = subprocess.run(
        ["git", "config", "--bool", "--get", "core.logAllRefUpdates"],
        cwd=root,
        capture_output=True,
    )
    if cfg.returncode == 0 and cfg.stdout.decode(errors="replace").strip().lower() == "false":
        return None
    proc = subprocess.run(
        ["git", "log", "-g", "--format=%H%x00%gs", "HEAD"],
        cwd=root,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    lines = [line for line in proc.stdout.decode(errors="replace").splitlines() if line]
    if not lines:
        return None
    top_oid = lines[0].split("\0", 1)[0].strip()
    if top_oid != head:
        return None
    local: set[str] = set()
    for line in lines:
        oid, _, msg = line.partition("\0")
        if _is_local_commit_reflog_msg(msg):
            local.add(oid.strip())
    return local


def _remote_ref_provenance(
    root: Path,
    refname: str,
    tip_oid: str,
    cache: dict[str, tuple[list[str], set[str]]],
) -> tuple[list[str], set[str]]:
    """Return (fetched_tips, pushed_oids) recorded in one remote-tracking ref's reflog."""
    cached = cache.get(refname)
    if cached is not None:
        return cached
    proc = subprocess.run(
        ["git", "log", "-g", "--format=%H%x00%gs", refname],
        cwd=root,
        capture_output=True,
    )
    if proc.returncode != 0:
        result: tuple[list[str], set[str]] = ([], set())
        cache[refname] = result
        return result
    lines = [line for line in proc.stdout.decode(errors="replace").splitlines() if line]
    if not lines:
        # Untouched cloned remote ref (active HEAD reflog already verified by caller).
        result = ([tip_oid], set())
        cache[refname] = result
        return result
    fetched_tips: list[str] = []
    pushed_oids: set[str] = set()
    seen_fetched: set[str] = set()
    for line in lines:
        oid, _, msg = line.partition("\0")
        clean_oid = oid.strip()
        if msg == "update by push":
            pushed_oids.add(clean_oid)
        elif _is_fetched_remote_reflog_msg(msg) and clean_oid not in seen_fetched:
            seen_fetched.add(clean_oid)
            fetched_tips.append(clean_oid)
    result = (fetched_tips, pushed_oids)
    cache[refname] = result
    return result


def _filter_not_ancestors(root: Path, commits: set[str], base: str) -> set[str]:
    """Return subset of commits that exist and are not ancestors of base in one git call."""
    if not commits:
        return set()
    proc = subprocess.run(
        ["git", "rev-list", "--ignore-missing", "--stdin", f"^{base}"],
        cwd=root,
        input=("\n".join(sorted(commits)) + "\n").encode("ascii"),
        capture_output=True,
    )
    if proc.returncode != 0:
        return set(commits)
    reachable = {line.strip() for line in proc.stdout.decode(errors="replace").splitlines() if line.strip()}
    return commits & reachable


def _containing_remote_refs(root: Path, commit: str) -> list[tuple[str, str]]:
    """Return non-symbolic (refname, tip_oid) pairs under refs/remotes/* containing commit."""
    proc = subprocess.run(
        [
            "git", "for-each-ref", f"--contains={commit}",
            "--format=%(refname)%00%(objectname)%00%(symref)", "refs/remotes",
        ],
        cwd=root,
        capture_output=True,
    )
    if proc.returncode != 0:
        return []
    refs: list[tuple[str, str]] = []
    for line in proc.stdout.decode(errors="replace").splitlines():
        parts = line.split("\0")
        if len(parts) >= 3 and not parts[2]:
            refs.append((parts[0], parts[1]))
    return refs


def _is_fetched_upstream_commit(
    root: Path,
    commit: str,
    *,
    local_commits: set[str],
    ref_cache: dict[str, tuple[list[str], set[str]]],
    range_base: str | None = None,
) -> bool:
    """Return True iff commit is reachable from a fetched remote tip with no local/pushed origin."""
    if commit in local_commits:
        return False
    pushed_oids: set[str] = set()
    fetched_match = False
    for refname, tip_oid in _containing_remote_refs(root, commit):
        fetched_tips, ref_pushed = _remote_ref_provenance(root, refname, tip_oid, ref_cache)
        pushed_oids.update(ref_pushed)
        if not fetched_match and any(
            tip == commit or _is_ancestor(root, commit, tip) for tip in fetched_tips
        ):
            fetched_match = True
    if not fetched_match or commit in pushed_oids:
        return False
    if range_base is not None:
        forbidden = _filter_not_ancestors(root, local_commits | pushed_oids, range_base)
        if any(item == commit or _is_ancestor(root, item, commit) for item in forbidden):
            return False
    return True


def _advance_remote_prefix(
    root: Path,
    baseline: str,
    entries: list[list[str]],
    *,
    local_commits: set[str],
    ref_cache: dict[str, tuple[list[str], set[str]]],
) -> tuple[str, int]:
    """Skip leading first-parent commits fetched from upstream (never local or pushed commits)."""
    effective = baseline
    idx = 0
    while idx < len(entries) and _is_fetched_upstream_commit(
        root,
        entries[idx][0],
        local_commits=local_commits,
        ref_cache=ref_cache,
        range_base=effective,
    ):
        effective = entries[idx][0]
        idx += 1
    return effective, idx


def _wrap_tree_as_commit(root: Path, tree_oid: str) -> str | None:
    """Create a deterministic unreachable commit wrapping tree_oid for chained merge-tree calls."""
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "anti-slop",
        "GIT_AUTHOR_EMAIL": "anti-slop@invalid",
        "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
        "GIT_COMMITTER_NAME": "anti-slop",
        "GIT_COMMITTER_EMAIL": "anti-slop@invalid",
        "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
    })
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit-tree", tree_oid, "-m", "anti-slop synthetic merge base"],
        cwd=root,
        env=env,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    commit_oid = proc.stdout.decode(errors="replace").strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit_oid):
        return None
    return commit_oid


def _fold_remote_merge_parent(
    root: Path,
    effective: str,
    first_parent: str,
    merged_parent: str,
    *,
    local_commits: set[str],
    ref_cache: dict[str, tuple[list[str], set[str]]],
) -> str | None:
    """Fold one fetched upstream merge parent into effective via git merge-tree --write-tree."""
    mb_proc = subprocess.run(["git", "merge-base", first_parent, merged_parent], cwd=root, capture_output=True)
    mb = mb_proc.stdout.decode().strip() if mb_proc.returncode == 0 else ""
    if not mb:
        return effective
    if not _is_fetched_upstream_commit(
        root,
        merged_parent,
        local_commits=local_commits,
        ref_cache=ref_cache,
        range_base=mb,
    ):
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
    return _wrap_tree_as_commit(root, lines[0].strip())


def _effective_session_base(root: Path, baseline: str) -> str:
    """Advance session diff base past fetched upstream fast-forwards and merges.

    Keeps local commits (even after they are pushed), non-fetched side-branch
    merges, and tampered ("evil") merge commits inside the diff.
    """
    head_proc = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, capture_output=True)
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    if not head or head == baseline:
        return baseline
    if not _is_ancestor(root, baseline, head) or not _has_remote_refs(root):
        return baseline
    local_commits = _read_head_local_commits(root, head)
    if local_commits is None:
        return baseline
    local_commits = _filter_not_ancestors(root, local_commits, baseline)
    rev_proc = subprocess.run(
        ["git", "rev-list", "--first-parent", "--reverse", "--parents", f"{baseline}..{head}"],
        cwd=root,
        capture_output=True,
    )
    entries = [line.split() for line in rev_proc.stdout.decode().splitlines() if line.strip()] if rev_proc.returncode == 0 else []
    if not entries:
        return baseline

    ref_cache: dict[str, tuple[list[str], set[str]]] = {}
    effective, idx = _advance_remote_prefix(
        root, baseline, entries, local_commits=local_commits, ref_cache=ref_cache,
    )
    for fields in entries[idx:]:
        for merged_parent in fields[2:]:
            folded = _fold_remote_merge_parent(
                root,
                effective,
                fields[1],
                merged_parent,
                local_commits=local_commits,
                ref_cache=ref_cache,
            )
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
