"""Warm the page cache for selected model weights without changing them."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import sys

LANES = 4
CHUNK = 4 << 20
LIMIT = 8 << 30
STAGE_LANES = 8
STAGE_CHUNK = 8 << 20
STAGE_LIMIT = 24 << 30


def _bounded_stage_limit():
    try:
        host_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        if host_bytes > 0:
            return min(STAGE_LIMIT, host_bytes // 2)
    except (AttributeError, OSError, ValueError):
        pass
    return STAGE_LIMIT


def resolve_files(root, candidates):
    """Follow each loader's search order without scanning the Volume."""
    root = root.resolve()
    selected = {}
    for group in candidates:
        for name in group:
            try:
                path = (root / name).resolve(strict=True)
                if not path.is_relative_to(root):
                    break
                if path.is_file():
                    selected[path.relative_to(root).as_posix()] = None
                    break
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, RuntimeError):
                break
    return list(selected)


def _open_model(root, root_fd, name):
    if name.is_absolute() or ".." in name.parts:
        raise ValueError("Expected a relative model path")
    # Allow links within the volume, then open the resolved components from its
    # directory descriptor. A replacement symlink cannot redirect this walk.
    relative = (root / name).resolve(strict=True).relative_to(root)
    if not relative.parts:
        raise ValueError("Expected a model file")
    parent = root_fd
    with ExitStack() as directories:
        for part in relative.parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            directories.callback(os.close, parent)
        return os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)


def read_weights(root, names, *, lanes=None, chunk=None, limit=None):
    lanes = LANES if lanes is None else lanes
    chunk = CHUNK if chunk is None else chunk
    limit = LIMIT if limit is None else limit
    root = root.resolve(strict=True)
    with ExitStack() as opened:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.callback(os.close, root_fd)
        files = []
        remaining = limit
        for name in names:
            if not remaining:
                break
            fd = _open_model(root, root_fd, name)
            opened.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular model file")
            length = min(info.st_size, remaining)
            files.append((fd, length))
            remaining -= length

        def read(lane):
            for fd, length in files:
                for start in range(lane * chunk, length, lanes * chunk):
                    end = min(start + chunk, length)
                    offset = start
                    while offset < end:
                        count = len(os.pread(fd, end - offset, offset))
                        if not count:
                            raise EOFError("Model file changed during read")
                        offset += count

        with ThreadPoolExecutor(lanes) as readers:
            list(readers.map(read, range(lanes)))


if __name__ == "__main__":
    try:
        args = sys.argv[1:]
        stage = bool(args and args[0] == "--stage")
        if stage:
            args = args[1:]
        root = Path(args[0])
        files = resolve_files(root, map(json.loads, args[1:]))
        print(json.dumps({"event": "prefetch_selected", "files": len(files), "stage": stage}), flush=True)
        if stage:
            read_weights(root, map(Path, files), lanes=STAGE_LANES, chunk=STAGE_CHUNK, limit=_bounded_stage_limit())
        else:
            read_weights(root, map(Path, files))
    except (OSError, ValueError, EOFError, RuntimeError) as error:
        sys.exit(f"Skipping model prefetch: {type(error).__name__}")
