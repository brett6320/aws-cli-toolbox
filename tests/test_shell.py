import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "shell" / "aws-toolbox.functions"


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_assume_role_wrapper_rejects_format(shell, tmp_path):
    if not shutil.which(shell):
        pytest.skip(f"{shell} not installed")
    # Fake aws-toolbox that would emit something dangerous if ever called.
    fake = tmp_path / "aws-toolbox"
    fake.write_text("#!/bin/sh\necho 'export PWNED=1'\n")
    fake.chmod(0o755)
    cmd = f'PATH={tmp_path}:$PATH; source {SCRIPT}; aws-assume-role Admin --format fish; echo "rc=$? pwned=${{PWNED:-}}"'
    out = subprocess.run([shell, "-c", cmd], capture_output=True, text=True)
    assert "rc=2 pwned=" in out.stdout


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_assume_role_wrapper_does_not_eval_on_failure(shell, tmp_path):
    if not shutil.which(shell):
        pytest.skip(f"{shell} not installed")
    fake = tmp_path / "aws-toolbox"
    fake.write_text("#!/bin/sh\necho 'export PWNED=1'\nexit 1\n")
    fake.chmod(0o755)
    cmd = f'PATH={tmp_path}:$PATH; source {SCRIPT}; aws-assume-role Admin; echo "rc=$? pwned=${{PWNED:-}}"'
    out = subprocess.run([shell, "-c", cmd], capture_output=True, text=True)
    assert "rc=1 pwned=" in out.stdout


def test_sso_refresh_completion_offers_only_hand_written_names(tmp_path):
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")
    cfg = tmp_path / "config"
    cfg.write_text(
        "[default]\nregion = us-east-1\n\n"
        "[sso-session acme]\nsso_start_url = https://acme.awsapps.com/start\nsso_region = us-east-1\n\n"
        "[profile acme-sso-ro]\nsso_session = acme\nsso_account_id = 111111111111\nsso_role_name = ReadOnly\n\n"
        "[profile main-org]\nsso_session = acme\n\n"
        "# BEGIN aws-toolbox managed profiles: acme (do not edit; regenerate with aws-sync-profiles)\n"
        "[profile acme-ops-ro]\nsso_session = acme\nsso_account_id = 222222222222\nsso_role_name = ReadOnly\n\n"
        "[profile acme-ops]\nrole_arn = arn:aws:iam::222222222222:role/Admin\nsource_profile = acme-sso-ro\n"
        "# END aws-toolbox managed profiles: acme\n\n"
        "[profile no-sso]\nsso_account_id = 444444444444\n\n"
        "[profile direct]\nsso_start_url = https://globex.awsapps.com/start\nsso_region = us-east-1\n"
        "sso_account_id = 333333333333\nsso_role_name = ReadOnly\n")
    cmd = (f"autoload -Uz compinit && compinit -u -D; AWS_CONFIG_FILE={cfg}; source {SCRIPT}; "
           "print -r -- L:$(_aws_base_names logins); print -r -- P:$(_aws_base_names profiles); "
           "print -r -- O:$(_aws_toolbox_orgs); print -r -- C:${_comps[aws-sso-refresh]}")
    toml = tmp_path / "toolbox.toml"
    toml.write_text('[sso]\nmain_org = "acme"\n\n[orgs.acme]\nsso_session = "acme"\n\n'
                    '[orgs.acme.short_names]\n"111111111111" = "core"\n\n[orgs.globex] # second\n')
    cmd = f"export AWS_TOOLBOX_CONFIG={toml}; " + cmd
    out = subprocess.run(["zsh", "-fc", cmd], capture_output=True, text=True).stdout.splitlines()
    assert out == ["L:acme acme-sso-ro direct", "P:acme-sso-ro default direct main-org no-sso",
                   "O:acme globex", "C:_aws_sso_refresh_complete"]
