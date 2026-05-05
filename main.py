import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QThread, Signal, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QColor, QDragEnterEvent, QDropEvent, QIcon, QPainter, QPen, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QSizePolicy,
    QSlider,
    QStackedLayout,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from version import APP_VERSION


VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mxf",
    ".mkv",
    ".avi",
    ".mpg",
    ".mpeg",
    ".mts",
    ".m2ts",
    ".wmv",
    ".webm",
}


def subprocess_hidden_kwargs() -> dict:
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _runtime_dirs() -> list[Path]:
    dirs: list[Path] = []

    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass).resolve())

    dirs.append(Path(__file__).resolve().parent)
    return dirs


def find_tool_binary(tool_name: str) -> str:
    exe_name = f"{tool_name}.exe"
    candidates: list[Path] = []

    for base in _runtime_dirs():
        candidates.extend(
            [
                base / "ffmpeg" / exe_name,
                base / exe_name,
                base / "bin" / exe_name,
            ]
        )

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return str(candidate)

    return tool_name


def find_runtime_file(relative_path: str | Path) -> str:
    relative = Path(relative_path)
    for base in _runtime_dirs():
        candidate = base / relative
        if candidate.exists():
            return str(candidate)
    return str(Path(__file__).resolve().parent / relative)


@dataclass
class Timecode:
    hours: int
    minutes: int
    seconds: int
    frames: int


def parse_timecode_text(value: str) -> Timecode:
    parts = value.strip().split(":")
    if len(parts) != 4:
        raise ValueError("Timecode must be HH:MM:SS:FF.")

    try:
        hh, mm, ss, ff = (int(part) for part in parts)
    except ValueError as exc:
        raise ValueError("Timecode must contain only numbers (HH:MM:SS:FF).") from exc

    if hh < 0 or hh > 99:
        raise ValueError("Hours must be between 00 and 99.")
    if mm < 0 or mm > 59:
        raise ValueError("Minutes must be between 00 and 59.")
    if ss < 0 or ss > 59:
        raise ValueError("Seconds must be between 00 and 59.")
    if ff < 0:
        raise ValueError("Frames must be 00 or higher.")

    return Timecode(hh, mm, ss, ff)


class TrimWorker(QThread):
    done = Signal(str)
    failed = Signal(str)
    log = Signal(str)

    def __init__(
        self,
        ffmpeg_path: str,
        input_path: str,
        output_path: str,
        start_seconds: float,
        end_seconds_inclusive: float,
        fps: float,
        overwrite_existing_file: bool,
    ):
        super().__init__()
        self.ffmpeg_path = ffmpeg_path
        self.input_path = input_path
        self.output_path = output_path
        self.start_seconds = start_seconds
        self.end_seconds_inclusive = end_seconds_inclusive
        self.fps = fps
        self.overwrite_existing_file = overwrite_existing_file

    def run(self):
        try:
            if self.fps <= 0:
                raise ValueError("FPS must be greater than 0.")

            frame_duration = 1.0 / self.fps
            # User provides inclusive end frame, so add one frame to build an exclusive ffmpeg cut endpoint.
            end_exclusive = self.end_seconds_inclusive + frame_duration

            if end_exclusive <= self.start_seconds:
                raise ValueError("End time must be after start time.")

            target_path = self.output_path
            temp_path = None
            replacing_input = os.path.abspath(self.input_path) == os.path.abspath(self.output_path)

            if replacing_input:
                base_name = os.path.basename(self.input_path)
                fd, temp_path = tempfile.mkstemp(prefix="trim_", suffix="_" + base_name)
                os.close(fd)
                target_path = temp_path

            ffmpeg_cmd = [
                self.ffmpeg_path,
                "-y" if self.overwrite_existing_file or replacing_input else "-n",
                "-i",
                self.input_path,
                "-ss",
                f"{self.start_seconds:.6f}",
                "-to",
                f"{end_exclusive:.6f}",
                "-map",
                "0",
                "-c",
                "copy",
                target_path,
            ]

            self.log.emit("Executing:\n" + " ".join(shlex.quote(part) for part in ffmpeg_cmd))

            result = subprocess.run(
                ffmpeg_cmd,
                capture_output=True,
                text=True,
                check=False,
                **subprocess_hidden_kwargs(),
            )

            if result.returncode != 0:
                err_text = result.stderr.strip() or "ffmpeg returned an unknown error."
                raise RuntimeError(err_text)

            if replacing_input:
                backup_path = self.input_path + ".bak"
                if os.path.exists(backup_path):
                    os.remove(backup_path)
                os.replace(self.input_path, backup_path)
                os.replace(temp_path, self.input_path)
                os.remove(backup_path)

            self.done.emit(self.output_path)
        except Exception as exc:
            self.failed.emit(str(exc))


class MetadataWorker(QThread):
    done = Signal(str, object, object, object, str)

    def __init__(self, ffprobe_path: str, input_path: str):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.input_path = input_path

    def run(self):
        try:
            fps = read_clip_fps(self.ffprobe_path, self.input_path)
            duration_seconds = read_clip_duration_seconds(self.ffprobe_path, self.input_path)
            aspect_ratio = read_clip_aspect_ratio(self.ffprobe_path, self.input_path)
            self.done.emit(self.input_path, fps, duration_seconds, aspect_ratio, "")
        except Exception as exc:
            self.done.emit(self.input_path, None, None, None, str(exc))


class PreviewWorker(QThread):
    done = Signal(int, bytes, bytes, str)

    def __init__(self, request_id: int, ffmpeg_path: str, input_path: str, start_seconds: float, end_seconds: float):
        super().__init__()
        self.request_id = request_id
        self.ffmpeg_path = ffmpeg_path
        self.input_path = input_path
        self.start_seconds = start_seconds
        self.end_seconds = end_seconds

    def _grab_frame_png(self, seconds: float) -> bytes:
        cmd = [
            self.ffmpeg_path,
            "-v",
            "error",
            "-ss",
            f"{seconds:.6f}",
            "-i",
            self.input_path,
            "-frames:v",
            "1",
            "-vf",
            "scale=320:-2",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ]
        result = subprocess.run(cmd, capture_output=True, check=False, **subprocess_hidden_kwargs())
        if result.returncode != 0:
            return b""
        return result.stdout or b""

    def run(self):
        try:
            start_png = self._grab_frame_png(self.start_seconds)
            end_png = self._grab_frame_png(self.end_seconds)
            self.done.emit(self.request_id, start_png, end_png, "")
        except Exception as exc:
            self.done.emit(self.request_id, b"", b"", str(exc))


class StillFrameWorker(QThread):
    done = Signal(int, int, bytes, str)

    def __init__(self, request_id: int, frame_value: int, ffmpeg_path: str, input_path: str, seconds: float):
        super().__init__()
        self.request_id = request_id
        self.frame_value = frame_value
        self.ffmpeg_path = ffmpeg_path
        self.input_path = input_path
        self.seconds = seconds

    def run(self):
        try:
            cmd = [
                self.ffmpeg_path,
                "-v",
                "error",
                "-ss",
                f"{self.seconds:.6f}",
                "-i",
                self.input_path,
                "-frames:v",
                "1",
                "-vf",
                "scale=640:-2",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ]
            result = subprocess.run(cmd, capture_output=True, check=False, **subprocess_hidden_kwargs())
            if result.returncode != 0:
                self.done.emit(self.request_id, self.frame_value, b"", "")
                return
            self.done.emit(self.request_id, self.frame_value, result.stdout or b"", "")
        except Exception as exc:
            self.done.emit(self.request_id, self.frame_value, b"", str(exc))


class RangeSlider(QWidget):
    rangeChanged = Signal(int, int)
    playheadMoved = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._minimum = 0
        self._maximum = 0
        self._low = 0
        self._high = 0
        self._playhead = 0
        self._active_handle: str | None = None
        self._handle_radius = 7
        self._tick_step_frames = 0
        self._fps: float | None = None
        self.setMinimumHeight(108)

    def sizeHint(self) -> QSize:
        return QSize(240, 108)

    def minimum(self) -> int:
        return self._minimum

    def maximum(self) -> int:
        return self._maximum

    def lowValue(self) -> int:
        return self._low

    def highValue(self) -> int:
        return self._high

    def playheadValue(self) -> int:
        return self._playhead

    def setRange(self, minimum: int, maximum: int):
        self._minimum = int(minimum)
        self._maximum = int(maximum)
        if self._maximum < self._minimum:
            self._maximum = self._minimum
        self.setValues(self._low, self._high)
        self.setPlayheadValue(self._playhead)

    def setValues(self, low: int, high: int):
        clamped_low = max(self._minimum, min(self._maximum, int(low)))
        clamped_high = max(self._minimum, min(self._maximum, int(high)))
        if clamped_low > clamped_high:
            clamped_high = clamped_low

        changed = (clamped_low != self._low) or (clamped_high != self._high)
        self._low = clamped_low
        self._high = clamped_high
        playhead_changed = self._clamp_playhead_to_selection()
        self.update()
        if changed:
            self.rangeChanged.emit(self._low, self._high)
        if playhead_changed:
            self.playheadMoved.emit(self._playhead)

    def setPlayheadValue(self, value: int):
        clamped = self._bounded_playhead_value(value)
        if clamped != self._playhead:
            self._playhead = clamped
            self.update()
        else:
            self.update()

    def _bounded_playhead_value(self, value: int) -> int:
        lower = max(self._minimum, self._low)
        upper = min(self._maximum, self._high)
        if upper < lower:
            upper = lower
        return max(lower, min(upper, int(value)))

    def _clamp_playhead_to_selection(self) -> bool:
        clamped = self._bounded_playhead_value(self._playhead)
        if clamped == self._playhead:
            return False
        self._playhead = clamped
        return True

    def setTickStepFrames(self, frames: int):
        self._tick_step_frames = max(0, int(frames))
        self.update()

    def setFps(self, fps: float | None):
        self._fps = float(fps) if fps and fps > 0 else None
        self.update()

    def _label_text_for_frame(self, frame: int, prefix: str) -> str:
        if self._fps and self._fps > 0:
            return f"{prefix} {frames_to_timecode_text(frame, self._fps)}"
        return f"{prefix} {int(frame)}"

    def _tick_text_for_frame(self, frame: int) -> str:
        if self._fps and self._fps > 0:
            total_seconds = max(0, int(round(frame / self._fps)))
            hours = total_seconds // 3600
            minutes = (total_seconds % 3600) // 60
            seconds = total_seconds % 60
            if hours > 0:
                return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            return f"{minutes:02d}:{seconds:02d}"
        return str(int(frame))

    def _value_to_x(self, value: int) -> int:
        left = self._handle_radius
        right = max(left + 1, self.width() - self._handle_radius)
        if self._maximum <= self._minimum:
            return left
        ratio = (value - self._minimum) / (self._maximum - self._minimum)
        return int(round(left + ratio * (right - left)))

    def _x_to_value(self, x: int) -> int:
        left = self._handle_radius
        right = max(left + 1, self.width() - self._handle_radius)
        clamped_x = max(left, min(right, x))
        if right <= left or self._maximum <= self._minimum:
            return self._minimum
        ratio = (clamped_x - left) / (right - left)
        return int(round(self._minimum + ratio * (self._maximum - self._minimum)))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        groove_y = self.height() - 58
        low_x = self._value_to_x(self._low)
        high_x = self._value_to_x(self._high)
        playhead_x = self._value_to_x(self._playhead)
        metrics = painter.fontMetrics()
        label_h = metrics.height() + 6
        out_y = groove_y + 8
        tick_label_baseline_y = out_y + label_h + metrics.ascent() + 4

        # Draw subtle major/minor ticks so timing scale remains readable at many clip lengths.
        if self._tick_step_frames > 0 and self._maximum > self._minimum:
            minor_step = max(1, self._tick_step_frames // 2)
            painter.setPen(QPen(QColor("#354553"), 1))
            tick_value = self._minimum + minor_step
            while tick_value < self._maximum:
                x = self._value_to_x(tick_value)
                painter.drawLine(x, groove_y - 8, x, groove_y + 8)
                tick_value += minor_step

            painter.setPen(QPen(QColor("#5b7488"), 1))
            tick_value = self._minimum
            label_pen = QPen(QColor("#9db2c3"), 1)
            last_label_right = -9999
            while tick_value <= self._maximum:
                x = self._value_to_x(tick_value)
                painter.drawLine(x, groove_y - 11, x, groove_y + 11)

                label = self._tick_text_for_frame(tick_value)
                label_width = metrics.horizontalAdvance(label)
                label_x = max(0, min(self.width() - label_width, x - (label_width // 2)))
                if label_x > (last_label_right + 8):
                    painter.setPen(label_pen)
                    painter.drawText(label_x, tick_label_baseline_y, label)
                    painter.setPen(QPen(QColor("#5b7488"), 1))
                    last_label_right = label_x + label_width
                tick_value += self._tick_step_frames
            x_end = self._value_to_x(self._maximum)
            painter.drawLine(x_end, groove_y - 11, x_end, groove_y + 11)

        painter.setPen(QPen(QColor("#2f3f4d"), 3))
        painter.drawLine(self._handle_radius, groove_y, self.width() - self._handle_radius, groove_y)

        painter.setPen(QPen(QColor("#7DAED3"), 3))
        painter.drawLine(low_x, groove_y, high_x, groove_y)

        painter.setBrush(QColor("#7DAED3"))
        painter.setPen(QPen(QColor("#32506a"), 1))
        painter.drawEllipse(low_x - self._handle_radius, groove_y - self._handle_radius, self._handle_radius * 2, self._handle_radius * 2)
        painter.drawEllipse(high_x - self._handle_radius, groove_y - self._handle_radius, self._handle_radius * 2, self._handle_radius * 2)
        painter.setBrush(QColor("#dcebf7"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(low_x - 2, groove_y - 2, 4, 4)
        painter.drawEllipse(high_x - 2, groove_y - 2, 4, 4)

        painter.setPen(QPen(QColor("#f2c75e"), 1))
        painter.setBrush(QColor("#f2c75e"))
        painter.drawPolygon([
            QPoint(playhead_x, 10),
            QPoint(playhead_x - 6, 2),
            QPoint(playhead_x + 6, 2),
        ])
        painter.setPen(QPen(QColor("#f2c75e"), 2))
        painter.drawLine(playhead_x, 10, playhead_x, groove_y + 8)

        in_label = self._label_text_for_frame(self._low, "IN")
        out_label = self._label_text_for_frame(self._high, "OUT")

        in_w = metrics.horizontalAdvance(in_label) + 12
        out_w = metrics.horizontalAdvance(out_label) + 12
        in_y = 16

        in_x = max(0, min(self.width() - in_w, low_x - (in_w // 2)))
        out_x = max(0, min(self.width() - out_w, high_x - (out_w // 2)))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#1f2f3d"))
        painter.drawRoundedRect(in_x, in_y, in_w, label_h, 4, 4)
        painter.drawRoundedRect(out_x, out_y, out_w, label_h, 4, 4)

        painter.setPen(QPen(QColor("#dcebf7"), 1))
        painter.drawText(in_x + 6, in_y + label_h - 4, in_label)
        painter.drawText(out_x + 6, out_y + label_h - 4, out_label)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        low_x = self._value_to_x(self._low)
        high_x = self._value_to_x(self._high)
        playhead_x = self._value_to_x(self._playhead)
        press_x = event.position().x()
        press_y = event.position().y()

        # The top lane is dedicated to playhead jumps/drags so editors can click-scrub quickly.
        if press_y <= 14:
            self._active_handle = "playhead"
            self.mouseMoveEvent(event)
            return

        if abs(press_x - playhead_x) <= 8 and press_y < self.height() - 10:
            self._active_handle = "playhead"
        elif abs(press_x - low_x) <= abs(press_x - high_x):
            self._active_handle = "low"
        else:
            self._active_handle = "high"
        self.mouseMoveEvent(event)

    def mouseMoveEvent(self, event):
        if self._active_handle is None:
            return
        value = self._x_to_value(int(round(event.position().x())))
        if self._active_handle == "playhead":
            self.setPlayheadValue(value)
            self.playheadMoved.emit(self._playhead)
        elif self._active_handle == "low":
            self.setValues(value, self._high)
        else:
            self.setValues(self._low, value)

    def mouseReleaseEvent(self, event):
        self._active_handle = None


def read_clip_fps(ffprobe_path: str, input_path: str) -> float | None:
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=r_frame_rate,avg_frame_rate",
        "-of",
        "json",
        input_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, **subprocess_hidden_kwargs())
    if result.returncode != 0:
        return None

    try:
        payload = json.loads(result.stdout)
        streams = payload.get("streams", [])
        if not streams:
            return None

        stream = streams[0]
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = stream.get(key)
            if not raw or raw in ("0/0", "0"):
                continue
            value = float(Fraction(raw))
            if value > 0:
                return value
    except Exception:
        return None

    return None


def read_clip_duration_seconds(ffprobe_path: str, input_path: str) -> float | None:
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        input_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, **subprocess_hidden_kwargs())
    if result.returncode != 0:
        return None

    try:
        payload = json.loads(result.stdout)
        duration_raw = payload.get("format", {}).get("duration")
        if duration_raw is None:
            return None
        duration_value = float(duration_raw)
        if duration_value > 0:
            return duration_value
    except Exception:
        return None

    return None


def _parse_ratio_text(value: str) -> tuple[int, int] | None:
    if not value:
        return None
    separator = ":" if ":" in value else "/"
    if separator not in value:
        return None
    parts = value.split(separator)
    if len(parts) != 2:
        return None
    try:
        num = int(parts[0])
        den = int(parts[1])
    except ValueError:
        return None
    if num <= 0 or den <= 0:
        return None
    return num, den


def read_clip_aspect_ratio(ffprobe_path: str, input_path: str) -> float | None:
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,sample_aspect_ratio,display_aspect_ratio",
        "-of",
        "json",
        input_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, **subprocess_hidden_kwargs())
    if result.returncode != 0:
        return None

    try:
        payload = json.loads(result.stdout)
        streams = payload.get("streams", [])
        if not streams:
            return None
        stream = streams[0]

        display_aspect = _parse_ratio_text(str(stream.get("display_aspect_ratio", "")))
        if display_aspect is not None:
            width_ratio = display_aspect[0] / display_aspect[1]
            if width_ratio > 0:
                return width_ratio

        width = int(stream.get("width", 0) or 0)
        height = int(stream.get("height", 0) or 0)
        if width <= 0 or height <= 0:
            return None

        sample_aspect = _parse_ratio_text(str(stream.get("sample_aspect_ratio", "")))
        pixel_ratio = (sample_aspect[0] / sample_aspect[1]) if sample_aspect is not None else 1.0
        aspect = (width * pixel_ratio) / height
        if aspect > 0:
            return aspect
    except Exception:
        return None

    return None


def timecode_to_seconds(tc: Timecode, fps: float) -> float:
    if fps <= 0:
        raise ValueError("FPS must be greater than 0.")
    return (tc.hours * 3600) + (tc.minutes * 60) + tc.seconds + (tc.frames / fps)


def frames_to_timecode_text(total_frames: int, fps: float) -> str:
    if fps <= 0:
        return "00:00:00:00"

    if total_frames < 0:
        total_frames = 0

    whole_seconds = int(total_frames // int(round(fps))) if int(round(fps)) > 0 else 0
    frames = int(total_frames - (whole_seconds * int(round(fps)))) if int(round(fps)) > 0 else 0

    hours = whole_seconds // 3600
    minutes = (whole_seconds % 3600) // 60
    seconds = whole_seconds % 60

    return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}"


def duration_to_inclusive_end_timecode(duration_seconds: float, fps: float) -> str:
    if duration_seconds <= 0 or fps <= 0:
        return "00:00:00:00"

    total_frames = math.floor(duration_seconds * fps + 1e-6)
    inclusive_end_frame = max(0, total_frames - 1)
    return frames_to_timecode_text(inclusive_end_frame, fps)


def duration_to_display(duration_seconds: float) -> str:
    seconds_floor = int(max(0, duration_seconds))
    hours = seconds_floor // 3600
    minutes = (seconds_floor % 3600) // 60
    seconds = seconds_floor % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def safe_duration_to_display(duration_seconds: float | None) -> str:
    if duration_seconds is None:
        return "--:--:--"
    return duration_to_display(duration_seconds)


def safe_duration_to_timecode_display(duration_seconds: float | None, fps: float | None) -> str:
    if duration_seconds is None or fps is None or fps <= 0:
        return "--:--:--:--"
    total_frames = max(0, int(round(duration_seconds * fps)))
    return frames_to_timecode_text(total_frames, fps)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("FFmpeg Clip Trimmer")
        self.setAcceptDrops(True)
        self.resize(1020, 560)

        self.clip_path = ""
        self.clip_fps: float | None = None
        self.clip_duration_seconds: float | None = None
        self.ffmpeg_path = find_tool_binary("ffmpeg")
        self.ffprobe_path = find_tool_binary("ffprobe")
        self.log_lines: list[str] = []
        self.metadata_worker = None
        self.preview_worker = None
        self.preview_pending = False
        self.preview_request_id = 0
        self.selection_video_was_visible = True
        self.preview_timer = QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.setInterval(80)
        self.preview_timer.timeout.connect(self._request_preview_now)
        self.selection_frame_worker = None
        self.selection_frame_pending = False
        self.selection_frame_request_id = 0
        self.selection_frame_timer = QTimer(self)
        self.selection_frame_timer.setSingleShot(True)
        self.selection_frame_timer.setInterval(80)
        self.selection_frame_timer.timeout.connect(self._request_selection_frame_now)
        self.syncing_fullscreen_scrub = False
        self.syncing_volume_controls = False
        self.selection_stop_ms = -1
        self.selection_stop_timer = QTimer(self)
        self.selection_stop_timer.setInterval(75)
        self.selection_stop_timer.timeout.connect(self._on_selection_playback_tick)
        self.syncing_slider_timecode = False
        self.start_preview_source = QPixmap()
        self.end_preview_source = QPixmap()
        self.selection_still_source = QPixmap()
        self.preview_aspect_ratio = 16 / 9
        self.selection_fullscreen_dialog = None
        self.overwrite_confirm_armed = False
        self.post_save_seconds_remaining = 0
        self.post_save_countdown_timer = QTimer(self)
        self.post_save_countdown_timer.setInterval(1000)
        self.post_save_countdown_timer.timeout.connect(self._on_post_save_countdown_tick)
        self.worker = None

        self._build_menu()
        self._apply_styles()

        root = QWidget()
        root.setObjectName("root")
        layout = QVBoxLayout(root)
        layout.setContentsMargins(28, 28, 28, 20)
        layout.setSpacing(14)

        drop_row = QWidget()
        drop_row_layout = QHBoxLayout(drop_row)
        drop_row_layout.setContentsMargins(0, 0, 0, 0)
        drop_row_layout.setSpacing(14)

        self.brand_logo_label = QLabel()
        self.brand_logo_label.setObjectName("brandLogo")
        self.brand_logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.brand_logo_label.setFixedSize(190, 86)
        logo_pixmap = QPixmap(find_runtime_file(Path("assets") / "logo.png"))
        if not logo_pixmap.isNull():
            self.brand_logo_label.setPixmap(
                logo_pixmap.scaled(
                    QSize(170, 68),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            self.brand_logo_label.hide()

        self.drop_select_button = QPushButton("Drop Media here or Click to select")
        self.drop_select_button.setObjectName("dropZone")
        self.drop_select_button.clicked.connect(self.select_clip)
        self.drop_select_button.setMinimumHeight(86)
        self._last_media_dir: str = ""
        drop_row_layout.addWidget(self.brand_logo_label)
        drop_row_layout.addWidget(self.drop_select_button, 1)

        self.clip_path_label = QLabel("No clip selected")
        self.clip_path_label.setObjectName("clipPath")

        clip_row = QWidget()
        clip_row_layout = QHBoxLayout(clip_row)
        clip_row_layout.setContentsMargins(0, 0, 0, 0)
        clip_row_layout.setSpacing(10)

        clip_row_layout.addWidget(self.clip_path_label, 1)

        self.clear_file_button = QPushButton("Clear File")
        self.clear_file_button.setObjectName("auxBtn")
        self.clear_file_button.clicked.connect(self.clear_file)
        clip_row_layout.addWidget(self.clear_file_button)

        self.clip_time_label = QLabel("Clip Time: --:--:--")
        self.clip_time_label.setObjectName("clipTime")

        preview_row = QWidget()
        preview_row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        preview_row_layout = QHBoxLayout(preview_row)
        preview_row_layout.setContentsMargins(0, 0, 0, 0)
        preview_row_layout.setSpacing(12)

        self.start_preview_box = QWidget()
        self.start_preview_box.setObjectName("previewBox")
        self.start_preview_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        start_preview_layout = QVBoxLayout(self.start_preview_box)
        start_preview_layout.setContentsMargins(8, 8, 8, 8)
        start_preview_layout.setSpacing(6)
        start_preview_title = QLabel("Start Frame")
        start_preview_title.setObjectName("previewLabel")
        self.start_preview = QLabel("No Preview")
        self.start_preview.setObjectName("previewImage")
        self.start_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # Ignore pixmap size hints so frequent preview updates cannot ratchet layout size.
        self.start_preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.start_preview.setMinimumSize(240, 135)
        start_preview_layout.addWidget(start_preview_title)
        start_preview_layout.addWidget(self.start_preview, 1)

        self.end_preview_box = QWidget()
        self.end_preview_box.setObjectName("previewBox")
        self.end_preview_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        end_preview_layout = QVBoxLayout(self.end_preview_box)
        end_preview_layout.setContentsMargins(8, 8, 8, 8)
        end_preview_layout.setSpacing(6)
        end_preview_title = QLabel("End Frame")
        end_preview_title.setObjectName("previewLabel")
        self.end_preview = QLabel("No Preview")
        self.end_preview.setObjectName("previewImage")
        self.end_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # Ignore pixmap size hints so frequent preview updates cannot ratchet layout size.
        self.end_preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.end_preview.setMinimumSize(240, 135)
        end_preview_layout.addWidget(end_preview_title)
        end_preview_layout.addWidget(self.end_preview, 1)

        self.selection_preview_box = QWidget()
        self.selection_preview_box.setObjectName("previewBox")
        self.selection_preview_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.selection_preview_layout = QVBoxLayout(self.selection_preview_box)
        self.selection_preview_layout.setContentsMargins(8, 8, 8, 8)
        self.selection_preview_layout.setSpacing(4)
        selection_preview_title = QLabel("Selection Preview (Audio)")
        selection_preview_title.setObjectName("previewLabel")

        self.selection_header = QWidget()
        self.selection_header.setMaximumHeight(22)
        selection_header_layout = QHBoxLayout(self.selection_header)
        selection_header_layout.setContentsMargins(0, 0, 0, 0)
        selection_header_layout.setSpacing(4)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setObjectName("pointSlider")
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(85)
        self.volume_slider.setFixedHeight(14)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)

        self.mute_button = QPushButton("")
        self.mute_button.setObjectName("flatIconBtn")
        self.mute_button.setToolTip("Mute")
        self.mute_button.setFlat(True)
        self.mute_button.setFixedSize(20, 20)
        self.mute_button.setIconSize(QSize(13, 13))
        self.mute_button.clicked.connect(self.toggle_mute)

        self.fullscreen_button = QPushButton("Fullscreen")
        self.fullscreen_button.setObjectName("iconBtn")
        self.fullscreen_button.setText("")
        self.fullscreen_button.setToolTip("Fullscreen")
        self.fullscreen_button.clicked.connect(self.toggle_selection_fullscreen)

        selection_header_layout.addWidget(selection_preview_title)
        selection_header_layout.addStretch(1)
        selection_header_layout.addWidget(self.mute_button)
        selection_header_layout.addWidget(self.volume_slider)

        self.selection_video = QVideoWidget()
        self.selection_video.setObjectName("previewVideo")
        self.selection_video.setMinimumSize(240, 135)
        self.selection_video.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.selection_still_preview = QLabel("No Preview")
        self.selection_still_preview.setObjectName("previewImage")
        self.selection_still_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.selection_still_preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.selection_still_preview.setMinimumSize(240, 135)

        self.selection_surface = QWidget()
        self.selection_surface.setObjectName("selectionSurface")
        self.selection_surface.setMinimumSize(240, 135)
        self.selection_surface.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.selection_surface_stack = QStackedLayout(self.selection_surface)
        self.selection_surface_stack.setContentsMargins(0, 0, 0, 0)
        self.selection_surface_stack.addWidget(self.selection_still_preview)
        self.selection_surface_stack.addWidget(self.selection_video)

        self.selection_controls = QWidget()
        self.selection_controls_layout = QHBoxLayout(self.selection_controls)
        self.selection_controls_layout.setContentsMargins(0, 0, 0, 0)
        self.selection_controls_layout.setSpacing(8)
        self.jump_start_button = QPushButton("")
        self.jump_start_button.setObjectName("iconBtn")
        self.jump_start_button.setToolTip("Go to start")
        self.jump_start_button.clicked.connect(self.jump_to_selection_start)
        self.play_pause_button = QPushButton("")
        self.play_pause_button.setObjectName("iconBtn")
        self.play_pause_button.setToolTip("Play")
        self.play_pause_button.clicked.connect(self.toggle_play_pause)
        self.jump_end_button = QPushButton("")
        self.jump_end_button.setObjectName("iconBtn")
        self.jump_end_button.setToolTip("Go to end")
        self.jump_end_button.clicked.connect(self.jump_to_selection_end)
        for button in (self.jump_start_button, self.play_pause_button, self.jump_end_button):
            button.setFixedSize(34, 34)
            button.setIconSize(QSize(18, 18))
        self.selection_controls_layout.addWidget(self.jump_start_button)
        self.selection_controls_layout.addWidget(self.play_pause_button)
        self.selection_controls_layout.addWidget(self.jump_end_button)
        self.selection_controls_layout.addStretch(1)
        self.selection_controls_layout.addWidget(self.fullscreen_button)

        self.fullscreen_controls = QWidget()
        self.fullscreen_controls.setObjectName("fullscreenControls")
        self.fullscreen_controls.hide()
        fullscreen_controls_layout = QHBoxLayout(self.fullscreen_controls)
        fullscreen_controls_layout.setContentsMargins(10, 8, 10, 8)
        fullscreen_controls_layout.setSpacing(10)

        self.fullscreen_jump_start_button = QPushButton("")
        self.fullscreen_jump_start_button.setObjectName("fullscreenMediaBtn")
        self.fullscreen_jump_start_button.setToolTip("Go to start")
        self.fullscreen_jump_start_button.clicked.connect(self.jump_to_selection_start)

        self.fullscreen_play_pause_button = QPushButton("")
        self.fullscreen_play_pause_button.setObjectName("fullscreenMediaBtn")
        self.fullscreen_play_pause_button.setToolTip("Play")
        self.fullscreen_play_pause_button.clicked.connect(self.toggle_play_pause)

        self.fullscreen_jump_end_button = QPushButton("")
        self.fullscreen_jump_end_button.setObjectName("fullscreenMediaBtn")
        self.fullscreen_jump_end_button.setToolTip("Go to end")
        self.fullscreen_jump_end_button.clicked.connect(self.jump_to_selection_end)

        self.fullscreen_scrub_slider = QSlider(Qt.Orientation.Horizontal)
        self.fullscreen_scrub_slider.setObjectName("fullscreenScrubSlider")
        self.fullscreen_scrub_slider.setRange(0, 0)
        self.fullscreen_scrub_slider.valueChanged.connect(self._on_fullscreen_scrub_changed)

        self.fullscreen_time_label = QLabel("--:--:--:--")
        self.fullscreen_time_label.setObjectName("fullscreenTimeText")
        self.fullscreen_time_label.setMinimumWidth(190)
        self.fullscreen_time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.fullscreen_mute_button = QPushButton("")
        self.fullscreen_mute_button.setObjectName("fullscreenMediaBtn")
        self.fullscreen_mute_button.setToolTip("Mute")
        self.fullscreen_mute_button.clicked.connect(self.toggle_mute)

        self.fullscreen_volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.fullscreen_volume_slider.setObjectName("fullscreenVolumeSlider")
        self.fullscreen_volume_slider.setRange(0, 100)
        self.fullscreen_volume_slider.setValue(self.volume_slider.value())
        self.fullscreen_volume_slider.setFixedWidth(120)
        self.fullscreen_volume_slider.valueChanged.connect(self._on_volume_changed)

        self.fullscreen_exit_button = QPushButton("")
        self.fullscreen_exit_button.setObjectName("fullscreenMediaBtn")
        self.fullscreen_exit_button.setToolTip("Exit Fullscreen (Esc)")
        self.fullscreen_exit_button.clicked.connect(self._exit_selection_fullscreen)

        for button in (
            self.fullscreen_jump_start_button,
            self.fullscreen_play_pause_button,
            self.fullscreen_jump_end_button,
            self.fullscreen_mute_button,
            self.fullscreen_exit_button,
        ):
            button.setFixedSize(40, 40)
            button.setIconSize(QSize(22, 22))

        fullscreen_controls_layout.addWidget(self.fullscreen_jump_start_button)
        fullscreen_controls_layout.addWidget(self.fullscreen_play_pause_button)
        fullscreen_controls_layout.addWidget(self.fullscreen_jump_end_button)
        fullscreen_controls_layout.addWidget(self.fullscreen_scrub_slider, 1)
        fullscreen_controls_layout.addWidget(self.fullscreen_time_label)
        fullscreen_controls_layout.addWidget(self.fullscreen_mute_button)
        fullscreen_controls_layout.addWidget(self.fullscreen_volume_slider)
        fullscreen_controls_layout.addWidget(self.fullscreen_exit_button)

        self.selection_preview_layout.addWidget(self.selection_header)
        self.selection_preview_layout.addWidget(self.selection_surface, 1)
        self.selection_preview_layout.addWidget(self.selection_controls)

        preview_row_layout.addWidget(self.start_preview_box, 1)
        preview_row_layout.addWidget(self.selection_preview_box, 1)
        preview_row_layout.addWidget(self.end_preview_box, 1)

        loading_row = QWidget()
        loading_layout = QHBoxLayout(loading_row)
        loading_layout.setContentsMargins(0, 0, 0, 0)
        loading_layout.setSpacing(10)

        self.loading_label = QLabel("Analyzing media...")
        self.loading_label.setObjectName("loadingText")

        self.loading_bar = QProgressBar()
        self.loading_bar.setObjectName("loadingBar")
        self.loading_bar.setRange(0, 0)
        self.loading_bar.setTextVisible(False)
        self.loading_bar.setFixedHeight(10)

        loading_layout.addWidget(self.loading_label)
        loading_layout.addWidget(self.loading_bar, 1)

        time_panel = QWidget()
        time_panel.setObjectName("timePanel")
        tc_layout = QGridLayout(time_panel)
        tc_layout.setContentsMargins(12, 10, 12, 10)
        tc_layout.setHorizontalSpacing(16)
        tc_layout.setVerticalSpacing(10)

        start_label = QLabel("Start")
        end_label = QLabel("End")
        start_label.setObjectName("timeLabel")
        end_label.setObjectName("timeLabel")

        self.start_tc_edit = QLineEdit("00:00:00:00")
        self.end_tc_edit = QLineEdit("00:00:00:00")
        self.start_tc_edit.setInputMask("99:99:99:99;_")
        self.end_tc_edit.setInputMask("99:99:99:99;_")
        self.start_tc_edit.setObjectName("timeInput")
        self.end_tc_edit.setObjectName("timeInput")

        self.start_frame_minus_button = QPushButton("-")
        self.start_frame_plus_button = QPushButton("+")
        self.end_frame_minus_button = QPushButton("-")
        self.end_frame_plus_button = QPushButton("+")
        for button in (
            self.start_frame_minus_button,
            self.start_frame_plus_button,
            self.end_frame_minus_button,
            self.end_frame_plus_button,
        ):
            button.setObjectName("frameNudgeBtn")
            button.setFixedSize(30, 30)

        self.start_frame_minus_button.clicked.connect(lambda: self._nudge_start_frame(-1))
        self.start_frame_plus_button.clicked.connect(lambda: self._nudge_start_frame(1))
        self.end_frame_minus_button.clicked.connect(lambda: self._nudge_end_frame(-1))
        self.end_frame_plus_button.clicked.connect(lambda: self._nudge_end_frame(1))

        start_nudge = QWidget()
        start_nudge_layout = QHBoxLayout(start_nudge)
        start_nudge_layout.setContentsMargins(0, 0, 0, 0)
        start_nudge_layout.setSpacing(6)
        start_nudge_layout.addWidget(self.start_frame_minus_button)
        start_nudge_layout.addWidget(self.start_frame_plus_button)

        end_nudge = QWidget()
        end_nudge_layout = QHBoxLayout(end_nudge)
        end_nudge_layout.setContentsMargins(0, 0, 0, 0)
        end_nudge_layout.setSpacing(6)
        end_nudge_layout.addWidget(self.end_frame_minus_button)
        end_nudge_layout.addWidget(self.end_frame_plus_button)

        tc_layout.addWidget(start_label, 0, 0)
        tc_layout.addWidget(self.start_tc_edit, 0, 1)
        tc_layout.addWidget(start_nudge, 0, 2)
        tc_layout.addWidget(end_label, 0, 3)
        tc_layout.addWidget(self.end_tc_edit, 0, 4)
        tc_layout.addWidget(end_nudge, 0, 5)

        self.reset_time_button = QPushButton("Reset Time")
        self.reset_time_button.setObjectName("auxBtn")
        self.reset_time_button.clicked.connect(self.reset_time_fields)
        tc_layout.addWidget(self.reset_time_button, 0, 6)

        time_format_hint = QLabel("Timecode format: HH:MM:SS:FF")
        time_format_hint.setObjectName("hintText")
        tc_layout.addWidget(time_format_hint, 1, 0, 1, 7)

        timeline_label = QLabel("Timeline")
        timeline_label.setObjectName("timeLabel")

        self.range_slider = RangeSlider()
        self.range_slider.setObjectName("rangeSlider")
        self.range_slider.setRange(0, 0)
        self.range_slider.setEnabled(False)

        self.range_slider.rangeChanged.connect(self._on_range_slider_changed)
        self.range_slider.playheadMoved.connect(self._on_timeline_playhead_moved)
        self.start_tc_edit.editingFinished.connect(self._sync_sliders_from_timecodes)
        self.end_tc_edit.editingFinished.connect(self._sync_sliders_from_timecodes)

        tc_layout.addWidget(timeline_label, 2, 0)
        tc_layout.addWidget(self.range_slider, 2, 1, 2, 6)

        actions = QWidget()
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(18)

        duration_summary = QWidget()
        duration_summary_layout = QVBoxLayout(duration_summary)
        duration_summary_layout.setContentsMargins(0, 0, 0, 0)
        duration_summary_layout.setSpacing(4)
        self.original_duration_label = QLabel("Original Clip Time: --:--:--")
        self.original_duration_label.setObjectName("durationSummary")
        self.trimmed_duration_label = QLabel("Trimmed Clip Time: --:--:--")
        self.trimmed_duration_label.setObjectName("durationSummary")
        duration_summary_layout.addWidget(self.original_duration_label)
        duration_summary_layout.addWidget(self.trimmed_duration_label)

        self.overwrite_button = QPushButton("Overwrite (Save)")
        self.overwrite_button.clicked.connect(self.overwrite_save)
        self.overwrite_button.setObjectName("overwriteBtn")
        self.overwrite_button.setMinimumSize(180, 92)

        self.save_as_button = QPushButton("Save New\n(Save As)")
        self.save_as_button.clicked.connect(self.save_as)
        self.save_as_button.setObjectName("saveAsBtn")
        self.save_as_button.setMinimumSize(180, 92)

        actions_layout.addWidget(duration_summary)
        actions_layout.addStretch(1)
        actions_layout.addWidget(self.overwrite_button)
        actions_layout.addWidget(self.save_as_button)

        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("statusText")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.status_label.setMaximumWidth(360)

        self.footer_notice_label = QLabel("Internal use only, not for distribution.\nSinclair Broadcast Group")
        self.footer_notice_label.setObjectName("footerNoticeText")
        self.footer_notice_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.maintainer_label = QLabel("Maintained by Brent S. | KGAN | bsancken@sbgtv.com")
        self.maintainer_label.setObjectName("maintainerText")
        self.maintainer_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.version_label = QLabel(APP_VERSION)
        self.version_label.setObjectName("versionText")
        self.version_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        footer_right = QWidget()
        footer_right_layout = QHBoxLayout(footer_right)
        footer_right_layout.setContentsMargins(0, 0, 0, 0)
        footer_right_layout.setSpacing(8)
        footer_right_layout.addWidget(self.maintainer_label)
        footer_right_layout.addWidget(self.version_label)

        bottom_bar = QWidget()
        bottom_bar_layout = QGridLayout(bottom_bar)
        bottom_bar_layout.setContentsMargins(0, 0, 0, 0)
        bottom_bar_layout.setHorizontalSpacing(12)
        bottom_bar_layout.setVerticalSpacing(0)
        bottom_bar_layout.addWidget(self.status_label, 0, 0)
        bottom_bar_layout.addWidget(self.footer_notice_label, 0, 1)
        bottom_bar_layout.addWidget(footer_right, 0, 2)
        bottom_bar_layout.setColumnStretch(0, 1)
        bottom_bar_layout.setColumnStretch(1, 1)
        bottom_bar_layout.setColumnStretch(2, 1)

        self.selection_audio = QAudioOutput(self)
        self.selection_audio.setVolume(0.85)
        self.selection_player = QMediaPlayer(self)
        self.selection_player.setAudioOutput(self.selection_audio)
        self.selection_player.setVideoOutput(self.selection_video)
        self.selection_player.playbackStateChanged.connect(self._on_selection_playback_state_changed)
        self.selection_player.positionChanged.connect(self._on_selection_position_changed)
        self.fullscreen_button.setFixedSize(34, 34)
        self.fullscreen_button.setIconSize(QSize(18, 18))
        self._refresh_transport_icons()
        self._refresh_mute_button_icon()
        self._refresh_fullscreen_button_icon()

        self.success_overlay = QWidget(root)
        self.success_overlay.setObjectName("successOverlay")
        self.success_overlay.mousePressEvent = self._on_success_overlay_clicked
        success_overlay_layout = QVBoxLayout(self.success_overlay)
        success_overlay_layout.setContentsMargins(0, 0, 0, 0)
        success_overlay_layout.setSpacing(8)
        success_overlay_layout.addStretch(1)

        self.success_overlay_label = QLabel("\u2713")
        self.success_overlay_label.setObjectName("successOverlayLabel")
        self.success_overlay_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        success_overlay_layout.addWidget(self.success_overlay_label)

        self.success_overlay_subtext = QLabel("")
        self.success_overlay_subtext.setObjectName("successOverlaySubtext")
        self.success_overlay_subtext.setAlignment(Qt.AlignmentFlag.AlignCenter)
        success_overlay_layout.addWidget(self.success_overlay_subtext)
        success_overlay_layout.addStretch(1)

        layout.addWidget(drop_row)
        layout.addWidget(clip_row)
        layout.addWidget(preview_row, 2)
        layout.addWidget(loading_row)
        layout.addWidget(time_panel)
        layout.addStretch(0)
        layout.addWidget(actions)
        layout.addWidget(bottom_bar)

        loading_row.hide()
        self.loading_row = loading_row

        self.setCentralWidget(root)
        self.success_overlay.hide()
        self._position_success_overlay()
        self._update_duration_labels()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def append_log(self, text: str):
        self.log_lines.append(text)
        if len(self.log_lines) > 500:
            self.log_lines = self.log_lines[-500:]
        single_line = text.replace("\n", " ")
        if len(single_line) > 52:
            single_line = single_line[:49] + "..."
        self.status_label.setText(single_line)

    def _apply_styles(self):
        self.setStyleSheet(
            """
            QMainWindow, QWidget#root {
                background-color: #050607;
            }
            QLabel {
                color: #d5dde3;
                font-size: 13px;
            }
            QPushButton {
                background-color: #131a21;
                color: #d9ecfa;
                border: 1px solid #5b86a7;
                padding: 7px 12px;
                font-size: 13px;
            }
            QPushButton:hover {
                border: 1px solid #7DAED3;
                color: #eef8ff;
            }
            QMenuBar {
                background-color: #111418;
                color: #c6d2dc;
                border-bottom: 1px solid #1f2b35;
            }
            QMenuBar::item:selected {
                background: #142C3F;
                color: #e7f2fa;
            }
            QMenu {
                background-color: #12161b;
                color: #d4dfe8;
                border: 1px solid #24323e;
            }
            QMenu::item:selected {
                background-color: #142C3F;
            }
            QDialog#fullscreenPreviewDialog {
                background-color: #050607;
            }
            QWidget#fullscreenControls {
                background-color: #0b0f13;
                border: 1px solid #284056;
            }
            QLabel#fullscreenTimeText {
                color: #dce7f0;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#dropZone {
                background-color: #142C3F;
                color: #e8f3fb;
                border: 2px solid #7DAED3;
                font-size: 18px;
                font-weight: 700;
                padding: 12px;
            }
            QPushButton#dropZone:hover {
                background-color: #1a3b55;
            }
            QLabel#brandLogo {
                background-color: transparent;
            }
            QLabel#clipPath {
                color: #a9b5bf;
                font-size: 12px;
            }
            QLabel#clipTime {
                color: #7DAED3;
                font-size: 14px;
                font-weight: 600;
            }
            QWidget#previewBox {
                background-color: #0b0f13;
                border: 1px solid #284056;
            }
            QLabel#previewLabel {
                color: #c8d9e7;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#previewImage {
                background-color: #0e141a;
                border: 1px solid #2d4255;
                color: #8095a8;
                font-size: 12px;
            }
            QVideoWidget#previewVideo {
                background-color: #0e141a;
                border: 1px solid #2d4255;
            }
            QLabel#loadingText {
                color: #bfcbd5;
                font-size: 12px;
            }
            QProgressBar#loadingBar {
                border: 1px solid #2e3d4a;
                background-color: #0e1216;
            }
            QProgressBar#loadingBar::chunk {
                background-color: #7DAED3;
            }
            QWidget#timePanel {
                background-color: #0b0f13;
                border: 1px solid #243342;
            }
            QLabel#timeLabel {
                color: #dce7f0;
                font-size: 14px;
                font-weight: 600;
            }
            QLineEdit#timeInput {
                background-color: #101419;
                color: #f1f7fb;
                border: 1px solid #2f3f4d;
                padding: 8px 10px;
                min-height: 24px;
                font-size: 16px;
            }
            QSlider#pointSlider::groove:horizontal {
                border: 1px solid #2f3f4d;
                height: 4px;
                background: #121920;
            }
            QSlider#pointSlider::sub-page:horizontal {
                background: #1f3547;
            }
            QSlider#pointSlider::handle:horizontal {
                background: #7DAED3;
                border: 1px solid #32506a;
                width: 10px;
                margin: -4px 0;
            }
            QSlider#fullscreenScrubSlider::groove:horizontal,
            QSlider#fullscreenVolumeSlider::groove:horizontal {
                border: 1px solid #2f3f4d;
                height: 5px;
                background: #121920;
            }
            QSlider#fullscreenScrubSlider::sub-page:horizontal,
            QSlider#fullscreenVolumeSlider::sub-page:horizontal {
                background: #7DAED3;
            }
            QSlider#fullscreenScrubSlider::handle:horizontal,
            QSlider#fullscreenVolumeSlider::handle:horizontal {
                background: #dcebf7;
                border: 1px solid #32506a;
                width: 12px;
                margin: -5px 0;
            }
            QLabel#hintText {
                color: #95a2ad;
                font-size: 12px;
            }
            QPushButton#overwriteBtn {
                background-color: #ff8427;
                color: #102132;
                border: 3px solid #7DAED3;
                font-size: 16px;
                font-weight: 700;
            }
            QPushButton#overwriteBtn[confirm="true"] {
                background-color: #d33c24;
                color: #f8fcff;
                font-size: 14px;
            }
            QPushButton#saveAsBtn {
                background-color: #29b34c;
                color: #102132;
                border: 3px solid #7DAED3;
                font-size: 16px;
                font-weight: 700;
            }
            QPushButton#overwriteBtn:disabled, QPushButton#saveAsBtn:disabled {
                background-color: #5d5d5d;
                color: #c5c5c5;
                border: 2px solid #6d6d6d;
            }
            QPushButton#auxBtn {
                background-color: #142C3F;
                color: #e8f3fb;
                border: 1px solid #7DAED3;
                padding: 8px 16px;
                font-size: 13px;
                font-weight: 600;
            }
            QPushButton#auxBtn:hover {
                background-color: #1a3b55;
            }
            QPushButton#frameNudgeBtn {
                background-color: #10161d;
                color: #dbeaf7;
                border: 1px solid #547899;
                font-size: 16px;
                font-weight: 700;
                padding: 0px;
            }
            QPushButton#frameNudgeBtn:hover {
                border: 1px solid #7DAED3;
            }
            QPushButton#iconBtn {
                background-color: #142C3F;
                color: #e8f3fb;
                border: 1px solid #7DAED3;
                padding: 4px;
            }
            QPushButton#iconBtn:hover {
                background-color: #1a3b55;
            }
            QPushButton#flatIconBtn {
                background-color: transparent;
                color: #e8f3fb;
                border: none;
                padding: 0px;
            }
            QPushButton#flatIconBtn:hover {
                background-color: #142C3F;
            }
            QPushButton#fullscreenMediaBtn {
                background-color: #111820;
                color: #e8f3fb;
                border: 1px solid #3f5f78;
                padding: 0px;
            }
            QPushButton#fullscreenMediaBtn:hover {
                border: 1px solid #7DAED3;
                background-color: #172536;
            }
            QLabel#nudgeHint {
                color: #95a2ad;
                font-size: 10px;
            }
            QLabel#durationSummary {
                color: #c8d7e3;
                font-size: 26px;
                font-weight: 600;
            }
            QLabel#statusText {
                color: #9db1c1;
                font-size: 12px;
            }
            QLabel#footerNoticeText {
                color: #8ea6b8;
                font-size: 10px;
                font-weight: 600;
            }
            QLabel#maintainerText {
                color: #667888;
                font-size: 10px;
            }
            QLabel#versionText {
                color: #667888;
                font-size: 10px;
            }
            QWidget#successOverlay {
                background-color: rgba(25, 120, 45, 180);
            }
            QLabel#successOverlayLabel {
                color: #ffffff;
                font-size: 190px;
                font-weight: 800;
            }
            QLabel#successOverlaySubtext {
                color: #e8f7ee;
                font-size: 18px;
                font-weight: 600;
            }
            """
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_success_overlay()
        self._refresh_preview_pixmaps()

    def eventFilter(self, watched, event):
        if event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(watched, event)

        key = event.key()
        if key == Qt.Key.Key_Escape and self.selection_fullscreen_dialog is not None:
            self._exit_selection_fullscreen()
            return True

        if not self.isActiveWindow() and not (
            self.selection_fullscreen_dialog is not None and self.selection_fullscreen_dialog.isActiveWindow()
        ):
            return super().eventFilter(watched, event)

        focus_widget = QApplication.focusWidget()
        if isinstance(focus_widget, QLineEdit):
            return super().eventFilter(watched, event)

        if key not in (Qt.Key.Key_Space, Qt.Key.Key_I, Qt.Key.Key_O):
            return super().eventFilter(watched, event)

        if event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        ):
            return super().eventFilter(watched, event)

        if event.isAutoRepeat():
            return True

        if key == Qt.Key.Key_Space:
            self.toggle_play_pause()
        elif key == Qt.Key.Key_I:
            self.set_in_to_playhead()
        else:
            self.set_out_to_playhead()
        return True

    def _position_success_overlay(self):
        if self.centralWidget() is None:
            return
        self.success_overlay.setGeometry(self.centralWidget().rect())

    def _build_menu(self):
        tools_menu = self.menuBar().addMenu("Tools")

        configure_action = QAction("Configure ffmpeg / ffprobe...", self)
        configure_action.triggered.connect(self.configure_tools)
        tools_menu.addAction(configure_action)

        redetect_action = QAction("Redetect Clip FPS", self)
        redetect_action.triggered.connect(self.detect_fps)
        tools_menu.addAction(redetect_action)

        view_log_action = QAction("View Log", self)
        view_log_action.triggered.connect(self.view_log)
        tools_menu.addAction(view_log_action)

    def view_log(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Operation Log")
        dialog.resize(760, 420)

        layout = QVBoxLayout(dialog)
        log_view = QLabel("\n".join(self.log_lines) if self.log_lines else "No log entries yet.")
        log_view.setWordWrap(True)
        log_view.setStyleSheet("color: #dce7f0; font-size: 12px;")

        wrapper = QWidget()
        wrapper_layout = QVBoxLayout(wrapper)
        wrapper_layout.setContentsMargins(8, 8, 8, 8)
        wrapper_layout.addWidget(log_view)
        wrapper.setStyleSheet("background-color: #0b1117; border: 1px solid #284056;")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)

        layout.addWidget(wrapper)
        layout.addWidget(buttons)
        dialog.exec()

    def browse_exe(self, line_edit: QLineEdit):
        path, _ = QFileDialog.getOpenFileName(self, "Select executable")
        if path:
            line_edit.setText(path)

    def configure_tools(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Tool Paths")

        layout = QGridLayout(dialog)

        ffmpeg_edit = QLineEdit(self.ffmpeg_path)
        ffprobe_edit = QLineEdit(self.ffprobe_path)

        ffmpeg_browse = QPushButton("Browse")
        ffmpeg_browse.clicked.connect(lambda: self.browse_exe(ffmpeg_edit))

        ffprobe_browse = QPushButton("Browse")
        ffprobe_browse.clicked.connect(lambda: self.browse_exe(ffprobe_edit))

        layout.addWidget(QLabel("ffmpeg path:"), 0, 0)
        layout.addWidget(ffmpeg_edit, 0, 1)
        layout.addWidget(ffmpeg_browse, 0, 2)
        layout.addWidget(QLabel("ffprobe path:"), 1, 0)
        layout.addWidget(ffprobe_edit, 1, 1)
        layout.addWidget(ffprobe_browse, 1, 2)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons, 2, 0, 1, 3)

        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.ffmpeg_path = ffmpeg_edit.text().strip() or self.ffmpeg_path
            self.ffprobe_path = ffprobe_edit.text().strip() or self.ffprobe_path
            self.append_log("Tool paths updated.")
            self.detect_fps()

    def select_clip(self):
        if not self._last_media_dir:
            import os
            self._last_media_dir = os.path.join(os.path.expanduser("~"), "Downloads")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select clip",
            self._last_media_dir,
            "Video Files (*.mp4 *.mov *.mxf *.mkv *.avi *.mpg *.mpeg *.mts *.m2ts *.wmv *.webm);;All Files (*.*)",
        )
        if path:
            import os
            self._last_media_dir = os.path.dirname(path)
            self.set_clip(path)

    def set_clip(self, path: str):
        self.selection_frame_request_id += 1
        self.selection_frame_timer.stop()
        self.selection_frame_pending = False
        self.selection_still_source = QPixmap()
        self.clip_path = path
        self.clip_path_label.setText(path)
        self.selection_surface_stack.setCurrentWidget(self.selection_still_preview)
        self.selection_still_preview.setText("No Preview")
        self.selection_still_preview.setPixmap(QPixmap())
        self.selection_player.setSource(QUrl.fromLocalFile(path))
        self.selection_player.setPosition(0)
        self.append_log(f"Clip selected: {path}")
        self.detect_fps()

    def _frame_to_player_ms(self, frame_value: int) -> int:
        if not self.clip_fps:
            return 0
        return int((frame_value / max(0.001, self.clip_fps)) * 1000)

    def _sync_selection_player_to_frame(self, frame_value: int):
        if not self.clip_path or not self.clip_fps:
            return
        if self.selection_player.source().isEmpty():
            self.selection_player.setSource(QUrl.fromLocalFile(self.clip_path))
        bounded_frame = max(self.range_slider.lowValue(), min(self.range_slider.highValue(), int(frame_value)))
        self.range_slider.setPlayheadValue(bounded_frame)
        target_ms = self._frame_to_player_ms(bounded_frame)
        self.selection_player.setPosition(target_ms)
        self._schedule_selection_frame_refresh()
        self._refresh_fullscreen_scrub()

    def _sync_selection_player_to_playhead(self):
        self._sync_selection_player_to_frame(self.range_slider.playheadValue())

    def _show_selection_video(self):
        self.selection_surface_stack.setCurrentWidget(self.selection_video)

    def _show_selection_still(self):
        self.selection_surface_stack.setCurrentWidget(self.selection_still_preview)

    def _schedule_selection_frame_refresh(self):
        if not self.clip_path or not self.clip_fps:
            return
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        self._show_selection_still()
        self.selection_frame_timer.start()

    def _request_selection_frame_now(self):
        if not self.clip_path or not self.clip_fps:
            return
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return

        if self.selection_frame_worker is not None and self.selection_frame_worker.isRunning():
            self.selection_frame_pending = True
            return

        frame_value = self.range_slider.playheadValue()
        seconds = frame_value / max(0.001, self.clip_fps)
        self.selection_frame_request_id += 1
        worker = StillFrameWorker(
            request_id=self.selection_frame_request_id,
            frame_value=frame_value,
            ffmpeg_path=self.ffmpeg_path,
            input_path=self.clip_path,
            seconds=seconds,
        )
        worker.done.connect(self._on_selection_frame_ready)
        self.selection_frame_worker = worker
        worker.start()

    def _on_selection_frame_ready(self, request_id: int, frame_value: int, frame_png: bytes, error_text: str):
        if request_id != self.selection_frame_request_id:
            if self.selection_frame_worker is self.sender():
                self.selection_frame_worker = None
            return

        self.selection_frame_worker = None
        if error_text:
            self.append_log(f"Selection frame preview error: {error_text}")
            return

        self._apply_selection_frame_image(frame_png)

        if self.selection_frame_pending:
            self.selection_frame_pending = False
            self._request_selection_frame_now()

    def _apply_selection_frame_image(self, data: bytes):
        if not data:
            self.selection_still_source = QPixmap()
            self.selection_still_preview.setText("No Preview")
            self.selection_still_preview.setPixmap(QPixmap())
            return

        pix = QPixmap()
        if not pix.loadFromData(data):
            self.selection_still_source = QPixmap()
            self.selection_still_preview.setText("No Preview")
            self.selection_still_preview.setPixmap(QPixmap())
            return

        self.selection_still_source = pix
        scaled = pix.scaled(
            self.selection_still_preview.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.selection_still_preview.setText("")
        self.selection_still_preview.setPixmap(scaled)

    def _update_playhead_from_player_position(self):
        if not self.clip_fps:
            return
        playhead_frame = int(round((self.selection_player.position() / 1000.0) * self.clip_fps))
        bounded_frame = max(self.range_slider.lowValue(), min(self.range_slider.highValue(), playhead_frame))
        self.range_slider.setPlayheadValue(bounded_frame)
        self._refresh_fullscreen_scrub()

    def play_selection_preview(self):
        current = self._current_preview_seconds()
        if current is None or not self.clip_path:
            self.append_log("Selection preview unavailable. Select clip and valid time range first.")
            return

        start_frame = self.range_slider.lowValue()
        end_frame = self.range_slider.highValue()
        current_frame = self.range_slider.playheadValue()
        if current_frame >= end_frame:
            current_frame = start_frame
        current_frame = max(start_frame, min(end_frame, current_frame))

        self.selection_stop_ms = self._frame_to_player_ms(end_frame)
        if self.selection_player.source().isEmpty():
            self.selection_player.setSource(QUrl.fromLocalFile(self.clip_path))
        self.selection_frame_timer.stop()
        self._show_selection_video()
        self.range_slider.setPlayheadValue(current_frame)
        self.selection_player.setPosition(self._frame_to_player_ms(current_frame))
        self.selection_player.play()
        self.selection_stop_timer.start()
        self.append_log("Playing preview from playhead.")

    def stop_selection_preview(self):
        self.selection_stop_timer.stop()
        self.selection_player.pause()
        self._schedule_selection_frame_refresh()

    def _on_selection_playback_tick(self):
        if self.selection_stop_ms < 0:
            return
        self._update_playhead_from_player_position()
        if self.selection_player.position() >= self.selection_stop_ms:
            self.selection_stop_timer.stop()
            self.selection_player.pause()
            self._sync_selection_player_to_frame(self.range_slider.highValue())

    def _current_trim_duration_seconds(self) -> float | None:
        if not self.clip_fps:
            return None
        current = self._current_preview_seconds()
        if current is None:
            return None
        start_seconds, end_seconds = current
        frame_duration = 1.0 / self.clip_fps
        return max(0.0, (end_seconds - start_seconds) + frame_duration)

    def _update_duration_labels(self):
        original_text = safe_duration_to_timecode_display(self.clip_duration_seconds, self.clip_fps)
        trimmed_text = safe_duration_to_timecode_display(self._current_trim_duration_seconds(), self.clip_fps)
        self.original_duration_label.setText(f"Original Clip Time: {original_text}")
        self.trimmed_duration_label.setText(f"Trimmed Clip Time: {trimmed_text}")
        self._refresh_fullscreen_scrub()

    def _refresh_fullscreen_scrub(self):
        if not hasattr(self, "fullscreen_scrub_slider"):
            return

        self.syncing_fullscreen_scrub = True
        if self.clip_fps and self.range_slider.maximum() > 0:
            low = self.range_slider.lowValue()
            high = self.range_slider.highValue()
            playhead = self.range_slider.playheadValue()
            self.fullscreen_scrub_slider.setEnabled(high > low)
            self.fullscreen_scrub_slider.setRange(low, high)
            self.fullscreen_scrub_slider.setValue(playhead)
            current_text = frames_to_timecode_text(playhead, self.clip_fps)
            end_text = frames_to_timecode_text(high, self.clip_fps)
            self.fullscreen_time_label.setText(f"{current_text} / {end_text}")
        else:
            self.fullscreen_scrub_slider.setEnabled(False)
            self.fullscreen_scrub_slider.setRange(0, 0)
            self.fullscreen_time_label.setText("--:--:--:--")
        self.syncing_fullscreen_scrub = False

    def _on_fullscreen_scrub_changed(self, value: int):
        if self.syncing_fullscreen_scrub:
            return
        self._sync_selection_player_to_frame(value)

    def _on_selection_playback_state_changed(self, state):
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.play_pause_button.setToolTip("Pause")
            self._show_selection_video()
        else:
            self.play_pause_button.setToolTip("Play")
            self._schedule_selection_frame_refresh()
        self._refresh_transport_icons()

    def _refresh_transport_icons(self):
        self.jump_start_button.setIcon(self._accent_icon(QStyle.StandardPixmap.SP_MediaSkipBackward))
        self.jump_start_button.setText("")
        self.jump_end_button.setIcon(self._accent_icon(QStyle.StandardPixmap.SP_MediaSkipForward))
        self.jump_end_button.setText("")

        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            icon = self._accent_icon(QStyle.StandardPixmap.SP_MediaPause)
            fullscreen_play_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPause)
            fullscreen_tooltip = "Pause"
        else:
            icon = self._accent_icon(QStyle.StandardPixmap.SP_MediaPlay)
            fullscreen_play_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay)
            fullscreen_tooltip = "Play"
        self.play_pause_button.setIcon(icon)
        self.play_pause_button.setText("")

        if hasattr(self, "fullscreen_play_pause_button"):
            self.fullscreen_jump_start_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MediaSkipBackward))
            self.fullscreen_jump_start_button.setText("")
            self.fullscreen_jump_end_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MediaSkipForward))
            self.fullscreen_jump_end_button.setText("")
            self.fullscreen_play_pause_button.setIcon(fullscreen_play_icon)
            self.fullscreen_play_pause_button.setToolTip(fullscreen_tooltip)
            self.fullscreen_play_pause_button.setText("")

    def toggle_play_pause(self):
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.stop_selection_preview()
        else:
            self.play_selection_preview()

    def jump_to_selection_start(self):
        current = self._current_preview_seconds()
        if current is None or not self.clip_path:
            return
        self._sync_selection_player_to_frame(self.range_slider.lowValue())

    def jump_to_selection_end(self):
        current = self._current_preview_seconds()
        if current is None or not self.clip_path:
            return
        self._sync_selection_player_to_frame(self.range_slider.highValue())

    def _on_selection_position_changed(self, position_ms: int):
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._update_playhead_from_player_position()

    def _on_volume_changed(self, value: int):
        if not self.syncing_volume_controls:
            self.syncing_volume_controls = True
            for slider in (self.volume_slider, self.fullscreen_volume_slider):
                if slider is not self.sender() and slider.value() != value:
                    slider.setValue(value)
            self.syncing_volume_controls = False

        self.selection_audio.setVolume(max(0.0, min(1.0, value / 100.0)))
        if value > 0 and self.selection_audio.isMuted():
            self.selection_audio.setMuted(False)
        self._refresh_mute_button_icon()

    def toggle_mute(self):
        muted = not self.selection_audio.isMuted()
        self.selection_audio.setMuted(muted)
        self._refresh_mute_button_icon()

    def _refresh_mute_button_icon(self):
        if self.selection_audio.isMuted():
            icon = self._accent_icon(QStyle.StandardPixmap.SP_MediaVolumeMuted)
            fullscreen_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MediaVolumeMuted)
            self.mute_button.setToolTip("Unmute")
            fullscreen_tooltip = "Unmute"
        else:
            icon = self._accent_icon(QStyle.StandardPixmap.SP_MediaVolume)
            fullscreen_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MediaVolume)
            self.mute_button.setToolTip("Mute")
            fullscreen_tooltip = "Mute"
        self.mute_button.setIcon(icon)
        self.mute_button.setText("")
        if hasattr(self, "fullscreen_mute_button"):
            self.fullscreen_mute_button.setIcon(fullscreen_icon)
            self.fullscreen_mute_button.setToolTip(fullscreen_tooltip)
            self.fullscreen_mute_button.setText("")

    def toggle_selection_fullscreen(self):
        if self.selection_fullscreen_dialog is not None:
            self._exit_selection_fullscreen()
        else:
            self._enter_selection_fullscreen()

    def _enter_selection_fullscreen(self):
        if self.selection_fullscreen_dialog is not None:
            return

        dialog = QDialog(self)
        dialog.setObjectName("fullscreenPreviewDialog")
        dialog.setWindowTitle("Selection Preview")
        dialog.setModal(False)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        self.selection_preview_layout.removeWidget(self.selection_surface)
        layout.addWidget(self.selection_surface, 1)
        layout.addWidget(self.fullscreen_controls)
        self.fullscreen_controls.show()

        self.selection_fullscreen_dialog = dialog
        dialog.finished.connect(self._restore_selection_preview_from_fullscreen)
        dialog.showFullScreen()
        self._refresh_fullscreen_button_icon()
        self._refresh_transport_icons()
        self._refresh_mute_button_icon()
        self._refresh_fullscreen_scrub()
        self._refresh_preview_pixmaps()

    def _exit_selection_fullscreen(self):
        if self.selection_fullscreen_dialog is None:
            return
        self.selection_fullscreen_dialog.close()

    def _restore_selection_preview_from_fullscreen(self):
        dialog = self.selection_fullscreen_dialog
        if dialog is None:
            return

        dialog_layout = dialog.layout()
        if dialog_layout is not None:
            dialog_layout.removeWidget(self.selection_surface)
            dialog_layout.removeWidget(self.fullscreen_controls)

        self.selection_preview_layout.insertWidget(1, self.selection_surface, 1)
        self.fullscreen_controls.hide()
        self.fullscreen_controls.setParent(self)
        self.selection_fullscreen_dialog = None
        self._refresh_fullscreen_button_icon()
        self._refresh_transport_icons()
        self._refresh_mute_button_icon()
        self._refresh_fullscreen_scrub()
        self._refresh_preview_pixmaps()
        dialog.deleteLater()

    def _refresh_fullscreen_button_icon(self):
        if self.selection_fullscreen_dialog is not None:
            icon = self._fullscreen_icon(is_exit=True)
            self.fullscreen_button.setToolTip("Exit Fullscreen (Esc)")
        else:
            icon = self._fullscreen_icon(is_exit=False)
            self.fullscreen_button.setToolTip("Fullscreen")
        self.fullscreen_button.setIcon(icon)
        self.fullscreen_button.setText("")
        if hasattr(self, "fullscreen_exit_button"):
            self.fullscreen_exit_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_TitleBarNormalButton))
            self.fullscreen_exit_button.setText("")

    def _fullscreen_icon(self, is_exit: bool) -> QIcon:
        pix = QPixmap(20, 20)
        pix.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        pen = QPen(QColor("#7DAED3"))
        pen.setWidth(2)
        painter.setPen(pen)

        if is_exit:
            # Restore icon: overlapping rectangles.
            painter.drawRect(5, 7, 8, 8)
            painter.drawRect(7, 5, 8, 8)
        else:
            # Fullscreen icon: four outward corner brackets.
            painter.drawLine(4, 8, 4, 4)
            painter.drawLine(4, 4, 8, 4)

            painter.drawLine(12, 4, 16, 4)
            painter.drawLine(16, 4, 16, 8)

            painter.drawLine(4, 12, 4, 16)
            painter.drawLine(4, 16, 8, 16)

            painter.drawLine(16, 12, 16, 16)
            painter.drawLine(12, 16, 16, 16)

        painter.end()
        return QIcon(pix)

    def _accent_icon(self, standard_pixmap: QStyle.StandardPixmap) -> QIcon:
        base_icon = self.style().standardIcon(standard_pixmap)
        source = base_icon.pixmap(20, 20)
        if source.isNull():
            return base_icon

        tinted = QPixmap(source.size())
        tinted.fill(Qt.GlobalColor.transparent)

        painter = QPainter(tinted)
        painter.drawPixmap(0, 0, source)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(tinted.rect(), QColor("#7DAED3"))
        painter.end()
        return QIcon(tinted)

    def _set_activity(self, is_loading: bool, message: str = ""):
        self.loading_row.setVisible(is_loading)
        if is_loading and message:
            self.loading_label.setText(message)

        self.drop_select_button.setEnabled(not is_loading)
        self.clear_file_button.setEnabled(not is_loading)
        self.reset_time_button.setEnabled(not is_loading)
        self.start_tc_edit.setEnabled(not is_loading)
        self.end_tc_edit.setEnabled(not is_loading)
        self.start_frame_minus_button.setEnabled(not is_loading)
        self.start_frame_plus_button.setEnabled(not is_loading)
        self.end_frame_minus_button.setEnabled(not is_loading)
        self.end_frame_plus_button.setEnabled(not is_loading)
        self.jump_start_button.setEnabled(not is_loading)
        self.play_pause_button.setEnabled(not is_loading)
        self.jump_end_button.setEnabled(not is_loading)
        self.mute_button.setEnabled(not is_loading)
        self.volume_slider.setEnabled(not is_loading)
        self.fullscreen_button.setEnabled(not is_loading)
        self.range_slider.setEnabled((not is_loading) and self.range_slider.maximum() > 0)
        self.overwrite_button.setEnabled(not is_loading)
        self.save_as_button.setEnabled(not is_loading)

    def _nudge_start_frame(self, delta: int):
        self._nudge_frame_bound(delta, is_start=True)

    def _nudge_end_frame(self, delta: int):
        self._nudge_frame_bound(delta, is_start=False)

    def set_in_to_playhead(self):
        self._set_range_bound_to_playhead(is_start=True)

    def set_out_to_playhead(self):
        self._set_range_bound_to_playhead(is_start=False)

    def _set_range_bound_to_playhead(self, is_start: bool):
        if not self.clip_fps or self.range_slider.maximum() <= 0:
            return

        playhead_frame = self.range_slider.playheadValue()
        start_value = self.range_slider.lowValue()
        end_value = self.range_slider.highValue()

        if is_start:
            start_value = min(playhead_frame, end_value)
        else:
            end_value = max(playhead_frame, start_value)

        self.syncing_slider_timecode = True
        self.range_slider.setValues(start_value, end_value)
        self.start_tc_edit.setText(frames_to_timecode_text(start_value, self.clip_fps))
        self.end_tc_edit.setText(frames_to_timecode_text(end_value, self.clip_fps))
        self.syncing_slider_timecode = False
        self._schedule_preview_refresh()
        self._update_duration_labels()
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.selection_stop_ms = self._frame_to_player_ms(self.range_slider.highValue())
        self._sync_selection_player_to_playhead()
        self.append_log(f"Set {'IN' if is_start else 'OUT'} point to playhead.")

    def _nudge_frame_bound(self, delta: int, is_start: bool):
        if not self.clip_fps or self.range_slider.maximum() < 0:
            return

        max_frame = self.range_slider.maximum()
        start_value = self.range_slider.lowValue()
        end_value = self.range_slider.highValue()

        if is_start:
            start_value = max(0, min(max_frame, start_value + delta))
            if start_value > end_value:
                end_value = start_value
        else:
            end_value = max(0, min(max_frame, end_value + delta))
            if end_value < start_value:
                start_value = end_value

        self.syncing_slider_timecode = True
        self.range_slider.setValues(start_value, end_value)
        self.start_tc_edit.setText(frames_to_timecode_text(start_value, self.clip_fps))
        self.end_tc_edit.setText(frames_to_timecode_text(end_value, self.clip_fps))
        self.syncing_slider_timecode = False
        self._schedule_preview_refresh()
        self._update_duration_labels()
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.selection_stop_ms = self._frame_to_player_ms(self.range_slider.highValue())

    def _arm_overwrite_confirmation(self):
        self.overwrite_confirm_armed = True
        self.overwrite_button.setProperty("confirm", "true")
        self.overwrite_button.setText("Confirm\nOverwrite")
        self.overwrite_button.style().unpolish(self.overwrite_button)
        self.overwrite_button.style().polish(self.overwrite_button)
        QTimer.singleShot(4000, self._reset_overwrite_confirmation)

    def _reset_overwrite_confirmation(self):
        if not self.overwrite_confirm_armed:
            return
        self.overwrite_confirm_armed = False
        self.overwrite_button.setProperty("confirm", "false")
        self.overwrite_button.setText("Overwrite (Save)")
        self.overwrite_button.style().unpolish(self.overwrite_button)
        self.overwrite_button.style().polish(self.overwrite_button)

    def _show_success_overlay(self):
        self.selection_video_was_visible = self.selection_video.isVisible()
        if self.selection_video_was_visible:
            self.selection_video.hide()
        self._position_success_overlay()
        self.success_overlay.show()
        self.success_overlay.raise_()

    def _hide_success_overlay(self):
        self.success_overlay.hide()
        if self.selection_video_was_visible:
            self.selection_video.show()

    def _start_post_save_countdown(self):
        self.post_save_seconds_remaining = 5
        self._update_post_save_subtext()
        self._show_success_overlay()
        self.post_save_countdown_timer.start()

    def _update_post_save_subtext(self):
        self.success_overlay_subtext.setText(
            f"Autoclear selected file. {self.post_save_seconds_remaining}s (Click to keep)"
        )

    def _on_post_save_countdown_tick(self):
        self.post_save_seconds_remaining -= 1
        if self.post_save_seconds_remaining <= 0:
            self.post_save_countdown_timer.stop()
            self._hide_success_overlay()
            self.append_log("Auto-clearing selected media after save.")
            self.clear_file()
            return

        self._update_post_save_subtext()

    def _on_success_overlay_clicked(self, event):
        if self.post_save_countdown_timer.isActive():
            self.post_save_countdown_timer.stop()
            self._hide_success_overlay()
            self.append_log("Auto-clear countdown dismissed. Selected media kept.")
            return

        self._hide_success_overlay()

    def _start_metadata_load(self):
        if not self.clip_path:
            return

        self._set_activity(True, "Analyzing media...")
        self.append_log("Analyzing clip metadata...")

        worker = MetadataWorker(self.ffprobe_path, self.clip_path)
        worker.done.connect(self._on_metadata_loaded)
        self.metadata_worker = worker
        worker.start()

    def _on_metadata_loaded(
        self,
        input_path: str,
        fps: object,
        duration_seconds: object,
        aspect_ratio: object,
        error_text: str,
    ):
        if input_path != self.clip_path:
            return

        self._set_activity(False)

        if error_text:
            self.clip_fps = None
            self.clip_duration_seconds = None
            self.preview_aspect_ratio = 16 / 9
            self.clip_time_label.setText("Clip Time: --:--:--")
            self.append_log(f"Metadata read error: {error_text}")
            self._update_duration_labels()
            return

        if fps:
            self.clip_fps = float(fps)
            self.append_log(f"Detected FPS: {self.clip_fps:.3f}")
        else:
            self.clip_fps = None
            self.append_log("Could not detect FPS via ffprobe. Check Tools > Configure ffmpeg / ffprobe...")

        if duration_seconds:
            self.clip_duration_seconds = float(duration_seconds)
            self.clip_time_label.setText(f"Clip Time: {duration_to_display(self.clip_duration_seconds)}")
            if self.clip_fps:
                self.end_tc_edit.setText(duration_to_inclusive_end_timecode(self.clip_duration_seconds, self.clip_fps))
        else:
            self.clip_duration_seconds = None
            self.clip_time_label.setText("Clip Time: --:--:--")

        if aspect_ratio and float(aspect_ratio) > 0:
            self.preview_aspect_ratio = float(aspect_ratio)
        else:
            self.preview_aspect_ratio = 16 / 9
        self._refresh_preview_pixmaps()

        self._configure_sliders_from_metadata()
        self._update_duration_labels()
        self._schedule_preview_refresh()

    def _configure_sliders_from_metadata(self):
        if not self.clip_fps or not self.clip_duration_seconds:
            self.range_slider.setFps(None)
            self.range_slider.setRange(0, 0)
            self.range_slider.setValues(0, 0)
            self.range_slider.setPlayheadValue(0)
            self.range_slider.setEnabled(False)
            return

        total_frames = max(1, math.floor(self.clip_duration_seconds * self.clip_fps + 1e-6))
        max_frame = total_frames - 1

        self.syncing_slider_timecode = True
        self.range_slider.setFps(self.clip_fps)
        self.range_slider.setRange(0, max_frame)
        self.range_slider.setValues(0, max_frame)
        self.range_slider.setPlayheadValue(0)
        self.range_slider.setTickStepFrames(self._timeline_tick_step_frames(max_frame))
        self.syncing_slider_timecode = False

        self.range_slider.setEnabled(True)
        self._sync_selection_player_to_playhead()

    def _timecode_text_to_frame(self, value: str) -> int:
        if not self.clip_fps:
            return 0
        tc = parse_timecode_text(value)
        seconds = timecode_to_seconds(tc, self.clip_fps)
        return max(0, int(round(seconds * self.clip_fps)))

    def _on_range_slider_changed(self, low: int, high: int):
        if self.syncing_slider_timecode or not self.clip_fps:
            return

        self.syncing_slider_timecode = True
        self.start_tc_edit.setText(frames_to_timecode_text(low, self.clip_fps))
        self.end_tc_edit.setText(frames_to_timecode_text(high, self.clip_fps))
        self.syncing_slider_timecode = False
        self._schedule_preview_refresh()
        self._update_duration_labels()
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.selection_stop_ms = self._frame_to_player_ms(high)

    def _on_timeline_playhead_moved(self, frame_value: int):
        self._sync_selection_player_to_frame(frame_value)

    def _sync_sliders_from_timecodes(self):
        if self.syncing_slider_timecode or not self.clip_fps or self.range_slider.maximum() <= 0:
            return

        max_frame = self.range_slider.maximum()

        try:
            start_frame = min(max_frame, self._timecode_text_to_frame(self.start_tc_edit.text()))
            end_frame = min(max_frame, self._timecode_text_to_frame(self.end_tc_edit.text()))
        except Exception:
            return

        if start_frame > end_frame:
            end_frame = start_frame

        self.syncing_slider_timecode = True
        self.range_slider.setValues(start_frame, end_frame)
        self.start_tc_edit.setText(frames_to_timecode_text(start_frame, self.clip_fps))
        self.end_tc_edit.setText(frames_to_timecode_text(end_frame, self.clip_fps))
        self.syncing_slider_timecode = False
        self._schedule_preview_refresh()
        self._update_duration_labels()
        if self.selection_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.selection_stop_ms = self._frame_to_player_ms(self.range_slider.highValue())

    def _timeline_tick_step_frames(self, max_frame: int) -> int:
        if not self.clip_fps or max_frame <= 0:
            return 0
        total_seconds = max_frame / self.clip_fps
        target_marks = 8
        raw_step_seconds = max(1.0, total_seconds / target_marks)
        magnitude = 10 ** math.floor(math.log10(raw_step_seconds))
        for mult in (1, 2, 5, 10):
            step = magnitude * mult
            if step >= raw_step_seconds:
                return max(1, int(round(step * self.clip_fps)))
        return max(1, int(round(raw_step_seconds * self.clip_fps)))

    def _schedule_preview_refresh(self):
        if not self.clip_path or not self.clip_fps:
            return
        self.preview_timer.start()

    def _current_preview_seconds(self) -> tuple[float, float] | None:
        if not self.clip_fps:
            return None
        try:
            start_seconds = timecode_to_seconds(parse_timecode_text(self.start_tc_edit.text()), self.clip_fps)
            end_seconds = timecode_to_seconds(parse_timecode_text(self.end_tc_edit.text()), self.clip_fps)
        except Exception:
            return None

        if end_seconds < start_seconds:
            end_seconds = start_seconds
        return start_seconds, end_seconds

    def _request_preview_now(self):
        current = self._current_preview_seconds()
        if current is None or not self.clip_path:
            return

        if self.preview_worker is not None and self.preview_worker.isRunning():
            self.preview_pending = True
            return

        start_seconds, end_seconds = current
        self.preview_request_id += 1
        worker = PreviewWorker(
            request_id=self.preview_request_id,
            ffmpeg_path=self.ffmpeg_path,
            input_path=self.clip_path,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
        )
        worker.done.connect(self._on_preview_ready)
        self.preview_worker = worker
        worker.start()

    def _apply_preview_image(self, label: QLabel, data: bytes):
        if not data:
            if label is self.start_preview:
                self.start_preview_source = QPixmap()
            elif label is self.end_preview:
                self.end_preview_source = QPixmap()
            label.setText("No Preview")
            label.setPixmap(QPixmap())
            return

        pix = QPixmap()
        if not pix.loadFromData(data):
            if label is self.start_preview:
                self.start_preview_source = QPixmap()
            elif label is self.end_preview:
                self.end_preview_source = QPixmap()
            label.setText("No Preview")
            label.setPixmap(QPixmap())
            return

        if label is self.start_preview:
            self.start_preview_source = pix
        elif label is self.end_preview:
            self.end_preview_source = pix
        scaled = pix.scaled(label.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        label.setText("")
        label.setPixmap(scaled)

    def _refresh_preview_pixmaps(self):
        self._rescale_preview_label(self.start_preview, self.start_preview_source)
        self._rescale_preview_label(self.end_preview, self.end_preview_source)
        self._rescale_preview_label(self.selection_still_preview, self.selection_still_source)

    def _rescale_preview_label(self, label: QLabel, source_pixmap: QPixmap):
        if source_pixmap.isNull() or label.width() <= 0 or label.height() <= 0:
            return
        scaled = source_pixmap.scaled(
            label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        label.setPixmap(scaled)

    def _on_preview_ready(self, request_id: int, start_png: bytes, end_png: bytes, error_text: str):
        if request_id != self.preview_request_id:
            return

        self.preview_worker = None
        if error_text:
            self.append_log(f"Preview update error: {error_text}")
            return

        self._apply_preview_image(self.start_preview, start_png)
        self._apply_preview_image(self.end_preview, end_png)

        if self.preview_pending:
            self.preview_pending = False
            self._request_preview_now()

    def clear_file(self):
        if self.post_save_countdown_timer.isActive():
            self.post_save_countdown_timer.stop()
            self._hide_success_overlay()
        self.selection_frame_request_id += 1
        self.selection_frame_timer.stop()
        self.selection_frame_pending = False
        self.stop_selection_preview()
        self.selection_frame_request_id += 1
        self.selection_frame_timer.stop()
        self.selection_frame_pending = False
        self._exit_selection_fullscreen()
        self.selection_player.setSource(QUrl())
        self.selection_stop_ms = -1
        self.play_pause_button.setToolTip("Play")
        self._refresh_transport_icons()
        self._reset_overwrite_confirmation()
        self.clip_path = ""
        self.clip_fps = None
        self.clip_duration_seconds = None
        self.clip_path_label.setText("No clip selected")
        self.clip_time_label.setText("Clip Time: --:--:--")
        self.start_tc_edit.setText("00:00:00:00")
        self.end_tc_edit.setText("00:00:00:00")
        self.start_preview.setText("No Preview")
        self.start_preview_source = QPixmap()
        self.start_preview.setPixmap(QPixmap())
        self.end_preview.setText("No Preview")
        self.end_preview_source = QPixmap()
        self.end_preview.setPixmap(QPixmap())
        self.selection_still_preview.setText("No Preview")
        self.selection_still_source = QPixmap()
        self.selection_still_preview.setPixmap(QPixmap())
        self._show_selection_still()
        self.preview_aspect_ratio = 16 / 9
        self.range_slider.setFps(None)
        self.range_slider.setRange(0, 0)
        self.range_slider.setValues(0, 0)
        self.range_slider.setPlayheadValue(0)
        self._set_activity(False)
        self._update_duration_labels()
        self.append_log("Clip cleared.")

    def reset_time_fields(self):
        if self.clip_duration_seconds and self.clip_fps:
            end_text = duration_to_inclusive_end_timecode(self.clip_duration_seconds, self.clip_fps)
            self.syncing_slider_timecode = True
            self.start_tc_edit.setText("00:00:00:00")
            self.end_tc_edit.setText(end_text)
            self.range_slider.setValues(self.range_slider.minimum(), self.range_slider.maximum())
            self.range_slider.setPlayheadValue(self.range_slider.minimum())
            self.syncing_slider_timecode = False
            self._sync_selection_player_to_playhead()
            self._update_duration_labels()
            self.append_log("Time fields reset to full clip range.")
        else:
            self.syncing_slider_timecode = True
            self.start_tc_edit.setText("00:00:00:00")
            self.end_tc_edit.setText("00:00:00:00")
            self.range_slider.setRange(0, 0)
            self.range_slider.setValues(0, 0)
            self.range_slider.setPlayheadValue(0)
            self.syncing_slider_timecode = False
            self._update_duration_labels()
            self.append_log("Time fields reset.")

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile() and self._looks_like_video(url.toLocalFile()):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent):
        if not event.mimeData().hasUrls():
            return
        for url in event.mimeData().urls():
            if url.isLocalFile() and self._looks_like_video(url.toLocalFile()):
                self.set_clip(url.toLocalFile())
                event.acceptProposedAction()
                return
        self.append_log("Dropped file is not a recognized video extension.")

    def _looks_like_video(self, path: str) -> bool:
        return os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS

    def detect_fps(self):
        if not self.clip_path:
            return

        self._start_metadata_load()

    def _validate(self) -> tuple[float, float]:
        if not self.clip_path:
            raise ValueError("Please select a clip first.")

        ffmpeg_path = self.ffmpeg_path.strip()
        if not ffmpeg_path:
            raise ValueError("Please provide ffmpeg path or command name.")

        try:
            probe_result = subprocess.run(
                [ffmpeg_path, "-version"],
                capture_output=True,
                text=True,
                check=False,
                **subprocess_hidden_kwargs(),
            )
        except Exception as exc:
            raise ValueError(f"Could not execute ffmpeg at '{ffmpeg_path}': {exc}") from exc

        if probe_result.returncode != 0:
            raise ValueError(
                "ffmpeg is not available. Bundle ffmpeg.exe with the app or browse to its location."
            )

        if not self.clip_fps:
            raise ValueError("Clip FPS is not available. Use Tools > Configure ffmpeg / ffprobe... and reselect clip.")

        start = timecode_to_seconds(parse_timecode_text(self.start_tc_edit.text()), self.clip_fps)
        end = timecode_to_seconds(parse_timecode_text(self.end_tc_edit.text()), self.clip_fps)

        if end < start:
            raise ValueError("End timecode must be >= start timecode.")

        return start, end

    def _start_trim(self, output_path: str, overwrite_existing_file: bool):
        self.stop_selection_preview()
        start, end = self._validate()
        self._set_activity(True, "Saving clip...")

        worker = TrimWorker(
            ffmpeg_path=self.ffmpeg_path,
            input_path=self.clip_path,
            output_path=output_path,
            start_seconds=start,
            end_seconds_inclusive=end,
            fps=self.clip_fps,
            overwrite_existing_file=overwrite_existing_file,
        )
        worker.log.connect(self.append_log)
        worker.done.connect(self._on_trim_done)
        worker.failed.connect(self._on_trim_failed)
        self.worker = worker

        self.append_log("Starting trim...")
        worker.start()

    def overwrite_save(self):
        self.stop_selection_preview()
        if not self.clip_path:
            QMessageBox.warning(self, "No clip", "Select a clip first.")
            return

        if not self.overwrite_confirm_armed:
            self._arm_overwrite_confirmation()
            self.append_log("Click Overwrite again to confirm replacing original file.")
            return

        self._reset_overwrite_confirmation()
        self._start_trim(self.clip_path, overwrite_existing_file=True)

    def save_as(self):
        self.stop_selection_preview()
        self._reset_overwrite_confirmation()
        if not self.clip_path:
            QMessageBox.warning(self, "No clip", "Select a clip first.")
            return

        root, ext = os.path.splitext(self.clip_path)
        suggested = root + "_trimmed" + ext

        output_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save trimmed clip as",
            suggested,
            "All Files (*.*)",
        )

        if output_path:
            self._start_trim(output_path, overwrite_existing_file=True)

    def _on_trim_done(self, output_path: str):
        self._set_activity(False)
        self.append_log(f"Trim completed: {output_path}")
        self._start_post_save_countdown()

    def _on_trim_failed(self, message: str):
        self._set_activity(False)
        self.append_log("Trim failed:\n" + message)
        QMessageBox.critical(self, "Trim failed", message)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
