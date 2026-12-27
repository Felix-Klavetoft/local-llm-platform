#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ] || [ $# -gt 2 ] || [ "${2:-only-4-gb}" != only-4-gb ] || ! mkdir "$1"; then
	echo "usage: trials/two-models/measure.sh <new folder for the measurements> [only-4-gb]" >&2
	exit 64
fi
results=$(cd "$1" && pwd)
part=${2:-all}
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

settings="$HOME/Library/Group Containers/group.com.docker/settings-store.json"
winner=(mlx-community/Qwen3-4B-Instruct-2507-4bit 50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b)
fallback=(mlx-community/granite-4.1-3b-4bit b1b476b5a17c46b7d6cd663b4a8ed44b66720aef)

stored() {
	docker ps --all --format 'container {{.ID}} {{.Names}} {{.State}}' | sort
	docker volume ls --format 'volume {{.Name}}' | sort
}

changed=0
fresh_gb=0
write_docker_limit() {
	local new
	new=$(jq --argjson mib "$(($1 * 1024))" '.MemoryMiB = $mib' "$settings")
	changed=1
	printf '%s\n' "$new" >"$settings"
}

set_docker_limit() {
	docker desktop stop --timeout 60 >/dev/null
	write_docker_limit "$1"
	docker desktop start --timeout 120 >/dev/null
	fresh_gb=$1
}

leave_docker_at_6_gb() {
	local status=$?
	trap '' HUP INT TERM
	stored || true
	if [ "$changed" = 1 ] && [ "$(jq .MemoryMiB "$settings")" != 6144 ]; then
		docker desktop stop --timeout 60 >/dev/null || true
		write_docker_limit 6
	elif [ -z "$(docker ps --quiet)" ]; then
		docker desktop stop --timeout 60 >/dev/null || true
	fi
	echo "Docker's memory limit after: $(jq '.MemoryMiB // "not set"' "$settings"), $(docker info >/dev/null 2>&1 && echo "and Docker still runs" || echo "and Docker is stopped")"
	exit "$status"
}
trap leave_docker_at_6_gb EXIT
trap 'exit 1' HUP INT TERM

use_docker_with() {
	local before after
	if [ "$fresh_gb" = "$1" ]; then
		return
	fi
	if [ -n "$(docker ps --quiet)" ]; then
		echo "FAIL a container is running, so Docker was not restarted"
		exit 1
	fi
	before=$(stored)
	set_docker_limit "$1"
	after=$(stored)
	if [ "$before" != "$after" ]; then
		printf 'FAIL Docker holds something else after the restart. Before:\n%s\nAfter:\n%s\n' "$before" "$after"
		exit 1
	fi
	echo "Docker was restarted with $1 GB, and holds the same $(wc -l <<<"$after" | tr -d ' ') containers and volumes as before"
}

if ! docker info >/dev/null 2>&1; then
	docker desktop start --timeout 120 >/dev/null
	fresh_gb=$(jq '(.MemoryMiB // 0) / 1024' "$settings")
fi
echo "Docker's memory limit before: $(jq '.MemoryMiB // "not set"' "$settings"), and it holds:"
stored

measure() {
	local status=0
	use_docker_with "$1"
	trials/two-models/run.sh "$1" "$results/docker-$1-gb" "${@:2}" || status=$?
	[ "$status" = 0 ] || [ "$status" = 2 ] || exit "$status"
}

if [ "$part" = all ]; then
	measure 6 "${winner[@]}" "${fallback[@]}"
fi
if [ "$part" = only-4-gb ] || [ -d "$results/docker-6-gb/${fallback[0]##*/}" ]; then
	measure 4 "${winner[@]}"
fi
