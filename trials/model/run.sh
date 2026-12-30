#!/usr/bin/env bash
set -euo pipefail

for name in $(compgen -e); do
	case $name in
	HOME | PATH) ;;
	*) unset "$name" 2>/dev/null || true ;;
	esac
done
if [[ $(pmset -g batt) != *"'AC Power'"* ]]; then
	echo "the Mac runs on battery, so nothing was measured. Plug it in first" >&2
	exit 1
fi
if [ $# -ne 1 ] || ! mkdir "$1"; then
	echo "usage: trials/model/run.sh <new folder for the replies and measurements>" >&2
	exit 64
fi
results=$(cd "$1" && pwd)
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
caffeinate -i -w $$ &

candidates=(
	mlx-community/Qwen3-4B-Instruct-2507-4bit@50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b
	mlx-community/Qwen3.5-4B-MLX-4bit@32f3e8ecf65426fc3306969496342d504bfa13f3
	mlx-community/granite-4.1-3b-4bit@b1b476b5a17c46b7d6cd663b4a8ed44b66720aef
	mlx-community/Phi-4-mini-instruct-4bit@ac1c269cb4222a4e136a3d09edad301056c1f36a
	mlx-community/SmolLM3-3B-4bit@d3a7e0594d6642dbcfb7d149bed8b0bdf49f95ce
)
rounds=3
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
	echo "FAIL $1"
	exit 1
}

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

start_server() {
	port=$("$bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
	url=http://127.0.0.1:$port
	HF_HUB_OFFLINE=1 VLLM_API_KEY=$key "$bin/vllm" serve "$1" --served-model-name model \
		--host 127.0.0.1 --port "$port" \
		--max-model-len 4096 --max-num-seqs 4 --max-num-batched-tokens 256 --kv-cache-memory-bytes 671088640 \
		--language-model-only --no-enable-prefix-caching >"$work/last.log" 2>&1 &
	server=$!
	for _ in $(seq 1 120); do
		kill -0 "$server" 2>/dev/null || fail "vLLM stopped while it started"
		! request -o /dev/null "$url/health" || return 0
		sleep 1
	done
	fail "vLLM was not ready after 120 seconds"
}

ask_questions() {
	local question
	jq -c '.[]' trials/model/questions.json | while read -r question; do
		jq -c '{
			model: "model", temperature: 0, max_tokens: 512,
			chat_template_kwargs: {enable_thinking: false},
			messages: [{role: "user", content: .prompt}]
		}' <<<"$question" |
			request "$url/v1/chat/completions" -H @"$work/key" -H 'Content-Type: application/json' -d @- |
			jq -c --argjson question "$question" \
				'{id: $question.id, text: .choices[0].message.content, finish_reason: .choices[0].finish_reason}'
	done
}

measure_speed() {
	local clients=$2 prompts=$3 file=$4
	HF_HUB_OFFLINE=1 OPENAI_API_KEY=$key "$bin/vllm" bench serve \
		--backend openai-chat --endpoint /v1/chat/completions --base-url "$url" \
		--model model --tokenizer "$1" --dataset-name random \
		--random-input-len "$input_tokens" --random-output-len "$output_tokens" \
		--num-prompts "$prompts" --max-concurrency "$clients" --num-warmups "$clients" \
		--ignore-eos --temperature 0 --seed 0 --disable-tqdm \
		--save-result --save-detailed --result-dir "${file%/*}" --result-filename "${file##*/}" >"$work/last.log" 2>&1
	jq -e --argjson prompts "$prompts" --argjson tokens "$output_tokens" \
		'.failed == 0 and .completed == $prompts and .total_output_tokens == $prompts * $tokens' "$file" >/dev/null ||
		fail "not every request got $output_tokens tokens, see $file"
}

gpu() {
	ioreg -r -c AGXAccelerator -d 1 | sed -n 's/.*"Device Utilization %"=\([0-9]*\).*/\1/p' | head -n 1
}

wait_for_idle_gpu() {
	local quiet=0
	for _ in $(seq 1 60); do
		if [ "$(gpu)" -le 10 ]; then
			quiet=$((quiet + 1))
		else
			quiet=0
		fi
		[ "$quiet" -lt 3 ] || return 0
		sleep 1
	done
	fail "something else used the GPU for a minute"
}

beside() {
	echo "GPU $(gpu)%, load $(sysctl -n vm.loadavg), busiest: $(ps -Aceo %cpu,comm -r | sed -n '2,4p' | tr -s ' ' | paste -sd ';' -)"
}

key=$("$bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')
echo "Authorization: Bearer $key" >"$work/key"

echo "commit $(git rev-parse HEAD), $(git status --porcelain -- trials | wc -l | tr -d ' ') changed files in trials"
echo "$(sysctl -n machdep.cpu.brand_string), $(($(sysctl -n hw.memsize) / 1073741824)) GB, macOS $(sw_vers -productVersion), $(pmset -g batt | head -n 1)"
"$bin/python" -c 'from importlib.metadata import version; print(*(f"{name} {version(name)}" for name in ("vllm", "vllm-metal", "mlx")), sep=", ")'
paths=()
for candidate in "${candidates[@]}"; do
	path=$("$bin/hf" download "${candidate%@*}" --revision "${candidate#*@}" --quiet)
	paths+=("$path")
	echo "$candidate, $(du -skL "$path" | awk '{ printf "%.2f", $1 / 1048576 }') GB"
done

for round in $(seq 1 "$rounds"); do
	for offset in $(seq 0 $((${#candidates[@]} - 1))); do
		index=$(((round - 1 + offset) % ${#candidates[@]}))
		path=${paths[index]}
		name=${candidates[index]%@*}
		name=${name#*/}
		run=$results/round-$round/$name
		mkdir -p "$run"
		wait_for_idle_gpu
		echo "round $round, $name, before it started: $(beside)"
		start_server "$path"
		ask_questions >"$run/replies.jsonl"
		measure_speed "$path" 1 5 "$run/clients-1.json"
		measure_speed "$path" 4 16 "$run/clients-4.json"
		for process in $(processes "$server"); do
			footprint --noCategories -f bytes -p "$process" | awk '/phys_footprint_peak/ { print $2 }'
		done >"$run/peak-bytes"
		stop_server
	done
done

echo
PYTHONPATH=src uv run --no-project --quiet --python 3.15 python -m trials.model.report "$results"
