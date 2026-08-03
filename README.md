# PQA Data Logger (Python)

Desktop logger for Power Quality Analyzer measurements using a PySide6 UI and TCP/IP instrument communication.

## What This App Does

- Connects to a PQA instrument over TCP (default port 3390).
- Logs selected measurement parameters at high-rate configurable intervals.
- Uses device clock first for sample timestamps, with automatic PC fallback when needed.
- Records timestamp source per sample as PQA or PC.
- Provides a second tab for energy accumulation with 4 independent channels.
- Supports start, pause, resume, stop, reset, and CSV export for both logging modes.
- Preserves in-memory logs across pause, resume, and reconnect cycles.

## Main Features

### 1) Parameter Logger Tab

- Select one or more parameters (for example: Urms1, Irms1, P1, PF1, etc.).
- Configure logging interval from 0.05 s to 3600 s.
- Start, Pause, Resume, Stop, and Reset parameter logging.
- Live reading panel shows latest values and time-source tag.
- Export parameter logs to CSV.

CSV columns are:

- Selected parameter columns (dynamic)
- Timestamp
- TimeSource (PQA or PC)

### 2) Energy Accumulation Tab

- Configure up to 4 channels (slots) with independent intervals.
- Each slot can monitor P1, P2, P3, or P4.
- Energy source modes:
  - PQA Internal Integrator (recommended)
  - App Software Integrator
- Start, Pause, Resume, Stop, Reset, and Export Energy CSV.

Energy CSV columns are:

- Timestamp
- Channel
- PowerParameter
- IntervalSeconds
- EnergySource (PQA or APP)
- PowerWatts
- DeltaEnergyWh
- CumulativeEnergyWh

## Reliability Behavior

- Socket communication is lock-protected and response-buffered.
- Combined clock + measurement query path with fallback strategy is implemented for timestamp robustness.
- On disconnect/timeouts, the app attempts automatic reconnect and resumes previously running sessions.
- UI callbacks are guarded; unexpected exceptions are logged and surfaced safely.
- Global exception hook keeps failure behavior controlled.

## Requirements

- Python 3.10+ (Python 3.11 recommended)
- Dependencies listed in requirements.txt

## Setup

1. Create and activate a virtual environment.
2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Run the application:

```bash
python pqa_logger_app.py
```

## Build Executable (PyInstaller)

Build with the existing spec file:

```bash
python -m PyInstaller PQADataLogger.spec
```

Expected output:

- dist/PQADataLogger.exe

## Project Files

- pqa_logger_app.py: main application code
- requirements.txt: runtime and build dependencies
- PQADataLogger.spec: PyInstaller build configuration

## Notes

- Instrument replies are expected as CR/LF-terminated text.
- Numeric parsing is fault-tolerant; invalid entries are treated as NaN.
- If returned measurement values are fewer than requested, missing values are padded with NaN.
