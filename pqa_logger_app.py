import csv
import logging
import re
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStatusBar,
    QTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QComboBox,
)


APP_TITLE = "Power Quality Analyzer Logger"
TCP_PORT = 3390
LOG_FILE_NAME = "pqa_logger.log"


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE_NAME, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


class PqaTcpClient:
    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._lock = threading.RLock()
        self.timeout_seconds = 1.5
        self._rx_buffer = bytearray()

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    def connect(self, host: str, port: int = TCP_PORT) -> None:
        with self._lock:
            self.disconnect()
            new_sock = socket.create_connection((host, port), timeout=self.timeout_seconds)
            new_sock.settimeout(self.timeout_seconds)
            self._sock = new_sock

    def disconnect(self) -> None:
        with self._lock:
            if not self._sock:
                return
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._rx_buffer.clear()

    def query_measurements(self, command: str) -> List[float]:
        with self._lock:
            if not self._sock:
                raise ConnectionError("No active connection to the instrument.")

            payload = command.strip() + "\r\n"
            self._sock.sendall(payload.encode("utf-8"))
            response = self._recv_line_locked()

        values = self._parse_measurement_values(response)
        if not values:
            raise ValueError("Instrument returned an empty measurement payload.")
        return values

    def query_text(self, command: str) -> str:
        with self._lock:
            if not self._sock:
                raise ConnectionError("No active connection to the instrument.")

            payload = command.strip() + "\r\n"
            self._sock.sendall(payload.encode("utf-8"))
            return self._recv_line_locked()

    def send_command(self, command: str) -> None:
        with self._lock:
            if not self._sock:
                raise ConnectionError("No active connection to the instrument.")

            payload = command.strip() + "\r\n"
            self._sock.sendall(payload.encode("utf-8"))

    def query_measurements_with_device_time(self, command: str) -> tuple[List[float], datetime | None]:
        with self._lock:
            if not self._sock:
                raise ConnectionError("No active connection to the instrument.")

            combined_payload = f":CLOC?;{command.strip()}\r\n"
            self._sock.sendall(combined_payload.encode("utf-8"))
            response = self._recv_line_locked()

            values, device_timestamp = self._parse_combined_clock_and_measurements(response)
            if values:
                return values, device_timestamp

            # Some instruments may return the two query results on separate lines.
            try:
                second_line = self._recv_line_locked()
            except Exception:  # pylint: disable=broad-except
                second_line = ""

            if second_line:
                values, device_timestamp = self._parse_combined_clock_and_measurements(f"{response};{second_line}")
                if values:
                    return values, device_timestamp

            logging.warning("Combined :CLOC?;:MEAS? parsing failed, retrying with separate queries.")

            self._sock.sendall((command.strip() + "\r\n").encode("utf-8"))
            measurement_response = self._recv_line_locked()
            values = self._parse_measurement_values(measurement_response)
            if not values:
                raise ValueError("Instrument returned an empty measurement payload.")

            device_timestamp = None
            try:
                self._sock.sendall(b":CLOC?\r\n")
                clock_response = self._recv_line_locked()
                device_timestamp = self._parse_clock_response(clock_response)
            except Exception as exc:  # pylint: disable=broad-except
                logging.warning("Device clock query failed during fallback path: %s", exc)

            return values, device_timestamp

    def _parse_combined_clock_and_measurements(self, response: str) -> tuple[List[float], datetime | None]:
        segments = [segment.strip() for segment in response.split(";") if segment.strip()]
        if not segments:
            return [], None

        device_timestamp: datetime | None = None
        values: List[float] = []

        for segment in segments:
            if device_timestamp is None:
                maybe_clock = self._parse_clock_response(segment)
                if maybe_clock is not None:
                    device_timestamp = maybe_clock
                    continue

            segment_values = self._parse_measurement_values(segment)
            if segment_values:
                values.extend(segment_values)

        return values, device_timestamp

    def _parse_clock_response(self, response: str) -> datetime | None:
        raw = response.strip()
        if not raw:
            return None

        if " " in raw:
            maybe_header, maybe_values = raw.split(" ", 1)
            if any(ch.isalpha() for ch in maybe_header):
                raw = maybe_values.strip()

        parts = [part.strip() for part in raw.split(",")]
        if len(parts) < 6:
            return None

        try:
            year = int(float(parts[0]))
            month = int(float(parts[1]))
            day = int(float(parts[2]))
            hour = int(float(parts[3]))
            minute = int(float(parts[4]))
            second = int(float(parts[5]))

            if 0 <= year <= 79:
                year += 2000

            return datetime(year, month, day, hour, minute, second)
        except Exception:  # pylint: disable=broad-except
            return None

    def _parse_measurement_values(self, response: str) -> List[float]:
        values: List[float] = []
        for raw_part in response.split(","):
            part = raw_part.strip()
            if not part:
                continue

            try:
                values.append(float(part))
                continue
            except ValueError:
                pass

            match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?", part)
            if not match:
                continue

            try:
                values.append(float(match.group(0)))
            except ValueError:
                continue

        return values

    def _recv_line_locked(self) -> str:
        if not self._sock:
            raise ConnectionError("No active connection to the instrument.")

        deadline = time.monotonic() + self.timeout_seconds

        while True:
            if b"\n" in self._rx_buffer:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out while waiting for instrument response.")
            chunk = self._sock.recv(1024)
            if not chunk:
                raise ConnectionError("Connection closed by the instrument.")
            self._rx_buffer.extend(chunk)

        line, remainder = self._rx_buffer.split(b"\n", 1)
        self._rx_buffer = bytearray(remainder)
        line = line.rstrip(b"\r")
        return line.decode("utf-8", errors="replace")


class WorkerSignals(QObject):
    measurement_ready = Signal(dict)
    measurement_error = Signal(str)
    measurement_done = Signal()


class EnergyWorkerSignals(QObject):
    measurement_ready = Signal(dict)
    measurement_error = Signal(str)
    measurement_done = Signal()


class PqaLoggerWindow(QMainWindow):
    AVAILABLE_PARAMETERS = [
        "Urms1",
        "Urms2",
        "Urms3",
        "Urms4",
        "Irms1",
        "Irms2",
        "Irms3",
        "Irms4",
        "P1",
        "P2",
        "P3",
        "P4",
        "FREQ1",
        "FREQ2",
        "FREQ3",
        "FREQ4",
        "Q1",
        "Q2",
        "Q3",
        "Q4",
        "Idc1",
        "Idc2",
        "Idc3",
        "Idc4",
        "Udc1",
        "Udc2",
        "Udc3",
        "Udc4",
        "Ithd1",
        "Ithd2",
        "Ithd3",
        "Ithd4",
        "PF1",
        "PF2",
        "PF3",
        "PF4",
    ]

    PQA_INTEGRATION_MAP = {
        "P1": "WP1",
        "P2": "WP2",
        "P3": "WP3",
        "P4": "WP4",
    }

    def __init__(self) -> None:
        super().__init__()
        self.client = PqaTcpClient()
        self.signals = WorkerSignals()
        self.energy_signals = EnergyWorkerSignals()

        self.selected_parameters: List[str] = []
        self.active_parameters: List[str] = []
        self.data_log: List[List[float | str]] = []
        self.save_folder = ""
        self.measurement_in_progress = False
        self.energy_measurement_in_progress = False
        self._last_popup_time = 0.0
        self.connected_host = ""
        self.reconnect_attempt = 0
        self.reconnect_in_progress = False
        self.pending_resume_logging = False
        self.pending_resume_energy = False
        self.energy_disconnect_started_at = 0.0
        self._last_clock_fallback_warning = 0.0
        self.use_pqa_integrator = True
        self.logging_state = "stopped"
        self.energy_state = "stopped"

        self.energy_slots: List[Dict[str, Any]] = [
            {
                "slot": f"Slot {idx + 1}",
                "parameter": "",
                "interval_s": 1.0,
                "energy_wh": 0.0,
                "next_due": 0.0,
                "last_power_w": float("nan"),
                "last_integrated_wh": float("nan"),
            }
            for idx in range(4)
        ]
        self.energy_sample_log: List[List[float | str]] = []

        self.logging_timer = QTimer(self)
        self.logging_timer.timeout.connect(self._schedule_measurement)
        self.energy_timer = QTimer(self)
        self.energy_timer.setInterval(200)
        self.energy_timer.timeout.connect(self._schedule_energy_measurement)
        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.setInterval(2000)
        self.reconnect_timer.timeout.connect(self._attempt_reconnect)

        self.signals.measurement_ready.connect(self._safe(self._on_measurement_ready))
        self.signals.measurement_error.connect(self._safe(self._on_measurement_error))
        self.signals.measurement_done.connect(self._safe(self._on_measurement_done))
        self.energy_signals.measurement_ready.connect(self._safe(self._on_energy_measurement_ready))
        self.energy_signals.measurement_error.connect(self._safe(self._on_energy_measurement_error))
        self.energy_signals.measurement_done.connect(self._safe(self._on_energy_measurement_done))

        self._build_ui()
        self._set_default_state()

    def _build_ui(self) -> None:
        self.setWindowTitle(APP_TITLE)
        self.resize(1120, 700)

        central = QWidget()
        self.setCentralWidget(central)

        outer_layout = QVBoxLayout(central)
        outer_layout.setContentsMargins(16, 16, 16, 16)
        outer_layout.setSpacing(12)

        hero = QFrame()
        hero.setObjectName("hero")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(20, 18, 20, 18)

        title = QLabel("PQA Data Logger")
        title.setFont(QFont("Segoe UI Semibold", 20))
        subtitle = QLabel("Reliable measurement logging with robust fault-tolerant behavior")
        subtitle.setObjectName("subtitle")
        hero_layout.addWidget(title)
        hero_layout.addWidget(subtitle)

        outer_layout.addWidget(hero)

        self.pages = QTabWidget()
        outer_layout.addWidget(self.pages)

        logger_page = QWidget()
        logger_layout = QHBoxLayout(logger_page)
        logger_layout.setSpacing(12)

        left_panel = QVBoxLayout()
        left_panel.setSpacing(12)
        logger_layout.addLayout(left_panel, 3)

        right_panel = QVBoxLayout()
        right_panel.setSpacing(12)
        logger_layout.addLayout(right_panel, 2)

        connection_box = QGroupBox("Connection")
        connection_layout = QGridLayout(connection_box)
        connection_layout.addWidget(QLabel("Instrument IP"), 0, 0)
        self.ip_input = QLineEdit("192.168.1.253")
        self.ip_input.setPlaceholderText("Example: 192.168.1.253")
        connection_layout.addWidget(self.ip_input, 0, 1)

        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self._safe(self._on_connect_clicked))
        connection_layout.addWidget(self.connect_button, 0, 2)

        left_panel.addWidget(connection_box)

        parameter_box = QGroupBox("Parameters")
        parameter_layout = QGridLayout(parameter_box)
        parameter_layout.addWidget(QLabel("Select parameter"), 0, 0)

        self.parameter_combo = QComboBox()
        self.parameter_combo.addItem("")
        self.parameter_combo.addItems(self.AVAILABLE_PARAMETERS)
        parameter_layout.addWidget(self.parameter_combo, 0, 1)

        self.add_parameter_button = QPushButton("Add")
        self.add_parameter_button.clicked.connect(self._safe(self._on_add_parameter_clicked))
        parameter_layout.addWidget(self.add_parameter_button, 0, 2)

        self.remove_parameter_button = QPushButton("Remove Selected")
        self.remove_parameter_button.clicked.connect(self._safe(self._on_remove_parameter_clicked))
        parameter_layout.addWidget(self.remove_parameter_button, 1, 2)

        parameter_layout.addWidget(QLabel("Selected parameters"), 1, 0)
        self.selected_list = QListWidget()
        parameter_layout.addWidget(self.selected_list, 1, 1)

        self.selected_display = QLineEdit()
        self.selected_display.setReadOnly(True)
        self.selected_display.setPlaceholderText("Selected command parameters will appear here")
        parameter_layout.addWidget(self.selected_display, 2, 0, 1, 3)

        self.clear_button = QPushButton("Clear Selections + Log")
        self.clear_button.clicked.connect(self._safe(self._on_clear_clicked))
        parameter_layout.addWidget(self.clear_button, 3, 2)

        left_panel.addWidget(parameter_box)

        logging_box = QGroupBox("Logging")
        logging_layout = QGridLayout(logging_box)

        logging_layout.addWidget(QLabel("Logging interval (s)"), 0, 0)
        self.interval_input = QDoubleSpinBox()
        self.interval_input.setDecimals(3)
        self.interval_input.setRange(0.05, 3600.0)
        self.interval_input.setSingleStep(0.05)
        self.interval_input.setValue(0.05)
        self.interval_input.valueChanged.connect(self._safe(self._on_interval_changed))
        logging_layout.addWidget(self.interval_input, 0, 1)

        logging_layout.addWidget(QLabel("Save logs to"), 1, 0)
        self.save_folder_input = QLineEdit()
        self.save_folder_input.setPlaceholderText("Select an output folder")
        logging_layout.addWidget(self.save_folder_input, 1, 1)

        self.browse_button = QPushButton("Browse")
        self.browse_button.clicked.connect(self._safe(self._on_browse_clicked))
        logging_layout.addWidget(self.browse_button, 1, 2)

        self.start_logging_button = QPushButton("Start")
        self.start_logging_button.clicked.connect(self._safe(self._on_start_logging_clicked))
        logging_layout.addWidget(self.start_logging_button, 2, 0)

        self.pause_logging_button = QPushButton("Pause")
        self.pause_logging_button.clicked.connect(self._safe(self._on_pause_logging_clicked))
        logging_layout.addWidget(self.pause_logging_button, 2, 1)

        self.resume_logging_button = QPushButton("Resume")
        self.resume_logging_button.clicked.connect(self._safe(self._on_resume_logging_clicked))
        logging_layout.addWidget(self.resume_logging_button, 2, 2)

        self.stop_logging_button = QPushButton("Stop")
        self.stop_logging_button.clicked.connect(self._safe(self._on_stop_logging_clicked))
        logging_layout.addWidget(self.stop_logging_button, 3, 0)

        self.reset_log_button = QPushButton("Reset Logs")
        self.reset_log_button.clicked.connect(self._safe(self._on_reset_logs_clicked))
        logging_layout.addWidget(self.reset_log_button, 3, 1)

        self.save_csv_button = QPushButton("Save Data to CSV")
        self.save_csv_button.clicked.connect(self._safe(self._on_save_csv_clicked))
        logging_layout.addWidget(self.save_csv_button, 3, 2)

        left_panel.addWidget(logging_box)

        live_box = QGroupBox("Live Readings")
        live_layout = QVBoxLayout(live_box)
        self.current_reading = QTextEdit()
        self.current_reading.setReadOnly(True)
        self.current_reading.setPlaceholderText("Incoming measurements will appear here")
        live_layout.addWidget(self.current_reading)
        right_panel.addWidget(live_box)

        stats_box = QGroupBox("Session")
        stats_layout = QVBoxLayout(stats_box)
        self.log_count_label = QLabel("Logged rows: 0")
        stats_layout.addWidget(self.log_count_label)
        right_panel.addWidget(stats_box)

        energy_page = QWidget()
        energy_layout = QHBoxLayout(energy_page)
        energy_layout.setSpacing(12)

        energy_left = QVBoxLayout()
        energy_left.setSpacing(12)
        energy_layout.addLayout(energy_left, 3)

        energy_right = QVBoxLayout()
        energy_right.setSpacing(12)
        energy_layout.addLayout(energy_right, 2)

        energy_setup_box = QGroupBox("Energy Accumulation Setup")
        energy_setup_layout = QGridLayout(energy_setup_box)
        energy_setup_layout.addWidget(QLabel("Channel"), 0, 0)
        energy_setup_layout.addWidget(QLabel("Power Parameter"), 0, 1)
        energy_setup_layout.addWidget(QLabel("Interval (s)"), 0, 2)
        energy_setup_layout.addWidget(QLabel("Current Power"), 0, 3)
        energy_setup_layout.addWidget(QLabel("Accumulated Energy"), 0, 4)

        self.energy_param_combos: List[QComboBox] = []
        self.energy_interval_spins: List[QDoubleSpinBox] = []
        self.energy_power_labels: List[QLabel] = []
        self.energy_value_labels: List[QLabel] = []

        for idx in range(4):
            row = idx + 1
            energy_setup_layout.addWidget(QLabel(f"{idx + 1}"), row, 0)

            combo = QComboBox()
            combo.addItem("")
            combo.addItems(["P1", "P2", "P3", "P4"])
            combo.currentTextChanged.connect(self._safe(self._on_energy_config_changed))
            self.energy_param_combos.append(combo)
            energy_setup_layout.addWidget(combo, row, 1)

            spin = QDoubleSpinBox()
            spin.setDecimals(3)
            spin.setRange(0.05, 3600.0)
            spin.setSingleStep(0.1)
            spin.setValue(1.0)
            spin.valueChanged.connect(self._safe(self._on_energy_config_changed))
            self.energy_interval_spins.append(spin)
            energy_setup_layout.addWidget(spin, row, 2)

            power_label = QLabel("--")
            self.energy_power_labels.append(power_label)
            energy_setup_layout.addWidget(power_label, row, 3)

            energy_label = QLabel("0.0000 Wh")
            self.energy_value_labels.append(energy_label)
            energy_setup_layout.addWidget(energy_label, row, 4)

        energy_left.addWidget(energy_setup_box)

        energy_control_box = QGroupBox("Energy Logging")
        energy_control_layout = QGridLayout(energy_control_box)
        energy_control_layout.addWidget(QLabel("Energy source"), 0, 0)

        self.energy_source_combo = QComboBox()
        self.energy_source_combo.addItems(
            [
                "PQA Internal Integrator (recommended)",
                "App Software Integrator",
            ]
        )
        self.energy_source_combo.currentTextChanged.connect(self._safe(self._on_energy_source_changed))
        energy_control_layout.addWidget(self.energy_source_combo, 0, 1, 1, 2)

        energy_control_layout.addWidget(QLabel("Save logs to"), 1, 0)
        self.energy_save_folder_input = QLineEdit()
        self.energy_save_folder_input.setPlaceholderText("Select an output folder")
        energy_control_layout.addWidget(self.energy_save_folder_input, 1, 1)

        self.energy_browse_button = QPushButton("Browse")
        self.energy_browse_button.clicked.connect(self._safe(self._on_energy_browse_clicked))
        energy_control_layout.addWidget(self.energy_browse_button, 1, 2)

        self.start_energy_button = QPushButton("Start")
        self.start_energy_button.clicked.connect(self._safe(self._on_start_energy_clicked))
        energy_control_layout.addWidget(self.start_energy_button, 2, 0)

        self.pause_energy_button = QPushButton("Pause")
        self.pause_energy_button.clicked.connect(self._safe(self._on_pause_energy_clicked))
        energy_control_layout.addWidget(self.pause_energy_button, 2, 1)

        self.resume_energy_button = QPushButton("Resume")
        self.resume_energy_button.clicked.connect(self._safe(self._on_resume_energy_clicked))
        energy_control_layout.addWidget(self.resume_energy_button, 2, 2)

        self.stop_energy_button = QPushButton("Stop")
        self.stop_energy_button.clicked.connect(self._safe(self._on_stop_energy_clicked))
        energy_control_layout.addWidget(self.stop_energy_button, 3, 0)

        self.clear_energy_button = QPushButton("Reset Energy Logs")
        self.clear_energy_button.clicked.connect(self._safe(self._on_clear_energy_clicked))
        energy_control_layout.addWidget(self.clear_energy_button, 3, 1)

        self.export_energy_csv_button = QPushButton("Export Energy CSV")
        self.export_energy_csv_button.clicked.connect(self._safe(self._on_save_energy_csv_clicked))
        energy_control_layout.addWidget(self.export_energy_csv_button, 3, 2)
        energy_left.addWidget(energy_control_box)

        energy_live_box = QGroupBox("Energy Live Updates")
        energy_live_layout = QVBoxLayout(energy_live_box)
        self.energy_live_reading = QTextEdit()
        self.energy_live_reading.setReadOnly(True)
        self.energy_live_reading.setPlaceholderText("Accumulated energy updates will appear here")
        energy_live_layout.addWidget(self.energy_live_reading)
        energy_right.addWidget(energy_live_box)

        energy_stats_box = QGroupBox("Energy Session")
        energy_stats_layout = QVBoxLayout(energy_stats_box)
        self.energy_log_count_label = QLabel("Logged energy samples: 0")
        energy_stats_layout.addWidget(self.energy_log_count_label)
        energy_right.addWidget(energy_stats_box)

        self.pages.addTab(logger_page, "Parameter Logger")
        self.pages.addTab(energy_page, "Energy Accumulation")

        self.status = QStatusBar()
        self.setStatusBar(self.status)

        self.setStyleSheet(
            """
            QMainWindow {
                background: #f4f7fb;
            }
            QFrame#hero {
                border-radius: 14px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #0b3b5a, stop:1 #1e7f70);
                color: #f7fdff;
            }
            QLabel#subtitle {
                color: #d4edf2;
                font-size: 13px;
            }
            QGroupBox {
                font-weight: 600;
                border: 1px solid #d5dfeb;
                border-radius: 10px;
                margin-top: 12px;
                background: #ffffff;
                padding-top: 10px;
            }
            QGroupBox::title {
                left: 10px;
                padding: 0 4px;
                color: #24435e;
            }
            QTabWidget::pane {
                border: 1px solid #d5dfeb;
                border-radius: 10px;
                background: #ffffff;
            }
            QTabBar::tab {
                background: #dfe8f3;
                border: 1px solid #c6d1de;
                border-bottom: 0;
                border-top-left-radius: 8px;
                border-top-right-radius: 8px;
                min-width: 140px;
                padding: 8px 12px;
                margin-right: 4px;
                color: #1d3e59;
            }
            QTabBar::tab:selected {
                background: #ffffff;
                font-weight: 600;
            }
            QLineEdit, QTextEdit, QComboBox, QListWidget, QDoubleSpinBox {
                border: 1px solid #c6d1de;
                border-radius: 8px;
                padding: 6px;
                background: #fcfeff;
            }
            QPushButton {
                border: 0;
                border-radius: 8px;
                padding: 8px 12px;
                color: #ffffff;
                background: #20608f;
            }
            QPushButton:hover {
                background: #174c73;
            }
            QPushButton:pressed {
                background: #0f3550;
            }
            QStatusBar {
                color: #1d3e59;
                background: #eaf1f8;
            }
            """
        )

    def _set_default_state(self) -> None:
        self._refresh_energy_status_labels()
        self._set_logging_state("stopped")
        self._set_energy_state("stopped")
        self.status.showMessage("Ready")

    def _set_logging_state(self, state: str) -> None:
        self.logging_state = state
        self._set_parameter_controls_enabled(state == "stopped")
        self.start_logging_button.setEnabled(state == "stopped")
        self.pause_logging_button.setEnabled(state == "running")
        self.resume_logging_button.setEnabled(state == "paused" and self.client.is_connected)
        self.stop_logging_button.setEnabled(state in {"running", "paused", "reconnecting"})
        self.reset_log_button.setEnabled(state in {"stopped", "paused"})

    def _set_energy_state(self, state: str) -> None:
        self.energy_state = state
        self._set_energy_controls_enabled(state == "stopped")
        self.start_energy_button.setEnabled(state == "stopped")
        self.pause_energy_button.setEnabled(state == "running")
        self.resume_energy_button.setEnabled(state == "paused" and self.client.is_connected)
        self.stop_energy_button.setEnabled(state in {"running", "paused", "reconnecting"})
        self.clear_energy_button.setEnabled(state in {"stopped", "paused"})

    def _safe(self, callback):
        def wrapped(*args, **kwargs):
            try:
                callback(*args, **kwargs)
            except Exception as exc:  # pylint: disable=broad-except
                self._report_error("Unexpected error", str(exc), show_popup=True)
                logging.exception("Unhandled callback exception")

        return wrapped

    def _report_error(self, title: str, detail: str, show_popup: bool = False) -> None:
        self.status.showMessage(f"{title}: {detail}", 6000)
        logging.error("%s: %s", title, detail)

        now = time.time()
        if show_popup and (now - self._last_popup_time > 2.0):
            self._last_popup_time = now
            QMessageBox.warning(self, title, detail)

    def _show_info(self, message: str) -> None:
        self.status.showMessage(message, 4000)
        logging.info(message)

    def _is_reconnectable_error(self, detail: str) -> bool:
        text = detail.lower()
        markers = [
            "timed out",
            "timeout",
            "connection closed",
            "forcibly closed",
            "connection aborted",
            "actively refused",
            "no active connection",
            "network is unreachable",
        ]
        return any(marker in text for marker in markers)

    def _pause_logging_for_reconnect(self) -> None:
        if self.logging_timer.isActive():
            self.logging_timer.stop()
        self._set_logging_state("reconnecting")

    def _pause_energy_for_reconnect(self) -> None:
        if self.energy_timer.isActive():
            self.energy_timer.stop()
        self._set_energy_state("reconnecting")

    def _begin_reconnect_flow(self, reason: str, for_logging: bool, for_energy: bool) -> bool:
        if not self.connected_host:
            return False

        if for_logging and self.logging_state == "running":
            self.pending_resume_logging = True
            self._pause_logging_for_reconnect()

        if for_energy and self.energy_state == "running":
            self.pending_resume_energy = True
            if self.energy_disconnect_started_at == 0.0:
                self.energy_disconnect_started_at = time.monotonic()
            self._pause_energy_for_reconnect()

        if not self.reconnect_timer.isActive():
            self.reconnect_attempt = 0
            self.reconnect_timer.start()

        self.status.showMessage(f"{reason} Retrying connection to {self.connected_host}...", 5000)
        logging.warning("%s Retrying connection to %s", reason, self.connected_host)
        return True

    def _attempt_reconnect(self) -> None:
        if self.reconnect_in_progress:
            return

        if self.client.is_connected:
            self._on_reconnect_success()
            return

        if not self.connected_host:
            self.reconnect_timer.stop()
            return

        self.reconnect_in_progress = True
        self.reconnect_attempt += 1
        try:
            self.client.connect(self.connected_host)
        except Exception as exc:  # pylint: disable=broad-except
            self.status.showMessage(
                f"Reconnect attempt {self.reconnect_attempt} failed: {exc}",
                2000,
            )
            logging.warning("Reconnect attempt %s failed: %s", self.reconnect_attempt, exc)
        else:
            self._on_reconnect_success()
        finally:
            self.reconnect_in_progress = False

    def _apply_energy_gap_after_reconnect(self) -> None:
        if self.use_pqa_integrator:
            return

        if self.energy_disconnect_started_at <= 0.0:
            return

        reconnect_monotonic = time.monotonic()
        gap_s = max(0.0, reconnect_monotonic - self.energy_disconnect_started_at)
        self.energy_disconnect_started_at = 0.0
        if gap_s <= 0.0:
            return

        sample_time = datetime.now().isoformat(timespec="seconds")
        for idx, slot in enumerate(self.energy_slots):
            parameter = str(slot["parameter"])
            if not parameter:
                continue

            last_power = float(slot.get("last_power_w", float("nan")))
            if last_power != last_power:
                continue

            delta_wh = last_power * (gap_s / 3600.0)
            slot["energy_wh"] = float(slot["energy_wh"]) + delta_wh
            self.energy_sample_log.append(
                [
                    sample_time,
                    slot["slot"],
                    parameter,
                    f"{gap_s:.3f}",
                    last_power,
                    delta_wh,
                    float(slot["energy_wh"]),
                ]
            )
            self.energy_power_labels[idx].setText(f"{last_power:.5g} W")
            slot["next_due"] = reconnect_monotonic

        self._refresh_energy_status_labels()

    def _on_reconnect_success(self) -> None:
        self.reconnect_timer.stop()
        self.reconnect_attempt = 0
        self.connect_button.setText("Disconnect")

        if self.pending_resume_energy and self.energy_state == "reconnecting":
            if self.use_pqa_integrator:
                self._ensure_pqa_integrator_running()
            else:
                self._apply_energy_gap_after_reconnect()
            self.energy_timer.start()
            self._set_energy_state("running")
        elif self.energy_state == "reconnecting":
            self._set_energy_state("paused")

        if self.pending_resume_logging and self.logging_state == "reconnecting":
            self.logging_timer.start()
            self._set_logging_state("running")
        elif self.logging_state == "reconnecting":
            self._set_logging_state("paused")

        self.pending_resume_logging = False
        self.pending_resume_energy = False
        self._show_info(f"Reconnected to {self.connected_host}. Logging resumed.")

    def _cancel_reconnect_flow(self) -> None:
        if self.reconnect_timer.isActive():
            self.reconnect_timer.stop()
        self.reconnect_attempt = 0
        self.pending_resume_logging = False
        self.pending_resume_energy = False
        self.energy_disconnect_started_at = 0.0

    def _build_command(self) -> str:
        parameters = self.active_parameters if self.logging_timer.isActive() else self.selected_parameters
        if not parameters:
            return ":MEAS? "
        return ":MEAS? " + ",".join(parameters)

    def _update_selected_display(self) -> None:
        self.selected_display.setText(",".join(self.selected_parameters))

    def _on_connect_clicked(self) -> None:
        if self.reconnect_timer.isActive() and not self.client.is_connected:
            was_pending_logging = self.pending_resume_logging
            was_pending_energy = self.pending_resume_energy
            self._cancel_reconnect_flow()
            if was_pending_logging and self.logging_state == "reconnecting":
                self._set_logging_state("paused")
            if was_pending_energy and self.energy_state == "reconnecting":
                self._set_energy_state("paused")
            self.connect_button.setText("Connect")
            self._show_info("Reconnect cancelled. Session remains paused.")
            return

        if self.client.is_connected:
            self._cancel_reconnect_flow()
            if self.logging_state == "running":
                self.logging_timer.stop()
                self._set_logging_state("paused")

            if self.energy_state == "running":
                self.energy_timer.stop()
                try:
                    if self.use_pqa_integrator:
                        self._stop_pqa_integrator_if_running()
                except Exception as exc:  # pylint: disable=broad-except
                    logging.warning("Failed to pause PQA integrator on manual disconnect: %s", exc)
                self._set_energy_state("paused")

            self.client.disconnect()
            self.connect_button.setText("Connect")
            self._set_logging_state(self.logging_state)
            self._set_energy_state(self.energy_state)
            self._show_info("Disconnected from instrument. Use Connect then Resume to continue logging.")
            return

        host = self.ip_input.text().strip()
        if not host:
            self._report_error("Validation", "Please enter an instrument IP address.", show_popup=True)
            return

        try:
            self.client.connect(host)
        except Exception as exc:  # pylint: disable=broad-except
            self.client.disconnect()
            self._report_error("Connection Failed", str(exc), show_popup=True)
            return

        self.connected_host = host
        self._cancel_reconnect_flow()
        self.connect_button.setText("Disconnect")
        self._set_logging_state(self.logging_state)
        self._set_energy_state(self.energy_state)
        self._show_info(f"Connected to {host}:{TCP_PORT}")

    def _on_add_parameter_clicked(self) -> None:
        parameter = self.parameter_combo.currentText().strip()
        if not parameter:
            return
        if parameter in self.selected_parameters:
            self._show_info(f"{parameter} is already selected")
            return

        self.selected_parameters.append(parameter)
        self.selected_list.addItem(parameter)
        self._update_selected_display()

    def _on_remove_parameter_clicked(self) -> None:
        selected_items = self.selected_list.selectedItems()
        if not selected_items:
            return

        for item in selected_items:
            value = item.text()
            if value in self.selected_parameters:
                self.selected_parameters.remove(value)
            self.selected_list.takeItem(self.selected_list.row(item))
        self._update_selected_display()

    def _on_clear_clicked(self) -> None:
        self._stop_logging_if_running()
        self.selected_parameters.clear()
        self.active_parameters.clear()
        self.selected_list.clear()
        self._update_selected_display()
        self.data_log.clear()
        self.current_reading.clear()
        self._update_log_count()
        self._show_info("Selections and in-memory logs cleared")

    def _on_interval_changed(self, *_) -> None:
        if self.logging_timer.isActive():
            self.logging_timer.setInterval(int(self.interval_input.value() * 1000))
            self._show_info(f"Logging interval updated to {self.interval_input.value():.3f}s")

    def _on_browse_clicked(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "Select Save Folder", self.save_folder or str(Path.cwd()))
        if not selected:
            return
        self.save_folder = selected
        self.save_folder_input.setText(selected)

    def _on_start_logging_clicked(self) -> None:
        if not self.client.is_connected:
            self._report_error("Cannot Start Logging", "Connect to the instrument first.", show_popup=True)
            return

        if not self.selected_parameters:
            self._report_error("Cannot Start Logging", "Select at least one parameter.", show_popup=True)
            return

        if self.logging_state != "stopped":
            return

        self.active_parameters = list(self.selected_parameters)

        interval_ms = int(self.interval_input.value() * 1000)
        self.logging_timer.setInterval(interval_ms)
        self.logging_timer.start()
        self.pending_resume_logging = False
        self._set_logging_state("running")
        self._show_info(f"Logging started at {self.interval_input.value():.3f}s intervals. Existing logs are preserved.")

    def _on_pause_logging_clicked(self) -> None:
        if self.logging_state != "running":
            return
        self.logging_timer.stop()
        self.pending_resume_logging = False
        self._set_logging_state("paused")
        self._show_info("Logging paused")

    def _on_resume_logging_clicked(self) -> None:
        if self.logging_state != "paused":
            return
        if not self.client.is_connected:
            self._report_error("Cannot Resume Logging", "Connect to the instrument first.", show_popup=True)
            return
        if not self.active_parameters:
            if not self.selected_parameters:
                self._report_error("Cannot Resume Logging", "Select at least one parameter.", show_popup=True)
                return
            self.active_parameters = list(self.selected_parameters)

        interval_ms = int(self.interval_input.value() * 1000)
        self.logging_timer.setInterval(interval_ms)
        self.logging_timer.start()
        self.pending_resume_logging = False
        self._set_logging_state("running")
        self._show_info("Logging resumed")

    def _on_stop_logging_clicked(self) -> None:
        if self.logging_state not in {"running", "paused", "reconnecting"}:
            return
        self._stop_logging_if_running()
        self._show_info("Logging stopped")

    def _on_reset_logs_clicked(self) -> None:
        if self.logging_state in {"running", "reconnecting"}:
            self._stop_logging_if_running()
        self.data_log.clear()
        self.current_reading.clear()
        self._update_log_count()
        self._show_info("Parameter logger data reset. Ready for a fresh start.")

    def _stop_logging_if_running(self) -> None:
        if self.logging_timer.isActive():
            self.logging_timer.stop()
        self.pending_resume_logging = False
        self._set_logging_state("stopped")

    def _set_parameter_controls_enabled(self, enabled: bool) -> None:
        self.parameter_combo.setEnabled(enabled)
        self.add_parameter_button.setEnabled(enabled)
        self.remove_parameter_button.setEnabled(enabled)
        self.clear_button.setEnabled(enabled)
        self.selected_list.setEnabled(enabled)

    def _sync_energy_slots_from_controls(self) -> None:
        for idx, slot in enumerate(self.energy_slots):
            slot["parameter"] = self.energy_param_combos[idx].currentText().strip()
            slot["interval_s"] = float(self.energy_interval_spins[idx].value())

    def _refresh_energy_status_labels(self) -> None:
        for idx, slot in enumerate(self.energy_slots):
            self.energy_value_labels[idx].setText(f"{slot['energy_wh']:.4f} Wh")

        self.energy_log_count_label.setText(f"Logged energy samples: {len(self.energy_sample_log)}")

    def _set_energy_controls_enabled(self, enabled: bool) -> None:
        for combo in self.energy_param_combos:
            combo.setEnabled(enabled)
        for spin in self.energy_interval_spins:
            spin.setEnabled(enabled)
        self.energy_source_combo.setEnabled(enabled)

    def _on_energy_source_changed(self, *_) -> None:
        if self.energy_timer.isActive():
            return
        text = self.energy_source_combo.currentText().strip().lower()
        self.use_pqa_integrator = text.startswith("pqa")

    def _parse_integrator_state(self, response: str) -> str:
        if not response:
            return ""
        text = response.strip()
        if " " in text:
            parts = text.split()
            last = parts[-1].upper()
            if last in {"RESET", "STOP", "WAIT", "RUN"}:
                return last
        text = text.upper()
        for token in ("RESET", "STOP", "WAIT", "RUN"):
            if token in text:
                return token
        return ""

    def _get_pqa_integrator_state(self) -> str:
        response = self.client.query_text(":INTEG:STAT?")
        return self._parse_integrator_state(response)

    def _ensure_pqa_integrator_running(self) -> None:
        try:
            state = self._get_pqa_integrator_state()
            if state != "RUN":
                self.client.send_command(":INTEG:STAR")
        except Exception as exc:  # pylint: disable=broad-except
            logging.warning("Could not ensure integrator RUN state: %s", exc)

    def _reset_pqa_integrator(self) -> None:
        state = self._get_pqa_integrator_state()
        if state in {"RUN", "WAIT"}:
            self.client.send_command(":INTEG:STOP")
            time.sleep(0.35)
        self.client.send_command(":INTEG:RES")

    def _stop_pqa_integrator_if_running(self) -> None:
        try:
            state = self._get_pqa_integrator_state()
        except Exception:  # pylint: disable=broad-except
            return
        if state in {"RUN", "WAIT"}:
            self.client.send_command(":INTEG:STOP")

    def _on_energy_config_changed(self, *_) -> None:
        if self.energy_timer.isActive():
            return
        self._sync_energy_slots_from_controls()

    def _on_energy_browse_clicked(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "Select Save Folder", self.save_folder or str(Path.cwd()))
        if not selected:
            return
        self.save_folder = selected
        self.energy_save_folder_input.setText(selected)

    def _on_start_energy_clicked(self) -> None:
        if not self.client.is_connected:
            self._report_error("Cannot Start Energy Accumulation", "Connect to the instrument first.", show_popup=True)
            return

        self._sync_energy_slots_from_controls()
        self._on_energy_source_changed()
        active_slots = [slot for slot in self.energy_slots if slot["parameter"]]
        if not active_slots:
            self._report_error("Cannot Start Energy Accumulation", "Select at least one power parameter (P1-P4).", show_popup=True)
            return

        if self.energy_state != "stopped":
            return

        if self.use_pqa_integrator:
            try:
                self._ensure_pqa_integrator_running()
            except Exception as exc:  # pylint: disable=broad-except
                self._report_error("Cannot Start Energy Accumulation", f"PQA integrator start failed: {exc}", show_popup=True)
                return

        now = time.monotonic()
        for idx, slot in enumerate(self.energy_slots):
            self.energy_power_labels[idx].setText("--")
            if slot["next_due"] <= 0.0:
                slot["next_due"] = now
            if slot["energy_wh"] != slot["energy_wh"]:
                slot["energy_wh"] = 0.0
            slot["next_due"] = now

        self._refresh_energy_status_labels()
        self.energy_timer.start()
        self.pending_resume_energy = False
        self._set_energy_state("running")
        source_label = "PQA integrator" if self.use_pqa_integrator else "software integrator"
        self._show_info(f"Energy accumulation started ({source_label}). Existing logs are preserved.")

    def _on_pause_energy_clicked(self) -> None:
        if self.energy_state != "running":
            return
        self.energy_timer.stop()
        self.pending_resume_energy = False
        if self.use_pqa_integrator and self.client.is_connected:
            try:
                self._stop_pqa_integrator_if_running()
            except Exception as exc:  # pylint: disable=broad-except
                logging.warning("Failed to pause PQA integrator: %s", exc)
        self._set_energy_state("paused")
        self._show_info("Energy accumulation paused")

    def _on_resume_energy_clicked(self) -> None:
        if self.energy_state != "paused":
            return
        if not self.client.is_connected:
            self._report_error("Cannot Resume Energy Accumulation", "Connect to the instrument first.", show_popup=True)
            return

        self._sync_energy_slots_from_controls()
        active_slots = [slot for slot in self.energy_slots if slot["parameter"]]
        if not active_slots:
            self._report_error("Cannot Resume Energy Accumulation", "Select at least one power parameter (P1-P4).", show_popup=True)
            return

        if self.use_pqa_integrator:
            try:
                self._ensure_pqa_integrator_running()
            except Exception as exc:  # pylint: disable=broad-except
                self._report_error("Cannot Resume Energy Accumulation", f"PQA integrator resume failed: {exc}", show_popup=True)
                return

        now = time.monotonic()
        for slot in self.energy_slots:
            if slot["parameter"]:
                slot["next_due"] = now

        self.energy_timer.start()
        self.pending_resume_energy = False
        self._set_energy_state("running")
        self._show_info("Energy accumulation resumed")

    def _on_stop_energy_clicked(self) -> None:
        if self.energy_state not in {"running", "paused", "reconnecting"}:
            return
        self._stop_energy_logging_if_running()
        self._show_info("Energy accumulation stopped")

    def _stop_energy_logging_if_running(self) -> None:
        if self.energy_timer.isActive():
            self.energy_timer.stop()
        if self.use_pqa_integrator and self.client.is_connected:
            try:
                self._stop_pqa_integrator_if_running()
            except Exception as exc:  # pylint: disable=broad-except
                logging.warning("Failed to stop PQA integrator cleanly: %s", exc)
        self.pending_resume_energy = False
        self._set_energy_state("stopped")

    def _on_clear_energy_clicked(self) -> None:
        if self.energy_state in {"running", "reconnecting"}:
            self._stop_energy_logging_if_running()

        if self.use_pqa_integrator and self.client.is_connected:
            try:
                self._reset_pqa_integrator()
            except Exception as exc:  # pylint: disable=broad-except
                self._report_error("Integrator Reset Warning", f"Could not reset PQA integrator: {exc}", show_popup=False)

        self.energy_sample_log.clear()
        self.energy_live_reading.clear()
        for idx, slot in enumerate(self.energy_slots):
            slot["energy_wh"] = 0.0
            slot["next_due"] = 0.0
            slot["last_integrated_wh"] = float("nan")
            self.energy_power_labels[idx].setText("--")
            self.energy_value_labels[idx].setText("0.0000 Wh")

        self._refresh_energy_status_labels()
        self._show_info("Energy accumulation logs reset. Ready for a fresh start.")

    def _schedule_energy_measurement(self) -> None:
        if self.energy_state != "running":
            return
        if self.energy_measurement_in_progress:
            return

        now = time.monotonic()
        due_indices: List[int] = []
        requested_params: List[str] = []

        for idx, slot in enumerate(self.energy_slots):
            parameter = str(slot["parameter"])
            if not parameter:
                continue
            if now < float(slot["next_due"]):
                continue

            due_indices.append(idx)
            if parameter not in requested_params:
                requested_params.append(parameter)

        if not due_indices:
            return

        self.energy_measurement_in_progress = True
        worker = threading.Thread(
            target=self._energy_measurement_job,
            args=(requested_params, due_indices, self.use_pqa_integrator),
            daemon=True,
        )
        worker.start()

    def _energy_measurement_job(self, requested_params: List[str], due_indices: List[int], use_pqa_integrator: bool) -> None:
        try:
            query_items: List[str] = []
            for parameter in requested_params:
                query_items.append(parameter)
                if use_pqa_integrator:
                    wp_param = self.PQA_INTEGRATION_MAP.get(parameter)
                    if wp_param:
                        query_items.append(wp_param)

            command = ":MEAS? " + ",".join(query_items)
            values = self.client.query_measurements(command)

            value_map: Dict[str, float] = {}
            for idx, parameter in enumerate(query_items):
                if idx < len(values):
                    value_map[parameter] = values[idx]
                else:
                    value_map[parameter] = float("nan")

            self.energy_signals.measurement_ready.emit(
                {
                    "value_map": value_map,
                    "due_indices": due_indices,
                    "sample_time": datetime.now().isoformat(timespec="seconds"),
                    "monotonic_now": time.monotonic(),
                    "use_pqa_integrator": use_pqa_integrator,
                }
            )
        except Exception as exc:  # pylint: disable=broad-except
            self.energy_signals.measurement_error.emit(str(exc))
        finally:
            self.energy_signals.measurement_done.emit()

    def _on_energy_measurement_ready(self, payload: dict) -> None:
        value_map = payload.get("value_map", {})
        due_indices = payload.get("due_indices", [])
        sample_time = payload.get("sample_time", datetime.now().isoformat(timespec="seconds"))
        monotonic_now = float(payload.get("monotonic_now", time.monotonic()))
        use_pqa_integrator = bool(payload.get("use_pqa_integrator", False))

        decorated: List[str] = []

        for idx in due_indices:
            slot = self.energy_slots[idx]
            parameter = str(slot["parameter"])
            interval_s = float(slot["interval_s"])
            power_value = float(value_map.get(parameter, float("nan")))

            if power_value == power_value:
                slot["last_power_w"] = power_value
                self.energy_power_labels[idx].setText(f"{power_value:.5g} W")
            else:
                self.energy_power_labels[idx].setText("NaN")

            delta_wh = float("nan")
            if use_pqa_integrator:
                wp_param = self.PQA_INTEGRATION_MAP.get(parameter, "")
                cumulative_wh = float(value_map.get(wp_param, float("nan")))
                if cumulative_wh == cumulative_wh:
                    last_integrated_wh = float(slot.get("last_integrated_wh", float("nan")))
                    if last_integrated_wh == last_integrated_wh:
                        delta_wh = cumulative_wh - last_integrated_wh
                    slot["last_integrated_wh"] = cumulative_wh
                    slot["energy_wh"] = cumulative_wh
                else:
                    cumulative_wh = float(slot["energy_wh"])
            else:
                if power_value == power_value:
                    delta_wh = power_value * (interval_s / 3600.0)
                    slot["energy_wh"] = float(slot["energy_wh"]) + delta_wh
                cumulative_wh = float(slot["energy_wh"])

            slot["next_due"] = monotonic_now + interval_s

            source = "PQA" if use_pqa_integrator else "APP"
            self.energy_sample_log.append(
                [
                    sample_time,
                    slot["slot"],
                    parameter,
                    f"{interval_s:.3f}",
                    source,
                    power_value,
                    delta_wh,
                    cumulative_wh,
                ]
            )

            if power_value == power_value:
                decorated.append(f"{slot['slot']} {parameter}: {power_value:.5g} W | E={cumulative_wh:.4f} Wh")
            else:
                decorated.append(f"{slot['slot']} {parameter}: NaN | E={cumulative_wh:.4f} Wh")

        self._refresh_energy_status_labels()
        if decorated:
            self.energy_live_reading.setText("\n".join(decorated))

    def _on_energy_measurement_error(self, detail: str) -> None:
        if self._is_reconnectable_error(detail):
            if self._begin_reconnect_flow(
                "Energy measurement link lost.",
                for_logging=self.logging_timer.isActive() or self.pending_resume_logging,
                for_energy=True,
            ):
                return

        self._stop_energy_logging_if_running()
        self._report_error("Energy Measurement Error", detail, show_popup=True)

    def _on_energy_measurement_done(self) -> None:
        self.energy_measurement_in_progress = False

    def _on_save_energy_csv_clicked(self) -> None:
        if not self.energy_sample_log:
            self._report_error("Save Error", "No energy data available to save.", show_popup=True)
            return

        folder = self.energy_save_folder_input.text().strip() or self.save_folder
        if not folder:
            self._report_error("Save Error", "Choose a save folder first.", show_popup=True)
            return

        try:
            output_dir = Path(folder)
            output_dir.mkdir(parents=True, exist_ok=True)
            filename = f"PQA_Energy_HH_MM{datetime.now().strftime('%H%M')}.csv"
            csv_path = output_dir / filename

            headers = [
                "Timestamp",
                "Channel",
                "PowerParameter",
                "IntervalSeconds",
                "EnergySource",
                "PowerWatts",
                "DeltaEnergyWh",
                "CumulativeEnergyWh",
            ]

            with csv_path.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerows(self.energy_sample_log)

            self._show_info(f"Energy CSV saved to: {csv_path}")
        except Exception as exc:  # pylint: disable=broad-except
            self._report_error("Save Error", str(exc), show_popup=True)

    def _schedule_measurement(self) -> None:
        if self.logging_state != "running":
            return
        if self.measurement_in_progress:
            return

        command = self._build_command()
        expected = len(self.active_parameters)
        self.measurement_in_progress = True

        worker = threading.Thread(
            target=self._measurement_job,
            args=(command, expected),
            daemon=True,
        )
        worker.start()

    def _measurement_job(self, command: str, expected_count: int) -> None:
        try:
            values, device_timestamp = self.client.query_measurements_with_device_time(command)
            if len(values) < expected_count:
                values.extend([float("nan")] * (expected_count - len(values)))
            elif len(values) > expected_count:
                values = values[:expected_count]

            timestamp = device_timestamp if device_timestamp is not None else datetime.now()
            timestamp_source = "PQA" if device_timestamp is not None else "PC"
            self.signals.measurement_ready.emit(
                {
                    "values": values,
                    "timestamp": timestamp,
                    "timestamp_source": timestamp_source,
                }
            )
        except Exception as exc:  # pylint: disable=broad-except
            self.signals.measurement_error.emit(str(exc))
        finally:
            self.signals.measurement_done.emit()

    def _on_measurement_ready(self, payload: dict) -> None:
        values = payload.get("values", [])
        timestamp = payload.get("timestamp")
        if not isinstance(timestamp, datetime):
            timestamp = datetime.now()

        timestamp_source = str(payload.get("timestamp_source", "PC"))
        if timestamp_source != "PQA":
            now = time.monotonic()
            if now - self._last_clock_fallback_warning > 5.0:
                self._last_clock_fallback_warning = now
                logging.warning("Device clock unavailable; using PC fallback timestamp for this sample.")

        decorated = []
        names = self.active_parameters if self.active_parameters else self.selected_parameters
        for idx, value in enumerate(values):
            name = names[idx] if idx < len(names) else f"M{idx + 1}"
            if value == value:
                decorated.append(f"{name}={value:.5g}")
            else:
                decorated.append(f"{name}=NaN")

        source_tag = "[PQA]" if timestamp_source == "PQA" else "[PC]"
        self.current_reading.setText(f"{source_tag} " + " | ".join(decorated))

        row: List[float | str] = list(values)
        row.extend([timestamp.isoformat(timespec="seconds"), timestamp_source])
        self.data_log.append(row)
        self._update_log_count()

    def _on_measurement_error(self, detail: str) -> None:
        if self._is_reconnectable_error(detail):
            if self._begin_reconnect_flow(
                "Measurement link lost.",
                for_logging=True,
                for_energy=self.energy_timer.isActive() or self.pending_resume_energy,
            ):
                return

        self._stop_logging_if_running()
        self._report_error("Measurement Error", detail, show_popup=True)

    def _on_measurement_done(self) -> None:
        self.measurement_in_progress = False

    def _update_log_count(self) -> None:
        self.log_count_label.setText(f"Logged rows: {len(self.data_log)}")

    def _on_save_csv_clicked(self) -> None:
        if not self.data_log:
            self._report_error("Save Error", "No data available to save.", show_popup=True)
            return

        folder = self.save_folder_input.text().strip() or self.save_folder
        if not folder:
            self._report_error("Save Error", "Choose a save folder first.", show_popup=True)
            return

        try:
            output_dir = Path(folder)
            output_dir.mkdir(parents=True, exist_ok=True)
            filename = f"PQA_Logs_HH_MM{datetime.now().strftime('%H%M')}.csv"
            csv_path = output_dir / filename

            headers = list(self.active_parameters or self.selected_parameters) + [
                "Timestamp",
                "TimeSource",
            ]

            with csv_path.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerows(self.data_log)

            self._show_info(f"CSV saved to: {csv_path}")
        except Exception as exc:  # pylint: disable=broad-except
            self._report_error("Save Error", str(exc), show_popup=True)

    def closeEvent(self, event) -> None:  # noqa: N802
        try:
            self._cancel_reconnect_flow()
            self._stop_logging_if_running()
            self._stop_energy_logging_if_running()
            self.client.disconnect()
        except Exception:  # pylint: disable=broad-except
            logging.exception("Error while closing app")
        super().closeEvent(event)


def install_global_exception_hook() -> None:
    def _hook(exc_type, exc_value, exc_traceback):
        logging.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
        app_instance = QApplication.instance()
        if app_instance is not None:
            app_instance.beep()
            text = f"A critical error occurred:\n{exc_value}\n\nThe app captured the error and will remain responsive."
            QMessageBox.critical(None, "Critical Error", text)

    sys.excepthook = _hook


def main() -> int:
    configure_logging()
    install_global_exception_hook()

    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)

    window = PqaLoggerWindow()
    window.show()

    try:
        return app.exec()
    except Exception:  # pylint: disable=broad-except
        logging.exception("Fatal Qt execution error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
