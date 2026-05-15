import csv
import logging
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import List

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

    def query_measurements(self, command: str) -> List[float]:
        with self._lock:
            if not self._sock:
                raise ConnectionError("No active connection to the instrument.")

            payload = command.strip() + "\r\n"
            self._sock.sendall(payload.encode("utf-8"))
            response = self._recv_line_locked()

        values: List[float] = []
        raw_parts = [part.strip() for part in response.split(",")]
        for part in raw_parts:
            if part == "":
                continue
            try:
                values.append(float(part))
            except ValueError:
                values.append(float("nan"))
        if not values:
            raise ValueError("Instrument returned an empty measurement payload.")
        return values

    def _recv_line_locked(self) -> str:
        if not self._sock:
            raise ConnectionError("No active connection to the instrument.")

        buffer = bytearray()
        deadline = time.monotonic() + self.timeout_seconds

        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out while waiting for instrument response.")
            chunk = self._sock.recv(1024)
            if not chunk:
                raise ConnectionError("Connection closed by the instrument.")
            buffer.extend(chunk)
            if b"\n" in chunk:
                break

        line = buffer.split(b"\n", 1)[0].rstrip(b"\r")
        return line.decode("utf-8", errors="replace")


class WorkerSignals(QObject):
    measurement_ready = Signal(list)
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

    def __init__(self) -> None:
        super().__init__()
        self.client = PqaTcpClient()
        self.signals = WorkerSignals()

        self.selected_parameters: List[str] = []
        self.active_parameters: List[str] = []
        self.data_log: List[List[float | int]] = []
        self.save_folder = ""
        self.measurement_in_progress = False
        self._last_popup_time = 0.0

        self.logging_timer = QTimer(self)
        self.logging_timer.timeout.connect(self._schedule_measurement)

        self.signals.measurement_ready.connect(self._on_measurement_ready)
        self.signals.measurement_error.connect(self._on_measurement_error)
        self.signals.measurement_done.connect(self._on_measurement_done)

        self._build_ui()
        self._set_default_state()

    def _build_ui(self) -> None:
        self.setWindowTitle(APP_TITLE)
        self.resize(980, 650)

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

        content_layout = QHBoxLayout()
        content_layout.setSpacing(12)
        outer_layout.addLayout(content_layout)

        left_panel = QVBoxLayout()
        left_panel.setSpacing(12)
        content_layout.addLayout(left_panel, 3)

        right_panel = QVBoxLayout()
        right_panel.setSpacing(12)
        content_layout.addLayout(right_panel, 2)

        connection_box = QGroupBox("Connection")
        connection_layout = QGridLayout(connection_box)
        connection_layout.addWidget(QLabel("Instrument IP"), 0, 0)
        self.ip_input = QLineEdit("192.168.18.253")
        self.ip_input.setPlaceholderText("Example: 192.168.18.253")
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

        self.start_logging_button = QPushButton("Start Logging")
        self.start_logging_button.clicked.connect(self._safe(self._on_start_stop_logging_clicked))
        logging_layout.addWidget(self.start_logging_button, 2, 1)

        self.save_csv_button = QPushButton("Save Data to CSV")
        self.save_csv_button.clicked.connect(self._safe(self._on_save_csv_clicked))
        logging_layout.addWidget(self.save_csv_button, 2, 2)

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
        self.status.showMessage("Ready")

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

    def _build_command(self) -> str:
        parameters = self.active_parameters if self.logging_timer.isActive() else self.selected_parameters
        if not parameters:
            return ":MEAS? "
        return ":MEAS? " + ",".join(parameters)

    def _update_selected_display(self) -> None:
        self.selected_display.setText(",".join(self.selected_parameters))

    def _on_connect_clicked(self) -> None:
        if self.client.is_connected:
            self._stop_logging_if_running()
            self.client.disconnect()
            self.connect_button.setText("Connect")
            self._show_info("Disconnected from instrument")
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

        self.connect_button.setText("Disconnect")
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

    def _on_interval_changed(self) -> None:
        if self.logging_timer.isActive():
            self.logging_timer.setInterval(int(self.interval_input.value() * 1000))
            self._show_info(f"Logging interval updated to {self.interval_input.value():.3f}s")

    def _on_browse_clicked(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "Select Save Folder", self.save_folder or str(Path.cwd()))
        if not selected:
            return
        self.save_folder = selected
        self.save_folder_input.setText(selected)

    def _on_start_stop_logging_clicked(self) -> None:
        if self.logging_timer.isActive():
            self._stop_logging_if_running()
            self._show_info("Logging stopped")
            return

        if not self.client.is_connected:
            self._report_error("Cannot Start Logging", "Connect to the instrument first.", show_popup=True)
            return

        if not self.selected_parameters:
            self._report_error("Cannot Start Logging", "Select at least one parameter.", show_popup=True)
            return

        self.active_parameters = list(self.selected_parameters)
        self.data_log.clear()
        self._update_log_count()

        interval_ms = int(self.interval_input.value() * 1000)
        self.logging_timer.setInterval(interval_ms)
        self.logging_timer.start()
        self.start_logging_button.setText("Stop Logging")
        self._set_parameter_controls_enabled(False)
        self._show_info(f"Logging started at {self.interval_input.value():.3f}s intervals")

    def _stop_logging_if_running(self) -> None:
        if self.logging_timer.isActive():
            self.logging_timer.stop()
        self.start_logging_button.setText("Start Logging")
        self._set_parameter_controls_enabled(True)

    def _set_parameter_controls_enabled(self, enabled: bool) -> None:
        self.parameter_combo.setEnabled(enabled)
        self.add_parameter_button.setEnabled(enabled)
        self.remove_parameter_button.setEnabled(enabled)
        self.clear_button.setEnabled(enabled)
        self.selected_list.setEnabled(enabled)

    def _schedule_measurement(self) -> None:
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
            values = self.client.query_measurements(command)
            if len(values) < expected_count:
                values.extend([float("nan")] * (expected_count - len(values)))
            elif len(values) > expected_count:
                values = values[:expected_count]
            self.signals.measurement_ready.emit(values)
        except Exception as exc:  # pylint: disable=broad-except
            self.signals.measurement_error.emit(str(exc))
        finally:
            self.signals.measurement_done.emit()

    def _on_measurement_ready(self, values: list) -> None:
        timestamp = datetime.now()
        decorated = []
        names = self.active_parameters if self.active_parameters else self.selected_parameters
        for idx, value in enumerate(values):
            name = names[idx] if idx < len(names) else f"M{idx + 1}"
            if value == value:
                decorated.append(f"{name}={value:.5g}")
            else:
                decorated.append(f"{name}=NaN")

        self.current_reading.setText(" | ".join(decorated))

        row: List[float | int] = list(values)
        row.extend([timestamp.year, timestamp.month, timestamp.day, timestamp.hour, timestamp.minute, timestamp.second])
        self.data_log.append(row)
        self._update_log_count()

    def _on_measurement_error(self, detail: str) -> None:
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
                "Year",
                "Month",
                "Day",
                "Hour",
                "Minute",
                "Second",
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
            self._stop_logging_if_running()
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
