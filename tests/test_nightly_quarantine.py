import os
import shutil
import subprocess
import venv
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.gc_memory import gc_old_quarantines


def test_denied_purge_is_reported_and_other_quarantines_continue(tmp_path: Path, capsys) -> None:
    denied = tmp_path / "vectors_gc_quarantine_20200101"
    available = tmp_path / "vectors_gc_quarantine_20200102"
    for directory in (denied, available):
        directory.mkdir()
        (directory / "segment").write_bytes(b"data")

    with patch("scripts.gc_memory.shutil.rmtree", side_effect=[PermissionError("denied"), None]) as purge:
        assert gc_old_quarantines("test", tmp_path, True, 7) == 4
    assert [call.args[0] for call in purge.call_args_list] == [denied, available]
    assert "deferred quarantine purge until next run: denied" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "nt", reason="Windows batch entry point")
def test_nightly_preserves_stage_failure_after_successful_gc(tmp_path: Path) -> None:
    job = tmp_path / "sync_kb_nightly.bat"
    shutil.copyfile(Path(__file__).resolve().parents[1] / job.name, job)
    (tmp_path / "memory").mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    venv.create(tmp_path / ".venv", with_pip=False)
    for name in ("rotate_branches", "sync_kb", "hti_index_all", "gc_memory"):
        (scripts / f"{name}.py").write_text(f"print('{name} ran')\n")
    command = [os.environ["COMSPEC"], "/d", "/c", job.name]
    subprocess.run(command, cwd=tmp_path, check=True)
    (scripts / "sync_kb.py").write_text("raise SystemExit(7)\n")
    result = subprocess.run(command, cwd=tmp_path, check=False)
    assert result.returncode == 1
    log = (tmp_path / "memory" / "sync_log.txt").read_text()
    assert "gc_memory ran" in log.split("ERROR: sync failed (exit 7)")[1]
