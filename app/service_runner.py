"""Standalone worker service runner for `kadro-transcoder` and `kadro-stills` Docker containers."""
from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from app.db import PipelineDB
from app.security import CredentialVault
from app.worker import PipelineWorker


async def _run_role(role: str) -> None:
    db = PipelineDB(recover_on_init=False)
    vault = CredentialVault()
    worker = PipelineWorker(db=db, vault=vault, role=role)  # type: ignore[arg-type]
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_stop)
        except NotImplementedError:
            signal.signal(sig, lambda _s, _f: loop.call_soon_threadsafe(_handle_stop))

    print(f"[kadro-{role}] starting service worker (db={db.db_path})", flush=True)
    await worker.start_background_sync(persistent=True)
    await worker.start()
    try:
        await stop_event.wait()
    finally:
        print(f"[kadro-{role}] shutting down gracefully...", flush=True)
        await worker.pause()
        await worker.stop_background_sync()
        db.close()
        print(f"[kadro-{role}] stopped.", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="KadroPipeline microservice worker runner")
    parser.add_argument("--role", choices=("transcoder", "stills"), required=True)
    args = parser.parse_args()
    asyncio.run(_run_role(args.role))
    return 0


if __name__ == "__main__":
    sys.exit(main())
