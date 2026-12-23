"""Local shell simulations: never run the installer, Docker or host setup."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from support.tls_server import tls_server

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/pre-blind"


def shell(body: str, work: Path) -> subprocess.CompletedProcess[str]:
    # Load function definitions only, excluding all top-level setup and dispatch.
    source = SCRIPT.read_text().split("# --- configuration table", 1)[1]
    source = "# --- configuration table" + source.split("\ntrap '", 1)[0]
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", source + "\n" + body],
        cwd=ROOT,
        # The check snippets import the installer, so run them with the interpreter
        # running the tests rather than whatever python3 is first on PATH.
        env={**os.environ, "SIM_WORK": str(work), "TEST_PYTHON": sys.executable},
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result


def test_gops_matrix_listing_simulation(tmp_path: Path) -> None:
    result = shell(
        r"""
PRE_BLIND_STAGES=matrix
PRE_BLIND_CONFIGS="dock-attic dock-gops"
GARDEN_DOMAIN=example.test
run_dir=$SIM_WORK
printf 'SIMULATION stages=%s configs=%s\n' "$PRE_BLIND_STAGES" "$PRE_BLIND_CONFIGS"
for name in $PRE_BLIND_CONFIGS; do
  printf '%s %s %s %s %s %s\n' "$name" "$(config_mode "$name")" "$(config_feature "$name")" "$(config_port "$name")" "$(config_garden_port "$name")" "$(config_garden_host "$name")"
  [[ $(install_args "$name") == "--non-interactive --mode docker --name $name --port $(config_port "$name")" ]]
done
[[ $(config_garden_dir dock-gops) == "$HOME/garden-tls-dock-gops" ]]
garden_configured dock-gops
if garden_configured dock-attic; then exit 1; fi
any_garden_configured
for fn in garden_configured any_garden_configured garden_operations_source garden_state garden_container garden_python garden_version garden_data_has garden_messages garden_message_checks garden_refusal garden_backup_config garden_operations_config garden_interruption_config garden_token_status garden_remove_config; do
  declare -F "$fn"
done
installer() { echo 'unexpected installer call' >&2; return 99; }
docker() { echo 'unexpected Docker call' >&2; return 99; }
log() { :; }
install_config() { echo "install $1"; }
verify_config() { echo "verify $1"; }
restart_config() { echo "restart $1"; }
lifecycle_config() { echo "lifecycle $1"; }
store_ca_config() { echo "CA replacement $1"; }
garden_operations_config() { echo "Garden operations $1"; }
matrix
""",
        tmp_path,
    )
    assert "dock-attic docker attic 8221  " in result.stdout
    assert (
        "dock-gops docker attic 8224 8424 garden-dock-gops.example.test"
        in result.stdout
    )
    assert (
        "lifecycle dock-attic\nCA replacement dock-attic\nverify dock-gops"
        in result.stdout
    )
    assert "lifecycle dock-gops\nGarden operations dock-gops" in result.stdout
    assert "garden_remove_config" in result.stdout


@pytest.mark.parametrize(
    "config,mode",
    [
        ("disp-attic", "disposable"),
        ("nat-gops", "native"),
        ("kube-attic", "Kubernetes"),
    ],
)
def test_removed_mode_configurations_are_refused_first(
    tmp_path: Path, config: str, mode: str
) -> None:
    # The refusal comes before any output, run directory or host check. Should
    # it ever be lost, this must not become a real rehearsal: only the removed
    # name is selected, no stage matches, and PATH holds nothing but dirname,
    # so neither Docker, sudo nor the installer can be reached.
    tools = tmp_path / "bin"
    tools.mkdir()
    dirname = shutil.which("dirname")
    bash = shutil.which("bash")
    assert dirname and bash
    (tools / "dirname").symlink_to(dirname)
    result = subprocess.run(
        [bash, str(SCRIPT)],
        cwd=tmp_path,
        env={
            "PATH": str(tools),
            "HOME": str(tmp_path),
            "PRE_BLIND_CONFIGS": config,
            "PRE_BLIND_STAGES": "none",
        },
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 2, result.stderr
    assert f"removed with cairn-install's {mode} mode (v3.0.0)" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "configs,address,expected",
    [
        ("dock-attic", "", None),
        ("dock-attic dock-garden", "192.0.2.7", "passed"),
        ("dock-gops", "192.0.2.7", "passed"),
        ("dock-gops", "", "failed"),
    ],
)
def test_the_garden_address_is_checked_only_for_a_garden_configuration(
    tmp_path: Path, configs: str, address: str, expected: str | None
) -> None:
    result = shell(
        f"""
PRE_BLIND_CONFIGS="{configs}"
GARDEN_ADDRESS="{address}"
"""
        r"""
run_dir=$SIM_WORK
checks=$SIM_WORK/checks.jsonl
state_root=$SIM_WORK/state
revision=r run_id=i CLIENT_GUIDE=c DEPLOYMENT_GUIDE=d failed=0
systemctl() { :; }
docker() { :; }
sudo() { :; }
git() { :; }
block() { :; }
run_script() { cat; }
preflight >/dev/null
jq -r 'select(.name == "garden address resolved") | .outcome' "$checks"
jq -r 'select(.name == "clean checkout for image provenance") | .name' "$checks"
""",
        tmp_path,
    )
    assert result.stdout.splitlines() == [
        *([expected] if expected else []),
        "clean checkout for image provenance",
    ]


@pytest.mark.parametrize("mutate,expected", [(False, "passed"), (True, "failed")])
def test_refusal_check_detects_state_mutation(
    tmp_path: Path, mutate: bool, expected: str
) -> None:
    result = shell(
        r"""
run_dir=$SIM_WORK
state_root=$SIM_WORK/state
checks=$SIM_WORK/checks.jsonl
failed=0
mkdir -p "$run_dir/logs" "$state_root/dock-gops"
echo '{"status":"verified"}' >"$state_root/dock-gops/state.json"
installer() {
  echo "$*" >>"$SIM_WORK/calls"
  if [[ MUTATE == yes ]]; then echo ' ' >>"$state_root/dock-gops/state.json"; fi
  echo 'error [data_choice_required]: choose what happens to the data'
  return 2
}
garden_refusal dock-gops rollback-no-choice data_choice_required garden-upgrade --rollback
cat "$checks"
cat "$SIM_WORK/calls"
""".replace("MUTATE == yes", f"{'yes' if mutate else 'no'} == yes"),
        tmp_path,
    )
    expected_observed = "yes" if not mutate else "no"
    assert result.stdout.count(
        f'"observed":"{expected_observed}","outcome":"{expected}"'
    ) == (1 if mutate else 2)
    # Exit status and refusal code are recorded as passed either way.
    assert result.stdout.count('"outcome":"passed"') == (3 if not mutate else 2)
    assert "garden-upgrade --rollback --name dock-gops" in result.stdout


def test_second_source_changes_version_and_garden_fingerprint(tmp_path: Path) -> None:
    result = shell(
        r"""
run_dir=$SIM_WORK
garden_operations_source
"$TEST_PYTHON" - "$garden_source_b" <<'CHECK'
import sys
import tomllib
from pathlib import Path
from cairn_install.garden import garden_fingerprint
from cairn_install.garden_upgrade import _version
root = Path(sys.argv[1])
version = lambda path: tomllib.loads((path / "pyproject.toml").read_text())["project"]["version"]
assert _version(version(root)) > _version(version(Path.cwd()))
assert garden_fingerprint(root) != garden_fingerprint(Path.cwd())
print("different version and fingerprint")
CHECK
""",
        tmp_path,
    )
    assert "different version and fingerprint" in result.stdout


def test_backup_expects_a_verified_archive(tmp_path: Path) -> None:
    result = shell(
        r"""
run_dir=$SIM_WORK
installer_dir=$PWD
mkdir -p "$run_dir/logs"
garden_state() {
  case $2 in
    .garden.backup.phase) echo complete;;
    .garden.backup.archive) echo "$SIM_WORK/garden-backup-test.tar";;
  esac
}
record() { [[ $2 == "$3" ]]; }
run_step() { echo "$*"; }
garden_backup_config dock-gops
""",
        tmp_path,
    )
    assert "dock-gops-backup installer garden-backup" in result.stdout
    assert "dock-gops-backup-verify python3 -I" in result.stdout


@pytest.mark.parametrize("version,proceeds", [("0.7.20", False), ("0.8.0", True)])
def test_operations_require_a_release_candidate_checkout(
    tmp_path: Path, version: str, proceeds: bool
) -> None:
    result = shell(
        r"""
run_dir=$SIM_WORK
cd "$SIM_WORK"
printf '[project]\nversion = "VERSION"\n' > pyproject.toml
finding() { echo "finding: $1"; }
run_step() { echo "step: $1"; return 1; }
garden_operations_config dock-gops || true
""".replace("VERSION", version),
        tmp_path,
    )
    assert ("step: dock-gops-upgrade-source" in result.stdout) is proceeds
    assert (
        "finding: dock-gops needs a 0.8.0+ checkout" in result.stdout
    ) is not proceeds


@pytest.mark.parametrize("replacement", [False, True])
def test_interruption_requires_the_same_journal(
    tmp_path: Path, replacement: bool
) -> None:
    # This is a fake process and local journal, with the real phase watcher.
    installer = tmp_path / "cairn-install"
    installer.write_text(
        """#!/usr/bin/env python3
import json
import os
import signal
import sys
import time
from pathlib import Path
path = Path(os.environ["SIM_WORK"]) / "state/dock-gops/state.json"
state = json.loads(path.read_text())
if state["garden"]["upgrade"]["id"] == "old":
    state["garden"]["upgrade"] = {"id": "interrupted", "direction": "upgrade", "phase": "staged"}
    def stop(*args):
        state["status"] = "interrupted"
        path.write_text(json.dumps(state))
        sys.exit(130)
    signal.signal(signal.SIGTERM, stop)
    path.write_text(json.dumps(state))
    time.sleep(10)
    sys.exit(98)
journal = state["garden"]["upgrade"]
if os.environ.get("SIM_REPLACE") == "yes":
    journal["id"] = "replacement"
journal["phase"] = "complete"
state["status"] = "verified"
state["garden"]["upgrades"].append({"id": journal["id"]})
path.write_text(json.dumps(state))
"""
    )
    installer.chmod(0o700)
    result = shell(
        r"""
run_dir=$SIM_WORK
state_root=$SIM_WORK/state
checks=$SIM_WORK/checks.jsonl
installer_dir=$SIM_WORK
check_dir=$PWD/tests/acceptance/installer
garden_source_b=$SIM_WORK/source
failed=0
export SIM_REPLACE=REPLACE
mkdir -p "$run_dir/logs" "$state_root/dock-gops"
echo '{"garden":{"upgrade":{"id":"old"},"upgrades":[]}}' >"$state_root/dock-gops/state.json"
installer() { "$SIM_WORK/cairn-install" "$@"; }
garden_messages() { :; }
garden_message_checks() { :; }
garden_interruption_config dock-gops G0
cat "$checks"
""".replace("SIM_REPLACE=REPLACE", f"SIM_REPLACE={'yes' if replacement else 'no'}"),
        tmp_path,
    )
    expected = "failed" if replacement else "passed"
    lines = result.stdout.splitlines()
    check = next(line for line in lines if '"name":"dock-gops rerun retains' in line)
    assert f'"outcome":"{expected}"' in check


@pytest.mark.parametrize("content", [None, "{", '{"content": ""}', '{"content": 7}'])
def test_missing_or_malformed_message_never_matches(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        (tmp_path / "messages/dock-gops").mkdir(parents=True)
        (tmp_path / "messages/dock-gops/M1.json").write_text(content)
    result = shell(
        r"""
run_dir=$SIM_WORK
state_root=$SIM_WORK/state
mkdir -p "$state_root/dock-gops/instance/garden/data"
printf 'any stored bytes\n' >"$state_root/dock-gops/instance/garden/data/state.db"
# The real probe, run on local files instead of the Garden data volume.
garden_python() { local probe=$2; shift 3; python3 -c "$probe" "$SIM_WORK/state/dock-gops/instance/garden" "$@"; }
echo "nonce=[$(message_nonce dock-gops M1)]"
echo "found=$(garden_data_has dock-gops data "$(message_nonce dock-gops M1)")"
""",
        tmp_path,
    )
    assert "nonce=[]" in result.stdout
    assert "found=no" in result.stdout


def test_participant_token_removed_when_garden_remove_fails(tmp_path: Path) -> None:
    result = shell(
        r"""
run_dir=$SIM_WORK
state_root=$SIM_WORK/state
mkdir -p "$state_root/dock-gops/instance/garden/profiles/spike"
printf 'token' >"$state_root/dock-gops/instance/garden/profiles/spike/agent.token"
printf '{"garden":{"options":{}}}' >"$state_root/dock-gops/state.json"
garden_token_status() { stat -c 'mode=%a' "$2"; }
record() { echo "record $1 -> $3"; }
run_step() { [[ $1 != dock-gops-garden-remove ]]; }
status=0; garden_remove_config dock-gops || status=$?
echo "status=$status"
ls "$run_dir" | grep -c old-participant || true
""",
        tmp_path,
    )
    assert "token initially accepted -> mode=600" in result.stdout
    assert "status=1" in result.stdout
    assert "rejected" not in result.stdout
    assert result.stdout.rstrip().endswith("0")


@pytest.mark.parametrize(
    "existing,owned",
    [
        ("bin/garden", False),
        ("bin/garden-config", False),
        ("bin/garden-session", False),
        ("share/garden", False),
        ("dangling", False),
        ("bin/garden-config", True),
    ],
)
def test_foreign_adapter_install_is_never_replaced(
    tmp_path: Path, existing: str, owned: bool
) -> None:
    result = shell(
        r"""
HOME=$SIM_WORK
adapter_marker="$HOME/.local/state/cairn-pre-blind/garden-adapter-owned"
# The script's own list, so removal and the guard cannot drift apart.
eval "$(sed -n '/^adapter_paths=(/,/)$/p' scripts/pre-blind)"
mkdir -p "$HOME/.local/bin" "$HOME/.local/share"
case EXISTING in
  dangling) ln -s "$HOME/missing" "$HOME/.local/bin/garden-session";;
  *) printf 'foreign' >"$HOME/.local/EXISTING";;
esac
[[ OWNED == 0 ]] || { mkdir -p "${adapter_marker%/*}"; : >"$adapter_marker"; }
finding() { echo "finding: $1"; }
run_step() { echo "step: $1"; return 7; }
# Exercise only the guarded adapter block of prereqs, up to the first build.
guarded=$(sed -n '/# Adapter binary for participant verification/,/run_step garden-build/p' scripts/pre-blind)
eval "adapter_block() { $guarded
}"
status=0; adapter_block || status=$?
echo "status=$status"
echo "marker=$([[ -e $adapter_marker ]] && echo yes || echo no)"
""".replace("EXISTING", existing).replace("OWNED", "1" if owned else "0"),
        tmp_path,
    )
    if owned:
        assert "step: garden-build" in result.stdout
        assert "finding" not in result.stdout
    else:
        assert "finding: existing Garden adapter in ~/.local" in result.stdout
        assert "step: garden-build" not in result.stdout
        # A refusal never vouches for the foreign files, so removal keeps them.
        assert "marker=no" in result.stdout


def test_the_garden_tls_checks_write_no_key_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script's own first lines, then its real checks of a local listener."""
    keylog = tmp_path / "keys.log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    preamble = SCRIPT.read_text().split('\ncd "$(dirname', 1)[0]
    with tls_server(tmp_path) as server:
        port = server.url.rsplit(":", 1)[1]
        shutil.copy(server.cafile, tmp_path / "internal-ca.pem")
        result = shell(
            preamble
            + rf"""
state_root=$SIM_WORK/state
mkdir -p "$state_root/sim/instance/garden/profiles"
config_garden_host() {{ echo 127.0.0.1; }}
config_garden_port() {{ echo {port}; }}
config_garden_dir() {{ echo "$SIM_WORK"; }}
record() {{ echo "$1 = $3"; }}
verify_garden sim
""",
            tmp_path,
        )
    # The listener answers every request with 500.
    assert "sim garden unauthenticated request = 500" in result.stdout
    assert not keylog.exists()
