#!/bin/bash
# Booted without a public IP. Block new inbound connections before enabling egress.
set -euo pipefail
mkdir -p /var/tmp/profos
cd /var/tmp/profos
exec >build.log 2>&1
mark() { printf 'PROFOS_STAGE %s\n' "$*" >/dev/ttyS0; }
trap 'mark "ERROR line=$LINENO"; tail -15 build.log | cut -c1-300 >/dev/ttyS0' ERR
iptables -I INPUT 1 ! -i lo -m conntrack --ctstate NEW -j DROP
mark NET_READY
for ((i=0; i<90; i++)); do
    if curl -sfI --connect-timeout 2 --max-time 3 https://github.com >/dev/null; then break; fi
    sleep 2
done
backend=$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/profos-backend)
export DEBIAN_FRONTEND=noninteractive
if ! command -v cmake || ! command -v ninja || ! command -v g++; then
    apt-get -qq -o DPkg::Lock::Timeout=120 update
    apt-get -qq -y -o DPkg::Lock::Timeout=120 install build-essential cmake ninja-build curl patch
fi
src=https://codeload.github.com/ggml-org/llama.cpp/tar.gz/59fc1ec8e83b14354c1a3a8acf8c5c2cbf9af42f
model=https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/09816acd5d99df7be770d85ea30822623dab342c/SmolLM2-135M-Instruct-Q4_K_M.gguf
curl -fsSL --retry 2 --max-time 180 "$model" -o model.gguf &
model_pid=$!
curl -fsSL --retry 2 --max-time 180 "$src" -o upstream.tgz
mkdir source
tar xzf upstream.tgz -C source --strip-components=1
wait "$model_pid"
echo '2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d  model.gguf' | sha256sum -c -
opts=(-DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DGGML_NATIVE=OFF)
if [[ "$backend" == cuda ]]; then
    export PATH=/usr/local/cuda/bin:$PATH
    if ! nvidia-smi -L; then
        if [[ -f /opt/deeplearning/install-driver.sh ]]; then bash /opt/deeplearning/install-driver.sh; else modprobe nvidia; fi
    fi
    nvidia-smi --query-gpu=name,driver_version,uuid,memory.total --format=csv,noheader >hardware.txt
    command -v nvcc
    opts+=(-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=75-real)
else
    lscpu | grep -m1 'Model name:' >hardware.txt
fi
mark COMPILE
cmake -G Ninja -S source -B build -DCMAKE_BUILD_TYPE=Release "${opts[@]}"
cmake --build build --target llama-server -j 7
mark AWAIT_PAYLOAD
while ! curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/profos-job -o job.b64; do sleep 3; done
base64 -d job.b64 | tar xz
patch -d source -p1 <server.patch
cp profos-*.hpp source/tools/server/
cmake --build build --target llama-server -j 5
mark RUN
OPENBLAS_NUM_THREADS=1 python3 cloud_probe.py --binary build/bin/llama-server --model model.gguf --backend "$backend" --out raw.json
# Emit a digest across ordered chunks. Serial console startup logs can interleave lines.
python3 - <<'PY' >/dev/ttyS0
import base64,gzip,hashlib,pathlib
raw=pathlib.Path('raw.json').read_bytes()
data=base64.b64encode(gzip.compress(raw)).decode()
for idx,pos in enumerate(range(0,len(data),640)):
    print('PROFOS_CHUNK',idx,data[pos:pos+640],flush=True)
print('PROFOS_FINISHED', (len(data)+639)//640, hashlib.sha256(raw).hexdigest(),flush=True)
PY
