"""Count raw wave occupancy events using the pinned standalone AMD decoder v1 API."""
import argparse
import ctypes as ct
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from gpu_sqtt import read_capture

# ROCm/rocprof-trace-decoder commit 7e58204a955e5787b9b38087f3ad502f07ff78ef,
# releases/linux_glibc_2_28_x86_64/librocprof-trace-decoder.so, include/trace_decoder_types.h.
DECODER_SHA = "3f58eeb657b3bf7fd12e0e9ef512c73d95780fe5c2ce89101ca1ace97410c053"
Pointer = ct.c_void_p
Size = ct.c_uint64


class ProgramCounter(ct.Structure):
    _fields_ = [("address", Size), ("code_object_id", Size)]


class Occupancy(ct.Structure):
    _fields_ = [("pc", ProgramCounter), ("time", Size), ("reserved", ct.c_uint8),
                ("wgp", ct.c_uint8), ("simd", ct.c_uint8), ("slot", ct.c_uint8), ("flags", ct.c_uint32)]


def decode(payload, decoder):
    # Parse one engine at a time so slot IDs never cross shader-engine boundaries.
    data = (ct.c_uint8 * len(payload)).from_buffer_copy(payload)
    source = iter([data])
    slots = defaultdict(list)
    pcs = Counter()
    record_counts = Counter()
    fill_t = ct.CFUNCTYPE(Size, ct.POINTER(Pointer), ct.POINTER(Size), Pointer)
    events_t = ct.CFUNCTYPE(ct.c_int, ct.c_int, Pointer, Size, Pointer)
    isa_t = ct.CFUNCTYPE(ct.c_int, Pointer, ct.POINTER(Size), ct.POINTER(Size), ProgramCounter, Pointer)

    @fill_t
    def fill(buffer, length, _):
        if next(source, None) is None:
            return 0
        buffer[0] = ct.addressof(data)
        length[0] = len(data)
        return len(data)

    @events_t
    def events(kind, ptr, n, _):
        record_counts[kind] += n
        if kind == 1:  # ROCPROFILER_THREAD_TRACE_DECODER_RECORD_OCCUPANCY
            for event in (Occupancy * n).from_address(ptr):
                start = bool(event.flags & 1)
                slots[event.wgp, event.simd, event.slot].append((event.time, start))
                if start:
                    pcs[event.pc.address, event.pc.code_object_id] += 1
        return 0

    @isa_t
    def no_isa(*_):
        return 3  # INVALID_ARGUMENT for unprovided ISA; this probe consumes only occupancy.

    decoder.rocprof_trace_decoder_parse_data.argtypes = [fill_t, events_t, isa_t, Pointer]
    status = decoder.rocprof_trace_decoder_parse_data(fill, events, no_isa, None)
    if status or not slots:
        raise RuntimeError(f"No usable occupancy trace (decoder status {status})")
    complete, unmatched = 0, 0
    for transitions in slots.values():
        active = False
        for _, start in sorted(transitions, key=lambda item: item[0]):
            if start == active:
                unmatched += 1
            elif not start:
                complete += 1
            active = start
        unmatched += active
    return dict(occupancy_records=record_counts[1], paired_wave_intervals=complete, unmatched_edges=unmatched,
                wgp_count=len({k[0] for k in slots}), wgp_simd_count=len({k[:2] for k in slots}),
                starts_per_distinct_pc=sorted(pcs.values(), reverse=True), wave_records=record_counts[3])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--decoder", type=Path, required=True)
    p.add_argument("--capture", type=Path, default=Path("outputs/shared.rgp"))
    p.add_argument("--summary", type=Path, default=Path("outputs/gpu-sqtt-decode.json"))
    args = p.parse_args()
    if args.summary.resolve() in {args.capture.resolve(), args.decoder.resolve()}:
        p.error("choose a separate summary destination")
    if hashlib.sha256(args.decoder.read_bytes()).hexdigest() != DECODER_SHA:
        p.error("provide the pinned decoder from the revision named in the script")
    blob, _, spans = read_capture(args.capture)
    decoder = ct.CDLL(str(args.decoder.resolve()))
    result = dict(decoder_sha256=DECODER_SHA, capture_sha256=hashlib.sha256(blob).hexdigest(),
                  engines=[decode(memoryview(blob)[pos:pos+size], decoder) for pos, size in spans])
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
