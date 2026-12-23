"""Where the steps run: a disposable macOS VM, or a temporary directory of this Mac."""

import contextlib
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import IO, Self

from mac_gate.proc import GateError, out

IMAGES = {
    "macos-15": "ghcr.io/cirruslabs/macos-sequoia-base:latest",
}
# GitHub's standard arm64 runner: 3 cores, 7 GB.
VM_CPU, VM_MEMORY_MB = "3", "7168"
BOOT_TIMEOUT = 240
STEP_PATH = "/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class Host:
    """A temporary directory of this Mac, with a minimal environment."""

    kind = "host"
    tmp: str

    def __init__(self, runs_on: str, log: IO[bytes]) -> None:
        self.log = log

    def __enter__(self) -> Self:
        self.tmp = tempfile.mkdtemp(prefix="mac-gate-")
        return self

    def __exit__(self, *exc: object) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def argv(self, *cmd: str, stdin: bool = False) -> list[str]:
        env = [f"HOME={Path.home()}", f"PATH={STEP_PATH}", f"TMPDIR={self.tmp}"]
        return ["env", "-i", *env, *cmd]

    def put(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)

    def system(self) -> str:
        """Describe the system the steps run on, as published with the status."""
        query = "sw_vers -productVersion; sysctl -n machdep.cpu.brand_string"
        version, chip = out(*self.argv("sh", "-c", query)).splitlines()
        return f"{self.kind}, macOS {version}, {chip}"

    def run(self, script: str, cwd: str) -> int:
        """Run a script the way GitHub does (`bash -e`), log its output, return its code."""
        path = f"{self.tmp}/venv/bin:{STEP_PATH}"
        head = (
            f"export PATH={shlex.quote(path)} GATE_TMP={shlex.quote(self.tmp)}\n"
            f"export CI=true GITHUB_ACTIONS=true\ncd {shlex.quote(cwd)}\n"
        )
        self.put(f"{self.tmp}/step.sh", f"{head}{script}\n".encode())
        with subprocess.Popen(
            self.argv("bash", "-e", f"{self.tmp}/step.sh"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as p:
            assert p.stdout is not None
            try:
                for line in p.stdout:
                    self.log.write(line)
                    self.log.flush()
            except BaseException:
                p.kill()  # or leaving the block would wait for the step to finish
                raise
        return p.returncode


class VM(Host):
    """Disposable clone of a macOS image. No folder, clipboard or token is shared."""

    kind = "VM"

    def __init__(self, runs_on: str, log: IO[bytes]) -> None:
        super().__init__(runs_on, log)
        if runs_on not in IMAGES:
            raise GateError(f"no VM image declared for runs-on: {runs_on}")
        self.image = IMAGES[runs_on]
        if not shutil.which("tart"):
            raise GateError("tart is not installed, see https://tart.run")
        if self.image not in out("tart", "list", "--quiet").splitlines():
            raise GateError(
                f"image missing, download it first (about 30 GB): tart pull {self.image}"
            )
        self.name = f"mac-gate-{os.getpid()}-{time.time_ns()}"
        self.proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> Self:
        try:
            out("tart", "clone", self.image, self.name)
            out("tart", "set", self.name, "--cpu", VM_CPU, "--memory", VM_MEMORY_MB)
            self.proc = subprocess.Popen(
                ["tart", "run", self.name, "--no-graphics", "--no-audio", "--no-clipboard"],
                stdin=subprocess.DEVNULL,
                stdout=self.log,
                stderr=self.log,
            )
            self._wait_for_boot(self.proc)
            self.tmp = out(*self.argv("mktemp", "-d"))
        except BaseException:
            self.__exit__()
            raise
        return self

    def _wait_for_boot(self, proc: subprocess.Popen[bytes]) -> None:
        deadline = time.monotonic() + BOOT_TIMEOUT
        while subprocess.run(self.argv("true"), capture_output=True).returncode:
            if proc.poll() is not None:
                raise GateError(f"the VM stopped while booting, log: {self.log.name}")
            if time.monotonic() > deadline:
                raise GateError(f"the VM did not boot within {BOOT_TIMEOUT} s")
            time.sleep(1)

    def __exit__(self, *exc: object) -> None:
        subprocess.run(["tart", "stop", self.name], capture_output=True)
        if self.proc:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=60)
            self.proc.kill()
        subprocess.run(["tart", "delete", self.name], capture_output=True)

    def argv(self, *cmd: str, stdin: bool = False) -> list[str]:
        return ["tart", "exec", *(["-i"] if stdin else []), self.name, *cmd]

    def put(self, path: str, data: bytes) -> None:
        cmd = self.argv("sh", "-c", f"cat > {shlex.quote(path)}", stdin=True)
        if subprocess.run(cmd, input=data, capture_output=True).returncode:
            raise GateError(f"copy to the VM failed: {path}")
        size = int(out(*self.argv("sh", "-c", f"wc -c < {shlex.quote(path)}")))
        if size != len(data):
            raise GateError(f"copy to the VM truncated: {size} of {len(data)} bytes")
