#include "ggml-backend.h"
#include "llama.h"
#include "llama-context.h"
#include "llama-kv-cache-dsv4.h"
#include "llama-memory-hybrid-idx.h"
#include "nlohmann/json.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

using nlohmann::json;

struct trace {
    explicit trace(bool ds) : deepseek(ds) {}

    bool deepseek;
    std::vector<std::vector<float>> logits;
    std::vector<std::vector<float>> history;
    std::vector<float> hidden;
    std::array<std::vector<int32_t>, 3> selections;
};

static std::vector<float> read_row(const ggml_tensor * tensor, size_t offset, size_t count) {
    std::vector<float> output(count);
    if (tensor->type == GGML_TYPE_F32) {
        ggml_backend_tensor_get(tensor, output.data(), offset, output.size()*sizeof(float));
    } else if (tensor->type == GGML_TYPE_F16) {
        std::vector<ggml_fp16_t> bytes(count);
        ggml_backend_tensor_get(tensor, bytes.data(), offset, bytes.size()*sizeof(ggml_fp16_t));
        ggml_fp16_to_fp32_row(bytes.data(), output.data(), output.size());
    } else if (tensor->type == GGML_TYPE_Q8_0) {
        std::vector<uint8_t> packed(ggml_row_size(tensor->type, count));
        ggml_backend_tensor_get(tensor, packed.data(), offset, packed.size());
        ggml_get_type_traits(tensor->type)->to_float(packed.data(), output.data(), count);
    } else {
        throw std::runtime_error("Unexpected trace tensor type");
    }
    return output;
}

static std::vector<float> copy_f32(const ggml_tensor * tensor) {
    if (tensor->type != GGML_TYPE_F32 || !ggml_is_contiguous(tensor)) {
        throw std::runtime_error("Expected a contiguous F32 trace tensor");
    }
    return read_row(tensor, 0, ggml_nelements(tensor));
}

static bool observe_draft(ggml_tensor * tensor, bool ask, void * opaque) {
    auto & capture = *static_cast<trace *>(opaque);
    const bool argmax = tensor->op == GGML_OP_ARGMAX;
    const bool history = capture.deepseek && tensor->op == GGML_OP_CONCAT && tensor->ne[0] == 64 && tensor->ne[1] == 48;
    if (!argmax && !history) {
        return !ask;
    }
    if (ask) {
        return true;
    }
    if (argmax) {
        capture.logits.push_back(copy_f32(tensor->src[0]));
    } else {
        capture.history.push_back(copy_f32(tensor));
    }
    return true;
}

static bool observe_target(ggml_tensor * tensor, bool ask, void * opaque) {
    auto & capture = *static_cast<trace *>(opaque);
    const std::string name = tensor->name;
    const std::string prefix = capture.deepseek ? "idx_top_k-" : "indexer_sel-";
    const bool norm = name == "result_norm";
    if (!norm && name.rfind(prefix, 0) != 0) {
        return !ask;
    }
    if (ask) {
        return true;
    }
    if (norm) {
        capture.hidden = copy_f32(tensor);
        return true;
    }
    const auto layer = std::stoul(name.substr(prefix.size()));
    if (layer < 1 || layer > 3) {
        return true;
    }

    auto & selected = capture.selections[layer - 1];
    if (capture.deepseek) {
        if (tensor->type != GGML_TYPE_I32 || !ggml_is_contiguous(tensor)) {
            throw std::runtime_error("Unexpected DeepSeek top-k layout");
        }
        selected.resize(tensor->ne[0]);
        const auto bytes = selected.size()*sizeof(int32_t);
        ggml_backend_tensor_get(tensor, selected.data(), ggml_nbytes(tensor) - bytes, bytes);
    } else {
        const auto mask = read_row(tensor, (tensor->ne[1] - 1)*tensor->nb[1], tensor->ne[0]);
        selected.clear();
        for (size_t i = 0; i < mask.size(); ++i) {
            if (std::isfinite(mask[i])) {
                selected.push_back(static_cast<int32_t>(i));
            }
        }
    }
    return true;
}

static std::vector<float> cache_row(const llama_kv_cache * cache, int layer, llama_seq_id slot, uint32_t cell) {
    const auto * storage = cache->get_k_storage(layer);
    const auto stream = cache->get_stream(slot);
    if (cell >= storage->ne[1] || stream >= storage->ne[2]) {
        throw std::runtime_error("Invalid physical cache row");
    }
    return read_row(storage, stream*storage->nb[2] + cell*storage->nb[1], storage->ne[0]);
}

static json glm_history(llama_context * target, const trace & observed,
                        const llama_context::dfly2_state & captured, llama_seq_id slot) {
    const auto * cache = static_cast<const llama_memory_hybrid_idx *>(target->get_memory())->get_mem_attn();
    auto history = json::array();
    for (int layer = 1; layer <= 3; ++layer) {
        auto cells = captured.indices[layer - 1];
        cells.erase(std::remove_if(cells.begin(), cells.end(), [](auto id) { return id < 0; }), cells.end());
        auto sorted = cells;
        std::sort(sorted.begin(), sorted.end());
        if (sorted != observed.selections[layer - 1]) {
            throw std::runtime_error("GLM captured row indices differ from the target attention mask");
        }
        std::vector<std::vector<float>> rows;
        for (auto cell : cells) {
            rows.push_back(cache_row(cache, layer, slot, cell));
        }
        history.push_back(rows);
    }
    return history;
}

static json deepseek_history(llama_context * target, const trace & observed,
                             const llama_context::dfly2_state & captured, llama_seq_id slot, int length) {
    const auto * cache = static_cast<const llama_kv_cache_dsv4 *>(target->get_memory());
    const auto * raw = cache->get_raw()->get_swa();
    const auto * compressed = cache->get_hca();
    const auto & raw_positions = raw->get_cells(slot).seq_pos_get(slot);
    const auto rotations = raw->get_k_rot();
    auto history = json::array();
    for (int layer = 1; layer <= 3; ++layer) {
        const auto owner = cache->get_comp_read_layer(layer);
        auto raw_rows = json::array();
        for (auto [position, cell] : raw_positions) {
            raw_rows.push_back({position, cache_row(raw, layer, slot, cell)});
        }
        const auto & selected = captured.indices[layer - 1];
        auto actual = selected;
        actual.erase(std::remove_if(actual.begin(), actual.end(), [](auto id) { return id < 0; }), actual.end());
        auto expected = observed.selections[layer - 1];
        expected.erase(std::remove_if(expected.begin(), expected.end(),
                                      [length](auto id) { return id < 0 || id >= length; }), expected.end());
        if (actual != expected) {
            throw std::runtime_error("DeepSeek captured rows differ from target top-k inside the ratio-one position bound");
        }

        auto compressed_rows = json::array();
        for (size_t column = 0; column < selected.size(); ++column) {
            const auto cell = selected[column];
            if (cell >= 0) {
                // A ratio-one compressor uses the absolute position within the sequence stream as its cell.
                auto row = cache_row(compressed, owner, slot, cell);
                row.resize(64);
                compressed_rows.push_back({column, cell, row});
            }
        }
        history.push_back({{"comp_owner", owner}, {"hadamard", rotations[layer] != nullptr},
                           {"raw", raw_rows}, {"comp", compressed_rows}});
    }
    return history;
}

int main(int argc, char ** argv) {
    if (argc != 9) {
        throw std::runtime_error("Usage: native_dfly2 FAMILY TARGET DRAFT PROMPT_LEN SLOT FA CACHE OUTPUT");
    }
    const bool deepseek = std::string(argv[1]) == "deepseek";
    const auto length = std::stoi(argv[4]);
    llama_seq_id slot = std::stoi(argv[5]);
    const bool flash = std::stoi(argv[6]) != 0;
    const std::string cache_type = argv[7];
    trace target_trace(deepseek);
    trace draft_trace(deepseek);
    ggml_backend_load_all();
    llama_backend_init();

    auto model_params = llama_model_default_params();
    model_params.n_gpu_layers = 0;
    auto * target_model = llama_model_load_from_file(argv[2], model_params);
    auto * draft_model = llama_model_load_from_file(argv[3], model_params);
    if (!target_model || !draft_model) {
        throw std::runtime_error("Failed to load synthetic fixtures");
    }

    auto params = llama_context_default_params();
    params.n_ctx = 512;
    params.n_batch = 128;
    params.n_ubatch = 128;
    params.n_seq_max = 2;
    params.n_threads = 1;
    params.n_threads_batch = 1;
    params.flash_attn_type = flash ? LLAMA_FLASH_ATTN_TYPE_ENABLED : LLAMA_FLASH_ATTN_TYPE_DISABLED;
    params.type_k = cache_type == "q8_0" ? GGML_TYPE_Q8_0 : GGML_TYPE_F16;
    params.type_v = params.type_k;
    params.cb_eval = observe_target;
    params.cb_eval_user_data = &target_trace;
    auto * target = llama_init_from_model(target_model, params);
    params.ctx_other = target;
    params.cb_eval = observe_draft;
    params.cb_eval_user_data = &draft_trace;
    auto * draft = llama_init_from_model(draft_model, params);
    if (!target || !draft || !llama_dfly2_enable_capture(draft)) {
        throw std::runtime_error("Failed to enable DFly2 capture");
    }

    auto * batch = llama_batch_ext_init(target);
    for (llama_pos pos = 0; pos < length; ++pos) {
        const auto index = llama_batch_ext_add_token(batch, slot, 20 + pos);
        if (index < 0 || !llama_batch_ext_set_pos(batch, index, &pos) ||
                !llama_batch_ext_set_output_logits(batch, index, pos + 1 == length)) {
            throw std::runtime_error("Invalid target fixture batch");
        }
    }
    if (llama_process(target, LLAMA_PROCESS_TYPE_DECODE, batch) != 0) {
        throw std::runtime_error("Target fixture decode failed");
    }
    llama_batch_ext_free(batch);

    const auto * logits = llama_get_logits_ith(target, -1);
    const auto anchor = static_cast<llama_token>(std::max_element(logits, logits + 256) - logits);
    const auto * captured = target->get_dfly2_state(slot, length - 1);
    if (!captured || captured->hidden != target_trace.hidden) {
        throw std::runtime_error("Captured state differs from native target post-RMSNorm output");
    }

    json result{{"hidden", captured->hidden}, {"anchor", anchor}, {"length", length},
                {"slot", slot}, {"flash", flash}, {"cache", cache_type}};
    if (deepseek) {
        result["layers"] = deepseek_history(target, target_trace, *captured, slot, length);
    } else {
        result["history"] = glm_history(target, target_trace, *captured, slot);
    }

    const std::vector<uint32_t> requests = deepseek ? std::vector<uint32_t>{5, 2, 1, 4, 3, 5}
                                                    : std::vector<uint32_t>{5};
    result["drafts"] = json::array();
    for (uint32_t count : requests) {
        draft_trace.logits.clear();
        draft_trace.history.clear();
        std::array<llama_token, 15> candidates{};
        if (!llama_dfly2_draft(draft, slot, length, anchor, count, candidates.data()) ||
                draft_trace.logits.size() != count || (deepseek && draft_trace.history.size() != 3)) {
            throw std::runtime_error("Unexpected number of native candidate logits or history tensors");
        }
        result["drafts"].push_back({{"candidates", std::vector<llama_token>(candidates.begin(), candidates.begin() + count)},
                                    {"logits", draft_trace.logits}, {"history", draft_trace.history}});
    }
    std::ofstream out(argv[8]);
    out << result << '\n';

    llama_free(draft);
    llama_free(target);
    llama_model_free(draft_model);
    llama_model_free(target_model);
    return out ? 0 : 1;
}
