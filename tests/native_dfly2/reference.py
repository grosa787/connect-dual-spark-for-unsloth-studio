"""Independent NumPy implementations of the GLM and DeepSeek DFly2 B6 equations."""

from functools import partial

import numpy as np

from gguf.gguf_reader import GGUFReader


def weights(path):
    return {tensor.name: tensor.data for tensor in GGUFReader(path).tensors}


def rms_norm(value, weight=1.0, *, eps=1e-6):
    return weight * value / np.sqrt(np.mean(value ** 2, axis=-1, keepdims=True) + eps)


def sigmoid(value):
    return 1.0 / (1.0 + np.exp(-value))


def softmax(value, sink=None):
    if sink is None:
        numerator = np.exp(value - value.max(axis=-1, keepdims=True))
        return numerator / numerator.sum(axis=-1, keepdims=True)
    peak = np.maximum(value.max(axis=-1, keepdims=True), sink[:, None])
    numerator = np.exp(value - peak)
    return numerator / (numerator.sum(axis=-1, keepdims=True) + np.exp(sink[:, None] - peak))


def swiglu(gate, up, limit=None):
    if limit is not None:
        gate = np.minimum(gate, limit)
        up = np.clip(up, -limit, limit)
    return gate * sigmoid(gate) * up


def hyper_mix(streams, layer, branch, norm_eps=1e-6):
    eps = 1e-6
    scale = layer(f"hc_{branch}_scale")
    base = layer(f"hc_{branch}_base")
    mix = rms_norm(streams.reshape(len(streams), -1), eps=norm_eps) @ layer(f"hc_{branch}_fn").T
    pre = sigmoid(mix[:, :4] * scale[0] + base[:4]) + eps
    post = 2.0 * sigmoid(mix[:, 4:8] * scale[1] + base[4:8])
    residual = ((mix[:, 8:] * scale[2]) + base[8:]).reshape(-1, 4, 4)
    residual = softmax(residual) + eps
    residual /= residual.sum(axis=-2, keepdims=True) + eps
    for _ in range(19):
        residual /= residual.sum(axis=-1, keepdims=True) + eps
        residual /= residual.sum(axis=-2, keepdims=True) + eps
    return pre, post, residual


def collapse(streams, mix):
    return np.einsum("bsd,bs->bd", streams, mix)


def expand(value, streams, post, residual):
    return value[:, None, :] * post[:, :, None] + np.einsum("bsd,bst->btd", streams, residual)


def mixture(value, layer, bias, deepseek=True):
    scores = value @ layer("ffn_gate_inp").T
    prob = np.sqrt(np.logaddexp(0.0, scores)) if deepseek else sigmoid(scores)
    top = np.argsort(-(prob + bias), axis=-1)[:, :2]
    selected = np.take_along_axis(prob, top, axis=1)
    selected = 2.5 * selected / selected.sum(axis=-1, keepdims=True)
    expert_outputs = []
    for token, indices in zip(value, top):
        outputs = []
        for index in indices:
            gate = layer("ffn_gate_exps")[index] @ token
            up = layer("ffn_up_exps")[index] @ token
            outputs.append(layer("ffn_down_exps")[index] @ swiglu(gate, up, 10.0))
        expert_outputs.append(outputs)
    shared_gate = value @ layer("ffn_gate_shexp").T
    shared_up = value @ layer("ffn_up_shexp").T
    shared = swiglu(shared_gate, shared_up, 10.0) @ layer("ffn_down_shexp").T
    return shared + np.einsum("be,bed->bd", selected, expert_outputs)


def project_kv(latents, key_weight, value_weight):
    return (
        np.einsum("kr,hrd->hkd", latents, key_weight),
        np.einsum("kr,hvr->hkv", latents, value_weight),
    )


def glm_logits(trace, target, draft):
    norm = partial(rms_norm, eps=1e-5)
    def static(key):
        return draft[f"dfly2.{key}.weight"]

    embedding = target["token_embd.weight"]
    output = target["output.weight"]
    anchor = embedding[trace["anchor"]]
    hidden = np.asarray(trace["hidden"], dtype=np.float32)
    embeddings = embedding[[trace["anchor"]] + [17] * 5].copy()
    inp = np.concatenate((norm(anchor, static("mtp_enorm")), norm(hidden, static("mtp_hnorm"))))
    embeddings[0] += static("mtp_gate") * (static("mtp_proj") @ inp)
    collapsed = embeddings
    streams = np.repeat(collapsed[:, None, :], 4, axis=1)
    histories = [np.asarray(rows, dtype=np.float32).reshape(-1, 32) for rows in trace["history"]]
    for index, history in enumerate(histories):
        layer = lambda key: draft[f"blk.{index}.{key}.weight"]
        pre, post, residual = hyper_mix(streams, layer, "attn", 1e-5)
        normed = norm(collapsed, layer("attn_norm"))
        q = norm(normed @ layer("attn_q_a").T, layer("attn_q_a_norm"))
        q = (q @ layer("attn_q_b").T).reshape(6, 2, 16)
        local = norm(normed @ layer("attn_kv_a_mqa").T, layer("attn_kv_a_norm"))
        latents = np.concatenate((history, local))
        if trace["flash"]:
            latents = latents.astype(np.float16).astype(np.float32)
        k, v = project_kv(latents, layer("attn_k_b"), layer("attn_v_b"))
        logits = np.einsum("qhd,hkd->qhk", q, k) / 4.0
        for token in range(6):
            logits[token, :, len(history) + token + 1:] = -np.inf
        value = np.einsum("qhk,hkv->qhv", softmax(logits), v)
        streams = expand(value.reshape(6, -1) @ layer("attn_output").T, streams, post, residual)
        ffn_pre, ffn_post, ffn_residual = hyper_mix(streams, layer, "ffn", 1e-5)
        ffn_input = norm(collapse(streams, pre), layer("ffn_norm"))
        moe = mixture(ffn_input, layer, draft[f"blk.{index}.exp_probs_b.bias"], deepseek=False)
        streams = expand(moe, streams, ffn_post, ffn_residual)
        collapsed = collapse(streams, ffn_pre)
    collapsed = norm(collapsed, draft["output_norm.weight"])

    history_k, history_v = project_kv(histories[-1], static("corr_k_b"), static("corr_v_b"))
    local = []
    previous = anchor
    records = []
    for slot, h in enumerate(collapsed):
        pair = np.concatenate((norm(h, static("corr_h_norm")), norm(previous, static("corr_e_norm"))))
        local.append(norm(static("corr_kv_in") @ pair, static("corr_kv_norm")))
        if slot == 0:
            continue
        q = norm(static("corr_q_in") @ pair, static("corr_q_norm"))
        q = (static("corr_q_b") @ q).reshape(2, 16)
        history = np.zeros_like(q)
        if len(histories[-1]):
            scores = np.einsum("hd,hkd->hk", q, history_k) / 4.0
            history = np.einsum("hk,hkv->hv", softmax(scores), history_v)
        local_k, local_v = project_kv(np.stack(local), static("corr_k_b"), static("corr_v_b"))
        scores = np.einsum("hd,hkd->hk", q, local_k) / 4.0
        scores += static("corr_rel_bias")[slot::-1].T
        block = np.einsum("hk,hkv->hv", softmax(scores, static("corr_sink")), local_v)
        gate = np.tanh(static("corr_block_gate") @ pair + static("corr_block_bias")[slot])
        attention = static("corr_out") @ (history + gate[:, None] * block).flatten()
        mlp = static("corr_down") @ swiglu(static("corr_gate") @ pair, static("corr_up") @ pair)
        logits = output @ (h + attention + mlp)
        records.append(logits)
        previous = embedding[logits.argmax()]
    return np.asarray(records)


def rope(value, positions, inverse=False):
    dim, theta, original_length, factor = 32, 160000.0, 512, 16.0
    pair = np.arange(dim // 2, dtype=np.float32)
    base = theta ** (-2 * pair / dim)
    turns = dim * np.log(original_length / (np.asarray([32, 1]) * 2 * np.pi)) / (2 * np.log(theta))
    first, last = max(np.floor(turns[0]), 0), min(np.ceil(turns[1]), dim - 1)
    interpolate = np.clip((pair - first) / (last - first), 0, 1)
    angle = np.asarray(positions)[:, None] * (base * (1 - interpolate + interpolate / factor))
    angles = angle.astype(np.float32)
    if value.ndim == 3:
        angles = angles[:, None, :]
    sine = np.sin(angles) * (-1 if inverse else 1)
    cosine = np.cos(angles)
    real, imag = value[..., -dim::2], value[..., -dim+1::2]
    rotated = np.stack((real * cosine - imag * sine, real * sine + imag * cosine), axis=-1)
    return np.concatenate((value[..., :-dim], rotated.reshape(value.shape[:-1] + (dim,))), axis=-1)


def output(value, positions, wo_a, wo_b):
    groups = rope(value, positions, inverse=True).reshape(-1, 2, 128)
    projected = np.einsum("bgd,gkd->bgk", groups, wo_a)
    return projected.reshape(-1, 32) @ wo_b.T


def attend(queries, keys, sink, bias=None):
    dots = np.einsum("qhd,kd->qhk", queries, keys) / 8.0
    if bias is not None:
        dots += bias
    sink = np.broadcast_to(sink[None, :, None], dots.shape[:2] + (1,))
    probabilities = softmax(np.concatenate((dots, sink), axis=-1))[..., :-1]
    return np.einsum("qhk,kd->qhd", probabilities, keys)


def walsh(size):
    return np.array(
        [[(-1) ** ((i & j).bit_count() % 2) for j in range(size)] for i in range(size)],
        dtype=np.float32,
    ) / np.sqrt(size)


def collect_histories(trace):
    histories = []
    slots = []
    for layer in trace["layers"]:
        if layer["comp_owner"] != 1 or layer["hadamard"] != (trace["cache"] == "q8_0"):
            raise ValueError("Unexpected DeepSeek cache owner or rotation")
        position = trace["length"]
        raw = [row for p, row in layer["raw"] if position - 16 <= p < position]
        comp = [row for _, p, row in layer["comp"] if 0 <= p < position]
        if len(raw) != min(position, 16) or len(comp) != len(layer["comp"]):
            raise ValueError("DeepSeek cache rows violate the fixture position bounds")
        raw = np.asarray(raw, dtype=np.float32)
        if layer["hadamard"]:
            raw = (raw @ walsh(64)).astype(np.float32)
        histories.append(np.concatenate((raw, np.asarray(comp, dtype=np.float32).reshape(-1, 64))))
        slots.append(list(range(len(raw))) + [16 + i for i, _, _ in layer["comp"]])
    return histories, slots


def deepseek_logits(trace, histories, target, draft):
    def static(key):
        return draft[f"dfly2.{key}.weight"]

    positions = np.arange(6) + trace["length"]
    cast_kv = lambda value: value.astype(np.float16).astype(np.float32) if trace["flash"] else value
    embedding = target["token_embd.weight"]
    lm_head = target["output.weight"]
    anchor = embedding[trace["anchor"]]
    hidden = np.asarray(trace["hidden"], dtype=np.float32)
    embeddings = embedding[[trace["anchor"]] + [17] * 5].copy()
    fusion = np.concatenate((rms_norm(anchor, static("mtp_enorm")), rms_norm(hidden, static("mtp_hnorm"))))
    embeddings[0] += static("mtp_gate") * (static("mtp_proj") @ fusion)
    collapsed = embeddings
    streams = np.repeat(embeddings[:, None, :], 4, axis=1)
    for index, history in enumerate(histories):
        layer = lambda key: draft[f"blk.{index}.{key}.weight"]
        pre, post, residual = hyper_mix(streams, layer, "attn")
        normalized = rms_norm(collapsed, layer("attn_norm"))
        q = rms_norm(normalized @ layer("attn_q_a").T, layer("attn_q_a_norm"))
        q = rope((q @ layer("attn_q_b").T).reshape(6, 4, 64), positions)
        local = rope(rms_norm(normalized @ layer("attn_kv").T, layer("attn_kv_a_norm")), positions)
        keys = cast_kv(np.concatenate((history, local)))
        read = attend(q, keys, layer("attn_sinks"))
        value = output(read, positions, layer("attn_output_a"), layer("attn_output_b"))
        streams = expand(value, streams, post, residual)
        ffn_pre, ffn_post, ffn_residual = hyper_mix(streams, layer, "ffn")
        ffn_input = rms_norm(collapse(streams, pre), layer("ffn_norm"))
        moe = mixture(ffn_input, layer, draft[f"blk.{index}.exp_probs_b.bias"])
        streams = expand(moe, streams, ffn_post, ffn_residual)
        collapsed = collapse(streams, ffn_pre)
    collapsed = rms_norm(collapsed, draft["output_norm.weight"])

    history = cast_kv(histories[-1])
    block = []
    previous = anchor
    records = []
    for slot, h in enumerate(collapsed):
        p = positions[slot:slot+1]
        pair = np.concatenate((rms_norm(h, static("corr_h_norm")), rms_norm(previous, static("corr_e_norm"))))
        local = rms_norm(static("corr_kv_in") @ pair, static("corr_kv_norm"))
        block.append(rope(local[None, :], p)[0])
        if slot == 0:
            continue
        q = rms_norm(static("corr_q_in") @ pair, static("corr_q_norm"))
        q = rope((static("corr_q_b") @ q).reshape(1, 4, 64), p)
        context_read = attend(q, history, static("corr_hist_sink"))
        relative = static("corr_rel_bias")[slot::-1].T
        block_read = attend(q, np.stack(block), static("corr_sink"), relative)
        gate = np.tanh(static("corr_block_gate") @ pair + static("corr_block_bias")[slot])
        read = context_read + gate[None, :, None] * block_read
        attention = output(read, p, static("corr_wo_a"), static("corr_wo_b"))[0]
        mlp = static("corr_down") @ swiglu(static("corr_gate") @ pair, static("corr_up") @ pair)
        logits = lm_head @ (h + attention + mlp)
        records.append(logits)
        previous = embedding[logits.argmax()]
    return np.asarray(records)


def compare(family, target, draft, trace):
    target, draft = weights(target), weights(draft)
    if family == "deepseek":
        histories, slots = collect_histories(trace)
        expected = deepseek_logits(trace, histories, target, draft)
    else:
        expected = glm_logits(trace, target, draft)

    full_logits = np.asarray(trace["drafts"][0]["logits"])
    max_logit_error = 0.0
    max_kv_error = 0.0
    candidates = 0
    logits = 0
    for case in trace["drafts"]:
        native = np.asarray(case["logits"])
        count = len(native)
        candidates += count
        logits += native.size
        np.testing.assert_array_equal(native, full_logits[:count])
        np.testing.assert_array_equal(native.argmax(axis=1), case["candidates"])
        np.testing.assert_array_equal(expected[:count].argmax(axis=1), case["candidates"])
        np.testing.assert_allclose(native, expected[:count], atol=2e-5, rtol=0, equal_nan=False)
        max_logit_error = max(max_logit_error, np.abs(expected[:count] - native).max())
        if family == "deepseek":
            for flat, columns, rows in zip(case["history"], slots, histories, strict=True):
                extracted = np.asarray(flat).reshape(48, 64)[columns]
                np.testing.assert_allclose(extracted, rows, atol=2e-6, rtol=0, equal_nan=False)
                max_kv_error = max(max_kv_error, np.abs(extracted - rows).max())

    print(f"{family} length={trace['length']} slot={trace['slot']} FA={trace['flash']} cache={trace['cache']}"
          f" candidates={candidates} logits={logits} max_abs={max_logit_error:.3g}"
          f" max_kv_abs={max_kv_error:.3g}")
