# Workspace output transfers on the M900

Plain SSH reproduced the long waits seen during the [Rust and Go builds](languages.md).
Both the M1 client and the OpenBSD M900 used Wi-Fi.
The SSH alias used Tailscale with a direct peer connection.
For the LAN comparison, SSH connected to the same machine's private address and checked the same host key.

## Isolating the download

The original ripgrep binary was no longer available.
I generated a 13,865,712-byte file that produced the same 4,020,847-byte compressed payload, then repeated the test with the worker's 17,122,276-byte Go executable.
Neither test compiled code.

| Payload | Route | distx | SSH | Pairs |
| --- | --- | ---: | ---: | ---: |
| Matched size | Tailscale | 16.20 s | 17.23 s | 3 |
| Matched size | LAN | 18.45 s | 20.86 s | 3 |
| Go executable | Tailscale | 33.09 s | 28.94 s | 1 |
| Go executable | LAN | 26.79 s | 26.52 s | 1 |

Times are medians from the [raw measurements](workspace-transfer.csv).
The small sample and overlapping ranges make it hard to rank the routes or tools.
The Go executable produced 7,594,139 bytes of file payload.

For the matched file over Tailscale, the median client read time was 16.10 s.
This includes waiting for the worker and the connection.
Worker compression took 104 ms and local reconstruction and verification took 59 ms.
The stages overlap, so adding them would double count some work.

## When the client already has a copy

I repeated the same worker-side copy over Tailscale, with three measurements per case.
Each command ran on the worker, including the unchanged cases.

| Case | Median wall time | Median download in bytes |
| --- | ---: | ---: |
| Leave the result on the worker | 43 ms | 0 |
| Request a matching output | 219 ms | 0 |
| Append four bytes to the output | 318 ms | 25,624 |
| Restore the original output | 361 ms | 25,602 |

For remote tests and checks, omit `--output` when you only need the command's exit status and logs.
For repeated downloads, keep the previous output at the same local path so distx can reuse its contents.
The four-byte change illustrates the protocol on a controlled input.
A relinked executable may change in many places.

## Measurement details

I used distx `9155227`, connected workspaces, native chunk matching and default workspace compression.
The test project had no source files and each command copied a file already on the worker into `build/`.
For full downloads, I removed the previous local copy outside the timed interval.
For plain SSH, I sent the exact pre-encoded block stream for the same output and saved it locally.
Each route reused its SSH connection with SSH compression off.
I varied the order of the matched-size trials and verified downloaded SHA-256 digests outside the timed interval.

For the reverse direction, the timer included sending the same 4,020,847-byte stream over SSH and computing its digest on the worker.
Three uploads per route took a median of 5.02 s over Tailscale and 4.33 s over LAN.
Payload counts exclude SSH framing, manifests, signatures and control traffic.
An empty timing field means that stage was absent or unmeasured.
I repeated the local-copy and upload tests separately after a preliminary run overlapped a compression experiment.

## Network observations

During a 254-second window of downloads, the M900's Wi-Fi interface counted 157 additional output failures and 172 additional input failures.
The machine's TCP counters recorded 13 more retransmission timeouts in the same interval.
These counters cover all traffic on the worker, so they cannot identify a specific cause.
The client observed out-of-order TCP segments on both SSH connections.
The counters and the plain SSH comparison make a wired repeat on the M900 the most useful next test.

## Could compression help?

I encoded the Go executable on the M900 three times per setting and verified the decoded bytes.
The current workspace protocol produced 7,594,139 bytes in a median of 352 ms.
A separate whole-file zstd test at level 3 produced 6,836,891 bytes in 429 ms.
Level 9 produced 6,265,040 bytes in 761 ms, a reduction of about 17.5% from the current payload.
These are offline measurements with different framing and compression methods.
They do not establish an end-to-end speedup, and zstd is currently available only for single-file C transfers in distx.

## Compiler targets in the earlier builds

The ripgrep test used a temporary OpenBSD package containing Rust 1.98.1 for `x86_64-unknown-openbsd`.
Cargo built for the compiler's native target.
The worker ran the executable, and the client verified the downloaded copy against the worker's digest.
The Go test used Go 1.27.1 on OpenBSD with `GOOS=linux GOARCH=arm64 CGO_ENABLED=0`.
That binary ran on the M1.
Distx transfers the file the build tool produces and preserves its target architecture.
