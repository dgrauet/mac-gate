import os
from pathlib import Path

import pytest

from conftest import Project
from mac_gate.boxes import VM
from mac_gate.proc import GateError


def test_large_file_reaches_the_vm_intact(project: Project, tmp_path: Path) -> None:
    data = os.urandom(22_000_000)
    target = tmp_path / "copy"
    target.write_bytes(b"left over")
    with (tmp_path / "log").open("wb") as log, VM("macos-15", log) as vm:
        vm.put(str(target), data)
    assert target.read_bytes() == data


def test_failed_copy_is_an_error(project: Project, tmp_path: Path) -> None:
    with (
        (tmp_path / "log").open("wb") as log,
        VM("macos-15", log) as vm,
        pytest.raises(GateError),
    ):
        vm.put(str(tmp_path / "missing" / "copy"), b"data")


def test_unknown_runner_label_is_refused(project: Project, tmp_path: Path) -> None:
    with (tmp_path / "log").open("wb") as log, pytest.raises(GateError, match="no VM image"):
        VM("macos-13", log)
