"""Prepare pinned upstream test tools separately from offline replay."""

from __future__ import annotations

import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import venv


LOCKS = Path(__file__).with_name("environments")
PYTHON_PROFILES = {"click-pytest": "pytest", "pytest-self": "setuptools_scm"}


def upstream_tags(name: str) -> dict[str, str]:
    """Upstream pytest development tags used by its SCM-based version generator."""
    if name == "pytest-self":
        return {
            "9.1.0.dev0": "b2af87e54026af746e49664becb33e6823242bfc",
            "9.2.0.dev0": "f8e2aa8abf0b47eb553ee21835f279652fffd5fd",
        }
    return {}


def _lock(name: str) -> Path:
    if re.fullmatch(r"[a-z][a-z0-9-]*", name):
        lock = LOCKS / (name + (".txt" if name in PYTHON_PROFILES else ".json"))
        if lock.is_file():
            return lock
    raise ValueError(f"Unknown upstream test environment: {name}")


def _base_env(home: Path) -> dict[str, str]:
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / "tmp"
    tmp.mkdir(exist_ok=True)
    env = {
        "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(home / "codex"),
        "TMPDIR": str(tmp), "TEMP": str(tmp), "TMP": str(tmp),
        "PATH": os.defpath, "TZ": "UTC", "LC_ALL": "C.UTF-8",
        "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PIP_CONFIG_FILE": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "npm_config_userconfig": str(home / ".npmrc"),
        "npm_config_globalconfig": str(home / "npm-globalrc"),
    }
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def _bin(path: Path) -> Path:
    return path / ("Scripts" if os.name == "nt" else "bin")


def _cache_root(name: str, cache: Path) -> Path:
    digest = hashlib.sha256(_lock(name).read_bytes()).hexdigest()
    return cache.resolve() / "environments" / name / (sys.platform + "-" + digest)


def _ready(name: str, dest: Path) -> bool:
    if name in PYTHON_PROFILES:
        site = dest / "site"
        expected = {}
        for line in _lock(name).read_text(encoding="utf-8").splitlines():
            requirement = re.match(r"^([\w.-]+)==([\w.]+)", line)
            if requirement and ('sys_platform == "win32"' not in line or sys.platform == "win32"):
                expected[requirement[1].lower()] = requirement[2]
        found = {d.metadata.get("Name", "").lower(): d.version
                 for d in metadata.distributions(path=[str(site)])}
        return found == expected and (site / PYTHON_PROFILES[name] / "__init__.py").is_file()
    packages = json.loads(_lock(name).read_bytes())["packages"]
    try:
        return all(json.loads((dest / path / "package.json").read_bytes())["version"] == pkg["version"]
                   for path, pkg in packages.items() if path)
    except (FileNotFoundError, KeyError, ValueError):
        return False


def _installed(name: str, root: Path) -> Path | None:
    # A reader keeps its immutable installation while another prepare repairs a damaged cache.
    pointer = root / "selected"
    if not pointer.is_file():
        return None
    key = pointer.read_text(encoding="ascii")
    if not re.fullmatch(r"install-[a-f0-9]{32}", key):
        return None
    dest = root / key
    return dest if _ready(name, dest) else None


def _run(argv: list[str], cwd: Path, env: dict[str, str]) -> None:
    subprocess.run(argv, cwd=cwd, env=env, check=True, timeout=180, stdout=sys.stderr)


def configure_checkout(name: str, source: Path, env: dict[str, str]) -> None:
    """Generate the build metadata required to import the tested pytest sources."""
    if name != "pytest-self":
        return
    import tomllib

    config = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    target = source / "src/_pytest/_version.py"
    if (config.get("project", {}).get("name") != "pytest"
            or config.get("tool", {}).get("setuptools_scm") != {"write_to": "src/_pytest/_version.py"}
            or target.exists() or target.resolve() != target.absolute()):
        raise RuntimeError("Upstream pytest version file configuration or destination changed")
    _run(["python", "-m", "setuptools_scm", "--config", "pyproject.toml",
          "--force-write-version-files", "--no-version"], source, env)
    if not target.is_file():
        raise RuntimeError("Upstream pytest version file was not generated")


def _install(name: str, destination: Path, scratch: Path) -> None:
    lock = _lock(name)
    env = _base_env(scratch / "home")
    if name in PYTHON_PROFILES:
        builder = scratch / "installer"
        _run([sys.executable, "-I", "-m", "venv", str(builder)], scratch, env)
        python = _bin(builder) / ("python.exe" if os.name == "nt" else "python")
        _run([str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
              "install", "--no-cache-dir", "--require-hashes", "--only-binary=:all:",
              "--no-compile", "--no-deps", "--index-url", "https://pypi.org/simple",
              "--target", str(destination / "site"), "-r", str(lock)], scratch, env)
        return

    npm, node = shutil.which("npm"), shutil.which("node")
    if not npm or not node:
        raise RuntimeError(f"Preparing {name} requires node and npm")
    data = json.loads(lock.read_bytes())
    for path, pkg in data["packages"].items():
        if path and (not pkg["resolved"].startswith("https://registry.npmjs.org/")
                     or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", pkg["integrity"])):
            raise ValueError(f"Unpinned npm dependency in {name}: {path}")
    (destination / "package.json").write_text(json.dumps(data["packages"][""]), encoding="utf-8")
    shutil.copyfile(lock, destination / "package-lock.json")
    env["PATH"] = os.pathsep.join((str(Path(node).parent), os.defpath))
    _run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund",
          "--registry=https://registry.npmjs.org"], destination, env)


def prepare_environment(name: str, cache: Path) -> None:
    """Acquire once. Failed or concurrent preparations never publish a partial installation."""
    if name == "stdlib":
        return
    root = _cache_root(name, cache)
    if _installed(name, root) is not None:
        return
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="preparing-") as directory:
        scratch = Path(directory)
        destination = scratch / "payload"
        destination.mkdir()
        _install(name, destination, scratch)
        if not _ready(name, destination):
            raise RuntimeError(f"Incomplete upstream test environment {name}")
        key = "install-" + uuid.uuid4().hex
        destination.rename(root / key)
        pointer = scratch / "selected"
        pointer.write_text(key, encoding="ascii")
        pointer.replace(root / "selected")


def test_environment(name: str, cache: Path, home: Path) -> dict[str, str]:
    """Construct an isolated, offline test environment without contacting a registry."""
    installed = None
    if name != "stdlib":
        installed = _installed(name, _cache_root(name, cache))
        if installed is None:
            raise RuntimeError(f"Run prepare for upstream test environment {name}")
    home = home.resolve()
    env = _base_env(home)
    runtime = home / "runtime"
    if not (runtime / "pyvenv.cfg").is_file():
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(runtime)
    bin_dir = _bin(runtime)
    node = shutil.which("node")
    if node:
        link = bin_dir / Path(node).name
        if not link.exists():
            if os.name == "nt":
                shutil.copy2(node, link)
            else:
                link.symlink_to(Path(node).resolve())
    paths = [str(bin_dir), os.defpath]
    import_paths = ["src", "."]
    if installed is not None:
        folder = "site" if name in PYTHON_PROFILES else "node_modules"
        private = Path(tempfile.mkdtemp(dir=home, prefix="packages-")) / folder
        shutil.copytree(installed / folder, private, symlinks=True)
        if any(p.is_symlink() and not p.resolve().is_relative_to(private) for p in private.rglob("*")):
            raise RuntimeError(f"Upstream test environment {name} links outside its private copy")
        if name in PYTHON_PROFILES:
            import_paths.append(str(private))
        else:
            if not node:
                raise RuntimeError(f"Running {name} requires node")
            env["NODE_PATH"] = str(private)
            paths.insert(1, str(private / ".bin"))
    env.update(PATH=os.pathsep.join(paths), PYTHONPATH=os.pathsep.join(import_paths),
               PIP_NO_INDEX="1", npm_config_offline="true")
    return env
