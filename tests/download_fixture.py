"""Offline child for timeout tests. All long waits must be killed by the runner."""
import os
import subprocess
import sys
import time

if sys.stdin.readline().strip() != "START":
    raise SystemExit(2)

mode = sys.argv[1]
if mode in ("hang", "orphan"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    print("CHILD_PID=" + str(child.pid), flush=True)
    if mode == "hang":
        print("[DEBUG]\tFixture awaiting an unresponsive extractor", file=sys.stderr, flush=True)
        time.sleep(90)
elif mode == "partial":
    # Split multibyte characters and omit a newline for longer than the timeout.
    for byte in "Grüße 音楽".encode("utf-8"):
        os.write(1, bytes([byte]))
        time.sleep(0.07)
    print("", flush=True)
elif mode == "closed":
    os.close(1)
    os.close(2)
    time.sleep(90)
elif mode == "quiet":
    time.sleep(0.6)
    print("Quiet task finished", flush=True)
elif mode == "flood":
    for index in range(20000):
        print(f"[DEBUG] line {index}", flush=True)
    print("FLOOD COMPLETE", flush=True)
else:
    print("Completed fixture", flush=True)
    print("stderr fixture", file=sys.stderr, flush=True)
    raise SystemExit(7)
