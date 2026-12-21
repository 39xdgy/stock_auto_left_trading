"""
Process-wide thread pool shared by all screen runs, so N concurrent
requests share settings.max_workers threads instead of spawning N pools
(and N*20 Yahoo sockets). Created lazily; shut down from the app lifespan.

Callers submit their own futures and bound them with as_completed(timeout=...);
they must cancel their own pending futures on timeout and must NEVER shut
the shared pool down.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from app.core.config import settings

_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None


def get_shared_executor() -> ThreadPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=settings.max_workers,
                thread_name_prefix="screen",
            )
        return _executor


def shutdown_shared_executor() -> None:
    global _executor
    with _lock:
        if _executor is not None:
            _executor.shutdown(wait=False, cancel_futures=True)
            _executor = None
