#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 077

cluster=${CLUSTER_NAME:-local-llm-platform}
engine=${KIND_EXPERIMENTAL_PROVIDER:-docker}
image=localhost/$cluster-gateway
namespace=local-llm-platform
node_image=kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5
state=$HOME/.local/state/local-llm-platform/clusters
export KUBECONFIG=$state/$cluster.kubeconfig
mark=/made-by-local-llm-platform
repository=Felix-Klavetoft/local-llm-platform
deploy_key=$state/$cluster.deploy-key
following=$state/$cluster.following
unset "${!HELM_@}"

usage() {
	echo "usage: scripts/cluster.sh start [option of helm upgrade...], with RELAY_KEY and SUPERVISOR_KEY in the environment" >&2
	echo "       scripts/cluster.sh follow" >&2
	echo "       scripts/cluster.sh unfollow" >&2
	echo "       scripts/cluster.sh remove" >&2
	exit 64
}

refuse() {
	echo "$1" >&2
	exit 1
}

kind() {
	command kind "$@" 9<&-
}

engine() {
	"$engine" "$@" 9<&-
}

lock() {
	perl -e 'use Fcntl ":flock"; open my $folder, "<&=", 9 or die $!; exit !flock $folder, eval shift' "$1"
}

in_namespace() {
	kubectl --namespace "$namespace" "$@"
}

wait_for_others() {
	mkdir -p "$state"
	exec 9<"$state"
	if ! lock 'LOCK_EX | LOCK_NB'; then
		echo "Another start, follow, unfollow or remove is running. This one goes on when it has ended." >&2
		lock LOCK_EX
	fi
}

has_mark() {
	local mounts
	mounts=$(engine container inspect --format '{{range .Mounts}}{{.Destination}} {{end}}' "$cluster-control-plane") || return 2
	[[ " $mounts" == *" $mark "* ]]
}

find_cluster() {
	local clusters
	clusters=$(kind get clusters)
	exists=false
	if grep -qxF "$cluster" <<<"$clusters"; then
		exists=true
		local answer=0
		has_mark || answer=$?
		case $answer in
		1) refuse "This script did not make the cluster $cluster and leaves it alone. Set another CLUSTER_NAME." ;;
		2) refuse "$engine did not answer whether this script made the cluster $cluster, so nothing was changed. Its error is above." ;;
		esac
	fi
}

must_answer() {
	local interrupted="If its first start was interrupted, run: scripts/cluster.sh remove. That deletes the database too."
	if [ ! -s "$KUBECONFIG" ]; then
		refuse "The login file of the cluster $cluster is missing. If the cluster has worked before, this makes the file again and keeps the database: kind export kubeconfig --name $cluster --kubeconfig '$KUBECONFIG'. $interrupted"
	fi
	kubectl get --raw /readyz >/dev/null || refuse "The cluster $cluster does not answer. $interrupted"
}

create() {
	rm -f "$KUBECONFIG"
	trap '! has_mark 2>/dev/null || kind delete cluster --name "$cluster"' EXIT
	trap 'exit 1' HUP INT TERM
	local port=$1
	local other=$((port < 50000 ? port + 10000 : port - 10000))
	kind create cluster --name "$cluster" --image "$node_image" --wait 90s --config - <<-YAML ||
		kind: Cluster
		apiVersion: kind.x-k8s.io/v1alpha4
		nodes:
		  - role: control-plane
		    extraPortMappings:
		      - {containerPort: 30080, hostPort: $port, listenAddress: 127.0.0.1}
		      - {containerPort: 30081, hostPort: $((port + 1)), listenAddress: 127.0.0.1}
		    extraMounts:
		      - {hostPath: /dev/null, containerPath: $mark, readOnly: true}
	YAML
		refuse "The cluster $cluster was not made. The error above says why. If a port is taken, stop the program that has port $port or $((port + 1)), and run start again. Or run these three lines in this order, in the terminal that has the two keys. They stop the supervisor, start it again with the new port for its orders, and then start the cluster on ports $other and $((other + 1)):
  kill \$SUPERVISOR; wait \$SUPERVISOR
  PYTHONPATH= uv run python -m local_llm_platform.model_side --orders http://127.0.0.1:$((other + 1)) > supervisor.log 2>&1 & SUPERVISOR=\$!
  CLUSTER_PORT=$other ${CLUSTER_NAME:+CLUSTER_NAME=$cluster }scripts/cluster.sh start"
	trap - EXIT HUP INT TERM
}

address_of() {
	awk -v port="$1/tcp" '$1 == port { print $3 }'
}

node_has_image() {
	engine exec "$cluster-control-plane" crictl inspecti "$1" >/dev/null 2>&1
}

load_images() {
	local pinned
	for pinned in $(awk '$1 == "image:" && $2 ~ /@sha256:/ { print $2 }' chart/values.yaml); do
		node_has_image "$pinned" || engine exec "$cluster-control-plane" crictl pull "$pinned"
	done
	BUILDX_NO_DEFAULT_ATTESTATIONS=1 engine build --tag "$image:latest" .
	local id
	id=$(engine image inspect --format '{{.Id}}' "$image:latest")
	id=${id#sha256:}
	built=$image:${id:0:12}
	engine tag "$image:latest" "$built"
	node_has_image "$built" || engine save "$built" | kind load image-archive /dev/stdin --name "$cluster"
}

save_key() {
	in_namespace create secret generic "$1" --from-file="$2"=/dev/stdin --dry-run=client -o yaml |
		in_namespace apply --server-side -f -
}

version_of() {
	in_namespace get secret "$1" -o jsonpath='{.metadata.resourceVersion}'
}

make_secrets() {
	local role
	for role in postgres gateway controller; do
		if ! in_namespace get secret "$role-password" >/dev/null 2>&1; then
			openssl rand -hex 32 | tr -d '\n' |
				in_namespace create secret generic "$role-password" --from-file=POSTGRES_PASSWORD=/dev/stdin
		fi
	done
	printf %s "$RELAY_KEY" | save_key model-key GATEWAY_MODEL_KEY
	printf %s "$SUPERVISOR_KEY" | save_key supervisor-key GATEWAY_SUPERVISOR_KEY
}

start() {
	: "${RELAY_KEY:?set it to the key of the relay in front of the model}"
	: "${SUPERVISOR_KEY:?set it to the key that the supervisor fetches its orders with}"
	[[ $RELAY_KEY$SUPERVISOR_KEY != *[!!-~]* ]] || refuse "RELAY_KEY or SUPERVISOR_KEY has a space or a character outside ASCII, and the gateway accepts neither."
	[ "$RELAY_KEY" != "$SUPERVISOR_KEY" ] || refuse "SUPERVISOR_KEY has to be another key than RELAY_KEY."
	[ ${#RELAY_KEY} -ge 32 ] || refuse "RELAY_KEY has to have at least 32 characters. The relay accepts no shorter key."
	[ ${#SUPERVISOR_KEY} -ge 32 ] || refuse "SUPERVISOR_KEY has to have at least 32 characters. The supervisor accepts no shorter key."
	local port=${CLUSTER_PORT:-8080}
	[[ $port =~ ^[1-9][0-9]{0,4}$ ]] && [ "$port" -le 65534 ] || refuse "CLUSTER_PORT has to be a whole number from 1 to 65534, written with only digits and without a zero first. The supervisor's orders get the port after it."
	wait_for_others
	[ ! -e "$following" ] || refuse "Argo CD rolls out what is merged in the cluster $cluster. To start this checkout instead, run first: scripts/cluster.sh unfollow"
	find_cluster
	$exists || create "$port"
	must_answer
	local ports address
	ports=$(engine port "$cluster-control-plane") || refuse "$engine did not say which ports the cluster $cluster has. Its error is above."
	address=$(address_of 30080 <<<"$ports")
	[ -n "$address" ] || refuse "$engine shows no port for the gateway of the cluster $cluster. The cluster may have stopped."
	if [ "${CLUSTER_PORT:-${address##*:}}" != "${address##*:}" ]; then
		refuse "The cluster $cluster listens on $address, and its port cannot change. Leave out CLUSTER_PORT, or run remove first."
	fi
	local orders_address
	orders_address=$(address_of 30081 <<<"$ports")
	[ -n "$orders_address" ] || refuse "The cluster $cluster is from before the supervisor fetched its orders and has no port for them. Run scripts/cluster.sh remove, which deletes the database too, and then start."
	local model_address
	model_address=$(engine exec "$cluster-control-plane" getent ahostsv4 host.docker.internal | awk 'NR == 1 { print $1 }') || true
	[ -n "$model_address" ] || refuse "The cluster does not know host.docker.internal, the address of this computer."
	load_images
	kubectl apply --server-side -f - <<-YAML
		apiVersion: v1
		kind: Namespace
		metadata:
		  name: $namespace
		  labels:
		    pod-security.kubernetes.io/enforce: restricted
		---
		apiVersion: v1
		kind: Namespace
		metadata:
		  name: default
		  labels:
		    pod-security.kubernetes.io/enforce: restricted
		---
		apiVersion: networking.k8s.io/v1
		kind: NetworkPolicy
		metadata:
		  name: deny-all
		  namespace: default
		spec:
		  podSelector: {}
		  policyTypes: [Ingress, Egress]
	YAML
	make_secrets
	in_namespace delete secret --selector \
		'owner=helm,name=platform,status in (pending-install,pending-upgrade,pending-rollback)'
	if ! helm upgrade --install platform chart --namespace "$namespace" --wait --timeout 5m --take-ownership \
		--set gateway.image="$built" \
		--set gateway.modelAddress="$model_address" \
		--set-string gateway.modelKeyVersion="$(version_of model-key)" \
		--set-string gateway.supervisorKeyVersion="$(version_of supervisor-key)" \
		"$@"; then
		in_namespace get pods >&2 || true
		if [ -n "$(in_namespace get deployment gateway --ignore-not-found -o jsonpath='{.status.unavailableReplicas}')" ]; then
			echo "A gateway is not ready. It waits until the database is prepared and the active model version answers. The supervisor on the Mac starts that version when it has fetched its orders from http://$orders_address." >&2
		fi
		refuse "The platform did not start. The error from Helm above says why."
	fi
	echo "ready on http://$address"
}

remove_deploy_key() {
	[ -s "$deploy_key" ] || return 0
	local title ids id
	title=$(<"$deploy_key")
	ids=$(gh api --paginate "repos/$repository/keys" --jq ".[] | select(.title == \"$title\") | .id") || return 1
	for id in $ids; do
		gh api --method DELETE "repos/$repository/keys/$id" || return 1
	done
	rm "$deploy_key"
}

end_with_deploy_key() {
	remove_deploy_key && return
	echo "Everything on this computer is done, but gh could not remove the deploy key $(<"$deploy_key") from GitHub, where it may still be. Run this again when gh is signed in, or remove the key at https://github.com/$repository/settings/keys" >&2
	exit 69
}

is_public() {
	local answer
	answer=$(curl --disable --silent --output /dev/null --write-out '%{http_code}' \
		"https://github.com/$repository.git/info/refs?service=git-upload-pack") || true
	case $answer in
	200) return 0 ;;
	401) return 1 ;;
	*) refuse "GitHub did not say whether $repository is public. It answered $answer. Nothing was changed." ;;
	esac
}

make_deploy_key() {
	remove_deploy_key || refuse "gh could not remove the earlier deploy key $(<"$deploy_key"), so no new one was made."
	echo "$1" >"$deploy_key"
	work=$(mktemp -d)
	trap 'rm -rf "$work"' EXIT
	trap 'exit 1' HUP INT TERM
	ssh-keygen -q -t ed25519 -N '' -C '' -f "$work/key"
	local read_only
	read_only=$(gh api "repos/$repository/keys" -f title="$(<"$deploy_key")" -f key="$(<"$work/key.pub")" -F read_only=true --jq .read_only)
	[ "$read_only" = true ] || refuse "GitHub made a deploy key that can write. Run: scripts/cluster.sh unfollow"
	kubectl --namespace argocd create secret generic repository --dry-run=client -o yaml \
		--from-literal=type=git --from-literal=url="git@github.com:$repository.git" --from-file=sshPrivateKey="$work/key" |
		kubectl label --local -f - -o yaml argocd.argoproj.io/secret-type=repository |
		kubectl apply --server-side --force-conflicts -f -
	rm -rf "$work"
	trap - EXIT HUP INT TERM
}

hand_over() {
	in_namespace get deployment,statefulset,service,configmap,networkpolicy --show-managed-fields --output json |
		jq --compact-output --arg from "$1" --arg to "$2" '.items[]
			| select(any(.metadata.managedFields[]; .manager == $from))
			| (.metadata.managedFields | map(select(.subresource == null and (.manager == $from or .manager == $to)))) as $both
			| .kind, .metadata.name, {metadata: {managedFields: (.metadata.managedFields - $both
				+ [$both[0] + {manager: $to, operation: "Apply", fieldsV1: (reduce $both[].fieldsV1 as $fields ({}; . * $fields))}])}}' |
		while read -r kind && read -r name && read -r owners; do
			in_namespace patch "$(jq -r . <<<"$kind")" "$(jq -r . <<<"$name")" --type=merge --patch "$owners" </dev/null
		done
}

read_argocd() {
	local try=1
	until argocd=$(kubectl kustomize argocd); do
		[ "$try" -lt 5 ] || refuse "Argo CD's manifest could not be downloaded in five tries. The last error is above. Nothing was changed."
		echo "Argo CD's manifest could not be downloaded. Trying again in 10 seconds." >&2
		sleep 10
		try=$((try + 1))
	done
}

follow() {
	wait_for_others
	find_cluster
	$exists || refuse "There is no cluster $cluster. Run first: scripts/cluster.sh start"
	must_answer
	local settings address argocd follower url port
	settings=$(helm get values platform --namespace "$namespace" --output json | jq --compact-output 'del(.gateway.image)') ||
		refuse "The platform does not run in the cluster $cluster. Run first: scripts/cluster.sh start"
	address=$(kubectl --namespace default get endpointslice kubernetes -o jsonpath='{.endpoints[0].addresses[0]}')
	if is_public; then
		public=true url=https://github.com/$repository.git port=443
	else
		public=false url=git@github.com:$repository.git port=22
		gh api "repos/$repository/keys" --silent || refuse "gh cannot read the deploy keys of $repository. Sign in with an account that can manage them. Nothing was changed."
	fi
	read_argocd
	sed "s/KUBERNETES_ADDRESS/$address/; s/GITHUB_PORT/$port/" <<<"$argocd" | kubectl apply --server-side --force-conflicts -f -
	kubectl wait --for=condition=Established crd/applications.argoproj.io crd/appprojects.argoproj.io
	follower=argocd-$cluster-$(openssl rand -hex 4)
	$public || make_deploy_key "$follower"
	echo "$follower" >"$following"
	in_namespace annotate --overwrite statefulset postgres \
		"argocd.argoproj.io/tracking-id=platform:apps/StatefulSet:$namespace/postgres"
	hand_over helm argocd-controller
	kubectl apply --server-side --force-conflicts -f - <<-YAML
		apiVersion: argoproj.io/v1alpha1
		kind: AppProject
		metadata:
		  name: platform
		  namespace: argocd
		spec:
		  sourceRepos: ["$url"]
		  destinations:
		    - {server: https://kubernetes.default.svc, namespace: $namespace}
		  namespaceResourceWhitelist:
		    - {group: "", kind: ConfigMap}
		    - {group: "", kind: Service}
		    - {group: apps, kind: Deployment}
		    - {group: apps, kind: StatefulSet}
		    - {group: networking.k8s.io, kind: NetworkPolicy}
		---
		apiVersion: argoproj.io/v1alpha1
		kind: Application
		metadata:
		  name: platform
		  namespace: argocd
		  annotations:
		    argocd.argoproj.io/compare-options: ServerSideDiff=false
		spec:
		  project: platform
		  source:
		    repoURL: $url
		    targetRevision: deploy
		    path: chart
		    helm:
		      valueFiles: [../image.yaml]
		      valuesObject: $settings
		  destination: {server: https://kubernetes.default.svc, namespace: $namespace}
		  syncPolicy:
		    automated: {prune: true, selfHeal: true}
		    syncOptions: [ApplyOutOfSyncOnly=true, PruneLast=true, ServerSideApply=true]
		    retry: {limit: 5, refresh: true}
	YAML
	local part
	for part in deployment/argocd-redis deployment/argocd-repo-server statefulset/argocd-application-controller; do
		kubectl --namespace argocd rollout status "$part" --timeout=5m
	done
	watch_rollouts
}

load_published() {
	local commit name run
	if $public; then
		engine exec "$cluster-control-plane" crictl pull "$1" >/dev/null
		return
	fi
	[[ $1 =~ ^(ghcr.io/[a-z0-9./-]+):([0-9a-f]{40})@sha256:[0-9a-f]{64}$ ]] || return 1
	name=${BASH_REMATCH[1]} commit=${BASH_REMATCH[2]}
	run=$(gh api "repos/$repository/actions/artifacts?name=gateway-$commit" --jq '.artifacts[0].workflow_run.id // empty') && [ -n "$run" ] || return 1
	rm -rf "$state/$cluster.image"
	gh run download "$run" --repo "$repository" --name "gateway-$commit" --dir "$state/$cluster.image" &&
		tar -C "$state/$cluster.image" -cf - . |
		engine exec -i "$cluster-control-plane" ctr --namespace k8s.io images import --base-name "$name" --digests - >/dev/null
	rm -rf "$state/$cluster.image"
	node_has_image "$1"
}

watch_rollouts() {
	local image status shown= title
	title=$(<"$following")
	exec 9<&-
	echo "Argo CD follows the branch deploy. Leave this running, because it fetches the images that the cluster needs."
	echo "Ctrl-C stops only that. To end it all and keep the platform, run: scripts/cluster.sh unfollow"
	while [ "$(cat "$following" 2>/dev/null)" = "$title" ]; do
		image=$(in_namespace get deployment gateway -o jsonpath='{.spec.template.spec.containers[0].image}') || image=
		status=$(kubectl --namespace argocd get application platform \
			-o jsonpath='{.status.sync.status}, {.status.health.status}. {.status.conditions[*].message} {.status.operationState.message}') || status="The cluster does not answer."
		[[ $status != ,* ]] || status="Argo CD has not read the branch yet."
		if [ -n "$image" ] && ! node_has_image "$image" && ! load_published "$image"; then
			status="$status The image is not on the node, and could not be fetched. Trying again."
		fi
		[ "$image $status" = "$shown" ] || echo "$(date +%T) $image: $status"
		shown="$image $status"
		sleep 10
	done
}

unfollow() {
	wait_for_others
	find_cluster
	if $exists; then
		must_answer
		kubectl delete --ignore-not-found namespace argocd
		kubectl delete --ignore-not-found crd applications.argoproj.io appprojects.argoproj.io
		in_namespace delete --ignore-not-found role/argocd rolebinding/argocd
		hand_over argocd-controller helm
	fi
	rm -f "$following"
	end_with_deploy_key
}

image_names() {
	engine image ls --filter "reference=$image" --format '{{.Repository}}:{{.Tag}}'
}

remove() {
	wait_for_others
	find_cluster
	if $exists; then
		kind delete cluster --name "$cluster"
	fi
	local names name kept=false
	names=$(image_names)
	for name in $names; do
		engine image rm "$name" || {
			kept=true
			engine untag "$name" >/dev/null 2>&1 || true
		}
	done
	rm -rf "$KUBECONFIG" "$following" "$state/$cluster.image"
	if $kept; then
		names=$(image_names)
		[ -z "$names" ] || refuse "$engine could not remove ${names//$'\n'/ }. Its error is above. When that is solved, run this again."
		echo "The names of the images are gone, but $engine kept layers of them. Its error is above. A start that was killed while it built the image can leave a container that uses them." >&2
	fi
	end_with_deploy_key
}

[[ $cluster =~ ^[a-z0-9][a-z0-9.-]*$ ]] || refuse "CLUSTER_NAME can have a-z, 0-9, dots and hyphens."
cd "$(dirname "${BASH_SOURCE[0]}")/.."
command=${1:-}
[ $# -eq 0 ] || shift
case $command in
start) start "$@" ;;
follow | unfollow | remove)
	[ $# -eq 0 ] || usage
	"$command"
	;;
*) usage ;;
esac
