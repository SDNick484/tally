"""Runs the installer's own shell functions against a temporary folder. Nothing here needs
root, and main() is never called."""

import base64
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
HEAD = REPO / "installer/setup-head.sh"
DUMP = "import json, os, sys; print(json.dumps([sys.argv[1:], dict(os.environ)]))"
SECRET = "sk-ant-admin01-made-up-for-tests"


@pytest.fixture
def shell(tmp_path):
    """Run shell code after the installer's functions, with its paths moved."""

    def run(code):
        script = f"""
            . '{HEAD}'
            APP_DIR='{REPO}' CONF='{tmp_path}/conf' INIT='{tmp_path}/init' CRON='{tmp_path}/cron'
            chown() {{ :; }}
            {code}
        """
        done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        return done.stdout

    return run


def test_new_conf_is_private_and_complete(shell, tmp_path):
    shell("write_conf")
    conf = tmp_path / "conf"
    assert conf.stat().st_mode & 0o777 == 0o640
    assert shell("setting PORT; echo; setting LAN_CIDRS").splitlines()[0] == "8795"
    before = conf.read_text()
    shell("write_conf")
    assert conf.read_text() == before


def test_existing_conf_keeps_its_values(shell, tmp_path):
    conf = tmp_path / "conf"
    old = "# mine\nexport PORT=9001\nAPI_TOKEN=''\nCREDIT_USD=\"40\" # half"
    conf.write_text(old)
    shell("write_conf")
    text = conf.read_text()
    assert text.startswith(old + "\n")
    for name in ("PORT", "API_TOKEN", "CREDIT_USD", "CYCLE_DAY"):
        assert len(re.findall(rf"^(?:export )?{name}=", text, re.M)) == 1
    assert "# Day of the month the credit renews, 1 to 31.\nCYCLE_DAY='1'\n" in text
    assert shell("setting PORT") == "9001"


def test_unset_settings_are_listed_without_values(shell, tmp_path):
    (tmp_path / "conf").write_text(f"ANTHROPIC_ADMIN_KEY='{SECRET}'\n")
    listed = shell("write_conf; print_unset")
    assert "API_TOKEN" in listed
    assert "ANTHROPIC_ADMIN_KEY" not in listed
    assert "PORT" not in listed
    assert SECRET not in listed


def run_service_script(shell, tmp_path, which, run):
    """Run the init or cron script with ``python`` standing in for the real command, and
    return the arguments and environment that the command got."""
    (tmp_path / "conf").write_text(
        f"ANTHROPIC_ADMIN_KEY='{SECRET}'\nPORT='9001'\n"
        "APP_ALIASES='My Key=my app,cookbooks-ask=cookbooks'\n"
    )
    shell(f"write_{which}")
    script = (tmp_path / which).read_text()
    script = script.replace("/etc/conf.d/tally", f"{tmp_path}/conf")
    script = script.replace("/opt/tally", str(tmp_path))
    script = script.replace("/var/log/tally.log", f"{tmp_path}/log")
    (tmp_path / "dump.py").write_text(DUMP)
    dump = f"'{sys.executable}' '{tmp_path}/dump.py'"
    su = tmp_path / "su"
    su.write_text(f'#!/bin/sh\nexec {dump} su "$@"\n')
    su.chmod(0o755)
    done = subprocess.run(
        ["sh", "-c", run.format(script=script, dump=dump)],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
    )
    assert done.returncode == 0, done.stderr
    output = done.stdout or (tmp_path / "log").read_text()
    return json.loads(output)


def test_init_script_runs_the_release_when_there_is_one(shell, tmp_path):
    """And the release itself, not the link: a process must not see the next one's files."""
    (tmp_path / "conf").write_text("PORT='9001'\n")
    script = (REPO / "deploy/tally.initd").read_text()
    script = script.replace("/etc/conf.d/tally", f"{tmp_path}/conf")
    script = script.replace("/opt/tally", str(tmp_path))
    show = f"{script}\necho $directory"
    assert shell(show).strip() == str(tmp_path)
    assert shell("APP_DIR=$(dirname $CONF); adopted || echo no").strip() == "no"
    release = tmp_path / "releases/abc"
    release.mkdir(parents=True)
    (tmp_path / "current").symlink_to("releases/abc")
    assert shell(show).strip() == str(release)
    assert shell("APP_DIR=$(dirname $CONF); adopted && echo yes").strip() == "yes"


@pytest.mark.parametrize(
    ("which", "run"),
    [
        # OpenRC evaluates command_args in just this way.
        ("init", "{script}\neval {dump} $command_args"),
        ("cron", "{script}"),
    ],
)
def test_settings_reach_the_process(shell, tmp_path, which, run):
    arguments, environment = run_service_script(shell, tmp_path, which, run)
    assert environment["ANTHROPIC_ADMIN_KEY"] == SECRET
    assert environment["APP_ALIASES"] == "My Key=my app,cookbooks-ask=cookbooks"
    assert not any(SECRET in argument for argument in arguments)
    if which == "init":
        assert arguments[-3:] == ["--bind", "0.0.0.0:9001", "tally.app:create_app()"]
    else:
        assert arguments == ["su", "-s", "/bin/sh", "tally", "-c", "exec python3 -m tally sync"]


def test_payload_is_the_app():
    """Every module and the init script are in the installer, unchanged. Fails when dist/ needs
    a rebuild."""
    built = (REPO / "dist/setup-tally.sh").read_text()
    assert built.startswith(HEAD.read_text())
    assert built.endswith('\nPAYLOAD\n}\n\nmain "$@"\n')
    encoded = built.partition("<<'PAYLOAD'\n")[2].partition("\nPAYLOAD\n")[0]
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(encoded))) as tar:
        packed = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    app = {
        str(path.relative_to(REPO)): path.read_bytes()
        for path in (REPO / "tally").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    others = {name: (REPO / name).read_bytes() for name in ("LICENSE", "deploy/tally.initd")}
    assert packed == {**others, **app}
