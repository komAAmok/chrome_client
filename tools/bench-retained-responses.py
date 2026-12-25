#!/usr/bin/env python3
"""Measure Python allocations while holding 512 complete 1 KiB responses.

Run with PYTHONPATH pointing to the facade under test. Each JSON line describes
one warmed session. tracemalloc excludes most native allocations and measures
all traced allocations still live in the client, including session state.
"""

import asyncio
import gc
import importlib
import json
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import chrome_client

fixture = importlib.import_module('bench-core-baseline').fixture
RESPONSES = 512


@contextmanager
def sample(mode):
    gc.collect()
    tracemalloc.start()
    try:
        held = []
        yield held
        gc.collect()
        current, peak = tracemalloc.get_traced_memory()
        if len(held) != RESPONSES or any(
                r.status_code != 200 or len(r.content) != 1024 for r in held):
            raise RuntimeError('incomplete response sample')
        print(json.dumps(dict(mode=mode, responses=len(held),
                              retained_bytes=current, peak_bytes=peak)))
    finally:
        tracemalloc.stop()


async def async_run(url):
    async with chrome_client.AsyncSession(trust_env=False) as session:
        await session.get(url)
        with sample('async') as held:
            for start in range(0, RESPONSES, 128):
                held.extend(await asyncio.gather(*(
                    session.get(url + '&n=' + str(i)) for i in range(start, start + 128))))
            await asyncio.sleep(0)


def main():
    with fixture() as host:
        url = host + '/small?size=1024'
        with chrome_client.Session(trust_env=False) as session, ThreadPoolExecutor(64) as pool:
            list(pool.map(session.get, (url + '&warm=' + str(i) for i in range(128))))
            with sample('sync') as held:
                held.extend(pool.map(session.get, (url + '&n=' + str(i) for i in range(RESPONSES))))
        del held
        asyncio.run(async_run(url))


if __name__ == '__main__':
    main()
