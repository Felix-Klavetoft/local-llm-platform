# local-llm-platform

Several teams in a company share one open language model that runs on the company's own hardware. Each team calls it through a gateway, with keys and quotas of its own. The gateway logs how much each team uses, and never what anybody asks or gets as an answer. A new version of the model gets the traffic in steps, and is taken back by itself when it breaks a limit.

You can run all of it on one Mac. [What has been tested, and how](#what-has-been-tested-and-how) lists what has run for real, and what has not been tested.

[![One minute of the platform: a chat, a quota, a release that is stopped, one that goes through, Grafana, and a merge that reaches the cluster](docs/images/demo.gif)](docs/images/demo.mp4)

The minute above is also [a video that you can pause](docs/images/demo.mp4). The waits and some of the commands' other output are cut, and each scene says if the real model answered or a made-up one. In the scene with the real model's chat, its saved answers are shown again on the page. The release that is stopped had a limit that was too low on purpose. The whole runs are linked from [the merge](docs/decisions.md#one-merge-has-gone-the-whole-way-to-the-running-cluster) and [the releases](docs/decisions.md#another-quantization-is-released-with-one-command).

1. [How it fits together](#how-it-fits-together)
2. [Try it on a Mac](#try-it-on-a-mac)
3. [What has been tested, and how](#what-has-been-tested-and-how)
4. [Security](#security)
5. [Known limits](#known-limits)
6. [What it is built with](#what-it-is-built-with)
7. [Where to read more](#where-to-read-more)
8. [Checks and licence](#checks-and-licence)

## How it fits together

```mermaid
flowchart TB
    client["Browser or API client"]
    git["GitHub: main, image registry, branch deploy"]
    subgraph mac["One Mac"]
        subgraph cluster["Kubernetes (kind in Docker)"]
            gateway["Gateway, two pods"]
            postgres[("PostgreSQL: keys, quotas, usage, releases")]
            controller["Release controller"]
            prometheus["Prometheus"]
            grafana["Grafana"]
            argocd["Argo CD, optional"]
        end
        subgraph native["Directly on macOS"]
            supervisor["Supervisor"]
            relay["Relay"]
            active["vLLM: active version"]
            candidate["vLLM: candidate, during a release"]
        end
    end
    client -->|"team's key"| gateway
    gateway --> postgres
    gateway -->|"relay's key"| relay
    relay --> active
    relay --> candidate
    supervisor -->|"which versions to run"| gateway
    supervisor -->|"starts and stops"| active
    supervisor -->|"starts and stops"| candidate
    controller -->|"share of the chats"| postgres
    controller -->|"quality test"| relay
    controller -->|"measurements"| prometheus
    prometheus --> gateway
    prometheus -->|"model and GPU"| relay
    grafana --> prometheus
    argocd -->|"reads deploy"| git
```

An arrow goes from the part that asks to the part that answers. The model runs directly on macOS, because a container on a Mac cannot reach the Apple GPU. The relay in front of it and the supervisor that starts it run there too. The rest of the platform runs in Kubernetes. The gateway is written for this project. [A ready-made one fits most companies better](docs/decisions.md#a-ready-made-gateway-fits-most-companies-better-than-our-own).

What happens to a chat:

1. The gateway looks up the team's key in PostgreSQL.
2. It reads which model versions are in use and picks one by its share of the chats.
3. That version counts the tokens in the question. One database transaction then checks every limit and reserves the tokens and a slot. A chat that has to wait for room in the team's limits gets 429. One that needs more tokens than the team has for a whole day gets 400, and has to be made shorter. If the team has no room left even before the tokens are counted, such a chat can get 429 first.
4. The relay on the Mac checks its own key and passes the chat on to vLLM. The answer streams back.
5. The team is charged what vLLM reports. The slot is free when vLLM has ended the generation.

## Try it on a Mac

You need:

- A Mac with Apple silicon, 24 GB of memory and macOS 15 or later, which the pinned package `vllm-metal` needs. The runs in this repository were on an Apple M5 Pro with that much memory. Nothing smaller has been tried.
- Git. `xcode-select --install` installs it on a new Mac, with Apple's Command Line Tools.
- Docker Desktop with its memory limit set to 4 GB, under **Settings**, **Resources**.
- [uv](https://docs.astral.sh/uv/), [kind](https://kind.sigs.k8s.io/), kubectl and [Helm](https://helm.sh/).

Without such a Mac, [run the gateway](docs/reference.md#run-the-gateway) with a fake model instead. It needs only uv and Docker.

Get the repository, and run everything below in its folder:

```
git clone https://github.com/Felix-Klavetoft/local-llm-platform.git
cd local-llm-platform
```

The steps assume that your shell sets no `PG`, `UVICORN_`, `GATEWAY_` or `UV_` variable.

### 1. Install vLLM and download the model

```
UV_PROJECT_ENVIRONMENT=.venv uv sync --project trials/vllm --locked
PYTHONPATH= HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_TELEMETRY=1 trials/vllm/.venv/bin/hf download mlx-community/Qwen3-4B-Instruct-2507-4bit --revision 50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b
```

The model is 2.3 GB, and the Python environment takes about 2 GB.

### 2. Start the supervisor

```
export RELAY_KEY=$(openssl rand -hex 32) SUPERVISOR_KEY=$(openssl rand -hex 32)
PYTHONPATH= uv run python -m local_llm_platform.model_side > supervisor.log 2>&1 &
SUPERVISOR=$!
```

The first command makes two random keys and exports them without printing them, so the programs that you start from this terminal get them too. Step 3 stores them as Secrets in the cluster, until step 10 removes it. The supervisor runs in the background and writes to `supervisor.log`. It asks the cluster which model version to run, and there is no cluster yet, so the log says that it has no orders. Use the same terminal for all the steps that follow, and keep it open. If you close it, the supervisor stops, and you start again from step 2. The cluster and its data are still there then.

### 3. Start the cluster

```
scripts/cluster.sh start
```

The command makes a Kubernetes cluster, builds the gateway's image and installs the platform. The first start also downloads the images for PostgreSQL, Prometheus and Grafana. The supervisor gets its orders and starts vLLM. vLLM writes many lines in `supervisor.log`, and some are warnings. It is ready at the line `model side: version qwen3-4b-2507-4bit-1 is ready on http://127.0.0.1:8100`. Then the command ends with `ready on http://127.0.0.1:8080`.

### 4. Make a key for each of two teams

```
export KUBECONFIG=$HOME/.local/state/local-llm-platform/clusters/local-llm-platform.kubeconfig
keys() { kubectl --namespace local-llm-platform exec deployment/gateway --container gateway -- python -m local_llm_platform.keys "$@"; }
PAYROLL_KEY=$(keys create payroll)
SUPPORT_KEY=$(keys create support)
```

A key is shown only once, and the database has only its hash. Here the two variables keep the keys.

### 5. Chat

```
ask() {
  curl --noproxy 127.0.0.1 --silent --write-out '\n%{http_code}\n' http://127.0.0.1:8080/v1/chat/completions -H @<(echo "Authorization: Bearer $1") -d '{
    "model": "mlx-community/Qwen3-4B-Instruct-2507-4bit",
    "messages": [{"role": "user", "content": "What is a gateway? Answer in one sentence."}]
  }'
}
ask "$PAYROLL_KEY"
```

The answer has the format of OpenAI's API. The line after it is the HTTP status, 200. To chat in a browser, open http://127.0.0.1:8080 and paste a team's key. `echo "$PAYROLL_KEY"` shows it. The page keeps the key and the chat only in the tab's memory.

![The chat page with two questions and the model's answers](docs/images/chat.png)

The answers in the picture are the real model's. They were saved on 2026-12-27 and are shown again on the page.

### 6. See one team stopped by its quota

Let payroll send two requests per minute, and ask three times:

```
keys limit payroll --requests-per-minute 2
ask "$PAYROLL_KEY"; ask "$PAYROLL_KEY"; ask "$PAYROLL_KEY"
ask "$SUPPORT_KEY"
```

The last answer to payroll is an error with the code `requests_per_minute_reached` and the status 429. The two before it can be the same error, because payroll's chats from step 5 count for a minute. Support still gets its answer. Tokens per day and chats at once have [limits of their own](docs/reference.md#limits-and-the-usage-log).

### 7. Read the usage log

```
kubectl --namespace local-llm-platform exec postgres-0 -- psql --username=postgres --command 'SELECT team, version, status, prompt_tokens, answer_tokens, seconds_total FROM usage ORDER BY admitted_at'
```

Each chat that was let in has a row. The table has no column for the text of a question or an answer, and a refused request has no row.

### 8. Watch it in Grafana

```
kubectl --namespace local-llm-platform port-forward service/grafana 3000
```

Open http://127.0.0.1:3000. The dashboard shows alerts, response times, tokens, errors, the queue and the Mac's GPU. Most panels are almost empty after so few chats, so run the command again after step 9 and take another look. Press Ctrl-C in the terminal when you are done.

![The dashboard with twelve panels, among them the alerts, the requests by result, the time to first text, the GPU and the share of the chats for each model version](docs/images/dashboard.png)

The picture is from [a run with the real model](docs/decisions.md#another-quantization-is-released-with-one-command) on 2026-12-27, right after step 9. One release was stopped, which set off the alert, and the next one went to 100%.

### 9. Release a new model version

A release starts with a numbered request in [chart/values.yaml](chart/values.yaml). Run `scripts/cluster.sh start` again to give it to the cluster. If the cluster [follows `deploy`](docs/reference.md#roll-out-what-is-merged), merge the request instead. The controller in the cluster then does this by itself:

1. It measures the active version alone, and the supervisor starts the new version beside it.
2. The new version answers 50 questions that are held back for this test. If it fails, it never gets a user's chat.
3. It gets 10%, then 50%, then 100% of the chats, and gives at least 100 streamed answers in each step.
4. If a limit for errors or response times breaks, or the measurements are missing, all chats go back to the old version and an alert says why.

[Release a model version](docs/reference.md#release-a-model-version) has the request, each step and each reason for a stop. A step that does not get enough streamed chats in time stops the release too, so it needs steady traffic. The chat in step 5 is not streamed.

One command makes such a request and sends the traffic. First download the version to release, another quantization of the same model, 2.3 GB:

```
PYTHONPATH= HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_TELEMETRY=1 trials/vllm/.venv/bin/hf download mlx-community/Qwen3-4B-Instruct-2507-4bit-DWQ-2510 --revision c073725c8ac051eabad9d64f4dcd3019d1072559
```

Then see it stopped by a limit that is too low, and see it go to 100%:

```
PYTHONPATH= uv run python scripts/replay.py --total-seconds 0.1 qwen3-4b-2507-4bit-dwq-1
PYTHONPATH= uv run python scripts/replay.py qwen3-4b-2507-4bit-dwq-1
```

[Replay a release](docs/reference.md#replay-a-release) says what it prints and how to end it. In the runs so far, the first command took about 2 minutes and the second about 6.

![The terminal after both commands. The first release is stopped at 10% of the chats and the second goes to 100%. The users got no errors](docs/images/replay.png)

The picture has the output of [a run with the real model](docs/decisions.md#another-quantization-is-released-with-one-command), without the lines from the image build, from `kubectl` and about the temporary key.

### 10. Remove the cluster and stop the model

```
scripts/cluster.sh remove
kill $SUPERVISOR
unset RELAY_KEY SUPERVISOR_KEY PAYROLL_KEY SUPPORT_KEY
```

This deletes the cluster with its database, keys and usage log, stops the supervisor and vLLM, and clears the keys from the terminal. The downloaded model, the Python environment and `supervisor.log` stay.

## What has been tested, and how

[docs/decisions.md](docs/decisions.md) describes each run with its date, versions and hardware. The last column has the commit of the run, in the private repository where this was built, and links to its output, which names the command. All teams and data in the runs were made up.

### Run for real, on the Mac with the real model

| What | Result | Run |
| --- | --- | --- |
| [vLLM on the Apple GPU](docs/decisions.md#vllm-runs-on-the-macs-gpu) | It streams, reports its token usage, shows its load in `/metrics` and stops when the client hangs up. This run used a smaller model, `Qwen3-0.6B` | [`82e2f8b`](docs/runs/82e2f8bb0f65-real.txt) |
| [The choice of model](docs/decisions.md#the-demo-uses-qwen3-with-4-billion-parameters) | Qwen3-4B got 18 of 20 questions right, the most of five models. It wrote 224 tokens per second for four clients | [`6059c4e`](docs/runs/f63f7ad5a7e4-three-rounds.txt) |
| [The quality test](docs/decisions.md#50-held-back-questions-decide-if-a-model-version-is-approved) | The first version was approved, with 49 of 50 right | [`3a5ccb0`](docs/runs/16199f5cb3b0-real-model.txt) |
| [Every step of this README, from a fresh clone](docs/decisions.md#the-readme-has-been-followed-on-a-mac-from-a-fresh-clone) | Each command worked, in about 19 minutes together. 7 of them were downloads by steps 1 and 9 | [`1f30d99`](docs/runs/3158a9683ce4-walk-run.txt) |
| [The load test](docs/load-test.md) | 185 tokens per second for eight clients with today's setting. 8 requests at once with a cache twice as big gave 300, but use more memory than the limit allows, so no default changed | [`7100326`](load/results/2026-12-27) |
| [Memory of the cluster](docs/decisions.md#the-whole-cluster-uses-about-19-gib-of-its-3-with-the-real-model-behind-it) | About 1.9 GiB with Prometheus and Grafana, before the release controller and Argo CD were built | [`9adb757`](docs/runs/9adb757c770b-check_cluster.txt) |
| [Two versions beside the cluster](docs/decisions.md#two-real-copies-keep-the-rule-for-swap-and-speed-when-docker-has-4-gb) | 100 of 100 streamed chats were whole. Nothing was written to swap during the chats when Docker had 4 GB. The run ended with three misses in a later check, because its script asked for more tokens than the gateway allows. So it does not show that a candidate ends its running answers before it stops | [`9aa6825`](docs/runs/e4f494f4dc45-two_copies_docker_4gb.txt) |
| [One release](docs/decisions.md#one-release-with-the-real-model) | The second version took over in 5 minutes and 53 seconds. Four users got 3815 whole answers and no error | [`828cf19`](docs/runs/5d5ac708e536-real-release.txt) |
| [A release of another quantization, with the replay command](docs/decisions.md#another-quantization-is-released-with-one-command) | It was stopped at 10% when the limit was too low, and released in 5 minutes and 58 seconds with the usual limits. Three users got 3923 whole answers and no error | [`1f30d99`](docs/runs/fb6a6ca7f70e-real-replay.txt) |

### Run for real, on the Mac with a made-up model

[One merge](docs/decisions.md#one-merge-has-gone-the-whole-way-to-the-running-cluster) to `main` went the whole way to the running cluster by itself, in 32 minutes and 23 seconds. In that time, two clients got 3872 whole answers and no error.

### Run with a fake model, in GitHub Actions on Linux

- [Quotas](integration/test_quotas.py) and [keys](integration/test_keys.py): two gateways and a real PostgreSQL, with many requests at once, midnight, a client that hangs up, a gateway that is killed at each stage of a chat, and a database that stops or freezes.
- [The cluster](integration/test_cluster.py): install, upgrades during chats, upgrades that fail, the network rules from each kind of pod, and Argo CD that rolls out good and bad merges from a git server in the cluster.
- [Releases](integration/test_release_controller.py): a good version, and versions that answer wrong, are slow or fail. The controller is killed in each step, and a version is rolled back at 100%.
- [Alerts](integration/test_alerts.py): made-up measurements make each alert go off and clear.

### Checked only as files, never run

[vLLM on an NVIDIA GPU](docs/reference.md#vllm-on-an-nvidia-gpu) has never run. The chart has the setting `nvidia`. In GitHub Actions, a Kubernetes API server checks its objects without making them. The gateway cannot use it.

### Not tested yet

- A release of the real model that starts with a commit. The ones so far were started with an option to Helm.
- Stopping or rolling back a bad version of the real model. The release that was stopped had a good version and a limit that was too low.
- The chat page in Safari or Firefox. It has been tested in Chromium.

## Security

This is what is protected, and how:

| What | How it is protected |
| --- | --- |
| Teams' keys | 256 random bits, shown once and stored as a SHA-256 hash. [Each request looks the key up](docs/decisions.md#each-request-looks-up-its-key-in-postgresql), so a revoked key stops at the next request. Only a command inside the cluster manages keys |
| Questions and answers | The gateway writes neither them nor a key to its log, its metrics or the database. Tests send marked texts through it and search [the log and the metrics](tests/test_gateway.py) and [the whole database](integration/test_quotas.py). [A script](scripts/check_model_side.sh) does the same for the log of the relay and the real vLLM. Rows in the usage log are deleted after 30 days |
| The model | vLLM listens only on the Mac itself. Its prefix cache is off, because it could show one team, by the response time, that another had sent the same text. [The relay](docs/reference.md#run-the-model-on-a-mac) in front asks for its own key on every path and passes on four paths |
| What runs on the Mac | The cluster can only name a version that git pins. The supervisor checks every file of the model against its checksum before it starts it. vLLM starts offline, with usage reporting off |
| The network in the cluster | [Each pod reaches only what it needs](docs/reference.md#who-reaches-what-in-the-cluster). The namespace `default` is closed too |
| The platform's pods | No root, a read-only system disk, no Linux capabilities, limits for CPU and memory, and no login to Kubernetes |
| The database | The gateway and the release controller have [a role each](docs/decisions.md#the-gateway-has-a-role-in-postgresql-that-can-only-use-the-tables), and neither can change or drop a table |
| Merges | Argo CD reads a public repository without a key, and a private one with [a key that can only read it](docs/decisions.md#argo-cd-rolls-out-what-is-merged-and-cannot-change-the-databases-statefulset). It cannot read the platform's Secrets or change the database's StatefulSet itself. It can change Deployments, and the gateway's has a container that gets the password of PostgreSQL's administrator. So the code on `deploy` is trusted |
| What is installed | Images from others are pinned to a digest, and Python packages to a hash or a commit. [The gateway's image is scanned](docs/decisions.md#a-serious-finding-stops-a-release-only-when-there-is-a-fix) before it is published, and `verify` searches the repository for secrets |

What this does not protect against:

- **No HTTPS.** The gateway listens on 127.0.0.1 only. Do not open it to a network as it is.
- **The Mac's user can read everything.** The relay's and the supervisor's keys are in the environment of your shell and of the programs that it starts, and in the cluster's Secrets, until step 10. No network rule covers vLLM on macOS.
- **A new pod has a head start.** kind lets a pod through until its network plugin knows the pod. [When this was tried](docs/decisions.md#only-the-pods-that-need-the-model-and-the-database-reach-them), new pods reached the relay's port for up to 0.48 seconds. The relay's key is what stops them.
- **Name lookups are a way out.** A gateway that somebody has taken over can still send small amounts of data in the names that it asks DNS for.
- **Whoever may use `kubectl port-forward` sees Grafana and Prometheus.** Neither asks for a login.
- **Many connections at once can stop a gateway.** Each team can only have so many chats on their way in, but nothing limits the number of connections. [When this was tried](docs/decisions.md#one-row-is-both-the-reservation-and-the-usage-log), 1,500 connections that sent 128 KiB each at the same moment, without a key, took a gateway past its 256 MiB.
- **A package in the model's environment has known faults and no fixed version.** Step 1 installs orjson 3.13.0, which vLLM asks for, and [one of its faults is critical](https://github.com/advisories/GHSA-x24x-6cph-g679). The code of vLLM 0.35.0 does not use it for the paths that the relay passes on, and a run on 2026-12-31 with a request to each of them showed no call to it. Do not open vLLM's own port to anybody else.
- **Nobody filters the content** of questions and answers.

## Known limits

- **One machine.** There is one Mac, one GPU and one PostgreSQL pod. While one of them is down, no new chat gets an answer. The database has no backup.
- **Four chats run at once**, and four more wait in the queue. The messages of a chat and its answer have room for 4096 tokens together.
- **Memory is tight, most of all during a release.** One version uses [up to about 5.4 GiB, its highest value with vLLM's cache added](docs/load-test.md#macos-does-not-count-the-cache). The limit is 5, and a release runs two. [None of the changes that were measured](docs/load-test.md#one-change-at-a-time) fits in that limit either. In [the real release](docs/decisions.md#one-release-with-the-real-model), macOS wrote 112 MiB to swap, counted from the first chat.
- **A gateway can run out of memory.** There are two, and each may use 256 MiB. [When this was tried](docs/decisions.md#one-row-is-both-the-reservation-and-the-usage-log) on 2026-12-31, 1,500 connections that sent 128 KiB each at the same moment ended one, also without a key. So did 150 teams together, with at most 3 chats each. Nothing limits the number of connections, or what all teams send together.
- **A release that goes through is no guarantee.** 100 chats without a failure only rule out a failure rate above about 3%.
- **The quality test finds a version that is broken or clearly worse.** It does not find a small loss, because the questions are easy.
- **Nobody gets a message from an alert.** Alerts are shown in Grafana and Prometheus. Prometheus keeps at most 24 hours or 400 MB, and starts empty in a new pod.
- **The usage report depends on vLLM.** When a chat ends without one, such as after a hang-up, or the report is higher than what was reserved, the team is charged for the question and the longest answer that it allowed.
- **The GPU number covers the whole Mac**, also other programs.
- **One check depends on vLLM's inside.** To know that a generation has ended, the platform reads a list that is no public interface of vLLM. Run `scripts/check_model_side.sh` after a change of vLLM's version.

Before a company uses it for its own teams, it needs sign-in with company accounts, roles, HTTPS, several machines, backups and somebody who gets the alerts. Ask also whether you need a gateway of your own. [The comparison with LiteLLM](docs/decisions.md#a-ready-made-gateway-fits-most-companies-better-than-our-own) says when to choose which.

## What it is built with

| Part | What you can run or read |
| --- | --- |
| Model releases | [The release of a model version](docs/reference.md#release-a-model-version), [its cases with good and bad versions](integration/test_release_controller.py) and [a real release of another quantization](docs/decisions.md#another-quantization-is-released-with-one-command) |
| vLLM | Steps 1 and 2 above, [the pinned versions with their settings](src/local_llm_platform/releases/versions.json) and [a script that tests it alone](trials/vllm/run.sh) |
| Speed and memory | [One change at a time, with speed, memory and quality before and after](docs/load-test.md#one-change-at-a-time), and [the measured choice of model](docs/decisions.md#the-demo-uses-qwen3-with-4-billion-parameters) |
| Gateway | Steps 4 to 7 above and [the gateway](src/local_llm_platform/gateway) |
| Load testing | [The results](docs/load-test.md) and [the commands to repeat them](docs/reference.md#load-test) |
| Monitoring | Step 8 above, [the metrics](docs/reference.md#metrics) and [the alerts](chart/monitoring/alerts.yaml) with [their cases](integration/alert_cases.yaml) |
| Docker | [The image](Dockerfile), and [the workflow that builds, scans and publishes it](.github/workflows/image.yml) |
| Kubernetes | Step 3 above, [the network rules](chart/templates/network.yaml) and [the cases in a cluster](integration/test_cluster.py) |
| Helm | [The chart](chart) and [the schema of its values](chart/values.schema.json) |
| CI/CD | [The workflows](.github/workflows), [what a merge publishes](docs/reference.md#what-a-merge-publishes), [Argo CD](docs/reference.md#roll-out-what-is-merged) and [a merge that reached the cluster](docs/decisions.md#one-merge-has-gone-the-whole-way-to-the-running-cluster) |
| Grafana | Step 8 above and [the dashboard as code](chart/monitoring/dashboards/platform.json) |

## Where to read more

- [docs/reference.md](docs/reference.md) says how to use, set and measure each part.
- [docs/decisions.md](docs/decisions.md) says why it is built this way, with the measurements and how to repeat them.

## Checks and licence

GitHub Actions runs [`verify`](.github/workflows/verify.yml), [`integration`](.github/workflows/integration.yml) and [`image`](.github/workflows/image.yml) on GitHub's own Linux machines. `verify` looks for secrets in every commit and runs these. A test that tries to reach another machine fails:

```
uvx ruff@0.17.8 check
uv run --locked --with 'pyright[nodejs]==1.1.414' pyright
uv run --locked --with import-linter==2.18 lint-imports
uv run --locked python -m pytest -p tests.no_network
```

The platform was built in a private repository. This one is a clean copy with a shorter history, one commit for each finished part. The commits that the runs name are in the private one.

The licence is [MIT](LICENSE).
