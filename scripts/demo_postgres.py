"""Disposable PostgreSQL for the repository's standalone demos."""

import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from cairn.runtime.config import CairnConfig, DeliveryConfig

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _catalogue() -> Iterator[CairnConfig]:
    sys.path.insert(0, str(ROOT / "tests"))
    try:
        from support.disposable import disposable_instances
        from support.served import configured
    finally:
        sys.path.pop(0)

    with TemporaryDirectory(prefix="cairn-demo-") as directory:
        root = Path(directory)
        with disposable_instances(root) as catalogue:
            instance = uuid4()
            name = catalogue.create_at(root / "data", instance, datetime.now(UTC))
            yield configured(catalogue, name, instance).model_copy(
                update={"delivery": DeliveryConfig(repair_cap=0)}
            )


@contextmanager
def disposable_postgres() -> Iterator[CairnConfig]:
    """Run the real-work demo's pinned fixture and unwind it on termination."""
    serving = False
    interrupted = False

    def interrupt(signum: int, frame: object) -> None:
        nonlocal serving, interrupted
        interrupted = True
        if serving:
            serving = False
            raise KeyboardInterrupt

    handlers = {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(signum) != signal.SIG_IGN
    }
    try:
        for signum in handlers:
            signal.signal(signum, interrupt)
        with _catalogue() as config:
            try:
                serving = True
                if interrupted:
                    raise KeyboardInterrupt
                yield config
            finally:
                serving = False
        if interrupted:
            raise KeyboardInterrupt
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
