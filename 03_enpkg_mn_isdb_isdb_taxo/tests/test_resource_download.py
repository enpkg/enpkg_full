"""Tests of workflow/04_workflow_dl_ressources.sh, which fetches the ISDB resources."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "workflow" / "04_workflow_dl_ressources.sh"
RESOURCES = [
    Path("db_metadata/230106_frozen_metadata.csv.gz"),
    Path("db_spectra/isdb_pos_cleaned.pkl"),
]
FAKE_WGET = """#!/bin/sh
# Writes 100 bytes to the -O target, or to the URL's file name, then exits with $FAKE_WGET_STATUS
target=""
while [ $# -gt 0 ]; do
    case "$1" in
        -O) target="$2"; shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
    esac
done
[ -n "$target" ] || target=$(basename "$url")
head -c 100 /dev/zero > "$target"
exit "$FAKE_WGET_STATUS"
"""


@pytest.fixture
def stage(tmp_path):
    """Run the stage 04 script from a fresh repository root with a fake wget.

    ``run(status)`` makes every download write 100 bytes and exit with ``status``,
    4 being what wget returns when the transfer breaks off.
    """
    (tmp_path / "workflow").mkdir()
    shutil.copy(SCRIPT, tmp_path / "workflow" / SCRIPT.name)
    module = tmp_path / "03_enpkg_mn_isdb_isdb_taxo"
    module.mkdir()
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    wget = bin_directory / "wget"
    wget.write_text(FAKE_WGET)
    wget.chmod(0o755)

    def run(status):
        environment = dict(os.environ, PATH=f"{bin_directory}:{os.environ['PATH']}", FAKE_WGET_STATUS=str(status))
        return subprocess.run(
            ["sh", f"workflow/{SCRIPT.name}"], cwd=tmp_path, env=environment, capture_output=True, text=True
        )

    return run, module


def test_broken_download_fails_the_stage_and_leaves_no_resource(stage):
    run, module = stage
    finished = run(4)
    assert finished.returncode != 0
    assert [resource for resource in RESOURCES if (module / resource).exists()] == []


def test_completed_downloads_are_moved_into_place(stage):
    run, module = stage
    run(4)
    finished = run(0)
    assert finished.returncode == 0
    assert [(module / resource).stat().st_size for resource in RESOURCES] == [100, 100]
    assert sorted(path.name for path in module.rglob("*.part")) == []
