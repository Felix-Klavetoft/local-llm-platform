#!/usr/bin/env bash
set -euo pipefail

usage() {
	echo "usage: scripts/deploy.sh is-due <commit>" >&2
	echo "       scripts/deploy.sh write <commit> <name>:<commit>@sha256:<digest>" >&2
	echo "       scripts/deploy.sh replaced <commit>..." >&2
	exit 64
}

refuse() {
	echo "$1" >&2
	exit 1
}

read_deploy() {
	git fetch --quiet --prune origin '+refs/heads/*:refs/remotes/origin/*'
	current=
	tip=$(git rev-parse --verify --quiet refs/remotes/origin/deploy || true)
	[ -z "$tip" ] || current=$(git show "$tip:image.yaml" | sed -n 's/^  image: .*:\([0-9a-f]*\)@sha256:[0-9a-f]*$/\1/p')
}

is_in_deploy() {
	git merge-base --is-ancestor "$1" "$current"
}

compare() {
	read_deploy
	due=true
	[ -n "$tip" ] || return 0
	if is_in_deploy "$commit"; then
		echo "deploy is at $current, which is $commit or newer" >&2
		due=false
	elif ! git merge-base --is-ancestor "$current" "$commit"; then
		refuse "deploy is at '$current', and $commit does not come after it. Nothing was written."
	fi
}

write() {
	[[ $image =~ ^[a-z0-9./-]+:$commit@sha256:[0-9a-f]{64}$ ]] || usage
	local settings tree next error
	for _ in 1 2 3 4 5; do
		compare
		$due || return 0
		settings=$(printf 'gateway:\n  image: %s\n' "$image" | git hash-object -w --stdin)
		tree=$(printf '040000 tree %s\tchart\n100644 blob %s\timage.yaml\n' "$(git rev-parse "$commit:chart")" "$settings" | git mktree)
		GIT_AUTHOR_NAME=$(git show --no-patch --format=%an "$commit")
		GIT_AUTHOR_EMAIL=$(git show --no-patch --format=%ae "$commit")
		export GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME=$GIT_AUTHOR_NAME GIT_COMMITTER_EMAIL=$GIT_AUTHOR_EMAIL
		next=$(git commit-tree "$tree" ${tip:+-p "$tip"} -m "deploy $commit")
		if error=$(git push --quiet origin "$next:refs/heads/deploy" 2>&1); then
			echo "deploy is now at $commit" >&2
			return 0
		fi
	done
	refuse "The push to deploy failed five times, so deploy is unchanged. The last answer to the push was: $error"
}

replaced() {
	local saved
	read_deploy
	for saved in "$@"; do
		if [ "$saved" != "$current" ] && is_in_deploy "$saved"; then
			echo "$saved"
		fi
	done
}

command=${1:-}
commit=${2:-}
image=${3:-}
case $command:$# in
is-due:2)
	compare
	echo "$due"
	;;
write:3) write ;;
replaced:1) usage ;;
replaced:*) replaced "${@:2}" ;;
*) usage ;;
esac
