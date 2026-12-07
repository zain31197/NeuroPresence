"""How long the camera takes to open, each way Windows offers.

Every session and every check opens the camera afresh, so its opening time is paid each time. On Windows,
OpenCV's default backend (Media Foundation) can take several seconds, part of it in "hardware transforms";
DirectShow is often much quicker. This script times each way from the call until the first real frame, at
the size the app asks for (1280 x 720), three times each, and prints which is fastest.

Close the app's server first, so the camera is free:
    python scripts/time_camera.py            (camera 0)
    python scripts/time_camera.py --camera 1
"""
import argparse
import os
import statistics
import subprocess
import sys
import time

WAYS = {
    "media_foundation": "the default today",
    "media_foundation_no_hw": "Media Foundation without hardware transforms",
    "directshow": "DirectShow",
    "directshow_mjpg": "DirectShow asking for MJPG",
}


def one_try(way, camera):
    """Runs in a fresh Python process, so that no earlier try has set up Media Foundation already."""
    if way == "media_foundation_no_hw":
        os.environ["OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS"] = "0"
    import cv2
    backend = cv2.CAP_DSHOW if way.startswith("directshow") else cv2.CAP_MSMF
    start = time.perf_counter()
    cap = cv2.VideoCapture(camera, backend)
    if not cap.isOpened():
        print("FAILED")
        return
    if way == "directshow_mjpg":
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    opened = time.perf_counter() - start
    for _ in range(100):  # the first frames of some cameras are empty or black
        ok, frame = cap.read()
        if ok and frame is not None and frame.mean() > 5:
            break
    first = time.perf_counter() - start
    size = f"{frame.shape[1]}x{frame.shape[0]}" if ok and frame is not None else "no frame"
    fps = cap.get(cv2.CAP_PROP_FPS)
    cap.release()
    print(f"{opened:.2f} {first:.2f} {size} {fps:.0f}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--one", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.one:
        one_try(args.one, args.camera)
        return
    if sys.platform != "win32":
        print("This compares the Windows backends; on Linux the camera opens through V4L2.")
        return
    results = {}
    for way, label in WAYS.items():
        times = []
        for attempt in range(3):
            out = subprocess.run([sys.executable, __file__, "--camera", str(args.camera), "--one", way],
                                 capture_output=True, text=True, timeout=120).stdout.strip().splitlines()
            last = out[-1] if out else "FAILED"
            if last == "FAILED":
                break
            opened, first, size, fps = last.split()
            times.append(float(first))
            print(f"{label:48s} try {attempt + 1}: opened in {float(opened):5.2f} s, first frame at {float(first):5.2f} s, {size}, {fps} fps")
        if times:
            results[way] = statistics.median(times)
        else:
            print(f"{label:48s} could not open the camera")
    if results:
        best = min(results, key=results.get)
        print()
        for way, t in sorted(results.items(), key=lambda item: item[1]):
            print(f"  {t:5.2f} s  {WAYS[way]}")
        print(f"\nFastest: {WAYS[best]} ({results[best]:.2f} s against {results.get('media_foundation', float('nan')):.2f} s today).")


if __name__ == "__main__":
    main()
