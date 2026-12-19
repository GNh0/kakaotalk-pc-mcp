"""Offline microbenchmarks. Usage: python tests/bench.py [message_count]"""
import argparse
from statistics import median
from time import perf_counter

from offline import KEYS, START, chat_image, chat_rows, edb, offline


def measure(operation, check):
    times = []
    for i in range(5):
        begin = perf_counter()
        result = operation(i)
        times.append(perf_counter() - begin)
        assert check(result)
    return median(times)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("n", type=int, nargs="?", default=5000)
    n = parser.parse_args().n
    if n < 1:
        parser.error("message_count must be positive")
    with offline() as env:
        raw = chat_image(chat_rows(n))
        db = env.root / "bench.edb"
        edb(db, "101", raw)
        rows = [{"log_id": i, "sent_at": START + i, "author": "Sol", "type": 1,
                 "text": text} for i, _, _, _, text, _ in chat_rows(n)]
        env.acc.set_registered("orbit-a")
        store = env.acc.store("orbit-a")
        print(f"median of 5 runs, N={n}, encrypted store")
        t = measure(lambda _: env.engine.decrypt_image(str(db), KEYS["101"]),
                    lambda result: len(result) == len(raw) and result.startswith(b"SQLite format 3"))
        print(f"decrypt_image: {t * 1000:.3f} ms, {len(raw) / (1 << 20) / t:.1f} MiB/s")
        # Separate fresh rooms, same prebuilt source. Excludes fixture generation and decryption.
        t = measure(lambda i: store.capture(str(i), lambda *_: rows, page=n),
                    lambda result: len(result) == n)
        print(f"capture: {t * 1000:.3f} ms, {n / t:.0f} messages/s")
        t = measure(lambda i: store.read_log(str(i), limit=n, match=lambda m: "orbit" in m["text"]),
                    lambda result: len(result) == n // 100)
        print(f"read_log(keyword): {t * 1000:.3f} ms, {n // 100} hits")
        print("key search: not measured (fixture keys supplied directly)")


if __name__ == "__main__":
    main()
