"""Own only subprocesses created for a single adapter call."""
import asyncio
import os
import signal
import subprocess

STREAM_LIMIT = 4 * 1024 * 1024

if os.name == "nt":
    import ctypes as ct
    from ctypes import wintypes as w

    _kernel = ct.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *args):
        f = getattr(_kernel, name)
        f.argtypes, f.restype = args, result
        return f

    _job = _api("CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
    _set = _api("SetInformationJobObject", w.BOOL, w.HANDLE, ct.c_int, w.LPVOID, w.DWORD)
    _assign = _api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    _close = _api("CloseHandle", w.BOOL, w.HANDLE)
    _open = _api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    _snapshot = _api("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
    _first = _api("Thread32First", w.BOOL, w.HANDLE, w.LPVOID)
    _next = _api("Thread32Next", w.BOOL, w.HANDLE, w.LPVOID)
    _thread = _api("OpenThread", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    _resume = _api("ResumeThread", w.DWORD, w.HANDLE)

    class _Limits(ct.Structure):
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("times", ct.c_int64 * 2), ("flags", w.DWORD),
                    ("working_set", ct.c_size_t * 2), ("active", w.DWORD),
                    ("affinity", ct.c_size_t), ("priority", w.DWORD), ("schedule", w.DWORD),
                    ("io", ct.c_uint64 * 6), ("memory", ct.c_size_t * 4)]

    def _check(value):
        if not value:
            raise ct.WinError(ct.get_last_error())
        return value

    def _activate(pid):
        # CREATE_SUSPENDED prevents the child from spawning before assignment.
        job = _check(_job(None, None))
        try:
            limits = _Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            _check(_set(job, 9, ct.byref(limits), ct.sizeof(limits)))
            process = _check(_open(0x101, False, pid))  # SET_QUOTA | TERMINATE
            try:
                _check(_assign(job, process))
            finally:
                _close(process)
            snap = _snapshot(4, 0)  # TH32CS_SNAPTHREAD
            if snap == ct.c_void_p(-1).value:
                raise ct.WinError(ct.get_last_error())
            try:
                entry = (w.DWORD * 7)()  # THREADENTRY32
                entry[0] = ct.sizeof(entry)
                found = _first(snap, entry)
                while found:
                    if entry[3] == pid:
                        handle = _check(_thread(2, False, entry[2]))
                        try:
                            if _resume(handle) == 0xffffffff:
                                raise ct.WinError(ct.get_last_error())
                            return job
                        finally:
                            _close(handle)
                    entry[0] = ct.sizeof(entry)
                    found = _next(snap, entry)
                raise OSError("找不到执行器启动线程")
            finally:
                _close(snap)
        except BaseException:
            _close(job)
            raise


async def spawn(*argv, **kwargs):
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startup
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | 4
    else:
        kwargs["start_new_session"] = True
    pending = asyncio.create_task(asyncio.create_subprocess_exec(*argv, limit=STREAM_LIMIT, **kwargs))
    try:
        proc = await asyncio.shield(pending)
    except asyncio.CancelledError:
        proc = await pending
        if os.name == "nt":
            proc.kill()
        else:
            await stop(proc)
        await proc.wait()
        raise
    if os.name == "nt":
        try:
            proc.rail_job = _activate(proc.pid)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
    return proc


async def stop(proc, grace=0):
    if proc.stdin:
        proc.stdin.close()
    try:
        if grace and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), grace)
            except asyncio.TimeoutError:
                pass
    finally:
        if os.name == "nt":
            handle, proc.rail_job = proc.rail_job, None
            if handle:
                _check(_close(handle))
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        # A paused StreamReader can otherwise leave wait() blocked after termination.
        async def discard(stream):
            while stream and await stream.read(65536):
                pass
        await asyncio.wait_for(asyncio.gather(proc.wait(), discard(proc.stdout), discard(proc.stderr)), 3)


async def communicate(proc, data):
    async def feed():
        if proc.stdin:
            try:
                proc.stdin.write(data or b"")
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

    async def read(stream):
        buf = bytearray()
        while chunk := await stream.read(65536):
            if len(buf) + len(chunk) > STREAM_LIMIT:
                raise ValueError("执行器输出超过 4 MiB，拒绝交接截断内容")
            buf.extend(chunk)
        return bytes(buf)

    tasks = [asyncio.create_task(c) for c in (feed(), read(proc.stdout), read(proc.stderr), proc.wait())]
    try:
        _, out, err, _ = await asyncio.gather(*tasks)
        return out, err
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
