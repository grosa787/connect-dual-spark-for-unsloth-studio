# Studio DFly2 regressions

Run with Python 3.11 or newer and the standard library. Supply the `studio/backend` directory from Unsloth Studio 2026.11.12 with the repository's Studio DFly2 patch applied.

From the repository root:

```sh
python3 -S tests/studio_dfly2/run.py --backend /path/to/studio/backend
```

The runner checks SHA-256 for the three patched source files and the three unchanged argument helpers before evaluating source definitions. A missing file or different revision is an error. The explicit runner executes all 14 checks. Regular `unittest` discovery omits this suite because it requires a pinned backend path.

Nine tests cover persisted model settings, GGUF draft metadata, and memory accounting. Five tests exercise the Responses route with simulated llama-server traffic, including prefill deadlines, SSE completion ordering, and cancellation. The run reads backend source, uses temporary GGUF fixtures, and needs only CPU.
