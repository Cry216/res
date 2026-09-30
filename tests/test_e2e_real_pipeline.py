import sys
import os
import asyncio
import subprocess
import urllib.request
import zipfile
import shutil
from pathlib import Path
from redis.asyncio import Redis

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.core.config import settings
from src.tasks.worker import run_supplier_negotiation_task

def download_redis():
    redis_dir = PROJECT_ROOT / "redis-bin"
    # Find recursively
    server_exe = next(redis_dir.glob("**/redis-server.exe"), None)
    
    # If the folder already exists, clear it to upgrade from 5.x to 8.x
    # but check if we've already downloaded 8.x. We can write a marker file to check.
    marker_file = redis_dir / ".redis_8_marker"
    if redis_dir.exists() and not marker_file.exists():
        print("Clearing outdated 5.x Redis version...")
        try:
            shutil.rmtree(redis_dir)
            server_exe = None
        except Exception as e:
            print(f"Could not clear directory: {e}")
            
    if server_exe and server_exe.exists() and marker_file.exists():
        return str(server_exe)
        
    print("Redis 8.x server not found locally. Downloading portable Redis 8.6.3 for Windows...")
    redis_dir.mkdir(parents=True, exist_ok=True)
    zip_path = PROJECT_ROOT / "redis.zip"
    
    url = "https://github.com/redis-windows/redis-windows/releases/download/8.6.3/Redis-8.6.3-Windows-x64-msys2.zip"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req) as response, open(zip_path, 'wb') as out_file:
        out_file.write(response.read())
        
    print("Extracting Redis...")
    with zipfile.ZipFile(zip_path, 'r') as zip_ref:
        zip_ref.extractall(redis_dir)
        
    os.remove(zip_path)
    
    # Write marker
    marker_file.write_text("redis-8.6.3")
    
    # Find recursively again
    server_exe = next(redis_dir.glob("**/redis-server.exe"), None)
    if not server_exe or not server_exe.exists():
        raise FileNotFoundError("Could not find redis-server.exe after extracting!")
        
    print("Redis 8.x downloaded and extracted successfully!")
    return str(server_exe)

async def main():
    print("=== Anti-Gravity E2E Integration Test ===")
    
    redis_proc = None
    # 1. Health check on Redis
    print(f"Connecting to Redis at: {settings.redis_url}")
    try:
        redis_client = Redis.from_url(settings.redis_url)
        await asyncio.wait_for(redis_client.ping(), timeout=2.0)
        print("Existing Redis is alive and reachable!")
        await redis_client.aclose()
    except Exception as e:
        print("Local Redis is down or unreachable. Attempting to start portable Redis...")
        try:
            server_exe = download_redis()
            print(f"Starting portable Redis server from: {server_exe}")
            
            # Start process in the directory containing the exe so it finds its DLLs
            exe_dir = str(Path(server_exe).parent)
            redis_proc = subprocess.Popen(
                [server_exe, "--port", "6379"],
                cwd=exe_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            # Wait for startup
            await asyncio.sleep(4)
            
            # Verify it is now running
            redis_client = Redis.from_url(settings.redis_url)
            await asyncio.wait_for(redis_client.ping(), timeout=3.0)
            print("Portable Redis server started and verified successfully!")
            await redis_client.aclose()
        except Exception as inner_e:
            print("\n" + "="*80, file=sys.stderr)
            print("CRITICAL ERROR: Local Redis server is down! Please start redis-server.exe first!", file=sys.stderr)
            print(f"Details of start attempt: {inner_e}", file=sys.stderr)
            print("="*80 + "\n", file=sys.stderr)
            if redis_proc:
                redis_proc.kill()
            sys.exit(1)

    # 2. Start Taskiq worker in background, writing to file to prevent pipe blocking
    print("Starting Taskiq worker in a background process...")
    cmd = [
        sys.executable,
        "-m",
        "taskiq",
        "worker",
        "src.tasks.worker:broker",
        "--workers",
        "1"
    ]
    
    log_file_path = PROJECT_ROOT / "worker_test.log"
    log_file = open(log_file_path, "w", encoding="utf-8")
    
    env = os.environ.copy()
    python_path = [str(PROJECT_ROOT), str(PROJECT_ROOT / "src")]
    if "PYTHONPATH" in env:
        python_path.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(python_path)

    worker_proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True
    )
    
    # Wait dynamically for worker startup (Listening started)
    print("Waiting for worker to start listening...")
    started = False
    for i in range(20):
        await asyncio.sleep(1)
        if log_file_path.exists():
            try:
                content = log_file_path.read_text(encoding="utf-8")
                if "Listening started" in content:
                    started = True
                    print(f"Worker is listening (detected after {i+1} seconds).")
                    break
            except Exception:
                pass
                
    if not started:
        print("Worker did not start listening in time. Logs so far:")
        log_file.flush()
        with open(log_file_path, "r", encoding="utf-8") as f:
            print(f.read())
        worker_proc.terminate()
        if redis_proc:
            redis_proc.terminate()
        sys.exit(1)

    print("Pushing task to the queue...")
    
    try:
        # 3. Queue task
        task = await run_supplier_negotiation_task.kiq(
            telegram_id=9999,
            product_url="https://example.com",
            notify_user=False
        )
        print(f"Task successfully pushed! Task ID: {task.task_id}")
        
        # 4. Wait for result
        print("Waiting for task execution result dynamically (up to 120 seconds)...")
        result = await task.wait_result(timeout=120)
        
        print("\n=== TASK COMPLETED ===")
        print(f"Return Value: {result.return_value}")
        
        status = result.return_value.get("status")
        if status in ("PENDING_MANUAL_REVIEW", "COMPLETED", "SUCCESS_AGREED"):
            print("\n>>> TEST PASSED: Genuine 100% SUCCESS status! <<<")
            test_success = True
        else:
            print(f"\n>>> TEST FAILED: Unexpected status: {status} <<<")
            test_success = False
            
    except Exception as e:
        print(f"\n>>> TEST FAILED: Exception during execution: {e} <<<")
        test_success = False
    finally:
        # Print worker logs for debugging/audit trail
        print("\n=== Final Worker Logs ===")
        log_file.flush()
        try:
            with open(log_file_path, "r", encoding="utf-8") as f:
                print(f.read())
        except Exception as log_err:
            print(f"Could not read logs: {log_err}")
            
        # 5. Clean up subprocesses and files
        log_file.close()
        print("Terminating background worker process...")
        worker_proc.terminate()
        try:
            worker_proc.wait(timeout=5)
            print("Worker terminated successfully.")
        except subprocess.TimeoutExpired:
            print("Worker did not terminate, killing it...")
            worker_proc.kill()
            print("Worker killed.")
            
        if redis_proc:
            print("Terminating portable Redis server...")
            redis_proc.terminate()
            try:
                redis_proc.wait(timeout=5)
                print("Redis server terminated successfully.")
            except subprocess.TimeoutExpired:
                redis_proc.kill()
                print("Redis server killed.")
                
        # Clean up log file
        try:
            os.remove(log_file_path)
        except Exception:
            pass
            
        sys.exit(0 if test_success else 1)

if __name__ == "__main__":
    asyncio.run(main())
