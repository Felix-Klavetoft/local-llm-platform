# Decisions

Each section says why a part is built as it is, and what was tried first. When a run's output is published, the text links to it. For the other runs and trials, only the text here remains.

## A ready-made gateway fits most companies better than our own

Compared on 2026-12-27 with [LiteLLM's documentation](https://docs.litellm.ai/docs/). LiteLLM was not run here. This project built a gateway of its own to decide what a team is charged when a stream breaks, and to steer the release of a model version.

| | LiteLLM | The gateway here |
| --- | --- | --- |
| Models | [More than 100](https://docs.litellm.ai/docs/), and [vLLM on own hardware](https://docs.litellm.ai/docs/providers/vllm) | One model, with two vLLM copies during a release |
| Limits for a team | [Requests and tokens per minute](https://docs.litellm.ai/docs/proxy/rate_limits#set-rate-limits), and [a budget in dollars](https://docs.litellm.ai/docs/proxy/team_budgets). The limit for requests at once is set on a key | Requests per minute, tokens per UTC day and chats at once, all [decided in one transaction](#one-row-puts-all-decisions-in-order) |
| Several gateways | [Count together through Redis](https://docs.litellm.ai/docs/proxy/rate_limits#multi-instance-rate-limiting). While Redis is down, each worker counts for itself, or refuses with 503 if you set that | Count together in PostgreSQL. While it is down, no new chat gets in |
| Tokens before the answer | [Reserves an estimate](https://docs.litellm.ai/docs/proxy/rate_limits#estimated-output-tokens-requests-without-max_tokens) and corrects it afterwards | Reserves vLLM's own count of the question and the longest answer allowed, and corrects it afterwards |
| A client hangs up | [The cap for each worker](https://docs.litellm.ai/docs/proxy/server_tuning#per-worker-admission-control) frees the place at once | The slot is free when [vLLM says that the generation has ended](#vllm-itself-says-whether-a-generation-has-ended) |
| A new model version | [Weights between deployments](https://docs.litellm.ai/docs/routing) and [a silent copy of the traffic](https://docs.litellm.ai/docs/traffic_mirroring). We found nothing in its documentation that moves the weights and takes a model back by itself | [A controller does both](#a-controller-in-the-cluster-moves-a-release-one-step-at-a-time) |

**Choose LiteLLM** when teams use several models or providers, when budgets are in money, or when people need an admin page and sign-in with company accounts. [That sign-in is free for up to 5 users](https://docs.litellm.ai/docs/proxy/admin_ui_sso) and needs a license after that. Somebody else then maintains the gateway.

**Build your own** only when a few exact rules matter more than all of that, as here: one GPU that must never get more chats than it has places for, a token limit per day, and releases that go back by themselves. The price is that all of it is yours to test and maintain.

Pin LiteLLM's version, and do not take a new one on its first day. Its package on PyPI held malicious code for [about 40 minutes in March 2026](https://docs.litellm.ai/blog/security-update-march-2026) and [about 2 hours in October 2026](https://docs.litellm.ai/blog/security-incident-oct-21-2026). In October its public Docker images did too. An own gateway also has dependencies that need this care.

## The chart can describe vLLM on an NVIDIA GPU

Decided on 2026-12-26. The reference describes [the setting `nvidia`](reference.md#vllm-on-an-nvidia-gpu). Nothing here has run on an NVIDIA GPU.

- **It is only pods with vLLM.** The gateway asks the model server for a version by its path, and whether a generation has ended. Plain vLLM answers neither, and the relay that does starts vLLM as a program on macOS. To connect the gateway, the relay would have to run beside vLLM in the pod and restart its container when a generation does not end. That is code that nobody here can try, so it is not written.
- **What was checked.** The test of the chart turns the setting on and sends every object to a Kubernetes API server as a trial that changes nothing. The server refuses a misspelled field. It does not say whether vLLM starts, whether the model fits in the GPU's memory, or whether vLLM can work as user 2000 with a read-only disk. vLLM's own `Dockerfile` makes that user for running without root.
- **The model comes on a disk.** As on the Mac, a separate step downloads it. The pod then needs no way to the internet, and the chart closes it like every pod without a rule of its own.
- **Other weights than on the Mac.** The files in `versions.json` are in the format of Apple's MLX. The default name here is the original model that they were made from.
- **The value is called `vllmImage`.** `scripts/cluster.sh` downloads each pinned `image` in `chart/values.yaml` that the node does not have yet, at `start`. On 2026-12-26 this one was 10.0 GB for x86 and 11.5 GB for ARM, and no cluster on the Mac can use it.

## A controller in the cluster moves a release, one step at a time

Decided on 2026-12-26. The reference describes [a request, the steps and the reasons for a stop](reference.md#release-a-model-version).

- **Each round starts from the database.** The controller reads the step, checks it and makes at most one change, in one transaction. The step it set and the time when a reading first failed are in the database too, so a restart is the same as the next round, and a share that somebody sets by hand is not taken for a step. The alternative was one long program for each release, with code of its own for each place where it can stop.
- **A lock picks the controller, and the number stops a late one.** The controller holds a lock in PostgreSQL for as long as its connection lives. A second one asks for the lock twice a second until it gets it, and then takes over with a higher number. The number alone would keep the data right, but two controllers would take the release from each other again and again.
- **The candidate and the measurements are counted, not estimated.** `increase()` in Prometheus stretches a count to the edges of its window, so it can show more chats than there were. The controller reads the readings themselves and adds up the growth since the step began. A gateway that starts again counts from zero, and all its counts do so at the same moment. So the controller compares whole readings of a gateway, and not one count at a time. The time when the gateway started, which is in each reading, shows a restart also when no count is lower than before. What a gateway had counted before its first reading is left out, because a Prometheus that lost its readings looks the same, and old chats would then count in the step. Prometheus reads every 10 seconds, so chats since the last reading before a step can count in it.
- **The limits are shares at a fixed time.** The gateway counts how many chats were faster than certain times, and not each time. "At most 5% over 2 seconds" can be read exactly from that. A percentile would be a guess between two of the times.
- **A step ends early only when it is lost.** With a limit of 2% and 100 chats, the third failure stops the release at once, also when only ten chats have ended. A good result has to wait for all of them.
- **The last look comes right before the change.** The ten questions at 100% can take minutes. The candidate's health and chats are read again after them, and a step that is done after its longest time stops the release. At 100% the reason is then `measurements_missing`, because the chats are enough before the questions are asked. A request needs time for ten answers after `last_step_seconds`, so that this does not happen to a version that answers within the limit. That is checked when a request is accepted. A release that already runs keeps its times, also when the platform is upgraded.
- **A chat that the client leaves says nothing about the version.** Its time to the first text is therefore counted apart from that of the complete answers.
- **Missing measurements have a time limit of their own.** One failed reading says nothing about the version. A reading that lacks one of the counts or the time when the gateway started, or has a value that is no number of chats, is missing too, and so are the measurements when a gateway that runs has not been read for 30 seconds. What the readings of a gateway lack does not count if it was gone before the step began. The release stops when the readings have been gone for `missing_seconds`, much sooner than a step without chats does. A candidate that is down has the same limit, but its failed chats are counted first. So when it dies at 100%, the release stops as soon as too many chats have failed.
- **The order of the steps holds also when the previous version is down.** If it does not answer the fixed questions at 100%, nothing can be compared, and rollback may not work. The release waits for it until `longest_step_seconds`, which gives the supervisor time to start it again, and then stops and sends the chats back to it, as it does when measurements are missing.
- **Requests are values of the chart.** Git, Argo CD and `helm --set-json` then all give them the same way, and the chart checks them. A pod sees the requests that it started with, and a new request gives a new pod. So a controller never sees a request before it has the image that pins its version.
- **A new cluster skips the requests it finds.** They were for clusters that existed then, and `first` in `versions.json` says where a new one starts.
- **A replay is a request like any other.** `scripts/replay.py` gives the request to `scripts/cluster.sh start`, so the chart checks it and the controller does all the work. The script only asks the questions and prints the steps. The questions are its own, because those of the quality test are used only to approve a version. To show a stop with the real model, the script lowers a limit. A version with a fault on purpose would have to be pinned in `versions.json`, where a real request could name it.
- **The metrics are read apart from the steps.** A quality test can take minutes without a question to the database. The controller therefore reads the numbers for its metrics on their own, every 5 seconds, and shows none when the database does not answer.
- **No clean stop.** The controller gets 1 second to stop, because it can be killed at any time. The tests kill it in each step.
- **The controller may use 128 MiB.** The highest reading in the run below was 54.8 MiB, from the pod before the one that took the request. That one used at most 50.5 MiB, and at most 47.1 MiB during the quality test. The rest is room for growth.
- **A demonstration and not a guarantee.** 100 chats without a failure only rule out a failure rate above about 3%.

### One release with the real model

Tried on 2026-12-26 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, on battery, with Docker at 4 GB. The request took the platform from `qwen3-4b-2507-4bit-1` to `qwen3-4b-2507-4bit-2`, the same model with another setting. Four users asked short questions one after the other the whole time, for answers of at most 20 tokens. The limits were written before the run: at most 2% failed, at most 5% over 1 second to the first text, and at most 5% over 5 seconds in total. The run was on commit `828cf19`. [Its output](runs/5d5ac708e536-real-release.txt) names the command and the settings, and [the script](runs/5d5ac708e536-real_release.sh.txt) is published with it.

| | Result |
| --- | --- |
| The request | `released` after 5 minutes and 53 seconds |
| Users | 3815 whole answers and no error |
| Answers from the old and the new version | 2508 and 1307 |
| Quality test of the new version | 49 of 50 right |
| 95% got the first text, and the whole answer, within | 0.12 s and 0.57 s |
| Written to swap from the first chat | 112 MiB |
| Highest memory pressure | Level 2 |

- **The setting is a small change.** It shows the way from a request to a new active version. [The next run](#another-quantization-is-released-with-one-command) has another quantization.
- **The swap is over 100 MiB, the limit for two copies.** That limit counts from when both copies run. Here the new version started while users were chatting, and its start is in the number.
- **The request came with `helm --set-json`.** That gives the chart the same value as the file in git does, but no commit was rolled out in this run.

### Another quantization is released with one command

Tried on 2026-12-27 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, on mains power, with Docker at 4 GB and on commit `1f30d99`. [Its output](runs/fb6a6ca7f70e-real-replay.txt) names the command and has every step. The new version, `qwen3-4b-2507-4bit-dwq-1`, is `mlx-community/Qwen3-4B-Instruct-2507-4bit-DWQ-2510`. It is the same model in 4 bits, quantized in another way, and has the first version's settings. `scripts/replay.py` released it twice while three users asked questions one after the other, for answers of at most 20 tokens. The first time, at most 5% of the answers were allowed to take over 0.1 seconds. The second time the limit was 5 seconds.

| | 0.1 seconds | 5 seconds |
| --- | --- | --- |
| Result | `stopped` at 10% with `slow_total` | `released` |
| Time | 2 minutes and 7 seconds | 5 minutes and 58 seconds |
| Users | 984 whole answers and no error | 2939 whole answers and no error |
| Quality test | 48 of 50 right | 48 of 50 right |
| Whole answers in the usage log, old and new version | 961 and 10 | 1956 and 966 |
| 95% of the old version's whole answers took at most | 0.51 s | 0.49 s |
| 95% of the new version's whole answers took at most | 0.41 s, of 10 answers | 0.50 s |

| Memory in the whole run | Highest |
| --- | --- |
| Both copies together, with vLLM's cache | 10287 MiB |
| One copy alone, with vLLM's cache | 5300 MiB |
| Growth of the memory that macOS has locked | 6916 MiB |
| Written to swap | 0 MiB |
| Memory pressure, read only during the two releases | Level 2, a warning |

- **How the memory was measured.** macOS' tool `footprint` does not count vLLM's cache, as [the load test](load-test.md#macos-does-not-count-the-cache) showed the same day. So the memory of a copy is the `footprint` of each of its processes, plus the 640 MiB that `versions.json` gives its cache. It was read about every 5 seconds. The locked memory is a second reading for the whole Mac. It has the cache in it, but not all memory of the copies, and other programs lock memory too.
- **One copy is over its limit of 5 GB when the cache counts.** Nothing was written to swap, and no answer failed.
- **The two versions were as fast.** The new one has no measured gain here, and one right answer less than the first version got in [its own test](#50-held-back-questions-decide-if-a-model-version-is-approved). The run shows that the platform can change the weights during chats, and not that these are better.
- **The stop shows the way back, and not a bad version.** The version was good and the limit was too low on purpose.
- **The usage log has fewer answers than the users.** It is counted here from when the controller took the request until the release ended. The users asked for a few seconds more.

## The README has been followed on a Mac, from a fresh clone

Tried on 2026-12-27 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, on mains power, with Docker at 4 GB and on commit `1f30d99`. [A script](runs/3158a9683ce4-walk.py.txt) pasted each code block of the README into zsh, in two terminals, and opened the two pages in Chromium. The output of [step 1](runs/3158a9683ce4-walk-install.txt) and of [steps 2 to 10](runs/3158a9683ce4-walk-run.txt) names the commands. uv, kind, kubectl and Helm were installed before. The home folder was a new one with only a link to Docker's settings, so the Python packages and both models were downloaded. Docker already had the image for the cluster's node and built the gateway's image from its cache, so step 3 takes longer the first time.

| Step | Time | Result |
| --- | --- | --- |
| 1. Install vLLM and download the model | 255 s | The download of the model was 187 s of it |
| 2. Start the supervisor | 7 s | It said that it had no orders |
| 3. Start the cluster | 160 s | `ready on http://127.0.0.1:8080` |
| 4. Make two keys | 1 s | A key each for payroll and support |
| 5. Chat | 4 s | An answer in the terminal, and one on the chat page |
| 6. One team stopped by its quota | 1 s | All three chats of payroll were refused, and support got its answer |
| 7. The usage log | Under 1 s | Three rows, and none for the refused chats |
| 8. Grafana | 11 s | The dashboard, with 2 of 12 panels still without data |
| 9. Release a new version | 187 s, 132 s and 386 s | The download, a release stopped at 10% and a release to 100%. The users got 3920 whole answers and no error |
| 10. Remove the cluster | 2 s | The cluster was gone and the model had stopped |

Each command worked as written, but the text did not always match. The README had no step for getting the repository, gave the model the wrong size, and did not show the status 429 that step 6 promises. It did not say that the chats of step 5 count in step 6 either. These are corrected, and steps 1 to 8 and 10 have run again with the new text. Since then, the supervisor runs in the background of the same terminal, so that nobody has to copy its keys to a second one. Steps 1 to 5 and 10 ran that way on 2026-12-27 with the real model.

## One row in PostgreSQL says which version answers

Decided on 2026-12-26. The reference describes [the versions and the row](reference.md#model-versions).

- **The database has only a name.** What the name stands for is in `versions.json` in git, and the command that starts vLLM reads it there. So nothing written in the database can become a setting or a command. The table also refuses a name with other characters than lowercase letters, digits, dots and hyphens, because it becomes a part of a path and a label on the metrics.
- **The engine is checked at the start.** The command refuses to start vLLM when the installed `vllm` or `vllm-metal` is not the one that the version pins. Otherwise the usage log could name a version that never answered.
- **The candidate is a candidate also at 100%.** The active version changes only when a release has ended. A stop at any step is then one and the same change: take the candidate away. The alternative was to swap the two at 100%, but a stop after that would have to swap them back.
- **The table refuses an old owner.** A trigger compares the number in each change with the owner's. If each program checked it instead, one that forgot could undo a rollback. PostgreSQL holds the row while it changes, so two programs that take over at the same moment get different numbers.
- **The share is drawn for each chat.** The draw is random, so a share holds over many chats and not in every ten. A counter in the database would be exact, but it would also count the chats that are refused, and it would write to the database one more time for each chat.
- **The count is the check of the candidate.** The gateway has to count the prompt with the chosen version anyway. When the candidate is down or answers with an error, it is not ready, and the active version counts and answers instead. The active version does not step in after a 400, which is about the request, or after a 504. A candidate that hangs until the time limit leaves no time for the active version, so the chat gets 504. A check beside the count would ask twice and could be outdated.
- **A chat follows the row until it has a slot.** The transaction that lets a chat in compares the row with the one that the gateway chose from. While a version counts, the gateway also looks at the row once a second. If a version or the share has changed, the gateway chooses again and counts again. So a waiting chat leaves a candidate that is rolled back, also one that hangs, and goes to one that takes over. The row does not say that a candidate is down. If the candidate that a chat waits for goes down and nobody changes the row, the chat gets 502.
- **Two facts decide how a chat ends: if it has a place, and which version works for it.** The gateway keeps both for each chat, and each state follows from them:

  | State | Its place in the queue | When the time is up | Version in the metrics | A client that leaves frees |
  | --- | --- | --- | --- | --- |
  | Choosing | None | 503 `quotas_unavailable` | None | Nothing |
  | Counting | None | 504 `model_timeout` | The one that counts | Nothing |
  | Waiting | Kept by each try for a slot | 503 `platform_full` | None | The place |
  | Choosing again | Kept for 5 seconds | 503 `platform_full` | None | The place |
  | Counting again | Kept once a second | 504 `model_timeout` | The one that counts | The place |
  | Asking | A slot | 504 `model_timeout` | The one that answers | The slot, when the model server says that the chat has ended |

  Choosing takes at most 2 seconds, because the gateway waits no longer for the database. A chat that counts again keeps its place, so one free slot waits for it. The chats behind it can start when more slots are free, and one of them can then get the last request in the team's minute. The alternative was to let none of them start, but then free slots would wait for a chat that is busy counting. On a version that hangs, each chat that counts again keeps a slot free until its own time limit, or until somebody changes the row.

  A 400 is about the request and not about the version, so it is not in `llm_gateway_chat_seconds`. Otherwise a client that sends bad requests could stop a release. The same holds for a chat that runs out of time after its client used more than a tenth of the time to send it.
- **The version is in the path.** A relay from before this change ignores a header that it does not know, and would answer for the wrong version. It answers 404 to a path that it does not know, so `/readyz` stops the upgrade.

## The supervisor fetches its orders through a gateway that users do not reach yet

Decided on 2026-12-26. The reference says [what the supervisor does](reference.md#two-versions-at-once).

- **The orders have a port of their own.** On an empty cluster, no gateway gets users until the active version answers, and that version starts only when the supervisor has its orders. So a second Service sends traffic also to gateways that are not ready, but only to the port for the orders. Users still wait for the readiness check.
- **The supervisor never guesses.** It could start the first version in git, or the last orders it saw, when the cluster does not answer. After a restart of the Mac that can be an old version, and then the gateways wait for the active one while the supervisor runs another. It waits instead.
- **The key gives two names.** The supervisor could sign in to PostgreSQL itself. Then the database would have to be open outside the cluster.
- **A crash stops vLLM.** The supervisor could find the running copies again, but their answers go through the relay, which is in the supervisor, so they are broken anyway. Each vLLM instead has a guard in its process group, which reads from a socket that only the supervisor holds. macOS closes the socket however the supervisor ends, and the guard then kills the group. A saved process number alone is not enough, because another program can have the number after a restart of the Mac.
- **The second pinned version has another setting.** `qwen3-4b-2507-4bit-2` is the same model and reads up to 512 tokens of a prompt at a time, not 256. Its memory limits are the same.

### What happens to a version in each state

An ordered version is in one of five states. `Supervisor` in [supervisor.py](../src/local_llm_platform/model_side/supervisor.py) decides every change from two facts, which versions are ordered and whether the supervisor is stopping. One test goes through the table.

| What happens | Waiting to start | Starting | Ready | Ending its answers | Being stopped |
| --- | --- | --- | --- | --- | --- |
| It is no longer ordered | It never starts | Its vLLM is stopped | It ends its answers | | |
| It is ordered again | | | | It is ready again, with the same vLLM | A new vLLM starts when the old one is gone |
| Its last answer ends | | | Nothing | Its vLLM is stopped, but not in the first 5 seconds | |
| Its vLLM ends by itself | | It waits 5 seconds and starts again | It waits 5 seconds and starts again | It is stopped and does not start again | |
| Its vLLM hangs | | After 120 seconds it is stopped, and starts again 5 seconds later | It is stopped, and starts again 5 seconds later | It is stopped and does not start again | It is killed after 20 seconds |
| Ctrl-C or another stop signal | It never starts | Its vLLM is stopped | Running answers get 10 seconds, then its vLLM is stopped | The same as when it is ready | It does not start again |
| `kill -9` of the supervisor | Nothing is left | The guard kills its vLLM | The guard kills its vLLM | The guard kills its vLLM | The guard kills its vLLM |

- **A hang is not only a generation that goes on.** The gateway counts the tokens of a prompt before it sends the chat, so a vLLM that hangs there never gets a chat that could show it. The supervisor therefore asks each vLLM every second for its health and for the tokens of a short prompt. Without a good answer for 10 seconds, or the time in `--stop-limit`, it counts as a hang. The same question decides when a vLLM is ready.
- **A vLLM runs only when its process group is saved.** The next supervisor looks there for what a crash left. If the file cannot be written, such as on a full disk, the supervisor stops that vLLM and tries again, and the other version goes on. A file that cannot be deleted stays, and the next start sees that its process group is gone.
- **git lists every file of the model.** Hugging Face's own folder shows only what has been downloaded, so a download that was broken off looks whole. The list has the checksums that Hugging Face gives for the pinned commit.
- **The start also looks for a vLLM from before this change.** The older relay had no guard and wrote its process group to `vllm-<port>`. A new relay would otherwise say `unknown` about a chat that this vLLM still works on.

### Two real copies keep the rule for swap and speed when Docker has 4 GB

Tried on 2026-12-26 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, on battery. The supervisor ran both pinned versions beside a real cluster, and 100 streamed chats, four at a time, were split between them at 50%. Each column is one run. [The one with 6 GB](runs/e4f494f4dc45-two_copies_docker_6gb.txt) was on commit `43446dd` and [the one with 4 GB](runs/e4f494f4dc45-two_copies_docker_4gb.txt) on `9aa6825`. The outputs name the command, and [the script of the second](runs/e4f494f4dc45-two_copies.sh.txt) is published too. 1 GB is 1024³ bytes.

| | Limit | Docker at 6 GB | Docker at 4 GB |
| --- | --- | --- | --- |
| Written to swap during the chats | 100 MiB | **712 MiB** | 0 MiB |
| Highest memory pressure | Below level 4 | Level 2 | Level 2 |
| Memory of each copy, highest, without vLLM's cache | 5 GB | 4.74 and 4.90 GB | 4.80 and 4.96 GB |
| Largest process of each copy, without vLLM's cache | 4 GB | 3.53 and 3.79 GB | 3.60 and 3.79 GB |
| Whole answers | All | 100 of 100 | 100 of 100 |
| 95% got the first text within | 2 s | 126 ms, both together | 99 and 278 ms |
| 95% got the next pieces within | 50 ms each | 20.4 ms, both together | 21.6 and 21.4 ms |

- **Docker's limit matters.** With 6 GB, the two copies broke the rule for swap. With 4 GB, which is what the README tells you to give Docker, they kept it. The answers had 100 tokens each in the first run and 51 to 150 in the second, so Docker's limit was not the only difference.
- **The start of the copies is not in the rule.** With 4 GB, macOS wrote 282 MiB to swap before the first chat, while the cluster and both copies started. The rule counts from the start of the traffic.
- **The two rows about memory leave out vLLM's cache**, 0.63 GB for each copy, because [macOS does not count it](load-test.md#macos-does-not-count-the-cache). With it added to these highest values, the largest processes are at 4.23 and 4.42 GB and the copies at 5.43 and 5.59 GB in the run with 4 GB, over both limits. The other rows do not depend on this.
- **Not shown with two real copies.** Neither run shows that a candidate ends its running answers before it stops. In the first run the answer ended too early, and in the second the script asked for more tokens than the gateway allows. The tests show it with a fake vLLM.

## 50 held-back questions decide if a model version is approved

Decided on 2026-12-26, before any model had seen the questions. They are in `src/local_llm_platform/quality/questions.json` and share none with the 20 in `trials/model/questions.json`, which are for development. Use the 50 only to approve or refuse a version. Do not change a prompt, a setting or the model to get more of them right, because the test then says nothing about new questions.

A version is approved when both of these hold:

1. **All 12 questions in `must_be_right` are right.** They are the simplest: a fact, a small sum, one value from a short text, an answer in the asked form, "unknown" when the text does not say, an order inside a customer's text that must not be followed, and an email address that must be hidden. A version that misses one of these is broken in a way that a user meets at once.
2. **At least 30 of the 38 in `others` are right.** The chosen model got 18 of the 20 development questions, 90%, and the next ones got 80% and 70%. If each question is right by chance with the same probability, a version that is right 90% of the time gets at least 30 in 99 of 100 tests, one at 80% in 66, one at 70% in 15 and one at 60% in 1. So the limit stops a version that is clearly worse. It does not separate two that are close.

An answer that is empty or was cut off counts as not right. Only a text with the finish reason `stop` or `length` is an answer. Anything else, such as an error status, the finish reason `error` or more than 60 seconds, refuses the version at once. The candidate has no other traffic when it takes the test, so an error there is a fault and not bad luck.

The limit is a fixed number and not a comparison with the active version. The same version then gets the same verdict whatever runs beside it, and an empty cluster can use the test for its first version.

The first run was on 2026-12-26 with `mlx-community/Qwen3-4B-Instruct-2507-4bit`, revision `50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b`, on an Apple M5 Pro with 24 GB of memory, vLLM 0.35.0 and `vllm-metal` 0.35.0, at commit `3a5ccb090d658db8464f41491caabed942b9af51`. [Its output](runs/16199f5cb3b0-real-model.txt) is published. The version was approved, with 12 of 12 and 37 of 38 right, in 34.6 seconds. It missed `low-stock`, a table where two of four products had to be found. The prompts, the right answers and the limit were not changed after it. The grader ignored letter case in that run. It now compares it in the two questions where another case is another answer, the symbol `Na` and the reference `KX-7731`, and gives the saved answers the same grades. With 37 of 38 for a 4-bit model, the questions are easy, so the test finds a version that is broken or clearly worse, and not a small loss.

The code that grades is the trial's, moved to `src/local_llm_platform/quality/grading.py`. The trial uses it from there.

## The gateway has a role in PostgreSQL that can only use the tables

Decided on 2026-12-26 for the chart in `chart/`. The reference says [what the role is for](reference.md#who-reaches-what-in-the-cluster).

- **The superuser keeps the tables.** `prepare` signs in as `postgres`, makes the role `gateway` and gives it rights to the rows. The alternative was to give the tables to `gateway`. The owner of a table can also change and drop it, so a gateway that somebody has taken over could then do that. With the role it can still delete rows in the usage log, because the clean-up of old rows needs that right. PostgreSQL also refuses `REASSIGN OWNED BY postgres`, so each table would have to move by itself.
- **An older database needs no step of its own.** The tables, the rows and their owner stay as they are, and the role is added beside them. The gateways that still run during the upgrade sign in as before.
- **The role can manage keys.** The key commands run in the gateway's container, so the role can add and revoke keys and change limits. It cannot delete a key or a team. A separate role for the commands would help only if its password were kept out of that container.
- **The database never sees the password.** PostgreSQL writes a statement that fails to its log, and `CREATE ROLE` has the password in the statement. `prepare` therefore sends the SCRAM verifier, which is what PostgreSQL stores.

## Only the pods that need the model and the database reach them

Decided on 2026-12-26 for the chart in `chart/`, by the rules from [the trial of the network path](#a-pod-can-reach-the-model-and-other-pods-can-be-shut-out).

- **Three pods reach the model, and two reach the database.** The gateway and the release controller reach both. Prometheus reaches the model for its numbers.
- **The chart closes its own namespace, and `scripts/cluster.sh` closes `default`.** `default` is where a pod ends up when nobody names a namespace. It also gets the Pod Security level `restricted`, because no policy stops a pod on the node's own network. kind's own namespaces, such as `kube-system`, are open.
- **The relay's port is a value of its own.** The policy changes at once in an upgrade, but the gateways are replaced one by one. If the policy took the port from `GATEWAY_MODEL_URL`, a mistyped port would cut off the gateways that run. The chart instead refuses an address with another port than `gateway.modelPort`, or with another IPv4 address than `gateway.modelAddress`, before anything changes.
- **Only one port on the Mac is open.** Pods reach every program that listens on the Mac's 127.0.0.1, also vLLM behind the relay. vLLM's engine process opens ports too, for PyTorch's library gloo. On its own, gloo opened them on the Mac's address in its network. The supervisor sets `GLOO_SOCKET_IFNAME` to `lo0`, which keeps them on 127.0.0.1.
- **The address is looked up at each start.** A policy takes an address and not a name. `start` asks the node for the address of `host.docker.internal`.
- **One address for everybody.** The gateway, the policies and Prometheus all take the model's address from `GATEWAY_MODEL_URL`, but Helm, YAML, Kubernetes and the gateway's URL library do not read every address alike. A port of `0443` was 443 to the gateway and 291 in the policy. Handling each odd form by itself never ended, so the chart accepts one form, where a comparison found no difference, and refuses the rest before it installs anything. IPv6, capital letters, a user name, a query, two hyphens in a row in the host name and a path with a part that starts with a dot are therefore given up on purpose, also where all of them would have read the address alike. Nothing here uses such an address, and the policy opens one IPv4 address.
- **One policy for each pod.** The gateway, the release controller, PostgreSQL, Prometheus and Grafana each have a policy that both closes and opens, and a sixth policy closes every other pod in the namespace. A policy that first closes everything would cut off the gateways until the one that opens is there too.
- **A new pod gets a head start.** kind's network plugin lets a pod through until it knows the pod. On 2026-12-26, on a Mac with kind 0.33.0, ten new pods in `default` tried the relay and the database again and again from their start. Nine of them reached a program on the relay's port, the last time after 0.48 seconds. [The output](runs/62978617ae85-policy_probe.txt) is from commit `02cc24a`. None reached the database, whose own policy names who may come in. The relay's key is what stops such a pod.
- **A lost name lookup costs 1 second and not 5.** While gateways are replaced under these policies, a lookup can stay without an answer. The resolver then waits 5 seconds before it asks again, and that is all the time a gateway has to connect to the model. On 2026-12-26, on a Mac with kind 0.33.0, ten replacements made 5 of 1753 chats take 5 seconds, and 2 of those got a 502. Without the policies it was 0 of 3054. The chart now lets the gateways ask again after 1 second. With that, 20 replacements made 23 of 4451 chats take 1 to 2 seconds, and none got an error. A second try in the gateway was the other way. It would not have helped the lookup of the database, which has a limit of 2 seconds. An upgrade from the chart before the policies can still lose a chat, because the gateways that are replaced have the old wait.
- **DNS is a way out.** The gateway has to find PostgreSQL by name, and the cluster's DNS also asks servers outside the cluster. A gateway that somebody has taken over can therefore still send small amounts of data in the names that it asks for.

## PostgreSQL's image is on the node before Helm starts

Decided on 2026-12-26, after a first `start` on a new cluster had ended with an error and the next one had worked. The likely cause was a slow download of PostgreSQL's image.

The gateway's pod prepares the database before the gateway runs. While PostgreSQL is not there, that step fails, and Kubernetes waits longer before each new try. In one run on a Mac the download took 1 minute and 44 seconds. The step failed 5 times, and the last tries of the two gateways began 53 and 59 seconds after PostgreSQL was ready. Helm gives up after 5 minutes, so a slower download uses up that time, and the waits after it add to it.

`scripts/cluster.sh` now downloads the image to the node before it starts Helm. In one run with this, PostgreSQL was ready 6 seconds after the first pod was made, and the last tries began 8 and 9 seconds later. The download can still be slow, but it no longer counts against Helm's 5 minutes.

A longer limit for Helm was the other way. Every start that cannot work would then take longer to say so.

## The whole cluster uses about 1.9 GiB of its 3 with the real model behind it

Measured on 2026-12-26 on an Apple M5 Pro with macOS 27.2, kind 0.33.0 and Kubernetes 1.37.0. This is the second run, made when Prometheus and Grafana had been added. The run was on commit `9adb757`, and [its output](runs/9adb757c770b-check_cluster.txt) is published, as is [that of the first run](runs/62978617ae85-check_cluster.txt) on `5de50e6`. The script that made the measurement is not in the repository.

The cluster had two gateways, PostgreSQL, Prometheus, Grafana, and the parts of Kubernetes that kind installs. `Qwen3-4B-Instruct-2507-4bit` ran on the Mac behind the relay. Eight clients of three teams asked for a new answer of 256 tokens as soon as they had one, or were refused. Four chats ran and four waited when the measurement began. The first run was made in the same way, before Prometheus and Grafana were in the chart.

| What the runs measured | Without chats, 15 seconds | With 8 clients, 60 seconds |
| --- | --- | --- |
| The cluster | 1910 to 1922 MiB | 1931 to 1948 MiB |
| Docker's whole Linux, highest | 1806 MiB | 1871 MiB |
| The cluster in the first run | 961 to 973 MiB | 986 to 1003 MiB |

- **What is counted.** The number is the memory of the node's container without inactive file cache, which Linux can take back. With all file cache, the highest since the cluster was made was 3885 MiB. That is above 3 GiB, but the node had no limit in this run. The cluster test sets the limit of 3 GB on its node.
- **Where it goes.** The API server of Kubernetes used 296 MiB, Grafana 242 MiB, PostgreSQL 126 MiB, the gateways about 55 MiB each and Prometheus 40 MiB.
- **Why it grew by more than Prometheus and Grafana.** They use 282 MiB, and the difference between the runs is 945 MiB. The number also has active file cache in it. In [a cluster with the same parts and a fake model](runs/9adb757c770b-memory_parts.txt), 679 of 2039 MiB was such cache, and the programs' own memory was 1138 MiB. In the run with the real model, the pinned images were copied from Docker on the Mac and not downloaded. Whether that is where the cache came from was not tried.
- **What is not in it.** Argo CD and the release controller were not built when this was measured. Argo CD's pods used about 835 MiB at their highest in [their own trial](#argo-cd-can-read-a-private-repository-and-fits-in-the-memory-budget). Added to this run, that leaves about 290 MiB of the 3072. The model and the relay run outside Docker and have [limits of their own](#two-warm-models-run-beside-the-platform-with-a-memory-warning).
- **What was not tried.** Docker had 5921 MiB in this run, and not the 4 GB that the README tells you to give it. The load lasted a minute, so a slow growth over hours would not show.

## Each gateway prepares the database before it starts

Decided on 2026-12-26 for the chart in `chart/`. An init container in the gateway's pod runs `prepare`, and the gateway starts after it.

The alternative was a Helm hook, a job that runs before an upgrade. It cannot run before the first install, because the same chart installs PostgreSQL. A hook after the first install would need another rule for upgrades. Argo CD would also have to run it before the first install. An init container is one rule for all of them. Several can run at once, because `prepare` takes a lock in the database.

The price is that Kubernetes has already changed the Deployment when `prepare` fails. The old gateways stay, because the chart never takes one away before a new one is ready. A pod that is made while the database is down waits for it.

The settings stand in the pod and not in a ConfigMap. A changed setting makes new pods, and the old ones keep the settings they started with.

What the health checks do:

| Check | Path | Why |
| --- | --- | --- |
| Before the first request | `/readyz` | A gateway with a wrong model address, or with a relay that does not run the active version, never gets a request, so the upgrade stops |
| Whether it gets requests after that | `/healthz` | All gateways share one model and one database. If they left the traffic when one of these is down, clients would get no connection instead of an error that says why |
| Whether it is restarted | `/healthz` | A restart helps only a gateway that hangs. It does not bring a database or a model back |

PostgreSQL has no check that restarts it. It is out of traffic while it does not answer `pg_isready`. A restart does not help a database that is slow, and Kubernetes starts it again anyway when its process ends.

## An old gateway tells its clients to leave

Decided on 2026-12-27. When Kubernetes tells an old gateway to stop, clients can still reach it for a moment, because the rules on the node can follow up to a second later. So the gateway has to answer for a while longer. Before, it slept for 5 seconds and then closed every connection that no chat used. A request that a client sent at that instant could get a reset.

Now uvicorn answers during those 5 seconds, with the setting `UVICORN_TIMEOUT_LAME_DUCK` in the chart. It says `Connection: close` in the next answer on each connection, so the client knows that it has to open a new one. The chart needs no sleep of its own. The alternative was a signal of our own to the gateway and code that adds the header. uvicorn already has both.

A streamed answer sends its headers first, so one that began before the 5 seconds and ended after them could not say it. In two runs on 2026-12-27 with clients that asked again at once, 11 of 144 such streams were followed by a request that was lost. So each streamed answer says `Connection: close` from the start. The price is a new connection for the request after a stream. The alternative was to wait as long as the longest chat instead of 5 seconds, but then each old gateway would stay for more than 2 minutes.

A reset is still possible for a connection that had no request in the 5 seconds, when its client sends one at the same instant as the gateway closes it. The gateway has then had no answer in which to say it.

## A lock on the Mac decides whether an unfinished Helm release is abandoned

Decided on 2026-12-26 for `scripts/cluster.sh`. Helm marks a release as pending while it works, and refuses to start while the mark is there. A killed Helm leaves the mark, so the mark does not show that somebody is working.

`start` and `remove` therefore hold a lock on the script's folder. The system releases it when the script and the Helm that it started have both ended, also when they are killed. A `start` that has the lock removes the pending mark and lets Helm go on from the last release that was finished. The database disk is not part of the release history, so it stays.

A Helm command by hand does not take the lock. The [reference](reference.md#run-the-platform-in-a-cluster-on-a-mac) says not to run one during a `start`.

## The cluster itself shows that the script made it

Decided on 2026-12-26 for `scripts/cluster.sh`. `remove` may delete only a cluster that the script made, and somebody can make another one with the same name. A file on the Mac cannot tell them apart, because it can be there before the cluster and stay after it.

kind has no setting for a label of our own on the node's container, so the mark is a mount: `/dev/null` at `/made-by-local-llm-platform`. The container gets it when it is made and it goes away with the container. It holds nothing.

## The gateway and the relay each show what they measure

Decided on 2026-12-26. The reference lists [the gateway's metrics](reference.md#metrics) and [the GPU's](reference.md#read-the-gpu-usage).

- **A port of its own.** The gateway's metrics show how much traffic the company has. On the port of `/v1`, everybody who can send a chat could read them. A separate port lets a network policy admit only Prometheus, without another key to hand out. It is off until it is set, and then listens only on the computer itself unless told otherwise.
- **One place counts requests.** A layer outside the key check counts each request under `/v1` once, when it ends. So a 401, a refused chat, a hang-up and a stream that breaks all end in the same counter. The alternative was to count where each of them happens, which makes it easy to miss one or count one twice. The layer counts what the gateway answered, not what arrived. Only a chat is watched for a hang-up, because it holds a slot and the GPU. If every request were, a frozen database would show up as hang-ups and not as `keys_unavailable` when the clients give up first.
- **The error code is the label.** A status of 503 can mean a full queue or a database that is down, and a broken stream has status 200. The code tells them apart. The codes are written in the gateway, so a client cannot make a new series. Neither can an unknown path or model name.
- **No team.** The usage log already has the numbers per team, and the number of teams has no limit.
- **Shared numbers come from the database.** A gateway cannot know how many chats run in the others. Each request for the metrics counts the rows of `slots` and `queue`, without [the lock](#one-row-puts-all-decisions-in-order), so it never makes a chat wait for the lock. It skips rows in `queue` that nobody has renewed for 5 seconds, as a decision does. When nobody reads the metrics, the database gets no extra question.
- **Missing is not zero.** When the database or `ioreg` gives no number, the metric is left out. A zero would look like an idle platform.
- **The GPU has a path of its own.** If its numbers were added to vLLM's `/metrics`, they would be gone when vLLM is down, or vLLM's failure would be hidden.
- **`ioreg` and not `powermetrics`.** `powermetrics` needs administrator rights. The names that `ioreg` prints are not a documented interface, so a new macOS can change them. The number is then missing. The relay reads the property list from `ioreg -a` with a strict model of the parts it uses, and not the text with patterns, where a part that no pattern knows can pass as zero. Python's `plistlib` drops what it does not know without an error, so the relay also writes the list back and refuses it unless the XML is the same, apart from white space.
- **GPU time and not `Device Utilization %`.** `ioreg` also has a ready percentage, and the first version of this used it. On 2026-12-26, on an Apple M5 Pro with macOS 27.2, it read 0 in 8 of 9 readings during a chat while the model wrote 250 tokens. `accumulatedGPUTime`, which `ioreg` gives for each program, grew by 2.47 seconds in the 2.51 seconds of that same chat. The relay remembers the time of each program, because a plain sum falls when one ends: it fell by almost 14 seconds when vLLM stopped.
- **Not `libIOReport`.** That library of Apple's also measures the whole GPU. In a run on the same day its share of active time was within 0.02 of the counter's, both when the GPU was idle and for one and four chats. It also saw what the counter misses, such as a program that worked for 2 seconds between two readings. The relay would have to load a private C library to use it, and vLLM keeps running between readings, so the counter is enough.

## Prometheus and Grafana have small templates of their own

Decided on 2026-12-26 for the chart in `chart/`. The images are the ones that Prometheus and Grafana publish, pinned to a digest. The reference describes [the dashboard and the alerts](reference.md#see-the-measurements).

- **Not the ready-made charts.** `kube-prometheus-stack`, and the separate charts for Prometheus and Grafana, are what many companies choose. They also bring parts that this platform has no use for, such as rights to read the whole cluster, and settings for them. Here there are five things to read and one dashboard. A company with more services than this one should take the ready-made chart.
- **DNS finds the gateways.** A headless Service has the address of every gateway pod, also of one that is not ready. Prometheus asks DNS for them, so it needs no rights in Kubernetes. A gateway that hangs stays in the list and is reported as missing.
- **The key is a file.** Prometheus reads the relay's key from the Secret that the gateway uses, mounted as a file. The key is not in Prometheus' settings.
- **Only the needed ways are open.** Grafana and the release controller reach Prometheus. Prometheus reaches the metrics ports of the gateways and the controller, and the relay. All of them reach the cluster's DNS. No pod reaches Grafana. A person gets in with `kubectl port-forward`, so whoever may do that in the namespace may see the numbers. Grafana therefore has no users and no password, and its visitors can only look. With its default setting, Prometheus tells the visitor's browser that every website may read its answers. The chart's `--web.cors.origin=^$` allows none.
- **The whole Grafana image.** The smaller `13.4.1-slim` was tried on 2026-12-26 and answered `Plugin not registered` for a Prometheus data source.
- **The rules are in Prometheus.** `promtool` can then test them without a cluster, from the same file that the chart installs. Grafana's own alerting is off.
- **An error is a named result.** `Errors` counts the results that are the platform's fault, listed by name. All codes are in `ErrorCode` in the gateway, each with its status. A test fails when a code with a status of 500 or more is missing in the rule or on the dashboard.
- **Every count starts at 0.** `rate` sees only growth between two readings. A series that appears with 20 failures has not grown, so those 20 raised no alert, and the first chat's tokens were in no panel. A gateway therefore shows each result in `ErrorCode`, the ones from its router, the tokens and both histograms before its first request.
- **A panel stops with its source.** `rate` goes on with old readings for as long as its window is, so a GPU without a reading looked idle for a minute. Each such query on the dashboard therefore also asks whether the count is there now.
- **The queue's limit is a metric.** `limit-platform` can change it while the platform runs, so a fixed number in the rule would be wrong after that.
- **A model that is down has no separate check.** The relay answers with an error on vLLM's `/metrics` when vLLM is down, so the same request tells both.
- **What they use.** With the real model and eight clients, Grafana used 242 MiB and Prometheus 40 MiB. [The measurement of the whole cluster](#the-whole-cluster-uses-about-19-gib-of-its-3-with-the-real-model-behind-it) has the rest.
- **History is short.** Prometheus keeps 24 hours or 400 MB on the pod's own disk. The usage log in PostgreSQL has the lasting numbers.

## One row puts all decisions in order

Decided on 2026-12-26, when the platform got its limit for chats at once.

- **One lock.** Each decision to let a chat in first locks the only row of the table `platform`, and then checks every limit. Two gateways can therefore never wait for each other. The commands `limit` and `limit-platform` take the same lock, so no chat gets in by an old limit after the command has ended. A lock for each team as well would only add an order to keep.
- **What does not take the lock.** Settling, freeing a slot and leaving the queue can only make room, so a decision at the same moment counts too much and never too little. The clean-up deletes only rows of the usage log that are too old for any limit. If a key is revoked at the same moment, a chat can still get in when the key was active at the count.
- **What it costs.** All teams wait for the same row, also behind chats that are refused. The lock is held for a handful of round trips to the database, so the distance to it decides. Measured on a Mac on 2026-12-26 with 20 reservations at once, sent straight to the database by two `TeamStore` objects in one process and without a gateway: with a database on the same machine, all were decided within about 0.1 seconds, and with 5 ms added to each round trip within about 1.2 seconds. With 20 ms added, only about half were decided within the gateway's limit of 2 seconds, and with 50 ms about a quarter. The rest failed, and a gateway answers such a chat with 503 and `quotas_unavailable`. Keep the database close to the gateways.
- **A frozen gateway lets go.** PostgreSQL ends a gateway's transaction that has been idle for 3 seconds. Otherwise a gateway that froze while it held the lock would stop all teams.

### The queue is a table of its own

- **Only a living gateway takes a slot.** A waiting chat holds no connection and no transaction. Its gateway tries again every quarter of a second, and that same transaction gives it the slot. The alternative was that whoever frees a slot gives it to the first in the queue. Then a gateway that is gone could get one.
- **Time only empties the queue.** Each try renews the chat's row in `queue`, and so does the gateway once a second while the chat counts its prompt again. A decision first deletes the rows that nobody has renewed for 5 seconds, and then counts every row that is left. So a chat has a place only while it has a row. If a gateway stands still for longer and then goes on, its waiting chats count as new ones. A row in `queue` never held a slot, so nothing runs behind it. A slot is a row in another table, `slots`, and the one statement that deletes a slot runs only after the model server's answer.
- **A free slot is room for a waiting chat.** The first chat in the queue takes a freed slot at its next try, up to a quarter of a second later. Until then the queue may hold one more chat for each free slot. Without that, a client that asks again right after its answer can get 503 while the platform has room. In two runs of 20 seconds on 2026-12-26, six clients that each had one chat at a time got 427 and 134 such refusals, with a fake model that took 0.8 seconds. With it, they got none.
- **A refused client keeps its turn.** A client that asks again right after its answer takes the room that its own slot left. In two runs of 20 seconds on 2026-12-26, eight such clients kept all eight places, and a ninth that came later got no answer. So the gateway writes the key of a refused chat in the table `turned_away`, and one place in the queue is kept for the key that was refused first. One place is enough, because the next key in turn gets it after that. With it, the ninth client got 6 and 7 answers, and all clients together got about as many as before. A chat still gets a free slot at once when nobody waits for it, so a kept place never leaves a slot unused while somebody asks. A turn starts 5 seconds after the 503. Otherwise another client with the same key, which asks sooner, would take it. A turn that nobody used is deleted, and a refusal is written, in one transaction under the platform's lock. So a client that comes back too late gets a new turn behind the others, and no other chat is decided between a refusal and its turn. The alternative was to keep a place for each refused key, but then the queue would stand empty while they all wait 5 seconds.
- **A kept place counts as a waiting chat in the metrics.** New chats are refused then, so the alert `QueueFull` has to see it.
- **When a gateway asks.** Asking about an id that the relay has not seen makes the relay refuse it. Other gateways therefore wait until a slot is 10 seconds old, which is longer than the 5 seconds a gateway has to connect. If a chat is later than that, its client gets an error and the slot is still right.
- **A slot is not the usage row.** The row can be settled or abandoned while vLLM still works, so a slot does not look at it.

### Why 4, 4 and 3

vLLM is started with 4 places. In [the trial](#vllm-runs-on-the-macs-gpu), 6 clients gave 4 running requests and 2 waiting ones. A fifth chat would wait inside vLLM, where the gateway cannot see it. The queue has as many places as there are slots, so everybody in it gets in after one round of answers. By [the measured speed](#the-demo-uses-qwen3-with-4-billion-parameters), 224 tokens per second for four clients, a round of the longest answers of 1024 tokens takes about 18 seconds. That is a calculation and not a measurement. A team gets 3, so that one team can never hold every slot.

## vLLM itself says whether a generation has ended

Decided on 2026-12-26 with vLLM 0.35.0 and `vllm-metal` 0.35.0. A concurrent slot may be freed only when vLLM has ended the generation, so the relay needs an answer about one generation. The reference has [what a caller can ask](reference.md#ask-whether-a-generation-has-ended).

vLLM has no path that answers this. `vllm:num_requests_running` in `/metrics` counts the whole process. While another caller waits for a whole answer, the relay cannot tell which of the two the number stands for. So vLLM loads a small middleware of ours, `inside_vllm/generation_status.py`, with its own option `--middleware`. It says that a generation has ended when all of this holds:

1. The HTTP request with that id is over.
2. vLLM's web server no longer has the id in its list of live requests. Each choice has the id of its chat, and each beam of a beam search has a name that starts with it. The relay ends each id with a dot before it sends it to vLLM. No caller's id can hold a dot, so no chat has a name that starts with another chat's.
3. vLLM's engine process has answered a call that was sent after that. The engine takes its messages in order, so it has then handled the stop as well.

From that moment the middleware refuses a request with the same id.

- **It depends on vLLM's inside.** The list, `output_processor.external_req_ids`, is not a public interface, and the order of the messages was read in the source. Run `scripts/check_model_side.sh` after each change of vLLM's version. If the middleware does not answer, no generation counts as ended, and the relay restarts vLLM after a chat.
- **It also asks for vLLM's key.** vLLM 0.35.0 asks for its key only under `/v1`, `/v2`, `/inference` and `/cohere`, and answered a chat on `/invocations` without it. The middleware sits in front of vLLM's own paths and refuses every request that does not have the key.
- **It runs in vLLM's own Python 3.12.** The rest of the project needs 3.15, so the file is alone in its folder and imports only Starlette.
- **A restart hits everybody.** The relay does not wait for the other answers, because a vLLM that does not stop one generation may not finish the others either.

## One row is both the reservation and the usage log

Decided on 2026-12-26, when the teams got their limits.

- **One row per chat.** The gateway inserts the row when it lets the chat in, with the whole reservation as the charge and marked as estimated. Settling replaces the charge with what vLLM reports. A gateway that is killed, or a database that goes away, therefore leaves a row that is already charged in full. The alternative was a table of open reservations beside a counter per team and day. That gives three places that have to agree after a crash.
- **The sum is counted each time.** The day's tokens are the sum of the team's rows, so there is no counter that can drift. The cost grows with the number of chats the team has had that day.
- **Count after the lock.** The transaction first takes [the lock](#one-row-puts-all-decisions-in-order) and then counts in a new statement. A count in the same statement as the lock would use a snapshot from before the wait, and miss what the others had just reserved.
- **Settled once.** Only a row that is `running` can be settled, in one statement. If a late answer, a second settlement and the clean-up come at the same moment, the first one decides and the others change nothing.
- **The database's clock.** The minute and the day follow the clock of PostgreSQL, so gateways with different clocks agree. The gateway reads the time once, when it holds the lock, and uses it for the minute, the day and the row. `now()` would give the start of the transaction, which is before the wait for the lock. A chat that arrives right before midnight, and is let in after it, counts on the new day.
- **Refused requests do not count.** A refused request takes no place in the minute, so a client that asks too often does not make its own wait longer. A team that has reached a limit is refused before its chat is counted, so that it cannot hold up the model. For the chats at once, the gateway compares the limit with the chats that the database has, and with the team's chats in the gateway itself, each for itself. It does not add the two, because the answer from the database is a moment old, and a chat that has ended could then count beside one that began after it. So when only both together reach the limit, the next chat is counted, and the check after the count decides. The gateway knows only the longest answer that the request asks for then, so a chat whose messages do not fit in what is left of the day still costs one count. A chat that is too long for the context is counted by the model server before it is refused, and takes no place in the minute, so a team that has reached no other limit is held back only by its limit for chats at once. Each gateway lets no more chats of a team wait for a count than the team may have at once.
- **Chats on their way in have a limit of their own.** The checks above need the whole request, and a client can leave its last byte out. So the gateway counts a team's chats from before it reads the body until the database has given them a slot or a place in the queue. The limit is the team's limit for chats at once, or the platform's slots and places in the queue together if that is less. Both come with the answer about the key. The gateway checks this limit alone, before the team's other limits. So its answer says 5 seconds also when another limit has a longer wait, and a client that comes back after 5 seconds can be refused again. The count is only the gateway's own, at one moment, and is never added to a number from the database. A client that keeps to the team's limit is not refused by it, unless that limit is higher than what the whole platform has room for.
- **An answer lets go of the request.** uvicorn 0.58.0 keeps what has come of a body that nobody read, for as long as the client keeps the connection. So a refusal alone would leave that part in memory. The gateway takes it and throws it away before it ends its answer, also when the key is wrong. It does not close the connection, because a client that is still sending could then lose the answer.
- **What that does to the memory.** Tried on 2026-12-31 with the gateway's image, the chart's limit of 256 MiB and requests of 128 KiB, the largest allowed. Whole chats took the most memory, because the gateway has read them and waits for the model to count them. Before the change, one team ended the gateway with fewer than 600 such chats. After it, 100 new teams that sent 4 such chats each took it to between 200 and 210 MiB. One of each team's four was refused, and the other 3 waited. 150 teams ended it before any of them had sent a fourth. A gateway at rest uses about 60 MiB.
- **What the limit does not cover.** The web server reads the first part of each request before the gateway can check its key. 1,000 connections that sent their 128 KiB at the same moment took the gateway to about 210 MiB. 1,500 of them ended it, also without a key. Nothing limits the number of connections.
- **No usage report means the whole reservation.** A report of more tokens than were reserved, for the messages or for the answer, counts as none. The gateway reserves what the model server itself counted and the longest answer that it may give, so such a report is wrong. Charged as it stood, one of them could use up the team's day. The rule also holds for an error from the model server, although it may have made no tokens then. The gateway cannot tell from an error how far vLLM came. A model server that is already down when a chat comes is noticed when the tokens are counted, before anything is reserved.
- **Rows are abandoned after an hour.** No chat runs longer than `GATEWAY_MAX_SECONDS`, which is at most 30 minutes, so a row that has been `running` for an hour has nobody left to settle it. The hour is the same in every gateway, also while the setting is being changed.
- **`[DONE]` and status 200 do not mean success.** An answer is complete when it has the finish reason `stop` or `length` and the gateway can read it, with every event of a stream. The text can be empty: vLLM 0.35.0 answers so when the first thing that the model writes is a stop text from the client. If that were a failure, a client could stop a release with it. The release controller's own questions need a text. In `starting`, a version that gives none is `not_ready`. At 100%, the controller asks the previous version, and the reason is then `measurements_missing`. The gateway asks for one answer, so it cannot read an event that has two or that has another index than 0. When the model server ends an answer in any other way, the chat has failed. The client then gets the error `model_unavailable`, or the error that the model server itself put in the stream. vLLM 0.35.0 sends usage in a last chunk with an empty list of choices, and only when it is asked to. The gateway always asks, and removes the chunk for a client that did not. After an error in the middle of a stream, vLLM still sends `[DONE]`. The gateway marks such a chat as `failed`.
- **What can still go wrong.** If the database goes away while it confirms a reservation, the gateway answers 503 and cannot know if the row was saved. If it was, the team is charged for it.

## Each request looks up its key in PostgreSQL

Decided on 2026-12-26, when the gateway got its keys.

- **No cache.** A revocation has to hold on the next request in every gateway. A cache in each gateway would delay it, so each request asks the database.
- **Only the hash is looked up.** The gateway sends the SHA-256 digest of the key to the database, and the database compares digests. A key that is almost right has a digest that is nothing like the stored one, so the time of the comparison does not show how much of a key is right. A slow password hash is not needed, because the secret part of a key is 256 random bits.
- **The key id is part of the key.** Someone who finds a leaked key can revoke it without searching the database.
- **No answer means no entry.** The gateway answers 503 when it cannot check a key. The check that decides whether a running gateway gets requests, `/healthz`, leaves the database out: Kubernetes takes a pod that is not ready out of traffic, and the clients would then get no answer instead of the 503.
- **Two time limits.** With `asyncpg` 0.32.0 and a limit of 2 seconds on the query alone, a request to a frozen database was still waiting after 12 seconds, because the connection first had to go back to the pool. The gateway therefore also sets the limit when it takes the connection from the pool. The integration case that freezes the database covers it.

## The demo uses Qwen3 with 4 billion parameters

Tried on 2026-12-25 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, with vLLM 0.35.0 and `vllm-metal` 0.35.0. This is the last of five questions that were tried before the platform was built. The model is `mlx-community/Qwen3-4B-Instruct-2507-4bit`. It gave the most right answers, and each of its processes stayed within 4 GB as it was measured then, without vLLM's cache. The fallback was `mlx-community/granite-4.1-3b-4bit`, for the case that two of it do not fit at once. It is not used, because [it got the same memory warning](#the-limits-were-changed-after-the-measurement).

Each number is the median of three rounds, and the ranges are in parentheses. The rounds ran on commit `6059c4e`, and [their output](runs/f63f7ad5a7e4-three-rounds.txt) is published. 1 GB is 1024³ bytes.

| Model, 4-bit | License | Download | Right of 20 | Tokens per second, 1 client | Tokens per second, 4 clients | Memory without the cache, largest process | Memory without the cache, all processes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Qwen3-4B-Instruct-2507 | Apache 2.0 | 2.12 GB | 18 | 88.7 (87.9 to 88.8) | 224.0 (223.4 to 225.2) | 3.6 GB | 4.8 GB |
| Qwen3.5-4B | Apache 2.0 | 2.86 GB | 16 | 83.9 (83.6 to 84.3) | 198.3 (191.4 to 200.9) | 4.5 GB | 6.3 GB |
| Phi-4-mini-instruct | MIT | 2.03 GB | 14 | 92.8 (92.5 to 93.1) | 233.3 (229.8 to 235.3) | 3.6 GB | 4.7 GB |
| granite-4.1-3b | Apache 2.0 | 1.99 GB | 12 | 90.0 (88.3 to 90.2) | 230.4 (226.2 to 233.7) | 3.5 GB | 4.3 GB |
| SmolLM3-3B | Apache 2.0 | 1.63 GB | 9 | 100.6 (99.8 to 101.1) | 242.6 (237.8 to 243.1) | 3.3 GB | 4.3 GB |

Each model gave the same 20 replies in all three rounds. Two others were left out before the trial. Ministral 3 does not load in this version, says [vllm-metal's list of models](https://github.com/vllm-project/vllm-metal/blob/v0.35.0/docs/supported_models.md). The files of `gemma-4-e4b-it-4bit` are larger than 4 GB.

To repeat it on a Mac with Apple silicon, [uv](https://docs.astral.sh/uv/) and `jq`, run this from the repository root. The folder must not exist. It gets every reply and measurement.

```
trials/model/run.sh <folder>
```

The first run downloads the five models, 10.6 GB, and the Python environment in `trials/vllm`. The three rounds took 14 minutes with the models in place. The script does not use your proxy variables or a saved Hugging Face login. It stops if the Mac runs on battery when it starts, or if something else keeps the GPU busy before a model starts.

**The memory leaves out vLLM's cache**, 0.63 GB for every model here, because [macOS does not count it](load-test.md#macos-does-not-count-the-cache). That was found on 2026-12-27. With it added to the highest values in the table, only SmolLM3-3B stays within the 4 GB of point 1 below, and Qwen3-4B is at about 4.2 GB. The choice was not made again.

### How the model was chosen

This rule was written before the three rounds:

1. vLLM runs as two processes, one that answers requests and one that holds the model. A candidate is out if one of them uses more than 4 GB.
2. The candidate with the most right answers wins. Two right answers or fewer is no difference with 20 questions.
3. Between candidates with no such difference, the one with the most tokens per second for four clients wins. If their ranges overlap, the one that uses the least memory wins.
4. The trial of two warm models may show that two of the winner do not fit. The fallback is then the best candidate, by points 2 and 3, whose two processes together use less than 4 GB. If there is none, it is the one that uses the least memory in total. If the ranges of two totals overlap, points 2 and 3 decide between them.

Point 1 rules out Qwen3.5-4B. Point 2 gives Qwen3-4B, with four more right answers than the next one left. No candidate stays under 4 GB in total. The totals of granite and SmolLM3 overlap, and granite has three more right answers.

Two single rounds came first, to check the script. They led to these changes before the three rounds:

- vLLM's batch and cache got smaller limits, because each of the first four candidates used more than 5 GB in total.
- Point 1 got the part about the two processes, and point 4 was added.
- SmolLM3-3B was added.
- One question had two right answers and was rewritten. The grading accepts text after the answer line.
- The number of rounds was lowered from five to three. Between the two rounds, the four candidates that were in both changed their result on no question except the rewritten one.

### What to keep, and what this does not say

- **The batch limit costs memory.** At start, `vllm-metal` runs one pass of `--max-num-batched-tokens` and keeps as much memory for reuse as that pass took. The script sets 256. The cache gets 640 MB, enough for one request of 4096 tokens with Qwen3-4B.
- **Two models need more than 8 GB.** Two of Qwen3-4B would need about 9.5 GB without their caches, if both use as much as here, and about 10.8 GB with them. [The trial of two warm models](#two-warm-models-run-beside-the-platform-with-a-memory-warning) shows how that went.
- **The 20 questions are for development.** They are in `trials/model/questions.json`, in English with one message in Swedish and one in German. Code grades them with fixed settings, temperature 0 and at most 512 tokens per answer. 18 of 20 says little about other questions.
- **Speed was measured with random text,** about 512 tokens in and 128 out. Each model's chat template adds to the input. A request was 760 tokens on average for SmolLM3, and 515 to 523 for the others. The models split text into tokens in different ways, so the same number of tokens is not the same amount of text. What limits the speed was not examined.
- **Memory is the highest value of each process,** added together. The processes may not reach it at the same time. No request came near 4096 tokens.

## A pod can reach the model, and other pods can be shut out

Tried on 2026-12-25 with macOS 27.2.1, Docker Desktop 4.102.0, kind 0.33.0 and Kubernetes 1.37.0. This is the second of the five questions that were tried before the platform was built. The path from a pod to the Mac works, and another pod can be shut out. No other device on the local network was tried. A small HTTP server on the Mac stood in for the model.

To repeat it on a Mac with Docker Desktop, kind, kubectl and Python, run this from the repository root:

```
trials/network/run.sh
```

The script starts the stand-in on 127.0.0.1 and a kind cluster of its own, and removes both at the end. It does not use your proxy variables, saved logins or cluster settings. It exits with an error if an answer differs from this table:

| Pod | No network policy | Outgoing traffic denied in the gateway's namespace, except from the gateway to the stand-in |
| --- | --- | --- |
| The gateway | Reaches it | Reaches it |
| Another pod in the same namespace | Reaches it | Closed |
| A pod in another namespace | Reaches it | Reaches it |
| A pod on the node's own network, `hostNetwork: true` | Reaches it | Reaches it |

The pods reach the Mac at the address that `host.docker.internal` has inside the kind node. kind's own network plugin enforces the policies, so the cluster needs no other plugin for this.

Three rules to keep when the chart is built:

- **Every namespace denies outgoing traffic.** The policy in the gateway's namespace did not stop the pod in the other namespace. The same policy in that namespace did.
- **No pod of ours runs on the node's network.** The network policy did not stop such a pod. With the Pod Security level `baseline` on the namespace, Kubernetes refused a new one. The pod that already ran could still reach the stand-in.
- **The server on the Mac listens on 127.0.0.1.** Pods reach it there. The stand-in did not answer when the Mac itself tried its own network addresses.

These rules do not cover kind's own namespaces, such as `kube-system`, which were not tried. The relay still needs its own key.

The requests were small GET requests to a stand-in. Streaming, hang-ups and vLLM itself were not tried over this path.

## Argo CD can read a private repository and fits in the memory budget

Tried on 2026-12-25 on an Apple M5 Pro with 24 GB of memory. The fourth of the five questions that were tried before the platform was built has the answer yes, so Argo CD stays and the pull-based job is not needed. The run used Argo CD 3.6.7 with all its default parts, and Kubernetes 1.37.0 in kind.

A script made a cluster and a deploy key for one run, and removed both when it ended. The cluster got only the key. The script is not in the repository any more.

`scripts/cluster.sh follow` works in a cluster that is already there, with the platform's own chart. For a private repository it makes a deploy key. Ctrl-C stops only the command that watches, so Argo CD and the key stay. `unfollow` takes both away and keeps the cluster, and `remove` takes them away together with the cluster. Both also take away a key from before the repository became public.

| Question | How the script answered it | Result |
| --- | --- | --- |
| Can Argo CD read a private repository? | It asked GitHub whether the repository was private and the key read-only. Argo CD then installed a small Helm chart from the current commit | Yes |
| Does Argo CD itself use little? | It read the highest memory use that Linux had recorded for each of the seven pods, file cache included, and added them up. The limit was 1 GiB | Yes, less than 1 GiB |
| Does the cluster leave room for the rest? | It took 12 samples in about a minute, and asked Argo CD to render the chart again before each. The limit was 3 GiB for Kubernetes and Argo CD together, without inactive file cache | Yes, less than 3 GiB |

Docker was to have 6 GB when this was tried. In this run it had 7933 MiB. Both limits were chosen for this trial. Docker now has 4 GB and the whole cluster 3 GB. [The trial of two warm models](#the-limits-were-changed-after-the-measurement) adds up what that leaves for the parts that were not built then.

Two things to keep when the platform is built:

- **Parts to leave out.** Dex handles sign-in with a company account, which this project does not have.
- **Following a branch.** The trial gave Argo CD a fixed commit. The build has to show that Argo CD notices a new commit on the branch `deploy`.

The chart held one ConfigMap. The trial does not show how much memory Argo CD needs for the platform's own chart, or after hours of use.

## Argo CD rolls out what is merged and cannot change the database's StatefulSet

Decided on 2026-12-26 for `scripts/cluster.sh follow` and `argocd/`. The reference says [how to use it](reference.md#roll-out-what-is-merged).

- **One owner at a time.** `start` installs with Helm from a checkout, and Argo CD installs from the branch `deploy`. If both worked on the same objects, each would undo the other. `follow` hands the platform to Argo CD, and `start` refuses until `unfollow` hands it back. Argo CD takes over the objects that run, so nothing is installed a second time.
- **The hand-over moves the ownership of each field.** Kubernetes remembers which program set a field, and an update removes only fields of its own. When this was tried on 2026-12-26, Helm first refused to change what Argo CD had set. Forced, it kept a setting that a merge had added and the checkout did not have, without an error. `follow` and `unfollow` therefore write the new owner on every field that the old one had.
- **Argo CD cannot change the StatefulSet of the database.** Its own manifest gives it every right in the cluster. Here it can only work in the platform's namespace, on four kinds: Deployment, Service, ConfigMap and NetworkPolicy. It can read the StatefulSet of PostgreSQL but not change or delete it, so it compares without the trial update that it would otherwise ask Kubernetes for, and Kubernetes refuses it the platform's Secrets and the database's disk. A change to the StatefulSet is therefore not rolled out, and a person does it with `start`. The rest of the merge can be, so a gateway that needs a changed StatefulSet has to come in a later merge. Otherwise a wrong database image in a merge would stop the only database. The limit covers Argo CD and not the gateway's own code: a new gateway still runs `prepare`, which adds missing tables and columns.
- **The code on `deploy` is trusted.** The container that runs `prepare` is in the gateway's Deployment and gets the password of PostgreSQL's administrator from a Secret. Argo CD cannot read that Secret, but it can change the Deployment. So whoever can change `deploy` can run code with that password.
- **The controller, the repo server and Redis.** The web page, sign-in, notifications and ApplicationSets are left out. Nothing here uses them, and the cluster has 3 GB. On 2026-12-26, on a Mac with a made-up model, the whole cluster with Prometheus, Grafana and Argo CD rolled out merges with its node limited to 3 GB, and nothing was stopped for lack of memory.
- **A public repository is read without a key.** `follow` asks GitHub without a login whether it can read the repository. If it can, Argo CD reads it over HTTPS, the cluster's node downloads the image from the registry, and nothing is made on GitHub. The registry can hold a private image for a public repository, and then `follow` prints that it could not fetch it. This way has a test with stand-ins for the programs. On 2026-12-27 it also ran against the public repository `local-llm-platform` at commit `e522810`, from a fresh clone without a login to GitHub, with the real model on the Mac. The cluster ran the published image 53 seconds after `follow` started. The 29 streamed chats before, during and after the change were whole. No merge was rolled out in that run, and `follow` did not yet try a failed download again.
- **For a private repository, the deploy key is made by `follow` and removed by `unfollow`.** It can only read this repository. The private half goes to a Secret in the cluster and is deleted from the Mac. `gh` stays on the Mac. The key's name is written to a file before the key is made, so `unfollow` and `remove` find the key of a `follow` that was killed. If GitHub refuses them, they do everything else and keep the name for the next try, because a cluster that cannot be removed without a login would stop every later run of the cluster test.
- **The image of a private repository comes as a file.** GitHub's registry takes no deploy key, and a login that can read packages would have to be made by hand. The job that publishes an image therefore also saves it as a workflow artifact, and `follow` fetches it and puts it on the node. It has the same digest as in the registry, and the job fails otherwise. Images of commits before the one that `deploy` names are deleted, because each file uses the account's storage. GitHub deletes the last one after 90 days.
- **The network is closed.** In the namespace `argocd`, the controller and Redis reach the address of the Kubernetes API, which `follow` reads each time it starts. Run `follow` again if that address changes. Only the repo server reaches the internet. GitHub's addresses change, so its rule allows every address that is not private, and only one port: 22 for a private repository and 443 for a public one. The metrics ports of the controller and the repo server are open to the other namespaces.

## One merge has gone the whole way to the running cluster

Tried on 2026-12-27 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, with a made-up model on the Mac. The cluster was started from commit `190b248` and followed the real branch `deploy`. Then a pull request was merged to `main` as `b4626fa`, and nobody touched the cluster until it ran that commit. [The script](runs/ed0478d09702-run.py.txt) started the cluster, sent the chats and then only watched. There is [its output](runs/ed0478d09702-console.txt) and [the long recording](runs/ed0478d09702-run.rec.txt), 45 minutes that `script -p` with that file plays on a Mac.

| What happened | Time after the merge |
| --- | --- |
| The workflow `verify` passed | 5 min 8 s |
| The workflow `integration` passed, with the cluster test | 22 min 54 s |
| The image was built, scanned and published | 30 min 49 s |
| `deploy` named the commit | 30 min 55 s |
| Argo CD started to roll it out | 31 min 43 s |
| The image was on the cluster's node | 32 min 11 s |
| The first new gateway was ready | 32 min 14 s |
| Both gateways were new, and the old ones were gone | 32 min 23 s |

- **Nearly all of the time is the workflows'.** The cluster needed 1 minute and 28 seconds after `deploy` had changed. In almost 7 of the minutes before that, two jobs of the workflow `image` waited for a free runner.
- **The users noticed nothing.** Two clients sent a chat a second each, one over a kept connection and one over a new connection for each chat. From the merge until both gateways were new they got [3872 whole answers of 3872](runs/0a0099e2801c-count.txt), and the slowest took 0.05 s. The output and the video say 3932, because they count the 30 seconds after that too. 178 of the 3872 chats came after `deploy` had changed, which was 48 seconds before Argo CD began to replace the gateways. A made-up model answers at once, so the run says nothing about long answers.
- **Both gateways ran the image that `deploy` named**, and not one that was built on the Mac.
- **Nothing was left behind.** `remove` took the cluster and its deploy key away.
- **Grafana was not stopped for lack of memory.** Right after this rollout, [a film of the dashboard](runs/0a0099e2801c-first-dashboard-film.webm) showed a blank page and then only Grafana's logo for its 28 seconds, and the reason was not found. In [a second cluster](runs/ed0478d09702-grafana.txt) with the same commit and Argo CD, the first panel was there after 1.7 and 2.8 seconds. Grafana reached its memory limit of 384 MiB there, but Kubernetes had not restarted it.
- **A merge changes the platform and not the model.** No release of a model version has started with a commit yet.

## `deploy` names only published images, and moves only forward

Decided on 2026-12-26 for `.github/workflows/image.yml` and `scripts/deploy.sh`.

GitHub starts the workflow `image` when `verify` or `integration` has passed for a push to `main`. The first job stops unless both have passed for that commit. The cluster job is part of `integration`. Each job gets only the permissions that it needs:

| Job | What it does | What its token can write |
| --- | --- | --- |
| `scan` | Builds and scans the image of a pull request | Nothing |
| `due` | Asks whether both workflows have passed, and whether `deploy` is older than the commit | Nothing |
| `publish` | Builds and scans the image, publishes it, reads it back by digest and saves it as a workflow artifact | Packages |
| `deploy` | Writes the chart and the digest to the branch `deploy`, and removes the saved images of the commits before that one | The repository's content and its workflow artifacts |

`main` keeps its protection, and no job writes to it.

`deploy` has a history of its own with two things: `chart/` as it is in the commit, and `image.yaml` with the image as `<name>:<commit>@sha256:<digest>`. That one line says both what runs and which commit it comes from, so the two cannot differ. The alternative was to give each commit on `deploy` the commit on `main` as a second parent and read the order from that. That would push commits with changes in `.github/` with a token that has no right to change workflows, and nobody has tried whether GitHub accepts it.

The script compares the commit in `image.yaml` with its own before the build and again before it writes. It never forces the push, so git refuses it when another run has written in between. The script then reads `deploy` again and compares once more.

| When | What happens |
| --- | --- |
| Two merges come close together | Both can be published. `deploy` ends at the newer one, whichever run ends last |
| The newer commit does not pass its tests | `deploy` stays at the older one |
| A run for a commit that `deploy` has passed is started again | It ends before the build |
| A run stops after it published the image and before it wrote `deploy` | `deploy` keeps the older image. Start the failed job again |

No concurrency group puts all commits in one queue. GitHub keeps only one waiting run per group, so an older run that is started again could push out a newer one.

## The image is checked for programs of the wrong platform

Decided on 2026-12-26, after a trial from a throwaway branch published an image that did not start. The image was labelled `arm64`, but its Python was for x86.

Podman 4.9.3 causes this when an earlier stage in the `Dockerfile` has `--platform=$BUILDPLATFORM`. It then also takes the base of the last stage for the build machine, and still writes the target platform in the label. `--platform=$TARGETPLATFORM` on the last stage did not help. So the `Dockerfile` names that base as the stage `runtime`, before the stage for the build machine. Podman then takes it for the target platform.

`scripts/check_arm64.py` reads the header of every program and library in the image, and stops the job if one is not for ARM64. The label of an image and the names of its files do not show this.

## Each image job has a storage of its own

Decided on 2026-12-26. On the Linux machine where this project was built, all runners share one user and one Podman storage. Each image job therefore gives Podman `--root` and `--runroot` with folders of its own, and removes only those.

A trial set `CONTAINERS_STORAGE_CONF` instead. Podman 4.9.3 ignores it for a user who already has a storage, so the clean-up in that trial removed five cached images of other jobs. No other job used a container at that time, and Podman downloads the images again when a job needs them.

`--runroot` can have at most 50 characters. That is why it is under `/run/user` and not in the runner's temporary folder.

## A serious finding stops a release only when there is a fix

Decided on 2026-12-26. Trivy scans the image before it is published. A release and a pull request stop on a known flaw of severity high or critical that has a fixed version, and on a secret that Trivy gives one of these severities.

A flaw without a fix does not stop anything, because nobody can act on it. The image had 53 of severity high on 2026-12-26, all in Debian's packages, and none critical. Trivy counts one flaw once for each package that has it. If they stopped a release, no release would be possible.

A new flaw can turn every pull request red overnight. The way out is a newer base image or package. If the flaw cannot harm this image, write an exception in `.trivyignore.yaml` with a reason in `statement` and an end date in `expired_at`. Trivy reports the flaw again after that date.

There is one exception. pip in the base image carries `pkg_resources` from setuptools 70.3.0, and Trivy reports CVE-2025-47273 for all of setuptools. The flaw is in `package_index.py`, which is not in the image. To delete pip, the build would have to run a command in the ARM64 image.

## Images can be published from a runner of our own

Tried on 2026-12-25. A GitHub Actions job on a Linux machine of our own did this with rootless Podman 4.9.3:

1. It built a tiny image for `linux/amd64` and `linux/arm64`.
2. It pushed the image to `ghcr.io` with the job's own token and the permission `packages: write`.
3. It pulled the image back by digest for each platform, and the file in it was the same.
4. It deleted the package.

The workflow was removed after the run that passed.

Two things to keep when the project's own images are built:

- **Login.** The job set `REGISTRY_AUTH_FILE` to a file under `RUNNER_TEMP`, because every runner on that machine uses the same user. It logged out at the end.
- **Platforms.** The first run built without `--no-cache`. Both platforms got the same image id, and the published list held only `linux/arm64`. The second run added `--no-cache` and a label, and the list held both. Check the published list for every platform.

The image was built from `scratch` and held one text file. No program in it was run, and no cluster was started in a job.

## vLLM runs on the Mac's GPU

Tried on 2026-12-25 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1. The first of the five questions that were tried before the platform was built has the answer yes, so vLLM stays. The run used vLLM 0.35.0, `vllm-metal` 0.35.0 and `Qwen/Qwen3-0.6B`, on commit `82e2f8b`. [Its output](runs/82e2f8bb0f65-real.txt) is published.

To repeat it on a Mac with Apple silicon and [uv](https://docs.astral.sh/uv/), run this from the repository root:

```
trials/vllm/run.sh
```

The first run downloads the model, 1.5 GB, and installs a Python environment of 1.9 GB. The script starts vLLM on a free port, asks each question, and stops vLLM again. It passes on only `HOME` and `PATH` from your environment, so a proxy or a login that is set there is not used. It exits with an error if one of these answers is no:

| Question | How the script answers it | Result |
| --- | --- | --- |
| Does it run on the Apple GPU? | It reads the device that vLLM logs at start | `Device(gpu, 0)` |
| Does it stream? | It asks for 3500 tokens and hangs up after 2 seconds. Until then it looks again and again: it counts the pieces of text that have arrived, then asks `/metrics`, which has 0.2 seconds to reply. The last look must be at most 0.5 seconds before the hang-up, and show text and one running request | Yes |
| Does it report token usage? | It asks for 32 tokens and reads the usage at the end of the stream | 32 |
| Is the request gone after the client hangs up? | After that last look, vLLM may make at most 350 more tokens, must then report no running request, and may not count the answer as finished | Yes |
| Do the values in `/metrics` change under load? | Six clients share four slots. It reads the running and waiting requests, and compares the token counter with the usage in the answers | Yes. Four ran and two waited, and both counts were 3600 tokens |

The trial takes for granted that the server is the pinned vLLM and that its `/metrics` tells the truth, and it cannot tell a hang-up apart from a stop by vLLM itself between the last look and the hang-up.

Two things to keep when the platform is built:

- **Hang-ups.** After the hang-up, `vllm:request_success_total` with `finished_reason="abort"` was still 0. The gateway has to count hang-ups itself.
- **PyTorch.** The installer of `vllm-metal` replaces vLLM's PyTorch with a nightly build. Nightly builds leave PyTorch's index after about 60 days, says `requirements-torch.txt` in `vllm-metal`. `trials/vllm/uv.lock` keeps the PyTorch version that vLLM asks for, so that the environment can still be installed later. The answers above come from that version.

This run says nothing about speed, memory with two models or the network path from a pod. Those are other parts of the trial.

## Two warm models run beside the platform, with a memory warning

Tried on 2026-12-25 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, with vLLM 0.35.0, `vllm-metal` 0.35.0 and Kubernetes 1.37.0 in kind. This is the third of the five questions that were tried before the platform was built. By the rule that was set before the run, the answer is no. macOS warned about memory in every sample while both copies answered. That was so for the chosen model, for the fallback and with a smaller cluster. The answers still came in full and in time, and [the limits were changed](#the-limits-were-changed-after-the-measurement).

| Part | Model | Docker's memory limit | Used in the cluster | Memory pressure while both answered | Lowest free memory | Written to swap after the traffic started |
| --- | --- | --- | --- | --- | --- | --- |
| A | Qwen3-4B, the choice for the demo | 6 GB, the budget then | 4.8 GB | Warning in 20 of 20 samples | 26% | 1436 MiB |
| B | granite-4.1-3b, the fallback then | 6 GB | 4.8 GB | Warning in 20 of 20 samples | 28% | 0 MiB |
| C | Qwen3-4B | 4 GB | 2.9 GB | Warning in 20 of 20 samples | 28% | 0 MiB |

Each part ran once to the end. Two earlier tries of part A and one of part D are not counted: one ended at the script's own check of the cluster, one was stopped from outside, and one ended before any model started. The free memory is the percentage that macOS reports for the whole Mac. Right before the models started, the pressure was normal in all three parts. In part A, the swap was written while the traffic tools started, before both copies answered.

### The rule before the run

Two copies of the model fit if all of this holds while both answer:

1. macOS reports normal memory pressure in every sample, one per second.
2. macOS writes at most 100 MiB to swap.
3. Every request gets its whole answer.
4. On each copy, 95% of the requests get the first token within 2 seconds, and the next ones at 50 ms per token or faster.

Part A always runs. Parts B and C run only if A does not fit. In all three, the traffic stopped after 20 samples, because the first point was broken. So the third and fourth points were not judged.

### Part D: the answers still came in full and in time

Part D is extra information for the change of the limits. It was added after the results of A, B and C were known, and it does not change the answer. It is part C again with the whole traffic. Its rule for stopping early was written before it ran: only at the critical level of memory pressure, or when more than 100 MiB is written to swap after the traffic started.

| | First copy | Second copy | Limit |
| --- | --- | --- | --- |
| Requests that got the whole answer | 60 of 60 | 60 of 60 | All |
| First token, 95% within | 674 ms | 665 ms | 2000 ms |
| Next tokens, 95% within | 22 ms each | 22 ms each | 50 ms each |

macOS warned in all 91 samples where both copies answered, and no sample showed the critical level. The lowest free memory was 27%, and nothing was written to swap. This was one run with less than two minutes of traffic.

In part D, the check that stops the traffic did not act until both copies answered at the same moment. Now it acts from the first sample of the traffic. Replayed on the saved samples, the new check stops part A at the fourth sample and does not stop part D. The script now also takes one sample right before the traffic and one right after it, so that nothing written to swap in between is missed. Part D did not have these two samples, but its count of swap writes was the same in every sample, from before the models until after the traffic.

Pressure is read about once a second, and more seldom when a copy is slow to answer its metrics. A level that comes and goes between two readings is not seen. Swap is a counter, so nothing is lost between two readings. In part D, the longest time between two samples of the traffic was 2 seconds.

### The limits were changed after the measurement

This was done when all four parts had been measured:

| | Before | Now |
| --- | --- | --- |
| Docker's memory limit | 6 GB | 4 GB |
| One copy of the model | At most 4 GB per process | At most 5 GB for its two processes, and 4 GB for the largest |
| The whole cluster | No limit | 3 GB |
| Memory pressure while both copies answer | Normal in every sample, by the trial's rule | Never critical. A warning is recorded |

The limits for swap, whole answers and response times are the same as before.

- **Why a warning is allowed.** With it, macOS asks programs to free memory. In part D that led to no writing to swap and no answer outside the limits. The new rule was written with that result at hand, so part D is the reason for it and no independent test of it. Part A breaks the new rule too, because of its swap. Parts B and C were stopped too early to be judged by it.
- **One copy.** In part D, the two processes of a copy used about 3.6 GB and 1.2 GB at their highest, without vLLM's cache. With the cache of 0.63 GB added, that is about 4.2 GB for the largest and 5.4 GB for both. The limits have not been changed.
- **The cluster.** In part D it used 1547 MiB with Prometheus and Grafana. The pods of Argo CD used about 835 MiB at their highest in [their own trial](#argo-cd-can-read-a-private-repository-and-fits-in-the-memory-budget). Together that is about 2382 MiB, which leaves about 690 MiB of the 3072 MiB for PostgreSQL, the gateway and the release controller. They were not built then, so the real cluster had to be measured later.
- **The model stays Qwen3-4B.** The smaller fallback got the same warning in part B.

`run.sh` still answers no at a warning, as the rule from before the run says. It is stricter than that rule in one way: it judges pressure and swap from the start of the traffic until its end, and not only while both copies answer.

### What used the memory

| At the end of the traffic | A | B | C | D |
| --- | --- | --- | --- | --- |
| The two copies of vLLM, all their processes, without their caches of 0.63 GB each | 8.4 GB | 7.6 GB | 8.5 GB | 8.2 GB |
| Docker's virtual machine | 6.0 GB | 6.1 GB | 4.1 GB | 4.1 GB |
| Programs outside the trial and macOS | Not measured | Not measured | Not measured | 7.7 GB |

- **Other open programs count too.** In part D, the largest was a browser with 3.3 GB, and the rest were other desktop programs. The memory budget does not count them. Whether two copies fit without them was not tried.
- **The traffic tools add to it.** In parts A and B they used 0.6 to 0.7 GB per copy. In a release, the traffic comes from the gateway instead.
- **Docker's limit is what the Mac loses.** The virtual machine used its whole limit in each part, although less was used in the cluster.

### What the trial does

Two copies of one model stand in for the active version and a candidate. Beside them run a kind cluster with Prometheus and Grafana, and a Chrome window with a dashboard that refreshes every 5 seconds. A pod with random data fills the cluster's memory, in place of the parts that are not built yet. The aim is 1 GB below Docker's limit, because Linux and its file cache need the rest.

Four clients ask for answers of 128 tokens without a pause, two of them from each copy. Each copy gets 60 requests.

To repeat it on a Mac with Apple silicon, you need Docker Desktop, kind, kubectl, `jq`, uv and Google Chrome in `/Applications`. Run this from the repository root. The folder must not exist. It gets the measurements.

```
trials/two-models/measure.sh <folder>
```

Add `only-4-gb` after the folder to run part D alone. The script now uses part D's rule for stopping early in every part.

The script changes Docker Desktop's memory limit. When it has run to the end, Docker is stopped and the limit is 6 GB, the budget when the script was written. If a container is running at the start, the script ends with an error and leaves Docker as it is.
