#!/usr/bin/env python3
"""Run Studio DFly2 regressions against the exact patched backend sources."""

from __future__ import annotations

import argparse
import ast
import asyncio
from contextlib import aclosing
from functools import cache
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
import uuid


BACKEND_SHA256 = {
    "core/inference/llama_cpp.py": "c323890fc427c9dcbae7a752589f53b64a84553a3982959f2868143d0047159f",
    "routes/inference.py": "9a01e86ac4eb6629b57b25ddd39b3846b7ce3a615457ada886f5a347d9bd554f",
    "utils/openai_auto_switch_settings.py": "3f8fe35f53c5075833b9daae9e6f1eb1da237cfc964f105ba16a32002851b1d2",
}
# These unchanged modules contain only Python argument/setting helpers and stdlib imports.
SUPPORT_SHA256 = {
    "utils/reasoning_budget.py": "5a29c32957191740c9f86560fab943142920f3ac3dac77692fc3f30a98c5b4d2",
    "core/inference/llama_server_args.py": "96f604094a7a00511294b2368b3667d50814784b1fab82354502c9349d7f303d",
    "core/inference/npu_flm_args.py": "6f5d178e572946429eb90def34a58bb77ae900de6793aa29fe5db32d7385cb77",
}


def read_checked_sources(root):
    sources = {}
    for relative, expected in {**BACKEND_SHA256, **SUPPORT_SHA256}.items():
        path = root / relative
        try:
            source = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"cannot read {path}: {exc.strerror}") from None
        actual = sha256(source).hexdigest()
        if actual != expected:
            raise ValueError(
                f"unsupported Studio source {path}\n  expected SHA-256 {expected}\n  actual SHA-256   {actual}"
            )
        sources[relative] = source
    return sources


def source_selector(root, sources):
    @cache
    def parse(relative):
        return ast.parse(sources[relative], filename=str(root / relative))

    def select(relative, namespace, names, *, class_name=None):
        body = parse(relative).body
        if class_name:
            body = next(node.body for node in body if isinstance(node, ast.ClassDef) and node.name == class_name)
        selected = []
        found = set()
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound = {node.name}
            elif isinstance(node, ast.Assign):
                bound = {target.id for target in node.targets if isinstance(target, ast.Name)}
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                bound = {node.target.id}
            else:
                continue
            if bound & names:
                found.update(bound)
                selected.append(node)
        if missing := names - found:
            raise ValueError(f"missing regression targets in {relative}: {', '.join(sorted(missing))}")
        module = ast.parse("from __future__ import annotations")
        module.body.extend(selected)
        exec(compile(module, str(root / relative), "exec"), namespace)

    return select


def load_support_modules(root, sources):
    for relative in SUPPORT_SHA256:
        name = relative.removesuffix(".py").replace("/", ".")
        module = ModuleType(name)
        sys.modules[name] = module
        exec(compile(sources[relative], str(root / relative), "exec"), vars(module))
    return sys.modules["core.inference.llama_server_args"]


def setup_draft_cases(select, llama_server_args):
    global backend, route, settings_module
    backend = dict(vars(llama_server_args), struct=struct, logger=logging.getLogger(__name__))
    backend["os"] = SimpleNamespace(environ={})
    backend.update(_note_gguf_metadata_read=lambda path: False)
    select("core/inference/llama_cpp.py", backend, {
        "_TARGET_ROLLBACK_SPEC_TYPES", "_accumulated_spec_types", "_extra_args_requests_separate_draft",
        "_kv_bytes_per_elem", "_pad_kv_cells", "_child_spec_env", "_extra_args_set_spec_type",
        "_LOOP_SLOT_ARCHS", "_LOOP_VISIT_ARCHS", "_GGUF_MAX_LAYERS", "_GGUF_MAX_TEXT_BYTES",
        "_GGUF_UINT_WIDTHS", "_CANONICAL_SPEC_MODES", "_LEGACY_SPEC_MODE_MAP", "_canonicalize_spec_mode",
        "_planned_main_cache_types",
    })
    select("core/inference/llama_cpp.py", backend, {
        "_mtp_draft_kv_bytes", "_mtp_draft_compute_bytes", "_estimate_mtp_overhead_bytes",
        "_read_gguf_metadata", "_GGUF_TYPE_SIZE", "_gguf_skip_value", "_gguf_read_array_value",
    }, class_name="LlamaCppBackend")
    backend["LlamaCppBackend"] = type("LlamaCppBackend", (), {
        name: backend[name] for name in (
            "_read_gguf_metadata", "_GGUF_TYPE_SIZE", "_gguf_skip_value", "_gguf_read_array_value",
        )
    })
    sys.modules["core.inference.llama_cpp"] = SimpleNamespace(**backend)
    settings = dict(backend, MAX_CHAT_TEMPLATE_BYTES=1 << 20)
    select("utils/openai_auto_switch_settings.py", settings, {
        "normalize_model_override", "model_override_load_kwargs", "normalize_tensor_split",
        "strip_args_shadowed_by", "resolve_fit_max_seq_length", "keeps_native_dfly2_args",
        "_mlx_kv_quant_of", "_clean_str", "_bounded_int", "_coerce_bool", "_ENGINE_DEFAULTS",
        "MLX_ONLY_SPEC_TYPES", "VALID_SPECULATIVE_TYPES", "DRAFT_N_MAX_SPEC_TYPES",
        "DRAFTER_MODEL_SPEC_TYPES", "SEPARATE_DRAFT_MODEL_SPEC_TYPES", "VALID_KV_CACHE_DTYPES",
        "VALID_LOAD_MODES", "_ENGRAM_PRECISION_RE", "CTX_CHECKPOINTS_MAX", "CACHE_RAM_MIN_MIB",
        "CACHE_RAM_MAX_MIB", "VALID_GPU_MEMORY_MODES", "VALID_MLX_KV_QUANT", "PARALLEL_SLOTS_MIN",
        "PARALLEL_SLOTS_MAX", "BATCH_SIZE_MIN", "BATCH_SIZE_MAX", "MAX_SEQ_LENGTH_CEILING",
        "MAX_CHAT_TEMPLATE_OVERRIDE_BYTES", "MAX_GPU_ID", "VALID_GPU_INDEX_KINDS", "LEGACY_GPU_INDEX_KIND",
    })
    settings_module = SimpleNamespace(**settings)
    sys.modules["utils.openai_auto_switch_settings"] = settings_module
    route = dict(backend)
    select("routes/inference.py", route, {
        "_strip_inherited_extras", "_should_strip_split_mode", "_should_strip_tensor_split",
        "_estimate_spec_mode_terms", "_launched_with",
    })
    for method in ("_mtp_draft_kv_bytes", "_mtp_draft_compute_bytes", "_estimate_mtp_overhead_bytes"):
        setattr(AccountingProbe, method, backend[method])


DFLY2 = ["--spec-type", "draft-dfly2", "--spec-draft-model", "/model/draft.gguf", "--spec-draft-n-max", "5"]
DS_PARK = ["--spec-type", "draft-dspark", "--spec-draft-model", "/model/sidecar.gguf"]


class AccountingProbe:
    _DEFAULT_N_UBATCH = 512
    _COMPUTE_BUFFER_SAFETY = 1.10
    _MTP_DRAFT_COMPUTE_BYTES = 224 * 1024 * 1024
    _DFLASH_DRAFT_COMPUTE_BYTES = 349 * 1024 * 1024
    _embedding_length = 4096
    _kv_lora_rank = 512

    def _compute_activation_width(self):
        return 160000

    def _spec_verify_rows_bytes(self, n_parallel, spec_draft_n_max):
        return 2 * n_parallel * spec_draft_n_max * 100000 * 4

    def _rollback_state_bytes(self, n_parallel):
        return n_parallel * 1048576

    def _draft_backend_for(self, path):
        return SimpleNamespace(
            _dfly2_block_size=6 if path == "dfly2" else None,
            _dfly2_top_k=512,
            _kv_lora_rank=512,
            _n_heads=64,
            _n_layers=3,
            _architecture="glm5-next" if path == "dfly2" else "generic",
            _compute_activation_width=lambda: 100000,
            _can_estimate_kv=lambda: path != "dfly2",
            _estimate_kv_cache_bytes=lambda n_ctx, *args, **kwargs: n_ctx * 8,
        )


class DFly2IntegrationTest(unittest.TestCase):
    def strip(self, args, mode="auto", depth=None, *, include_depth=True):
        request = SimpleNamespace(
            model_fields_set={"speculative_type"} | ({"spec_draft_n_max"} if include_depth else set()),
            speculative_type=mode,
            spec_draft_n_max=depth,
        )
        return route["_strip_inherited_extras"](request, args)

    def test_picker_auto_preserves_native_draft_even_with_null_depth(self):
        self.assertEqual(self.strip(DFLY2), DFLY2)
        self.assertEqual(self.strip(DFLY2, include_depth=False), DFLY2)

    def test_off_other_modes_and_explicit_depth_still_shadow_saved_flags(self):
        self.assertEqual(self.strip(DFLY2, mode="off"), [])
        self.assertEqual(self.strip(DFLY2, mode="dflash"), [])
        self.assertEqual(self.strip(DFLY2, depth=3), [])

    def test_other_sidecar_auto_policy_unchanged(self):
        self.assertEqual(self.strip(DS_PARK), [])

    def test_saved_override_survives_picker_auto_roundtrip(self):
        row = settings_module.normalize_model_override({
            "speculative_type": "auto", "spec_draft_n_max": None, "llama_extra_args": DFLY2,
        })
        self.assertEqual(row["speculative_type"], "auto")
        loaded = settings_module.model_override_load_kwargs(row, is_gguf=True)
        self.assertEqual(loaded["llama_extra_args"], DFLY2)
        self.assertEqual(self.strip(loaded["llama_extra_args"]), DFLY2)
        explicit_depth = settings_module.model_override_load_kwargs(
            {**row, "spec_draft_n_max": 3}, is_gguf=True,
        )
        self.assertEqual(explicit_depth["llama_extra_args"], [])

    def test_saved_override_respects_off_other_modes_and_keeps_other_auto_policy(self):
        for mode, args in [("off", DFLY2), ("mtp", DFLY2), ("auto", DS_PARK)]:
            with self.subTest(mode=mode, args=args):
                row = settings_module.normalize_model_override({
                    "speculative_type": mode, "llama_extra_args": args,
                })
                loaded = settings_module.model_override_load_kwargs(row, is_gguf=True)
                self.assertEqual(loaded["speculative_type"], mode)
                self.assertEqual(loaded["llama_extra_args"], [])

    def test_saved_auto_matches_running_native_draft_for_an_alias(self):
        row = settings_module.normalize_model_override({
            "speculative_type": "auto", "llama_extra_args": DFLY2,
        })
        settings_module.resolve_override_for_load = lambda *args: ("model", row)
        loaded = SimpleNamespace(
            last_load_intent=SimpleNamespace(n_ctx=4096, cache_type_kv="f16", speculative_type="auto",
                                             model_identifier="model", extra_args=DFLY2),
            requested_spec_mode=None,
            requested_extra_args=DFLY2,
            spec_drafter_kind="dfly2",
        )
        self.assertTrue(route["_launched_with"](loaded, {"max_seq_length": 4096}))
        self.assertFalse(route["_launched_with"](loaded, {"max_seq_length": 4096, "speculative_type": "off"}))
        row["speculative_type"] = "off"
        self.assertTrue(route["_launched_with"](loaded, {"max_seq_length": 4096, "speculative_type": "auto"}))
        row["speculative_type"] = "auto"
        loaded.spec_drafter_kind = "dspark"
        self.assertFalse(route["_launched_with"](loaded, {"max_seq_length": 4096}))

    def test_native_mode_uses_separate_draft_and_target_rollback(self):
        self.assertTrue(backend["_extra_args_requests_separate_draft"](DFLY2, env={}))
        self.assertEqual(route["_estimate_spec_mode_terms"]("extras", DFLY2), (False, True))
        self.assertEqual(route["_estimate_spec_mode_terms"]("extras", DS_PARK), (False, True))

    def test_header_detects_native_draft_before_architecture_and_resets_on_next_read(self):
        def gguf_string(value):
            encoded = value.encode()
            return struct.pack("<Q", len(encoded)) + encoded

        def write_header(path, fields):
            path.write_bytes(struct.pack("<4sIQQ", b"GGUF", 3, 0, len(fields)) + b"".join(
                gguf_string(key) + struct.pack("<I", kind) + value for key, kind, value in fields
            ))

        with tempfile.TemporaryDirectory() as tmp:
            arch = ("general.architecture", 8, gguf_string("glm5-next"))
            draft = Path(tmp) / "draft.gguf"
            write_header(draft, [
                ("another-arch.dfly2.block_size", 4, struct.pack("<I", 20)),
                ("glm5-next.dfly2.block_size", 4, struct.pack("<I", 6)),
                ("glm5-next.dfly2.top_k", 4, struct.pack("<I", 512)),
                arch,
            ])
            main = Path(tmp) / "main.gguf"
            write_header(main, [arch])
            probe = backend["LlamaCppBackend"]()
            probe._read_gguf_metadata(str(draft))
            self.assertEqual((probe._dfly2_block_size, probe._dfly2_top_k), (6, 512))
            probe._read_gguf_metadata(str(main))
            self.assertEqual((probe._dfly2_block_size, probe._dfly2_top_k), (None, None))
            for kind, block in [(5, -1), (4, 0), (4, 17)]:
                with self.subTest(kind=kind, block=block):
                    write_header(draft, [
                        arch,
                        ("glm5-next.dfly2.block_size", kind, struct.pack("<i", block)),
                        ("glm5-next.dfly2.top_k", 4, struct.pack("<I", 512)),
                    ])
                    probe._read_gguf_metadata(str(draft))
                    self.assertIsNone(probe._dfly2_block_size)

    def test_draft_kv_is_zero_and_spec_reserve_is_independent_of_context(self):
        probe = AccountingProbe()
        self.assertEqual(probe._mtp_draft_kv_bytes(1048576, drafter_path="dfly2"), 0)
        sizes = [probe._estimate_mtp_overhead_bytes(
            ctx, drafter_path="dfly2", draft_weights_bytes=3 * 1024**3,
            mtp_keeps_target_ctx=False, target_rollback=True, n_parallel=4, spec_draft_n_max=5,
        ) for ctx in (8192, 1048576)]
        self.assertEqual(sizes[0], sizes[1])
        self.assertGreaterEqual(sizes[0], 3 * 1024**3 + 20 * 1024**2 + 16_000_000)
        self.assertEqual(probe._mtp_draft_kv_bytes(8192, drafter_path="generic"), 8192 * 8)
        self.assertGreater(probe._mtp_draft_compute_bytes(1048576, drafter_path="generic"),
                           probe._mtp_draft_compute_bytes(8192, drafter_path="generic"))


async def nothing_async(*args, **kwargs):
    pass


class AdmissionQueueFull(Exception):
    pass


class AdmissionTimeout(Exception):
    pass


class AdmissionCancelled(Exception):
    pass

class RequestError(Exception):
    pass


class ReadTimeout(RequestError):
    pass


class RemoteProtocolError(RequestError):
    pass


class ReadError(RequestError):
    pass


class CloseError(RequestError):
    pass


# Only the HTTP exception types are needed at the simulated transport boundary.
http_errors = SimpleNamespace(RequestError=RequestError, ReadTimeout=ReadTimeout,
                              RemoteProtocolError=RemoteProtocolError, ReadError=ReadError,
                              CloseError=CloseError)


def setup_responses_cases(select):
    backend.update(json=json, SSE_LINE_END=re.compile(r'\r\n|\n|\r'))
    select('core/inference/llama_cpp.py', backend, {'_llama_chunk_has_generated_output'})
    select('core/inference/llama_cpp.py', backend, {'_sse_event_prefill_progress', '_sse_event_payload'},
           class_name='LlamaCppBackend')
    model_cls = sys.modules['core.inference.llama_cpp'].LlamaCppBackend
    for method in ('_sse_event_prefill_progress', '_sse_event_payload'):
        setattr(model_cls, method, backend[method])
    sys.modules['core.inference.llama_keepwarm'] = SimpleNamespace(mark_response_failed=lambda scope: None)
    sys.modules['core.chat_memory'] = SimpleNamespace(apply_to_request=lambda *args: None)

    route.update(
        asyncio=asyncio, aclosing=aclosing, json=json, httpx=http_errors, threading=threading, time=time, uuid=uuid,
        logger=logging.getLogger(__name__), _DEFAULT_STREAM_STALL_TIMEOUT_S=0.5,
        _OPENAI_PASSTHROUGH_SSE_KEEPALIVE=': keep-alive\n\n', _LLAMA_STREAM_KEEPALIVE=object(),
        _TEARDOWN_TASK_STOP_TIMEOUT_S=0.1,
        _llama_chunk_has_generated_output=backend['_llama_chunk_has_generated_output'],
        _peek_inference_backend=lambda: None, _omit_tool_images=lambda messages: None,
        _messages_have_image=lambda messages: False, _folds_studio_tool_history=lambda *args: False,
        _fill_recommended_sampling_openai=lambda *args, **kwargs: None, _sampling_thinking_mode=lambda *args: None,
        _llama_public_model_id=lambda backend, model: model, heal_gate=lambda *args, **kwargs: False,
        _responses_should_parse_think_markers=lambda *args: False,
        _response_format_constrains_decoding=lambda req: False, _raise_if_openai_admission_cancelled=nothing_async,
        _monitor_usage=lambda *args, **kwargs: None, _set_stream_response_read_timeout=lambda *args: None,
        socket_timeout=lambda timeout: timeout, finish_first_token_wait=lambda: None,
        start_first_token_wait=lambda seconds: time.monotonic() + seconds,
        _first_token_timeout_s=lambda: 0.24, _openai_passthrough_stream_keepalive_interval=lambda: 0.015,
        _sse_streaming_response=lambda content, **kwargs: content,
        _friendly_error=str, _responses_error_code=lambda exc: 'server_error', cached_prompt_tokens=lambda u: None,
        LlamaAdmissionQueueFull=AdmissionQueueFull, LlamaAdmissionTimeout=AdmissionTimeout,
        LlamaAdmissionCancelled=AdmissionCancelled,
    )
    select('routes/inference.py', route, {
        '_responses_stream', '_ResponsesStreamTranslator', '_ResponsesReasoningExtractor',
        '_coerce_responses_reasoning_text', '_responses_custom_tool_names', '_responses_namespaced_tool_names',
        '_responses_function_call_name', '_responses_incomplete_reason', '_is_prefill_progress_only',
        '_aiter_llama_stream_items', '_aclose_stream_resources', '_monitor_openai_error_message',
        '_monitor_call_text', '_drop_parallel_tool_call_deltas', '_stop_local_disconnect_cancel_watcher',
        '_discard_task_outcome', '_ceiling_for_first_read',
    })


def chunk(delta=None, *, finish=None, **fields):
    return {'choices': [{'delta': delta or {}, 'finish_reason': finish}], **fields}


def progress(processed, *, total=512):
    return chunk({'role': 'assistant', 'content': None}, prompt_progress={
        'processed': processed, 'total': total, 'cache': 0, 'time_ms': 100,
    })


class FakeLlama:
    def __init__(self, script):
        self.script = script
        self.request_body = None
        self.stream_closed = False
        self.resources = []
        self.finishes = []
        self.cancel_event = None
        backend = SimpleNamespace(is_loaded=True, is_vision=False, context_length=1048576)

        async def upstream_open(client, body, cancel_event, request):
            self.request_body = body
            self.cancel_event = cancel_event
            yield SimpleNamespace(status_code=200, aclose=lambda: self.close('response'))

        async def reserve(*, body, **kwargs):
            lease = SimpleNamespace(release=lambda: self.resources.append('lease'))
            return SimpleNamespace(lease_nowait=lambda: lease), None, body

        async def watch(*args):
            try:
                await asyncio.Future()
            finally:
                self.resources.append('watcher')

        async def close_iterator(iterator, **kwargs):
            await iterator.aclose()

        def tracker(*args):
            return SimpleNamespace(
                __enter__=lambda: None, __exit__=lambda *args: self.resources.append('tracker'),
            )

        async def passthrough_body(*args, **kwargs):
            return {'tools': [], 'tool_choice': None, 'response_format': None}

        route.update(
            get_llama_cpp_backend=lambda: backend,
            _build_chat_request=lambda *args, **kwargs: SimpleNamespace(messages=[]),
            _build_openai_passthrough_body_async=passthrough_body,
            _reserve_counted_gguf_passthrough=reserve, _TrackedCancel=SimpleNamespace(for_payload=tracker),
            _llama_stream_client=lambda: SimpleNamespace(aclose=lambda: self.close('client')),
            _LlamaUpstream=lambda *args: SimpleNamespace(
                stream_response=upstream_open, first_token_deadline=time.monotonic() + 0.24,
            ),
            aiter_sse_lines=self.lines, _await_disconnect_then_close=watch,
            _close_openai_admitted_stream_iterator=close_iterator,
            api_monitor=SimpleNamespace(
                finish=lambda monitor_id, status='ok': self.finishes.append(status),
                fail=lambda monitor_id, error: self.finishes.append(error),
                set_perf=lambda *args, **kwargs: None, mark_first_token=lambda *args: None,
                append_reply=lambda *args, **kwargs: None,
            ),
        )

    async def close(self, resource):
        self.resources.append(resource)

    async def lines(self, response):
        try:
            for delay, data in self.script:
                await asyncio.sleep(delay)
                if data is None:
                    yield 'data: [DONE]'
                elif 'prompt_progress' not in data or self.request_body.get('return_progress'):
                    yield 'data: ' + json.dumps(data)
        finally:
            self.stream_closed = True

    async def open(self):
        payload = SimpleNamespace(model='gguf', tools=[], parallel_tool_calls=True)
        request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
        return await route['_responses_stream'](payload, [], request)


async def next_data(stream, timeout):
    # A Codex-style idle window covers one parsed SSE message, including any ignored comments.
    async def parse_next():
        async for frame in stream:
            for line in frame.splitlines():
                if line.startswith('data:'):
                    return json.loads(line[5:])
        return None
    return await asyncio.wait_for(parse_next(), timeout)


class ResponsesPrefillTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_prefill_keeps_event_client_and_first_token_deadline_alive(self):
        fake = FakeLlama([
            (0.06, progress(1)), (0.06, progress(2)), (0.06, progress(3)),
            (0.06, progress(4)), (0.06, progress(5)), (0.06, progress(6)),
            (0.06, chunk({'reasoning_content': 'reason'})),
            (0, progress(8)), (0, chunk({'content': 'answer'})),
            (0, chunk({'tool_calls': [{'index': 0, 'id': 'call_1',
                                      'function': {'name': 'lookup', 'arguments': '{}'}}]})),
            (0, chunk(finish='tool_calls')), (0, {'usage': {'prompt_tokens': 12, 'completion_tokens': 3}}),
            (0, None),
        ])
        async with aclosing(await fake.open()) as stream:
            events = []
            while (event := await next_data(stream, 0.16)) is not None:
                events.append(event)
                if event['type'] == 'response.completed':
                    break
        self.assertIs(fake.request_body.get('return_progress'), True)
        self.assertEqual([e['sequence_number'] for e in events], list(range(len(events))))
        self.assertEqual([e['type'] for e in events[:7]], ['response.created'] + ['response.in_progress'] * 6)
        self.assertNotIn('response.in_progress', [e['type'] for e in events[7:]])
        for event in events[1:7]:
            state = event['response']
            for field in ('id', 'created_at', 'model', 'object'):
                self.assertEqual(state[field], events[0]['response'][field])
            self.assertEqual(state['status'], 'in_progress')
            self.assertEqual(state['output'], [])
            self.assertNotIn('usage', state)
        terminal = events[-1]['response']
        self.assertEqual(terminal['usage'], {'input_tokens': 12, 'output_tokens': 3, 'total_tokens': 15})
        self.assertEqual([item['type'] for item in terminal['output']], ['reasoning', 'message', 'function_call'])
        self.assertEqual(terminal['output'][0]['content'][0]['text'], 'reason')
        self.assertEqual(terminal['output'][1]['content'][0]['text'], 'answer')
        self.assertEqual(terminal['output'][2]['arguments'], '{}')

    async def test_comments_duplicates_and_invalid_progress_do_not_mask_client_idle(self):
        fake = FakeLlama([
            (0.02, progress(3)), (0.02, progress(3)), (0.02, progress(2)),
            (0.02, progress(True)), (0.02, progress(600)), (0.02, progress('7')), (1, None),
        ])
        async with aclosing(await fake.open()) as stream:
            self.assertEqual((await next_data(stream, 0.16))['type'], 'response.created')
            self.assertEqual((await next_data(stream, 0.16))['type'], 'response.in_progress')
            with self.assertRaises(asyncio.TimeoutError):
                await next_data(stream, 0.12)
        self.assertTrue(fake.cancel_event.is_set())
        self.assertTrue(fake.stream_closed)
        self.assertEqual(fake.resources, ['watcher', 'response', 'client', 'lease', 'tracker'])
        self.assertEqual(set(fake.finishes), {'cancelled'})

    async def test_stale_prefill_does_not_renew_the_first_token_deadline(self):
        fake = FakeLlama([(0.02, progress(3))] + [(0.05, progress(3))] * 8 + [(1, None)])
        async with aclosing(await fake.open()) as stream:
            self.assertEqual((await next_data(stream, 0.5))['type'], 'response.created')
            self.assertEqual((await next_data(stream, 0.5))['type'], 'response.in_progress')
            failed = await next_data(stream, 0.5)
            self.assertEqual(failed['type'], 'response.failed')
            self.assertIn('did not produce a first token in time', failed['response']['error']['message'])
            self.assertIsNone(await next_data(stream, 0.5))

    async def test_error_with_prefill_metadata_remains_terminal(self):
        error = {'error': {'message': 'upstream failed'}, 'prompt_progress': {'processed': 2, 'total': 40}}
        fake = FakeLlama([(0, progress(1)), (0, error), (0, None)])
        async with aclosing(await fake.open()) as stream:
            events = []
            while (event := await next_data(stream, 0.5)) is not None:
                events.append(event)
        self.assertEqual([e['type'] for e in events], ['response.created', 'response.in_progress', 'response.failed'])
        self.assertEqual(events[-1]['response']['error']['message'], 'upstream failed')

    def test_other_providers_do_not_translate_chat_progress(self):
        for connection in (False, True):
            with self.subTest(connection=connection):
                translator = route['_ResponsesStreamTranslator'](
                    payload=SimpleNamespace(tools=[], parallel_tool_calls=True), chat_req=None,
                    request=None, monitor_id=None, resp_id='remote', created_at=0, model='remote',
                    context_length=None, parse_think_markers=False, healer=None, connection=connection,
                )
                self.assertEqual(list(translator.feed(progress(1))), [])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", type=Path, required=True, help="absolute or relative path to studio/backend")
    args = parser.parse_args()
    root = args.backend.resolve()
    try:
        sources = read_checked_sources(root)
        select = source_selector(root, sources)
        setup_draft_cases(select, load_support_modules(root, sources))
        setup_responses_cases(select)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Verified Studio DFly2 sources at {root}", flush=True)
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in (
        DFly2IntegrationTest, ResponsesPrefillTest,
    ))
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
