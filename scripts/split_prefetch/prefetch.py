"""Reference reader for the Rust A/B. Keep byte ranges, handles and buffers identical."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

LANES = 4
CHUNK = 4 << 20
LIMIT = 8 << 30


def main(paths):
    remaining = LIMIT
    files = []
    for path in paths:
        if not remaining:
            break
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
    main(map(Path, sys.argv[1:]))
