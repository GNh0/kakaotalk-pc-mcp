"""Offline microbenchmarks. Usage: python tests/bench.py [message_count]"""
import argparse
from statistics import median
from time import perf_counter

from offline import KEYS, START, URL, chat_image, chat_rows, edb, offline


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

        def bench(name, op, check):
            print(f"{name}: {measure(lambda _: op(), check) * 1000:.3f} ms")

        env.pid = None
        store.track("0", "Moon")
        bench("one store", lambda: env.server.read_log("0", 1),
              lambda r: r["messages"][0]["log_id"] == n)
        for size in (30, 300, 1000):
            bench(f"labels {size}", lambda: env.server.read_log("0", size),
                  lambda r: [m["account"] for m in r["messages"]] == [r["account"]] * min(n, size))
        for i in range(5, 100):
            store.track(str(i))
        bench("list_tracked", env.server.list_tracked,
              lambda r: [v["room_id"] for v in r] == ["0", *map(str, range(5, 100))])
        bench("last_sent_at", lambda: store.last_sent_at("0"), lambda t: t == START + n)
        bench("usage", store.usage,
              lambda u: u["saved_rooms"] == 100 and u["rooms"]["Moon"]["messages"] == n)

        store.set_room_attachments("files", True)
        media = [dict(m, attachment={"kind": "images", "urls": [URL, URL]}) for m in rows]
        store.capture("files", lambda *_: media, page=n)
        # Time selection without filesystem or download latency.
        pending = []
        store._record = lambda room, key, part, state, meta, **kw: pending.append((meta["log_id"], part))

        def select(limit):
            pending.clear()
            store.fetch_attachments("files", env.engine.fetch_to_file, limit)
            return pending

        env.acc.set_settings(attachment_types=[])
        for limit in (0, 1, 100):
            want = [(i, j) for i in range(n, max(0, n - (limit or n)), -1) for j in (0, 1)]
            bench(f"pending {limit}", lambda: select(limit), lambda r: r == want)
        del store._record
        store.fetch_attachments("files", env.engine.fetch_to_file, limit=200)
        bench("saved state", lambda: store.read_log("files", limit=5),
              lambda r: [m["attachment"]["saved"] for m in r] == [False] * min(5, n))
        print("key search: not measured (fixture keys supplied directly)")


if __name__ == "__main__":
    main()
