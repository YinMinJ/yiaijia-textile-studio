"""Durable queue worker; run under systemd independently of Gunicorn."""
import os
import signal
import threading
import time
import uuid
from pathlib import Path
from engine import db, storage_guard
from engine.design_engine import DesignEngine


def main():
    db.init_db()
    root=Path(__file__).resolve().parent
    engine=DesignEngine(root/'data',root/'data/out')
    owner=uuid.uuid4().hex
    stop=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    # One worker process owns image concurrency. SQLite claims protect jobs too.
    lock=open(root/'data/design-worker.lock','a+')
    if os.name!='nt':
        import fcntl
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    # 启动即巡检一次存储水位；之后每 10 分钟及每次任务前后自动监测，超预警自动删最早旧图腾空间
    storage_guard.auto_check_and_clean(trigger='worker_startup')
    last_storage_check = time.monotonic()
    while not stop.is_set():
        now_m = time.monotonic()
        if now_m - last_storage_check >= 600:
            storage_guard.auto_check_and_clean(trigger='scheduled_10m')
            last_storage_check = now_m
        job=engine.claim(owner)
        if not job:
            stop.wait(2);continue
        storage_guard.auto_check_and_clean(trigger='before_job')
        heartbeat_stop=threading.Event()
        def heartbeat():
            while not heartbeat_stop.wait(15):engine.heartbeat(job['id'],owner)
        heartbeat_thread=threading.Thread(target=heartbeat,daemon=True);heartbeat_thread.start()
        try:engine.execute(job,should_stop=stop.is_set)
        finally:
            heartbeat_stop.set();heartbeat_thread.join(timeout=2)
            storage_guard.auto_check_and_clean(trigger='after_job')
            last_storage_check = time.monotonic()
    lock.close()


if __name__=='__main__':main()
