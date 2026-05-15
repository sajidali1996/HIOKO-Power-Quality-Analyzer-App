# PQA Logger (Python Equivalent of MATLAB App)

This project recreates the MATLAB `referenceApp.mlapp` as a Python desktop application with a professional UI and stronger resilience.

## Equivalent Features Implemented

- TCP connection/disconnection to instrument IP on port `3390`
- Parameter selection for `:MEAS?` queries
- Periodic logging with configurable interval
- Live current reading display
- In-memory log buffer with timestamp columns
- Save logged data to CSV with dynamic headers
- Browse and set output folder
- Clear selections and logs

## Reliability and Safety Improvements

- Every UI action is wrapped with guarded exception handling
- Connection and measurement errors are trapped and shown as non-fatal messages
- Background measurement worker prevents UI freezing
- Logging automatically stops on measurement failure
- Graceful disconnect and timer stop during app close
- Global exception hook captures unexpected failures and shows a controlled error dialog

## Files

- `pqa_logger_app.py`: Main application
- `requirements.txt`: Python dependency

## Setup

1. Create and activate a Python environment.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Run the app:
   ```bash
   python pqa_logger_app.py
   ```

## Notes

- The app expects instrument responses as comma-separated numeric values terminated by CR/LF.
- If a value cannot be parsed as a number, it is recorded as `NaN` instead of crashing.
- If the instrument returns fewer values than requested, missing values are padded with `NaN`.
