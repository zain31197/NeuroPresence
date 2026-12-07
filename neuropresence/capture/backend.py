"""How the camera is opened on Windows, so that it opens in under a second rather than half a minute.

OpenCV opens a Windows camera through Media Foundation, which by default first sets up its "hardware
transforms". On our PC (Camo as the webcam, RTX 5050) that took 25 seconds every time a camera was opened, and
every session and every check opens one. With the transforms off, the same camera opened in 0.36 s and gave its
first frame at 0.93 s, still at 1280 x 720 and 30 frames a second. DirectShow took 2.6 s and did not report
its frame rate. Measured with scripts/time_camera.py, three tries each, 7 December 2026.

The switch is an environment variable that Media Foundation reads when it opens a camera, so it is set before
any camera is opened: when the package is imported, and again in camera.py. A value already set by the user is
left as it is. Elsewhere than Windows nothing changes: Linux opens cameras through V4L2.
"""

import os
import sys

HW_TRANSFORMS = "OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS"


def open_cameras_quickly():
    if sys.platform == "win32":
        os.environ.setdefault(HW_TRANSFORMS, "0")
