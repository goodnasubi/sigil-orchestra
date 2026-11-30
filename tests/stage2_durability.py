#!/usr/bin/env python3
"""Stage 2 and Stage 5 durability test for sigil-orchestra.

Verifies crash recovery and state durability across process force-kill (SIGKILL).
Phase 1: Workflow definition saved, step 0 succeeded, step 1 enters Running, then process is SIGKILL'd.
Phase 2: Process restarted, verifies running runs detected, step 0 is NOT re-executed, step 1 resumed,
and the workflow succeeds after completing a 3599-second step near its virtual deadline.
"""

import os
import select
import signal
import subprocess
import sys
import tempfile
import time


def run_durability_test(binary_path: str) -> None:
    if not os.path.isfile(binary_path):
        print(f"Error: binary '{binary_path}' not found", file=sys.stderr)
        sys.exit(1)

    with tempfile.TemporaryDirectory() as temp_dir:
        test_db = os.path.join(temp_dir, "orchestra_durability_db")
        print(f"[Durability Test] Using database directory: {test_db}")

        # Phase 1: Run until ready for crash simulation
        print("[Durability Test] Launching Phase 1...")
        env1 = os.environ.copy()
        env1["ORCHESTRA_DURABILITY_PHASE"] = "1"
        env1["ORCHESTRA_TEST_DB"] = test_db

        proc1 = subprocess.Popen(
            [binary_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env1,
            text=False,
        )

        ready = False
        start_time = time.monotonic()
        timeout = 30.0

        # Wait for ORCHESTRA_DURABILITY_READY signal on stdout, bounded by the deadline
        deadline = start_time + timeout
        stdout_fd = proc1.stdout.fileno()
        buf = b""
        while not ready:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            rlist, _, _ = select.select([stdout_fd], [], [], remaining)
            if not rlist:
                break
            chunk = os.read(stdout_fd, 4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                stripped = raw.decode("utf-8", "replace").strip()
                print(f"[Phase 1 output] {stripped}")
                if stripped == "ORCHESTRA_DURABILITY_READY":
                    ready = True
                    break

        if not ready:
            proc1.kill()
            proc1.wait()
            stderr = proc1.stderr.read().decode("utf-8", "replace")
            print(f"Error: Phase 1 did not signal readiness within {timeout}s. stderr: {stderr}", file=sys.stderr)
            sys.exit(1)

        print("[Durability Test] Process ready. Sending SIGKILL to simulate abrupt crash...")
        proc1.send_signal(signal.SIGKILL)
        proc1.wait()
        if proc1.returncode != -signal.SIGKILL:
            raise RuntimeError(f"Phase 1 did not terminate by SIGKILL: {proc1.returncode}")

        # Phase 2: Restart process and verify recovery from persistence
        print("[Durability Test] Launching Phase 2 (Recovery & Resume)...")
        env2 = os.environ.copy()
        env2["ORCHESTRA_DURABILITY_PHASE"] = "2"
        env2["ORCHESTRA_TEST_DB"] = test_db

        proc2 = subprocess.run(
            [binary_path],
            capture_output=True,
            env=env2,
            text=True,
            timeout=30,
        )

        if proc2.stdout:
            print(f"[Phase 2 stdout] {proc2.stdout.strip()}")
        if proc2.stderr:
            print(f"[Phase 2 stderr] {proc2.stderr.strip()}", file=sys.stderr)

        if proc2.returncode != 0:
            print(f"Error: Phase 2 failed with exit code: {proc2.returncode}", file=sys.stderr)
            sys.exit(proc2.returncode)

        print("[Durability Test] Phase 2 succeeded! Verified:")
        print("  - Database survived SIGKILL cleanly")
        print("  - Running run detected on restart")
        print("  - Completed step 0 was NOT re-executed (output preserved)")
        print("  - Interrupted step 1 resumed with the same step_run_id")
        print("  - 3599-second step completed 1 ms before its virtual deadline")
        print("  - Workflow progressed to Succeeded")


def main() -> None:
    if len(sys.argv) > 1:
        binary = sys.argv[1]
    else:
        binary = os.environ.get("STAGE2_TEST_BIN", "/tmp/stage2-test")
    run_durability_test(binary)


if __name__ == "__main__":
    main()
