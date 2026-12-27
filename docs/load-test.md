# Load test

Run on 2026-12-27 on an Apple M5 Pro with 24 GB of memory and macOS 27.2.1, with vLLM 0.35.0 and `vllm-metal` 0.35.0. [The reference](reference.md#load-test) says how to repeat it, and [the measurements](../load/results/2026-12-27) are in the repository. 1 GiB is 1024³ bytes.

**No default changes.** Running 8 requests at once instead of 4 gives 31% more tokens per second when 8 clients ask at the same time, and 61% more with a cache twice as big as well. Both break the memory limits, 4 GiB for the largest process of the model and 5 GiB for all three. So does today's setting, now that [the cache is counted](#macos-does-not-count-the-cache).

If you have more memory, the second setting is worth about 0.7 GiB more for each copy of the model: 300 tokens per second instead of 185 at 8 clients, and a p95 for the first token of 1.4 seconds instead of 3.5.

## One change at a time

Each number is the median of three rounds, with the lowest and the highest in parentheses. Each request had about 520 tokens in and exactly 128 out. p95 is an estimate: it lies between two of the measured times, and 30 of the 32 requests at 8 clients were at or below it. For the next tokens, each request counts with its average.

| Setting | What differs from today's |
| --- | --- |
| `baseline` | Nothing: the first pinned version, with 4-bit weights, 4 requests at once, a context of 4096 tokens and a cache of 640 MiB |
| `requests-8` | 8 requests at once |
| `requests-8-cache` | 8 requests at once and a cache of 1280 MiB |
| `context-8192` | A context of 8192 tokens, and the 1280 MiB of cache that it needs |
| `8-bit` | The same model with 8-bit weights |

| Speed | Tokens/s, 1 client | Tokens/s, 4 clients | Tokens/s, 8 clients | First token at 8 clients, p95 | Next tokens at 8 clients, p95 |
| --- | --- | --- | --- | --- | --- |
| `baseline` | 80.2 (76.2 to 82.8) | 185.2 (167.5 to 197.3) | 185.4 (171.9 to 198.2) | 3.5 s (3.2 to 4.1) | 19.5 ms (18.4 to 21.6) |
| `requests-8` | 82.8 (81.2 to 86.6) | 209.7 (190.9 to 221.1) | 243.1 (218.8 to 259.4) | 1.6 s (1.5 to 1.7) | 31.2 ms (29.3 to 34.6) |
| `requests-8-cache` | 82.1 (81.3 to 88.2) | 213 (205.9 to 217) | 299.5 (294.6 to 302.4) | 1.4 s (1.4 to 1.5) | 23.7 ms (23.4 to 24) |
| `context-8192` | 82.2 (81 to 83.5) | 211.3 (207.3 to 215) | 207.3 (204.1 to 213.9) | 3.1 s (3 to 3.1) | 17.5 ms (17 to 18.2) |
| `8-bit` | 49.9 (49 to 50.4) | 147.6 (141.4 to 150.8) | 140.9 (137.7 to 151.3) | 4.2 s (4.1 to 4.4) | 26.4 ms (24.7 to 27.1) |

| Quality and memory | Right of 20 | Largest process, limit 4 GiB | All three processes, limit 5 GiB | Requests put back in the queue | First token of the longest question |
| --- | --- | --- | --- | --- | --- |
| `baseline` | 18 | 4.24 (4.11 to 4.24) | 5.37 (5.33 to 5.38) | 0 | 1.65 s, 3944 tokens |
| `requests-8` | 18 | 4.3 (4.29 to 4.3) | 5.47 (5.43 to 5.51) | 9 | 1.66 s, 3944 tokens |
| `requests-8-cache` | 18 | 4.87 | 6.05 (6 to 6.05) | 0 | 1.69 s, 3944 tokens |
| `context-8192` | 18 | 4.87 | 6 (6 to 6.02) | 0 | 3.99 s, 8040 tokens |
| `8-bit` | 16 | 5.96 | 7.18 (7.17 to 7.18) | 0 | 1.75 s, 3944 tokens |

The memory is the highest value that macOS recorded for each process, with the size of the cache added. The third process is a small helper of about 10 MB. The sum is an upper value: whether each process was at its highest while the cache was in memory was not measured.

- **More requests at once.** Today four of eight clients wait, which is why the first token takes 3.5 seconds. With 8 at once, eight requests of 640 tokens do not fit in the cache, so vLLM put 9 of them back in the queue in each round. The bigger cache ends that.
- **A longer context.** It makes room for longer questions and nothing else. A question of 8040 tokens waits 4 seconds for its first token, over the limit of 2.
- **8-bit.** It is slower, uses more memory and got two fewer right. Two of 20 is no difference by [the rule for the choice of model](decisions.md#how-the-model-was-chosen), so the 8-bit model was not shown to be worse, only not better.
- **What limits the speed.** With four clients, the GPU was read once a second. The median was 98 to 99% in each run and the mean 74 to 87%. The 8-bit weights are about twice as large and one client got 0.62 times the speed, which points at the speed of the memory. That was not measured.

## macOS does not count the cache

vLLM keeps the text it is working on in a cache of a fixed size. The memory number that macOS gives for a process, from its tool `footprint`, does not include this cache. Every measurement of the model's memory in this repository before this one used that number.

It showed when a cache twice as big did not use more memory. `load/cache.sh` then read two numbers about once a second while 8 clients asked: `footprint` for the largest process, and all the memory that macOS has locked, which includes the cache. Each setting ran twice, and the table has the highest reading of each number:

| Setting | Growth of locked memory | `footprint` of the largest process |
| --- | --- | --- |
| 4 requests, 640 MiB cache, as today | 3.47 (3.4 to 3.54) | 3.37 (3.36 to 3.38) |
| 8 requests, 640 MiB cache | 3.5 (3.45 to 3.55) | 3.45 (3.44 to 3.46) |
| 8 requests, 1280 MiB cache | 4.36 (4.28 to 4.44) | 3.33 |

All numbers are GiB. With 0.63 GiB more cache, the locked memory grew by 0.7 to 1 GiB more, while the process's own number did not grow. Other programs lock memory too, so the locked memory shows that the cache is there and not its exact size. These readings only show that the cache is missing. The memory of each setting is in the table above.

With the 0.63 GiB of cache added to the highest values, one copy of today's model uses up to about 4.2 GiB in its largest process and 5.4 GiB in total. That is over the limits of 4 and 5. The limits are not changed here. [Two copies beside the cluster](decisions.md#two-real-copies-keep-the-rule-for-swap-and-speed-when-docker-has-4-gb) were judged by swap, memory pressure and answers, which do not depend on this number.

## The gateway

Four teams asked short questions through one gateway with a PostgreSQL of its own. The same chats also went straight to the relay. The model ran with today's setting. At most 4 chats run at once and 4 more wait.

| Clients | Way | Whole answers in each round | Refused | Tokens/s | Whole answer, median |
| --- | --- | --- | --- | --- | --- |
| 1 | Relay | 20 | 0 | 86.8 (83.1 to 88) | 325 ms (312 to 325) |
| 1 | Gateway | 20 | 0 | 80.1 (79 to 82.1) | 385 ms (379 to 388) |
| 4 | Relay | 40 | 0 | 225.1 (214.3 to 233.7) | 453 ms (451 to 455) |
| 4 | Gateway | 40 | 0 | 213.8 (198.3 to 222.2) | 527 ms (505 to 544) |
| 8 | Gateway | 60 | 0 | 210.4 (199.9 to 225) | 1733 ms (1611 to 1751) |
| 12 | Gateway | 45 | 15 | 210.3 (205.1 to 211.4) | 1891 ms (1562 to 1944) |

- **The gateway adds about 60 ms to a whole answer** with one client, and about 75 ms with four. The first byte came after 64 ms (63 to 65) with one client and 92 ms (90 to 99) with four, by the usage log. When the first text came was not measured, because the first piece of an answer can be empty.
- **More clients than 4 only wait longer.** The speed stays the same. With 12 clients, the queue was full for 15 of 60 chats, and the gateway refused them at once and said when to try again.
- **Nothing was lost.** In each round, k6 and the usage log counted the same number of whole answers and tokens through the gateway.
- **The gateway has changed since.** These runs were on the commit below. After it, the gateway began to close the connection when a streamed answer ends. What that costs with the real model was not measured.

## How it was done

The model runs were `load/model.sh <round> <folder>` and the gateway runs `load/gateway.sh <round> <folder>`, for the rounds 1 to 3 on commit `71003260af9aaa1c4975bf402206d70a9ac2d28a`. The cache runs were `load/cache.sh <file> 4:671088640 8:671088640 8:1342177280 8:1342177280 8:671088640 4:671088640` on commit `26ff5b86fc498a844798d47f5b5c294a8671c32d`. The gateway runs used k6 2.4.0.

This rule was written before the rounds. A setting becomes the default if all of this holds:

1. One copy uses at most 5 GiB and its largest process at most 4 GiB.
2. With as many clients as it runs at once, 95% of the requests get the first token within 2 seconds and the next ones at 50 ms per token or faster.
3. It gets at most two fewer right answers.
4. It gives at least 10% more tokens per second at 8 clients, or at least three more right answers.

A difference counts only if the ranges do not overlap. `requests-8` and `requests-8-cache` meet points 2, 3 and 4 and break point 1. For point 2, each of their 32 requests in each round got the first token within 1.9 seconds and the next ones at 43 ms or faster. `context-8192` and `8-bit` break point 1 too.

- **On battery.** The Mac was in use and ran on battery the whole time, from 80% to 35% in the rounds and down to 27% in the cache runs. The earlier numbers with the charger, such as 224 tokens per second for four clients in [the choice of model](decisions.md#the-demo-uses-qwen3-with-4-billion-parameters), are not comparable. Before a run, other programs and the screen used up to 38% of the GPU. Each saved run of the rounds has the battery, the free memory and the load before and after it. The cache runs have them only from before.
- **No swap, and no memory warning at the checks.** The scripts check the Mac at the start, after each setting and after each gateway round, and stop if something is wrong. macOS counts what it writes to swap, and the count did not change between the checks. A warning that came and went between two checks would not have been seen.
- **One start is not counted.** The first try of round 1 stopped after three settings, because the script allowed only 10% use of the GPU before a run. The limit is now 50%, and all three rounds were run after that change.
- **Small differences are noise.** `context-8192` looks 12% faster than `baseline` at 8 clients, although neither a longer context nor a bigger cache should make short requests faster there. Compared with `context-8192` instead, `requests-8` is still 17% faster and `requests-8-cache` 44%.
- **The order changed** in each round, so that a Mac that gets warmer does not always slow down the same setting.
- **The 20 questions are the ones for development**, and not the 50 that decide about a version. All the 4-bit settings got the same 18 right in each round.

## What was not measured

- 8 requests at once through the gateway, whose own limit is 4.
- Two copies side by side with another setting than today's. A release needs both at once.
- A cache between 640 and 1280 MiB. Eight requests of 640 tokens need about 720 MiB.
- The prefix cache. It stays off, because it could show one team that another had sent the same text.
