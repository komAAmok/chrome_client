# Synchronous WebSocket batch receive review (2027-01-01)

The candidate added recv_many(timeout, limit, max_bytes) to the modern and
Python 3.6 native modules. It waited for the first frame, then moved up to 16
already queued frames (capped at 256 KiB) across the native boundary. Frame order,
close/error delivery and fragment timeout recovery were covered in offline
tests. The change was reverted because the repeated A/B did not show a stable
throughput or CPU benefit.

## Measurement

Linux x86_64, CPython 3.12.3, release extension, one local Engine. The same
loopback fixture was used in eight adjacent pairs; old single-frame receive and
candidate batch receive ran in alternating order. Each arm used 64 sockets and
validated every payload. Single-frame echo ran 64 rounds per socket. Push burst
sent one client trigger followed by 64 server frames and ran 16 rounds per
socket. Latency is the operation round-trip p99 reported by bench-binary-io.
All per-pair rows are in the raw JSON under perf/websocket-sync-batch-20270101.json.

| Shape | Arm | Median frames/s | Median client CPU us/frame | Median round p99 ms |
|---|---|---:|---:|---:|
| Single echo | Existing receive | 1,559.7 | 358.39 | 104.00 |
| Single echo | Batch receive | 1,553.1 | 359.44 | 104.10 |
| 64-frame push | Existing receive | 72,011.0 | 40.44 | 98.96 |
| 64-frame push | Batch receive | 70,469.1 | 41.52 | 95.69 |

The single echo was effectively unchanged. The batch arm used 2.1% less burst
throughput and 2.7% more client CPU per frame; p99 was 3.3 ms lower. Pair ranges
overlapped, with a high-throughput outlier in each burst arm. This does not
support keeping the extra native surface and queue movement for a claimed
concurrency improvement. Async WebSocket already drains events in batches; HTTP
async drain usually receives one Core notification per request, so a Python-only
batch adjustment would not reduce those wakeups.
