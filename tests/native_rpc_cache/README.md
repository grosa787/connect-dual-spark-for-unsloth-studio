# Native RPC graph-cache regression

This offline CPU test exercises the repository's actual `dual_spark.fastload.patch_rpc_source` transformation against a pristine RPC worker from Unsloth llama.cpp **b12827-mix-034de92**, commit `27ded53d092fdcefcae41209805c6c3ff285b058`. It requires Python 3.12+, Git, CMake, and a C/C++ compiler; it does not require NumPy, CUDA, a model, or a remote host.

Supply the exact [source release](https://github.com/unslothai/llama.cpp/releases/tag/b12827-mix-034de92), either as its source tarball, an extracted directory, or a clean Git checkout. The archive SHA-256 is `35eff1ee2e3cd367c2edced7344d374bb28d73fab354d6c255c61d0723063871`. Extracted sources must match the existing `tests/native_dfly2/source-sha256.json` receipt and the additional RPC source hashes in `run.py`.

```bash
python3 tests/native_rpc_cache/run.py --source /path/to/pinned-source.tar.gz --jobs 8
```

The runner copies the source to a temporary directory, builds a statically linked unmodified CPU RPC worker, applies the actual fastload transformation to the copied client source, and builds the client. It starts the worker on a temporary loopback TCP port and checks graph reuse, invalidation after freeing a buffer, 1024-entry eviction and cross-device invalidation. It verifies both numerical results and RPC debug traces. Temporary files are deleted when it exits.

To confirm the regression detects the original bug as well, add `--check-unpatched`. This first runs the unmodified client and expects it to fail with the server reporting that graph UID 1 was not found after a buffer free. The default run tests only the patched client.
