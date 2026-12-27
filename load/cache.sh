#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 2 ]; then
	echo "usage: load/cache.sh <new file for the measurements> <requests at once>:<cache in bytes>..." >&2
	exit 64
fi
file=$1
shift
if [ -e "$file" ]; then
	echo "$file exists" >&2
	exit 1
fi
file=$(cd "$(dirname "$file")" && pwd)/$(basename "$file")
cd "$(dirname "${BASH_SOURCE[0]}")/.."

work=$(mktemp -d)
server=
stop_server() {
	if [ -n "$server" ]; then
		kill "$server" 2>/dev/null || true
		wait "$server" 2>/dev/null || true
		server=
	fi
}
cleanup() {
	local status=$?
	trap '' HUP INT TERM
	[ "$status" -eq 0 ] || tail -n 20 "$work"/*.log >&2 || true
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

export HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_IMPLICIT_TOKEN=1 VLLM_NO_USAGE_STATS=1 no_proxy='*'
bin=$PWD/trials/vllm/.venv/bin
first=$(jq '.versions[.first]' src/local_llm_platform/releases/versions.json)
path=$HF_HUB_CACHE/models--$(jq -r '"\(.repository | sub("/"; "--"))/snapshots/\(.revision)"' <<<"$first")
VLLM_API_KEY=$(openssl rand -hex 32)
export VLLM_API_KEY OPENAI_API_KEY=$VLLM_API_KEY

wired_bytes() {
	vm_stat | awk '/^Mach/ { size = $8 } /^Pages wired down/ { print $4 * size }'
}

processes() {
	echo "$1"
	local child
	for child in $(pgrep -P "$1"); do
		processes "$child"
	done
}

footprints() {
	local process
	for process in $(processes "$server"); do
		footprint --noCategories -f bytes -p "$process" | awk '$1 == "phys_footprint:" { print $2 }'
	done | jq -sc 'sort | reverse'
}

commit=$(git describe --always --abbrev=40 --exclude='*' --dirty)
for setting in "$@"; do
	requests=${setting%%:*}
	cache=${setting#*:}
	flags=()
	while read -r flag; do
		flags+=("$flag")
	done < <(jq -r --argjson requests "$requests" --argjson cache "$cache" '.settings + {max_num_seqs: $requests, kv_cache_memory_bytes: $cache} | to_entries[] | "--\(.key | gsub("_"; "-"))=\(.value)"' <<<"$first")
	port=$("$bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
	before=$(describe_mac)
	wired_before=$(wired_bytes)
	"$bin/vllm" serve "$path" --served-model-name model --host 127.0.0.1 --port "$port" "${flags[@]}" \
		--language-model-only --no-enable-prefix-caching >"$work/server.log" 2>&1 &
	server=$!
	for _ in $(seq 1 600); do
		kill -0 "$server" 2>/dev/null || fail "vLLM stopped while it started"
		! curl -q --noproxy '*' -sf -o /dev/null "http://127.0.0.1:$port/health" || break
		sleep 0.2
	done
	"$bin/vllm" bench serve --backend openai-chat --endpoint /v1/chat/completions --base-url "http://127.0.0.1:$port" \
		--model model --tokenizer "$path" --dataset-name random --random-input-len 512 --random-output-len 128 \
		--num-prompts 32 --max-concurrency 8 --ignore-eos --temperature 0 --seed 0 --disable-tqdm \
		--save-result --result-dir "$work" --result-filename bench.json >"$work/bench.log" 2>&1 &
	bench=$!
	: >"$work/samples"
	while kill -0 "$bench" 2>/dev/null; do
		jq -nc --argjson wired "$(wired_bytes)" --argjson footprints "$(footprints)" '{wired: $wired, footprints: $footprints}' >>"$work/samples"
		sleep 0.5
	done
	wait "$bench" || fail "the benchmark ended with an error"
	jq -e '.failed == 0 and .completed == 32' "$work/bench.json" >/dev/null || fail "not every request got an answer"
	stop_server
	check_mac
	jq -nc --arg commit "$commit" --arg flags "${flags[*]}" --arg before "$before" --argjson cache "$cache" \
		--argjson wired_before "$wired_before" --slurpfile samples "$work/samples" '{
			commit: $commit, flags: $flags, before: $before, cache_bytes: $cache, samples: ($samples | length),
			wired_growth_bytes: (([$samples[].wired] | max) - $wired_before),
			footprint_bytes: ($samples | max_by(.footprints | add) | .footprints),
			largest_footprint_bytes: ([$samples[].footprints | max] | max)
		}' | tee -a "$file"
	sleep 5
done
