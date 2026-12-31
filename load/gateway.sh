#!/usr/bin/env bash
set -euo pipefail

for name in $(compgen -e); do
	case $name in
	HOME | PATH | XDG_RUNTIME_DIR) ;;
	*) unset "$name" 2>/dev/null || true ;;
	esac
done
model_side=real
if [ "${1:-}" = --fake ]; then
	model_side=fake
	shift
fi
if [[ $# -ne 2 || ! $1 =~ ^[1-9][0-9]*$ ]]; then
	echo "usage: load/gateway.sh [--fake] <round, from 1> <folder for the measurements>" >&2
	exit 64
fi
if [ "$model_side" = real ]; then
	caffeinate -i -w $$ &
fi
round=$1
mkdir -p "$2/round-$round"
file=$(cd "$2/round-$round" && pwd)/gateway.json
if [ -e "$file" ]; then
	echo "$file exists" >&2
	exit 1
fi
cd "$(dirname "${BASH_SOURCE[0]}")/.."

teams=4
postgres=docker.io/library/postgres:18.7-alpine@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5
engine=$(command -v docker || command -v podman)
work=$(mktemp -d)
container=local-llm-platform-load-$$
started_processes=()
cleanup() {
	local status=$? process log
	trap '' HUP INT TERM
	if [ "$status" -ne 0 ]; then
		for log in "$work"/*.log; do
			[ ! -f "$log" ] || tail -n 20 "$log" >&2
		done
	fi
	for process in ${started_processes[@]+"${started_processes[@]}"}; do
		kill "$process" 2>/dev/null || true
		wait "$process" 2>/dev/null || true
	done
	"$engine" rm --force --volumes "$container" >/dev/null 2>&1 || true
	rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

fail() {
	echo "FAIL $1" >&2
	exit 1
}

describe=(uname -srm)
if [ "$model_side" = real ]; then
	. load/mac.sh
	check_mac
	describe=(describe_mac)
fi

uv sync --locked --quiet
python=$PWD/.venv/bin/python

free_port() {
	"$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

wait_until() {
	local what=$1 process=$2
	shift 2
	for _ in $(seq 1 1300); do
		! "$@" >/dev/null 2>&1 || return 0
		kill -0 "$process" 2>/dev/null || fail "$what ended while it started"
		sleep 0.1
	done
	fail "$what was not ready after 130 seconds"
}

request() {
	curl -q --noproxy '*' -sf "$@"
}

manage() {
	GATEWAY_DATABASE_URL=$database "$python" -m local_llm_platform.keys "$@"
}

model_port=$(free_port)
version=$("$python" -c 'from local_llm_platform.releases.versions import read_pinned_versions; print(read_pinned_versions().first)')
model_url=http://127.0.0.1:$model_port
version_url=$model_url/versions/$version
if [ "$model_side" = real ]; then
	model=$("$python" -c 'from local_llm_platform.model_side.vllm import SERVED_NAME; print(SERVED_NAME)')
	model_key=$(openssl rand -hex 32)
	RELAY_KEY=$model_key "$python" -m local_llm_platform.model_side --alone --port "$model_port" >"$work/model.log" 2>&1 &
else
	model=made-up-model
	model_key=$("$python" -c 'from tests.fake_model import KEY; print(KEY)')
	"$python" -m uvicorn --factory tests.fake_model:create_app --port "$model_port" >"$work/model.log" 2>&1 &
fi
started_processes+=($!)
echo "$model_key" >"$work/relay-keys"
echo "Authorization: Bearer $model_key" >"$work/model-header"

database_password=$(openssl rand -hex 16)
database_port=$(free_port)
"$engine" run --detach --name "$container" --publish "127.0.0.1:$database_port:5432" \
	--env "POSTGRES_PASSWORD=$database_password" "$postgres" >/dev/null
database="postgresql://postgres:$database_password@127.0.0.1:$database_port/postgres?sslmode=disable"
wait_until "the database" $$ "$engine" exec "$container" pg_isready --host 127.0.0.1
manage prepare 2>"$work/keys.log"
for team in $(seq 1 "$teams"); do
	manage create "load-$team" >>"$work/gateway-keys" 2>"$work/keys.log"
	manage limit "load-$team" --requests-per-minute 100000 --tokens-per-day 999999999 2>"$work/keys.log"
done
limits=$(manage limit-platform 2>&1)

wait_until "the model" "${started_processes[0]}" request "$version_url/health" -H @"$work/model-header"
gateway_port=$(free_port)
gateway_url=http://127.0.0.1:$gateway_port
GATEWAY_MODEL_URL=$model_url GATEWAY_MODEL_KEY=$model_key GATEWAY_MODEL_NAME=$model GATEWAY_DATABASE_URL=$database \
	"$python" -m uvicorn --factory local_llm_platform.gateway.app:create_app --port "$gateway_port" --timeout-keep-alive 75 --no-access-log >"$work/gateway.log" 2>&1 &
started_processes+=($!)
wait_until "the gateway" $! request "$gateway_url/readyz"

chats() {
	local target=$1 clients=$2 chats=$3 url=$version_url
	[ "$target" = relay ] || url=$gateway_url
	k6 run --quiet --no-usage-report --log-output "file=$work/k6.log" \
		--env URL="$url" --env TARGET="$target" --env MODEL="$model" --env KEYS_FILE="$work/$target-keys" \
		--env RUN="$round-$target-$clients-$chats" --env CLIENTS="$clients" --env CHATS="$chats" \
		--env SUMMARY_FILE="$work/summary.json" load/chats.js ||
		fail "k6 ended with an error"
	jq -e --argjson chats "$chats" '.other == 0 and .complete + .platform_full == $chats' "$work/summary.json" >/dev/null ||
		fail "a chat got no whole answer and was not refused by a full platform: $(cat "$work/summary.json")"
	if [ "$target" = gateway ]; then
		query "SELECT json_build_object(
			'first_piece_ms', 1000 * percentile_cont(0.5) WITHIN GROUP (ORDER BY seconds_to_first_byte),
			'first_piece_95_ms', 1000 * percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds_to_first_byte),
			'last_piece_ms', 1000 * percentile_cont(0.5) WITHIN GROUP (ORDER BY seconds_total)
		) FROM (SELECT * FROM usage ORDER BY admitted_at DESC LIMIT $(jq .complete "$work/summary.json")) AS step" >"$work/logged.json"
	else
		echo null >"$work/logged.json"
	fi
	jq -c --slurpfile logged "$work/logged.json" '. + {logged: $logged[0]}' "$work/summary.json" >>"$work/steps"
}

query() {
	"$engine" exec "$container" psql --username postgres --tuples-only --no-align --command "$1"
}

started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
hardware=$(uname -srm)
[ "$model_side" = fake ] || hardware=$(hardware)
before=$("${describe[@]}")
chats relay 1 4
: >"$work/steps"
targets=(relay gateway)
[ $((round % 2)) = 1 ] || targets=(gateway relay)
for clients in 1 4; do
	for target in "${targets[@]}"; do
		chats "$target" "$clients" $((clients == 1 ? 20 : 40))
	done
done
chats gateway 8 60
chats gateway 12 60

[ "$model_side" = fake ] || check_mac
logged=$(query \
	"SELECT json_build_object('complete', count(*) FILTER (WHERE status = 'complete' AND NOT is_estimated), 'rows', count(*), 'answer_tokens', sum(answer_tokens)) FROM usage")
jq -n --slurpfile steps "$work/steps" --argjson logged "$logged" \
	--arg commit "$(git describe --always --abbrev=40 --exclude='*' --dirty)" --arg started "$started" \
	--arg model "$version" --arg versions "$(k6 version | head -n 1)" --arg limits "$limits" --arg before "$before" --arg after "$("${describe[@]}")" --arg hardware "$hardware" \
	--argjson is_fake "$([ "$model_side" = fake ] && echo true || echo false)" '{
		is_fake: $is_fake, model: $model, commit: $commit, started: $started, hardware: $hardware, versions: $versions,
		limits: $limits, before: $before, after: $after, steps: $steps, usage_log: $logged
	}' >"$work/gateway.json"
jq -e '([.steps[] | select(.target == "gateway")] | {complete: (map(.complete) | add), answer_tokens: (map(.answer_tokens) | add)}) as $seen
	| .usage_log.complete == $seen.complete and .usage_log.rows == $seen.complete and .usage_log.answer_tokens == $seen.answer_tokens' \
	"$work/gateway.json" >/dev/null || fail "the usage log and k6 count differently: $(jq -c . "$work/gateway.json")"
(set -o noclobber && cat "$work/gateway.json" >"$file") || fail "this round was not saved in $file. The error above says why"
echo "done after $SECONDS seconds"
