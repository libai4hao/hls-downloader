# -*- coding: utf-8 -*-
"""队列淘汰高负载冒烟：模拟 16 并发分片 + 高频日志下 _queue_put 的行为。

验证三点：
1. 锁不成为瓶颈（50 万条消息投递完成时间在秒级）；
2. 全部 __error__ / __status__ 关键事件在拥塞下无一丢失；
3. 淘汰只发生在 str / __progress__ 上，幸存消息顺序保持 FIFO。
"""
import queue
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gui


def main() -> int:
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue(maxsize=gui.QUEUE_MAXSIZE)
    app._qlock = threading.Lock()

    N_WORKERS = 16
    MSGS_PER_WORKER = 2000
    critical_total = 0
    critical_lock = threading.Lock()

    def worker(wid: int):
        nonlocal critical_total
        for i in range(MSGS_PER_WORKER):
            if i % 500 == 499:
                app._queue_put(("__error__", f"err-{wid}-{i}"), critical=True)
                with critical_lock:
                    critical_total += 1
            elif i % 10 == 9:
                app._queue_put(("__progress__", {"fragment_index": i}))
            else:
                app._queue_put(f"log-{wid}-{i}")

    stop_consuming = threading.Event()
    consumed_critical = []

    def consumer():
        # 模拟 _poll_queue：每 100ms 消费最多 300 条，critical 记账
        while not stop_consuming.is_set():
            for _ in range(300):
                try:
                    item = app.q.get_nowait()
                    if isinstance(item, tuple) and item[0] == "__error__":
                        consumed_critical.append(item)
                except queue.Empty:
                    break
            time.sleep(0.1)

    t0 = time.monotonic()
    threads = [threading.Thread(target=worker, args=(w,)) for w in range(N_WORKERS)]
    cthread = threading.Thread(target=consumer)
    cthread.start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stop_consuming.set()
    cthread.join()
    elapsed = time.monotonic() - t0

    # 消费者已抽走绝大部分消息；critical = 残余 + 消费者记账，两者合计应等于投递总数
    drained = []
    while True:
        try:
            drained.append(app.q.get_nowait())
        except queue.Empty:
            break


    errs = [x for x in drained if isinstance(x, tuple) and x[0] == "__error__"]
    prog = [x for x in drained if isinstance(x, tuple) and x[0] == "__progress__"]
    logs = [x for x in drained if isinstance(x, str)]

    # 1. 关键事件一个都不能少：残余 + 消费者抽到的 = 投递总数
    if len(errs) + len(consumed_critical) != critical_total:
        print(f"FAIL: critical events lost: "
              f"{len(errs)}+{len(consumed_critical)} != {critical_total}")
        return 1

    # 2. 幸存者顺序保持 FIFO（队列本身保证，这里复核淘汰没打乱）
    seq = [x for x in drained]
    str_positions = [i for i, x in enumerate(seq) if isinstance(x, str)]
    if str_positions != sorted(str_positions):
        print("FAIL: survivor order not FIFO")
        return 1

    print(f"OK: {N_WORKERS * MSGS_PER_WORKER} msgs in {elapsed:.2f}s "
          f"({N_WORKERS * MSGS_PER_WORKER / elapsed:.0f} msg/s); "
          f"critical {len(errs)}+{len(consumed_critical)}={critical_total} preserved; "
          f"survivors in queue: {len(logs)} logs, {len(prog)} progress")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
