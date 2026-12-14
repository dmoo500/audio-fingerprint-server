"""Process ownership and fail-closed monitoring for the ingestion runtime."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager

import aiohttp
import httpx

from fingerprint_server.core.artwork import ArtworkStore
from fingerprint_server.core.database import Storage, create_store
from fingerprint_server.core.database.metrics import sample_history
from fingerprint_server.core.settings import Settings
from fingerprint_server.core.worker import Worker
from fingerprint_server.shared.async_utils import run_sync


@asynccontextmanager
async def runtime(
    settings: Settings,
) -> AsyncIterator[
    tuple[Storage, Worker | None, asyncio.Task[None] | None, asyncio.Task[None] | None]
]:
    """Start selected roles and retain ownership until their blocking work has stopped."""
    store = create_store(settings)
    owners = ExitStack()
    worker_task: asyncio.Task[None] | None = None
    history_task: asyncio.Task[None] | None = None
    monitor: asyncio.Task[None] | None = None
    worker: Worker | None = None
    try:
        if settings.database_backend == "sqlite":
            from fingerprint_server.core.database.sqlite import Store

            assert isinstance(store, Store)
            await run_sync(owners.enter_context, store.owner())
        await run_sync(store.initialize)
        if settings.database_backend == "sqlite" and settings.gateway_enabled:
            from fingerprint_server.core.database.application_keys import (
                ApplicationKeys,
                initialize,
            )

            def initialize_keys() -> None:
                with ApplicationKeys(store).connection(write=True) as db:
                    initialize(db)

            await run_sync(initialize_keys)
        await run_sync(ArtworkStore(store).initialize)
        if settings.database_backend == "postgres":
            from fingerprint_server.core.database.postgres import PostgresStore

            assert isinstance(store, PostgresStore)
            postgres_store = store
            connections = []
            roles = (
                ("api", "worker") if settings.service_role == "all" else (settings.service_role,)
            )
            for role in roles:
                connection = await run_sync(owners.enter_context, store.owner(role))
                connections.append((role, connection))

            async def monitor_owners() -> None:
                while True:
                    await asyncio.sleep(5)
                    if worker_task is not None and worker_task.done():
                        raise RuntimeError("Ingestion worker stopped; stopping ownership heartbeat")
                    for role, connection in connections:
                        await run_sync(postgres_store.heartbeat, connection, role)

            monitor = asyncio.create_task(monitor_owners(), name="fingerprint-ownership")
        async with AsyncExitStack() as clients:
            client = await clients.enter_async_context(
                httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False)
            )
            audiodb_session = (
                await clients.enter_async_context(
                    aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=False)
                )
                if settings.theaudiodb_api_key is not None and settings.service_role != "api"
                else None
            )
            if settings.service_role != "api":
                worker = Worker(store, settings, client, audiodb_session)
                worker_task = asyncio.create_task(worker.run(), name="fingerprint-ingestion")
                history_task = asyncio.create_task(
                    sample_history(store), name="fingerprint-admin-history"
                )
            if monitor is not None and worker_task is not None:
                running_worker = worker_task

                def stop_worker_on_owner_loss(task: asyncio.Task[None]) -> None:
                    if task.cancelled() or task.exception() is not None:
                        running_worker.cancel()

                monitor.add_done_callback(stop_worker_on_owner_loss)
            try:
                yield store, worker, worker_task, monitor
            finally:
                try:
                    await stop_task(worker_task)
                finally:
                    try:
                        await stop_task(history_task)
                    finally:
                        await stop_task(monitor)
    finally:
        await run_sync(owners.close)


async def stop_task(task: asyncio.Task[None] | None) -> None:
    """Cancel and join a task, preserving any unexpected failure."""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
