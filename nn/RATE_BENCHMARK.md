# Held-out synthetic body-rate benchmark

Updated 2026-11-29. This is a **software fixture**. It is not an IDSIA recording, not PX4 SITL, and not a flight of this aircraft. No FPGA bitstream, hls4ml conversion, or onboard timing measurement was run.

The comparison below is the reproducible held-out result. The earlier IDSIA network still does **not** beat persistence on its reserved random flights ([IDSIA_DATASET.md](IDSIA_DATASET.md)). The mixed-manoeuvre scores in [IMPROVEMENTS.md](IMPROVEMENTS.md) reuse those already exposed recordings, so they are development scores, not this test.

## Question

Predict the measured body rate 50 ms ahead from eight past and current snapshots of body rate and normalized motor command. The same windows are given to persistence, ridge regression, and the network. A result counts as a clear win only when MAE is more than 2% lower. Smaller differences are ties. That rule was fixed from validation-seed scatter before the test flights were scored.

## Split

Thirty-two flights, eight each of square, chirp, random, and gentle commands. Each flight is its own group. Indices 0–3 train, 4–5 select the epoch, and 6–7 are the test. The assignment is in `nn/synthetic_rates.py` and was not changed after looking at test scores. Overlapping windows from one flight stay in one split. There are 3,104 test windows (776 per manoeuvre). Those windows are correlated; they are not 3,104 independent flights.

Training checksums the test files and does not read their samples. `dataset_audit` records `"loaded": false` for every test flight.

## Plant

100 Hz, body frame FRD, motor order front-left, front-right, rear-right, rear-left. Commands are normalized outputs in `[0.05, 0.95]`. The logged gyro is the plant rate plus independent `N(0, 0.01)` rad/s noise. One plant is shared by every flight:

- motor lag: 50 ms first-order
- torque: `diag(18, 16, 7)` times `MIXER @ applied²`, with

```
MIXER = [[1, -1, -1, 1],
         [1,  1, -1, -1],
         [-1, 1, -1,  1]]
```

- drag: `diag(1.3, 1.2, 0.8) ω + diag(0.25, 0.22, 0.10) ω³`
- rigid-body coupling: `(0.55 ωy ωz, -0.48 ωz ωx, 0.25 ωx ωy)`

Square flights switch a constant differential command every 0.6–1.0 s. Chirp flights sweep about 0.4–4 Hz. Random flights use smoothed torque-mode noise. Gentle flights are slow sinusoids below 0.4 Hz. The generator is `nn.synthetic_rates`, seed `20261129`. The committed files are `nn/fixtures/rate-benchmark-v1/`.

## What was selected on validation

A plain 56→32→3 or 56→24→3 ReLU network, the same size family as the 1,923-parameter IDSIA model, did not beat ridge on pooled validation MAE. A two-layer network without a linear path also lost, particularly on square steps: it underfit the mostly linear motor lag. Horizons of 100–200 ms made that gap worse, so the horizon stayed at 50 ms. History stayed at eight samples, which covers the 50 ms lag.

The frozen model is ridge on the normalized inputs, plus a zero-initialized ReLU head (56→24→16→3) that learns the residual. Epoch 0 is exactly ridge and can be kept. Ridge penalties from 0.01 to 0.3 changed validation ridge MAE only in the fourth significant digit; 0.1 was frozen. Seeds 7, 11, and 21 all beat ridge on validation overall and did not clearly beat it on random. Seed 7 is the reported run. The head is trained with Adam at learning rate 0.003, batch size 128, at most 40 epochs, and patience 8 on validation MAE in rad/s. Input normalization and both scales use training windows only.

The selected epoch was 21. Validation MAE, not used as the result, was persistence 0.069194, ridge 0.017925, network 0.016055 rad/s.

## Held-out test

3,104 windows, 50 ms ahead, rates in rad/s. Lower is better. The network has **1,990 parameters**: 171 in the frozen ridge map and 1,819 in the ReLU head (about 8 KB of float32 values before normalization and file overhead). That is still a small dense model, in the same range as the 1,923-parameter network, and remains a plausible hls4ml candidate. No synthesis was run.

| Manoeuvre | Persistence MAE / RMSE | Ridge MAE / RMSE | Network MAE / RMSE |
| --- | ---: | ---: | ---: |
| Pooled | 0.072647 / 0.106807 | 0.018503 / 0.024937 | **0.016999 / 0.023131** |
| Square | 0.094270 / 0.137429 | 0.023580 / 0.032794 | 0.021137 / 0.030227 |
| Chirp | 0.117708 / 0.145727 | 0.017885 / 0.022534 | 0.015340 / 0.019279 |
| Random | 0.041513 / 0.057309 | 0.018228 / 0.024038 | 0.018092 / 0.023848 |
| Gentle | 0.037099 / 0.047150 | 0.014319 / 0.018064 | 0.013427 / 0.016913 |

Pooled network MAE is 76.6% below persistence and **8.1% below ridge**. Pooled RMSE is 7.2% below ridge. Each manoeuvre has 776 windows, so the unweighted mean of the four manoeuvre MAEs matches the pooled MAE. It is not a second experiment.

Per-axis pooled MAE also drops on every axis: roll 0.022140→0.020246, pitch 0.020008→0.018299, yaw 0.013362→0.012452 rad/s (ridge→network).

Clear wins against ridge: square (10.4% MAE), chirp (14.2%), and gentle (6.2%). **Random is a tie.** The network MAE there is only 0.75% below ridge, inside the 2% band, and the RMSE gap is about the same size. Do not describe random flights as a network win.

A second run of the frozen command reproduced these test metrics exactly, on both the CUDA and CPU builds of Torch 2.15.0, on this machine. The Keras archive hash can still change between saves; judge the metrics, not that hash.

## Reproduce

From the repository root, with Python 3.12 and the versions used for the table (NumPy 2.5.5, pandas 2.3.3, h5py 3.16.0, Keras 3.15.1, Torch 2.15.0). CPU Torch is enough:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu
.venv/bin/python -m pip install numpy==2.5.5 pandas==2.3.3 h5py==3.16.0 keras==3.15.1
.venv/bin/python -m unittest discover -s nn/tests -v
.venv/bin/python -m nn rate-train \
  --dataset nn/fixtures/rate-benchmark-v1/dataset.json \
  --config nn/configs/rate-benchmark-v1.json \
  --output nn/models/rate-benchmark-v1
.venv/bin/python -m nn rate-evaluate \
  --dataset nn/fixtures/rate-benchmark-v1/dataset.json \
  --model nn/models/rate-benchmark-v1 \
  --output nn/results/rate-benchmark-v1-test.json \
  --acknowledge-test
```

`rate-train` refuses to score the test split. `rate-evaluate` does not refit. Both refuse to overwrite an existing directory or report. Generated models and reports stay under `nn/models` and `nn/results` and are gitignored. The fixture CSVs are committed.

GitHub Actions runs the neural unit tests, including this held-out training, on Ubuntu. The existing host job is unchanged.

## What is still weak

- The plant is one fixed rigid-body toy with additive gyro noise. It has no wind, battery sag, estimator delay, or airframe flex.
- Part of every error is the 0.01 rad/s measurement noise. A perfect clean-rate prediction would still show about 0.008 rad/s MAE against the noisy target. The network's remaining advantage over ridge is a few thousandths of a rad/s.
- Random commands are where ridge already captures almost all of the predictable signal.
- Nothing here transfers to the IDSIA Crazyflie logs or to this project's airframe. Those still need new flights and a split that is not reused for tuning.
- hls4ml conversion, quantization, and on-board latency were not measured. A small parameter count only means the model is small enough to try.
