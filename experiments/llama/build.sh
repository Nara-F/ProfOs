#!/usr/bin/env bash
# Build the Phase 2 server from its pinned upstream release. Extra arguments
# are passed to CMake, e.g. -DVulkan_INCLUDE_DIR=... -DVulkan_LIBRARY=...
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=${PROFOS_LLAMA_WORK:-"$here/../../outputs/phase2"}
revision=59fc1ec8e83b14354c1a3a8acf8c5c2cbf9af42f  # b6850
src="$work/llama.cpp"
mkdir -p "$work"
if [[ ! -d "$src" ]]; then
    tmp=$(mktemp -d "$work/fetch.XXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    git -C "$tmp" init -q
    git -C "$tmp" remote add origin https://github.com/ggml-org/llama.cpp.git
    git -C "$tmp" sparse-checkout set --no-cone '/*' '!/models/'
    git -C "$tmp" fetch -q --depth=1 --filter=blob:none origin "$revision"
    git -C "$tmp" checkout -q --detach FETCH_HEAD
    test "$(git -C "$tmp" rev-parse HEAD)" = "$revision"
    echo "$revision" > "$tmp/.profos-upstream"
    mv -- "$tmp" "$src"
    trap - EXIT
fi
if [[ $(cat "$src/.profos-upstream" 2>/dev/null) != "$revision" ]]; then
    echo "Unrecognized source tree at $src. Select a fresh PROFOS_LLAMA_WORK directory." >&2
    exit 1
fi
for diff in server.patch vulkan.patch ubatch.patch; do
    if ! patch -d "$src" -p1 --force -R --dry-run -s < "$here/$diff" >/dev/null 2>&1; then
        patch -d "$src" -p1 --forward < "$here/$diff"
    fi
done
for header in profos-device.hpp profos-decode.hpp; do
    cmp -s "$here/$header" "$src/tools/server/$header" || cp "$here/$header" "$src/tools/server/"
done
cmake -S "$src" -B "$work/build" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DLLAMA_BUILD_COMMIT="$revision" -DLLAMA_BUILD_NUMBER=6850 \
    -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DGGML_VULKAN=ON "$@"
cmake --build "$work/build" --target llama-server --parallel "${CMAKE_BUILD_PARALLEL_LEVEL:-6}"
