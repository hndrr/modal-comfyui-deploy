"""Warm the page cache for selected model weights without changing them."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

LANES = 4
CHUNK = 4 << 20
LIMIT = 8 << 30


def read_weights(root, names):
    root = root.resolve(strict=True)
    remaining = LIMIT
    files = []
    for name in names:
        if not remaining:
            break
        if name.is_absolute() or ".." in name.parts:
            raise ValueError("Expected a relative model path")
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Expected a regular file within the model volume")
        length = min(path.stat().st_size, remaining)
        files.append((path, length))
        remaining -= length

    def read(lane):
        buffer = memoryview(bytearray(CHUNK))
        for path, length in files:
            with path.open("rb", buffering=0) as reader:
                for offset in range(lane * CHUNK, length, LANES * CHUNK):
                    size = min(CHUNK, length - offset)
                    reader.seek(offset)
                    read_bytes = 0
                    while read_bytes < size:
                        count = reader.readinto(buffer[read_bytes:size])
                        if not count:
                            raise EOFError("Model file changed during read")
                        read_bytes += count

    with ThreadPoolExecutor(LANES) as readers:
        list(readers.map(read, range(LANES)))


if __name__ == "__main__":
    try:
        read_weights(Path(sys.argv[1]), map(Path, sys.argv[2:]))
    except (OSError, ValueError, EOFError, RuntimeError) as error:
        sys.exit(f"Skipping model prefetch: {type(error).__name__}")
