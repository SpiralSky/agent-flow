#!/usr/bin/env python3
"""Run each unittest module in a separate process, concurrently."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import subprocess
import sys
import time


TESTS_DIR = Path(__file__).resolve().parent
REPO_DIR = TESTS_DIR.parent


def run_module(module: str) -> tuple[str, subprocess.CompletedProcess[str], float]:
    env = os.environ.copy()
    paths = [str(TESTS_DIR), str(REPO_DIR / "src")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    start = time.perf_counter()
    result = subprocess.run(
        [sys.executable, "-m", "unittest", module],
        cwd=REPO_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    return module, result, time.perf_counter() - start


def main() -> int:
    start = time.perf_counter()
    modules = sorted(path.stem for path in TESTS_DIR.glob("test_*.py"))
    failed = 0
    with ThreadPoolExecutor() as executor:
        futures = [executor.submit(run_module, module) for module in modules]
        for future in as_completed(futures):
            module, result, elapsed = future.result()
            status = "PASS" if result.returncode == 0 else "FAIL"
            print(f"{status} {module} ({elapsed:.2f}s)", flush=True)
            if result.returncode:
                failed += 1
                if result.stdout:
                    print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
                if result.stderr:
                    print(result.stderr, end="" if result.stderr.endswith("\n") else "\n")
    print(f"Modules: {len(modules) - failed} passed, {failed} failed, {len(modules)} total")
    print(f"Total elapsed: {time.perf_counter() - start:.2f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
