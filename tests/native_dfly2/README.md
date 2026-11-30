# Native DFly2 math regression

This offline check compares logits produced by the patched llama.cpp CPU graph with independent NumPy implementations of GLM-5.3 and DeepSeek-V4.1 DFly2. It generates small deterministic GGUF fixtures locally and reads each set of draft logits immediately before argmax. The harness stops before target verification.

## Run

Install Python 3.12 or newer, NumPy, Git, CMake and a C/C++ compiler. Supply the [Unsloth b12827-mix-034de92 source release](https://github.com/unslothai/llama.cpp/releases/tag/b12827-mix-034de92) as its release tarball, an extracted source directory, or a clean Git checkout at commit `27ded53d092fdcefcae41209805c6c3ff285b058`.

From the repository root, run this command once the prerequisites and pinned source are available.

```sh
python3 tests/native_dfly2/run.py --source /path/to/llama.cpp-b12827-mix-034de92
```

The runner checks the archive or source receipts and the repository patch SHA-256, applies the patch in a temporary copy, builds CPU libraries, and removes its work directory when it exits. Use `--jobs N` to set build parallelism. The fixtures are generated locally and run on CPU.

The test compares actual proposals and pre-argmax logits with absolute tolerance `2e-5`. It checks GLM KPool visibility, DeepSeek window and compressed-cache addressing, Q8_0 Hadamard inversion, and trimmed DeepSeek logits against the prefix of the full B6 graph. The synthetic fixtures exercise both Flash Attention modes and two cache streams. CUDA, RPC, real checkpoint acceptance, long-context operation and throughput are outside this check.

The equations follow [the GLM and DeepSeek MLA references in AngelSpec](https://github.com/Tencent/AngelSpec) and the [DFly2 paper](https://arxiv.org/abs/2611.34776).

## Кратко по-русски

Передайте исходники указанного релиза командой выше. Тест создаёт маленькие GGUF с синтетическими весами, собирает CPU-версию llama.cpp во временном каталоге и сравнивает логиты и токены драфтера с NumPy до верификации целевой моделью. После подготовки исходников и зависимостей тест запускается локально на CPU.
