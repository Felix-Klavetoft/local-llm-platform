#!/usr/bin/env bash
set -euo pipefail

if [ $# -ne 0 ]; then
	echo "usage: trials/network/run.sh, without arguments" >&2
	exit 64
fi
cd "$(dirname "${BASH_SOURCE[0]}")"

node_image=kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5
curl_image=curlimages/curl:8.24.0@sha256:7e4453d5b75226300a567e6b7b865d8c0da503d1550bbf5cd57849d69c8d9d4c
cluster=network-trial-$$

docker_host=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
work=$(mktemp -d)
for name in $(compgen -e); do
	[ "$name" = PATH ] || unset "$name" || true
done
export HOME=$work DOCKER_HOST=$docker_host KUBECONFIG=$work/kubeconfig
server=
cleanup() {
	local status=$?
	trap '' HUP INT TERM
	if [ "$status" -ne 0 ] && [ -f "$work/setup.log" ]; then
		tail -n 20 "$work/setup.log"
	fi
	if [ -n "$server" ]; then
		kill "$server" 2>/dev/null || true
	fi
	kind delete cluster --name "$cluster" >/dev/null 2>&1 || echo "could not remove the cluster $cluster"
	rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

fail() {
	echo "FAIL $1"
	exit 1
}

start_pod() {
	kubectl run "$2" --namespace "$1" --image "$curl_image" "${@:3}" --command -- sleep 3600
}

ask() {
	local answer status=0
	answer=$(kubectl exec --namespace "$1" "$2" -- curl -sS --connect-timeout 5 "http://$host:$port" 2>&1) || status=$?
	if [ "$status" = 0 ] && [ "$answer" = "$marker" ]; then
		echo reached
	elif [ "$status" = 28 ]; then
		echo closed
	else
		echo "$answer"
	fi
}

expect() {
	local result
	for _ in $(seq 1 10); do
		result=$(ask "$2" "$3")
		if [ "$result" = "$1" ]; then
			echo "PASS $2/$3: $result"
			return
		fi
		sleep 1
	done
	fail "$2/$3: expected $1, got: $result"
}

deny_outgoing() {
	kubectl apply --namespace "$1" -f - >>"$work/setup.log" <<-'YAML'
		apiVersion: networking.k8s.io/v1
		kind: NetworkPolicy
		metadata:
		  name: deny-outgoing
		spec:
		  podSelector: {}
		  policyTypes: [Egress]
	YAML
}

mkdir "$work/www"
marker=stand-in-$RANDOM$RANDOM
echo "$marker" >"$work/www/index.html"
python3 -I -m http.server 0 --bind 127.0.0.1 --directory "$work/www" >"$work/server.log" 2>&1 &
server=$!
for _ in $(seq 1 50); do
	listening=$(lsof -nP -a -p "$server" -iTCP -sTCP:LISTEN -Fn | sed -n 's/^n//p' || true)
	[ -z "$listening" ] || break
	sleep 0.1
done
port=${listening##*:}

echo "commit $(git rev-parse HEAD), $(git status --porcelain -- . | wc -l | tr -d ' ') changed files in trials/network"
echo "macOS $(sw_vers -productVersion), $(docker version --format '{{.Server.Platform.Name}}'), $(kind version)"

echo "On the Mac:"
[ "$listening" = "127.0.0.1:$port" ] || fail "the stand-in listens on $listening"
[ "$(curl -sS "http://127.0.0.1:$port")" = "$marker" ] || fail "the stand-in does not answer on 127.0.0.1"
echo "PASS the stand-in listens only on 127.0.0.1, and answers there"
addresses=$(ifconfig | awk '/^[a-z]/ { name = $1; sub(":", "", name) } $1 == "inet" && $2 !~ /^127\./ { print name, $2 }')
[ -n "$addresses" ] || fail "the Mac has no network address to try"
while read -r name address; do
	status=0
	curl -sS --connect-timeout 2 "http://$address:$port" >/dev/null 2>&1 || status=$?
	[ "$status" = 7 ] || fail "$name curl ended with $status, expected 7 for no connection"
	echo "PASS the stand-in does not answer on the Mac's own address on $name"
done <<<"$addresses"

(
	trap '' HUP INT TERM
	kind create cluster --name "$cluster" --image "$node_image" --wait 60s >"$work/setup.log" 2>&1
)
host=$(docker exec "$cluster-control-plane" getent ahostsv4 host.docker.internal | awk 'NR == 1 { print $1 }')
{
	for namespace in platform elsewhere; do
		kubectl create namespace "$namespace"
		kubectl wait --namespace "$namespace" --for=create serviceaccount/default --timeout=60s
	done
	start_pod platform gateway --labels app=gateway
	start_pod platform neighbour
	start_pod platform on-host-network --overrides '{"spec": {"hostNetwork": true}}'
	start_pod elsewhere outsider
	kubectl wait --namespace platform --for=condition=Ready pod --all --timeout=90s
	kubectl wait --namespace elsewhere --for=condition=Ready pod --all --timeout=90s
} >>"$work/setup.log" 2>&1

echo "Without a network policy:"
expect reached platform gateway
expect reached platform neighbour
expect reached platform on-host-network
expect reached elsewhere outsider

deny_outgoing platform
kubectl apply --namespace platform -f - >>"$work/setup.log" <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: gateway-to-model
spec:
  podSelector:
    matchLabels:
      app: gateway
  policyTypes: [Egress]
  egress:
    - to:
        - ipBlock:
            cidr: $host/32
      ports:
        - port: $port
YAML
echo "With outgoing traffic denied in platform, except from the gateway to the stand-in:"
expect closed platform neighbour
expect reached platform gateway
expect reached platform on-host-network
expect reached elsewhere outsider

deny_outgoing elsewhere
echo "With outgoing traffic denied in elsewhere too:"
expect closed elsewhere outsider

kubectl label namespace platform pod-security.kubernetes.io/enforce=baseline >>"$work/setup.log" 2>&1
if refusal=$(start_pod platform second-on-host-network --overrides '{"spec": {"hostNetwork": true}}' 2>&1); then
	fail "platform accepted a new pod on the host network"
fi
[[ $refusal == *'violates PodSecurity "baseline:latest": host namespaces (hostNetwork=true)'* ]] || fail "$refusal"
echo "PASS platform refuses a new pod on the host network under the Pod Security level baseline"
expect reached platform on-host-network
expect reached platform gateway
