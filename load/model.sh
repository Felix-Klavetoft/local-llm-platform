#!/usr/bin/env bash
set -euo pipefail

for name in $(compgen -e); do
	case $name in
	HOME | PATH) ;;
	*) unset "$name" 2>/dev/null || true ;;
	esac
done
if [[ $# -lt 2 || ! $1 =~ ^[1-9][0-9]*$ ]]; then
	echo "usage: load/model.sh <round, from 1> <folder for the measurements> [variant...]" >&2
	exit 64
fi
round=$1
mkdir -p "$2/round-$round"
results=$(cd "$2/round-$round" && pwd)
shift 2
cd "$(dirname "${BASH_SOURCE[0]}")/.."
caffeinate -i -w $$ &

first=$(jq '.versions[.first]' src/local_llm_platform/releases/versions.json)
eight_bit=mlx-community/Qwen3-4B-Instruct-2507-8bit@0e42af58449718de7931ee04f28191fbe6c43a56
variants=(baseline requests-8 requests-8-cache context-8192 8-bit)
input_tokens=512
output_tokens=128

work=$(mktemp -d)
server=
cleanup() {
	local status=$?
	trap '' HUP INT TERM
	if [ "$status" -ne 0 ] && [ -f "$work/last.log" ]; then
		tail -n 20 "$work/last.log" >&2
	fi
	stop_server
	rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

fail() {
	echo "FAIL $1" >&2
	exit 1
}

. load/mac.sh
check_mac

uv_cache=$(uv cache dir)
uv_python=$(uv python dir)
export UV_CACHE_DIR=$uv_cache UV_PYTHON_INSTALL_DIR=$uv_python
export HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_UPDATE_CHECK=1
export HOME=$work VLLM_NO_USAGE_STATS=1 no_proxy='*'
uv sync --project trials/vllm --locked --quiet
bin=$PWD/trials/vllm/.venv/bin

request() {
	curl -q --noproxy '*' -sf "$@"
}

processes() {
	echo "$1"
	local child
	for child in $(pgrep -P "$1"); do
		processes "$child"
	done
}

stop_server() {
	if [ -n "$server" ]; then
		kill "$server" 2>/dev/null || true
		wait "$server" 2>/dev/null || true
		server=
	fi
}

now() {
	perl -MTime::HiRes=time -e 'printf "%.2f", time'
}

start_server() {
	local began
	port=$("$bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
	url=http://127.0.0.1:$port
	began=$(now)
	HF_HUB_OFFLINE=1 VLLM_API_KEY=$key "$bin/vllm" serve "$path" --served-model-name model \
		--host 127.0.0.1 --port "$port" "${flags[@]}" \
		--language-model-only --no-enable-prefix-caching >"$work/last.log" 2>&1 &
	server=$!
	for _ in $(seq 1 600); do
		kill -0 "$server" 2>/dev/null || fail "vLLM stopped while it started"
		if request -o /dev/null "$url/health"; then
			start_seconds=$(perl -e 'printf "%.1f", $ARGV[1] - $ARGV[0]' "$began" "$(now)")
			return
		fi
		sleep 0.2
	done
	fail "vLLM was not ready after 120 seconds"
}

ask_questions() {
	local question
	jq -c '.[]' trials/model/questions.json | while read -r question; do
		jq -c '{
			model: "model", temperature: 0, max_tokens: 512,
			messages: [{role: "user", content: .prompt}]
		}' <<<"$question" |
			request "$url/v1/chat/completions" -H @"$work/key" -H 'Content-Type: application/json' -d @- |
			jq -c --argjson question "$question" \
				'{id: $question.id, text: .choices[0].message.content, finish_reason: .choices[0].finish_reason}'
	done
}

gpu() {
	ioreg -r -c AGXAccelerator -d 1 | sed -n 's/.*"Device Utilization %"=\([0-9]*\).*/\1/p' | head -n 1
}

wait_for_idle_gpu() {
	local quiet=0
	for _ in $(seq 1 60); do
		if [ "$(gpu)" -le 50 ]; then
			quiet=$((quiet + 1))
		else
			quiet=0
		fi
		[ "$quiet" -lt 3 ] || return 0
		sleep 1
	done
	fail "something else used the GPU for a minute"
}

bench() {
	local clients=$1 prompts=$2 warmups=$3 tokens_in=$4 raw=$work/bench.json
	HF_HUB_OFFLINE=1 OPENAI_API_KEY=$key "$bin/vllm" bench serve \
		--backend openai-chat --endpoint /v1/chat/completions --base-url "$url" \
		--model model --tokenizer "$path" --dataset-name random \
		--random-input-len "$tokens_in" --random-output-len "$output_tokens" \
		--num-prompts "$prompts" --max-concurrency "$clients" --num-warmups "$warmups" \
		--ignore-eos --temperature 0 --seed 0 --disable-tqdm \
		--save-result --save-detailed --result-dir "$work" --result-filename bench.json >"$work/bench.log" 2>&1 ||
		fail "the benchmark ended with an error: $(tail -n 5 "$work/bench.log")"
	jq -e --argjson prompts "$prompts" --argjson tokens "$output_tokens" \
		'.failed == 0 and .completed == $prompts and .total_output_tokens == $prompts * $tokens' "$raw" >/dev/null ||
		fail "not every request got $output_tokens tokens: $(jq -c '{completed, failed, total_output_tokens}' "$raw")"
	jq -c --argjson clients "$clients" --argjson warmups "$warmups" '{
		clients: $clients, warmups: $warmups, requests: .completed,
		input_tokens: (.total_input_tokens / .completed | round),
		tokens_per_second: .output_throughput,
		first_token_ms: [.ttfts[] * 1000],
		next_token_ms: [.itls[] | (add / length) * 1000]
	}' "$raw"
	rm "$raw"
}

footprints() {
	local process
	for process in $(processes "$server"); do
		footprint --noCategories -f bytes -p "$process" | awk -v name="$1:" '$1 == name { print $2 }'
	done
}

measure() {
	local variant=$1 model change='{}' settings context before sampler file
	model=$(jq -r '"\(.repository)@\(.revision)"' <<<"$first")
	case $variant in
	baseline) ;;
	requests-8) change='{"max_num_seqs": 8}' ;;
	requests-8-cache) change='{"max_num_seqs": 8, "kv_cache_memory_bytes": 1342177280}' ;;
	context-8192) change='{"max_model_len": 8192, "kv_cache_memory_bytes": 1342177280}' ;;
	8-bit) model=$eight_bit ;;
	*) fail "there is no variant $variant" ;;
	esac
	settings=$(jq --argjson change "$change" '.settings + $change' <<<"$first")
	context=$(jq .max_model_len <<<"$settings")
	flags=()
	while read -r flag; do
		flags+=("$flag")
	done < <(jq -r 'to_entries[] | "--\(.key | gsub("_"; "-"))=\(.value)"' <<<"$settings")
	path=$HF_HUB_CACHE/models--$(sed 's|/|--|; s|@|/snapshots/|' <<<"$model")
	[ -d "$path" ] || fail "$model is not downloaded"
	file=$results/$variant.json
	[ ! -e "$file" ] || fail "$file exists"

	wait_for_idle_gpu
	before="$(describe_mac), GPU $(gpu)%"
	echo "round $round, $variant: $before"
	start_server
	footprints phys_footprint >"$work/ready"
	{
		bench 1 1 0 "$input_tokens"
		bench 1 5 1 "$input_tokens"
	} >"$work/speeds"
	ask_questions >"$work/replies"
	while kill -0 $$; do
		gpu
		sleep 1
	done >"$work/gpu" &
	sampler=$!
	bench 4 16 4 "$input_tokens" >>"$work/speeds"
	kill "$sampler"
	wait "$sampler" 2>/dev/null || true
	bench 8 32 8 "$input_tokens" >>"$work/speeds"
	bench 1 2 0 $((context - output_tokens - 32)) >"$work/long"
	preemptions=$(request "$url/metrics" -H @"$work/key" | awk '/^vllm:num_preemptions_total{/ { print $NF; found = 1 } END { exit !found }') ||
		fail "vLLM does not count preemptions"
	footprints phys_footprint >"$work/end"
	footprints phys_footprint_peak >"$work/peak"
	stop_server
	check_mac
	jq -n \
		--arg variant "$variant" --arg model "$model" --arg started "$started" --arg commit "$commit" \
		--arg hardware "$hardware" --arg versions "$versions" --arg flags "${flags[*]}" \
		--argjson start_seconds "$start_seconds" --argjson preemptions "$preemptions" \
		--arg before "$before" --arg after "$(describe_mac)" \
		--slurpfile speeds "$work/speeds" --slurpfile long "$work/long" --slurpfile replies "$work/replies" \
		--slurpfile gpu "$work/gpu" --slurpfile ready "$work/ready" --slurpfile end "$work/end" --slurpfile peak "$work/peak" '{
			variant: $variant, model: $model, flags: $flags, commit: $commit, started: $started,
			hardware: $hardware, versions: $versions, start_seconds: $start_seconds,
			cold: $speeds[0], warm: $speeds[1:], long_prompt: $long[0],
			preemptions: $preemptions, before: $before, after: $after,
			gpu_percent_at_4_clients: $gpu, ready_bytes: $ready, end_bytes: $end, peak_bytes: $peak, replies: $replies
		}' >"$file"
}

key=$("$bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')
echo "Authorization: Bearer $key" >"$work/key"
started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
commit=$(git describe --always --abbrev=40 --exclude='*' --dirty)
hardware=$(hardware)
versions=$("$bin/python" -c 'from importlib.metadata import version; print(*(f"{name} {version(name)}" for name in ("vllm", "vllm-metal", "mlx")), sep=", ")')
echo "commit $commit, $hardware, $versions"
if [ $# -gt 0 ]; then
	variants=("$@")
fi
for offset in $(seq 0 $((${#variants[@]} - 1))); do
	measure "${variants[$(((round - 1 + offset) % ${#variants[@]}))]}"
done
echo "done after $SECONDS seconds"
