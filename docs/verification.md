# Verification record

Initial verification: 2026-10-11. The root check script reproduces the software checks and writes fresh integration evidence.

Repository preparation check: 2026-10-14, macOS arm64, AppleClang 21, CMake 3.31, Rust 1.98.1. `python3 scripts/check.py --gamepad` passed both C++ suites, Rust formatting and Clippy in both feature configurations, 43 default / 44 gamepad library tests, and 7 CLI tests per configuration. All seven integration scenarios reproduced the outcomes below, including the explicitly recorded noisy-motion failure. This is local evidence; GitHub Actions reports its own platform results.

## Result

The three desktop software components are implemented and their component tests pass. Cross-component integration works for the nominal fixtures, but the noisy-image scenario exposes a conservative search-boundary rejection limitation. This is a desktop prototype, not a flight-ready system.

## Independently rerun component checks

| Component | Command | Observed result |
|---|---|---|
| Ground station | `cargo test --manifest-path groundstation/Cargo.toml --features gamepad --quiet` | 44 library and 7 CLI integration tests passed |
| Vision | CMake build and CTest, reproduced by `scripts/check.py` | CTest 1/1 passed with ASan/UBSan enabled |
| Simulation | CMake build and CTest, reproduced by `scripts/check.py` | CTest 1/1 passed |

The vision test binary contains 312 checks and the simulation test binary contains 413 assertions/checks. These counts are not separate CTest cases. A pre-existing linker search-path warning for `/usr/local/opt/zstd/lib` did not prevent either build or test suite from passing.

## Cross-component checks

The integration check generated each scenario with `quad-sim`, ran the generated manifest through `quad-vision`, evaluated its output against independent generated truth, and replayed generated commands through `quad-groundstation`. Seed was 1 throughout.

| Scenario | Vision result | Evaluation |
|---|---|---|
| nominal | 5/5 valid pairs; zero displacement error | Pass |
| translation_cardinal | 6/6 valid pairs, including exact ±8 px shifts; zero displacement error | Pass |
| low_texture | All 3 pairs invalid, as required | Pass: correct rejection, not a zero-error motion measurement |
| image_noise | 2/6 valid pairs; four noisy ±8 px movements rejected | **Fail for full valid coverage**; the two accepted pairs had zero displacement error |
| dropped_frame | 4/4 valid pairs with proper time intervals; zero displacement error | Pass |
| frozen_frames | 4/4 valid image-displacement pairs; zero displacement error | Pass for image content only; does not detect a stuck camera or prove physical hovering |
| command_stale_gap | No image sequence | Replay passed and reported one 680,000 µs gap above the 250,000 µs timeout |

All seven generated command logs passed offline replay and subsequent schema validation. Offline replay does not demonstrate physical control or closed-loop flight.

## Reproduce the checks

From the repository root:

```sh
python3 scripts/check.py --gamepad
```

This runs the component builds/tests, Rust formatting and Clippy, and the seven scenarios above. Each invocation creates a new `build/integration/run-*` directory containing original fixtures, actual estimates, command replay, gap reports, evaluation reports, and `summary.json`. Outputs are ignored by Git; GitHub Actions uploads them as per-platform artifacts.

The `image_noise` evaluator still exits 3 and reports failure. The script accepts only its exact documented result (2 covered of 6 valid motions, 4 missed, no false-valid rows or timestamp mismatch, zero error on accepted rows), prints a visible warning, and records `vision=known_limitation`. Unexpected results fail the check. `--strict-noise` also returns failure for the known limitation. CI therefore checks for regressions against the current prototype, not full valid coverage across every scenario.

## Outstanding vision limitation

Both `vision/src/kernel.cpp` and `vision/src/reference.cpp` accept a best match on the ±8 pixel search edge only when the matching score is exactly zero. Noise makes that exact equality fail, so the four cardinal edge shifts in `image_noise` are conservatively marked invalid. Valid coverage is 0.333333. The evaluator correctly returns exit 3 and `overall_success=0`.

This was not hidden by changing fixtures, dropping failing rows, or weakening the evaluation. The source algorithm was not changed during this status check. Before camera integration, decide whether to expand the search with a guard region, improve edge confidence, or specify a narrower supported motion envelope; retain out-of-range and ambiguity rejection tests.

## Not verified

- Actual PX4/Gazebo/SIH operation or closed-loop simulation.
- Physical DualShock 4 stick signs and end-to-end gamepad behavior.
- Camera capture, calibration, gyro/range alignment, or conversion into PX4 optical-flow measurements.
- HLS synthesis, FPGA timing/resources, bitstream deployment, aircraft assembly, or flight.

## Neural capture and path display — 2026-11-16

The neural project is consolidated under `nn/`, with its original Desktop
directory preserved. Python exports validated prediction JSONL; the Rust ground
station captures accepted source bytes and renders separate planned, predicted
and observed position paths. The optional live listener is read-only and
loopback-only. Invalid, rejected, stale and disconnected sources clear the
current forecast.

On this macOS arm64 host, the following full check passed using the project
virtual environment and Rust 1.98.1:

```sh
PATH=/Users/mubashirosmani/.rustup/toolchains/1.98.1-aarch64-apple-darwin/bin:$PATH \
  .venv/bin/python scripts/check.py --neural
```

- Both C++ CTest suites passed, with vision sanitizers enabled.
- Rust formatting and strict Clippy passed; 51 library, 7 original CLI and
  6 prediction CLI tests passed (64 total).
- All 42 neural tests passed in 15.184 seconds. This includes both model modes,
  causal inputs, provenance/checksums, malformed/stale inputs, shape validation,
  exact integer timestamps, saved real-log inference and fixture training.
- All seven original integration scenarios reproduced their documented result,
  including the visible `image_noise` limitation (2/6 valid motions covered).
- Fresh fixture training produced 600 exported packets: 593 valid trajectory
  forecasts and seven invalid warmup packets. Rust captured all 600 with no
  rejections; parsed capture matched the source exactly. Synthetic provenance
  and a generated standalone dashboard were verified.

Evidence is local and ignored by Git: `build/host-neural-check.log`,
`build/integration/run-h6zx4wqi/` and
`build/neural-integration/run-e97pw9o4/`.

Actual headless Chromium verification also passed. Offline replay was checked
at 1440×1100 and 390×844, including timeline, Play, warmup clearing, separate
forecast drawing and mobile overflow. A live browser check used the real paced
Python exporter into Rust stdin: a valid ten-point forecast appeared, pausing
the exporter cleared it as stale, resuming restored it, and EOF cleared it as
disconnected. All 600 captured source packets were byte-identical, final replay
opened successfully, and no browser JavaScript errors occurred. Live evidence,
screenshots and result metadata are in `build/neural-live-rMEdsE/`; offline
screenshots are `build/neural-dashboard-desktop.png` and
`build/neural-dashboard-mobile.png`. The additional DOM/canvas regression script
`groundstation/tests/dashboard_runtime.cjs` also passed.

The existing IDSIA model produced 6,369 valid rate forecasts from 8,068 source
anchors, with null position/velocity and no position path. Its prior validation
MAE remains worse than persistence. The displayed trajectory demo uses an
actually trained synthetic model and a separate display route; it is not
evidence of real-flight path accuracy. Real trajectory training, aircraft sensor
acquisition, autonomous route selection/control, PX4 SITL, HLS synthesis and
FPGA execution remain unverified. Optional gamepad feature checks were not
rerun for this neural-only extension; the earlier result above is historical.

### Source publication check — 2026-11-17

Before publishing the neural source, `.venv/bin/python scripts/check.py --neural`
passed again with Rust 1.98.1 on this host: both C++ suites, Rust formatting and
strict Clippy, all 64 Rust tests, all 42 neural tests, the seven existing
integration scenarios and a newly trained 600-packet trajectory capture. The
documented noisy-image coverage limitation remains unchanged. Evidence is in
`build/neural-push-check.log`, `build/integration/run-b3egjqn4/` and
`build/neural-integration/run-vrn8z01u/`.

A separate source-only copy, excluding local datasets, saved models and results,
ran the neural suite successfully: 41 tests passed and the optional saved-IDSIA
regression was explicitly skipped. Both forecast modes and actual fixture-model
training still ran. That regression runs normally when its local model and
flight log are available; incomplete/corrupt artifacts still fail validation.
Source-only evidence is in `build/neural-source-only-check.log` and
`build/neural-source-only-pl7wk7wi/`. The Node dashboard runtime regression also
passed. Data, weights, generated results, virtual environments and build outputs
remain excluded from Git.

## Held-out rate benchmark — 2026-11-29

The committed fixture `nn/fixtures/rate-benchmark-v1` and
`python -m nn rate-train` / `rate-evaluate` are the reproducible body-rate
comparison. Training does not read the test flights. The scored model has 1,990
parameters. On 3,104 held-out windows its pooled MAE is 0.016999 rad/s, versus
0.018503 for ridge and 0.072647 for persistence. Random manoeuvres stay inside
the 2% tie band against ridge. The protocol and table are in
`nn/RATE_BENCHMARK.md`. This is a software fixture, not an IDSIA or airframe result.

`KERAS_BACKEND=torch python -m unittest discover -s nn/tests -v` was run on this
Linux host with Python 3.12.3, NumPy 2.5.5, pandas 2.3.3, h5py 3.16.0, Keras
3.15.1 and Torch 2.15.0+cpu. 47 tests passed and 1 was skipped (the optional
saved-IDSIA regression; those files are not in the checkout) in about 10
seconds. The same held-out metrics were reproduced with Torch 2.15.0+cu132.
hls4ml, FPGA execution, PX4 SITL, and a new IDSIA training run were not
performed.

`python3 scripts/check.py --gamepad` was also run on this host with Rust 1.98.1.
It passed and still reports the documented `image_noise` limitation (2 of 6
valid motions). That command does not train the rate benchmark; the neural unit
run above does.
