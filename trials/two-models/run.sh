#!/usr/bin/env bash
set -euo pipefail

for name in $(compgen -e); do
	case $name in
	HOME | PATH) ;;
	*) unset "$name" 2>/dev/null || true ;;
	esac
done
if [ $# -lt 4 ] || [ $(($# % 2)) -ne 0 ] || ! [[ $1 =~ ^[1-9]$ ]] || ! mkdir "$2"; then
	echo "usage: trials/two-models/run.sh <Docker's memory limit in GB> <new folder for the measurements> <model> <revision> [<model> <revision>]..." >&2
	exit 64
fi
if [[ $(pmset -g batt) != *"'AC Power'"* ]]; then
	echo "the Mac runs on battery, so nothing was measured. Plug it in first" >&2
	exit 1
fi
docker_mib=$(($1 * 1024))
cluster_mib=$((docker_mib - 1024))
results=$(cd "$2" && pwd)
shift 2
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

node_image=kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5
chrome='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
cluster=two-models-trial-$$
node=$cluster-control-plane
requests=60
input_tokens=512
output_tokens=128
max_first_token_ms=2000
max_token_ms=50
max_swap_written_mib=100
min_samples=20

docker_host=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
uv_cache=$(uv cache dir)
uv_python=$(uv python dir)
work=$(mktemp -d)
export UV_CACHE_DIR=$uv_cache UV_PYTHON_INSTALL_DIR=$uv_python
export HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_UPDATE_CHECK=1
export HOME=$work DOCKER_HOST=$docker_host KUBECONFIG=$work/kubeconfig VLLM_NO_USAGE_STATS=1 no_proxy='*'
last_log=$work/setup.log

processes() {
	echo "$1"
	local child
	for child in $(pgrep -P "$1"); do
		processes "$child"
	done
}

stop() {
	local process all=()
	for process in "$@"; do
		all+=($(processes "$process"))
	done
	kill "$@" 2>/dev/null || true
	for _ in $(seq 1 20); do
		kill -0 "${all[@]}" 2>/dev/null || break
		sleep 1
	done
	kill -9 "${all[@]}" 2>/dev/null || true
	wait "$@" 2>/dev/null || true
}

cleanup() {
	local status=$?
	trap '' HUP INT TERM
	if [ "$status" -eq 1 ] && [ -f "$last_log" ]; then
		tail -n 20 "$last_log"
	fi
	stop $(jobs -p)
	kind delete cluster --name "$cluster" >/dev/null 2>&1 || echo "could not remove the cluster $cluster"
	rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
caffeinate -i -w $$ &

fail() {
	echo "FAIL $1"
	exit 1
}

request() {
	curl -q --noproxy '*' -sf --max-time 5 "$@"
}

footprints() {
	local process
	for process in "$@"; do
		footprint --noCategories -f bytes -p "$process" 2>/dev/null || true
	done
}

memory() {
	footprints "${@:2}" | awk -v name="$1" '
		/phys_footprint:/ { now = now sprintf(" %.1f", $2 / 2 ^ 30) }
		/phys_footprint_peak:/ { peak = peak sprintf(" %.1f", $2 / 2 ^ 30) }
		END { print name ": now" now ", highest" peak }'
}

largest() {
	echo "largest on the whole Mac $1: $(top -l 1 -o mem -n 12 -stats mem,command | tail -n 12 | tr -s ' ' | paste -sd ';' -)"
}

other_programs() {
	{
		processes $$ | sed 's/^/trial /'
		ps -Ao pid=,comm= | sed 's/^ */path /'
		top -l 1 -stats pid,mem | awk '$1 ~ /^[0-9]+$/ { print "memory", $1, $2 }'
	} | awk '
		$1 == "trial" { trial[$2] = 1; next }
		$1 == "path" { pid = $2; sub(/^path [0-9]+ /, ""); path[pid] = $0; next }
		{
			name = path[$2]
			if ($2 in trial || name == "" || name ~ /[Dd]ocker|com\.apple\.Virtualization/) next
			if (name ~ /WebKit|Safari/) name = "Safari and web views"
			else if (name ~ /^\/(System|usr|bin|sbin|Library\/Apple)\//) next
			else if (match(name, /\/[^\/]+\.app\//)) name = substr(name, RSTART + 1, RLENGTH - 6)
			else sub(/.*\//, "", name)
			size = $3 + 0
			if ($3 ~ /K/) size /= 1024
			if ($3 ~ /G/) size *= 1024
			if ($3 ~ /B/) size = 0
			sum += size
			program[name] += size
		}
		END {
			printf "programs outside the trial and macOS '"$1"', %d MiB in total:", sum
			for (name in program) if (program[name] >= 50) printf " %s %d;", name, program[name]
			print " and smaller ones"
		}'
}

start_copy() {
	last_log=$work/$1.log
	HF_HUB_OFFLINE=1 VLLM_API_KEY=$key "$bin/vllm" serve "$path" --served-model-name model \
		--host 127.0.0.1 --port "$2" \
		--max-model-len 4096 --max-num-seqs 4 --max-num-batched-tokens 256 --kv-cache-memory-bytes 671088640 \
		--language-model-only --no-enable-prefix-caching >"$last_log" 2>&1 &
	started=$!
	for _ in $(seq 1 120); do
		kill -0 "$started" 2>/dev/null || fail "the $1 copy stopped while it started"
		! request -o /dev/null "http://127.0.0.1:$2/health" || return 0
		sleep 1
	done
	fail "the $1 copy was not ready after 120 seconds"
}

send_traffic() {
	export HF_HUB_OFFLINE=1 OPENAI_API_KEY=$key
	exec "$bin/vllm" bench serve \
		--backend openai-chat --endpoint /v1/chat/completions --base-url "http://127.0.0.1:$2" \
		--model model --tokenizer "$path" --dataset-name random \
		--random-input-len "$input_tokens" --random-output-len "$output_tokens" \
		--num-prompts "$requests" --max-concurrency "$3" --num-warmups "$3" \
		--ignore-eos --temperature 0 --seed 0 --disable-tqdm \
		--percentile-metrics ttft,tpot,e2el --metric-percentiles 95 \
		--save-result --save-detailed --result-dir "$folder" --result-filename "$1.json" >"$work/$1.log" 2>&1
}

finished() {
	request "http://127.0.0.1:$1/metrics" | awk '/^vllm:request_success_total{/ && !/finished_reason="abort"/ { sum += $NF } END { print sum + 0 }'
}

running() {
	request "http://127.0.0.1:$1/metrics" | awk '/^vllm:num_requests_running{/ { value = $NF; found = 1 } END { print found ? value + 0 : "-" }'
}

gpu() {
	ioreg -r -c AGXAccelerator -d 1 | sed -n 's/.*"Device Utilization %"=\([0-9]*\).*/\1/p' | head -n 1
}

swap_used_mib() {
	sysctl -n vm.swapusage | sed 's/.*used = \([0-9.]*\)M.*/\1/'
}

sample() {
	printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$(date +%s)" "$(cat "$work/phase")" \
		"$(sysctl -n kern.memorystatus_vm_pressure_level)" "$(sysctl -n kern.memorystatus_level)" \
		"$(swap_used_mib)" \
		$(vm_stat | awk 'BEGIN { out = back = "-" } /^Swapouts:/ { out = $2 + 0 } /^Swapins:/ { back = $2 + 0 } END { print out, back }') \
		"$(running "$first_port")" "$(running "$second_port")" "$(gpu)"
}

sample_every_second() {
	while sleep 1 && [ ! -e "$work/end-sampling" ]; do
		sample
	done
}

start_sampling() {
	echo "$1" >"$work/phase"
	sample >>"$folder/samples.tsv"
	sample_every_second >>"$folder/samples.tsv" 2>>"$work/sample.log" &
	sampler=$!
}

end_sampling() {
	[ "$stopped" = 1 ] || kill -0 "$sampler" 2>/dev/null || fail "the sampler ended on its own, so readings are missing and the trial has no answer"
	touch "$work/end-sampling"
	for _ in $(seq 1 150); do
		kill -0 "$sampler" 2>/dev/null || break
		sleep 0.2
	done
	if kill -0 "$sampler" 2>/dev/null; then
		stop "$sampler"
		fail "the sampler did not finish its last sample in 30 seconds, so the trial has no answer"
	fi
	rm "$work/end-sampling"
	sample >>"$folder/samples.tsv"
}

summarize() {
	awk -F '\t' -v phase="$1" -v page="$(sysctl -n hw.pagesize)" '
		$2 != phase { next }
		!started++ { out = $6; back = $7 }
		$5 > swap { swap = $5 }
		{ written = ($6 - out) * page / 2 ^ 20; read = ($7 - back) * page / 2 ^ 20 }
		phase == "two copies" && !($8 > 0 && $9 > 0) { next }
		!count++ { lowest = $4 }
		$3 > 1 { above++ }
		$3 > pressure { pressure = $3 }
		$4 < lowest { lowest = $4 }
		{ gpu += $10 }
		END { if (count) printf "%d %d %d %d %d %d %d %d\n", count, pressure, above, lowest, swap, written, read, gpu / count }' "$folder/samples.tsv"
}

docker_backend() {
	footprints $(pgrep -f '^/Applications/Docker.app/Contents/MacOS/com.docker.backend') |
		awk '/phys_footprint:/ { sum += $2; found = 1 } END { print found ? int(sum / 2 ^ 20) : 999999 }'
}

cluster_used() {
	docker exec "$node" awk '/^MemTotal:/ { total = $2 } /^MemAvailable:/ { print int((total - $2) / 1024) }' /proc/meminfo
}

dashboard_queries() {
	request "$grafana/metrics" | awk '/^grafana_http_request_duration_seconds_count{/ && /handler="\/api\/ds\/query"/ { sum += $NF } END { print sum + 0 }'
}

wait_for_normal_pressure() {
	for _ in $(seq 1 60); do
		[ "$(sysctl -n kern.memorystatus_vm_pressure_level)" != 1 ] || return 0
		sleep 1
	done
	echo "The five largest processes, in KiB:"
	ps -Aceo rss,comm -m | sed -n '2,6p'
	fail "the memory pressure was still not normal after a minute, so the trial did not start"
}

docker_total_mib=$(($(docker info --format '{{.MemTotal}}') / 1048576))
[ "$docker_total_mib" -le "$docker_mib" ] && [ "$docker_total_mib" -gt "$((docker_mib - 512))" ] || fail "Docker has $docker_total_mib MiB, so its memory limit is not $((docker_mib / 1024)) GB"

judge() {
	if awk "BEGIN { exit !($1) }"; then
		echo "PASS $2"
	else
		echo "FAIL $2"
		answer=2
	fi
}

require() {
	awk "BEGIN { exit !($1) }" || fail "$2"
	echo "OK $2"
}

require_for_yes() {
	if awk "BEGIN { exit !($1) }"; then
		echo "OK $2"
	elif [ "$answer" = 0 ]; then
		fail "$2"
	else
		echo "NOT MET $2. The answer is no without it too"
	fi
}

uv sync --project trials/vllm --locked --quiet
bin=$PWD/trials/vllm/.venv/bin
models=()
paths=()
while [ $# -gt 0 ]; do
	models+=("$1")
	paths+=("$("$bin/hf" download "$1" --revision "$2" --quiet)")
	shift 2
done
wait_for_normal_pressure
key=$("$bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')
read -r first_port second_port grafana_port < <("$bin/python" -c '
import socket
sockets = [socket.socket() for _ in range(3)]
for s in sockets:
    s.bind(("127.0.0.1", 0))
print(*(s.getsockname()[1] for s in sockets))')
grafana=http://127.0.0.1:$grafana_port

echo "commit $(git rev-parse HEAD), $(git status --porcelain -- trials | wc -l | tr -d ' ') changed files in trials"
echo "$(sysctl -n machdep.cpu.brand_string), $(($(sysctl -n hw.memsize) / 1073741824)) GB, macOS $(sw_vers -productVersion), $(pmset -g batt | head -n 1)"
"$bin/python" -c 'from importlib.metadata import version; print(*(f"{name} {version(name)}" for name in ("vllm", "vllm-metal", "mlx")), sep=", ")'
echo "$(kind version), Docker with $docker_total_mib MiB, $("$chrome" --version)"

echo "$(date +%T) starting the cluster"
kind create cluster --name "$cluster" --image "$node_image" --wait 60s --config - >"$last_log" 2>&1 <<YAML
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraPortMappings:
      - containerPort: 30300
        hostPort: $grafana_port
        listenAddress: 127.0.0.1
YAML
echo "$(date +%T) fetching Prometheus and Grafana into it"
for image in $(sed -n 's/^ *image: //p' trials/two-models/monitoring.yaml); do
	docker exec "$node" crictl pull "$image" >>"$last_log" 2>&1
done
host=$(docker exec "$node" getent ahostsv4 host.docker.internal | awk 'NR == 1 { print $1 }')
kubectl create configmap prometheus --from-file=prometheus.yml=/dev/stdin >>"$last_log" <<YAML
global:
  scrape_interval: 5s
scrape_configs:
  - job_name: vllm
    static_configs:
      - targets: ["$host:$first_port"]
        labels: {copy: first}
      - targets: ["$host:$second_port"]
        labels: {copy: second}
YAML
kubectl apply -f trials/two-models/monitoring.yaml >>"$last_log"
kubectl wait --for=condition=Available deployment --all --timeout=60s >>"$last_log" 2>&1 || {
	kubectl get events --field-selector involvedObject.kind=Pod >>"$last_log"
	fail "Prometheus and Grafana were not ready after 60 seconds"
}
echo "$(date +%T) waiting until Docker's own programs on the Mac use less than 1 GB"
for _ in $(seq 1 180); do
	backend_mib=$(docker_backend)
	[ "$backend_mib" -gt 1024 ] || break
	sleep 1
done
[ "$backend_mib" -le 1024 ] || fail "Docker's own programs on the Mac still use $backend_mib MiB after loading the images"
unfilled_mib=$(cluster_used)
echo "The cluster with Prometheus and Grafana uses $unfilled_mib MiB, and a pod fills it to $cluster_mib MiB"
echo "$(date +%T) filling the cluster"
fill_mib=$((cluster_mib - unfilled_mib))
[ "$fill_mib" -gt 0 ] || fail "the cluster already uses more than $cluster_mib MiB"
kubectl apply -f - >>"$last_log" <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: rest-of-the-platform
spec:
  containers:
    - name: fill
      image: $(awk '/image: .*grafana/ { print $2 }' trials/two-models/monitoring.yaml)
      command: [sh, -c, "head -c $((fill_mib * 1048576)) /dev/urandom >/fill/data && touch /fill/done && exec sleep 86400"]
      readinessProbe:
        exec:
          command: [test, -e, /fill/done]
      volumeMounts:
        - name: fill
          mountPath: /fill
  volumes:
    - name: fill
      emptyDir:
        medium: Memory
YAML
kubectl wait --for=condition=Ready pod/rest-of-the-platform --timeout=60s >>"$last_log" 2>&1 || {
	kubectl get events --field-selector involvedObject.kind=Pod >>"$last_log"
	fail "the pod that fills the cluster's memory was not ready after 60 seconds"
}
"$chrome" --user-data-dir="$work/chrome" --use-mock-keychain --no-first-run --no-default-browser-check \
	--disable-backgrounding-occluded-windows --new-window "$grafana/d/models" >"$work/chrome.log" 2>&1 &
browser=$!

last_log=$work/chrome.log
for _ in $(seq 1 30); do
	[ "$(dashboard_queries)" = 0 ] || break
	sleep 1
done
[ "$(dashboard_queries)" -gt 0 ] || fail "the dashboard in Chrome asked Grafana nothing in 30 seconds"
cp trials/two-models/run.sh trials/two-models/monitoring.yaml "$results"

since_the_traffic_started() {
	awk -F '\t' -v page="$(sysctl -n hw.pagesize)" '
		$2 != "two copies" { next }
		!started++ { out = $6 }
		$3 > highest { highest = $3 }
		{ written = ($6 - out) * page / 2 ^ 20 }
		END { printf "%d %d\n", highest, int(written) + (written > int(written)) }' "$folder/samples.tsv"
}

missing_readings() {
	awk -F '\t' -v page="$(sysctl -n hw.pagesize)" '
		$2 != "two copies" { next }
		$3 !~ /^[0-9]+$/ || $6 !~ /^[0-9]+$/ || page !~ /^[1-9][0-9]*$/ { missing++ }
		last && $1 - last > gap { gap = $1 - last }
		{ last = $1 }
		END { printf "%d %d\n", missing, gap }' "$folder/samples.tsv"
}

must_stop() {
	local highest written
	read -r highest written <<<"$(since_the_traffic_started)"
	[ "$highest" -ge 4 ] || [ "$written" -gt "$max_swap_written_mib" ]
}

measure() {
	local sampler missing gap first second traffic_first traffic_second queries scraped cluster_before cluster_after stopped=0
	local samples above highest written traffic complete answered first_token token
	folder=$results/${model##*/}
	mkdir "$folder"
	echo
	echo "=== $(date +%T) two copies of $model ${path##*/}"
	wait_for_normal_pressure
	{
		largest "before the models"
		other_programs "before the models"
	} >"$folder/memory.txt"
	cluster_before=$(cluster_used)
	echo "Swap in use before the models started: $(swap_used_mib) MiB"
	printf 'time\tphase\tpressure\tfree_percent\tswap_used_mib\tpages_swapped_out\tpages_swapped_in\trunning_first\trunning_second\tgpu_percent\n' >"$folder/samples.tsv"
	start_sampling "no model"
	sleep 5
	end_sampling
	start_sampling "starting"
	start_copy first "$first_port"
	first=$started
	start_copy second "$second_port"
	second=$started
	end_sampling
	queries=$(dashboard_queries)
	echo "$(date +%T) both copies are ready, starting the traffic"
	start_sampling "two copies"
	last_log=$work/second-copy.log
	send_traffic first-copy "$first_port" 2 &
	traffic_first=$!
	send_traffic second-copy "$second_port" 2 &
	traffic_second=$!
	while kill -0 "$traffic_first" 2>/dev/null || kill -0 "$traffic_second" 2>/dev/null; do
		if must_stop; then
			stopped=1
			stop "$traffic_first" "$traffic_second"
			break
		fi
		sleep 1
	done
	if [ "$stopped" = 0 ]; then
		wait "$traffic_first" || fail "the traffic to the first copy stopped"
		wait "$traffic_second" || fail "the traffic to the second copy stopped"
	fi
	queries=$(($(dashboard_queries) - queries))
	end_sampling
	echo "after the traffic" >"$work/phase"
	echo "$(date +%T) the traffic ended"

	scraped=$(request --get --data-urlencode 'query=sum(up)' "$grafana/api/datasources/proxy/uid/prometheus/api/v1/query" | jq -r '.data.result[0].value[1]')
	cluster_after=$(cluster_used)
	{
		memory "first copy" $(processes "$first")
		memory "second copy" $(processes "$second")
		memory "Chrome with the dashboard" $(processes "$browser")
		memory "Docker's virtual machine" $(pgrep -f com.apple.Virtualization.VirtualMachine)
		largest "after the traffic"
		other_programs "after the traffic"
	} >>"$folder/memory.txt"

	echo "Memory, in GB per process unless a unit is given:"
	cat "$folder/memory.txt"
	echo
	echo "| phase | samples | highest pressure level | samples above normal | lowest free % | most swap used, MiB | written to swap, MiB | read from swap, MiB | mean GPU % |"
	echo "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"
	for phase in "no model" "starting" "two copies"; do
		echo "| $phase | $(summarize "$phase" | sed 's/ / | /g') |"
	done
	echo

	awk -F '\t' -v page="$(sysctl -n hw.pagesize)" '
		NR == 2 { out = $6; used = $5 }
		END { printf "From before the models until the traffic ended, macOS wrote %d MiB to swap, and the swap in use changed by %d MiB\n", ($6 - out) * page / 2 ^ 20, $5 - used }' "$folder/samples.tsv"

	answer=0
	read -r samples _ above _ <<<"$(summarize "two copies")"
	read -r highest written <<<"$(since_the_traffic_started)"
	judge "$highest == 1" "pressure: the highest level since the traffic started was $highest, and 1 is normal. While both copies answered, ${above:-0} of ${samples:-0} samples were above 1"
	judge "$written <= $max_swap_written_mib" "swap: macOS wrote $written MiB to swap since the traffic started, the limit is $max_swap_written_mib"
	if [ "$stopped" = 1 ]; then
		echo "NOT JUDGED answers: the traffic was stopped. Since it started, the highest pressure level was $highest and macOS wrote $written MiB to swap"
		answer=2
	else
		judge "$(finished "$first_port") == $requests + 2 && $(finished "$second_port") == $requests + 2" "traffic: the first copy finished $(finished "$first_port") answers and the second $(finished "$second_port"), warm-up included"
		for traffic in first-copy second-copy; do
			read -r complete answered first_token token < <(jq -r --argjson requests "$requests" --argjson tokens "$output_tokens" \
				'[(if .failed == 0 and .completed == $requests and .total_output_tokens == $requests * $tokens then 1 else 0 end), .completed, (.p95_ttft_ms | ceil), (.p95_tpot_ms | ceil)] | join(" ")' "$folder/$traffic.json")
			judge "$complete" "$traffic: $answered of $requests requests were answered, and each should have $output_tokens tokens"
			judge "$first_token <= $max_first_token_ms" "$traffic: 95% got the first token within $first_token ms, the limit is $max_first_token_ms"
			judge "$token <= $max_token_ms" "$traffic: 95% got the next tokens at $token ms each or faster, the limit is $max_token_ms"
			jq -r --arg traffic "$traffic" '"\($traffic), medians: \(.median_ttft_ms | round) ms to the first token, \(.median_tpot_ms | round) ms per token after it, \(.median_e2el_ms / 100 | round / 10) s for the whole answer"' "$folder/$traffic.json"
		done
	fi
	require "$cluster_before >= $cluster_mib * 0.9 && $cluster_after >= $cluster_mib * 0.9" "cluster: it used $cluster_before MiB before the models and $cluster_after MiB after the traffic, the aim is $cluster_mib"
	require_for_yes "$scraped == 2 && $queries >= 4" "monitoring: Prometheus read $scraped copies, and the dashboard in Chrome asked Grafana $queries times during the traffic"
	read -r missing gap <<<"$(missing_readings)"
	require_for_yes "$missing == 0 && $gap <= 15" "samples: $missing samples from the traffic lack a reading of pressure or swap, and the longest time between two samples was $gap seconds"
	require_for_yes "${samples:-0} >= $min_samples" "traffic: both copies were answering in ${samples:-0} samples, at least $min_samples are needed"
	if [ "$answer" = 0 ]; then
		echo "ANSWER two copies of $model fit beside a cluster of $cluster_mib MiB"
	else
		echo "ANSWER two copies of $model do not fit beside a cluster of $cluster_mib MiB"
	fi
	stop "$first" "$second"
}

for index in "${!models[@]}"; do
	model=${models[index]}
	path=${paths[index]}
	measure
	[ "$answer" != 0 ] || break
done
exit "$answer"
