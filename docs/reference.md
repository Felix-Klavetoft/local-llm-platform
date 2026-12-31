# Reference

This is the reference for local-llm-platform. It says how to use, set and measure each part. Start with the [README](../README.md), which goes through the platform from start to end. [decisions.md](decisions.md) says why it is built this way.

| Part | Sections |
| --- | --- |
| The gateway | [Run the gateway](#run-the-gateway), [chat in a browser](#chat-in-a-browser), [keys](#keys), [limits and the usage log](#limits-and-the-usage-log), [metrics](#metrics), [settings](#settings), [model versions](#model-versions), [what a chat request can have](#what-a-chat-request-can-have) |
| The cluster | [Run the platform in a cluster on a Mac](#run-the-platform-in-a-cluster-on-a-mac), [roll out what is merged](#roll-out-what-is-merged), [see the measurements](#see-the-measurements), [who reaches what](#who-reaches-what-in-the-cluster), [vLLM on an NVIDIA GPU](#vllm-on-an-nvidia-gpu) |
| The model | [Run the model on a Mac](#run-the-model-on-a-mac), [two versions at once](#two-versions-at-once), [the GPU usage](#read-the-gpu-usage), [whether a generation has ended](#ask-whether-a-generation-has-ended), [load test](#load-test), [test a version](#test-a-model-version), [release a version](#release-a-model-version) |
| Tests and publishing | [Run the integration tests](#run-the-integration-tests), [what a merge publishes](#what-a-merge-publishes) |

## Run the gateway

The gateway passes chats in the OpenAI format on to one model server, from clients that send a team's key. It has no HTTPS, so keep it on your own computer. You need [uv](https://docs.astral.sh/uv/) and Docker. The steps assume that your shell sets no `PG`, `UVICORN_` or `GATEWAY_` variable, and no `UV_` variable other than `UV_CACHE_DIR` and `UV_PROJECT_ENVIRONMENT`.

1. Start a model server. This one is a fake from the tests that repeats what you write:

   ```
   PYTHONPATH= uv run uvicorn --factory tests.fake_model:create_app --port 8001
   ```

2. In another terminal, start a PostgreSQL that is removed when it stops, and wait until it takes connections:

   ```
   docker run --rm --detach --name local-llm-platform-keys --publish 127.0.0.1:5433:5432 --env POSTGRES_PASSWORD=made-up-password postgres:18.7-alpine@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5
   until docker exec local-llm-platform-keys pg_isready --host 127.0.0.1; do sleep 1; done
   ```

3. In the same terminal, create the tables and a key for a team. The command prints the key once, and `GATEWAY_KEY` keeps it for the last step:

   ```
   export GATEWAY_DATABASE_URL='postgresql://postgres:made-up-password@127.0.0.1:5433/postgres?sslmode=disable'
   PYTHONPATH= uv run python -m local_llm_platform.keys prepare
   GATEWAY_KEY=$(PYTHONPATH= uv run python -m local_llm_platform.keys create payroll)
   ```

4. Start the gateway in the background of that terminal:

   ```
   export GATEWAY_MODEL_URL=http://127.0.0.1:8001
   export GATEWAY_MODEL_KEY=made-up-key-of-the-relay-in-32-chars
   export GATEWAY_MODEL_NAME=made-up-model
   PYTHONPATH= uv run uvicorn --factory local_llm_platform.gateway.app:create_app --port 8000 --timeout-keep-alive 75 --no-proxy-headers &
   ```

   With `--no-proxy-headers`, the log shows the address that a request came from, and never one that the request itself gives in `X-Forwarded-For`.

5. When it says `Uvicorn running`, ask for an answer in that terminal:

   ```
   curl --noproxy 127.0.0.1 http://127.0.0.1:8000/v1/chat/completions -H @<(echo "Authorization: Bearer $GATEWAY_KEY") -d '{
     "model": "made-up-model",
     "messages": [{"role": "user", "content": "Hello there"}]
   }'
   ```

   Add `"stream": true` to get the answer in pieces.

   To see the usage log, and then the answer 429 when the team has reached a limit, run these commands and step 5 again:

   ```
   docker exec local-llm-platform-keys psql --username postgres --command 'TABLE usage'
   PYTHONPATH= uv run python -m local_llm_platform.keys limit payroll --requests-per-minute 1
   ```

6. Stop the gateway and the database:

   ```
   kill %1
   docker stop local-llm-platform-keys
   ```

| Path | Answer |
| --- | --- |
| `GET /` | The [chat page](#chat-in-a-browser). It needs no key to open |
| `POST /v1/chat/completions` | The model's answer, whole or as a stream |
| `GET /v1/models` | The one model that the gateway has |
| `GET /healthz` | 200 when the gateway runs |
| `GET /readyz` | 200 when the active [model version](#model-versions) also answers its health check, otherwise 503. The database names the active version, so it is also 503 when the database does not answer |

### Chat in a browser

Open `http://127.0.0.1:8000` with the gateway from the steps above, or `http://127.0.0.1:8080` with [the platform in a cluster](#run-the-platform-in-a-cluster-on-a-mac), and paste a team's key.

- The key and the chat are only in the tab's memory. The page uses no cookies and no browser storage, so a reload forgets both.
- Answers arrive in pieces and are shown as plain text. **Stop** hangs up, which ends the generation and frees the team's slot.
- When a question fails before the first word for any other reason than a rejected key, the page says why and puts the question back in the field.
- When the gateway does not accept the key any more, the page forgets the key, the chat and the question, and asks for a key. The next key can be from another team.
- When the chat no longer fits in the model's context, the page leaves out the oldest questions and answers and draws a line where the model's view begins.
- The page's `Content-Security-Policy` lets the browser load files only from the gateway and send requests only to it.

### Keys

Each request to a path under `/v1` needs one header `Authorization: Bearer <key>`. The gateway looks the key up in PostgreSQL for each request, before it reads the body.

A key that a client puts in the path, after `?` or in place of the method is not written to the log. A line about a request has the path only when the gateway has that path, and the method only when it is one of HTTP's own. Otherwise it says `other`. The part after `?` is left out.

| Status | Code | When |
| --- | --- | --- |
| 401 | `invalid_api_key` | The header is missing, sent twice or malformed, or the key is unknown or revoked |
| 503 | `keys_unavailable` | The database is down, does not answer in time or has no tables. The gateway's log has the reason |

`python -m local_llm_platform.keys` manages the keys and the teams' limits in the database that `GATEWAY_DATABASE_URL` names. It works without a running gateway.

| Command | What it does |
| --- | --- |
| `prepare` | Creates the tables and columns that are missing, and makes the first pinned [model version](#model-versions) the active one if the database has none. Run it again after an update of the gateway. With `GATEWAY_ROLE_PASSWORD` set, it also gives the database the role `gateway` with that password, and with `CONTROLLER_ROLE_PASSWORD` the role `controller`. [The cluster](#who-reaches-what-in-the-cluster) uses these roles |
| `create <team>` | Makes a key for the team, and the team if it is new |
| `replace <key id>` | Revokes the key and makes a new one for the same team, in one transaction |
| `revoke <key id>` | Revokes the key |
| `limit <team>` | Shows the team's limits. `--requests-per-minute <number>`, `--tokens-per-day <number>` and `--concurrent-requests <number>` change them |
| `limit-platform` | Shows the limits that all teams share. `--concurrent-requests <number>` and `--waiting-requests <number>` change them |

A new key is the only thing on standard output. The database has only its SHA-256 hash, so a lost key cannot be shown again. The key id is the 16 characters after `llmp-` in the key, and is no secret. The command writes the new key before it saves the change. If the key cannot be written, such as to a closed pipe or a full disk, nothing changes, and `replace` leaves the old key active. If the key was written and then lost, run `replace` with the new key id, which stands on standard error. If the command says that the database did not confirm the change, it may have printed a key that does not work. A revoked or replaced key stops working for requests that reach the gateway after the command has ended.

### Limits and the usage log

All keys of a team share its limits, in every gateway that uses the same database. A new team may start 60 requests per minute, use 100000 tokens per UTC day and have 3 chats at once. A changed limit holds for requests that reserve their tokens after the command has ended.

Before a chat goes to the model, the gateway counts the tokens in its messages and reserves them together with the longest answer that the request allows. When the answer ends, the team is charged the tokens that the model server reports. If it reports none, such as after a hang-up or a broken stream, the team is charged the whole reservation. The same holds when it reports more tokens than were reserved for the messages, or more than were reserved for the answer.

| Status | Code | When |
| --- | --- | --- |
| 429 | `requests_per_minute_reached` | The team has started as many requests as it may in the last 60 seconds |
| 429 | `tokens_per_day_reached` | The reservation does not fit in what is left of the day |
| 429 | `concurrent_requests_reached` | The team has as many chats as it may at once, or as many on their way in as one gateway takes, see [Chats at once](#chats-at-once) |
| 400 | `over_whole_quota` | The reservation is larger than the team's limit for a whole day. A lower `max_tokens` can help |
| 503 | `platform_full` | The queue is full, its last place is kept for a client that was refused earlier, or no slot was free for this chat within `GATEWAY_MAX_SECONDS` |
| 503 | `quotas_unavailable` | The key was checked, but then the database did not answer in time, or `prepare` has not run after an update. The gateway's log has the reason |

A 429 has the header `Retry-After` with the seconds until that limit has room again: when enough requests are a minute old, or at the next midnight in UTC. Nobody knows when a chat ends, so `concurrent_requests_reached` and `platform_full` always say 5 seconds. The gateway checks the limit for chats on their way in alone, before the team's other limits. So that answer says 5 seconds also when another limit has a longer wait, and the next try can get a 429 for the other limit. The other limits are checked together. If a team has reached several of them, the answer names the one with the longest wait. The gateway looks at them before it counts the tokens, and again after. The first time it knows only the longest answer that the request asks for, so it can miss that the messages do not fit in what is left of the day, or in a whole day. There can be room for tokens earlier, when a running answer turns out shorter than its reservation.

A request that gets one of these answers takes no place in the minute, uses no tokens and has no row in the log. There is one exception. If the database fails while it confirms the reservation, the answer is 503 `quotas_unavailable`, but the reservation can be saved. The request then counts in both limits with its whole reservation, and its row is `running` until it is marked `abandoned`. A chat counts in both limits from the moment it is let in, also if the model then fails. Only chats count, not `GET /v1/models`.

#### Chats at once

Each chat that is let in takes a slot. The platform has 4 slots, and a team can hold 3 of them. When all slots are taken, up to 4 more chats wait in a queue, whichever gateway they came to. They have their places in the order they came.

- A chat gets a slot when there is a free one for it and for each chat ahead of it. So the last free slot goes to the first in the queue. When more are free, a chat can start before one ahead of it, for example when that one has to count its prompt again after a change of the [model version](#model-versions). The one that was passed keeps its place, and a slot is kept free for it. The team's limits apply in the order the chats start.
- A chat is on its way in from when the gateway has checked its key, before it reads the body, until the chat has a slot or a place in the queue, or has ended. Each gateway takes as many such chats of a team as the team may have at once, but never more than the platform's slots and places in the queue together. It refuses the next one without reading its body. It counts only its own chats, and only those that are on their way in at that moment.
- A chat in the queue counts as one of its team's chats at once. Only its own gateway knows of a chat that has no slot and no place in the queue yet, for example while its tokens are counted. That gateway refuses the next chat when it already has as many chats of the team as the team may have at once. A chat in the queue does not count in requests per minute or tokens per day, and has no row in the log, until it gets a slot. All limits are checked again then, so a waiting chat can still get a 429.
- A client that gets 503 because the queue is full keeps its turn. One place in the queue is kept for the key that was refused first, so clients that ask again at once cannot take every place. The key can use its turn from 5 seconds after the 503, as `Retry-After` says. If the queue is still full then, the key keeps its turn. A key that does not ask between 5 and 10 seconds after that 503 loses it. If the queue is full when it comes back later, it gets a new turn behind the others. A key has one turn at a time, so several clients with the same key share it.
- A waiting chat gets 401 if its key is revoked. If the client hangs up, the chat leaves the queue.
- A gateway that is stopped by force leaves its waiting chats in the queue. After 5 seconds they no longer count, and the next chat that gets a slot, a place in the queue or a 503 because the queue is full removes them. If the gateway only stood still and then goes on, its waiting chats count as new ones: they stand last, or get 503 when the queue is full.

A slot is free again when the model server has said that the generation has ended, or that its id can never start. The gateway asks for up to 1 second before it ends the answer to the client. After that, and for the chats of a gateway that is gone, every gateway asks about each slot that is older than 10 seconds, every 5 seconds. A slot never becomes free because time has passed: while the model server does not answer, the slot stays taken. The table `slots` shows the slots that are taken, `queue` shows the chats that wait, and `turned_away` shows the keys that have a turn.

#### The usage log

The table `usage` has one row for each chat that was let in:

| Column | Meaning |
| --- | --- |
| `id` | The id of the reservation |
| `admitted_at` | When the chat was let in, by the database's clock. The tokens count on this day in UTC, also when the answer ends after midnight |
| `team`, `key_id` | Who asked |
| `version` | The [model version](#model-versions) that answered. In rows from before the versions had names, it is the name of the model |
| `status` | `running`, `complete`, `failed`, `timed_out`, `hung_up` when the client left, or `abandoned` |
| `prompt_tokens`, `answer_tokens` | What the team is charged |
| `is_estimated` | True while the row holds the reservation, false when it holds what the model server reported |
| `seconds_to_first_byte`, `seconds_total` | From when the gateway has the whole request until the first piece of the answer, and until the end |

The log never has the text of a question or an answer. When a gateway starts, and then every minute, it marks rows that have been `running` for more than an hour as `abandoned`, and deletes rows that are older than 30 days. An abandoned row is charged in full. It comes from a gateway that was stopped by force, or from a database that was away when the answer ended or failed while it confirmed the reservation.

### Metrics

With `GATEWAY_METRICS_PORT` set, the gateway also answers `GET /metrics` on that port, in the text format of Prometheus. The port asks for no key, so let only your monitoring reach it. The port of `/v1` has no `/metrics`.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `llm_gateway_requests_total` | `path`, `status`, `result` | Requests under `/v1` that have ended |
| `llm_gateway_first_text_seconds` | `version`, `outcome` | Histogram of the time until the first piece with text, for streamed answers. `outcome` is how the chat ended |
| `llm_gateway_chat_seconds` | `version`, `outcome` | Histogram of the total time of each chat that ended while a version counted its prompt or after it got a slot. `outcome` is `complete`, `failed`, `timed_out` or `hung_up`, as `status` in the usage log, which has only the chats that got a slot. A chat that the model refuses with 400 is not here, because the request is at fault and not the version. Neither is a chat that ran out of time after its client used more than a tenth of `GATEWAY_MAX_SECONDS` to send it |
| `llm_gateway_tokens_total` | `version`, `kind` | Tokens that the model server reported. `kind` is `prompt` or `answer` |
| `llm_platform_running_chats` | | Slots that are taken on the whole platform |
| `llm_platform_waiting_chats` | | Chats in the platform's queue, and one more while a place is kept for a client that was refused |
| `llm_platform_waiting_chats_limit` | | Chats that fit in the queue, as `limit-platform` set it |

- `path` is `/v1/models`, `/v1/chat/completions` or `other`. `status` is the gateway's answer, or `none` if the client left before the gateway had one. `result` is `complete`, `hung_up` or the code of the error, such as `platform_full`. A path that does not exist gives `not_found`, a wrong method `method_not_allowed`, and a fault in the gateway `internal_error`.
- `hung_up` is only for chats: the key was right, and the client left before the answer was ready or while it was streamed. Every other request counts with the answer that the gateway had for it, also when the client had left by then and never got it. These are the model list, an unknown path, and a request or chat that is refused.
- A stream that breaks after it began has `status` 200 and `result` `model_timeout` or `model_unavailable`. So count errors by `result`, not by `status`.
- Both times start when the gateway has the whole request, so they include the time in the queue and not the time that the client takes to send it.
- `process_start_time_seconds` is when the gateway started, in seconds since 1970. The release controller sees a restart by it.
- The token counter leaves out a chat whose usage is unknown. The usage log charges such a chat its whole reservation, so the two can differ.
- `version` is the [model version](#model-versions) that worked for the chat when it ended. If the candidate cannot count and the active version answers, the chat counts only for the active one. No metric names a key or a team. The usage log has the numbers per team.
- Metrics that start with `llm_gateway_` are for one gateway and start from zero when it starts. Add them up with `sum`. The series of `llm_gateway_requests_total` are there with 0 from the start, because Prometheus does not see the growth of a series that appears with its first request. The series with a `version` appear at the first reading where the database answers and has the version in the table `release`, or with the version's first chat. They start at 0 only if that reading comes before that chat. A gateway that is told to stop serves its metrics until its last chat has ended.
- Metrics that start with `llm_platform_` come from the database, so every gateway reports the same number. Read them with `max`, because `sum` would count each chat once per gateway.
- If the database does not answer, `/metrics` answers without the `llm_platform_` metrics. They are missing then, and not zero. The series of a version that no reading and no chat has had yet are missing too. With a frozen database the answer can take 4 seconds.

### Settings

The gateway reads its settings from environment variables when it starts. The first four have no default.

| Variable | Default | Meaning |
| --- | --- | --- |
| `GATEWAY_MODEL_URL` | | Address of the model server, without `/v1`. It has to answer for each version [under its name](#model-versions), and to say [whether a generation has ended](#ask-whether-a-generation-has-ended), as the relay does. Behind a plain vLLM, no slot becomes free |
| `GATEWAY_MODEL_KEY` | | Key that the gateway sends to the model server |
| `GATEWAY_MODEL_NAME` | | Name of the model, the same as on the model server and for every version |
| `GATEWAY_DATABASE_URL` | | Address of the database with the keys, limits and usage log, as `postgresql://user:password@host:port/database` |
| `GATEWAY_MAX_BODY_BYTES` | 131072 | Largest request |
| `GATEWAY_MAX_ANSWER_TOKENS` | 1024 | Longest answer, also when the request names no length |
| `GATEWAY_MAX_CONTEXT_TOKENS` | 4096 | Most tokens in the messages and the answer together |
| `GATEWAY_MAX_SECONDS` | 120 | Longest time from when the key is checked until the model's answer is complete, with the time in the queue. At most 1800 |
| `GATEWAY_METRICS_PORT` | | Port for [the metrics](#metrics). Without it, the gateway serves none. Two gateways on one computer need a port each |
| `GATEWAY_METRICS_HOST` | 127.0.0.1 | IPv4 address that the metrics port listens on |
| `GATEWAY_ORDERS_PORT` | | Port for [the supervisor's orders](#two-versions-at-once). Without it, the gateway gives none |
| `GATEWAY_ORDERS_HOST` | 127.0.0.1 | IPv4 address that the orders port listens on |
| `GATEWAY_SUPERVISOR_KEY` | | Key that the supervisor sends. Without it, the orders port answers 401 to everybody |

### Model versions

A model version is a model at one commit, the vLLM that runs it and its settings. [versions.json](../src/local_llm_platform/releases/versions.json) pins each version under a name. The commit covers the weights, the tokenizer, the chat template, the generation settings and the quantization. `files` lists every file of the commit with its checksum on Hugging Face, which is the SHA-256 for a file in its large storage and the git hash for the others. Do not change a version that has been used. Add a new one.

The table `release` has one row, which says who gets the chats:

| Column | Meaning |
| --- | --- |
| `phase` | `steady` without a candidate. With one: `starting`, `testing`, and `shifting` while it gets chats |
| `active_version` | Gets the chats that the candidate does not get |
| `candidate_version`, `candidate_share` | The version that is being released, and its share of the chats in percent. The share is 0 in every phase except `shifting` |
| `previous_version` | The version that was active before this one |
| `owner` | The number of the program that may change the row |

For each chat, the gateway reads the row and draws the version by the share. That version counts the prompt and answers. If the candidate is down or answers the count with an error, the active version gets the chat. A 400, a 504 and no answer within the time limit are the exceptions: then the chat fails. A chat in the queue chooses again, and its prompt is counted again, when a version or the share in the row has changed since it chose.

Each change has to give its owner's number in `written_by`. The database refuses a change without a number, and one with a lower number than `owner`. A higher number takes over.

In the cluster, [the release controller](#release-a-model-version) changes the row, and [the supervisor on the Mac](#two-versions-at-once) runs what it says. With the fake model, which answers for every version, you can try a share by hand between steps 5 and 6 of [Run the gateway](#run-the-gateway):

```
docker exec local-llm-platform-keys psql --username postgres --command "UPDATE release SET written_by = owner + 1, phase = 'shifting', candidate_version = 'made-up', candidate_share = 50"
```

Step 5 ends with a limit of 1 request per minute, so raise it first:

```
PYTHONPATH= uv run python -m local_llm_platform.keys limit payroll --requests-per-minute 60
```

Then send the chat in step 5 a few times and look at `version` in the table `usage`.

### What a chat request can have

`model`, `messages`, `max_completion_tokens` or `max_tokens`, `n` with the value 1, `stream`, `stream_options` with `include_usage`, `temperature`, `top_p`, `frequency_penalty`, `presence_penalty`, `seed` and `stop`. A message has a `role`, which is `system`, `user` or `assistant`, and a `content`, which is a text. The gateway refuses a request with anything else in it.

## Run the platform in a cluster on a Mac

One command starts a Kubernetes cluster in Docker with two gateways, a release controller, PostgreSQL, Prometheus and Grafana. You need Docker Desktop with 4 GB of memory, [kind](https://kind.sigs.k8s.io/), kubectl and [Helm](https://helm.sh/). Run everything from the repository root.

1. Install vLLM and download the model by step 1 of [Run the model on a Mac](#run-the-model-on-a-mac). Then make two keys and start the supervisor:

   ```
   export RELAY_KEY=$(openssl rand -hex 32) SUPERVISOR_KEY=$(openssl rand -hex 32)
   PYTHONPATH= uv run python -m local_llm_platform.model_side > supervisor.log 2>&1 &
   SUPERVISOR=$!
   ```

   It runs in the background, and `supervisor.log` says that it has no orders until the cluster answers. Then it starts the version that the database names. `kill $SUPERVISOR` stops it.

2. Start the cluster in the same terminal, which has the two keys:

   ```
   scripts/cluster.sh start
   ```

   The first start downloads the images for PostgreSQL, Prometheus and Grafana. It ends with `ready on http://127.0.0.1:8080`. `CLUSTER_PORT` sets another port when the cluster is made. The port after it, 8081, is for [the supervisor's orders](#two-versions-at-once). If you set another `CLUSTER_PORT`, give the supervisor the port after it, such as `--orders http://127.0.0.1:18081`. After that the port stays, and `start` refuses another one. Both ports listen only on 127.0.0.1.

3. Make a key for a team, and ask for an answer:

   ```
   export KUBECONFIG=$HOME/.local/state/local-llm-platform/clusters/local-llm-platform.kubeconfig
   GATEWAY_KEY=$(kubectl --namespace local-llm-platform exec deployment/gateway -- python -m local_llm_platform.keys create payroll)
   curl --noproxy 127.0.0.1 http://127.0.0.1:8080/v1/chat/completions -H @<(echo "Authorization: Bearer $GATEWAY_KEY") -d '{
     "model": "mlx-community/Qwen3-4B-Instruct-2507-4bit",
     "messages": [{"role": "user", "content": "Hello there"}]
   }'
   ```

4. Remove the cluster with its database, keys, usage log and built images:

   ```
   scripts/cluster.sh remove
   ```

Run `start` again after a change of the code, the chart or one of the keys. After a change of the code, stop the supervisor and start it again first, so that the relay is not older than the gateway. `start` builds the image and upgrades the running platform. The database stays. Options after `start` go to `helm upgrade`, such as `--set-string gateway.settings.GATEWAY_MAX_ANSWER_TOKENS=512`. Give them each time, because a start without them goes back to the values in [chart/values.yaml](../chart/values.yaml). Each variable under [Settings](#settings) except the two keys and the database address can stand under `gateway.settings` there. The chart takes `GATEWAY_MODEL_URL` only as `http` or `https`, a host name or an IPv4 address, and if needed a port without a leading zero and a path, such as `https://model.example.com:8443/model`. The host name has small letters, digits, dots and single hyphens, and its last part is not a number. The path has letters, digits, `.`, `_` and `-`, and no part of it starts with a dot. If the relay has another port than 8100, set the port in both `gateway.settings.GATEWAY_MODEL_URL` and `gateway.modelPort`.

A cluster from before the supervisor has no port for the orders, and a port cannot be added to it. `start` then ends with an error and changes nothing. `scripts/cluster.sh remove` deletes that cluster with its database, and the next `start` makes a new one.

If `start` was killed while it made the cluster, the next `start` says so. Run `remove` first. If it was killed later, run `start` again: it goes on from there, and the database stays. That can end with `provided port is already allocated`, if the kill came just as Kubernetes was making the gateway's Service. Kubernetes then keeps the port for a while with nothing behind it. When this was tried, the port was free again after 7 to 9 minutes. Run `start` again then.

Only one `start`, `follow`, `unfollow` or `remove` works at a time. A second one waits for the first. `follow` counts only until it prints that Argo CD follows `deploy`. Do not run `helm upgrade` or `helm rollback` by hand during a `start`, because `start` takes a change by hand that is not finished for one that was killed.

The script keeps the login to the cluster in a folder of its own, `~/.local/state/local-llm-platform/clusters`, and does not change your other clusters. If you delete the login file, `start` ends with an error, and `remove` still works. `kind export kubeconfig --name local-llm-platform --kubeconfig ~/.local/state/local-llm-platform/clusters/local-llm-platform.kubeconfig` makes the file again, and then `start` works with the database kept.

The script puts a mark on the cluster when it makes it. `start` and `remove` leave a cluster of the same name without the mark alone.

| When | What happens |
| --- | --- |
| A new gateway starts | It first runs `prepare`, and tries again until that works. Then it gives the supervisor its orders. It gets requests from users when the active model version has answered its health check once |
| An upgrade | A new gateway takes requests before an old one stops. If `prepare` fails or the model address is wrong, `start` ends with an error and the old gateways keep answering |
| A gateway is replaced during a chat | The chat can go on until `GATEWAY_MAX_SECONDS`, and the gateway stops after it |
| A client keeps its connection open during an upgrade | The old gateway answers for 5 more seconds and closes each connection after its next answer, with `Connection: close`. The client's next request then opens a new connection, which can reach a new gateway or an old one that still answers. After the 5 seconds the old gateway closes the connections that no chat uses, and the others when their chat ends. A streamed answer always says `Connection: close`, also when no upgrade is going on |
| The database or the model goes down | The gateways keep running and answer with the errors in the tables above |
| A gateway hangs | Kubernetes restarts it when it has not answered `/healthz` three times in a row |

### Roll out what is merged

`start` runs the code in your checkout. With `follow`, [Argo CD](https://argo-cd.readthedocs.io/) runs in the cluster instead and rolls out the branch `deploy`, which GitHub Actions moves forward after each merge. You need `jq`. If the repository is private, you also need `gh` signed in with an account that can manage its deploy keys. In a copy of your own, first set `repository` in `scripts/cluster.sh` to its name.

1. Start the platform with `scripts/cluster.sh start`, as above.

2. Let the cluster follow `deploy`:

   ```
   scripts/cluster.sh follow
   ```

   The command downloads Argo CD's manifest, in up to five tries, installs Argo CD and prints each change that it rolls out. If the repository is private, it also makes a read-only deploy key for this cluster and fetches each new image with your `gh` login, because the cluster has no login to the image registry. Leave it running. If you stop it, Argo CD still follows `deploy`, but a new image of a private repository does not reach the cluster until you run `follow` again. The old gateways answer until then.

3. End it when you want your own checkout back:

   ```
   scripts/cluster.sh unfollow
   ```

   This removes Argo CD and the deploy key, if there is one. The platform keeps running as it is, and `start` works again. An object that a merge added and your checkout does not have, such as a new Service, stays after that `start`. `scripts/cluster.sh remove` removes the deploy key too, together with the cluster. If `gh` cannot remove the key, both commands still do everything else. They then print the key's name and where to remove it by hand, and end with exit code 69. The next `unfollow` or `remove` tries again.

While the cluster follows `deploy`, `start` refuses to run, and Argo CD undoes changes to the platform's objects that are made by hand, except to PostgreSQL's StatefulSet, which it has no right to change. The options that you gave to `start` stay. The chart and the image come from `deploy`. A cluster that already follows gets no new Secret from a merge. When a merge needs one, such as the release controller's password, run `unfollow`, `start` and `follow` once.

| When a merge | What happens |
| --- | --- |
| Has a chart that does not render | Nothing changes. `follow` prints the error |
| Has a gateway that does not start | The old gateways keep answering, as in [an upgrade](#run-the-platform-in-a-cluster-on-a-mac) |
| Changes the StatefulSet of PostgreSQL | That change is not rolled out, because Argo CD has no right to change it. `follow` prints the error. Changes to the gateway in the same merge are rolled out. To roll out the rest, run `unfollow`, check out the merged commit and run `start` |

The next good merge is rolled out without a command. GitHub deletes a saved image after 90 days. A cluster that follows a private repository and does not have the image by then gets the next one, after a merge.

### See the measurements

Prometheus in the cluster reads both gateways, the release controller, and vLLM and the GPU through the relay, every 10 seconds. Grafana shows them on one dashboard. Neither is open outside the cluster, so let kubectl open a way in, with the `KUBECONFIG` from step 3:

```
kubectl --namespace local-llm-platform port-forward service/grafana 3000
```

Then open http://127.0.0.1:3000. Nobody signs in, and nobody can change anything there. The dashboard is the file [platform.json](../chart/monitoring/dashboards/platform.json). `service/prometheus 9090` opens Prometheus the same way, and its page Alerts shows each rule.

![The dashboard with twelve panels, among them the alerts, the requests by result, the time to first text, the GPU and the share of the chats for each model version](images/dashboard.png)

The picture is from [a run with the real model](decisions.md#another-quantization-is-released-with-one-command) on 2026-12-27. Three users asked questions during two releases of the same version. The first was stopped at 10% of the chats, and the alert `ReleaseStopped` was on until the second had ended at 100%.

A line stops when its source cannot be read, and an idle platform shows 0. A share or a response time has no line before there is something to measure.

The rules are in [alerts.yaml](../chart/monitoring/alerts.yaml). An alert goes off when its condition has held for a minute, and clears when the condition is gone.

| Alert | Goes off when |
| --- | --- |
| `Errors` | More than about 5% of the requests in the last 5 minutes failed because of the platform: the model, the database, the queue or a fault in the gateway. A stream that broke counts. Requests refused for the client's own fault, such as a wrong key or a reached quota, and chats where the client left are left out of the count |
| `SlowFirstText` | More than about 5% of the streamed answers in the last 5 minutes took over 2 seconds to show text |
| `SlowChats` | More than about 5% of the chats in the last 5 minutes took over 60 seconds, streamed or not |
| `QueueFull` | The waiting chats, and one more while a place is kept for a client that was refused, are as many as the queue has places, or more |
| `ModelDown` | Prometheus cannot read vLLM's metrics through the relay |
| `MeasurementMissing` | A gateway shows no metrics, a gateway cannot count the chats in the database, or there is no reading of the GPU. The label `measurement` says which |
| `ReleaseControllerDown` | Prometheus cannot read the release controller. A release that was going on stands still |
| `ReleaseStopped` | The latest [release request](#release-a-model-version) was stopped. The label `reason` says why. It goes off at the next reading, without the minute, and stays until the next request has ended. It is not shown while the controller cannot read the database |

- The alerts are shown in Grafana and Prometheus. Nobody gets a message.
- The three limits of 5% are not exact: at a share of exactly 5%, the alert can go off or not.
- Prometheus reads a gateway every 10 seconds. No alert sees what a gateway counted before the first reading of it, or after the last one before it stopped.
- Nothing watches Prometheus itself. When it is down, Grafana shows errors and no alert goes off.
- Prometheus keeps at most 24 hours or 400 MB. A new Prometheus pod starts empty, which also happens after a `start` with a new `RELAY_KEY` or with changed rules or settings for Prometheus.

### Who reaches what in the cluster

Network policies in [the chart](../chart/templates/network.yaml) block all traffic to and from the pods in the namespace `local-llm-platform`, except this:

| From | To |
| --- | --- |
| Everybody | The gateway's port for `/v1`, and its port for [the orders](#two-versions-at-once) |
| Prometheus | The ports for the metrics of [the gateway](#metrics) and the release controller |
| Grafana and the release controller | Prometheus |
| The gateway and the release controller | PostgreSQL |
| The gateway, the release controller and Prometheus | The relay on the Mac, at the address of `host.docker.internal` and the port `gateway.modelPort` |
| The gateway, the release controller, Prometheus and Grafana | The cluster's DNS |

`start` also blocks all traffic to and from pods in the namespace `default`. Another namespace has no policy until you add one, so a pod there can reach the relay, but not the database. The relay still asks for its key.

A new pod can reach the relay for its first moments, until kind's network plugin knows the pod. [The decision](decisions.md#only-the-pods-that-need-the-model-and-the-database-reach-them) has the measurement.

If you change `gateway.modelPort`, the gateways that already run lose the old port at once, before the new ones are ready.

The gateway signs in to PostgreSQL as the role `gateway`. That role can read and write rows, but cannot change or delete a table and is no superuser. The release controller signs in as the role `controller`, which reaches only the tables `release` and `release_requests`. In their pods, only the step that runs `prepare` before they start has the password of the superuser. PostgreSQL's own container has it too. `start` makes the three passwords once and keeps them in the cluster.

### vLLM on an NVIDIA GPU

**This has never run.** No part of this project has used an NVIDIA GPU. The integration tests only ask a Kubernetes API server whether it accepts the objects.

With `nvidia.enabled` set to `true`, the chart also makes the Deployment `vllm`, whose pods run vLLM's own image and by default ask Kubernetes for one GPU each. It is off by default.

| Value | Default | Meaning |
| --- | --- | --- |
| `nvidia.enabled` | `false` | Makes the Deployment |
| `nvidia.replicas` | 1 | Number of pods |
| `nvidia.vllmImage` | vLLM 0.35.0 | Image, pinned to a digest |
| `nvidia.modelVolumeClaim` | `vllm-model` | A PersistentVolumeClaim that you make, with the files of the model at its root. vLLM downloads nothing |
| `nvidia.modelName` | `Qwen/Qwen3-4B-Instruct-2507` | The name that vLLM answers for |
| `nvidia.resources` | Requests 2 CPUs and 12 GiB. Limits 4 CPUs, 16 GiB and 1 GPU | What each pod asks for and may use. The limits have to name `nvidia.com/gpu` |

- **The gateway does not use these pods.** It needs [the relay](#run-the-model-on-a-mac), which starts vLLM as a program on macOS. The chart's network policies therefore close the pods to all other pods, and keep them from sending anything. [The decision](decisions.md#the-chart-can-describe-vllm-on-an-nvidia-gpu) says what is missing.
- **Do not turn it on in the cluster on the Mac.** No node there has an NVIDIA GPU for the pod.

## Run the integration tests

These cases run two gateways against a real PostgreSQL. They stop it, freeze it and start it again, kill a gateway at each stage of a chat, and move the clock past midnight. They also take a good model version and bad ones through [a release](#release-a-model-version), with a real Prometheus and a fake model, and kill the release controller in each step. One case runs Prometheus' own test tool on [alert_cases.yaml](../integration/alert_cases.yaml), where made-up measurements make each alert go off and clear. The workflow `integration` runs them for each pull request, because `verify` blocks connections to other programs. With Podman installed, run them with:

```
PYTHONPATH= uv run pytest integration --ignore integration/test_cluster.py
```

`integration/test_cluster.py` starts a cluster of its own with `scripts/cluster.sh` and a fake model in it. It upgrades the platform during chats, makes upgrades fail, stops the database and the model, freezes a gateway, tries the network from each kind of pod and from pods that are not the platform's, stops one release and completes another, waits for an alert to go off and clear, asks each query of the dashboard, and removes the cluster. It needs kind, kubectl and Helm, and Docker or, with `KIND_EXPERIMENTAL_PROVIDER=podman`, Podman:

```
PYTHONPATH= uv run pytest integration/test_cluster.py
```

GitHub Actions runs all these tests with Podman 4.9.3 on Ubuntu 24.04. With Podman 5.7.0 on Ubuntu 26.04, the platform did not start in the cluster on 2026-12-27. The cause has not been found.

The cluster is named after its port, `local-llm-platform-test-8080` unless you set `CLUSTER_PORT`, or has the name in `CLUSTER_NAME`. The cases first remove a cluster that `scripts/cluster.sh` made with that name, such as one that a killed run left. So have only one run at a time for each port.

## Run the model on a Mac

One command, the supervisor, starts vLLM and a relay in front of it. These steps run one version without a cluster. You need a Mac with Apple silicon, [uv](https://docs.astral.sh/uv/) and about 5 GB of free memory. Run everything from the repository root. The steps assume the same about your shell as those for the gateway.

1. Install vLLM and download the model, 2.3 GB. Do this once:

   ```
   UV_PROJECT_ENVIRONMENT=.venv uv sync --project trials/vllm --locked
   PYTHONPATH= HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_TELEMETRY=1 trials/vllm/.venv/bin/hf download mlx-community/Qwen3-4B-Instruct-2507-4bit --revision 50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b
   ```

2. Make a key for the relay:

   ```
   export RELAY_KEY=$(openssl rand -hex 32)
   ```

3. Start the first pinned version and the relay:

   ```
   PYTHONPATH= uv run python -m local_llm_platform.model_side --alone &
   SUPERVISOR=$!
   ```

   It runs in the background of that terminal. It is ready when it prints that the version is `ready on http://127.0.0.1:8100`. `--port` sets another port.

4. Ask the model something in the same terminal:

   ```
   curl --noproxy 127.0.0.1 http://127.0.0.1:8100/v1/chat/completions \
     -H @<(echo "Authorization: Bearer $RELAY_KEY") \
     -H 'Content-Type: application/json' \
     -d '{"model": "mlx-community/Qwen3-4B-Instruct-2507-4bit", "max_tokens": 50, "messages": [{"role": "user", "content": "What is a relay?"}]}'
   ```

5. Run `kill $SUPERVISOR` to stop both. Answers that are being written get 10 seconds to finish.

The relay forwards only `POST /v1/chat/completions`, `POST /tokenize`, `GET /health` and `GET /metrics`. These paths go to the active version. The first three also have a path under the name of each [version](#model-versions) that runs, such as `/versions/qwen3-4b-2507-4bit-1/health`. The gateway uses those, and gets 404 for a version that does not run. vLLM's status and answer come through as they are. The relay itself answers `GET /generations/<id>` and `GET /metrics/gpu`. Its other answers are:

| Status | When |
| --- | --- |
| 400 | The request is not valid HTTP, or its `Generation-Id` is not valid. vLLM also answers 400, to a request that it does not accept |
| 401 | The key is missing or wrong, on any path |
| 404 | The key is right, but the relay does not forward this path or method |
| 409 | The `Generation-Id` was used before, or somebody asked for it before the chat arrived |
| 502 | vLLM does not answer, or the relay is stopping |
| 503 | vLLM is starting, or the relay is restarting it |
| 504 | The request took longer than the time limit, 120 seconds unless you set `--time-limit` |

If the time limit passes after the answer has started, the relay breaks off the connection. When the time limit passes or the caller hangs up, the relay closes its connection to vLLM, and vLLM stops the generation.

### Two versions at once

Without `--alone`, the supervisor asks the cluster every 2 seconds which versions to run, at `http://127.0.0.1:8081/orders` unless you set `--orders`. It sends `SUPERVISOR_KEY`, which opens nothing else in the gateway. The answer has two names from [the table `release`](#model-versions), and nothing more:

```
{"active": "qwen3-4b-2507-4bit-1", "candidate": "qwen3-4b-2507-4bit-2"}
```

Two versions need all the memory that a Mac with 24 GB has for them, so give Docker Desktop 4 GB and not more. On a Mac with 24 GB, macOS wrote nothing to swap during the chats with that limit, and 712 MiB when Docker had 6 GB. [decisions.md](decisions.md#two-real-copies-keep-the-rule-for-swap-and-speed-when-docker-has-4-gb) has both runs.

Each version runs in a vLLM of its own, behind the same relay. To run a candidate beside the active version, and give it half of the chats when it is ready:

```
kubectl --namespace local-llm-platform exec postgres-0 -- psql --username=postgres --command "UPDATE release SET written_by = owner + 1, phase = 'shifting', candidate_version = 'qwen3-4b-2507-4bit-2', candidate_share = 50"
```

To take it away:

```
kubectl --namespace local-llm-platform exec postgres-0 -- psql --username=postgres --command "UPDATE release SET written_by = owner + 1, phase = 'steady', candidate_version = NULL, candidate_share = 0"
```

| When | What the supervisor does |
| --- | --- |
| A name is not in `versions.json` | It says so and does not start it |
| The pinned engine or a file of the model is missing, or a file is not the one that `versions.json` pins | It says which, does not start that version, and looks again after 5 seconds |
| A version is no longer in the orders | It takes chats for 5 more seconds, because one can be on its way. Then the relay answers 404 for that version, its running answers end, and its vLLM is stopped |
| A version is ordered again before its running answers have ended | It takes chats again, with the same vLLM |
| Another version is ordered while two run | It waits until one of them is stopped, so that there are never three |
| The cluster does not answer, or gives an answer that is not valid | The running versions go on as they are |
| A vLLM ends, [hangs](#ask-whether-a-generation-has-ended), or is not ready after 120 seconds | It starts that version again after 5 seconds. The other version goes on |
| It cannot save which vLLM it has started, such as on a full disk | It says why, stops that vLLM and tries again after 5 seconds. The other version goes on |
| The supervisor is stopped with Ctrl-C, or with `kill` when it runs in the background | Running answers get 10 seconds, and then both versions are stopped. Nothing new starts in that time |
| The supervisor crashes or gets `kill -9` | A small process beside each vLLM notices and kills that vLLM. The next start waits until they are gone, and starts the ordered versions again |

[decisions.md](decisions.md#what-happens-to-a-version-in-each-state) has the whole table, with what each event does in each state of a version.

`GET /metrics` shows only the active version's vLLM. The gateway's own [metrics](#metrics) have the candidate's times and tokens.

### Read the GPU usage

`GET /metrics/gpu` with the relay's key gives `mac_gpu_busy_seconds_total` in the text format of Prometheus, also while vLLM starts or is being restarted. It counts the seconds of GPU time that programs have used since the relay first read it. `rate(mac_gpu_busy_seconds_total[1m])` is then the share of the time that the GPU worked, 0 when it is idle and close to 1 during a chat.

- It covers the whole Mac, also other apps.
- It never falls while the relay runs, also when a program such as vLLM ends. What a program used after the last reading before it ended is not counted, and neither is a program that started and ended between two readings. When a program that keeps running releases a Metal command queue, its work since the last reading can go uncounted too, also the work on its other queues.
- The relay runs macOS's own `ioreg` for each request, without administrator rights. If `ioreg` is missing, fails, takes longer than 2 seconds or gives another format, the answer is still 200 but the metric is missing. It is never shown as zero then, and the relay's output gives the reason. The next reading that works also counts the time in between.

`GET /metrics` gives vLLM's own metrics, and fails when vLLM is down.

### Ask whether a generation has ended

A caller can ask the relay whether vLLM has ended the generation of one chat, also after a broken connection or from a new process:

1. Send the header `Generation-Id` with `POST /v1/chat/completions`. It has 1 to 64 letters, digits and hyphens, such as a UUID. Make a new one for each chat. A chat without the header works, but nobody can ask about it.
2. Ask `GET /generations/<id>` with the relay's key. The answer is 200 with `{"state": "running"}`, `{"state": "ended"}` or `{"state": "unknown"}`.

| Answer | What it means | The chat's concurrent slot |
| --- | --- | --- |
| `running` | The relay let the chat in and has not seen vLLM end it | Keep it and ask again |
| `ended` | vLLM has ended the generation, or every process of that vLLM is gone. It does not say that the answer was complete | Free it |
| `unknown` | This relay does not know the id. From now on it refuses a chat with that id, so one that is still on its way cannot start | Free it |
| No answer, or another status than 200 | Nothing | Keep it and ask again |

Ask whatever status the chat itself got. A 503 or 504 can come while vLLM still works on the chat.

If vLLM has not ended a generation 10 seconds after its chat was over, the supervisor restarts that version's vLLM. It does the same when vLLM has not counted the tokens of a short prompt within that time, which it asks for every second. `--stop-limit` sets another time for both. The relay breaks off all running answers of that version, lets no caller's request through to it, and the supervisor stops every process of that vLLM. Until then the generation is `running`, and afterwards it is `ended`. Requests get 503 until the new vLLM is ready.

A relay that was restarted answers `unknown` for the chats of the one before it. That is safe on the same port, for two reasons. The relay does not answer while a vLLM of a killed relay on that port still runs. It also still refuses the ids that got `unknown` before the restart, because it saves each of them in the folder `~/.local/state/local-llm-platform/refused-<port>` before it answers. Keep that folder. If the relay cannot save an id, it answers 500. If it cannot check whether the id of a chat is in the folder, the chat gets 500 and does not start. On another port, a new relay knows neither.

The relay never forgets an id that is `running`. It refuses an id that got `unknown` for at least a day after somebody last asked for it, and removes older ids from the folder when it saves another one. If that removal fails, the relay warns in its log and answers as usual. So do not send a chat later than a day after its id got `unknown`. It remembers about the latest 100,000 others. An older one gets `unknown`, and a chat with it is not refused until somebody asks.

To check this against the real model, install `jq` and run `scripts/check_model_side.sh`. It starts its own copy on a free port. It starts with a clean environment, so settings in your shell, such as a proxy, do not reach it.

To put the gateway in front of this model, follow [Run the gateway](#run-the-gateway) without the fake, with `GATEWAY_MODEL_URL` set to `http://127.0.0.1:8100`, `GATEWAY_MODEL_KEY` to the same value as `RELAY_KEY`, and `GATEWAY_MODEL_NAME` to `mlx-community/Qwen3-4B-Instruct-2507-4bit`. That name is then also the `model` in each request.

## Load test

Three scripts measure the platform on a Mac, and one command makes the tables. [load-test.md](load-test.md) has the results and what they led to. Each script saves its measurements where you say, and refuses to write over older ones. On a Mac, the scripts check at the start and after each setting, or after the whole gateway round. They stop if the power source has changed, if the battery is below 25 %, if macOS warns about memory right then, or if it has written to swap. Close other programs that use the GPU first. Run everything from the repository root.

You need `jq`, [k6](https://k6.io/), Docker, and the model from [Run the model on a Mac](#run-the-model-on-a-mac). The 8-bit model is another 4.0 GB:

```
PYTHONPATH= HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_TELEMETRY=1 trials/vllm/.venv/bin/hf download mlx-community/Qwen3-4B-Instruct-2507-8bit --revision 0e42af58449718de7931ee04f28191fbe6c43a56
```

| Command | What it measures |
| --- | --- |
| `load/model.sh <round> <folder>` | vLLM alone, with `vllm bench serve`. It starts vLLM once for each setting: the first pinned version as it is, then with more requests at once, with a longer context and with the 8-bit model. Add names of settings, such as `baseline 8-bit`, to run only those |
| `load/gateway.sh <round> <folder>` | One gateway with a PostgreSQL of its own, the relay and the model, with k6 and more and more clients. The same chats also go straight to the relay, to show what the gateway adds. With `--fake` first, it uses the fake model from the tests, and also runs on Linux with Podman. Such a round has `is_fake` set, and the report refuses a folder that has both kinds |
| `load/cache.sh <folder>/cache.jsonl <requests>:<cache in bytes>...` | The memory of vLLM while 8 clients ask, for each number of requests at once and size of the cache, such as `4:671088640` |
| `PYTHONPATH= uv run python -m load.report <folder>` | Nothing new. It shows the median of the rounds, with the lowest and the highest in parentheses |

The settings run in another order in each round, so that a Mac that gets warmer does not always slow down the same one.

## Test a model version

One command asks a model version 50 questions that are held back for this, and answers `approved` or `refused` with the reasons. It talks to the relay, or to another server with the same `/v1/chat/completions`. Run everything from the repository root. The steps assume the same about your shell as those for the gateway.

1. Start a model server. For the real model, follow [Run the model on a Mac](#run-the-model-on-a-mac). To see the test without a model, start this fake, which gives the right answers:

   ```
   PYTHONPATH= uv run uvicorn --factory tests.fake_candidate:create_app --port 8002
   ```

2. In another terminal, set the server's key, and run the test with the address, the model's name, the version and a new file for the report:

   ```
   export QUALITY_MODEL_KEY=made-up-key
   PYTHONPATH= uv run python -m local_llm_platform.quality http://127.0.0.1:8002 right made-up-version right.json
   ```

   For the real model, use the terminal that has `RELAY_KEY`, and set `QUALITY_MODEL_KEY=$RELAY_KEY`. The address is `http://127.0.0.1:8100`, the name is `mlx-community/Qwen3-4B-Instruct-2507-4bit`, and the version is its revision.

3. To see a version that is refused, use `wrong`, `empty`, `unfinished`, `failing` or `broken` as the name with the fake, and another file for the report.

| Exit code | What it means |
| --- | --- |
| 0 | Approved |
| 1 | Refused. The output and the report have the reasons |
| 2 | The test did not start: an argument or the key is missing or not valid, or the report cannot be made, such as when the file exists |
| 3 | The test ended, but the report could not be saved, such as on a full disk. The output has the result |

The questions, and the rule for how many have to be right, are in `src/local_llm_platform/quality/questions.json`. [decisions.md](decisions.md#50-held-back-questions-decide-if-a-model-version-is-approved) says why. The questions are asked one at a time, with temperature 0 and at most 512 tokens per answer. A good answer has status 200 and exactly one choice, with a text and the finish reason `stop` or `length`. An empty text, or one that was cut off with `length`, counts as not right. At anything else, or when no answer is complete within 60 seconds, the test stops and the version is refused.

The report is a JSON file with the result, the reasons, the model, the version, the commit of this repository, the start time, the settings and every answer. The commit ends with `-dirty` when a tracked file has changed since. The version is what you wrote. The test does not check it. If the server repeats the key in an answer, the output and the report have `[key]` in its place.

A command that is stopped before it has a result leaves an empty report. That version is not approved. After exit code 3, the file of the report is empty or not whole.

## Release a model version

A release request in git takes a pinned version to all the chats by itself, or stops with a reason. The release controller in the cluster does the work, one request at a time. The requests are under `controller.requests` in [chart/values.yaml](../chart/values.yaml):

```yaml
controller:
  requests:
    "1":
      version: qwen3-4b-2507-4bit-2
      failed: {most_percent: 2, most_above_others_percent: 2}
      first_text: {after_seconds: 2, most_percent: 5, most_above_others_percent: 5}
      total: {after_seconds: 30, most_percent: 5, most_above_others_percent: 5}
      chats_per_step: 100
      step_seconds: 120
      last_step_seconds: 600
      longest_step_seconds: 1800
      start_seconds: 600
      missing_seconds: 60
```

| Setting | Meaning |
| --- | --- |
| `version` | A name in [versions.json](../src/local_llm_platform/releases/versions.json) |
| `failed` | The largest share of the chats that may fail or time out. A stream that breaks after it started has failed, and so has an answer with status 200 that is not whole. A chat that the client leaves, and a request that the model refuses with 400, count for no version |
| `first_text` | The largest share of the complete streamed answers that may take over `after_seconds` to show text |
| `total` | The largest share of the complete answers that may take over `after_seconds` |
| `most_above_others_percent` | How many percentage points worse than the active version the candidate may be |
| `chats_per_step` | The least number of streamed answers from each version in a step. At least 100 |
| `step_seconds`, `last_step_seconds` | The shortest time for a step, and for the last one. The previous version stays warm through the last one |
| `longest_step_seconds` | A step that is not done after this time stops the release. It has to be longer than `step_seconds`, and leave room after `last_step_seconds` for ten answers that each take `after_seconds` under `total` |
| `start_seconds` | How long it may take until both versions answer |
| `missing_seconds` | How long the measurements may be missing, or the candidate down, before the release is stopped. A candidate that is down and fails more chats than `failed` allows is stopped sooner. A restart of the controller does not start the time again |

`after_seconds` is one of the times that [the gateway's metrics](#metrics) count at, such as 0.5, 1, 2, 5, 10, 20, 30 or 60. The chart refuses a request with something missing or misspelled.

| Step | What happens | `phase` in the table `release` |
| --- | --- | --- |
| 1 | The active version is measured alone. The result is the saved baseline | `steady` |
| 2 | The supervisor on the Mac starts the candidate, and both versions answer a question | `starting` |
| 3 | The candidate takes [the quality test](#test-a-model-version) | `testing` |
| 4, 5 | It gets 10% and then 50% of the chats. It is compared with the active version during the same step, and with the baseline | `shifting` |
| 6 | It gets 100%. The previous version answers ten fixed questions for the comparison, because no users reach it | `shifting` |
| End | The candidate becomes the active version, and the supervisor stops the previous one when its answers have ended | `steady` |

A stop at any step sends all chats back to the active version, and [the alert `ReleaseStopped`](#see-the-measurements) goes off:

| `reason` | What happened |
| --- | --- |
| `failed`, `slow_first_text`, `slow_total` | A limit was broken. The controller does not wait for 100 chats when that many bad ones would already break it |
| `wrong_answers` | The quality test refused the version. If the test broke off, it has no number of right answers, and the dashboard still shows the version's last whole test. An older controller saved a number for such a test too, and the dashboard shows that number until the version's next whole test |
| `not_ready` | A version did not answer in time, or the candidate was down |
| `too_few_chats` | A step did not get enough chats in time |
| `measurements_missing` | Prometheus or a gateway did not answer, a gateway's measurements were old or not whole, or the previous version did not answer the fixed questions in time |
| `request_not_possible` | The version is active already or is not pinned |
| `changed_by_hand` | Somebody else changed the candidate or its share in the table `release` |

To see how the requests went:

```
kubectl --namespace local-llm-platform exec postgres-0 -- psql --username=postgres --command "SELECT number, request ->> 'version' AS version, result, reason, detail, right_answers, taken_at, ended_at FROM release_requests ORDER BY number"
kubectl --namespace local-llm-platform logs deployment/release-controller
```

- Give each request a new number, and never change or reuse one. The controller keeps its own copy when it takes a request, so a later change in git has no effect. It never tries a stopped request again. To try the version once more, add a new number.
- [A replay](#replay-a-release) takes the next number of the same series. If a request in git has a number that another request has used, the controller never starts it. It says so in its log, once each time that it is started. The first command above shows the used numbers.
- The waiting request with the lowest number goes first.
- Requests that are in git when the cluster is new are marked `skipped`. The first version in `versions.json` is active then.
- The controller can be stopped at any time. The next one reads the step from the database and goes on. A quality test that was going on starts from the beginning. The same happens when the controller loses the database.
- To end a release by hand, take the candidate away as under [Two versions at once](#two-versions-at-once). In step 1 there is no candidate yet, so that changes nothing and the release goes on. While a candidate that was set by hand is there, no request starts.

### Replay a release

One command runs a whole release in your own cluster. It gives the controller a new request, and three users ask the same questions in the same order each time. You need [the cluster and the supervisor](#run-the-platform-in-a-cluster-on-a-mac), and `RELAY_KEY` and `SUPERVISOR_KEY` in the terminal. It changes nothing in git.

1. Download the version to release, another quantization of the same model, 2.3 GB:

   ```
   PYTHONPATH= HF_HUB_CACHE=$HOME/.cache/huggingface/hub HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_TELEMETRY=1 trials/vllm/.venv/bin/hf download mlx-community/Qwen3-4B-Instruct-2507-4bit-DWQ-2510 --revision c073725c8ac051eabad9d64f4dcd3019d1072559
   ```

2. See a release that is stopped. Most answers take longer than 0.1 seconds, so the version breaks this limit when it has 10% of the chats:

   ```
   PYTHONPATH= uv run python scripts/replay.py --total-seconds 0.1 qwen3-4b-2507-4bit-dwq-1
   ```

3. See the same version go to 100%:

   ```
   PYTHONPATH= uv run python scripts/replay.py qwen3-4b-2507-4bit-dwq-1
   ```

The command looks every 2 seconds, prints each new step it sees, and ends with the result and how many whole answers and errors the users got. It exits with 0 only when the version is released. The version is active then, so replay another one next, such as `qwen3-4b-2507-4bit-1`. If you gave options to `scripts/cluster.sh start`, write them last. If a release is running, or the controller has not started a request yet, the command names it and stops before it changes anything. Start it again when that release has ended. It does the same when there is a [candidate that was set by hand](#two-versions-at-once), because no release starts while it is there. The questions begin when the controller has started this release. If it starts another request with the same number, or the command does not see this one start within 120 seconds, the command says so and asks nothing. It also stops when another replay is running on the same computer.

If `kubectl` or `scripts/cluster.sh` fails, or the gateway does not list its model, the command ends with the cause. If the release may have started and the command has not seen its result, it also says so. The controller runs a started release to its end without the command. A gateway that goes away later gives errors in the count, and the command follows the release to its end.

Ctrl-C, SIGTERM or a closed terminal ends the questions, also while the cluster does not answer the command. It then revokes the temporary key and puts the limits of its team back. Each run makes a team of its own, `replay-` and eight random characters. Ctrl-C and SIGTERM also show the totals so far. The controller then stops the release when a step has had too few chats for 10 minutes. After `kill -9` the key still works and the limits of its team stay raised. Take both back with the key id and the team that the command printed:

```
kubectl --namespace local-llm-platform exec deployment/gateway -- python -m local_llm_platform.keys revoke <key id>
kubectl --namespace local-llm-platform exec deployment/gateway -- python -m local_llm_platform.keys limit <team> --requests-per-minute 60 --tokens-per-day 100000 --concurrent-requests 3
```

## What a merge publishes

After a merge to `main`, GitHub Actions runs `verify` and `integration`. When both have passed, the workflow `image` builds the gateway's image for ARM64, scans it and publishes it as `ghcr.io/<owner>/<repository>/gateway`. Then it writes two things to the branch `deploy`:

| Path | What it is |
| --- | --- |
| `chart/` | The chart from that commit |
| `image.yaml` | The value `gateway.image` for the chart, with the commit and the digest of the image |

A pull request builds and scans the image but does not publish it. [decisions.md](decisions.md) says which findings stop a release, and what happens when two merges come close together. A cluster on a Mac can [follow `deploy`](#roll-out-what-is-merged).
