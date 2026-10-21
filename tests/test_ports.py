from __future__ import annotations

import asyncio
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App
from nodock.services.ports import PortAllocator


class PortReservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_connections_reserve_distinct_ports(self):
        with tempfile.TemporaryDirectory() as temp:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                first_port = probe.getsockname()[1]
            settings = replace(get_settings(), home=Path(temp), port_min=first_port, port_max=first_port + 20)
            engine = create_engine(settings)
            factory = create_session_factory(engine)
            try:
                await init_db(engine)
                async with factory() as db:
                    apps = [App(name=f"sample-{index}") for index in range(5)]
                    db.add_all(apps)
                    await db.commit()
                    ids = [app.id for app in apps]
                # Separate allocators exercise SQLite coordination, not just one Python lock.
                ports = await asyncio.gather(*(PortAllocator(settings, factory).reserve(app_id) for app_id in ids))
                self.assertEqual(len(set(ports)), 5)
                async with factory() as db:
                    stored = (await db.execute(select(App.port))).scalars().all()
                    self.assertEqual(set(stored), set(ports))
            finally:
                await engine.dispose()
