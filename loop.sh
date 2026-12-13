#!/bin/bash -e
umask 077

function echoerr() {
    printf '%s %s\n' "ERROR" "$@" 1>&2;
}

function checkdrain() {
	if [[ -e /tmp/self-hosted-kvm-draining ]]; then
		echo "Draining, not starting new VMs"
		sleep 30
		exit 0
	fi
}

dd_host="10.1.0.1"

function send_metrics() {
	metrics="github.actions.$1:${2:-1}|${3:-c}|#runner_group:${RUNNERGROUP}"
	if [[ ! -z "$4" ]]; then metrics="$metrics,$4"; fi
	echo "Send metrics $metrics to $dd_host"
	echo -n "$metrics" > /dev/udp/$dd_host/8125
}

source /root/self-hosted-kvm.env && echo "Reloaded env vars" || true

broker_enabled=false
if [[ -n $REG_TOKEN_LAMBDA_URL && -n $REG_TOKEN_LAMBDA_APIKEY ]]; then
    broker_enabled=true
    broker_url=$REG_TOKEN_LAMBDA_URL
    broker_url=${broker_url%/}
    # One pool per request, so this script talks to /pull. The priority order
    # lives in the loop in broker_pull(), not in the broker.
    case $broker_url in
        */pull/v2) broker_url=${broker_url%/v2} ;;
        */pull) ;;
        *) broker_url=$broker_url/pull ;;
    esac
    # Keep in sync with RUNNER_POOLS in the broker.
    pools='ubuntu-latest-kong|ubuntu-latest-arm64-kong|ubuntu-latest-kong-fastrak|ubuntu-latest-sdet|ubuntu-latest-kong-release|ubuntu-latest-arm64-kong-release'
    if [[ -z $RUNS_ON ]]; then
        # grep exits 1 when the host carries none of them. Without || true, set -e
        # kills the script here and the check below never reports what is wrong.
        RUNS_ON=$(printf '%s' "$LABELS" | tr ',' '\n' | grep -Ex "$pools" || true)
        # Inference stays single-pool. Two matching labels used to leave RUNS_ON
        # holding two lines, which then matched no pool at all; and a host that
        # serves two pools has to state the order they are polled in, which
        # LABELS cannot express.
        [[ $(printf '%s' "$RUNS_ON" | grep -c . || true) -le 1 ]] || {
            echoerr 'LABELS matches more than one pool; set RUNS_ON explicitly'; exit 1
        }
    fi
    # An ordered list: broker_pull() asks for these pools in this order and the
    # first one holding a message wins.
    IFS=',' read -ra runs_on_pools <<< "$RUNS_ON"
    (( ${#runs_on_pools[@]} >= 1 && ${#runs_on_pools[@]} <= 4 )) || {
        echoerr 'Set RUNS_ON to 1-4 comma-separated supported labels'; exit 1
    }
    # Checked against the same list that derives it, so a new pool is added in
    # one place only.
    for runs_on_pool in "${runs_on_pools[@]}"; do
        printf '%s' "$runs_on_pool" | grep -Exq "$pools" || {
            echoerr "Unsupported pool in RUNS_ON: $runs_on_pool"; exit 1
        }
    done
fi

function broker_backoff() {
    delay=$((2 + RANDOM % 7))
    echo "Retrying in $delay seconds"
    sleep "$delay"
}

function broker_action() {
    local code curl_status attempt delay
    for ((attempt=1; attempt<=5; attempt++)); do
        code=$(jq -c --arg action "$1" \
            '{action: $action, "runs-on": .["runs-on"], receipt_handle: .lease.receipt_handle}' "$payload_file" |
            curl -sS --connect-timeout 5 --max-time 100 -H "apikey: $REG_TOKEN_LAMBDA_APIKEY" \
                -H 'Content-Type: application/json' --data-binary @- -o /dev/null -w '%{http_code}' "$broker_url")
        curl_status=$?
        [[ $curl_status -eq 0 && $code == 204 ]] && return 0
        echoerr "Broker $1 failed: HTTP $code, curl $curl_status (attempt $attempt/5)"
        [[ $attempt -lt 5 ]] || return 1
        case "$code" in
            403|429|503) delay=$((15 + RANDOM % 6)) ;;
            *)
                [[ $curl_status -ne 0 || $code == 408 || $code == 5?? ]] || return 1
                delay=$((2 ** attempt + RANDOM % 4))
                ;;
        esac
        echo "Retrying broker $1 in $delay seconds"
        sleep "$delay"
    done
}

function broker_pull() {
    local code pool index
    # One request per pool, highest priority first. 204 means that queue was
    # empty and the pool issues no standby runner, so ask the next one; the
    # last pool is the main one, which answers 200 either way.
    code=
    for index in "${!runs_on_pools[@]}"; do
        pool=${runs_on_pools[index]}
        code=$(jq -nc --arg runs_on "$pool" '{"runs-on": $runs_on}' |
            curl -sS --connect-timeout 5 --max-time 100 -H "apikey: $REG_TOKEN_LAMBDA_APIKEY" \
                -H 'Content-Type: application/json' --data-binary @- -o "$payload_file" -w '%{http_code}' "$broker_url")
        if [[ $code == 200 ]]; then
            break
        elif [[ $code == 204 ]]; then
            continue
        fi
        # A pool this host only prefers must not block the ones behind it, so a
        # transient failure there moves on instead of parking the whole slot.
        if (( index + 1 < ${#runs_on_pools[@]} )) && [[ $code == 429 || $code =~ ^5[0-9][0-9]$ ]]; then
            echo "Broker pull ($pool): HTTP $code, asking the next pool"
            continue
        fi
        echo "Broker pull ($pool): HTTP $code"
        return 1
    done
    if [[ $code != 200 ]]; then
        echo "Broker pull: HTTP $code"
        return 1
    fi
    [[ $(wc -c < "$payload_file") -le 262144 ]] || { echoerr 'Payload exceeds 256 KiB'; return 1; }
    jq -e '.registration.token | type == "string" and length > 0' "$payload_file" >/dev/null || return 1
    jq -c '{capacity_source_repository: .repository.full_name, capacity_source_job: .job.name, capacity_source_job_id: .job.id}' "$payload_file"
    # Use a file so large base64 values never enter argv or the environment.
    jq -Rs '{runner_payload_b64: (. | @base64)}' "$payload_file" > "$payload_varfile"
}

if [[ $broker_enabled == true ]]; then
    echo "Using Lambda runner broker"
elif [[ -n $GITHUB_TOKEN ]]; then
	echo "Using PAT to get reg token"
else
	echoerr '$GITHUB_TOKEN, or $REG_TOKEN_LAMBDA_URL and $REG_TOKEN_LAMBDA_APIKEY is required'
	exit 1
fi

if [[ -z $NAME ]]; then
	echoerr '$NAME is required'
	exit 1
fi

urlvar="https://github.com/$OWNER"
namevar="$(hostname)-$NAME"


mkdir -p /root/vms
workdir=/root/vms/self-hosted-kvm-tf-$NAME
statedir=/root/vms/self-hosted-kvm-tf-$NAME.state
mkdir -p $statedir
if [[ -e $workdir/terraform.tfstate ]]; then
	cp $workdir/terraform.tfstate* $statedir
fi

reload_file=/tmp/self-hosted-kvm@${namevar}.reload
tfvarfile="/root/vms/self-hosted-kvm-tf-$NAME.tfvars"

cat > $tfvarfile <<EOF
url="$urlvar"
docker_user="$DOCKER_USER"
docker_pass="$DOCKER_PASS"
name="$namevar"
labels="$LABELS"
runnergroup="$RUNNERGROUP"

EOF

tf_args="-var-file $tfvarfile"
if [[ $broker_enabled == true ]]; then
    payload_file="$statedir/payload.json"
    payload_varfile="$statedir/payload.tfvars.json"
    [[ -f $payload_varfile ]] || printf '{"runner_payload_b64":""}' > "$payload_varfile"
    tf_args="$tf_args -var-file $payload_varfile"
fi

if [[ $(arch) == "aarch64" ]]; then
	tf_args="$tf_args -var arm64=true"
fi

if [[ ! -z $CPU ]]; then
	tf_args="$tf_args -var cpu=$CPU"
fi

if [[ ! -z $MEMORY ]]; then
	tf_args="$tf_args -var memory=$MEMORY"
fi

function kill_stray_providers() {
	# A provider deadlocked on its libvirt socket ignores terraform's shutdown
	# and outlives it; only the one started from this slot's workdir is ours.
	local pid
	for pid in $(pgrep -f terraform-provider-libvirt); do
		if [[ $(readlink /proc/$pid/cwd) == "$workdir" ]]; then kill -9 $pid; fi
	done
}

function apply_vm() {
	# GHASR-111: a healthy apply takes 1-70s; without a bound one hung provider
	# parks the slot for good (40 slots fleet-wide, up to 24 days, 2026-12-18).
	timeout -k 30 300 terraform apply -auto-approve $tf_args -var token=$reg_token
	local status=$?
	if [[ $status -eq 124 || $status -eq 137 ]]; then
		send_metrics runners.anomaly "1" "c" "#runner_name:${namevar},#type:apply_timeout"
		kill_stray_providers
	fi
	return $status
}

function do_cleanup() {
       set -x
       kill_stray_providers
       if [[ $(arch) == "aarch64" ]]; then
           undefine_args="--nvram"
       fi

       virsh -c qemu:///system destroy ${namevar}-runner
       virsh -c qemu:///system undefine $undefine_args ${namevar}-runner

       virsh vol-delete ${namevar}-commoninit.iso kong
       virsh vol-delete ${namevar}-master.iso kong

       terraform destroy -lock-timeout=30s -auto-approve $tf_args -var token=x
       set +x
}

function should_respawn() {
	# Decide from a finished `terraform plan` whether this slot needs a new VM.
	# $1 is the plan's exit code, $2 the stdout it produced.
	local status=$1 plan=$2
	[[ $status -eq 0 ]] && return 1
	[[ ! -z $(echo "$plan" | grep "running" | grep "false") ]] && return 0
	[[ ! -z $(echo "$plan" | grep "libvirt_domain.test" | grep "will be created") ]] && return 0
	[[ ! -z $(echo "$plan" | grep "Error: error while retrieving remote ISO") ]] && return 0
	# Every branch above reads the VM's state out of the plan, so a plan that
	# never got far enough to report one leaves the slot parked: the libvirt
	# provider crashing in ReadResource, or the timeout firing mid-refresh,
	# both land here. Under -detailed-exitcode only 2 means the plan ran to
	# the end and found a diff; 0 returned above, and anything else is a
	# terraform error or the timeout's 124. The output cannot be used to tell
	# them apart, because a failed plan still prints the "Refreshing state"
	# line naming the resource. libvirt still knows the answer, and a domain
	# that is not running cannot be holding a job, so rebuilding it loses no
	# work.
	[[ $status -eq 2 ]] && return 1
	LC_ALL=C timeout -k 2 5 virsh -c qemu:///system domstate "${namevar}-runner" 2>/dev/null | grep -q "^running" && return 1
	echo "Plan reported no state for the VM and libvirt says it is not running"
	send_metrics runners.anomaly "1" "c" "#runner_name:${namevar},#type:plan_unreadable_respawn"
	return 0
}

if [[ "$1" == "stop" ]]; then
	pushd $workdir
	echo "Stopping the VM..."
        set +e
	do_cleanup
	exit 0
fi

rm $workdir/*.* || true
mkdir -p $workdir
cp -r $(dirname $(readlink -f $0))/* $workdir/
pushd $workdir

rm terraform.tfstate* -f
if [[ -e $statedir/terraform.tfstate ]]; then
	cp $statedir/terraform.tfstate* $workdir/
fi

terraform init -upgrade

if [[ "$1" == "reload" ]]; then
        touch $reload_file
	exit 0
fi

checkdrain

if [[ $OWNER == "enterprises/"* ]]; then
	url=https://api.github.com/${OWNER}/actions/runners/registration-token
elif [[ $OWNER == *"/"* ]]; then
	url=https://api.github.com/repos/${OWNER}/actions/runners/registration-token
else
	url=https://api.github.com/orgs/${OWNER}/actions/runners/registration-token
fi

# A running guest owns its slot, even if Terraform's state is missing. Recheck
# after each check before pulling a lease or touching the guest's disk.
function slot_available() {
    local state plan active
    if ! state=$(LC_ALL=C timeout -k 2 5 virsh -c qemu:///system domstate "$namevar-runner" 2>/dev/null); then
        # A missing domain and a dead libvirt connection both fail domstate.
        # A failed probe alone must never allow cleanup of a running guest.
        if ! active=$(timeout -k 2 5 virsh -c qemu:///system list --name) ||
                grep -Fxq -- "$namevar-runner" <<< "$active"; then
            sleep 5
            return 1
        fi
        state=
    fi
    case "$state" in
        running)
            sleep 5
            return 1
            ;;
        "shut off"|crashed)
            return 0
            ;;
    esac

    # First boot, missing domain or inconclusive libvirt response. Keep the
    # existing Terraform recovery path for these cases only.
    [[ -n $(terraform state list) ]] || return 0
    plan=$(timeout 10 terraform plan $tf_args -var token=x -detailed-exitcode)
    local plan_status=$?
    [[ $plan_status -eq 124 ]] && kill_stray_providers
    should_respawn $plan_status "$plan" && return 0
    sleep 5
    return 1
}

# remove the -e flag, in case we hit a bug, we don't want to just kill the vm
set +e

while true; do
	token_start=$(date +%s)
	token_expire=$((token_start + 1700))
	token_method=""
	if [[ $broker_enabled == true ]]; then
		reg_token=x
		token_method="lambda"

	elif [[ -n "$GITHUB_TOKEN" ]]; then
		reg_token_ret=$(curl \
		  -s \
		  -X POST \
		  -H "Accept: application/vnd.github+json" \
		  -H "Authorization: Bearer $GITHUB_TOKEN"\
		  -H "X-GitHub-Api-Version: 2022-11-28" \
		  $url)

		reg_token=$(echo "$reg_token_ret" | jq -r .token)
		token_method="PAT"

	else
		echoerr "Unable to use either lambda or PAT to get token?"
		exit 1
	fi


	if [[ -z $reg_token || $reg_token == "null" ]]; then
		echoerr "Unable to get registration token using $token_method, error was $reg_token_ret"
                send_metrics runners.anomaly "1" "c" "#runner_name:${namevar},#type:get_token_failed" 
		exit 1
	fi

	echo "Reg token is obtained using $token_method"

	while [[ $(date +%s) -lt $token_expire ]]; do
                # check reload flag
                if [[ -e $reload_file ]]; then
                    rm -f $reload_file
                    # respawn
                    echo "Reloading loop.sh"
                    exec $0
                fi

                if slot_available; then
		    # check drain flag
		    checkdrain

                    if [[ $broker_enabled == true ]] && ! broker_pull; then
                        broker_backoff
                        continue
                    fi

                    echo "Reprovisioning the VM..."
                    terraform taint libvirt_volume.master || true
                    
                    # prepare new nvram overlay for uefi used by aarch64
                    if [[ -e /usr/share/AAVMF/AAVMF_CODE.fd ]]; then
                            sudo cp /usr/share/AAVMF/AAVMF_CODE.fd flash1.img
                    fi

                    set -x
                    apply_vm || (
                        send_metrics runners.anomaly "1" "c" "#runner_name:${namevar},#type:vm_tfstate_broken";
                        do_cleanup;
                        apply_vm
                    )
                    apply_status=$?
                    set +x
                    if [[ $broker_enabled == true ]]; then
                        if [[ $apply_status -eq 0 ]]; then
                            broker_action ack || broker_backoff
                        else
                            broker_action release || true
                            broker_backoff
                            continue
                        fi
                    fi
                    sleep 5
                fi
	done

	sleep 30
done

echoerr "Should not reach here"
