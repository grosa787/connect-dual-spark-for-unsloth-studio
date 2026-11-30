**English** | [Русский](dfly2-benchmarks-2026-11-30.ru.md) · [DFly2 setup](dfly2.md) · [Benchmark data](dfly2-benchmarks-2026-11-30.json)

# DFly2 benchmarks on three DGX Sparks, 30 November 2026

On the long prompts, the final managed DFly2 profiles improved prefill by **32.25% for GLM** and **18.57% for DeepSeek**, and generation by **12.12%** and **3.95%**, against the original installation. Against the updated stock runtime, GLM generation gained **1.12%** and DeepSeek generation lost **11.67%**.

## Configuration and method

The three GB10 nodes used 200 Gbit/s ConnectX-7 links, Ethernet MTU 9000 and RoCEv2 RDMA MTU 4096. The final managed runs used Unsloth `2026.11.12`, Unsloth Zoo `2026.11.13`, and llama.cpp `b12827-mix-034de92` at `27ded53d092fdcefcae41209805c6c3ff285b058`. The benchmark data records the engine and Studio patch hashes. [Cluster network validation](third-spark-2026-10-31.md) · [Unsloth release](https://github.com/unslothai/llama.cpp/releases/tag/b12827-mix-034de92)

All profiles used the same target files, F16 target KV, context 1,048,576 and four slots sharing one KV pool. DeepSeek kept lazy Engram loading. Original and updated stock profiles used Zoo `2026.10.11` and `2026.11.12`, respectively, with `2048/512`, GLM MTP and DeepSeek DSpark. The final DFly2 profiles used depth two and batch/ubatch `4096/512`. GLM used a `33/31/36` split and draft device `RPC1`. DeepSeek used `30/33/37` and `CUDA0`, with 30.881/23.201/11.784 GiB available on the three nodes after warmup. These timings compare complete launch profiles.

The fixtures repeat a synthetic field-notebook passage and ask for a summary; these timings are not a coding-quality benchmark.

Each profile ran four cases in the same order through the native llama-server completion endpoint after loading through Studio. The final model load used the managed API and saved settings. Within each case the rendered prompt SHA-256 and actual token count matched across all three profiles. Every run reported zero cached prompt tokens, 128 output tokens and no truncation. Prefill (PP) uses total input tokens divided by total prefill time. Generation (TG) uses 127 timed steps per 128 output tokens, matching native timing. Rates exclude Studio proxy time and chat templating.

| Target and actual input length | Original PP / TG | Updated stock PP / TG | Managed DFly2 PP / TG | Change vs original PP / TG | Change vs updated PP / TG |
| --- | ---: | ---: | ---: | ---: | ---: |
| GLM Q6_K, 844–886 | 134.14 / 10.54 | 127.84 / 14.11 | 197.00 / 13.56 | +46.86% / +28.70% | +54.10% / −3.91% |
| GLM Q6_K, 6,431–6,473 | 263.41 / 11.87 | 289.17 / 13.16 | 348.35 / 13.31 | +32.25% / +12.12% | +20.46% / +1.12% |
| DeepSeek UD-Q2_K_XL, 862–904 | 144.69 / 16.12 | 140.77 / 19.40 | 161.86 / 18.27 | +11.86% / +13.32% | +14.98% / −5.86% |
| DeepSeek UD-Q2_K_XL, 6,448–6,490 | 349.10 / 17.51 | 366.62 / 20.61 | 413.92 / 18.20 | +18.57% / +3.95% | +12.90% / −11.67% |

## Million-token input and streaming

Both Studio SSE runs used Zoo `2026.11.12`, draft `RPC1`, depth two and `4096/512`. With zero cached tokens, each produced 128 output tokens without input truncation. The original runtime had no million-token measurement.

| Model and API | Input | Prefill seconds / tok/s | TG tok/s | Draft accepted/proposed | Wall seconds (minutes) |
|---|---:|---:|---:|---:|---:|
| GLM `/v1/completions` | 1,000,000 | 5,165.328 / 193.60 | 10.51 | 69/115 | 5,178.46 (86.3) |
| DeepSeek `/v1/responses` | 1,000,064 | 7,769.479 / 128.72 | 11.80 | 71/112 | 7,783.065 (129.7) |

GLM used split `33/31/36`. DeepSeek used `30/33/37` and the same three-GPU backend throughout. DeepSeek's 248 progress events were followed by reasoning at 7,772.281 s. `response.incomplete` reported `max_output_tokens` at the 128-token cap. The stream matched the terminal snapshot and contained zero visible text. The final DeepSeek `CUDA0` drafter was measured on the matched shorter prompts above.

A GLM Responses HTTP pilot delivered 12 progress events for 33,925 input tokens in 88.554 s and passed a 60-second event-idle deadline. A full-duration Codex run remains unverified.

## Verification and limits

- Both final API profiles passed seven runtime and feature checks on Zoo `2026.11.13`, covering text, reasoning, streamed tools with round-trip, images, video, cancellation and concurrency. UI loading was checked separately. The resolved `spec_drafter_kind=dfly2` and native execution identify DFly2 because requested `speculative_type` is null with advanced arguments. The GLM video prompt requested only two words after a correct answer in prose. The exact `red blue` assertion stayed in place.
- With a vision projector, the million-token completion test sends a calibrated string through the multimodal route. The initial token-array request failed that route's string requirement. A Responses terminal event with `max_output_tokens` is valid when the requested budget is reached. Idle-slot counters reset after release, so matching Responses usage and acceptance to native execution requires the per-task log.
- `python3 -B -m unittest discover -s tests` passed 167 tests. `PYTHONPATH=desktop python3 -B -m unittest discover -s desktop/tests` ran 75 tests with two local PyYAML skips. Both skipped tests passed on the head node with PyYAML. Independent CPU math checked 105 candidates and 26,880 logits. Four RPC cache cases passed alongside the expected unpatched failure, and 14 pinned Studio source checks passed. [Native math checks](../tests/native_dfly2/README.md) · [RPC checks](../tests/native_rpc_cache/README.md) · [Studio source checks](../tests/studio_dfly2/README.md)
- Three vendor package metadata issues remain unresolved. Training and broad model-quality benchmarks were outside this validation.

A separate live control on both installed RPC workers produced `GRAPH_COMPUTE → GRAPH_RECOMPUTE` for the same nonzero UID, with exact output after changing the input and active RDMA. The data file includes the library hashes and numeric results.
