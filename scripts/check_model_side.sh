#!/usr/bin/env bash
set -euo pipefail

if [ "${1:-}" != clean ]; then
	exec env -i HOME="$HOME" PATH="$PATH" bash "${BASH_SOURCE[0]}" clean
fi
cd "$(dirname "${BASH_SOURCE[0]}")/.."

time_limit=8
stop_limit=10
finish_seconds=10
tokens=3500
marker=marker-$RANDOM-$RANDOM-$RANDOM
model=mlx-community/Qwen3-4B-Instruct-2507-4bit
version=$(jq -r .first src/local_llm_platform/releases/versions.json)
curl_broken_exit=18
curl_time_limit_exit=28

uv sync --locked --quiet
work=$(mktemp -d)
command=
cleanup() {
	local status=$?
	if [ "$status" -ne 0 ] && [ -f "$work/log" ]; then
		tail -n 20 "$work/log"
	fi
	if [ -n "$command" ]; then
		kill "$command" 2>/dev/null || true
		wait "$command" 2>/dev/null || true
	fi
	rm -rf "$work"
}
trap cleanup EXIT

pass() {
	echo "PASS $*"
}

fail() {
	echo "FAIL $*"
	exit 1
}

RELAY_KEY=$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')
export RELAY_KEY
echo "Authorization: Bearer $RELAY_KEY" >"$work/key"
echo "Authorization: Bearer wrong" >"$work/wrong"
port=$(.venv/bin/python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
mkdir "$work/home"
ln -s "$HOME/.cache" "$work/home/.cache"

request() {
	local path=$1
	shift
	curl -q --noproxy '*' --path-as-is -sN "http://127.0.0.1:$port$path" "$@"
}

with_key() {
	request "$@" -H @"$work/key"
}

status() {
	"$@" -o "$work/body" -w '%{http_code}'
}

expect() {
	local wanted=$1 got
	shift
	got=$(status "$@") || true
	[ "$got" = "$wanted" ] || fail "${*:2} gave $got, expected $wanted"
}

chat() {
	local body
	body=$(mktemp "$work/chat.XXXXXX")
	jq -nc --arg model "$model" --arg text "$marker Tell a long story about a lighthouse." --argjson tokens "$1" --argjson stream "$2" --argjson more "${more:-null}" '
		{model: $model, max_tokens: $tokens, ignore_eos: true, temperature: 0, stream: $stream, messages: [{role: "user", content: $text}]}
		| . + $more
		| if $stream then .stream_options = {include_usage: true} else . end' >"$body"
	with_key /v1/chat/completions -H 'Content-Type: application/json' -d @"$body" "${@:3}"
}

state() {
	with_key "/generations/$1" -f | jq -r .state
}

wait_for_end() {
	local now
	for _ in $(seq 1 "$2"); do
		now=$(state "$1")
		[ "$now" = running ] || break
		sleep 0.1
	done
	[ "$now" = ended ] || fail "generation $1 is $now, expected ended"
}

all_ended() {
	local process
	for process in $(cat "$work/processes"); do
		[[ $(ps -o stat= -p "$process") =~ ^Z?$ ]] || fail "process $process of vLLM is still running"
	done
}

expect_local_ports() {
	local listening others
	listening=$(lsof -a -nP -g "$vllm" -iTCP -sTCP:LISTEN -Fn | sed -n 's/^n//p') || fail "vLLM has no open port"
	others=$(grep -vE '^(127\.0\.0\.1|\[::1\]):' <<<"$listening") || true
	[ -z "$others" ] || fail "vLLM listens on $others, and not only on 127.0.0.1 or ::1"
	pass "ports: all $(wc -l <<<"$listening" | tr -d ' ') that vLLM's processes listen on are on 127.0.0.1 or ::1"
}

wait_until_ready() {
	for _ in $(seq 1 1300); do
		! with_key /health -f -o /dev/null || break
		kill -0 "$command" 2>/dev/null || fail "the command ended while it started"
		sleep 0.1
	done
	expect 200 with_key /health
	vllm=$(pgrep -P "$command")
	pgrep -g "$vllm" >"$work/processes"
	expect_local_ports
}

hang_up() {
	pkill -P "$1" -x curl
	wait "$1" 2>/dev/null || true
}

metric() {
	with_key /metrics -f | awk -v name="$1{" 'index($0, name) == 1 { value = $NF; found = 1 } END { if (!found) exit 1; printf "%d\n", value }'
}

gpu() {
	with_key /metrics/gpu -f | awk '$1 == "mac_gpu_busy_seconds_total" { value = $2; found = 1 } END { if (!found) exit 1; print value }'
}

gpu_growth() {
	local before after
	before=$(gpu) || return 1
	sleep 2
	after=$(gpu) || return 1
	awk -v before="$before" -v after="$after" 'BEGIN { printf "%.2f\n", after - before }'
}

wait_for_running() {
	local running
	for _ in $(seq 1 50); do
		running=$(metric vllm:num_requests_running)
		[ "$running" != "$1" ] || return 0
		sleep 0.1
	done
	fail "vLLM still reports $running running requests after 5 seconds, expected $1"
}

expect_stopped() {
	local running waiting try
	for try in $(seq 1 10); do
		running=$(metric vllm:num_requests_running)
		waiting=$(metric vllm:num_requests_waiting)
		[ "$running $waiting" != "0 0" ] || break
		sleep 0.1
	done
	[ "$running $waiting" = "0 0" ] || fail "$1: vLLM still has $running running and $waiting waiting requests after the relay said ended"
	pass "$1: vLLM has no running or waiting request, seen in check $try after the relay said ended"
}

start() {
	HOME=$work/home .venv/bin/python -m local_llm_platform.model_side --alone --port "$port" --time-limit "$time_limit" --stop-limit "$stop_limit" >>"$work/log" 2>&1 &
	command=$!
	: >"$work/processes"
	wait_until_ready
}

expect_ended() {
	local wanted=$1 code=0
	wait "$command" || code=$?
	command=
	[ "$code" = "$wanted" ] || fail "the command ended with $code, expected $wanted"
	all_ended
	! request /health -o /dev/null || fail "the relay still answers"
	pass "$2: the command ended with $code after $SECONDS seconds, and none of the $(wc -l <"$work/processes" | tr -d ' ') vLLM processes runs"
}

echo "commit $(git rev-parse HEAD 2>/dev/null || echo unknown), $(git status --porcelain 2>/dev/null | wc -l | tr -d ' ') changed files"
echo "$(uname -srm), time limit $time_limit seconds, stop limit $stop_limit seconds"
start
echo "ready after $SECONDS seconds"

for key in no wrong; do
	header=()
	[ "$key" = no ] || header=(-H @"$work/wrong")
	for path in /v1/chat/completions /tokenize /health /metrics /metrics/gpu /generations/one /v1/models /; do
		expect 401 request "$path" ${header[@]+"${header[@]}"}
		expect 401 request "$path" -d '{}' ${header[@]+"${header[@]}"}
	done
done
pass "key: 401 on eight paths, with GET and POST, without a key and with a wrong one"

refused=(/v1/models /v1/completions /detokenize /docs /openapi.json / //metrics /metrics/ /%6detrics /v1/../metrics /metrics/../v1/models /v1/chat%2Fcompletions /health/..%2fmetrics)
for path in "${refused[@]}"; do
	expect 404 with_key "$path"
	expect 404 with_key "$path" -d '{}'
done
expect 404 with_key /v1/chat/completions
expect 404 with_key /metrics -d '{}'
expect 404 with_key /generations/one -d '{}'
pass "paths: 404 with the right key, GET and POST, for ${refused[*]}, and for the wrong method on three allowed paths"

expect 200 with_key /tokenize -H 'Content-Type: application/json' -d "$(jq -nc --arg model "$model" '{model: $model, prompt: "one two three"}')"
[ "$(jq .count "$work/body")" = 3 ] || fail "the three words were not counted as 3 tokens"
pass "token counting: $(jq -c '{count}' "$work/body")"
expect 200 with_key "/versions/$version/health"
expect 200 with_key "/versions/$version/tokenize" -H 'Content-Type: application/json' -d "$(jq -nc --arg model "$model" '{model: $model, prompt: "one two three"}')"
expect 404 with_key /versions/another/health
pass "version: $version answers under its name, and another one gets 404"
expect 200 chat 16 false -H 'Generation-Id: whole'
wait_for_end whole 50
expect 409 chat 16 false -H 'Generation-Id: whole'
[ "$(state never-sent)" = unknown ] || fail "a generation that was never sent is not unknown"
expect 409 chat 16 false -H 'Generation-Id: never-sent'
pass "generations: ended after a whole answer, unknown for one that was never sent, and 409 for both ids afterwards"
expect 200 chat 16 false
[ "$(jq .usage.completion_tokens "$work/body")" = 16 ] || fail "the answer did not report 16 tokens"
expect 200 chat 16 true
grep -q '^data: \[DONE\]' "$work/body" || fail "the stream did not end with [DONE]"
pass "chat: 16 tokens in one answer, and a stream that ends with [DONE]"
expect 400 with_key /v1/chat/completions -H 'Content-Type: application/json' -d "{\"model\": \"$model\", \"messages\": \"$marker\"}"
pass "vLLM's own 400 comes through"

idle=$(gpu_growth) || fail "the GPU time is missing"
chat "$tokens" true -o "$work/answer" -H 'Generation-Id: gpu' 2>/dev/null & streaming=$!
wait_for_running 1
busy=$(gpu_growth) || fail "the GPU time is missing during a chat"
hang_up "$streaming"
wait_for_end gpu 50
awk -v idle="$idle" -v busy="$busy" 'BEGIN { exit !(busy > 1 && busy > idle) }' || fail "the GPU time grew by $idle seconds without a chat and by $busy during one"
pass "GPU: in 2 seconds, the GPU time grew by $idle seconds without a chat and by $busy during one"

for stream in true false; do
	name=$([ "$stream" = true ] && echo streams || echo waits)
	: >"$work/answer"
	chat "$tokens" "$stream" --max-time 2 -o "$work/answer" -H "Generation-Id: $name" &
	client=$!
	wait_for_running 1
	code=0
	wait "$client" || code=$?
	[ "$code" = "$curl_time_limit_exit" ] || fail "the caller did not hang up, curl exit $code"
	[ "$stream" = false ] || grep -q '^data: ' "$work/answer" || fail "no text arrived before the hang-up"
	wait_for_end "$name" 50
	expect_stopped "a caller that hangs up while it $name"
done

for more in '{"n": 2, "temperature": 1}' '{"n": 2, "temperature": 1, "use_beam_search": true}'; do
	name=$([[ "$more" = *beam* ]] && echo beams || echo choices)
	code=0
	chat 1000 false --max-time 1 -o /dev/null -H "Generation-Id: $name" || code=$?
	[ "$code" = "$curl_time_limit_exit" ] || fail "the caller did not hang up, curl exit $code"
	wait_for_end "$name" 50
	expect_stopped "a caller that hangs up with $more"
done
more=

chat "$tokens" true -o "$work/answer" -H 'Generation-Id: neighbour' 2>/dev/null & streaming=$!
wait_for_running 1
code=0
chat "$tokens" false --max-time 1 -o /dev/null -H 'Generation-Id: leaves' || code=$?
[ "$code" = "$curl_time_limit_exit" ] || fail "the caller did not hang up, curl exit $code"
wait_for_end leaves 50
[ "$(state neighbour)" = running ] || fail "the neighbour does not run"
wait_for_running 1
[ "$(state neighbour)" = running ] || fail "the neighbour does not run"
hang_up "$streaming"
wait_for_end neighbour 50
expect_stopped "two generations at once: one ended while the other ran, then the other"

clients=()
for number in $(seq 1 20); do
	chat "$tokens" "$([ $((number % 2)) = 0 ] && echo true || echo false)" --max-time "$(printf '0.%03d' $((number * 15)))" -o /dev/null -H "Generation-Id: early-$number" &
	clients+=("$!")
done
wait "${clients[@]}" || true
states=
for number in $(seq 1 20); do
	[ "$(state "early-$number")" = unknown ] || wait_for_end "early-$number" 100
	states+=$(state "early-$number")$'\n'
done
[ "$(grep -c ended <<<"$states")" -ge 10 ] || fail "fewer than 10 of the 20 early hang-ups reached the relay"
expect_stopped "20 callers that hang up after 15 to 300 ms: $(sort <<<"${states%$'\n'}" | uniq -c | awk '{ printf "%s%s %s", (NR > 1 ? ", " : ""), $1, $2 }')"

started=$SECONDS
code=0
chat "$tokens" true -o "$work/answer" -H 'Generation-Id: limit-streams' & streaming=$!
expect 504 chat "$tokens" false -H 'Generation-Id: limit-waits'
wait "$streaming" || code=$?
[ "$code" = "$curl_broken_exit" ] || fail "the stream was not broken off, curl exit $code"
! grep -q '^data: \[DONE\]' "$work/answer" || fail "the broken stream says that it is done"
pass "time limit: 504 for the caller that waits and a broken stream (curl exit $code) after $((SECONDS - started)) seconds"
wait_for_end limit-streams 50
wait_for_end limit-waits 50
expect_stopped "the time limit"

.venv/bin/python - "$port" <<'PYTHON' || fail "the relay answers on another address of this machine"
import socket, sys
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
    probe.connect(("192.0.2.1", 9))
    address = probe.getsockname()[0]
with socket.socket() as caller:
    caller.settimeout(5)
    sys.exit(caller.connect_ex((address, int(sys.argv[1]))) == 0)
PYTHON
pass "address: no connection to the relay through this machine's own network address"

chat "$tokens" true -o "$work/answer" -H 'Generation-Id: frozen' 2>/dev/null & streaming=$!
wait_for_running 1
pkill -STOP -P "$vllm" || fail "vLLM has no process of its own to freeze"
hang_up "$streaming"
SECONDS=0
sleep 1
[ "$(state frozen)" = running ] || fail "a generation in a frozen vLLM does not count as running"
while [ "$(state frozen)" = running ]; do
	[ "$SECONDS" -le 60 ] || fail "the generation still runs after a minute"
	refused=$(status chat 16 false) || true
	metrics=$(status with_key /metrics) || true
	gpu >/dev/null || fail "the GPU time is missing while vLLM is being stopped"
	sleep 0.2
done
all_ended
[ "$(state frozen)" = ended ] || fail "the generation did not end"
[ "$refused" = 503 ] || fail "a new chat got $refused while vLLM was being stopped, expected 503"
[ "$metrics" = 503 ] || fail "/metrics gave $metrics while vLLM was being stopped, expected 503"
stopped=$SECONDS
first=$vllm
wait_until_ready
[ "$vllm" != "$first" ] || fail "vLLM was not started again"
expect 200 chat 16 false
pass "frozen vLLM: the generation counted as running for $stopped seconds, until every process of that vLLM had ended. New chats and /metrics got 503, /metrics/gpu still answered, and the new vLLM answered after $SECONDS seconds"

chat "$tokens" true -o "$work/answer" & streaming=$!
wait_for_running 1
SECONDS=0
kill -TERM "$command"
expect_ended 0 "stop in the middle of an answer"
[ "$SECONDS" -le $((finish_seconds + 20)) ] || fail "it took $SECONDS seconds"
code=0
wait "$streaming" || code=$?
echo "the caller's stream ended with curl exit $code"

start
first=$vllm
kill -KILL "$vllm"
SECONDS=0
until next=$(pgrep -P "$command") && [ "$next" != "$first" ]; do
	[ "$SECONDS" -le 60 ] || fail "no new vLLM started within a minute"
	sleep 0.1
done
all_ended
wait_until_ready
expect 200 chat 16 false
pass "vLLM killed from outside: none of its processes was left when the next one started, and the new one answers"

kill -KILL "$command"
wait "$command" 2>/dev/null || true
command=
sleep 1
all_ended
pass "supervisor killed with kill -9: a second later, none of the $(wc -l <"$work/processes" | tr -d ' ') vLLM processes runs"

for secret in "$marker" "$RELAY_KEY" Bearer; do
	! grep -qF "$secret" "$work/log" || fail "the log holds a prompt or a key"
done
pass "log: $(wc -l <"$work/log" | tr -d ' ') lines, without the marker in every prompt, the relay's key or an authorization header"
