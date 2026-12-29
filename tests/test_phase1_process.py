import asyncio
import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from app.adapters.cli_mcp import CliMcpAdapter

TREE = """
import os, subprocess, sys, time
from pathlib import Path
depth=int(sys.argv[1])
if depth < 3:
    subprocess.Popen([sys.executable, __file__, str(depth+1)])
Path(str(depth)).write_text(str(os.getpid()))
time.sleep(12)
"""


class Supervision(unittest.IsolatedAsyncioTestCase):
    async def test_large_output(self):
        adapter = CliMcpAdapter({})
        cmd = [sys.executable, "-c", "import json;print(json.dumps('x'*(2**21-2)))"]
        code, out, err = await adapter._run_exec(cmd, 10, cwd=Path.cwd(), max_out_len=None)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(json.loads(out)), 2**21-2)
        with self.assertRaisesRegex(ValueError, "4 MiB"):
            await adapter._run_exec([sys.executable, "-c", "print('x'*(2**23))"], 10, cwd=Path.cwd())

    @unittest.skipUnless(os.name=="nt","Windows job object")
    async def test_three_levels(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        samples = []
        for _ in range(5):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                script = root / "tree.py"
                script.write_text(TREE)
                running = asyncio.create_task(CliMcpAdapter({})._run_exec(
                    [sys.executable, str(script), "1"], 10, cwd=root))
                handles = []
                try:
                    for level in ("1","2","3"):
                        pid = root / level
                        for _ in range(300):
                            if pid.exists() and pid.read_text().strip():
                                break
                            await asyncio.sleep(.01)
                        handle = kernel.OpenProcess(0x100000, False, int(pid.read_text()))
                        self.assertTrue(handle)
                        handles.append(handle)
                        self.assertEqual(kernel.WaitForSingleObject(handle, 0), 258)
                    start = time.perf_counter()
                    running.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await running
                    for handle in handles:
                        self.assertEqual(kernel.WaitForSingleObject(handle, 1000), 0)
                    samples.append(round((time.perf_counter()-start)*1000, 2))
                finally:
                    for handle in handles:
                        kernel.CloseHandle(handle)
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
        print("tree termination ms", samples, flush=True)
        self.assertLessEqual(max(samples), 300)
