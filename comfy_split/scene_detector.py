"""Isolated CPU process. Only the supplied local video may be opened by the demuxer."""
import json
from pathlib import Path
import resource
import sys


def cuts(path):
    import av
    import cv2
    from scenedetect import AdaptiveDetector
    from scenedetect.common import FrameTimecode, Timecode

    def deny_external(*args):
        raise PermissionError("External references are disabled")

    cv2.setNumThreads(1)
    detector = AdaptiveDetector()
    points = set()
    first = None
    fmt = "mov" if path.suffix in (".mp4", ".mov") else "matroska"
    with path.open("rb") as source, av.open(source, format=fmt, io_open=deny_external,
                                           container_options={"protocol_whitelist": "none"}) as video:
        stream = next(iter(video.streams.video), None)
        if not stream:
            raise ValueError("No video")
        stream.thread_count = 1
        for frame in video.decode(stream):
            if frame.pts is None or frame.is_corrupt:
                raise ValueError("Invalid video frame")
            if first is None:
                first = frame.pts
            timestamp = Timecode(pts=frame.pts - first, time_base=frame.time_base)
            at = FrameTimecode(timestamp, fps=stream.average_rate or stream.guessed_rate or 24)
            scale = min(1, 640 / max(frame.width, frame.height))
            small = frame.reformat(width=max(1, round(frame.width * scale)),
                                   height=max(1, round(frame.height * scale)), format="bgr24")
            points.update(c.seconds for c in detector.process_frame(at, small.to_ndarray()))
            if len(points) > 10000:
                raise ValueError("Too many cuts")
    if first is None:
        raise ValueError("No decoded frames")
    # AdaptiveDetector emits buffered interior frames. Never add the endpoint as a cut.
    return sorted(t for t in points if 0 < t < at.seconds)


if __name__ == "__main__":
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3,) * 2)
    try:
        print(json.dumps({"cuts": cuts(Path(sys.argv[1]))}))
    except (ValueError, OSError):
        sys.exit(2)
