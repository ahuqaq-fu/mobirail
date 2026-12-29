import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import attachments as files


class Reader:
    def __init__(self, size, *chunks):
        header = json.dumps(dict(size=size, name="材料.txt")).encode()
        self.data = iter([len(header).to_bytes(2, "big"), header] +
                         [part for chunk in chunks for part in (len(chunk).to_bytes(4, "big"), chunk)] +
                         [bytes(4)])

    async def read_exact(self, n):
        part = next(self.data)
        assert len(part) == n
        return part


class UploadLimits(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.multiple(files, MAX_FILE_BYTES=5, MAX_TASK_BYTES=7,
                                         MAX_DEVICE_BYTES=9, MIN_FREE_BYTES=10))
        self.space = self.enterContext(patch.object(files.shutil, "disk_usage", return_value=SimpleNamespace(free=100)))

    def tearDown(self):
        self.assertFalse(list(self.root.rglob("*.partial")))
        self.assertNotIn("phone", files._active)

    async def send(self, size, *chunks):
        return await files.receive(self.root, "phone", Reader(size, *chunks), lambda: True)

    async def test_declared_and_streamed_limits(self):
        for size in (6, -2, 2.5, True, 4, -1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                await self.send(size, b"123", b"456")
        self.assertEqual((await self.send(-1, b"123", b"45"))["bytes"], 5)

    async def test_task_and_device_quota(self):
        a = await self.send(5, b"12345")
        b = await self.send(4, b"1234")
        with self.assertRaises(ValueError):
            files.uploaded(self.root, "phone", [a["file"], b["file"]])
        with self.assertRaises(ValueError):
            await self.send(-1, b"x")
        self.assertEqual(len(files.uploaded(self.root, "phone", [a["file"]])), 1)

    async def test_disk_drop_mid_transfer(self):
        self.space.side_effect = [SimpleNamespace(free=n) for n in (100, 100, 10)]
        with self.assertRaises(ValueError):
            await self.send(2, b"x", b"y")

    async def test_total_deadline_and_slot_release(self):
        reader = Reader(-1)
        read = reader.read_exact
        started = asyncio.Event()

        async def stall(n):
            if n == 4:
                started.set()
                await asyncio.Event().wait()
            return await read(n)

        reader.read_exact = stall
        with patch.object(files, "UPLOAD_SECONDS", 0.5):
            task = asyncio.create_task(files.receive(self.root, "phone", reader, lambda: True))
            await asyncio.wait_for(started.wait(), 2)
            with self.assertRaises(ValueError):
                await self.send(0)
            with self.assertRaises(TimeoutError):
                await task
        self.assertEqual((await self.send(0))["bytes"], 0)
