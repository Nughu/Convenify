"""Stream a cooperative child process and recover from a period without output.

The child must wait for START on stdin before doing work. This lets Windows
assign it to its own Job Object before it can launch Deno, FFmpeg or other
children. The desktop's enclosing Job Object still owns the entire run.
"""
import codecs
import ctypes
from datetime import datetime
import io
import math
import os
import signal
import subprocess
import sys
import threading
import time


TIMEOUT_EXIT_CODE = 124


class ProcessTree:
    def __init__(self):
        self.process = None
        self.handle = None
        if os.name != "nt":
            return
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits),
                ("IoInfo", ctypes.c_ulonglong * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def assign(self, process):
        self.process = process
        if os.name != "nt":
            return
        handle = self.kernel.OpenProcess(0x0100 | 0x0001, False, process.pid)  # SET_QUOTA | TERMINATE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.kernel.AssignProcessToJobObject(self.handle, handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel.CloseHandle(handle)

    def close(self):
        if os.name == "nt":
            if self.handle:
                self.kernel.CloseHandle(self.handle)
                self.handle = None
        elif self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process = None


def notice(level, message):
    print(f"[{level}]\t{datetime.now().astimezone().isoformat(timespec='seconds')} {message}", flush=True)


def stream_command(args, *, cwd, env, idle_timeout, status_interval=60):
    """Return the exit code, or 124 after killing an inactive child and its tree.

    All bytes count as activity, including hidden DEBUG and partial lines. The
    reader forwards bounded chunks directly, without an ever-growing queue or
    blocking the monitor on readline(). Our own status messages never reset the
    inactivity deadline. A zero timeout disables automatic termination.
    """
    if not math.isfinite(idle_timeout) or idle_timeout < 0:
        raise ValueError("The inactivity timeout must be finite and non-negative.")
    tree = ProcessTree()
    process = reader = None
    activity = {"time": time.monotonic(), "error": None}
    output = sys.stdout

    def read_output():
        # Preserve the old text pipe's universal-newline behavior, including
        # CR/LF and UTF-8 characters split across separate reads.
        decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), True)
        try:
            while True:
                data = process.stdout.read1(8192)
                if not data:
                    break
                activity["time"] = time.monotonic()
                output.write(decoder.decode(data))
                output.flush()
            output.write(decoder.decode(b"", final=True))
            output.flush()
        except Exception as exc:
            activity["error"] = exc

    try:
        process = subprocess.Popen(
            [str(arg) for arg in args], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )
        tree.assign(process)
        reader = threading.Thread(target=read_output, name="download-output", daemon=True)
        reader.start()
        process.stdin.write(b"START\n")
        process.stdin.close()
        last_notice = time.monotonic()
        while True:
            if activity["error"] is not None:
                raise RuntimeError(f"Could not read downloader output: {activity['error']}")
            code = process.poll()
            if code is not None:
                return code
            now = time.monotonic()
            idle = now - activity["time"]
            if idle_timeout and idle >= idle_timeout:
                notice("ERROR", f"No downloader output for {idle_timeout / 60:g} minutes. "
                       "Stopping this item's downloader and child processes; completed music is kept. "
                       "The item will be marked as failed and the queue will continue.")
                return TIMEOUT_EXIT_CODE
            if idle >= status_interval and now - last_notice >= status_interval:
                limit = f"{idle_timeout / 60:g} minutes" if idle_timeout else "disabled"
                notice("INFO", f"Waiting for downloader output ({int(idle)} seconds silent; "
                       f"inactivity timeout: {limit}). Stop task is still available.")
                last_notice = now
            # EOF does not mean the process has exited. Still supervise a child
            # that closes its output streams and subsequently hangs.
            time.sleep(0.1)
    finally:
        tree.close()
        if process is not None:
            if process.poll() is None:
                process.kill()  # Also covers a failure before assignment.
            process.wait(timeout=10)
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
        if reader is not None:
            reader.join(timeout=10)
            if reader.is_alive():
                raise RuntimeError("Downloader stopped, but its output reader did not close.")
        if process is not None:
            process.stdout.close()
        if activity["error"] is not None:
            raise RuntimeError(f"Could not read downloader output: {activity['error']}")
