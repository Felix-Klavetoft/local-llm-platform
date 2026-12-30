#!/usr/bin/env bash
set -euo pipefail

if [ $# -ne 0 ]; then
	echo "usage: trials/vllm/run.sh, without arguments" >&2
	exit 64
fi
if [ "${TRIAL_ENVIRONMENT:-}" != clean ]; then
	exec env -i HOME="$HOME" PATH="$PATH" TRIAL_ENVIRONMENT=clean bash "${BASH_SOURCE[0]}"
fi
cd "$(dirname "${BASH_SOURCE[0]}")"

model=Qwen/Qwen3-0.6B
revision=c1899de289a04d12100db370d81485cdf75e47ca
slots=4
clients=6
load_tokens=600
hangup_tokens=3500
hangup_seconds=2
curl_time_limit_exit=28
most_late_tokens=350
look_seconds=0.2
most_look_age_ms=500

export HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_IMPLICIT_TOKEN=1
uv sync --locked --quiet
.venv/bin/hf download "$model" --revision "$revision" --quiet >/dev/null

work=$(mktemp -d)
server=
cleanup() {
	local status=$?
	if [ "$status" -ne 0 ] && [ -f "$work/server.log" ]; then
		tail -n 20 "$work/server.log" >&2
	fi
	if [ -n "$server" ]; then
		kill "$server" 2>/dev/null || true
		wait "$server" 2>/dev/null || true
	fi
	rm -rf "$work"
}
trap cleanup EXIT

fail() {
	echo "FAIL $1"
	exit 1
}

gpu() {
	ioreg -r -c AGXAccelerator -d 1 | sed -n 's/.*"Device Utilization %"=\([0-9]*\).*/\1/p' | head -n 1
}
idle_gpu=$(gpu)

port=$(.venv/bin/python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
url=http://127.0.0.1:$port
key=$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')

HF_HUB_OFFLINE=1 VLLM_NO_USAGE_STATS=1 VLLM_API_KEY=$key .venv/bin/vllm serve "$model" \
	--revision "$revision" --served-model-name "$model" \
	--host 127.0.0.1 --port "$port" \
	--max-model-len 4096 --max-num-seqs "$slots" --kv-cache-memory-bytes 1073741824 \
	--no-enable-prefix-caching >"$work/server.log" 2>&1 &
server=$!

request() {
	curl -q --noproxy '*' -sN "$@"
}

ask() {
	local tokens=$1
	shift
	jq -nc --arg model "$model" --argjson tokens "$tokens" '{
		model: $model, max_tokens: $tokens, ignore_eos: true, temperature: 0,
		stream: true, stream_options: {include_usage: true},
		messages: [{role: "user", content: "Tell a long story about a lighthouse."}]
	}' | request "$url/v1/chat/completions" -H "Authorization: Bearer $key" -H 'Content-Type: application/json' -d @- "$@"
}

pick() {
	awk -v name="$1" 'index($0, name "{") == 1 { value = $NF; found = 1 } END { if (!found) exit 1; printf "%d\n", value }'
}

metric() {
	request -f "$url/metrics" | pick "$1"
}

pieces_of_text() {
	sed -n '$!s/^data: {/{/p' "$1" | jq -s '[.[] | select((.choices[0].delta.content // "") != "")] | length'
}

now_ms() {
	perl -MTime::HiRes=time -e 'printf "%d", time * 1000'
}

finished() {
	request -f "$url/metrics" | awk '/^vllm:request_success_total{/ && !/finished_reason="abort"/ { sum += $NF } END { printf "%d\n", sum }'
}

usage() {
	sed -n 's/^data: {/{/p' "$1" | jq -s '[.[].usage.completion_tokens // empty] | last'
}

wait_idle() {
	for _ in $(seq 1 60); do
		if [ "$(metric vllm:num_requests_running)" = 0 ] && [ "$(metric vllm:num_requests_waiting)" = 0 ]; then
			return
		fi
		sleep 0.5
	done
	fail "vLLM still has requests after 30 seconds"
}

for _ in $(seq 1 120); do
	kill -0 "$server" 2>/dev/null || fail "vLLM stopped while it started"
	request -f -o /dev/null "$url/health" && break
	sleep 1
done
request -f -o /dev/null "$url/health" || fail "vLLM was not ready after 120 seconds"

echo "commit $(git rev-parse HEAD), $(git status --porcelain -- . | wc -l | tr -d ' ') changed files in trials/vllm"
echo "$(sysctl -n machdep.cpu.brand_string), $(($(sysctl -n hw.memsize) / 1073741824)) GB, macOS $(sw_vers -productVersion)"
.venv/bin/python -c 'from importlib.metadata import version; print(*(f"{name} {version(name)}" for name in ("vllm", "vllm-metal", "mlx")), sep=", ")'
echo "$model $revision"

device=$(grep -o 'MLX device set to: Device([^)]*)' "$work/server.log" || true)
[ "$device" = 'MLX device set to: Device(gpu, 0)' ] || fail "vLLM did not choose the GPU: $device"
echo "PASS gpu: vLLM logged '$device'"

ask 32 >"$work/usage"
[ "$(usage "$work/usage")" = 32 ] || fail "the stream did not report 32 answer tokens"
wait_idle
echo "PASS usage: the client asked for 32 tokens, and the stream reported 32"

before=$(metric vllm:generation_tokens_total)
: >"$work/hangup"
ask "$hangup_tokens" --max-time "$hangup_seconds" >"$work/hangup" &
client=$!
looks=0
while kill -0 "$client" 2>/dev/null; do
	look_started=$(now_ms)
	pieces=$(pieces_of_text "$work/hangup")
	if request -f --max-time "$look_seconds" "$url/metrics" >"$work/look" && kill -0 "$client" 2>/dev/null; then
		looks=$((looks + 1))
		seen_at=$look_started
		seen_pieces=$pieces
		seen_running=$(pick vllm:num_requests_running <"$work/look")
		seen_tokens=$(($(pick vllm:generation_tokens_total <"$work/look") - before))
	fi
	sleep 0.05
done
left=0
wait "$client" || left=$?
gone_at=$(now_ms)
[ "$left" = "$curl_time_limit_exit" ] || fail "the stream ended before the client hung up, curl exit $left"
[ "$looks" -gt 0 ] || fail "/metrics never replied within $look_seconds seconds while the client was connected"
age=$((gone_at - seen_at))
[ "$age" -le "$most_look_age_ms" ] || fail "the last look was $age ms before the client hung up, at most $most_look_age_ms is allowed"
[ "$seen_pieces" -gt 0 ] || fail "no text had arrived at the last look, $age ms before the client hung up"
[ "$seen_running" = 1 ] || fail "vLLM reported $seen_running running requests at the last look, $age ms before the client hung up"
wait_idle
late=$(($(metric vllm:generation_tokens_total) - before - seen_tokens))
[ "$late" -le "$most_late_tokens" ] || fail "vLLM made $late more tokens after the last look"
[ "$(finished)" = 1 ] || fail "vLLM did not count exactly one finished answer, the one before the hang-up"
echo "PASS stream: $seen_pieces pieces of text had arrived and vLLM reported one running request, at most $age ms before the client hung up"
echo "PASS hang-up: the client hung up (curl exit $left). After the last look, where vLLM had made $seen_tokens of $hangup_tokens tokens, it made $late more, then reported no running request, and did not count the answer as finished"
echo "vLLM's own counter of aborted requests: $(request -f "$url/metrics" | awk '/^vllm:request_success_total{.*finished_reason="abort"/ { printf "%d", $NF }')"

before=$(metric vllm:generation_tokens_total)
pids=()
for client in $(seq 1 "$clients"); do
	ask "$load_tokens" >"$work/load$client" &
	pids+=($!)
done
most_running=0
most_waiting=0
most_gpu=0
while kill -0 "${pids[@]}" 2>/dev/null; do
	running=$(metric vllm:num_requests_running)
	waiting=$(metric vllm:num_requests_waiting)
	busy=$(gpu)
	[ "$running" -le "$most_running" ] || most_running=$running
	[ "$waiting" -le "$most_waiting" ] || most_waiting=$waiting
	[ "$busy" -le "$most_gpu" ] || most_gpu=$busy
	sleep 0.2
done
wait "${pids[@]}"
wait_idle
made=$(($(metric vllm:generation_tokens_total) - before))
reported=0
for client in $(seq 1 "$clients"); do
	reported=$((reported + $(usage "$work/load$client")))
done
[ "$most_running" = "$slots" ] || fail "at most $most_running requests ran at once, expected $slots"
[ "$most_waiting" -gt 0 ] || fail "no request waited"
[ "$made" = "$reported" ] || fail "/metrics counted $made tokens and the answers reported $reported"
echo "PASS metrics: with $clients clients, running went 0 to $most_running to 0 and waiting 0 to $most_waiting to 0"
echo "PASS metrics: the token counter rose by $made, and the answers reported $reported"
echo "GPU use of the whole Mac: $idle_gpu% before vLLM started, at most $most_gpu% during it"
