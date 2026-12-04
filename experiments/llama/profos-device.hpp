#pragma once

// Linux diagnostic path only. Caller fences this llama_context on both sides.
// JSON and trace writes use the same process as the GPU client.
#include <nlohmann/json.hpp>
#include <cerrno>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <fcntl.h>
#include <unistd.h>

class profos_device_window {
public:
    static bool enabled() {
        const char *value = std::getenv("PROFOS_DEVICE");
        return value && std::strcmp(value, "1") == 0;
    }

    explicit profos_device_window(uint64_t decode_id) : id_(decode_id) {
        if (enabled()) emit("begin");
    }

    void finish() const {
        if (enabled()) emit("end");
    }

private:
    using json_t = nlohmann::ordered_json;
    uint64_t id_;

    static json_t clients() {
        json_t result = json_t::object();
        for (const auto &fd : std::filesystem::directory_iterator("/proc/self/fd")) {
            std::error_code error;
            const auto target = std::filesystem::read_symlink(fd.path(), error);
            if (error || target.string().find("/dev/dri/") != 0) continue;
            std::ifstream info(std::filesystem::path("/proc/self/fdinfo") / fd.path().filename());
            std::string driver, device, client, line;
            json_t engines = json_t::object();
            while (std::getline(info, line)) {
                const auto colon = line.find(':');
                if (colon == std::string::npos) continue;
                const std::string key = line.substr(0, colon);
                std::istringstream field(line.substr(colon + 1));
                if (key == "drm-driver") field >> driver;
                else if (key == "drm-pdev") field >> device;
                else if (key == "drm-client-id") field >> client;
                else if (key.compare(0, 11, "drm-engine-") == 0) {
                    uint64_t counter;
                    std::string unit;
                    if (field >> counter >> unit && unit == "ns") engines[key] = counter;
                }
            }
            if (driver == "amdgpu" && !device.empty() && !client.empty()) {
                // Several FDs can denote the same DRM client. Keep one sample.
                result[device + "/" + client] = engines;
            }
        }
        return result;
    }

    static int output() {
        static int fd = [] {
            const char *path = std::getenv("PROFOS_DEVICE_LOG");
            if (!path || !*path) throw std::runtime_error("PROFOS_DEVICE_LOG is required");
            const int out = open(path, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0600);
            if (out < 0) throw std::runtime_error("cannot open PROFOS_DEVICE_LOG");
            return out;
        }();
        return fd;
    }

    void emit(const char *phase) const {
        const auto record = json_t{{"profos_device", 1}, {"phase", phase},
                                   {"decode_id", id_}, {"clients", clients()}}.dump() + "\n";
        const int fd = output();
        ssize_t written;
        do {
            written = write(fd, record.data(), record.size());
        } while (written < 0 && errno == EINTR);
        if (written != static_cast<ssize_t>(record.size())) {
            throw std::runtime_error("incomplete write to PROFOS_DEVICE_LOG");
        }
    }
};
