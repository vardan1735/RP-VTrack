#!/usr/bin/env python3
"""Resolve upstream source pins, inventory the hybrid source and verify tools.

PASS means only the stated check passed; a generic circuit check does not prove
that the authors' DRAM model or any mitigation is reproduced.
"""
from __future__ import annotations

import argparse
import importlib
from importlib import metadata
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "tools.lock.yaml"
LOGROOT = ROOT / "results" / "setup"
TOOLS = ("ramulator", "hybrid")
SCOPES = ("python", "ramulator", "xyce", "electrical", "all")
SHA = re.compile(r"^[0-9a-f]{40}$")


class Blocked(RuntimeError):
    """Check cannot be performed because a prerequisite is missing."""


def utcstamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def write_json(path: Path, data: Any) -> None:
    atomic_write(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def load_lock() -> dict[str, Any]:
    data = yaml.safe_load(LOCK.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported or missing tools.lock.yaml schema_version")
    if not isinstance(data.get("sources"), dict):
        raise ValueError("Missing sources mapping")
    for tool in TOOLS:
        source = data["sources"].get(tool)
        if not isinstance(source, dict):
            raise ValueError(f"Missing source definition: {tool}")
        for field in ("url", "ref", "path"):
            if not isinstance(source.get(field), str) or not source[field]:
                raise ValueError(f"Invalid field {tool}.{field}")
        commit = source.get("commit")
        if commit is not None and (not isinstance(commit, str) or not SHA.fullmatch(commit)):
            raise ValueError(f"{tool}.commit must be null or a full 40-character Git SHA")
        source_path(data, tool)
    docker_config(data)
    return data


def source_path(lock: dict[str, Any], tool: str) -> Path:
    path = (ROOT / lock["sources"][tool]["path"]).resolve()
    external = (ROOT / "external").resolve()
    if not path.is_relative_to(external) or path == external:
        raise ValueError(f"Source path for {tool} must be a child of external/")
    return path


def git(cwd: Path, *args: str, timeout: int = 900) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed in {cwd}: {result.stderr.strip()}")
    return result.stdout.strip()


def current_commit(path: Path) -> str | None:
    try:
        return git(path, "rev-parse", "--verify", "HEAD")
    except RuntimeError:
        return None


def checkout(tool: str, resolve: bool) -> None:
    lock = load_lock()
    source = lock["sources"][tool]
    pinned = source.get("commit")
    path = source_path(lock, tool)
    if pinned is None and not resolve:
        raise Blocked(f"{tool} has no commit pin. Rerun setup with --resolve once.")

    if not (path / ".git").exists():
        if path.exists() and any(path.iterdir()):
            raise RuntimeError(f"Refusing to overwrite non-Git directory {path}")
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init")
        git(path, "remote", "add", "origin", source["url"])
    if git(path, "remote", "get-url", "origin") != source["url"]:
        raise RuntimeError(f"Unexpected origin in {path}; no remote was changed")
    if git(path, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError(f"Tracked changes in {path}; preserve them before rerunning setup")

    current = current_commit(path)
    if pinned and current == pinned:
        git(path, "submodule", "update", "--init", "--recursive")
        print(f"{tool}: already pinned at {pinned}", flush=True)
        return
    if current is not None and git(path, "status", "--porcelain"):
        raise RuntimeError(f"Untracked files in {path}; refusing to switch revisions")
    if not pinned and current is not None:
        # Do not silently adopt an arbitrary existing checkout.
        raise RuntimeError(f"{tool} already has a checkout but no lock pin; review it first")

    selector = pinned or source["ref"]
    print(f"Fetching {tool} ({selector}) from {source['url']}", flush=True)
    git(path, "fetch", "--depth=1", "origin", selector)
    commit = git(path, "rev-parse", "FETCH_HEAD^{commit}")
    if not SHA.fullmatch(commit) or (pinned and pinned != commit):
        raise RuntimeError(f"Resolved Git commit does not match the pin for {tool}")
    git(path, "checkout", "--detach", commit)
    git(path, "submodule", "update", "--init", "--recursive")
    if not pinned:
        # Preserve concurrent unrelated pins from another completed operation.
        latest = load_lock()
        old = latest["sources"][tool]
        if old["url"] != source["url"] or old["ref"] != source["ref"]:
            raise RuntimeError("Source definition changed during fetch; review the lock")
        if old.get("commit") not in (None, commit):
            raise RuntimeError("Conflicting commit pin; review the lock")
        old["commit"] = commit
        atomic_write(LOCK, yaml.safe_dump(latest, sort_keys=False))
    print(f"{tool}: checked out immutable commit {commit}", flush=True)


def check_source(lock: dict[str, Any], tool: str) -> str:
    source = lock["sources"][tool]
    pin = source.get("commit")
    repo = source_path(lock, tool)
    if not pin:
        raise Blocked(f"{tool} source still has an unresolved commit pin")
    if not (repo / ".git").exists():
        raise Blocked(f"Missing checkout: {repo.relative_to(ROOT)}")
    if git(repo, "remote", "get-url", "origin") != source["url"]:
        raise RuntimeError("Checkout remote differs from lock")
    if current_commit(repo) != pin:
        raise RuntimeError("Checkout commit differs from lock")
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("Checkout contains tracked modifications")
    return f"Source commit {pin}; tracked files clean"


def inventory() -> None:
    lock = load_lock()
    check_source(lock, "hybrid")
    repo = source_path(lock, "hybrid")
    tracked = git(repo, "ls-files").splitlines()
    # Record filenames only; compare actual source paths against the supplied README.
    candidates = [
        name for name in tracked
        if Path(name).suffix.lower() in {".va", ".vams", ".cir", ".sp", ".spice", ".py", ".cpp", ".md", ".sh", ".toml"}
        or Path(name).name.lower().startswith(("readme", "makefile", "requirements", "cmakelists"))
    ]
    report = {
        "commit": lock["sources"]["hybrid"]["commit"],
        "repo": str(repo.relative_to(ROOT)),
        "tracked_file_count": len(tracked),
        "candidate_file_count": len(candidates),
        "candidate_files": candidates[:1000],
        "truncated": len(candidates) > 1000,
        "note": "Inventory only. Build recipe follows the supplied upstream README.",
    }
    write_json(LOGROOT / "hybrid_inventory.json", report)
    print("Saved results/setup/hybrid_inventory.json")


def run_command(
    args: list[str], *, cwd: Path, log: Path, timeout: int,
    env: dict[str, str] | None = None,
) -> str:
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            args, cwd=cwd, env=env, timeout=timeout, check=False,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace",
        )
        text = proc.stdout
        log.write_text(text, encoding="utf-8")
        if proc.returncode:
            raise RuntimeError(f"Command exited {proc.returncode}; see {log.relative_to(ROOT)}")
        return text
    except subprocess.TimeoutExpired as error:
        partial = error.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        log.write_text(partial + f"\nTIMEOUT after {timeout} s\n", encoding="utf-8")
        raise RuntimeError(f"Timed out after {timeout} s; see {log.relative_to(ROOT)}") from error


DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
PLUGIN_MANIFEST = LOGROOT / "hybrid_plugin.json"


def docker_capture(*args: str, timeout: int = 60) -> str:
    if not shutil.which("docker"):
        raise Blocked("Docker CLI unavailable; enable Docker in the Codespace or use a Docker-enabled runner")
    proc = subprocess.run(
        ["docker", *args], capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, check=False,
    )
    if proc.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def docker_config(lock: dict[str, Any]) -> dict[str, Any]:
    cfg = lock.get("docker")
    if not isinstance(cfg, dict) or cfg.get("platform") != "linux/amd64":
        raise ValueError("The authors' Docker image requires linux/amd64")
    tag = cfg.get("tag")
    if not isinstance(tag, str) or ":" not in tag or "@" in tag:
        raise ValueError("Expected an explicit Docker image tag")
    digest = cfg.get("digest")
    if digest is not None and (not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
        raise ValueError("Docker digest must be null or a full sha256 digest")
    cpus = cfg.get("cpus")
    if not isinstance(cpus, (int, float)) or isinstance(cpus, bool) or cpus <= 0:
        raise ValueError("docker.cpus must be positive")
    return cfg


def repository_name(tag: str) -> str:
    return tag.rsplit(":", 1)[0].removeprefix("docker.io/").removeprefix("index.docker.io/")


def image_ref(lock: dict[str, Any]) -> str:
    cfg = docker_config(lock)
    if not cfg.get("digest"):
        raise Blocked("Image digest unresolved; use setup --resolve once")
    return cfg["tag"].rsplit(":", 1)[0] + "@" + cfg["digest"]


def inspect_image(ref: str) -> dict[str, Any]:
    items = json.loads(docker_capture("image", "inspect", ref))
    if len(items) != 1:
        raise RuntimeError("Expected exactly one inspected Docker image")
    data = items[0]
    if data.get("Os") != "linux" or data.get("Architecture") != "amd64":
        raise RuntimeError("Image does not match linux/amd64")
    return data


def pull_image(resolve: bool) -> None:
    lock = load_lock()
    cfg = docker_config(lock)
    docker_capture("info", "--format", "{{.ServerVersion}}")
    if not cfg.get("digest") and not resolve:
        raise Blocked("Image digest unresolved; rerun once with --resolve")
    ref = image_ref(lock) if cfg.get("digest") else cfg["tag"]
    run_command(
        ["docker", "pull", "--platform", cfg["platform"], ref],
        cwd=ROOT, log=LOGROOT / "docker-pull.log", timeout=1800,
    )
    data = inspect_image(ref)
    digests = [
        item.split("@", 1)[1] for item in data.get("RepoDigests", [])
        if "@" in item and item.split("@", 1)[0].removeprefix("docker.io/").removeprefix("index.docker.io/")
        == repository_name(cfg["tag"]) and DIGEST.fullmatch(item.split("@", 1)[1])
    ]
    if cfg.get("digest"):
        if cfg["digest"] not in digests:
            raise RuntimeError("Downloaded image digest does not match the lock")
    else:
        if len(set(digests)) != 1:
            raise RuntimeError("Could not uniquely identify the authors' repository digest")
        latest = load_lock()
        if latest["docker"]["tag"] != cfg["tag"] or latest["docker"].get("digest") not in (None, digests[0]):
            raise RuntimeError("Docker lock changed during pull; review it before retrying")
        latest["docker"]["digest"] = digests[0]
        atomic_write(LOCK, yaml.safe_dump(latest, sort_keys=False))
        lock = latest
    print(f"Pinned container: {image_ref(lock)}")


def check_image(lock: dict[str, Any]) -> str:
    ref = image_ref(lock)
    docker_capture("info", "--format", "{{.ServerVersion}}")
    data = inspect_image(ref)
    recorded = docker_config(lock)["digest"]
    expected_repo = repository_name(docker_config(lock)["tag"])
    if not any(
        x.endswith("@" + recorded) and x.split("@", 1)[0].removeprefix("docker.io/").removeprefix("index.docker.io/") == expected_repo
        for x in data.get("RepoDigests", [])
    ):
        raise RuntimeError("Inspected image does not expose the locked repository digest")
    return f"{ref}; {data.get('Os')}/{data.get('Architecture')}; local image {data.get('Id')}"


def docker_exec(
    lock: dict[str, Any], args: list[str], *, workspace: Path, log: Path,
    timeout: int, extra_mount: Path | None = None, workdir: str = "/workspace",
    readonly_workspace: bool = False,
) -> str:
    cfg = docker_config(lock)
    # Use a unique container name so a timed-out run can be cleaned up safely.
    name = f"rpvtrack-{os.getpid()}-{utcstamp().replace('.', '-').lower()}"
    mount = f"type=bind,src={workspace.resolve()},dst=/workspace"
    if readonly_workspace:
        mount += ",readonly"
    cmd = [
        "docker", "run", "--rm", "--name", name, "--pull", "never",
        "--platform", cfg["platform"], "--cpus", str(cfg["cpus"]),
        "--network", "none", "--mount", mount, "--workdir", workdir,
        "-e", "XYCE_PLUGIN_PATH=/workspace", image_ref(lock),
    ]
    if extra_mount:
        cmd[-1:-1] = ["--mount", f"type=bind,src={extra_mount.resolve()},dst=/smoke"]
    try:
        return run_command(
            cmd + [
                "/bin/bash", "-ic",
                'export XYCE_PLUGIN_PATH=/workspace; exec "$@"',
                "rpvtrack", *args,
            ],
            cwd=ROOT, log=log, timeout=timeout,
        )
    except RuntimeError:
        # Only the uniquely named container created by this call is eligible for cleanup.
        try:
            docker_capture("rm", "-f", name, timeout=30)
        except (RuntimeError, Blocked, subprocess.TimeoutExpired):
            pass
        raise


def hash_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def hybrid_layout(lock: dict[str, Any]) -> str:
    repo = source_path(lock, "hybrid")
    model = lock["hybrid_model"]
    required = [
        "config.py", "main.py", "dram_array.py", "montecarlo.py", "dram.lib",
        *model["modules"], model["calibrated_fit"],
    ]
    missing = [name for name in required if not (repo / name).is_file()]
    if missing:
        raise RuntimeError("README-described files not found: " + ", ".join(missing))
    if not (repo / "rhrp").is_dir() or not (repo / "analysis").is_dir():
        raise RuntimeError("Expected emulator/analysis directories are missing")
    raw = (repo / model["raw_measurement_csv"]).is_file()
    return f"Documented physical model, calibrated fit and analyses present; raw DRAMBender CSV {'present' if raw else 'not present (expected per README)'}"


def plugin_path(lock: dict[str, Any]) -> Path:
    repo = source_path(lock, "hybrid")
    plugin = (repo / lock["hybrid_model"]["plugin"]).resolve()
    if plugin != repo / "dram_bundle.so":
        raise ValueError("Expected the authors' dram_bundle.so artifact in the source workspace")
    return plugin


def check_plugin(lock: dict[str, Any]) -> str:
    plugin = plugin_path(lock)
    if not plugin.is_file() or plugin.stat().st_size == 0 or not PLUGIN_MANIFEST.is_file():
        raise Blocked("Compiled plugin/provenance missing; run electrical setup")
    record = json.loads(PLUGIN_MANIFEST.read_text(encoding="utf-8"))
    actual = {
        "source_commit": lock["sources"]["hybrid"]["commit"],
        "image": image_ref(lock),
        "plugin_sha256": hash_file(plugin),
    }
    if any(record.get(k) != v for k, v in actual.items()):
        raise RuntimeError("Plugin checksum, source commit or image digest differs from build provenance")
    return "Plugin exists and matches recorded source commit, image digest and SHA-256"


def build_hybrid() -> None:
    lock = load_lock()
    check_source(lock, "hybrid")
    check_image(lock)
    hybrid_layout(lock)
    repo = source_path(lock, "hybrid")
    model = lock["hybrid_model"]
    plugin = plugin_path(lock)
    try:
        print(check_plugin(lock))
        return
    except (Blocked, RuntimeError):
        pass
    before = (plugin.stat().st_mtime_ns, plugin.stat().st_size) if plugin.is_file() else None
    run_dir = LOGROOT / f"hybrid-build-{utcstamp()}"
    # This is the exact three-module build sequence supplied in the upstream README.
    modules = ["/workspace/" + path for path in model["modules"]]
    docker_exec(
        lock, ["buildxyceplugin", "-o", "/workspace/dram_bundle", *modules, "/workspace"],
        workspace=repo, log=run_dir / "plugin-build.log",
        timeout=int(model["plugin_timeout_seconds"]),
    )
    if not plugin.is_file() or plugin.stat().st_size == 0:
        raise RuntimeError("Plugin compiler did not produce a nonempty dram_bundle.so")
    if before == (plugin.stat().st_mtime_ns, plugin.stat().st_size):
        raise RuntimeError("Pre-existing plugin was not refreshed; refusing stale provenance")
    write_json(PLUGIN_MANIFEST, {
        "source_commit": lock["sources"]["hybrid"]["commit"],
        "image": image_ref(lock), "plugin_sha256": hash_file(plugin),
        "modules": model["modules"], "build_log": str((run_dir / "plugin-build.log").relative_to(ROOT)),
    })
    print(check_plugin(lock))


def divider_smoke(lock: dict[str, Any], run_dir: Path, timeout: int, *, with_plugin: bool = False) -> str:
    label = "plugin-divider" if with_plugin else "xyce-divider"
    folder = run_dir / label
    folder.mkdir(parents=True)
    (folder / "divider.cir").write_text(
        "RP-VTrack generic circuit smoke test\n"
        "V1 in 0 DC 1\nR1 in out 1000\nR2 out 0 1000\n"
        ".TRAN 1n 5n\n.PRINT TRAN V(out)\n.END\n",
        encoding="utf-8",
    )
    args = ["Xyce", "divider.cir"]
    workspace, extra, workdir = folder, None, "/workspace"
    if with_plugin:
        check_plugin(lock)
        workspace, extra, workdir = source_path(lock, "hybrid"), folder, "/smoke"
        args = ["Xyce", "-plugin", "/workspace/dram_bundle.so", "divider.cir"]
    docker_exec(
        lock, args, workspace=workspace, extra_mount=extra, workdir=workdir,
        readonly_workspace=with_plugin, log=run_dir / (label + ".log"), timeout=timeout,
    )
    prn = folder / "divider.cir.prn"
    if not prn.is_file():
        raise RuntimeError("Xyce did not produce divider.cir.prn")
    samples = []
    for line in prn.read_text(encoding="utf-8", errors="replace").splitlines():
        if len(line.split()) != 3:
            continue
        try:
            _, when, voltage = map(float, line.split())
            samples.append((when, voltage))
        except ValueError:
            continue
    if not samples or not math.isclose(samples[-1][1], 0.5, rel_tol=1e-4, abs_tol=1e-6):
        raise RuntimeError("Generic circuit did not produce expected 0.5 V")
    return f"Generic divider reached {samples[-1][1]:.6f} V; {'DRAM plugin loaded' if with_plugin else 'Xyce only'}; not a DRAM experiment"


def run_model(timeout: int) -> None:
    lock = load_lock()
    check_source(lock, "hybrid")
    check_image(lock)
    hybrid_layout(lock)
    check_plugin(lock)
    repo = source_path(lock, "hybrid")
    run_dir = LOGROOT / f"model-run-{utcstamp()}"
    run_dir.mkdir(parents=True)
    model_workspace = run_dir / "model"

    def ignore_generated(folder: str, files: list[str]) -> list[str]:
        if Path(folder) == repo:
            return [name for name in files if name == ".git" or name.startswith("MC_")]
        return [name for name in files if name == "__pycache__"]

    # Preserve upstream config.py and any committed fit data in a copy.
    shutil.copytree(repo, model_workspace, ignore=ignore_generated)
    docker_exec(
        lock, ["python3", lock["hybrid_model"]["model_entry"]],
        workspace=model_workspace, log=run_dir / "config.log", timeout=timeout,
    )
    outputs = []
    for folder in sorted(model_workspace.glob("MC_*")):
        if not folder.is_dir():
            continue
        tables = [p for p in folder.glob("*.csv") if "variation" in p.name.lower() or "varation" in p.name.lower()]
        tables = [p for p in tables if p.is_file() and p.stat().st_size > 0]
        waveforms = folder / "waveforms"
        if tables and waveforms.is_dir() and any(p.is_file() for p in waveforms.rglob("*")):
            outputs.append({"folder": str(folder.relative_to(run_dir)), "tables": [str(p.relative_to(run_dir)) for p in tables]})
    if not outputs:
        raise RuntimeError("The configured run did not produce the README-described variation table and waveforms")
    write_json(run_dir / "model_outputs.json", {
        "source_commit": lock["sources"]["hybrid"]["commit"], "image": image_ref(lock),
        "outputs": outputs, "note": "Execution evidence only; scientific reproduction must be validated separately.",
    })
    print(f"Configured model ran and produced outputs; review {run_dir.relative_to(ROOT)}/model_outputs.json")


def python_pins() -> str:
    failures = []
    entries = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, want = line.partition("==")
        if not separator or not name or not want:
            raise ValueError(f"Expected exact direct pin: {line}")
        try:
            actual = metadata.version(name)
        except metadata.PackageNotFoundError:
            actual = "missing"
        entries.append(f"{name}=={actual}")
        if actual != want:
            failures.append(f"{name}: expected {want}, found {actual}")
    if failures:
        raise RuntimeError("; ".join(failures))
    return ", ".join(entries)


def python_imports() -> str:
    for module in ("numpy", "scipy", "pandas", "matplotlib", "yaml", "pytest", "pybind11"):
        importlib.import_module(module)
    version = metadata.version("rp-vtrack")
    return f"Scientific dependencies import; rp-vtrack metadata version {version}"


def verify(scope: str, timeout: int) -> int:
    lock = load_lock()
    stamp = utcstamp()
    run_dir = LOGROOT / f"checks-{stamp}"
    run_dir.mkdir(parents=True)
    results: list[dict[str, str]] = []

    def perform(name: str, fn: Callable[[], str], prerequisites: tuple[str, ...] = ()) -> None:
        completed = {entry["name"]: entry["status"] for entry in results}
        unfinished = [p for p in prerequisites if completed.get(p) != "PASS"]
        try:
            if unfinished:
                raise Blocked("Prerequisite not PASS: " + ", ".join(unfinished))
            detail, status = fn(), "PASS"
        except Blocked as error:
            status, detail = "BLOCKED", str(error)
        except Exception as error:
            status, detail = "FAIL", f"{type(error).__name__}: {error}"
        results.append({"name": name, "status": status, "detail": detail})
        print(f"{status:7} {name}: {detail}", flush=True)

    def python_version() -> str:
        minor = f"{sys.version_info.major}.{sys.version_info.minor}"
        if minor not in lock["python"]["supported_minor_versions"]:
            raise RuntimeError(f"Unsupported Python {minor}")
        if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
            raise RuntimeError("Use the repository's .venv/bin/python")
        return sys.version.split()[0]

    def pip_check() -> str:
        run_command([sys.executable, "-m", "pip", "check"], cwd=ROOT,
                    log=run_dir / "pip-check.log", timeout=timeout)
        return "Installed dependency metadata is consistent"

    perform("Python version and environment", python_version)
    perform("Python direct dependency pins", python_pins)
    perform("Python imports and package metadata", python_imports)
    perform("Python dependency consistency", pip_check)

    if scope in ("ramulator", "all"):
        perform("Ramulator source pin", lambda: check_source(lock, "ramulator"))

        def ramulator_example() -> str:
            repo = source_path(lock, "ramulator")
            example = repo / "examples/example_config.py"
            if not example.is_file():
                raise Blocked("Expected Ramulator 2.1 upstream example is missing")
            if not (repo / "libramulator.so").is_file():
                raise Blocked("Expected Ramulator shared library has not been built")
            env = {**os.environ, "PYTHONPATH": str(repo / "python"), "MPLBACKEND": "Agg"}
            output = run_command(
                [sys.executable, str(example)], cwd=repo, log=run_dir / "ramulator-example.log",
                timeout=timeout, env=env,
            )
            # Validate actual upstream 2.1 example output rather than merely its exit status.
            cycles = re.search(r"Controller cycles:\s*([0-9]+)", output)
            reads = re.search(r"Read requests:\s*([0-9]+)", output)
            if not cycles or not reads or int(cycles[1]) <= 0 or int(reads[1]) <= 0:
                raise RuntimeError("Expected positive controller cycles and read requests were not printed")
            return f"Upstream example completed: cycles={cycles[1]}, read requests={reads[1]}"

        perform("Ramulator upstream example", ramulator_example, ("Ramulator source pin",))

    if scope in ("xyce", "electrical", "all"):
        perform("Authors' Docker image pin", lambda: check_image(lock))

        def compiler_check() -> str:
            folder = run_dir / "container-version"
            folder.mkdir()
            docker_exec(
                lock, ["bash", "-c", "command -v Xyce && command -v buildxyceplugin && Xyce -v"],
                workspace=folder, log=run_dir / "container-version.log", timeout=timeout,
            )
            return "Xyce and buildxyceplugin found in the pinned image; see version log"

        perform("Container Xyce and ADMS builder", compiler_check, ("Authors' Docker image pin",))
        perform("Xyce generic electrical simulation", lambda: divider_smoke(lock, run_dir, timeout),
                ("Container Xyce and ADMS builder",))

    if scope in ("electrical", "all"):
        perform("Hybrid circuit source pin", lambda: check_source(lock, "hybrid"))
        perform("Hybrid README source layout", lambda: hybrid_layout(lock), ("Hybrid circuit source pin",))
        perform("Compiled DRAM plugin provenance", lambda: check_plugin(lock),
                ("Hybrid README source layout", "Authors' Docker image pin"))
        perform("DRAM plugin load and generic circuit", lambda: divider_smoke(lock, run_dir, timeout, with_plugin=True),
                ("Compiled DRAM plugin provenance", "Xyce generic electrical simulation"))

    statuses = {entry["status"] for entry in results}
    overall = "FAIL" if "FAIL" in statuses else "BLOCKED" if "BLOCKED" in statuses else "PASS"
    report = {
        "schema_version": 1, "timestamp_utc": stamp, "scope": scope, "overall": overall,
        "checks": results, "logs_directory": str(run_dir.relative_to(ROOT)),
        "source_commits": {name: lock["sources"][name]["commit"] for name in TOOLS},
        "docker_digest": lock["docker"].get("digest"),
        "validation_boundary": "Setup smoke tests only; the optional config.py experiment is not part of setup and no physical DRAM or RP-VTrack validation is claimed.",
    }
    write_json(LOGROOT / f"verification-{stamp}.json", report)
    write_json(LOGROOT / "latest_verification.json", report)
    print(f"OVERALL {overall}; see results/setup/latest_verification.json", flush=True)
    return 0 if overall == "PASS" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    get = sub.add_parser("checkout", help="Fetch a source at a known or newly resolved commit")
    get.add_argument("--tool", choices=TOOLS, required=True)
    get.add_argument("--resolve", action="store_true")
    location = sub.add_parser("source-path", help="Print a configured source path")
    location.add_argument("--tool", choices=TOOLS, required=True)
    sub.add_parser("inventory", help="Inventory tracked files of the pinned hybrid repo")
    sub.add_parser("build-hybrid", help="Compile the README-defined DRAM plugin in the authors' image")
    pull = sub.add_parser("pull-image", help="Pull and pin the authors' Docker image")
    pull.add_argument("--resolve", action="store_true")
    model = sub.add_parser("run-model", help="Explicitly run the upstream config.py Monte Carlo configuration")
    model.add_argument("--timeout", type=int, default=None)
    check = sub.add_parser("verify", help="Run checks and write machine-readable results")
    check.add_argument("--scope", choices=SCOPES, default="all")
    check.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    try:
        if args.action == "checkout":
            checkout(args.tool, args.resolve)
        elif args.action == "source-path":
            print(source_path(load_lock(), args.tool))
        elif args.action == "inventory":
            inventory()
        elif args.action == "build-hybrid":
            build_hybrid()
        elif args.action == "pull-image":
            pull_image(args.resolve)
        elif args.action == "run-model":
            timeout = args.timeout if args.timeout is not None else int(load_lock()["hybrid_model"]["model_timeout_seconds"])
            if timeout <= 0:
                parser.error("--timeout must be positive")
            run_model(timeout)
        else:
            if args.timeout <= 0:
                parser.error("--timeout must be positive")
            return verify(args.scope, args.timeout)
        return 0
    except (Blocked, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired, yaml.YAMLError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
