"""Stable identities and the narrow RPC source patch used by fastload."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Mapping, Sequence


_BUILD_INFO = Path("BUILD_INFO.txt")
_PREBUILT_INFO = Path("UNSLOTH_PREBUILT_INFO.json")
_RPC_SOURCE = Path("ggml/src/ggml-rpc/ggml-rpc.cpp")
_LLAMA_SERVER = Path("build/bin/llama-server")
_RPC_LIBRARY = Path("build/bin/libggml-rpc.so")

_RPC_CACHE_FUNCTION = """static bool rpc_use_hash_cache(const ggml_tensor * tensor, size_t size) {
    return size > HASH_THRESHOLD && tensor->buffer->usage == GGML_BACKEND_BUFFER_USAGE_WEIGHTS;
}"""

_RPC_CACHE_FUNCTION_V2 = """static bool rpc_use_hash_cache(const rpc_dispatcher & dispatcher, const ggml_tensor * tensor, size_t size) {
    return dispatcher.get_send_tensor_hash() && size > HASH_THRESHOLD && tensor->buffer->usage == GGML_BACKEND_BUFFER_USAGE_WEIGHTS;
}"""

_PATCHED_RPC_CACHE_FUNCTION = """static bool rpc_use_hash_cache(const ggml_tensor * tensor, size_t size) {
    if (std::getenv("GGML_RPC_NO_HASH_CACHE")) {
        static const bool logged = []() {
            GGML_LOG_INFO("Connect Dual Spark: RPC hash cache disabled by GGML_RPC_NO_HASH_CACHE\\n");
            return true;
        }();
        (void) logged;
        return false;
    }
    return size > HASH_THRESHOLD && tensor->buffer->usage == GGML_BACKEND_BUFFER_USAGE_WEIGHTS;
}"""

_RPC_DEVICE_INTERFACE = "static const struct ggml_backend_device_i ggml_backend_rpc_device_i = {"
_RPC_HOST_BUFFER_DISABLED = "/* .host_buffer           = */ false,"
_RPC_HOST_BUFFER_NULL = "/* .get_host_buffer_type = */ NULL,"
_RPC_HOST_BUFFER_GETTER = """static ggml_backend_buffer_t ggml_backend_rpc_host_buffer_alloc(ggml_backend_buffer_type_t buft, size_t size) {
    // DirectIO aligns the base pointer before reading a full staging chunk.
    // The loader's chunk includes 2 * file_alignment, so one extra chunk is
    // sufficient slack for every supported alignment. CPU malloc leaves the
    // unused virtual padding untouched; only the staging data becomes resident.
    if (size > SIZE_MAX / 2) {
        return nullptr;
    }
    auto * buffer = ggml_backend_buft_alloc_buffer(ggml_backend_cpu_buffer_type(), size * 2);
    if (buffer != nullptr) {
        buffer->buft = buft;
    }
    return buffer;
}

static ggml_backend_buffer_type_t ggml_backend_rpc_device_get_host_buffer_type(ggml_backend_dev_t dev) {
    GGML_UNUSED(dev);
    static ggml_backend_buffer_type host_type = []() {
        ggml_backend_buffer_type result = *ggml_backend_cpu_buffer_type();
        result.iface.alloc_buffer = ggml_backend_rpc_host_buffer_alloc;
        return result;
    }();
    return &host_type;
}

"""
_RPC_GRAPH_COMPUTE = "void rpc_dispatcher::graph_compute(uint32_t device, const ggml_cgraph * cgraph) {"
_RPC_UNCACHED_GRAPH = """
    // UID zero is the existing RPC protocol's uncached-graph path. Copy only
    // the graph descriptor: tensor data and the caller's UID remain unchanged.
    ggml_cgraph uncached_graph;
    if (std::getenv("GGML_RPC_NO_GRAPH_CACHE")) {
        uncached_graph = *cgraph;
        uncached_graph.uid = 0;
        cgraph = &uncached_graph;
    }
"""

_RPC_GRAPH_GENERATION_EDITS = (
    (
        "    void busy_spin_release();\n    void graph_compute(uint32_t device, const ggml_cgraph * cgraph);",
        "    void busy_spin_release();\n    void free_buffer(uint64_t remote_ptr);\n    void graph_compute(uint32_t device, const ggml_cgraph * cgraph);",
    ),
    (
        "    std::unordered_map<uint32_t, std::unordered_set<uint64_t>> graph_uids;",
        "    uint64_t graph_generation = 0;\n    std::unordered_map<uint32_t, std::unordered_map<uint64_t, uint64_t>> graph_generations;",
    ),
    (
        "static void ggml_backend_rpc_buffer_free_buffer(ggml_backend_buffer_t buffer) {",
        """void rpc_dispatcher::free_buffer(uint64_t remote_ptr) {
    std::lock_guard<std::mutex> lock(graph_mutex);
    call<RPC_CMD_FREE_BUFFER>({ remote_ptr });
    // The server invalidates all graphs on this connection but keeps their UIDs for eviction.
    ++graph_generation;
}

static void ggml_backend_rpc_buffer_free_buffer(ggml_backend_buffer_t buffer) {""",
    ),
    (
        "    ctx->dispatcher->call<RPC_CMD_FREE_BUFFER>({ ctx->remote_ptr });",
        "    ctx->dispatcher->free_buffer(ctx->remote_ptr);",
    ),
    (
        "    auto & device_graph_uids = graph_uids[device];\n    bool reuse = cgraph->uid != 0 && device_graph_uids.count(cgraph->uid) > 0;",
        "    auto & device_graphs = graph_generations[device];\n    const auto it = device_graphs.find(cgraph->uid);\n    const bool reuse = it != device_graphs.end() && it->second == graph_generation;",
    ),
    (
        """            if (device_graph_uids.size() >= GRAPH_CACHE_MAX) {
                LOG_DBG("[%s] clearing graph cache for device %u (%zu entries)\\n",
                        __func__, device, device_graph_uids.size());
                device_graph_uids.clear();
            }
            device_graph_uids.insert(cgraph->uid);""",
        """            if (device_graphs.size() >= GRAPH_CACHE_MAX) {
                LOG_DBG("[%s] clearing graph cache for device %u (%zu entries)\\n",
                        __func__, device, device_graphs.size());
                device_graphs.clear();
            }
            device_graphs[cgraph->uid] = graph_generation;""",
    ),
)

_RPC_GRAPH_INVALIDATION = """    for (auto & sgs : stored_graphs) {
        for (auto & sg : sgs) {
            sg.second.graph = nullptr;
        }
    }"""


@dataclass(frozen=True)
class UpstreamIdentity:
    """Immutable identity of one complete installed Unsloth llama.cpp tree."""

    release_tag: str
    source_commit: str
    build_info_sha256: str
    prebuilt_info_sha256: str
    rpc_source_sha256: str
    llama_server_sha256: str
    rpc_library_sha256: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _read_stable(path: Path) -> bytes:
    try:
        before = path.stat()
        data = path.read_bytes()
        after = path.stat()
    except OSError as exc:
        raise ValueError(f"Missing or unreadable installed file: {path}") from exc
    before_identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    after_identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if before_identity != after_identity or len(data) != after.st_size:
        raise ValueError(f"Installed tree changed while reading: {path}")
    return data


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_commit(build_info: str) -> str:
    matches = re.findall(r"(?im)^source commit:\s*([0-9a-f]{7,64})\s*$", build_info)
    if len(matches) != 1:
        raise ValueError("BUILD_INFO.txt must contain exactly one source commit")
    return matches[0].lower()


def read_upstream_identity(root: Path) -> UpstreamIdentity:
    """Read and validate the installed metadata, source, and runtime hashes."""

    root = Path(root)
    build_info_path = root / _BUILD_INFO
    prebuilt_info_path = root / _PREBUILT_INFO
    rpc_source_path = root / _RPC_SOURCE
    llama_server_path = root / _LLAMA_SERVER
    rpc_library_path = root / _RPC_LIBRARY

    build_info_bytes = _read_stable(build_info_path)
    prebuilt_info_bytes = _read_stable(prebuilt_info_path)
    rpc_source_bytes = _read_stable(rpc_source_path)
    llama_server_bytes = _read_stable(llama_server_path)
    rpc_library_bytes = _read_stable(rpc_library_path)

    try:
        build_info = build_info_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("BUILD_INFO.txt is not valid UTF-8") from exc
    try:
        prebuilt_info = json.loads(prebuilt_info_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("UNSLOTH_PREBUILT_INFO.json is not valid JSON") from exc
    if not isinstance(prebuilt_info, dict):
        raise ValueError("UNSLOTH_PREBUILT_INFO.json must contain an object")

    release_tag = prebuilt_info.get("release_tag")
    marker_commit = prebuilt_info.get("source_commit")
    if not isinstance(release_tag, str) or not release_tag.strip():
        raise ValueError("UNSLOTH_PREBUILT_INFO.json is missing release_tag")
    if not isinstance(marker_commit, str) or not re.fullmatch(r"[0-9a-fA-F]{7,64}", marker_commit.strip()):
        raise ValueError("UNSLOTH_PREBUILT_INFO.json is missing a valid source commit")

    source_commit = _source_commit(build_info)
    if marker_commit.strip().lower() != source_commit:
        raise ValueError("Installed source commit metadata is inconsistent")

    return UpstreamIdentity(
        release_tag=release_tag.strip(),
        source_commit=source_commit,
        build_info_sha256=_sha256(build_info_bytes),
        prebuilt_info_sha256=_sha256(prebuilt_info_bytes),
        rpc_source_sha256=_sha256(rpc_source_bytes),
        llama_server_sha256=_sha256(llama_server_bytes),
        rpc_library_sha256=_sha256(rpc_library_bytes),
    )


def patch_rpc_source(text: str) -> str:
    """Bypass slow weight hashing and expose bounded asynchronous RPC staging.

    The native model loader already supplies aligned chunks, a bounded buffer
    ring and event barriers. Advertising a CPU host buffer lets it use that
    path instead of staging and sending an entire tensor synchronously. Model
    data, tensor formats and RPC message serialization remain untouched.
    """

    if "GGML_RPC_NO_HASH_CACHE" in text or "Connect Dual Spark: RPC hash cache disabled" in text:
        raise ValueError("RPC source is already patched")
    variants = (
        (_RPC_CACHE_FUNCTION, _PATCHED_RPC_CACHE_FUNCTION),
        (_RPC_CACHE_FUNCTION_V2, _PATCHED_RPC_CACHE_FUNCTION.replace(
            "const ggml_tensor * tensor, size_t size",
            "const rpc_dispatcher & dispatcher, const ggml_tensor * tensor, size_t size",
        ).replace("return size > HASH_THRESHOLD", "return dispatcher.get_send_tensor_hash() && size > HASH_THRESHOLD")),
    )
    if sum(text.count(original) for original, _ in variants) != 1:
        raise ValueError("RPC source drift: expected exactly one supported rpc_use_hash_cache function")
    original, replacement = next(pair for pair in variants if pair[0] in text)
    patched = text.replace(original, replacement, 1)
    if original == _RPC_CACHE_FUNCTION_V2 and _RPC_GRAPH_COMPUTE in text and _RPC_DEVICE_INTERFACE not in text:
        raise ValueError("RPC async staging source drift: missing device interface")
    if _RPC_DEVICE_INTERFACE in text:
        if original == _RPC_CACHE_FUNCTION_V2:
            if (text.count(_RPC_GRAPH_INVALIDATION) != 1
                    or any(text.count(before) != 1 for before, _ in _RPC_GRAPH_GENERATION_EDITS)):
                raise ValueError("RPC graph cache source drift: unsupported generation contract")
            for before, after in _RPC_GRAPH_GENERATION_EDITS:
                patched = patched.replace(before, after, 1)
        expected = (_RPC_DEVICE_INTERFACE, _RPC_HOST_BUFFER_DISABLED, _RPC_HOST_BUFFER_NULL,
                    "/* .async                 = */ true,", "/* .events                = */ true,")
        if any(text.count(marker) != 1 for marker in expected):
            raise ValueError("RPC async staging source drift: unsupported device/host-buffer contract")
        patched = patched.replace(_RPC_HOST_BUFFER_DISABLED, "/* .host_buffer           = */ true,", 1)
        patched = patched.replace(_RPC_HOST_BUFFER_NULL, "/* .get_host_buffer_type = */ ggml_backend_rpc_device_get_host_buffer_type,", 1)
        patched = patched.replace(_RPC_DEVICE_INTERFACE, _RPC_HOST_BUFFER_GETTER + _RPC_DEVICE_INTERFACE, 1)
        if text.count(_RPC_GRAPH_COMPUTE) != 1:
            raise ValueError("RPC graph cache source drift: unsupported dispatcher contract")
        patched = patched.replace(_RPC_GRAPH_COMPUTE, _RPC_GRAPH_COMPUTE + _RPC_UNCACHED_GRAPH, 1)
    return patched


def build_id(identity: UpstreamIdentity, patch_digest: str, cmake_flags: Sequence[str]) -> str:
    """Return a deterministic content identity for one fastload build."""

    payload = {
        "upstream_identity": identity.to_dict(),
        "patch_digest": patch_digest,
        "cmake_flags": list(cmake_flags),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return _sha256(encoded)


def manifest_matches(
    manifest: Mapping[str, object],
    identity: UpstreamIdentity,
    binaries: Mapping[str, Path],
) -> bool:
    """Return whether a manifest describes this upstream tree and these files."""

    if not isinstance(manifest, Mapping):
        return False
    manifest_identity = manifest.get("upstream_identity")
    manifest_binaries = manifest.get("binaries")
    if manifest_identity != identity.to_dict() or not isinstance(manifest_binaries, Mapping):
        return False
    if set(manifest_binaries) != set(binaries):
        return False
    for name, path in binaries.items():
        expected = manifest_binaries.get(name)
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            return False
        try:
            actual = _sha256(_read_stable(Path(os.fspath(path))))
        except (TypeError, ValueError):
            return False
        if actual != expected:
            return False
    return True
