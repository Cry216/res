from __future__ import annotations

import os
os.environ["PYTHONIOENCODING"] = "utf-8"

import sys

# Force stdout and stderr to use UTF-8 encoding
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import time
import socket
import asyncio
import subprocess
from pathlib import Path

# Setup system path to resolve app and src imports correctly
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))


def is_redis_running(port: int = 6379) -> bool:
    """Check if Redis is running on the local port."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            s.connect(("127.0.0.1", port))
            return True
    except Exception:
        return False


async def main() -> None:
    redis_proc: subprocess.Popen | None = None
    taskiq_proc: subprocess.Popen | None = None
    taskiq_log_file = None
    should_teardown = True

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        # 1. Start Redis if it's not already running
        if is_redis_running():
            print("Redis server is already running on port 6379.")
        else:
            redis_dir = PROJECT_ROOT / "redis-bin" / "Redis-8.6.3-Windows-x64-msys2"
            redis_exe = redis_dir / "redis-server.exe"
            redis_conf = redis_dir / "redis.conf"

            if not redis_exe.exists():
                print(f"Error: Could not find redis-server.exe at {redis_exe}")
                sys.exit(1)

            print("Redis is not running. Launching local Redis server silently...")
            redis_proc = subprocess.Popen(
                [str(redis_exe), "redis.conf"],
                cwd=str(redis_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags
            )

            # Wait for Redis to start up
            print("Waiting for Redis to become available...")
            for _ in range(30):
                if is_redis_running():
                    print("Redis server started successfully.")
                    break
                await asyncio.sleep(0.5)
            else:
                print("Error: Redis server failed to start within timeout.")
                sys.exit(1)

        # 2. Start Taskiq worker
        taskiq_bin = PROJECT_ROOT / ".venv" / "Scripts" / "taskiq.exe"
        if not taskiq_bin.exists():
            print(f"Error: Could not find taskiq executable at {taskiq_bin}")
            sys.exit(1)

        print("Launching Taskiq worker in the background...")
        taskiq_log_file = open("taskiq_worker.log", "w", encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        taskiq_proc = subprocess.Popen(
            [str(taskiq_bin), "worker", "src.tasks.worker:broker", "--workers", "1"],
            cwd=str(PROJECT_ROOT),
            stdout=taskiq_log_file,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
            env=env
        )
        print("Taskiq worker launched. Logging to taskiq_worker.log")

        # 3. Import and run the Telegram bot in the foreground
        print("Starting Telegram bot runner...")
        from app.bot.runner import main as run_bot_main
        await run_bot_main()

    except (KeyboardInterrupt, asyncio.CancelledError) as exc:
        print(f"\nShutdown signal received ({type(exc).__name__}). Traceback:")
        import traceback
        traceback.print_exc()
    except Exception as exc:
        import traceback
        print(f"\nSystem error: {exc}")
        traceback.print_exc()
        should_teardown = False
        print("\n[DEBUG MODE] B2B cluster error caught. Keeping subprocesses alive for diagnostic purposes.")
        print("Press Ctrl+C to terminate the B2B automation processes and exit.")
        try:
            while True:
                await asyncio.sleep(3600)
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nShutdown signal received via Ctrl+C. Cleaning up services.")
            should_teardown = True
    finally:
        if should_teardown:
            print("Performing teardown of B2B automation services...")

            # Terminate Taskiq worker
            if taskiq_proc is not None:
                if taskiq_proc.poll() is None:
                    print("Stopping Taskiq worker...")
                    taskiq_proc.terminate()
                    try:
                        taskiq_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        print("Force-killing Taskiq worker...")
                        taskiq_proc.kill()
                else:
                    print(f"Taskiq worker has already exited (code {taskiq_proc.returncode}).")

            if taskiq_log_file is not None:
                try:
                    taskiq_log_file.close()
                except Exception:
                    pass

            # Terminate Redis server (only if we started it)
            if redis_proc is not None:
                if redis_proc.poll() is None:
                    print("Stopping Redis server...")
                    redis_proc.terminate()
                    try:
                        redis_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        print("Force-killing Redis server...")
                        redis_proc.kill()
                else:
                    print(f"Redis server has already exited (code {redis_proc.returncode}).")

            print("Teardown complete. All services stopped cleanly.")
        else:
            print("\n[DEBUG MODE] Teardown bypassed. Redis and Taskiq subprocesses are left running.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
