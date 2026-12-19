"""Exercise host transport, complete payload handoff, and rendered guest bootstrap."""

import base64
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
TF = shutil.which("terraform") or str(Path.home() / ".cache/kvm-runner-tools/terraform")
ISO_TOOLS = Path.home() / ".cache/kvm-runner-tools/genisoimage/usr/bin"
DELIVERY_ID = "72d3162e-cc78-11e3-81ab-4c9367dc0958"


def payload():
    return {
        "schema_version": 2, "capacity_key": "456:300:100:1", "organization": "example-org", "installation_id": 456,
        "delivery_id": DELIVERY_ID,
        "runs-on": "ubuntu-latest-kong", "repository": {"full_name": "example-org/repo"},
        "job": {"id": 100, "run_id": 200, "name": "build", "workflow_name": "CI"},
        "registration": {"scope": "organization", "url": "https://github.com/example-org",
                         "token": "secret-registration-token", "expires_at": "2099-01-01T00:00:00Z",
                         "labels": ["self-hosted", "Linux", "X64", "ubuntu-latest-kong"], "ephemeral": True},
        "lease": {"receipt_handle": "secret-receipt", "visibility_timeout_seconds": 900},
    }


def bash(script, env=None, cwd=None, check=True):
    return subprocess.run(["bash", "-c", script], text=True, capture_output=True,
                          env={**os.environ, **(env or {})}, cwd=cwd, check=check)


def render(tmp_path, value, runner_group=""):
    if not Path(TF).is_file():
        pytest.skip("Terraform is required to render the guest template")
    values = {"CA_CERT": (ROOT / "kong-bazel-cache-ca.crt").read_text(),
              "CONFIG_B64": base64.b64encode(json.dumps({
        "payload": value, "settings": {"runner_version": "2.337.0", "runner_group": runner_group,
                                     "runner_name": "test-host-worker-1"}
    }).encode()).decode()}
    values_file = tmp_path / "template-values.json"
    values_file.write_text(json.dumps(values))
    expression = f'base64encode(templatefile({json.dumps(str(ROOT / "cloud-init.sh.tmpl"))}, jsondecode(file({json.dumps(str(values_file))}))))'
    result = subprocess.run([TF, "console"], input=expression, cwd=tmp_path,
                            text=True, capture_output=True, check=True)
    return base64.b64decode(json.loads(result.stdout)).decode()


@pytest.mark.parametrize("runs_on", ["ubuntu-latest-kong", "ubuntu-latest-arm64-kong"])
@pytest.mark.parametrize("jq_version", ["system", "1.6"])
def test_large_payload_survives_tfvars_and_template_without_shell_evaluation(tmp_path, runs_on, jq_version):
    env = {}
    if jq_version == "1.6":
        jq = Path.home() / ".cache/kvm-runner-tools/jq-1.6"
        if not jq.is_file():
            pytest.skip("Cached jq 1.6 is required for the minimum-version compatibility check")
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin/jq").symlink_to(jq)
        env["PATH"] = str(tmp_path / "bin") + ":" + os.environ["PATH"]
    value = payload()
    value["runs-on"] = runs_on
    value["job"]["name"] = "build ' $(touch SHOULD_NOT_EXIST) ${HOME}\nUnicode: \u6d4b\u8bd5"
    value["extension"] = "x" * 180_000
    source = tmp_path / "payload.json"
    source.write_text(json.dumps(value))
    tfvars = tmp_path / "runner.tfvars.json"
    function = (ROOT / "loop.sh").read_text().split("function broker_pull() {", 1)[1].split("\n}\n", 1)[0]
    function = "function broker_pull() {" + function + "\n}"
    result = bash(f"""
        echoerr() {{ echo "$*" >&2; }}
        payload_file='{source}'
        payload_varfile='{tfvars}'
        RUNS_ON={runs_on}
        runs_on_pools=({runs_on})
        broker_url=https://example.invalid/pull
        REG_TOKEN_LAMBDA_APIKEY=test-key
        curl() {{
            request=$(cat)
            [[ $(printf '%s' "$request" | jq -r '.["runs-on"]') == "$RUNS_ON" ]] || return 1
            printf 200
        }}
        {function}
        broker_pull
    """, cwd=tmp_path, env=env)
    assert result.stderr == ""
    transferred = base64.b64decode(json.loads(tfvars.read_text())["runner_payload_b64"])
    assert json.loads(transferred) == value
    rendered = render(tmp_path, json.loads(transferred))
    guest = tmp_path / "guest.sh"
    guest.write_text(rendered)
    subprocess.run(["bash", "-n", guest], check=True)
    embedded = re.search(r"<<'CONFIG'\n(.*?)\nCONFIG", rendered, re.S).group(1)
    assert json.loads(base64.b64decode(embedded))["payload"] == value
    assert not (tmp_path / "SHOULD_NOT_EXIST").exists()


@pytest.mark.parametrize("payload_bytes", [None, 262144])
def test_actual_terraform_multipart_and_nocloud_iso_round_trip(tmp_path, payload_bytes):
    mkisofs = shutil.which("mkisofs") or str(ISO_TOOLS / "genisoimage")
    isoinfo = shutil.which("isoinfo") or str(ISO_TOOLS / "isoinfo")
    if not all(Path(tool).is_file() for tool in (TF, mkisofs, isoinfo)):
        pytest.skip("Terraform, mkisofs, and isoinfo are required for the ISO test")
    value = payload()
    if payload_bytes:
        value["extension"] = ""
        value["extension"] = "x" * (payload_bytes - len(json.dumps(value).encode()))
        assert len(json.dumps(value).encode()) == payload_bytes
    # Render the real data-source configuration with its real provider; only
    # libvirt upload and VM startup are outside this local media round trip.
    for name in ("variables.tf", "local.tf", "cloud-init.sh.tmpl", "cloud-init.yml", "kong-bazel-cache-ca.crt"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    data_source = (ROOT / "cloud_init.tf").read_text().split('data "cloudinit_config"', 1)[1]
    (tmp_path / "cloud_init.tf").write_text('data "cloudinit_config"' + data_source)
    (tmp_path / "main.tf").write_text('''
terraform {
  required_providers {
    cloudinit = { source = "hashicorp/cloudinit", version = "2.4.1" }
  }
}
output "media" {
  value = base64encode(data.cloudinit_config.main.rendered)
  sensitive = true
}
''')
    (tmp_path / "test.auto.tfvars.json").write_text(json.dumps({
        "name": "iso-test", "runnergroup": "Host Runners",
        "runner_payload_b64": base64.b64encode(json.dumps(value).encode()).decode(),
    }))
    subprocess.run([TF, "init", "-backend=false", "-input=false",
                    "-plugin-dir=" + str(ROOT / ".terraform/providers")],
                   cwd=tmp_path, capture_output=True, check=True)
    subprocess.run([TF, "apply", "-input=false", "-auto-approve"],
                   cwd=tmp_path, capture_output=True, check=True)
    output = subprocess.run([TF, "output", "-json", "media"], cwd=tmp_path,
                            capture_output=True, check=True)
    original = base64.b64decode(json.loads(output.stdout))
    (tmp_path / "user-data").write_bytes(original)
    (tmp_path / "meta-data").touch()
    (tmp_path / "network-config").touch()
    iso = tmp_path / "seed.iso"
    # Use exactly the flags used by libvirt provider 0.7.6.
    subprocess.run([mkisofs, "-output", str(iso), "-volid", "cidata", "-joliet", "-rock",
                    "user-data", "meta-data", "network-config"], cwd=tmp_path,
                   capture_output=True, check=True)
    readback = subprocess.run([isoinfo, "-i", str(iso), "-R", "-x", "/user-data"],
                              capture_output=True, check=True).stdout
    assert readback == original
    descriptor = subprocess.run([isoinfo, "-i", str(iso), "-d"], capture_output=True, check=True).stdout
    assert b"Volume id: cidata" in descriptor
    mime = BytesParser(policy=policy.default).parsebytes(readback)
    script = next(part.get_payload(decode=True) for part in mime.iter_parts()
                  if part.get_content_type() == "text/x-shellscript")
    subprocess.run(["bash", "-n"], input=script, capture_output=True, check=True)
    embedded = re.search(rb"<<'CONFIG'\n(.*?)\nCONFIG", script, re.S).group(1)
    assert json.loads(base64.b64decode(embedded))["payload"] == value
    assert json.loads(base64.b64decode(embedded))["settings"]["runner_group"] == "Host Runners"
    assert json.loads(base64.b64decode(embedded))["settings"]["runner_name"] == "iso-test"


@pytest.mark.parametrize("runner_group", ["Host Runners", ""])
@pytest.mark.parametrize("broker_payload", [True, False])
def test_guest_registration_uses_host_name_and_group(tmp_path, runner_group, broker_payload):
    value = payload()
    if not broker_payload:
        value.pop("schema_version")
    # A stale broker response must never override the host setting.
    value["registration"]["runner_group"] = "Old Broker Group"
    rendered = render(tmp_path, value, runner_group=runner_group)
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir()
    (bootstrap / "config.json").write_text(json.dumps({
        "payload": value, "settings": {"runner_group": runner_group, "runner_name": "test-host-worker-1"},
    }))
    runtime = rendered.split("set +x\n", 1)[1].split('\necho "Runner:', 1)[0]
    runtime = runtime.replace("/home/ubuntu/runner-config.json", str(bootstrap / "config.json"))
    config = tmp_path / "config.sh"
    config.write_text("#!/usr/bin/env python3\nimport json, pathlib, sys\n"
                      "pathlib.Path('args.json').write_text(json.dumps(sys.argv[1:]))\n"
                      "pathlib.Path('.runner').touch()\n")
    config.chmod(0o700)
    block = rendered.split('# Keep registration ephemeral', 1)[1].split('if [[ ! -f /home/ubuntu/actions-runner/.runner', 1)[0]
    block = '# Keep registration ephemeral' + block
    bash(runtime + "\nsend_logs() { :; }\nsend_metrics() { :; }\n" + block,
         cwd=tmp_path)
    args = json.loads((tmp_path / "args.json").read_text())
    for flag in ("--unattended", "--ephemeral"):
        assert flag in args
    assert ("--no-default-labels" in args) == broker_payload
    for flag, expected in (("--url", "https://github.com/example-org"),
                           ("--token", "secret-registration-token"),
                           ("--name", "test-host-worker-1")):
        assert args[args.index(flag) + 1] == expected
    assert len(args[args.index("--name") + 1]) <= 64
    if runner_group:
        assert args[args.index("--runnergroup") + 1] == runner_group
    else:
        assert "--runnergroup" not in args
    assert args[args.index("--labels") + 1] == ",".join(payload()["registration"]["labels"])
    assert "--replace" in args


@pytest.mark.parametrize("static_name", ["self-hosted-runner-2-worker-5", "self-hosted-runner-12-worker-16",
                                        "host-" + "x" * 70 + "-worker-600"])
def test_guest_runner_name_uses_static_host_slot_even_with_legacy_trace(tmp_path, static_name):
    value = payload()
    trace = "e57f1770-ceb5-11f1-9076-36058c072ea2"
    value["job"]["id"] = 120302862418
    value["trace_id"] = value["delivery_id"] = trace
    value["lease"]["message_id"] = trace
    # Old Lambda responses with a full GUID must also work during rollout.
    value["registration"]["runner_name"] = "capacity-120302862418-" + trace
    rendered = render(tmp_path, value)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"payload": value, "settings": {"runner_name": static_name}}))
    name_assignment = "RUNNER_NAME=" + rendered.split("RUNNER_NAME=", 1)[1].split("\nRUNNERGROUP=", 1)[0]
    script = 'payload_file=config.json\n' + name_assignment + '\nprintf "%s" "$RUNNER_NAME"\n'
    runner_name = bash(script, cwd=tmp_path).stdout
    assert runner_name == static_name[:64]
    assert len(runner_name) <= 64
    assert not set(runner_name).intersection('\"/:<>\\|*?')
    assert "120302862418" not in runner_name and trace[:18] not in runner_name


def test_guest_logs_forward_actual_runner_output_without_source_job_metadata(tmp_path):
    value = payload()
    value["job"]["name"] = 'build "quoted"\nnext line'
    rendered = render(tmp_path, value, runner_group="Host Runners")
    (tmp_path / "config.json").write_text(json.dumps({
        "payload": value, "settings": {"runner_group": "Host Runners", "runner_name": "test-host-worker-1"},
    }))
    runtime = rendered.split("set +x\n", 1)[1].split('\necho "Runner:', 1)[0]
    runtime = runtime.replace("/home/ubuntu/runner-config.json", str(tmp_path / "config.json"))
    runtime = runtime.replace('echo -n "$entry" > /dev/udp/$dd_host/10518', ":")
    detail = '2026-10-23 08:42:00Z: Running job: actual build "quoted"'
    result = bash(runtime + '\nsend_logs runner_log "$ACTUAL_LOG"\n', env={"ACTUAL_LOG": detail})
    entry = json.loads(result.stdout.removeprefix("Send logs ").removesuffix(" to 10.1.0.1\n"))
    assert entry["runner_log"] == detail
    assert not {"repo", "job", "job_id", "workflow", "trace_id", "metadata_source"}.intersection(entry)
    assert entry["runner_group"] == "Host Runners"
    assert entry["runner_name"] == "test-host-worker-1"
    assert value["registration"]["token"] not in result.stdout
    assert value["lease"]["receipt_handle"] not in result.stdout


def test_completion_hook_reads_actual_job_environment_and_original_duration(tmp_path):
    value = payload()
    value["job"]["name"] = 'build "quoted"\nnext|line,part'
    rendered = render(tmp_path, value, runner_group="Host Runners")
    (tmp_path / "config.json").write_text(json.dumps({
        "payload": value, "settings": {"runner_group": "Host Runners"},
    }))
    (tmp_path / "started").write_text("1000")
    hook = rendered.split("cat << 'EOF' > stop.sh\n", 1)[1].split("\nEOF\n", 1)[0]
    hook = hook.replace("/home/ubuntu/runner-config.json", str(tmp_path / "config.json"))
    hook = hook.replace("/tmp/job_start.ts", str(tmp_path / "started"))
    hook = hook.replace("/dev/udp/10.1.0.1/8125", str(tmp_path / "metric"))
    hook = hook.replace('echo -n "$metrics" >', 'printf "%s\\n" "$metrics" >>')
    bash("date() { echo 2000; }\n" + hook, env={
        "GITHUB_REPOSITORY": "actual/repo", "GITHUB_JOB": "actual-build", "GITHUB_WORKFLOW": "Actual Workflow",
    })
    packets = (tmp_path / "metric").read_text().splitlines()
    assert len(packets) == 2
    assert packets[0].startswith("github.actions.jobs.repo:1|c|#")
    assert packets[1].startswith("github.actions.jobs.duration:1000|ms|@1|#")
    for packet in packets:
        assert "repo:actual/repo" in packet
        assert "job:actual-build" in packet
        assert "workflow:Actual_Workflow" in packet
        assert "job_id:" not in packet and "example-org/repo" not in packet and "build_" not in packet
        assert "runner_group:Host_Runners" in packet
        assert "arch:" in packet


@pytest.mark.parametrize("state,shutdown", [
    ("no_log", False), ("idle", False), ("active", False),
    ("recent_progress", False), ("stalled_before_job_hook", True),
])
def test_ghasr97_stall_watchdog_preserves_original_diagnostic_signals(tmp_path, state, shutdown):
    rendered = render(tmp_path, payload())
    body = rendered.split("function runner_watchdog() {", 1)[1].split("\nrunner_watchdog &", 1)[0]
    script = "function runner_watchdog() {" + body
    script = script.replace("/home/ubuntu/actions-runner/_diag", str(tmp_path / "diag"))
    diag = tmp_path / "diag"
    diag.mkdir()
    if state != "no_log":
        log = diag / "Runner_test.log"
        log.write_text("Listening for Jobs\n" +
                       ("Acknowledging runner request\n" if state != "idle" else ""))
        modified = 2000 if state == "recent_progress" else 1000
        os.utime(log, (modified, modified))
    result = bash('''
        tick=2000
        date() { echo "$tick"; }
        sleep() { tick=$((tick + $1)); (( tick <= 2180 )) || exit 77; }
        send_metrics() { printf '%s\\n' "$*"; }
        send_logs() { printf '%s\\n' "$*"; }
        sudo() { printf 'shutdown:%s\\n' "$*"; }
        RUNNER_NAME=test-runner
    ''' + f"\npgrep() {{ {'return 0' if state == 'active' else 'return 1'}; }}\n" + script + "\nrunner_watchdog\n",
                  check=False)
    assert ("shutdown:poweroff" in result.stdout) == shutdown
    assert ("listener_stalled" in result.stdout) == shutdown
    assert result.returncode == (0 if shutdown else 77)


@pytest.mark.parametrize("diagnostic,shutdown", [
    (None, True),
    ("Runner.Listener process started\n", True),
    ("Listening for Jobs\n", False),
])
def test_ghasr97_provision_watchdog_preserves_listening_diagnostic(tmp_path, diagnostic, shutdown):
    rendered = render(tmp_path, payload())
    body = rendered.split("function provision_watchdog() {", 1)[1].split("\nprovision_watchdog &", 1)[0]
    script = "function provision_watchdog() {" + body
    script = script.replace("/home/ubuntu/actions-runner/_diag", str(tmp_path / "diag"))
    (tmp_path / "diag").mkdir()
    if diagnostic is not None:
        (tmp_path / "diag" / "Runner_test.log").write_text(diagnostic)
    result = bash('''
        sleep() { :; }
        send_metrics() { printf '%s\\n' "$*"; }
        send_logs() { printf '%s\\n' "$*"; }
        sudo() { printf 'shutdown:%s\\n' "$*"; }
        pgrep() { return 0; }
        RUNNER_NAME=test-runner
    ''' + script + "\nprovision_watchdog\n")
    assert ("shutdown:poweroff" in result.stdout) == shutdown
    assert ("never_listening" in result.stdout) == shutdown


CLAIM = "Job request 42 for plan 7f3 job 9c1 received."


def idle_watchdog_script(tmp_path):
    rendered = render(tmp_path, payload())
    body = rendered.split("function claim_count() {", 1)[1].split(
        "\nexport ACTIONS_RUNNER_HOOK_JOB_STARTED", 1)[0]
    # CI runs on these runners, so the recycle must never touch the real host.
    return ("function claim_count() {" + body).replace(
        "/tmp/idle_recycle", str(tmp_path / "idle_recycle"))


@pytest.mark.parametrize("state,shutdown", [
    ("idle", True),
    ("job_hook_ran", False),
    ("worker_running", False),
    ("job_request_received", False),
    ("acknowledged", False),
    ("claimed_during_confirm", False),
])
def test_ghasr107_idle_recycle_aborts_when_github_already_handed_over_a_job(tmp_path, state, shutdown):
    diag = tmp_path / "diag"
    diag.mkdir()
    log = diag / "Runner_test.log"
    script = idle_watchdog_script(tmp_path)
    script = script.replace("/home/ubuntu/actions-runner/_diag", str(diag))
    script = script.replace("/tmp/job_start.ts", str(tmp_path / "started"))

    log.write_text("Listening for Jobs\n")
    if state == "job_hook_ran":
        (tmp_path / "started").write_text("1000")
    elif state == "job_request_received":
        log.write_text(f"Listening for Jobs\n{CLAIM}\n")
    elif state == "acknowledged":
        log.write_text("Listening for Jobs\nAcknowledging runner request '42'.\n")

    # GitHub hands the job over after the deadline fires, inside the confirm window.
    arrival = (f"if [[ $naps == 2 ]]; then printf '{CLAIM}\\n' >> {log}; fi"
               if state == "claimed_during_confirm" else "")

    result = bash(f'''
        naps=0
        waits=""
        sleep() {{ naps=$((naps + 1)); waits="$waits $1"; {arrival} }}
        send_metrics() {{ printf '%s\\n' "$*"; }}
        send_logs() {{ printf '%s\\n' "$*"; }}
        sudo() {{ printf 'shutdown:%s\\n' "$*"; }}
        pgrep() {{ return {0 if state == "worker_running" else 1}; }}
        pkill() {{ printf 'pkill:%s\\n' "$1"; }}
        runner_is_up() {{ return 1; }}
        RUNNER_NAME=test-runner
    ''' + script + '''
        await_worker_or_recycle() { printf 'handoff\\n'; }
        idle_watchdog
        printf "waits:%s\\n" "$waits"
    ''')

    assert ("shutdown:poweroff" in result.stdout) == shutdown
    assert ("idle_timeout_aborted" in result.stdout) == (not shutdown)
    assert ("handoff" in result.stdout) == (not shutdown)
    # A runner with a job must never be signalled by the recycle.
    assert ("pkill:" in result.stdout) == shutdown

    # The deadline is jittered so spares booted together do not expire in lockstep.
    deadline = int(result.stdout.split("waits:", 1)[1].split()[0])
    assert 300 <= deadline < 420


@pytest.mark.parametrize("honours,signals", [
    ("INT", ["-INT"]),
    ("TERM", ["-INT", "-TERM"]),
    ("nothing", ["-INT", "-TERM"]),
])
def test_ghasr111_idle_recycle_takes_the_runner_offline_before_powering_off(tmp_path, honours, signals):
    diag = tmp_path / "diag"
    diag.mkdir()
    (diag / "Runner_test.log").write_text("Listening for Jobs\n")
    script = idle_watchdog_script(tmp_path).replace(
        "/home/ubuntu/actions-runner/_diag", str(diag))

    result = bash(f'''
        sent=""
        sleep() {{ :; }}
        send_metrics() {{ printf 'metric:%s\\n' "$*"; }}
        send_logs() {{ printf 'log:%s\\n' "$*"; }}
        sudo() {{ printf 'shutdown:%s\\n' "$*"; }}
        pgrep() {{ return 1; }}
        pkill() {{ sent="$sent $1"; printf 'pkill:%s\\n' "$1"; }}
        runner_is_up() {{ [[ "$sent" != *-{honours}* ]]; }}
        RUNNER_NAME=test-runner
    ''' + script + "\nidle_watchdog\n")

    out = result.stdout
    assert [line[len("pkill:"):] for line in out.splitlines() if line.startswith("pkill:")] == signals
    # Decide and announce first, then go offline, and only then power off.
    assert out.index("#type:idle_timeout") < out.index("pkill:-INT") < out.index("shutdown:poweroff")
    assert ("ignored SIGINT and SIGTERM" in out) == (honours == "nothing")
    assert (tmp_path / "idle_recycle").exists()


@pytest.mark.parametrize("marker,claimed,expected", [
    (False, False, ["jobs.completed"]),
    (True, False, []),
    (True, True, ["idle_timeout_raced"]),
])
def test_ghasr111_an_idle_recycle_exit_is_not_counted_as_a_completed_job(tmp_path, marker, claimed, expected):
    diag = tmp_path / "diag"
    diag.mkdir()
    (diag / "Runner_test.log").write_text("Listening for Jobs\n" + (f"{CLAIM}\n" if claimed else ""))
    (tmp_path / "run.sh").write_text("#!/bin/bash\nexit 0\n")
    (tmp_path / "run.sh").chmod(0o700)
    if marker:
        (tmp_path / "idle_recycle").touch()
    rendered = render(tmp_path, payload())
    functions = "function claim_count() {" + rendered.split("function claim_count() {", 1)[1].split(
        "\nexport ACTIONS_RUNNER_HOOK_JOB_STARTED", 1)[0]
    lifecycle = "export ACTIONS_RUNNER_HOOK_JOB_STARTED=" + rendered.split(
        "export ACTIONS_RUNNER_HOOK_JOB_STARTED=", 1)[1]
    script = (functions + lifecycle).replace(
        "/tmp/idle_recycle", str(tmp_path / "idle_recycle")).replace(
        "/tmp/job_start.ts", str(tmp_path / "started")).replace(
        "/home/ubuntu/actions-runner/_diag", str(diag))

    result = bash('''
        send_metrics() { printf 'metric:%s\\n' "$1${4:+ $4}"; }
        send_logs() { :; }
        sudo() { printf 'shutdown:%s\\n' "$*"; }
        pgrep() { return 1; }
        pkill() { printf 'pkill:%s\\n' "$1"; }
        RUNNER_NAME=test-runner
    ''' + script, cwd=tmp_path)

    metrics = [line[len("metric:"):] for line in result.stdout.splitlines() if line.startswith("metric:")]
    assert ["jobs.completed" if m == "jobs.completed" else m.rsplit("#type:", 1)[-1]
            for m in metrics if m == "jobs.completed" or "#type:" in m] == expected
    assert "pkill:" not in result.stdout
    assert "shutdown:poweroff" in result.stdout


@pytest.mark.parametrize("worker_appears,shutdown", [(True, False), (False, True)])
def test_ghasr107_claimed_job_without_a_worker_cannot_park_the_vm_forever(tmp_path, worker_appears, shutdown):
    diag = tmp_path / "diag"
    diag.mkdir()
    log = diag / "Runner_test.log"
    log.write_text(f"Listening for Jobs\n{CLAIM}\n")
    script = idle_watchdog_script(tmp_path).replace(
        "/home/ubuntu/actions-runner/_diag", str(diag))
    # GetJobMessageAsync retries 5 times over a 100s HTTP timeout with a 5-15s
    # backoff, so a working runner can legitimately take 560s to reach the
    # worker. Have it appear at 580s, past that ceiling, and it must survive.
    pgrep = "[[ $tick -ge 1580 ]]" if worker_appears else "return 1"

    result = bash(f'''
        tick=1000
        date() {{ echo "$tick"; }}
        sleep() {{ tick=$((tick + $1)); (( tick <= 4000 )) || exit 77; }}
        send_metrics() {{ printf '%s\\n' "$*"; }}
        send_logs() {{ printf '%s\\n' "$*"; }}
        sudo() {{ printf 'shutdown:%s\\n' "$*"; }}
        pgrep() {{ {pgrep}; }}
        RUNNER_NAME=test-runner
    ''' + script + '\nawait_worker_or_recycle\nprintf "endtick:%s\\n" "$tick"\n', check=False)

    assert ("shutdown:poweroff" in result.stdout) == shutdown
    assert ("claim_without_worker" in result.stdout) == shutdown
    assert result.returncode == 0

    endtick = int(result.stdout.split("endtick:", 1)[1].split()[0])
    if shutdown:
        # Never give up before the retry ceiling a healthy runner can hit.
        assert endtick - 1000 >= 560
    else:
        # A worker that turns up at 580s must not have been killed first.
        assert endtick - 1000 >= 580


def test_ghasr107_a_fresh_claim_restarts_the_wait_instead_of_powering_off(tmp_path):
    """A 404/409/422 on the job fetch puts the listener back in service, so the
    VM can be handed another job while this is still waiting. The claim line is
    never removed from the log, so the wait has to notice a *new* one."""
    diag = tmp_path / "diag"
    diag.mkdir()
    log = diag / "Runner_test.log"
    log.write_text(f"Listening for Jobs\n{CLAIM}\n")
    script = idle_watchdog_script(tmp_path).replace(
        "/home/ubuntu/actions-runner/_diag", str(diag))

    # GitHub hands over a second job 500s in, well before the first deadline.
    result = bash(f'''
        tick=1000
        date() {{ echo "$tick"; }}
        sleep() {{
            tick=$((tick + $1))
            if [[ $tick -eq 1500 ]]; then printf '{CLAIM}\\n' >> {log}; fi
            (( tick <= 4000 )) || exit 77
        }}
        send_metrics() {{ printf '%s\\n' "$*"; }}
        send_logs() {{ printf '%s\\n' "$*"; }}
        sudo() {{ printf 'shutdown:%s\\n' "$*"; }}
        pgrep() {{ return 1; }}
        RUNNER_NAME=test-runner
    ''' + script + '\nawait_worker_or_recycle\nprintf "endtick:%s\\n" "$tick"\n', check=False)

    endtick = int(result.stdout.split("endtick:", 1)[1].split()[0])
    # The original deadline was 1900; the fresh claim at 1500 must push it to 2400.
    assert endtick >= 2400, f"gave up at {endtick}, before the restarted deadline"
    assert "shutdown:poweroff" in result.stdout
    assert result.returncode == 0


@pytest.mark.parametrize("exit_status", [0, 17])
def test_foreground_runner_exit_status_is_preserved(tmp_path, exit_status):
    rendered = render(tmp_path, payload())
    (tmp_path / "run.sh").write_text(
        f"#!/bin/bash\nprintf '%s\\n' '2026-10-23 08:42:00Z: Running job: actual build (1, 2, 3)'\nexit {exit_status}\n")
    (tmp_path / "run.sh").chmod(0o700)
    lifecycle = ("export ACTIONS_RUNNER_HOOK_JOB_STARTED=" + rendered.split(
        "export ACTIONS_RUNNER_HOOK_JOB_STARTED=", 1)[1]).replace(
        "/tmp/idle_recycle", str(tmp_path / "idle_recycle"))
    result = bash('''
        send_metrics() { printf 'metric:%s\\n' "$*"; }
        send_logs() { printf 'log:%s %s\\n' "$1" "$2"; }
        sudo() { printf 'shutdown:%s\\n' "$*"; }
    ''' + lifecycle, cwd=tmp_path)
    assert f"log:runner_exit {exit_status}\n" in result.stdout
    assert "log:runner_log 2026-10-23 08:42:00Z: Running job: actual build (1, 2, 3)\n" in result.stdout
    assert ("metric:jobs.completed" in result.stdout) == (exit_status == 0)
    assert "shutdown:poweroff" in result.stdout


@pytest.mark.parametrize("action", ["ack", "release"])
@pytest.mark.parametrize("responses,attempts,succeeds", [
    ([(204, 0)], 1, True),
    ([(500, 0), (502, 0), (204, 0)], 3, True),
    ([(403, 0)] * 5 + [(204, 0)], 5, False),
    ([(429, 0)] * 5 + [(204, 0)], 5, False),
    ([(503, 0), (204, 0)], 2, True),
    ([(0, 28), (0, 7), (204, 0)], 3, True),
    ([(500, 0)] * 5 + [(204, 0)], 5, False),
    ([(408, 0), (204, 0)], 2, True),
    ([(400, 0), (204, 0)], 1, False),
    ([(401, 0), (204, 0)], 1, False),
    ([(204, 28), (204, 0)], 2, True),
])
def test_broker_action_retries_are_bounded_and_keep_the_same_receipt(
        tmp_path, action, responses, attempts, succeeds):
    (tmp_path / "payload.json").write_text(json.dumps(payload()))
    (tmp_path / "responses").write_text("".join(f"{code:03d}:{status}\n" for code, status in responses))
    function = (ROOT / "loop.sh").read_text().split("function broker_action() {", 1)[1].split("\n}\n", 1)[0]
    function = "function broker_action() {" + function + "\n}"
    result = bash(r'''
        echoerr() { echo "$*" >&2; }
        payload_file=payload.json
        broker_url=https://example.invalid/pull
        REG_TOKEN_LAMBDA_APIKEY=host-only-api-key
        curl() {
            cat >> requests
            response=$(sed -n "$(wc -l < requests)p" responses)
            printf '%s' "${response%:*}"
            return "${response#*:}"
        }
        sleep() { printf '%s\n' "$1" >> delays; }
    ''' + function + f"\nbroker_action {action}\n", cwd=tmp_path, check=False)
    assert result.returncode == (0 if succeeds else 1)
    requests = [json.loads(line) for line in (tmp_path / "requests").read_text().splitlines()]
    assert requests == [{"action": action, "runs-on": "ubuntu-latest-kong",
                         "receipt_handle": "secret-receipt"}] * attempts
    delay_file = tmp_path / "delays"
    delays = [int(line) for line in delay_file.read_text().splitlines()] if delay_file.exists() else []
    assert len(delays) == attempts - 1
    for attempt, (delay, (code, _)) in enumerate(zip(delays, responses), start=1):
        low, high = (15, 20) if code in (403, 429, 503) else (2 ** attempt, 2 ** attempt + 3)
        assert low <= delay <= high
    output = result.stdout + result.stderr
    for secret in ("secret-receipt", "secret-registration-token", "host-only-api-key"):
        assert secret not in output


@pytest.mark.parametrize("apply_success", [True, False])
@pytest.mark.parametrize("action_failure", [False, True])
def test_host_handoff_without_renewal_or_recovery_states(tmp_path, apply_success, action_failure):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    value_file = tmp_path / "response.json"
    value_file.write_text(json.dumps(payload()))
    events = tmp_path / "events.jsonl"
    state = tmp_path / "state"
    state.mkdir()
    empty_env = tmp_path / "empty.env"
    empty_env.touch()
    # Redirect the original fixed host paths only inside this test copy.
    source = tmp_path / "source"
    source.mkdir()
    loop = source / "loop.sh"
    loop.write_text((ROOT / "loop.sh").read_text().replace(
        "/root/self-hosted-kvm.env", str(empty_env)).replace("/root/vms", str(state)).replace(
        "/dev/udp/$dd_host/8125", str(tmp_path / "statsd")))
    fake = '''#!/usr/bin/env python3
import json, os, pathlib, sys, time
tool = pathlib.Path(sys.argv[0]).name
root = pathlib.Path(os.environ['TEST_ROOT'])
args = sys.argv[1:]
def record(value):
    with (root / 'events.jsonl').open('a') as f: f.write(json.dumps(value) + '\\n')
if tool == 'curl':
    source = args[args.index('--data-binary') + 1]
    body = json.loads(sys.stdin.read() if source == '@-' else pathlib.Path(source[1:]).read_text())
    response = pathlib.Path(args[args.index('-o') + 1])
    action = body.get('action', 'pull')
    record({'tool': tool, 'action': action, 'runs-on': body.get('runs-on'), 'url': args[-1]})
    if action != 'pull':
        assert body['receipt_handle'] == 'secret-receipt'
        if action == 'ack':
            assert (root / 'applied').exists()
            assert 'secret-registration-token' not in json.dumps(body)
        print('500' if os.environ['TEST_ACTION_FAILURE'] == 'true' else '204', end='')
        response.write_text(''); sys.exit()
    counter = root / 'counter'
    count = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(count + 1))
    statuses = [204, 409, 500, 200]
    status = statuses[count] if count < len(statuses) else 204
    response.write_text((root / 'response.json').read_text() if status == 200 else '{}')
    print(status, end='')
elif tool == 'terraform':
    record({'tool': tool, 'action': args[0]})
    if args[0] == 'state' and (root / 'applied').exists():
        print('libvirt_domain.test')
    if args[0] == 'plan':
        # A successful apply leaves a running VM, even when ack fails.
        print('running = true')
        sys.exit(0)
    if args[0] == 'apply':
        if os.environ['TEST_APPLY_SUCCESS'] != 'true': sys.exit(1)
        host_vars = next(x for x in args if x.endswith('.tfvars'))
        assert 'runnergroup="Host Runners"' in pathlib.Path(host_vars).read_text()
        varfile = next(x for x in args if x.endswith('payload.tfvars.json'))
        v = json.loads(pathlib.Path(varfile).read_text())
        assert 'runner_payload_b64' in v
        pathlib.Path('terraform.tfstate').write_text('{}')
        (root / 'applied').touch()
elif tool == 'virsh':
    if 'domstate' in args:
        sys.exit(1)
elif tool == 'sleep':
    seconds = int(args[0])
    record({'tool': tool, 'seconds': seconds})
    time.sleep(0.01)
'''
    for command in ("curl", "terraform", "virsh", "sleep"):
        path = bin_dir / command
        path.write_text(fake)
        path.chmod(0o700)
    env = {**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"],
           "TEST_ROOT": str(tmp_path), "NAME": "test-slot", "RUNNERGROUP": "Host Runners",
           "TEST_APPLY_SUCCESS": str(apply_success).lower(),
           "TEST_ACTION_FAILURE": str(action_failure).lower(),
           "RUNS_ON": "ubuntu-latest-kong", "REG_TOKEN_LAMBDA_URL": "https://example.invalid",
           "REG_TOKEN_LAMBDA_APIKEY": "host-only-api-key"}
    output = tmp_path / "output.log"
    with output.open("w") as log:
        process = subprocess.Popen(["bash", str(loop)], env=env,
                                   stdout=log, stderr=log, start_new_session=True)
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                expected = 'ack' if apply_success else 'release'
                if events.exists():
                    recorded = [json.loads(line) for line in events.read_text().splitlines()]
                    handoff = next((i for i, item in enumerate(recorded) if item.get('action') == expected), None)
                    if handoff is not None and any(item == {'tool': 'terraform', 'action': 'state'}
                                                  for item in recorded[handoff + 1:]):
                        break
                assert process.poll() is None, output.read_text()
                time.sleep(0.05)
            else:
                pytest.fail(output.read_text()[-6000:])
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
    lines = [json.loads(line) for line in events.read_text().splitlines()]
    calls = [line for line in lines if line["tool"] == "curl"]
    actions = [line["action"] for line in calls]
    # The whole script, not an extracted block: pulls and handoffs both go to
    # /pull, derived from the Function URL base the host has configured today.
    assert {line["url"] for line in calls} == {"https://example.invalid/pull"}
    # Every request names exactly one pool.
    assert {line["runs-on"] for line in calls} == {"ubuntu-latest-kong"}
    assert actions[:5] == ["pull", "pull", "pull", "pull", "ack" if apply_success else "release"]
    assert "extend" not in actions
    assert actions.count("ack" if apply_success else "release") == (5 if action_failure else 1)
    if apply_success:
        assert actions == ["pull", "pull", "pull", "pull"] + ["ack"] * (5 if action_failure else 1)
    delays = [line["seconds"] for line in lines if line["tool"] == "sleep"]
    assert len(delays) >= 3 and all(2 <= delay <= 19 for delay in delays)
    assert len([line for line in lines if line == {"tool": "terraform", "action": "apply"}]) == (1 if apply_success else 2)
    logs = output.read_text()
    assert "204" in logs and "409" in logs and "500" in logs
    if action_failure:
        assert f"Broker {'ack' if apply_success else 'release'} failed: HTTP 500" in logs
    assert "secret-registration-token" not in logs
    assert "secret-receipt" not in logs
    assert "host-only-api-key" not in logs


def startup_block():
    """The broker configuration block, run on its own with nothing else sourced."""
    source = (ROOT / "loop.sh").read_text()
    return "broker_enabled=false" + source.split("broker_enabled=false", 1)[1].split("\nfi\n", 1)[0] + "\nfi"


def configure(url="https://example.invalid", runs_on=None, labels=""):
    assignment = f"RUNS_ON='{runs_on}'" if runs_on is not None else "unset RUNS_ON"
    return bash(f"""
        set -e
        echoerr() {{ printf 'ERROR %s\\n' "$*" >&2; }}
        REG_TOKEN_LAMBDA_URL='{url}'
        REG_TOKEN_LAMBDA_APIKEY=test-key
        LABELS='{labels}'
        {assignment}
        {startup_block()}
        printf '%s|%s|%s' "$broker_url" "${{#runs_on_pools[@]}}" "$(IFS=,; printf '%s' "${{runs_on_pools[*]}}")"
    """, check=False)


# Label sets taken from the hosts themselves, so a pool renamed in the broker
# without a matching change here fails the build instead of a live host.
@pytest.mark.parametrize("labels,runs_on", [
    ("ubuntu-24.04-kong,ubuntu-latest-kong,ubuntu-latest-kong-finland", "ubuntu-latest-kong"),
    ("ubuntu-24.04-arm64-kong,ubuntu-latest-arm64-kong", "ubuntu-latest-arm64-kong"),
    ("ubuntu-latest-kong-fastrak,ubuntu-latest-kong-germany-fastrak,ubuntu-24.04-kong-fastrak",
     "ubuntu-latest-kong-fastrak"),
    ("ubuntu-24.04-sdet,ubuntu-latest-sdet,ubuntu-latest-sdet-finland", "ubuntu-latest-sdet"),
    ("ubuntu-24.04-kong-release,ubuntu-latest-kong-release", "ubuntu-latest-kong-release"),
    ("ubuntu-24.04-arm64-kong-release,ubuntu-latest-arm64-kong-release",
     "ubuntu-latest-arm64-kong-release"),
    ("ubuntu-24.04-kong-legacy", None),
])
def test_runs_on_is_derived_from_host_labels_and_reports_unsupported_pools(labels, runs_on):
    result = configure(labels=labels)
    if runs_on is None:
        # Without the explicit message the host only sees set -e exit 1.
        assert result.returncode == 1
        assert "Set RUNS_ON to 1-4 comma-separated supported labels" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.split("|")[1:] == ["1", runs_on]


def test_two_matching_labels_are_refused_instead_of_silently_producing_two_lines():
    # grep -Ex matched both, RUNS_ON became a two-line value, and that value
    # matched no pool: the host died on the check instead of on this message.
    # Which pool comes first is a priority decision LABELS cannot express.
    result = configure(labels="ubuntu-latest-kong-release,ubuntu-latest-kong")
    assert result.returncode == 1
    assert "LABELS matches more than one pool" in result.stderr


@pytest.mark.parametrize("url", [
    "https://example.invalid",
    "https://example.invalid/",
    "https://example.invalid/pull",
    "https://example.invalid/pull/v2",
])
def test_every_configured_url_form_is_derived_to_pull(url):
    # A host upgraded from the /pull/v2 script keeps that URL in its env file,
    # so the /pull/v2 form has to derive back down rather than be left alone.
    result = configure(url=url, runs_on="ubuntu-latest-kong")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("|")[0] == "https://example.invalid/pull"


@pytest.mark.parametrize("runs_on,pools", [
    ("ubuntu-latest-kong", ["ubuntu-latest-kong"]),
    ("ubuntu-latest-kong-release,ubuntu-latest-kong",
     ["ubuntu-latest-kong-release", "ubuntu-latest-kong"]),
    ("ubuntu-latest-arm64-kong-release,ubuntu-latest-arm64-kong",
     ["ubuntu-latest-arm64-kong-release", "ubuntu-latest-arm64-kong"]),
    ("ubuntu-latest-kong,ubuntu-latest-sdet,ubuntu-latest-kong-fastrak,ubuntu-latest-kong-release",
     ["ubuntu-latest-kong", "ubuntu-latest-sdet", "ubuntu-latest-kong-fastrak",
      "ubuntu-latest-kong-release"]),
    # An explicit RUNS_ON overrides labels that would infer something else.
    ("ubuntu-latest-sdet", ["ubuntu-latest-sdet"]),
    ("ubuntu-latest-kong-release,bogus-pool", None),
    ("ubuntu-latest-kong,,ubuntu-latest-sdet", None),
    ("ubuntu-latest-kong ubuntu-latest-sdet", None),
    ("ubuntu-latest-kong,ubuntu-latest-sdet,ubuntu-latest-kong-fastrak,"
     "ubuntu-latest-kong-release,ubuntu-latest-arm64-kong", None),
])
def test_runs_on_takes_an_ordered_list_and_refuses_anything_the_broker_would(runs_on, pools):
    result = configure(runs_on=runs_on, labels="ubuntu-latest-kong")
    if pools is None:
        assert result.returncode == 1
        assert result.stderr.startswith("ERROR ")
    else:
        assert result.returncode == 0, result.stderr
        # Order is the priority order the broker polls in, so it is asserted.
        assert result.stdout.split("|")[1:] == [str(len(pools)), ",".join(pools)]


@pytest.mark.parametrize("runs_on,body", [
    ("ubuntu-latest-kong", "ubuntu-latest-kong"),
    ("ubuntu-latest-kong-release,ubuntu-latest-kong", "ubuntu-latest-kong-release"),
])
def test_broker_pull_sends_one_bare_pool_name_per_request(tmp_path, runs_on, body):
    # The body is what /pull has always received, so a multi-pool host is
    # several ordinary requests rather than a request in a new format.
    source = (ROOT / "loop.sh").read_text()
    function = source.split("function broker_pull() {", 1)[1].split("\n}\n", 1)[0]
    (tmp_path / "payload.json").write_text(json.dumps(payload()))
    result = bash(f"""
        echoerr() {{ echo "$*" >&2; }}
        payload_file='{tmp_path / "payload.json"}'
        payload_varfile='{tmp_path / "out.tfvars.json"}'
        IFS=',' read -ra runs_on_pools <<< '{runs_on}'
        broker_url=https://example.invalid/pull
        REG_TOKEN_LAMBDA_APIKEY=test-key
        curl() {{ cat > '{tmp_path / "request.json"}'; printf 200; }}
        function broker_pull() {{{function}
        }}
        broker_pull
    """, cwd=tmp_path, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "request.json").read_text()) == {"runs-on": body}


def loop_functions(*names):
    source = (ROOT / "loop.sh").read_text()
    return "\n".join("function %s() {" % n + source.split("function %s() {" % n, 1)[1].split("\n}\n", 1)[0] + "\n}"
                     for n in names)


@pytest.mark.parametrize("terraform,status,timed_out", [
    ("trap '' TERM; sleep 30", 137, True),
    ("sleep 30", 124, True),
    ("exit 1", 1, False),
    ("exit 0", 0, False),
])
def test_ghasr111_a_hung_apply_is_bounded_and_its_provider_reaped(tmp_path, terraform, status, timed_out):
    if not (shutil.which("timeout")):
        pytest.skip("GNU timeout is required")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "terraform").write_text("#!/bin/bash\n" + terraform + "\n")
    (bin_dir / "terraform").chmod(0o700)
    script = loop_functions("kill_stray_providers", "apply_vm").replace("timeout -k 30 300", "timeout -k 1 1")
    started = time.monotonic()
    result = bash(script + '''
        send_metrics() { printf 'metric:%s\\n' "$*"; }
        kill_stray_providers() { printf 'reaped\\n'; }
        namevar=test-slot
        apply_vm; printf 'status:%s\\n' $?
    ''', env={"PATH": f"{bin_dir}:{os.environ['PATH']}"})
    assert f"status:{status}" in result.stdout
    assert ("#type:apply_timeout" in result.stdout) == timed_out
    assert ("reaped" in result.stdout) == timed_out
    # Bounded even when terraform ignores SIGTERM, as it does behind a hung provider.
    assert time.monotonic() - started < 10


@pytest.mark.skipif(not Path("/proc/self/cwd").exists(), reason="needs /proc/<pid>/cwd")
def test_ghasr111_only_this_slots_provider_is_reaped(tmp_path):
    provider = tmp_path / "terraform-provider-libvirt_v0.7.6"
    shutil.copy(shutil.which("sleep"), provider)
    ours, theirs = tmp_path / "worker-1", tmp_path / "worker-10"
    ours.mkdir()
    theirs.mkdir()
    procs = {d: subprocess.Popen([str(provider), "60"], cwd=d) for d in (ours, theirs)}
    try:
        bash(loop_functions("kill_stray_providers") + f"\nworkdir={ours}\nkill_stray_providers\n")
        assert procs[ours].wait(timeout=5) == -signal.SIGKILL
        assert procs[theirs].poll() is None
    finally:
        for proc in procs.values():
            proc.kill()
            proc.wait()


def respawn(plan="", status=2, domstate="running", metrics=True):
    """Run should_respawn() alone, with libvirt and the metrics sink stubbed."""
    source = (ROOT / "loop.sh").read_text()
    function = source.split("function should_respawn() {", 1)[1].split("\n}\n", 1)[0]
    virsh = (f'printf "{domstate}\\n"' if domstate is not None
             else 'echo "error: failed to get domain" >&2; return 1')
    return bash(f"""
        set +e
        namevar=self-hosted-runner-arm64-5-worker-1
        send_metrics() {{ printf 'METRIC %s\\n' "$4"; }}
        timeout() {{ shift 3; "$@"; }}
        virsh() {{ {virsh}; }}
        function should_respawn() {{{function}
        }}
        if should_respawn {status} {json.dumps(plan)}; then echo RESPAWN; else echo KEEP; fi
    """, check=False)


# The three plan readings that decided a respawn before libvirt was consulted;
# a change here means hosts stop rebuilding VMs on a path that works today.
@pytest.mark.parametrize("plan,expected", [
    ("  ~ running = true -> false", "RESPAWN"),
    ("  # libvirt_domain.test will be created", "RESPAWN"),
    ("Error: error while retrieving remote ISO: bytesCopied 0 != 389120", "RESPAWN"),
    ("  # libvirt_domain.test will be updated in-place", "KEEP"),
    # Pinned as-is, not endorsed: the reading is a line holding both "running"
    # and "false", so it fires on the way back up too. Rebuilding a VM that was
    # about to start costs one cycle, and tightening it belongs in its own
    # change, with its own evidence.
    ("  ~ running = false -> true", "RESPAWN"),
])
def test_existing_plan_readings_keep_deciding_the_respawn(plan, expected):
    assert respawn(plan=plan).stdout.split()[-1] == expected


def test_a_successful_plan_never_respawns_whatever_libvirt_says():
    # Exit code 0 is "no changes": the VM matches the config and is running.
    result = respawn(status=0, plan="", domstate="shut off")
    assert result.stdout.strip() == "KEEP"


@pytest.mark.parametrize("domstate,expected", [
    ("shut off", "RESPAWN"),
    ("crashed", "RESPAWN"),
    ("paused", "RESPAWN"),
    (None, "RESPAWN"),
    ("running", "KEEP"),
])
def test_a_plan_that_read_no_state_asks_libvirt_instead_of_parking_the_slot(domstate, expected):
    # The libvirt provider crashing in ReadResource, or the 10s timeout firing
    # mid-refresh, produces a plan naming no resource at all. That used to leave
    # a powered-off VM parked until some later plan happened to succeed.
    result = respawn(plan="libvirt_domain.test: Refreshing state... [id=abc]",
                     status=1, domstate=domstate)
    assert result.stdout.split()[-1] == expected


def test_the_unreadable_plan_respawn_is_announced_and_counted():
    # Silent recovery would hide a host degrading, which is how this one hid.
    result = respawn(plan="", status=1, domstate="shut off")
    assert "libvirt says it is not running" in result.stdout
    assert "#type:plan_unreadable_respawn" in result.stdout


def test_a_completed_plan_keeps_todays_answer():
    # Exit 2 is "ran to the end, found a diff": the plan reported nothing worth
    # acting on, so the fallback stays out of it even though libvirt would say
    # "shut off".
    result = respawn(plan="  # libvirt_domain.test will be updated in-place",
                     status=2, domstate="shut off")
    assert result.stdout.strip() == "KEEP"


@pytest.mark.parametrize("status", [1, 124])
def test_a_failed_plan_is_not_mistaken_for_a_readable_one(status):
    # The first version keyed off the output and never fired: a plan that dies
    # in ReadResource still prints "libvirt_domain.test: Refreshing state...",
    # so every failure looked like a plan that had read the domain. 1 is a
    # terraform error, 124 is the timeout.
    plan = "libvirt_domain.test: Refreshing state... [id=abc]"
    assert respawn(plan=plan, status=status, domstate="shut off").stdout.split()[-1] == "RESPAWN"
    assert respawn(plan=plan, status=status, domstate="running").stdout.split()[-1] == "KEEP"


def check_slot(tmp_path, domstate, active="return 0"):
    body = (ROOT / "loop.sh").read_text().split("function slot_available() {", 1)[1].split("\n}\n", 1)[0]
    return bash(f"""
        namevar=test-slot
        reload_file=reload
        timeout() {{ shift 3; "$@"; }}
        virsh() {{
            case "$3" in
                domstate) {domstate} ;;
                list) {active} ;;
            esac
        }}
        terraform() {{ echo "$1" >> terraform.calls; }}
        sleep() {{ echo "sleep $1"; }}
        function slot_available() {{{body}
        }}
        if slot_available; then echo AVAILABLE; else echo KEEP; fi
    """, cwd=tmp_path)


def test_running_slot_skips_terraform_until_shutdown(tmp_path):
    assert check_slot(tmp_path, "echo running").stdout.splitlines() == ["sleep 5", "KEEP"]
    assert check_slot(tmp_path, "echo 'shut off'").stdout.strip() == "AVAILABLE"
    assert not (tmp_path / "terraform.calls").exists()


@pytest.mark.parametrize("active,expected", [
    ("return 1", "KEEP"),
    ("echo test-slot-runner", "KEEP"),
    ("echo another-runner", "AVAILABLE"),
])
def test_failed_domstate_does_not_treat_an_unreachable_host_as_an_empty_slot(tmp_path, active, expected):
    result = check_slot(tmp_path, "return 1", active)
    assert result.stdout.splitlines()[-1] == expected
    assert (tmp_path / "terraform.calls").exists() == (expected == "AVAILABLE")


def pull_with_stub(tmp_path, pools, codes):
    """Drive broker_pull() against a curl that answers `codes` in order."""
    function = (ROOT / "loop.sh").read_text().split("function broker_pull() {", 1)[1].split("\n}\n", 1)[0]
    calls = tmp_path / "calls"
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({
        "runs-on": pools[-1], "repository": {"full_name": "o/r"}, "job": {"name": "j", "id": 1},
        "registration": {"token": "t"}, "lease": {"receipt_handle": "r"},
    }))
    script = f"""
        echoerr() {{ echo "$*" >&2; }}
        payload_file='{payload}'
        payload_varfile='{tmp_path / "vars.json"}'
        runs_on_pools=({" ".join(pools)})
        broker_url=https://example.invalid/pull
        REG_TOKEN_LAMBDA_APIKEY=test-key
        codes=({" ".join(str(c) for c in codes)})
        curl() {{
            printf '%s\\n' "$(cat | jq -r '.["runs-on"]')" >> '{calls}'
            printf '%s' "${{codes[$(($(wc -l < '{calls}') - 1))]}}"
        }}
        function broker_pull() {{{function}
        }}
        broker_pull
    """
    result = bash(script, cwd=tmp_path, check=False)
    asked = calls.read_text().split() if calls.exists() else []
    return result, asked


POOLS = ["ubuntu-latest-kong-release", "ubuntu-latest-kong"]


def test_a_second_pool_is_asked_only_after_the_first_answers_204(tmp_path):
    # The priority order lives here now, so an empty release queue must not end
    # the cycle: 204 means "nothing here", not "nothing anywhere".
    result, asked = pull_with_stub(tmp_path, POOLS, [204, 200])
    assert result.returncode == 0, result.stderr
    assert asked == POOLS


def test_the_first_pool_winning_skips_the_rest(tmp_path):
    result, asked = pull_with_stub(tmp_path, POOLS, [200, 200])
    assert result.returncode == 0, result.stderr
    assert asked == POOLS[:1]


def test_every_pool_empty_is_a_failed_pull(tmp_path):
    result, asked = pull_with_stub(tmp_path, POOLS, [204, 204])
    assert result.returncode != 0
    assert asked == POOLS
    assert "HTTP 204" in result.stdout


@pytest.mark.parametrize("code", [500, 502, 503, 429])
def test_a_transient_failure_on_a_preferred_pool_asks_the_next_one(tmp_path, code):
    # Reverses the rule this file held before: aborting cost the slot the main
    # pool as well, and never drained the release queue it meant to protect.
    result, asked = pull_with_stub(tmp_path, POOLS, [code, 200])
    assert result.returncode == 0, result.stderr
    assert asked == POOLS
    assert f"HTTP {code}, asking the next pool" in result.stdout


@pytest.mark.parametrize("code", [400, 401, 403, "000"])
def test_a_preferred_pool_still_stops_the_walk_on_a_permanent_failure(tmp_path, code):
    # A bad key or an unroutable URL fails identically on the next pool, so
    # asking it only hides the real fault behind a successful-looking pull.
    result, asked = pull_with_stub(tmp_path, POOLS, [code, 200])
    assert result.returncode != 0
    assert asked == POOLS[:1]


@pytest.mark.parametrize("code", [502, 503, 429, 400])
def test_the_last_pool_fails_the_pull_whatever_the_code(tmp_path, code):
    # Nothing sits behind the main pool, so falling through there would report
    # success with no payload at all.
    result, asked = pull_with_stub(tmp_path, POOLS, [204, code])
    assert result.returncode != 0
    assert asked == POOLS


def test_a_single_pool_host_treats_its_only_pool_as_the_last_one(tmp_path):
    result, asked = pull_with_stub(tmp_path, POOLS[1:], [503])
    assert result.returncode != 0
    assert asked == POOLS[1:]
