"""Small blocking operations used by the learning poller. No shared job objects."""
import asyncio


async def finish_io(fn, /, *args):
    """A reload must not leave a queued write racing the next plugin instance."""
    work = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


def stamp(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return (path, None)
    return (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def read_pending(path, read, idle_stamp):
    # Only remember that there were NO candidates. Pending jobs must be checked
    # again even without writes: midnight, retry_at and configuration can change.
    before = stamp(path)
    if before == idle_stamp:
        return idle_stamp, None
    jobs = read(path)
    if any("source" in job for job in jobs.values()):
        return None, jobs
    return (before if stamp(path) == before else None), None


def intake(directory, forums, read_inbox, remember):
    rows = []
    for path, url, source in read_inbox(directory, forums):
        if source is not None:
            remember(directory.parent, url, source)
        rows.append((path, url, source))
    return rows


def commit_inbox(write, path, updates, retired):
    if updates is not None:
        write(path, updates)
    # Consume only after a successful commit. Over-quota sources stay queued.
    for entry in retired:
        entry.unlink(missing_ok=True)
