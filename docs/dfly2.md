**English** | [Русский](dfly2.ru.md) · [Spark Link instructions](../desktop/README.md)

# DFly2 on three DGX Sparks

Spark Link integrates native `draft-dfly2` into the managed llama.cpp CUDA/RPC runtime for two target GGUF variants. The final profiles were verified with Unsloth `2026.11.12`, Unsloth Zoo `2026.11.13` and llama.cpp `b12827-mix-034de92`, source commit `27ded53d092fdcefcae41209805c6c3ff285b058`. The engine gate checks the full source commit, and the Studio `2026.11.12` patch checks exact backend file hashes. [Unsloth llama.cpp release](https://github.com/unslothai/llama.cpp/releases/tag/b12827-mix-034de92)

| Target GGUF | Variant | Source drafter checkpoint |
| --- | --- | --- |
| `orcarouter/GLM-5.3-Flash-Uncensored-GGUF` | `Q6_K` | [AngelSlim/GLM-5.3-Flash-DFly2-B6, revision `d714f8ede02e9a2952b6a39ec7daee2db5949a94`](https://huggingface.co/AngelSlim/GLM-5.3-Flash-DFly2-B6/tree/d714f8ede02e9a2952b6a39ec7daee2db5949a94) |
| `unsloth/DeepSeek-V4.1-Flash-1017-GGUF` | `UD-Q2_K_XL` | [AngelSlim/DS-V4.1-Flash-DFly2-B6, revision `d08e55a6897b1974307ea9771038838de5986e66`](https://huggingface.co/AngelSlim/DS-V4.1-Flash-DFly2-B6/tree/d08e55a6897b1974307ea9771038838de5986e66) |

DFly2 proposes a block using the target's cached attention rows and sparse index selections. The draft context allocates zero separate KV cache. The drafter still needs its own weights and bounded working buffers, and the target needs verification and rollback buffers. The target sampler verifies proposals and preserves the target's sampling distribution. Acceptance and throughput depend on the workload, and the sampling guarantee alone does not establish benchmark quality for every workload. [DFly2 paper](https://arxiv.org/abs/2611.34776) · [Engine patch](../dual_spark/patches/dfly2-b12827.patch)

The tested compact GLM draft uses `Q4_K` for the nine routed-expert tensors in the auxiliary drafter. All other draft tensors retain their original bytes. It keeps the target on the original `Q6_K` weights with F16 target KV. The DeepSeek profile keeps its original `UD-Q2_K_XL` target weights and F16 target KV.

## Install or update

On the head node, use a Spark Link build that bundles the DFly2 helpers and patches. Follow the standard app installation for a new cluster. On an existing cluster, unload the model in Studio and choose **Updates → Update Studio and RPC**. The update uses the official Unsloth updater, applies the version-matched Studio integration, then reconciles the CUDA/RDMA runtime for each configured worker. [App installation](../desktop/README.md) · [Update workflow](../desktop/spark_link/jobs.py)

For a separate two-device CLI installation, the existing commands are `connect-dual-spark install`, `connect-dual-spark update-unsloth`, `connect-dual-spark status` and `connect-dual-spark check`. The app manages the three-device topology. [CLI instructions](../README.md)

## Load in Studio

Use a local DFly2 GGUF matched to the exact target. The published checkpoints above are Safetensors. To convert one, use the converter from the selected, patched llama.cpp source with the first shard of the target GGUF. The converter reads its tokenizer and architecture metadata. Supply the local source directory and file paths in these variables.

```bash
LLAMA_CPP_DIR="$HOME/.local/share/connect-dual-spark/fastload/current/source"
STUDIO_PYTHON="$HOME/.unsloth/studio/unsloth_studio/bin/python"
"$STUDIO_PYTHON" "$LLAMA_CPP_DIR/convert_hf_to_gguf.py" "$DRAFT_CHECKPOINT_DIR" \
  --target-model-dir "$TARGET_GGUF_FIRST_SHARD" \
  --outtype bf16 --outfile "$DRAFT_GGUF"
```

For **GLM only**, the BF16 converter output is about 19.3 GiB and is not the compact drafter used in the 1M-context test. To reproduce that drafter, set `GLM_DRAFT_Q4` to a new output path and run the commands below. They build a CPU `llama-quantize` in a separate directory and generate an anchored, escaped type rule for each non-expert tensor from the BF16 GGUF metadata. The nine routed-expert tensors use `Q4_K`; the other 85 retain their original types. `STUDIO_PYTHON` uses the installed Studio environment with the `gguf-py` dependencies, including NumPy, tqdm, PyYAML and requests; `PYTHONPATH` points it to the `gguf-py` shipped with the same patched source.

```bash
(
  set -eu
  : "${LLAMA_CPP_DIR:?}" "${STUDIO_PYTHON:?}" "${DRAFT_GGUF:?}" "${GLM_DRAFT_Q4:?}"
  QUANT_BUILD_DIR="${QUANT_BUILD_DIR:-$PWD/dfly2-quant-build}"
  NONEXPERT_TYPES_FILE="${GLM_DRAFT_Q4}.nonexpert-types.txt"
  test ! -e "$GLM_DRAFT_Q4"
  test ! -e "$GLM_DRAFT_Q4.partial"
  cmake -S "$LLAMA_CPP_DIR" -B "$QUANT_BUILD_DIR" \
    -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=OFF -DGGML_METAL=OFF
  cmake --build "$QUANT_BUILD_DIR" --target llama-quantize --parallel 12
  PYTHONPATH="$LLAMA_CPP_DIR/gguf-py${PYTHONPATH:+:$PYTHONPATH}" \
    "$STUDIO_PYTHON" - "$DRAFT_GGUF" "$NONEXPERT_TYPES_FILE" <<'PY'
import re
import sys
from pathlib import Path
from gguf import GGUFReader

tensors = GGUFReader(sys.argv[1]).tensors
expert = re.compile(r'blk\.[0-2]\.ffn_(?:down|gate|up)_exps\.weight')
expected = {f'blk.{layer}.ffn_{part}_exps.weight'
            for layer in range(3) for part in ('down', 'gate', 'up')}
names = [tensor.name for tensor in tensors]
if len(names) != 94 or len(set(names)) != 94 or {name for name in names if expert.fullmatch(name)} != expected:
    raise SystemExit('Unexpected GLM drafter tensor names; refusing quantization')
if any(tensor.tensor_type.name not in ('F32', 'BF16') for tensor in tensors):
    raise SystemExit('Expected the original F32/BF16 converter output')
with Path(sys.argv[2]).open('x', encoding='utf-8') as output:
    for tensor in tensors:
        if not expert.fullmatch(tensor.name):
            output.write('^' + re.escape(tensor.name) + '$=' + tensor.tensor_type.name.lower() + '\n')
PY
  "$QUANT_BUILD_DIR/bin/llama-quantize" --pure \
    --tensor-type-file "$NONEXPERT_TYPES_FILE" \
    "$DRAFT_GGUF" "$GLM_DRAFT_Q4.partial" Q4_K_S 12
  mv "$GLM_DRAFT_Q4.partial" "$GLM_DRAFT_Q4"
  sha256sum "$GLM_DRAFT_Q4"
)
```

The recorded compact GLM file is **6,804,446,880 bytes** with SHA-256 `6ae08e1b4e1732587dc3d89c2c4aa576a715dcfc47130beaa36fb562b6198531`. Use `GLM_DRAFT_Q4` as the Studio draft path below; a different checksum is not the identical tested artifact. DeepSeek uses its BF16 converter output and does not use this GLM recipe.

In Studio, select the target variant and set context `1048576`, four slots sharing unified `f16` KV, batch `4096` and ubatch `512`. Keep vision enabled. Use the model's configured Spark Link placement to set the target split in device order `CUDA0`, `RPC0`, `RPC1`. Set the drafter device separately in the advanced llama.cpp arguments.

| Tested target | Target layer split | Drafter device | Draft depth |
| --- | --- | --- | ---: |
| GLM Q6_K | `33/31/36` | `RPC1` | 2 |
| DeepSeek UD-Q2_K_XL | `30/33/37` | `CUDA0` | 2 |

For GLM, use the local compact draft file.

```text
--spec-type draft-dfly2 --spec-draft-model /path/to/glm-draft.gguf --spec-draft-n-max 2 --spec-draft-device RPC1 --spec-draft-ngl all --fit-target 2048
```

For DeepSeek, use its local draft file and keep on-demand Engram loading.

```text
--spec-type draft-dfly2 --spec-draft-model /path/to/deepseek-draft.gguf --spec-draft-n-max 2 --spec-draft-device CUDA0 --spec-draft-ngl all --fit-target 2048 --lazy-mode on
```

Leave the Studio speculation selector on **Auto** and leave its dedicated draft depth unset so Studio keeps the native DFly2 flags. Open Run settings using the gear on the exact **On Device → model → quantization** row, enable **Always load with these settings**, and save the profile. The picker reads a browser-local preset as well as the server's saved API settings. The gear beside an already loaded API model can refer to its snapshot path, which is a different preset key from the repository ID. A named speculation mode other than Auto, or a value in the dedicated draft-depth field, takes precedence over inherited native speculation flags. [Studio patch](../dual_spark/patches/studio-dfly2-2026.11.12.patch)

The same advanced flags can be passed as one token per `llama_extra_args` entry in `POST /api/inference/load`. For saved settings, use `GET` and `PUT /api/settings/openai-auto-switch/overrides` with the model and variant binding from Studio. See the installed Studio's `/openapi.json` for the request schema. Set `speculative_type` to `auto` or omit it and leave `spec_draft_n_max` unset when inheriting a saved native profile. Auto uses DFly2 when the effective settings contain these native flags and a compatible local draft. [Saved settings implementation](../dual_spark/patches/studio-dfly2-2026.11.12.patch)

## Verify installation and recovery

Check the managed release on the head for both worker pairs. With the installed helper and each pair's configuration path, run the following for each pair. A compatible managed release reports `state: current` and `dfly2: active`.

```bash
python3 "$FASTLOAD_MANAGER" status --config "$PAIR_CONFIG"
```

After a model load, check `spec_drafter_kind` is `dfly2` in Studio's load or status response. `speculative_type` represents the requested UI mode and can be null when advanced arguments select the native method. Verify `--spec-type draft-dfly2` in the actual child command, plus the actual context, four slots, F16 target KV and all three devices in the llama-server log. Generate text and look for positive proposed and accepted token counts. Check reasoning, tools, image and video input through the UI and API before relying on that profile. With unified KV, the four slots share the total context budget. A reported context of `1048576` establishes the configured limit. A full-length request needs its own test.

Fastload builds in a staged release and checks source, patch and binary hashes before selecting it. A live model can defer promotion. Build or worker verification failures preserve or restore the previous selection. The desktop Updater also snapshots the managed Studio runtime and database for recovery. If the source commit changes, Fastload reports DFly2 as `unsupported-source` and maintains the compatible RPC build for that source. If a file differs from the supported Studio hashes or the engine patch fails to apply, the update reports source drift. Inspect the update log and repeat the managed update after restoring a supported bundle. [Studio reconciliation](../dual_spark/studio_dfly2.py) · [Fastload manager](../dual_spark/fastload_manager.py)

From a checkout, run the lifecycle and release-manager checks without a Spark cluster.

```bash
python3 -B -m unittest discover -s tests -p test_studio_dfly2_lifecycle.py
python3 -B -m unittest discover -s tests -p test_fastload_manager.py
PYTHONPATH=desktop python3 -B -m unittest discover -s desktop/tests -p test_update_recovery.py
```

The offline [native math regression](../tests/native_dfly2/README.md) compares both draft graphs with independent NumPy references before target verification. The [RPC cache regression](../tests/native_rpc_cache/README.md) checks buffer-free invalidation, real cache reuse and the 1024-entry limit against a pristine CPU RPC worker. Both accept the pinned source and use temporary build directories.

The [Studio source regression](../tests/studio_dfly2/README.md) verifies the exact patched backend and tests saved settings, memory accounting and Responses streaming. During GGUF prefill, `/v1/responses` sends `response.in_progress` only when the native processed-token count advances. This gives event-based SSE clients progress while the model is processing a long prompt. A stalled or repeated counter does not renew the wait limit.

## Performance

On three DGX Sparks, the matched prompts contained about 6,400 input tokens and generated 128 tokens per run with zero cached prompt tokens. Rates are in tokens per second, listed as prefill (PP) / generation (TG). The original and updated stock profiles used MTP for GLM and DSpark for DeepSeek.

| Target | Original PP / TG | Updated stock PP / TG | Managed DFly2 PP / TG | Change vs original PP / TG | Change vs updated PP / TG |
| --- | ---: | ---: | ---: | ---: | ---: |
| GLM Q6_K | 263.41 / 11.87 | 289.17 / 13.16 | 348.35 / 13.31 | +32.25% / +12.12% | +20.46% / +1.12% |
| DeepSeek UD-Q2_K_XL | 349.10 / 17.51 | 366.62 / 20.61 | 413.92 / 18.20 | +18.57% / +3.95% | +12.90% / −11.67% |

DeepSeek generated 11.67% slower with DFly2 than with updated stock DSpark on these prompts. The rates compare complete launch profiles, and DFly2 performance varies with workload and settings. Separate capacity tests processed at least one million input tokens on both models using Zoo `2026.11.12` and draft device `RPC1`. The table measures the final Zoo `2026.11.13` profiles above. [Benchmark report](dfly2-benchmarks-2026-11-30.md) · [Benchmark data](dfly2-benchmarks-2026-11-30.json)
