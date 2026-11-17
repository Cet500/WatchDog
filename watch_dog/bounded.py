"""Bounded, sequential subprocess execution; no executor pool."""
from dataclasses import dataclass
import os
import signal
import subprocess
import threading
import time


@dataclass
class Outcome:
    returncode: int
    stdout: bytes
    timed_out: bool = False
    output_limited: bool = False
    stopped: bool = False


def terminate_tree(proc):
    if os.name == 'posix':
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        # Only the process tree that this call created.
        subprocess.run(['taskkill','/F','/T','/PID',str(proc.pid)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW,timeout=3,check=False)
        if proc.poll() is None:
            proc.kill()


def run_bounded(argv, *, stdin=b'', env=None, cwd=None, timeout_seconds=5, max_output_bytes=65536, stop=None):
    flags = {'start_new_session':True} if os.name == 'posix' else {'creationflags':subprocess.CREATE_NO_WINDOW}
    proc = subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                            env=env,cwd=cwd,**flags)
    job=None
    if os.name=='nt':
        from .winjob import Job
        try:
            job=Job(proc)
        except OSError:
            terminate_tree(proc); proc.wait(timeout=3)
            for pipe in (proc.stdin,proc.stdout,proc.stderr): pipe.close()
            raise
    chunks=[]
    lock=threading.Lock(); limited=threading.Event(); used=0

    def drain(pipe, collect):
        nonlocal used
        try:
            while block := pipe.read(4096):
                with lock:
                    room=max(0,max_output_bytes-used)
                    if collect and room:
                        chunks.append(block[:room])
                    used += len(block)
                    if used > max_output_bytes:
                        limited.set()
        finally:
            pipe.close()

    threads=[threading.Thread(target=drain,args=(proc.stdout,True),daemon=True),
             threading.Thread(target=drain,args=(proc.stderr,False),daemon=True)]
    for thread in threads:
        thread.start()
    # Worker input is deliberately small (configuration, no bulk payload).
    def send():
        try:
            proc.stdin.write(stdin); proc.stdin.close()
        except (BrokenPipeError,OSError):
            pass
    writer=threading.Thread(target=send,daemon=True); writer.start()
    deadline=time.monotonic()+timeout_seconds
    timed_out=False; stopped=False
    try:
        while proc.poll() is None or any(t.is_alive() for t in threads):
            stopped=bool(stop and stop.is_set())
            if limited.is_set() or stopped or time.monotonic()>=deadline:
                timed_out=not limited.is_set() and not stopped
                if job: job.terminate()
                else: terminate_tree(proc)
                break
            time.sleep(.01)
        proc.wait(timeout=3)
    finally:
        if proc.poll() is None:
            if job: job.terminate()
            else: terminate_tree(proc)
            proc.wait(timeout=3)
        if job: job.close()
        for thread in threads+[writer]:
            thread.join(timeout=1)
    return Outcome(proc.returncode,b''.join(chunks),timed_out,limited.is_set(),stopped)
