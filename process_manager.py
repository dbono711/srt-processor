import json
import os
import re
import subprocess
import threading
import time
from typing import Any, Dict, Optional


class ProcessManager:
    def __init__(self, logger) -> None:
        """
        Initialize the ProcessManager with a logger.

        Args:
            logger (logging.Logger): Logger instance for logging process events.
        """
        self.logger = logger
        self.process = None

    def check_if_running(self) -> bool:
        """
        Check if the process is currently running.

        Returns:
            bool: True if the process is running, False otherwise.
        """
        if self.process:
            return self.process.poll() is None

        return False

    def stop_process(self) -> None:
        """
        Stop the process if it is currently running.

        If the process is running, it will be terminated, and a log message will be recorded.

        Returns:
            None
        """
        if self.process and self.check_if_running():
            self.process.terminate()
            self.logger.info("Process terminated.")


class SrtProcessManager(ProcessManager):
    def __init__(self, logger) -> None:
        """
        Initialize the SrtProcessManager with a logger.

        Args:
            logger (logging.Logger): Logger instance for logging process events.
        """
        super().__init__(logger)
        self.connection_established = False
        self.session_end_ts: Optional[float] = None
        self.connected_host: Optional[str] = None
        self._probe_lock = threading.Lock()
        self._probe_key: Any = None
        self._probe_result: Optional[Dict[str, Any]] = None

    def start_process(
        self, version: str, mode: str, port: int, timeout: int, ip: str
    ) -> None:
        """
        Start the SRT process using the given parameters.

        Args:
            version (str): Version of the SRT tool to use.
            mode (str): The mode to use for the SRT connection (e.g., 'listener' or 'caller').
            port (int): The port number to connect to.
            timeout (int): The timeout for the connection in milliseconds.
            ip (str): The IP address to connect to.

        Returns:
            None
        """

        # Build SRT live transmit command with comprehensive statistics and logging
        # -fullstats: Enable full SRT statistics collection (all available metrics)
        # -statspf:csv: Output statistics in CSV format for easy parsing
        # -stats-report-frequency:100: Collect statistics every 100 packets for granular monitoring
        # -statsout: Write statistics to file instead of stdout
        # -loglevel:info: Set logging level to info for detailed connection information
        # -logfile: Write SRT logs to separate file for debugging
        # -to: Set timeout in seconds for connection/activity
        # srt://ip:port?mode=: SRT URI with connection mode (listener/caller)
        # file://con: Output received stream to stdout, redirected to file
        command = [
            f"srt-live-transmit-v{version}",
            "-fullstats",
            "-statspf:csv",
            "-stats-report-frequency:100",
            "-statsout:srt/received.ts.stats",
            "-loglevel:info",
            "-logfile:srt/received.ts.log",
            f"-to:{timeout}",
            f"srt://{ip}:{port}?mode={mode}",
            "file://con",
        ]
        self.logger.info(f"Starting process with '{command}'")
        with self._probe_lock:
            self._probe_key = None
            self._probe_result = None
        self.connection_established = False

        with open("srt/received.ts", "wb") as capture:
            self.process = subprocess.Popen(
                command, stdout=capture, stderr=subprocess.DEVNULL
            )
        self.session_end_ts = time.time() + timeout
        self.connected_host = None
        threading.Thread(target=self.monitor_connection_status).start()

    def end_session(self) -> None:
        """
        Stop the SRT process, if still running, and clear the session state.

        Returns:
            None
        """
        if self.check_if_running():
            self.stop_process()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

        self.connection_established = False
        self.session_end_ts = None

    def monitor_connection_status(self) -> None:
        """
        Monitor the status of the SRT connection by checking the size of the stats file.
        If the file is non-empty, the connection is considered established.

        Returns:
            None
        """
        time.sleep(1)
        while self.process.poll() is None:
            if os.stat("./srt/received.ts.stats").st_size != 0:
                self.connection_established = True
                self.connected_host = self.extract_connected_ip_port()
                break
            time.sleep(1)

    def extract_connected_ip_port(self) -> str:
        """
        Extract the connected IP address and port from the log file.

        Returns:
            str: The connected IP address and port in the format "IP:Port".
            Returns "error: unable to determine connected host" if not found.
        """
        pattern = r"(\d+\.\d+\.\d+\.\d+):(\d+)"

        with open("./srt/received.ts.log", "r") as log:
            log_content = log.read()
            match = re.search(pattern, log_content)

            if match:
                return f"{match.group(1)}:{match.group(2)}"
            else:
                return "error: unable to determine connected host"

    def get_connection_status(self) -> bool:
        """
        Get the current status of the SRT connection.

        Returns:
            bool: True if the connection is established, False otherwise.
        """
        return self.connection_established

    def get_session_remaining_seconds(self) -> Optional[float]:
        """
        Get the number of seconds remaining in the current SRT session countdown.

        Returns:
            Optional[float]: Seconds remaining, or None if no session has been started.
        """
        if self.session_end_ts is None:
            return None

        return self.session_end_ts - time.time()

    def probe_mpeg_ts(self) -> Optional[Dict[str, Any]]:
        """
        Get format and program details of the capture, running `ffprobe` only when needed.

        During a session, the first result that contains programs is reused until the
        session ends. Otherwise, a result is reused until the file changes, so the
        finished capture is probed once.

        Returns:
            Optional[Dict[str, Any]]: The `ffprobe` output, or None if the capture is
            missing, empty or not a valid MPEG-TS.
        """
        with self._probe_lock:
            running = self.check_if_running()
            try:
                stat = os.stat("srt/received.ts")
            except FileNotFoundError:
                return None

            if stat.st_size == 0:
                return None

            key = "live" if running else (stat.st_size, stat.st_mtime_ns)
            if key == self._probe_key:
                return self._probe_result

            result = self._run_ffprobe()
            if not running or (result and result.get("programs")):
                self._probe_key = key
                self._probe_result = result

            return result

    def _run_ffprobe(self) -> Optional[Dict[str, Any]]:
        """
        Run `ffprobe` on the capture.

        Returns:
            Optional[Dict[str, Any]]: The `ffprobe` output, or None if it failed or
            the capture is not a valid MPEG-TS.
        """
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_format",
                    "-show_programs",
                    "-of",
                    "json",
                    "srt/received.ts",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            output = json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            self.logger.error("ffprobe timed out.")
            return None
        except json.JSONDecodeError as e:
            self.logger.info(f"Failed to parse JSON output: {e}")
            return None

        if output.get("format", {}).get("format_name") != "mpegts":
            return None

        return output

    def capture_preview_frame(
        self, output_path: str = "srt/frame.jpg", seek_offset: float = 3.0
    ) -> Optional[str]:
        """
        Capture a recent frame from the in-progress MPEG-TS capture as a JPEG.

        Uses ffmpeg's `-sseof` to seek backward from end-of-file so it grabs a
        recent frame without decoding the whole (growing) file from the start
        on every call. A non-zero ffmpeg exit is expected/routine early in a
        session (the file is too short to seek `seek_offset` seconds into
        yet), so it's treated as a normal miss rather than an error.

        Args:
            output_path (str): Where to write the captured JPEG frame.
            seek_offset (float): Seconds to seek back from end-of-file.

        Returns:
            Optional[str]: output_path on success, None if no frame could be captured.
        """
        try:
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-sseof",
                    f"-{seek_offset}",
                    "-i",
                    "srt/received.ts",
                    "-update",
                    "1",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2",
                    output_path,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )

            if result.returncode != 0:
                self.logger.info(f"Frame capture skipped: {result.stderr.strip()}")
                return None

            if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
                self.logger.info("Frame capture produced no output file.")
                return None

            return output_path

        except subprocess.TimeoutExpired:
            self.logger.error("Frame capture timed out.")
            return None
        except FileNotFoundError:
            self.logger.error("ffmpeg command not found.")
            return None

    def add_network_emulation(self, intf: str, delay: int) -> None:
        """
        Adds network emulation to a specified network interface using the `tc` (traffic control) command.

        This method applies a network delay to the specified interface by running a shell command that
        uses `tc` to add a network emulation (netem) rule. The delay is applied in milliseconds. If an
        error occurs during the process, it is logged.

        Args:
            intf (str): The name of the network interface to which the network emulation will be applied.
            delay (int): The delay in milliseconds to be added to the network interface.

        Returns:
            None
        """
        try:
            subprocess.run(
                [
                    "sudo",
                    "tc",
                    "qdisc",
                    "add",
                    "dev",
                    f"{intf}",
                    "root",
                    "netem",
                    "delay",
                    f"{delay}ms",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True
            )
            self.logger.info(f"Network emulation added: {delay}ms delay on {intf}")
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Network emulation failed: {e.stderr}")
        except FileNotFoundError:
            self.logger.error("tc or sudo command not found")

    def clear_network_emulation(self, intf: str) -> None:
        """
        Removes network emulation from a specified network interface using the `tc` (traffic control) command.

        This method removes any network emulation rules (netem) applied to the specified interface by running
        a shell command that uses `tc`. If an error occurs during the process, it is logged.

        Args:
            intf (str): The name of the network interface from which the network emulation will be removed.

        Returns:
            None
        """
        try:
            subprocess.run(
                ["sudo", "tc", "qdisc", "del", "dev", f"{intf}", "root", "netem"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True
            )
            self.logger.info(f"Network emulation removed from {intf}")
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Failed to remove network emulation: {e.stderr}")
        except FileNotFoundError:
            self.logger.error("tc or sudo command not found")
