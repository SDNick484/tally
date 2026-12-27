"""What ha-deploy's release mode needs: /healthz naming the running commit, and deploy/ in step
with the installer. deploy/rehearse.sh runs the real thing in CI."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from tally import app as app_module
from tally.app import create_app

REPO = Path(__file__).parent.parent
A, B = "0123456789abcdef0123456789abcdef01234567", "f" * 40


@pytest.fixture
def commit_file(tmp_path, monkeypatch):
    path = tmp_path / "COMMIT"
    monkeypatch.setattr(app_module, "COMMIT_FILE", path)
    return path


def test_healthz_reads_the_commit_on_every_request(make_settings, commit_file):
    client = create_app(make_settings()).test_client()
    for commit in (A, B):
        commit_file.write_text(f"{commit}\nexample/tally\n")
        answer = client.get("/healthz").json
        assert answer == {"status": "ok", "commit": commit, "repo": "example/tally"}


@pytest.mark.parametrize("text", [b"", b"\n", A[:7].encode(), A.upper().encode(), b"\xff\xfe"])
def test_a_commit_file_without_a_commit_counts_as_none(make_settings, commit_file, text):
    commit_file.write_bytes(text)
    answer = create_app(make_settings()).test_client().get("/healthz").json
    assert answer == {"status": "ok", "commit": None, "repo": None}


def test_a_broken_database_names_no_commit(make_settings, commit_file, tmp_path):
    """ha-deploy counts a 503 with the right commit as deployed, and this must roll back."""
    commit_file.write_text(f"{A}\nexample/tally\n")
    client = create_app(make_settings(DATA_DIR=str(tmp_path / "missing"))).test_client()
    answer = client.get("/healthz")
    assert answer.status_code == 503
    assert "commit" not in answer.json


def test_manifest_matches_the_installer():
    manifest = tomllib.loads((REPO / "deploy/app.toml").read_text())
    head = (REPO / "installer/setup-head.sh").read_text()
    assert manifest["apk_packages"] == re.search(r"^\tapk add (.+)$", head, re.M)[1].split()
    assert manifest["data_dirs"] == [re.search(r"^DATA_DIR_DEFAULT=(.+)$", head, re.M)[1]]
    # The same file name as the installer's, or the sync would run twice an hour.
    [job] = manifest["cron"]
    cron = f"/etc/periodic/{job['period']}/tally-{job['name']}"
    assert cron == re.search(r"^CRON=(.+)$", head, re.M)[1]
    for script in (job["script"], *manifest["init_scripts"].values(), manifest["build"][1]):
        assert (REPO / script).is_file()
    assert os.access(REPO / job["script"], os.X_OK)


def test_ignored_paths_exist_and_are_not_part_of_a_release():
    ignored = tomllib.loads((REPO / "deploy/app.toml").read_text())["ignore_paths"]
    assert [path for path in ignored if not (REPO / path).exists()] == []
    assert not {"tally", "LICENSE", "deploy", "deploy/build.sh"} & set(ignored)


def test_a_release_holds_what_the_installer_ships(tmp_path):
    env = {"PATH": os.environ["PATH"], "HADEPLOY_OUT": str(tmp_path)}
    subprocess.run(["sh", "deploy/build.sh"], cwd=REPO, env=env, check=True, timeout=30)
    built = {
        str(path.relative_to(tmp_path))
        for path in tmp_path.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    build = (REPO / "installer/build.sh").read_text()
    payload = set(re.search(r'PAYLOAD_FILES="\n(.+?)\n"', build, re.S)[1].split())
    # ha-deploy copies the init script itself.
    assert built == payload - {"deploy/tally.initd"}
