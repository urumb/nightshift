"""Sandbox: run a repo's tests at a given commit, with a proposed patch applied.

Isolation (docker backend):
- the code is fetched as a tarball on the host; no git credentials ever enter the box
- the container runs with --network none, memory/CPU/pid limits and a hard timeout
- the GitHub token and LLM keys are never passed in
So a malicious test, patch or postinstall script has nothing to steal and nowhere to send it.

Backends: "docker" (default), "solari" (cloud sandbox, see solari.py), "local" (no isolation,
dev only, must be enabled explicitly).
"""
from __future__ import annotations

import asyncio
import io
import shlex
import shutil
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from ..policy import Action

IMAGE = "nightshift-sandbox-runner:py312"
DOCKERFILE = """FROM python:3.12-slim
RUN pip install --no-cache-dir pytest
RUN useradd -m runner
USER runner
WORKDIR /work
"""

FetchTarball = Callable[[str, str], Awaitable[bytes]]


@dataclass
class SandboxConfig:
    backend: str = "docker"
    test_command: str = "python -m pytest -q -p no:cacheprovider"
    timeout_seconds: int = 180
    memory: str = "512m"
    cpus: str = "1"


def extract_tarball(data: bytes, dest: Path) -> Path:
    """Extract a GitHub tarball safely and return the repo root inside it."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        tf.extractall(dest, filter="data")
    children = [p for p in dest.iterdir() if p.is_dir()]
    return children[0] if len(children) == 1 else dest


def apply_files(root: Path, files: list[dict]) -> None:
    for f in files:
        rel = Path(str(f["path"]).replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"unsafe path {rel}")
        target = root / rel
        if f.get("content") is None:
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f["content"], encoding="utf-8", newline="\n")


async def _run(cmd: list[str], timeout: float, cwd: Path | None = None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


class Sandbox:
    def __init__(self, cfg: SandboxConfig, fetch_tarball: FetchTarball, solari: object | None = None) -> None:
        self.cfg = cfg
        self.fetch_tarball = fetch_tarball
        self.solari = solari
        self._image_ready = False

    async def _ensure_image(self) -> None:
        if self._image_ready:
            return
        code, _ = await _run(["docker", "image", "inspect", IMAGE], 30)
        if code != 0:
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
                code, out = await _run(["docker", "build", "-t", IMAGE, d], 600)
                if code != 0:
                    raise RuntimeError(f"could not build sandbox image: {out[-500:]}")
        self._image_ready = True

    async def run(self, action: Action) -> dict:
        """params: ref (commit sha), files (patch, optional)"""
        ref = action.params["ref"]
        files = action.params.get("files") or []
        tmp = Path(tempfile.mkdtemp(prefix="nightshift-sbx-"))
        try:
            root = extract_tarball(await self.fetch_tarball(action.repo, ref), tmp)
            apply_files(root, files)
            if self.cfg.backend == "solari" and self.solari is not None:
                code, out = await self.solari.run_tests(root, self.cfg.test_command, self.cfg.timeout_seconds)  # type: ignore[attr-defined]
            elif self.cfg.backend == "local":
                # dev/test only: no isolation. Runs with the current interpreter.
                argv = shlex.split(self.cfg.test_command)
                if argv and argv[0] in ("python", "python3"):
                    argv[0] = sys.executable
                code, out = await _run(argv, self.cfg.timeout_seconds, cwd=root)
            else:
                await self._ensure_image()
                cmd = [
                    "docker", "run", "--rm",
                    "--network", "none",
                    "--memory", self.cfg.memory, "--cpus", self.cfg.cpus, "--pids-limit", "256",
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "-e", "PYTHONDONTWRITEBYTECODE=1",
                    "-v", f"{root.resolve()}:/work",
                    "-w", "/work",
                    IMAGE, "sh", "-c", self.cfg.test_command,
                ]
                code, out = await _run(cmd, self.cfg.timeout_seconds + 30)
            return {"passed": code == 0, "exit_code": code, "backend": self.cfg.backend, "output": out[-4000:]}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
