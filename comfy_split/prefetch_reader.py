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


def read_weights(root, names):
    root = root.resolve(strict=True)
    with ExitStack() as opened:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.callback(os.close, root_fd)
        files = []
        remaining = LIMIT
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
                for start in range(lane * CHUNK, length, LANES * CHUNK):
                    end = min(start + CHUNK, length)
                    offset = start
                    while offset < end:
                        count = len(os.pread(fd, end - offset, offset))
                        if not count:
                            raise EOFError("Model file changed during read")
                        offset += count

        with ThreadPoolExecutor(LANES) as readers:
            list(readers.map(read, range(LANES)))


if __name__ == "__main__":
    try:
        root = Path(sys.argv[1])
        if sys.argv[2:3] == ["--candidates"]:
            files = resolve_files(root, map(json.loads, sys.argv[3:]))
            print(json.dumps({"event": "prefetch_selected", "files": len(files)}), flush=True)
        else:
            files = sys.argv[2:]
        read_weights(root, map(Path, files))
    except (OSError, ValueError, EOFError, RuntimeError) as error:
        sys.exit(f"Skipping model prefetch: {type(error).__name__}")
