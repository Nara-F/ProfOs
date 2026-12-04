// Included after server_slot and json are defined by the pinned llama-server.
#pragma once
#include "profos-device.hpp"
#include <map>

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
    const int status = llama_decode(ctx, batch);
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
    const json receipt = {{"decode_id", decode_id}, {"status", status}, {"n_tokens", batch.n_tokens},
                          {"complete", complete}, {"fenced", fenced}, {"members", members},
                          {"start_ns", start}, {"returned_ns", returned}, {"end_ns", end}};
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
