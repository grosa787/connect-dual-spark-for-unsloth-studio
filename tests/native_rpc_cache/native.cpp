#include "ggml.h"
#include "ggml-alloc.h"
#include "ggml-backend.h"
#include "ggml-impl.h"
#include "ggml-rpc.h"

#include <cstdio>
#include <cstring>

int main(int argc, char ** argv) {
    GGML_ASSERT(argc == 3);
    const bool eviction = std::strcmp(argv[2], "eviction") == 0;
    const bool capacity = std::strcmp(argv[2], "capacity") == 0;
    const bool cross_device = std::strcmp(argv[2], "cross-device") == 0;
    ggml_backend_t backend = ggml_backend_rpc_init(argv[1], 0);
    ggml_backend_t other_backend = cross_device ? ggml_backend_rpc_init(argv[1], 1) : backend;
    GGML_ASSERT(backend);
    ggml_context * ctx = ggml_init({ ggml_tensor_overhead()*3 + ggml_graph_overhead_custom(4, false), nullptr, true });
    auto * left = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, 1);
    auto * right = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, 1);
    auto * result = ggml_add(ctx, left, right);
    auto * graph = ggml_new_graph_custom(ctx, 4, false);
    ggml_build_forward_expand(graph, result);
    auto * graph_buffer = ggml_backend_alloc_ctx_tensors(ctx, backend);
    auto * scratch = ggml_backend_buft_alloc_buffer(ggml_backend_get_default_buffer_type(other_backend), 128);
    GGML_ASSERT(graph_buffer && scratch);

    float input = 2.0f;
    ggml_backend_tensor_set(left, &input, 0, sizeof(input));
    ggml_backend_tensor_set(right, &input, 0, sizeof(input));
    auto run = [&](uint64_t uid) {
        graph->uid = uid;
        GGML_ASSERT(ggml_backend_graph_compute_async(backend, graph) == GGML_STATUS_SUCCESS);
    };
    auto check = [&](float expected) {
        float actual = 0.0f;
        ggml_backend_tensor_get(result, &actual, 0, sizeof(actual));
        GGML_ASSERT(actual == expected);
    };

    run(1);
    run(1);
    check(4.0f);
    if (eviction || capacity) {
        const uint64_t last_uid = capacity ? 1024 : 500;
        for (uint64_t uid = 2; uid <= last_uid; ++uid) {
            run(uid);
        }
    }
    ggml_backend_buffer_free(scratch);
    if (eviction) {
        for (uint64_t uid = 501; uid <= 1024; ++uid) {
            run(uid);
        }
        run(501);
        run(1025);
        run(501);
        run(501);
        check(4.0f);
    } else {
        input = 3.0f;
        ggml_backend_tensor_set(right, &input, 0, sizeof(input));
        run(1);
        run(1);
        check(5.0f);
    }

    ggml_backend_buffer_free(graph_buffer);
    ggml_free(ctx);
    if (cross_device) {
        ggml_backend_free(other_backend);
    }
    ggml_backend_free(backend);
    std::printf("PASS %s across buffer free\n", argv[2]);
}
