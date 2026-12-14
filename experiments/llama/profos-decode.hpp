// Included after server_slot and json are defined by the pinned llama-server.
#pragma once
#include "profos-device.hpp"
#include <map>

#ifdef PROFOS_UBATCH_API
using profos_positions = std::vector<std::pair<int, int>>;
using profos_slices = std::vector<profos_positions>;

static profos_positions profos_tokens(llama_batch batch) {
    profos_positions positions;
    for (int i = 0; i < batch.n_tokens; ++i) {
        if (!batch.pos || !batch.n_seq_id || !batch.seq_id ||
                batch.n_seq_id[i] != 1 || !batch.seq_id[i]) {
            throw std::runtime_error("expected one slot and position per token");
        }
        positions.emplace_back(batch.seq_id[i][0], batch.pos[i]);
    }
    return positions;
}

static void profos_micro(void * user, llama_batch slice) {
    static_cast<profos_slices *>(user)->push_back(profos_tokens(slice));
}
#endif

static int profos_decode(llama_context * ctx, llama_batch batch,
                         const std::vector<server_slot> & slots) {
    const char * path = profos_trace_path();
    if (!path) {
        return llama_decode(ctx, batch);
    }

    // The server scheduler calls decode on one thread. Slot bindings stay stable
    // until it processes the return code; an unsuccessful retry has its own ID.
    static uint64_t next_id = 0;
    const uint64_t decode_id = ++next_id;
    const bool fenced = profos_device_window::enabled();
    if (fenced) {
        llama_synchronize(ctx);
    }
    profos_device_window device(decode_id);
    auto now = [] {
        return std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now().time_since_epoch()).count();
    };
    const auto start = now();
#ifdef PROFOS_UBATCH_API
    static const bool observe = std::getenv("PROFOS_UBATCH") != nullptr;
    profos_slices slices;
    const int status = observe ? profos_decode_observed(ctx, batch, profos_micro, &slices)
                               : llama_decode(ctx, batch);
#else
    const int status = llama_decode(ctx, batch);
#endif
    const auto returned = now();
    if (fenced) {
        llama_synchronize(ctx);
    }
    const auto end = fenced ? now() : returned;
    device.finish();

    bool complete = status == 0;
    std::map<int, int> counts;
    for (int i = 0; complete && i < batch.n_tokens; ++i) {
        if (!batch.n_seq_id || !batch.seq_id || batch.n_seq_id[i] != 1 || !batch.seq_id[i]) {
            complete = false;
            break;
        }
        const int seq = batch.seq_id[i][0];
        if (seq < 0 || static_cast<size_t>(seq) >= slots.size() ||
            slots[seq].id != seq || !slots[seq].is_processing() || !slots[seq].task) {
            complete = false;
            break;
        }
        ++counts[seq];
    }
    json members = json::array();
    if (complete) {
        for (const auto & count : counts) {
            const auto & slot = slots[count.first];
            members.push_back({{"slot_id", slot.id}, {"task_id", slot.task->id},
                               {"tokens", count.second}});
        }
    }
    json receipt = {{"decode_id", decode_id}, {"status", status}, {"n_tokens", batch.n_tokens},
                          {"complete", complete}, {"fenced", fenced}, {"members", members},
                          {"start_ns", start}, {"returned_ns", returned}, {"end_ns", end}};
#ifdef PROFOS_UBATCH_API
    if (observe) {
        receipt["input_positions"] = profos_tokens(batch);
        receipt["ubatches"] = slices;
    }
#endif
    static std::ofstream out(path, std::ios::app);
    if (!(out << receipt.dump() << std::endl)) {
        throw std::runtime_error("cannot write PROFOS_TRACE");
    }
    return status;
}

// Independent of the slot/result code. The broker generates one opaque
// ticket per accepted ingress request and retains its own peer identity map.
static void profos_admit(const json & body, int task_id) {
    const auto ticket_it = body.find("profos_ticket");
    if (ticket_it == body.end() || !ticket_it->is_string()) {
        return;
    }
    const auto ticket = ticket_it->get<std::string>();
    if (ticket.size() != 20 || ticket.find_first_not_of("0123456789abcdef") != std::string::npos) {
        return;
    }
    static std::mutex mutex;
    std::lock_guard<std::mutex> lock(mutex);
    static std::ofstream out(std::string(profos_trace_path()) + ".admit", std::ios::app);
    const json record = {{"ticket", ticket}, {"task_id", task_id}};
    if (!(out << record.dump() << std::endl)) {
        throw std::runtime_error("cannot write PROFOS_TRACE.admit");
    }
}
