"""Small deterministic F32 GGUF checkpoints for the native DFly2 regression."""

import numpy as np

from gguf import constants
from gguf.gguf_writer import GGUFWriter


def add_tensor(writer, rng, key, dims, layer, suffix):
    name = constants.TENSOR_NAMES[constants.MODEL_TENSOR[key]]
    if layer is not None:
        name = name.format(bid=layer)
    if suffix:
        name += "." + suffix
    data = rng.normal(0, 0.07, tuple(reversed(dims))).astype(np.float32)
    if "NORM" in key:
        data += 1
    writer.add_tensor(name, data)


def make_glm(path, draft, rng):
    D, H, Q, K, V, Vocab = 32, 2, 16, 32, 16, 256
    N_experts, F, Corr, S, I, C = 4, 24, 40, 16, 32, 4
    arch = constants.MODEL_ARCH_NAMES[constants.MODEL_ARCH.GLM5_NEXT]
    wr = GGUFWriter(path, arch)
    wr.add_name("Synthetic GLM DFly2 " + ("draft" if draft else "target"))
    wr.add_block_count(3 if draft else 4)
    wr.add_context_length(512)
    wr.add_embedding_length(D)
    wr.add_feed_forward_length(F)
    wr.add_head_count(H)
    wr.add_head_count_kv(1 if draft else [0, 1, 1, 1])
    wr.add_vocab_size(Vocab)
    wr.add_layer_norm_rms_eps(1e-5)
    wr.add_layer_norm_eps(1e-6)
    wr.add_q_lora_rank(Q)
    wr.add_kv_lora_rank(K)
    wr.add_rope_dimension_count(0)
    wr.add_key_length(K)
    wr.add_value_length(K)
    wr.add_key_length_mla(V)
    wr.add_value_length_mla(V)
    wr.add_hyper_connection_count(4)
    wr.add_hyper_connection_sinkhorn_iterations(20)
    wr.add_hyper_connection_epsilon(1e-6)
    wr.add_expert_count(N_experts)
    wr.add_expert_used_count(2)
    wr.add_expert_feed_forward_length(F)
    wr.add_expert_shared_count(1)
    wr.add_expert_weights_scale(2.5)
    wr.add_expert_weights_norm(True)
    wr.add_expert_gating_func(constants.ExpertGatingFuncType.SIGMOID)
    wr.add_swiglu_clamp_exp([10.0] * (3 if draft else 4))
    wr.add_swiglu_clamp_shexp([10.0] * (3 if draft else 4))
    wr.add_tokenizer_model("test")
    wr.add_token_list([f"t{i:03}" for i in range(Vocab)])

    def t(key, dims, layer=None, sfx="weight"):
        add_tensor(wr, rng, key, dims, layer, sfx)

    if draft:
        prefix = arch + ".dfly2."
        for key,val in dict(block_size=6, mask_token=17, top_k=32, corr_source=2, corr_width=Corr, corr_slots=S).items():
            wr.add_uint32(prefix + key, val)
        wr.add_array(prefix + "kv_layers", [1, 2, 3])

        for key,dims in {
            "MTP_ENORM": (D,), "MTP_HNORM": (D,), "MTP_PROJ": (2*D, D), "MTP_GATE": (D,),
            "CORR_H_NORM": (D,), "CORR_E_NORM": (D,), "CORR_UP": (2*D, Corr),
            "CORR_GATE": (2*D, Corr), "CORR_DOWN": (Corr, D),
            "CORR_Q_IN": (2*D, Q), "CORR_Q_NORM": (Q,), "CORR_Q_B": (Q, H*V),
            "CORR_KV_IN": (2*D, K), "CORR_KV_NORM": (K,), "CORR_K_B": (V,K,H),
            "CORR_V_B": (K,V,H), "CORR_OUT": (H*V,D), "CORR_BLOCK_GATE": (2*D,H),
            "CORR_BLOCK_BIAS": (H,S), "CORR_REL_BIAS": (H,S), "CORR_SINK": (H,),
        }.items():
            t("DFLY2_" + key, dims)
    else:
        wr.add_ssm_conv_kernel(C)
        wr.add_kda_head_dim(V)
        wr.add_indexer_head_count(H)
        wr.add_indexer_key_length(I)
        wr.add_indexer_top_k(32)
        wr.add_indexer_kpool(4)
        wr.add_indexer_kpool_select_tail(True)
        t("TOKEN_EMBD", (D, Vocab))
        t("OUTPUT", (D, Vocab))
    t("OUTPUT_NORM", (D,))

    for layer in range(3 if draft else 4):
        for key,dims in {
            "ATTN_NORM": (D,), "FFN_NORM": (D,),
            "HC_ATTN_FN": (4*D,24), "HC_ATTN_BASE": (24,), "HC_ATTN_SCALE": (3,),
            "HC_FFN_FN": (4*D,24), "HC_FFN_BASE": (24,), "HC_FFN_SCALE": (3,),
        }.items():
            t(key, dims, layer)

        if draft or layer > 0:
            for key,dims in {
                "ATTN_Q_A_NORM": (Q,), "ATTN_KV_A_NORM": (K,),
                "ATTN_Q_A": (D,Q), "ATTN_Q_B": (Q,H*V),
                "ATTN_KV_A_MQA": (D,K), "ATTN_K_B": (V,K,H),
                "ATTN_V_B": (K,V,H), "ATTN_OUT": (H*V,D),
            }.items():
                t(key, dims, layer)
            if not draft:
                for key,dims in {
                    "INDEXER_K_NORM": (I,), "INDEXER_PROJ": (D,H),
                    "INDEXER_ATTN_K": (D,I), "INDEXER_ATTN_Q_B": (Q,H*I),
                    "INDEXER_KPOOL_GATE": (D,I), "INDEXER_KPOOL_APE": (I,4),
                }.items():
                    t(key, dims, layer)
                t("INDEXER_K_NORM", (I,), layer, "bias")
        else:
            for key,dims in {
                "SSM_CONV1D_Q": (C,1,H*V), "SSM_CONV1D_K": (C,1,H*V),
                "SSM_CONV1D_V": (C,1,H*V), "ATTN_Q": (D,H*V),
                "ATTN_K": (D,H*V), "ATTN_V": (D,H*V),
                "SSM_F_A": (D,V), "SSM_F_B": (V,H*V), "SSM_BETA": (D,H),
                "SSM_G_A": (D,V), "SSM_G_B": (V,H*V),
                "SSM_NORM": (V,), "ATTN_OUT": (H*V,D),
            }.items():
                t(key, dims, layer)
            t("SSM_A", (H,), layer, None)
            t("SSM_DT", (H*V,), layer, "bias")

        for key,dims in {
            "FFN_GATE_INP": (D,N_experts), "FFN_GATE_EXP": (D,F,N_experts),
            "FFN_DOWN_EXP": (F,D,N_experts), "FFN_UP_EXP": (D,F,N_experts),
            "FFN_GATE_SHEXP": (D,F), "FFN_DOWN_SHEXP": (F,D), "FFN_UP_SHEXP": (D,F),
        }.items():
            t(key,dims,layer)
        t("FFN_EXP_PROBS_B", (N_experts,), layer, "bias")

    wr.write_header_to_file()
    wr.write_kv_data_to_file()
    wr.write_tensors_to_file()
    wr.close()

def make_deepseek(path, draft, rng):
    D, H, Q, K, Rope, Vocab = 32, 4, 16, 64, 32, 256
    N_experts, F, Corr, S, I, Groups, O_rank, W = 4, 32, 32, 16, 32, 2, 16, 16
    arch = "deepseek41"
    wr = GGUFWriter(path, arch)
    wr.add_name("Synthetic DeepSeek V4.1 DFly2 " + ("draft" if draft else "target"))
    wr.add_block_count(3 if draft else 4)
    wr.add_context_length(512)
    wr.add_embedding_length(D)
    wr.add_feed_forward_length(F)
    wr.add_head_count(H)
    wr.add_head_count_kv(1)
    wr.add_vocab_size(Vocab)
    wr.add_layer_norm_rms_eps(1e-6)
    wr.add_q_lora_rank(Q)
    wr.add_rope_dimension_count(Rope)
    wr.add_rope_freq_base(160000 if draft else 10000)
    wr.add_rope_scaling_type(constants.RopeScalingType.YARN)
    wr.add_rope_scaling_factor(16.0)
    wr.add_rope_scaling_orig_ctx_len(512)
    wr.add_rope_scaling_yarn_attn_factor(1.0)
    wr.add_rope_scaling_yarn_beta_fast(32.0)
    wr.add_rope_scaling_yarn_beta_slow(1.0)
    wr.add_key_length(K)
    wr.add_value_length(K)
    wr.add_sliding_window(W)
    wr.add_hyper_connection_count(4)
    wr.add_hyper_connection_sinkhorn_iterations(20)
    wr.add_hyper_connection_epsilon(1e-6)
    wr.add_hash_layer_count(0)
    wr.add_expert_count(N_experts)
    wr.add_expert_used_count(2)
    wr.add_expert_feed_forward_length(F)
    wr.add_expert_shared_count(1)
    wr.add_expert_weights_scale(2.5)
    wr.add_expert_weights_norm(True)
    wr.add_expert_gating_func(constants.ExpertGatingFuncType.SQRTSOFTPLUS)
    wr.add_swiglu_clamp_exp([10.0] * (3 if draft else 4))
    wr.add_swiglu_clamp_shexp([10.0] * (3 if draft else 4))
    wr.add_indexer_head_count(H)
    wr.add_indexer_key_length(I)
    wr.add_indexer_top_k(32)
    wr.add_attention_output_group_count(Groups)
    wr.add_attention_output_lora_rank(O_rank)
    wr.add_attention_compress_ratios([0,0,0] if draft else [0,1,1,1])
    wr.add_attention_compress_rope_freq_base(160000)
    wr.add_tokenizer_model("test")
    wr.add_token_list([f"t{i:03}" for i in range(Vocab)])

    def t(key, dims, layer=None, sfx="weight"):
        add_tensor(wr, rng, key, dims, layer, sfx)

    if draft:
        prefix = arch + ".dfly2."
        for key,val in dict(block_size=6, mask_token=17, top_k=32, corr_source=2, corr_width=Corr, corr_slots=S).items():
            wr.add_uint32(prefix + key, val)
        wr.add_array(prefix + "kv_layers", [1, 2, 3])
        for key,dims in {
            "MTP_ENORM": (D,), "MTP_HNORM": (D,), "MTP_PROJ": (2*D, D), "MTP_GATE": (D,),
            "CORR_H_NORM": (D,), "CORR_E_NORM": (D,), "CORR_UP": (2*D, Corr),
            "CORR_GATE": (2*D, Corr), "CORR_DOWN": (Corr, D),
            "CORR_Q_IN": (2*D, Q), "CORR_Q_NORM": (Q,), "CORR_Q_B": (Q, H*K),
            "CORR_KV_IN": (2*D, K), "CORR_KV_NORM": (K,),
            "CORR_WO_A": (K*H//Groups,O_rank,Groups), "CORR_WO_B": (O_rank*Groups,D),
            "CORR_HIST_SINK": (H,), "CORR_BLOCK_GATE": (2*D,H),
            "CORR_BLOCK_BIAS": (H,S), "CORR_REL_BIAS": (H,S), "CORR_SINK": (H,),
        }.items():
            t("DFLY2_" + key, dims)
    else:
        wr.add_attention_kv_source_layers([1])
        wr.add_indexer_source_layers([1,2,3])
        wr.add_indexer_candidate_source_layer(1)
        wr.add_indexer_candidate_top_k_blocks(8)
        wr.add_indexer_candidate_block_size(4)
        t("TOKEN_EMBD", (D, Vocab))
        t("OUTPUT", (D, Vocab))
    t("OUTPUT_NORM", (D,))

    for layer in range(3 if draft else 4):
        for key,dims in {
            "ATTN_NORM": (D,), "FFN_NORM": (D,), "ATTN_SINKS": (H,),
            "HC_ATTN_FN": (4*D,24), "HC_ATTN_BASE": (24,), "HC_ATTN_SCALE": (3,),
            "HC_FFN_FN": (4*D,24), "HC_FFN_BASE": (24,), "HC_FFN_SCALE": (3,),
            "ATTN_Q_A_NORM": (Q,), "ATTN_KV_NORM": (K,), "ATTN_Q_A": (D,Q),
            "ATTN_Q_B": (Q,H*K), "ATTN_KV": (D,K),
            "ATTN_OUT_A": (H*K//Groups,O_rank,Groups), "ATTN_OUT_B": (O_rank*Groups,D),
            "FFN_GATE_INP": (D,N_experts), "FFN_GATE_EXP": (D,F,N_experts),
            "FFN_DOWN_EXP": (F,D,N_experts), "FFN_UP_EXP": (D,F,N_experts),
            "FFN_GATE_SHEXP": (D,F), "FFN_DOWN_SHEXP": (F,D), "FFN_UP_SHEXP": (D,F),
        }.items():
            t(key, dims, layer)
        t("FFN_EXP_PROBS_B", (N_experts,), layer, "bias")

        if not draft and layer == 1:
            for key,dims in {
                "ATTN_COMPRESSOR_WKV": (D,K), "ATTN_COMPRESSOR_NORM": (K,),
                "INDEXER_ATTN_K": (K,I), "INDEXER_K_NORM": (I,),
            }.items():
                t(key,dims,layer)
        if not draft and layer >= 1:
            t("INDEXER_ATTN_Q_B", (Q,H*I), layer)
            t("INDEXER_PROJ", (D,H), layer)

    wr.write_header_to_file()
    wr.write_kv_data_to_file()
    wr.write_tensors_to_file()
    wr.close()

def make_fixtures(directory, family):
    maker = make_glm if family == "glm" else make_deepseek
    target = directory / f"{family}-target.gguf"
    draft = directory / f"{family}-draft.gguf"
    rng = np.random.default_rng(953)
    maker(target, False, rng)
    maker(draft, True, rng)
    return target, draft
