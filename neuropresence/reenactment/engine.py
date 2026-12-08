"""Stage 3: animate the enrolled source face with the live driving face.

The neural networks are LivePortrait's (third_party/LivePortrait). This module
splits their use into "prepare the source once" and "drive one frame", which is
what a live loop needs, and times each part.
"""

import copy
import logging
import math
import os
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import torch

from ..capture.crop import MAX_PICTURE_DIM, limit_size
from ..capture.steady import OneEuro

log = logging.getLogger("neuropresence.reenactment")
TENSORRT_DIR = Path(__file__).resolve().parents[2] / "models" / "tensorrt"  # converted engines, kept between runs
LIVEPORTRAIT_DIR = Path(__file__).resolve().parents[2] / "third_party" / "LivePortrait"
INPUT_SIZE = 256  # LivePortrait network input
OUTPUT_SIZE = 512  # LivePortrait generator output
MAX_SOURCE_DIM = MAX_PICTURE_DIM  # larger source images are scaled down to this
# The keypoints given to the generator are filtered so a still head is drawn still (see capture/steady.py
# for the measurements). The filter lets go as soon as anything moves: mouth sync was unchanged.
KEYPOINT_MIN_CUTOFF_HZ = 2.0
KEYPOINT_BETA = 400.0  # speeds are in keypoint units per second, which are small numbers

# How far the head may turn from its neutral pose. The body in the picture stays still, so a head
# that turns as far as a real one can looks wrong on it: a real neck and shoulders would follow.
# Looked at on a picture turned in steps (8 October 2026): natural up to about 12 degrees of nod
# and 18 of turn; the face stretches from 20 degrees of nod and is distorted at 30 to 45. Movement
# is followed exactly up to the first number, then eases toward the second, which it never passes.
POSE_RANGE_DEG = {"pitch": (8.0, 15.0), "yaw": (12.0, 22.0), "roll": (8.0, 15.0)}
# The nod (pitch) the picture makes, as a share of the person's, inside the natural range. Only the head moves in the
# picture, on a body that stays still, so a nod drawn as large as the person's looks too large: in a Meet call on 8
# December 2026 Zain found the picture "moving too much up and down". Measured on his own recording (900 frames, his
# enrolled picture), the picture did not nod on its own: it followed his nods at full size. The turn to the side and
# the tilt keep the person's size. (Set after the measurement in PROJECT_HISTORY.md, 9 December 2026.)
NOD_GAIN = 0.7

SCALE_RANGE = (0.03, 0.07)  # the same for the size of the head: it does not grow or shrink against the body

# A posture is not a gesture. A nod or a turn should show; leaning back in the chair and staying
# there should not leave the head tilted on a body that never moves, which looks glued on. So a
# pose held beyond the free range becomes, over a few seconds, the new rest position, and the head
# eases back to how it sits in the picture. Movement inside the free range is never touched.
POSTURE_SECONDS = 3.0  # how quickly a held posture becomes the rest position
POSTURE_SETTLED = 0.25  # the easing stops once the head is back within this share of the free range

# The neutral pose is one frame, and one frame can be a poor one: the eyes half shut, the brows down,
# the head a little to one side. Everything after it is measured from that frame, so the picture then
# keeps the opposite look, wide eyes or a tilted head, for as long as the session runs. Seen on a real
# camera on 13 October 2026, twenty minutes into a session: the person sat relaxed and the picture
# stared. So whenever the person is seen at rest (facing the camera, mouth closed, eyes open) for a
# moment, the neutral pose eases toward how they sit and look now, expression included, and the
# picture eases back to itself. Talking, blinking and turning away are not rest and change nothing.
#
# How fast it follows was set on a recording of a person at a real camera (13 October 2026, 56 s:
# sitting, talking, nodding, turning, looking down). Following within four seconds cured a poor
# neutral frame and also ate what the face was doing: a held smile is a closed mouth facing the
# camera too. Expression error 0.040 with it against 0.021 without, mouth agreement 0.88 against
# 0.91. So the expression follows much more slowly than where the head is.
# The mouth. Movement is measured from the neutral pose, so a neutral pose taken with the lips a
# little apart makes every later opening that much smaller. On a recording at a real camera
# (13 October 2026) the lips were 0.04 to 0.09 of the eye span apart in the frame the neutral pose
# was taken from, and the picture then talked with its mouth nearly shut: 0.027 open on average
# against 0.048 at the camera. A closed mouth is the one expression that means the same in the
# picture and at the camera, since a meeting picture is enrolled with its mouth closed. So each
# time the lips are seen closed, the mouth of the neutral pose is brought to that reading.
LIP_KEYPOINTS = [6, 12, 14, 17, 19, 20]  # of the model's 21 keypoints, the ones that carry the mouth
# While the camera's mouth is covered (capture/cover.py) the picture's mouth eases to the neutral pose's, closed,
# and back when it is uncovered: quickly in, so the cover is hardly drawn, and a little slower out.
COVER_IN_SECONDS, COVER_OUT_SECONDS = 0.08, 0.2
LIP_ANCHOR_SECONDS = 0.35  # how quickly: within one closing of the lips between words
# The lips must have been closed this long before the neutral mouth follows them: a pause, not the short
# closings between syllables. Without it (until 9 November 2026), on Zain's speech recording through the live
# pipeline, the neutral mouth drifted toward his speaking mouth and the picture opened its mouth less than he
# did: widest 0.084 against his 0.105 (lip gap over eye span, 90th percentile), open 22% of the time against
# his 30%. Held 0.4 s, with the lips counted as closed below 0.006 (pipeline.py): 0.093 and 26%, close to no
# anchoring at all (0.098, 30%); and a neutral pose taken with the lips 0.054 apart, which without anchoring
# leaves the mouth nearly shut (0.051, 10%), is still repaired (0.095, 26%).
LIP_HOLD_SECONDS = 0.4
LIP_GAIN = 1.0  # the movement of the mouth, as it is read; kept for trials
MOUTH_REPAIR_EASE, MOUTH_REPAIR_SECONDS = 0.10, 0.6  # a neutral mouth that has stopped following is eased right, not snapped

REST_HOLD_SECONDS = 1.5  # at rest for this long before the neutral pose starts to follow
REST_SECONDS = 12.0  # where the head is follows this slowly: a look to one side for a few seconds still shows
REST_EXPRESSION_SECONDS = 30.0  # what the face is doing follows more slowly still: a poor neutral frame is gone in a minute

# The model draws about as sharply as the face crop it is given, and that crop is softened on its way
# down to the model's 256 pixels. Strengthening its edges a little first gives the detail back. Measured
# on five pictures (8 October 2026), as the output's fine detail against the picture's own:
#   as it was 0.73 (worst picture 0.57);  at 0.2: 1.08 (worst 0.87);  at 0.5: 1.58, more than the picture has.
# Identity match to the picture stayed at 0.99. Averaging the picture down more carefully, the "correct"
# way, made the output softer (0.76 of what it was).
#
# It is off (0.0) because it is not free. In the full benchmark, at 0.1 and at 0.2 alike, the head
# tremble went from 0.99 of real video to 1.035, past its target of 1.0, and flicker from 0.75 to 0.81
# and 0.86: a sharper picture shows small movements more. At 0.1 the output keeps 0.93 of the picture's
# detail in place of 0.73. Whether that is worth 4% more tremble is a choice, not a measurement.
SOURCE_SHARPEN = 0.0

# The mouth alone. The generator draws the whole face from a 256 pixel copy of the picture, and the mouth, the
# smallest part that moves most, comes out softest: on Zain's speech recording through the live pipeline (14
# November 2026) the output's mouth had half the fine detail of the picture's (8.4 against 16.7, as the variance
# of the Laplacian), and wide openings showed smeared teeth. So the generator's output is sharpened over the mouth
# only, with a soft mask placed on the picture's own mouth (LivePortrait's landmarks 48 and 66 are its corners,
# 90 and 102 its lips) and wide enough to cover it through the movement the head is allowed (POSE_RANGE_DEG).
# Nothing else in the face changes, so the tremble and flicker of the rest stay as they were.
# Measured on 40 s of that recording (mouth detail; the picture's own mouth has 23.0 on the same box):
#   off 11.7;  0.6: 14.4;  1.0: 16.8;  1.5: 20.3.  The lips against his real ones: r 0.961 off, 0.958 at 1.0.
#   Flicker of the mouth while the lips are shut, as the mean change from frame to frame: 0.90 off, 1.02 at 1.0,
#   1.08 at 1.5; his camera's own mouth 1.71. The upper face 1.11 at every setting. 0.6 ms more a frame.
#   Sharpening the whole picture instead (SOURCE_SHARPEN 0.1) gave the mouth 14.5 and the upper face 1.17.
# 1.0 brings the mouth from half the picture's detail to three quarters of it and leaves the lips as they were.
MOUTH_SHARPEN = 1.0
MOUTH_SHARPEN_SIGMA = 1.5  # pixels of the generator's 512 pixel output
MOUTH_LANDMARKS = (48, 66, 90, 102)


def limited_turn(axis, delta, pose_range_deg, nod_gain=1.0):
    """How far the picture turns on one axis for the person's turn `delta` (degrees from the neutral pose): kept to
    the natural range, and a nod (pitch) made `nod_gain` of the person's."""
    turned = soft_limit(delta, *pose_range_deg[axis])
    return turned * nod_gain if axis == "pitch" else turned


def soft_limit(value, free, most):
    """`value` unchanged while within `free` of zero, then easing toward `most`, which it never passes."""
    over = value.abs() - free
    eased = free + (most - free) * torch.tanh(over.clamp(min=0.0) / (most - free))
    return torch.where(over > 0, eased * value.sign(), value)


class SourceError(ValueError):
    """The source image cannot be used (no face found)."""




def _load_liveportrait(root):
    weights = root / "pretrained_weights" / "liveportrait" / "base_models" / "warping_module.pth"
    if not weights.exists():
        raise FileNotFoundError(
            f"LivePortrait is not set up at {root}. Run: python scripts/setup_liveportrait.py"
        )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.config.crop_config import CropConfig
    from src.config.inference_config import InferenceConfig
    from src.live_portrait_wrapper import LivePortraitWrapper
    from src.utils.camera import get_rotation_matrix
    from src.utils.cropper import Cropper

    return CropConfig, InferenceConfig, LivePortraitWrapper, get_rotation_matrix, Cropper


class _HalfPrecision(torch.nn.Module):
    """Runs a network with half-precision weights and gives its results back in full precision.

    LivePortrait's own half-precision switch keeps the weights in full precision and converts them
    on every call. Converting once is faster (measured on the RTX 5050: render 93 to 86 ms) and
    changes the picture by 0.15 of 255 on average. Only the networks that draw the picture run in
    half precision; reading the movement, and the keypoint arithmetic, stay in full precision.
    """

    def __init__(self, network):
        super().__init__()
        self.network = network.half()

    def forward(self, *args, **kwargs):
        def half(value):
            return value.half() if torch.is_tensor(value) and value.is_floating_point() else value

        def full(value):
            if torch.is_tensor(value):
                return value.float()
            if isinstance(value, dict):
                return {key: full(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return type(value)(full(item) for item in value)
            return value

        return full(self.network(*[half(arg) for arg in args], **{key: half(arg) for key, arg in kwargs.items()}))


class ReenactmentEngine:
    def __init__(self, liveportrait_dir=LIVEPORTRAIT_DIR, half_precision=True, compile_networks=False, tensorrt=False,
                 int8=True):
        """With `tensorrt`, the two networks that draw run through TensorRT; with `int8` their heaviest layers also run
        in 8 bit (quantize.py) unless NEUROPRESENCE_INT8=0 is set. Whatever fails falls back to 16 bit."""
        self._int8 = int8 and os.environ.get("NEUROPRESENCE_INT8", "1") != "0"
        self.precision = None  # "int8" or "half", once TensorRT runs the networks that draw
        # How much of the card was free before anything was loaded: the engine's own use is measured from it.
        self._gpu_free_before = torch.cuda.mem_get_info()[0] if torch.cuda.is_available() else None
        CropConfig, InferenceConfig, Wrapper, self._rotation, Cropper = _load_liveportrait(
            Path(liveportrait_dir)
        )
        self._crop_cfg = CropConfig()
        # The wrapper's own half-precision switch stays off: see _HalfPrecision.
        self._wrapper = Wrapper(InferenceConfig(flag_use_half_precision=False))
        if half_precision and torch.cuda.is_available():
            # Only the two networks that draw the picture. The one that reads the movement stays in full
            # precision: in half precision its readings were noisier, and the benchmark showed it at once
            # (tremble 0.98 to 1.46, flicker 0.73 to 1.12, mouth correlation 0.96 to 0.93).
            for name in ("warping_module", "spade_generator"):
                setattr(self._wrapper, name, _HalfPrecision(getattr(self._wrapper, name)))
        self._device = self._wrapper.device
        self.compiled = False  # True once the two heavy networks have been compiled for this GPU
        self.accelerated = None  # "tensorrt" or "compiled" once the two networks that draw have been made faster
        if tensorrt and half_precision and torch.cuda.is_available():
            self._use_tensorrt()
        if self.accelerated is None and compile_networks and torch.cuda.is_available():
            self._compile()
        # The cropper runs once per source, so the CPU is fast enough, and it
        # avoids ONNX Runtime's GPU build, which needs CUDA libraries PyTorch lacks.
        self._cropper = Cropper(crop_cfg=self._crop_cfg, flag_force_cpu=True)
        self._source = None
        self._reference = None
        self.resting = False  # set by the pipeline for each frame: is the person at rest in it?
        self.lip_gain = LIP_GAIN
        self.nod_gain = NOD_GAIN
        self.anchor_lips = False  # the picture's mouth is closed: closed lips at the camera are the same expression
        self.lips_closed = False  # set by the pipeline for each frame: are the lips closed in it?
        self.mouth_covered = False  # set by the pipeline for each frame: is the mouth covered at the camera?
        self._cover_share, self._cover_at = 0.0, None  # how far the picture's mouth is held at the neutral one
        self._lips_at = None
        self._rest_since = self._rest_at = None
        self._paste = None
        self._gpu = None
        self._stitcher = None  # LivePortrait's stitching network, on the CPU (see _info)
        self.source_frame = None  # the full source image, shown as the static fallback frame
        self.source_crop = None  # 512x512 BGR face crop that the networks animate
        self._last_out = None  # the generator's latest output, still on the GPU
        self.mouth_sharpen = MOUTH_SHARPEN
        self._mouth = self._mouth_kernel = None  # the mask over the picture's mouth, and the blur to sharpen with
        self.last_timing_ms = {}
        self.last_motion = {}
        self._steady = OneEuro(KEYPOINT_MIN_CUTOFF_HZ, KEYPOINT_BETA)
        self._posture_at = None  # when the posture was last looked at
        self._settling = False  # True while a held posture is being taken as the new rest position
        # The generic defaults, until (and unless) calibrate_pose_range fits them to this person.
        self.pose_range_deg = dict(POSE_RANGE_DEG)
        self.scale_range = SCALE_RANGE

    def calibrate_pose_range(self, *, yaw_extreme_deg=None, pitch_up_extreme_deg=None, pitch_down_extreme_deg=None):
        """Replace the generic pose-range clamp with one fitted to this person's own registered
        poses, instead of the default (set by looking at one person's picture turned in steps).

        Each `most` is set to the angle this person actually showed, turned to the side or tilted
        up/down during enrolment (see enrolment/checks.py: left/right register yaw, up/down
        register pitch). `free`, the range followed exactly before easing starts, keeps the same
        ratio to `most` that the default pair had, so a person who turns further also gets to move
        further before the engine starts easing them to a stop, rather than everyone easing at the
        same fixed angle regardless of their own range.

        An axis whose extreme is not given (None) keeps whatever it already had: this can be
        called once per registered pose as it comes in, or once with everything at the end.
        """
        updated = dict(self.pose_range_deg)
        if yaw_extreme_deg is not None:
            most = max(abs(yaw_extreme_deg), POSE_RANGE_DEG["yaw"][0])
            updated["yaw"] = (most * (POSE_RANGE_DEG["yaw"][0] / POSE_RANGE_DEG["yaw"][1]), most)
        if pitch_up_extreme_deg is not None or pitch_down_extreme_deg is not None:
            most = max(abs(pitch_up_extreme_deg or 0.0), abs(pitch_down_extreme_deg or 0.0), POSE_RANGE_DEG["pitch"][0])
            updated["pitch"] = (most * (POSE_RANGE_DEG["pitch"][0] / POSE_RANGE_DEG["pitch"][1]), most)
        self.pose_range_deg = updated

    def reset_pose_range(self):
        """Back to the generic range: the engine is about to draw someone else."""
        self.pose_range_deg = dict(POSE_RANGE_DEG)

    def _use_tensorrt(self):
        """Run the warping network and the generator through TensorRT (see accelerate.py for the measurements).

        The first time on a machine this converts them, which takes about a minute and a half;
        after that the converted engines are loaded from models/tensorrt. If TensorRT is not
        installed or the conversion fails, the networks are left as they were.
        """
        w = self._wrapper
        try:
            from .accelerate import to_tensorrt, to_tensorrt_int8

            kept = w.warping_module, w.spade_generator
            # 8 bit first; if that does not convert or run on this machine, 16 bit as before.
            for precision, convert in (("int8", to_tensorrt_int8), ("half", to_tensorrt)):
                if precision == "int8" and not self._int8:
                    continue
                try:
                    warping, generator = convert(kept[0].network, kept[1].network, TENSORRT_DIR)
                    feature = torch.zeros(1, 32, 16, 64, 64, device=self._device)
                    keypoints = torch.rand(1, 21, 3, device=self._device) * 0.2
                    w.warping_module, w.spade_generator = warping, generator
                    out = w.warp_decode(feature, keypoints, keypoints * 1.01)["out"]  # prove it runs before relying on it
                    torch.cuda.synchronize()
                    if not torch.isfinite(out).all():
                        raise RuntimeError("the networks gave numbers that are not finite")
                    self.precision = precision
                    break
                except Exception as err:
                    w.warping_module, w.spade_generator = kept
                    if precision == "half":
                        raise
                    log.warning("The 8-bit layers are not used: %s", (str(err).splitlines() or [type(err).__name__])[0][:200])
            self.accelerated = "tensorrt"
        except Exception as err:
            log.warning("TensorRT is not used: %s", (str(err).splitlines() or [type(err).__name__])[0][:200])
            return
        # The network that reads the movement, separately: if it does not convert, the other two still run fast.
        reader = w.motion_extractor
        try:
            from .accelerate import motion_to_tensorrt

            w.motion_extractor = motion_to_tensorrt(reader, TENSORRT_DIR)
            w.get_kp_info(torch.rand(1, 3, 256, 256, device=self._device))
            torch.cuda.synchronize()
        except Exception as err:
            w.motion_extractor = reader
            log.warning("The movement reader stays in PyTorch: %s", (str(err).splitlines() or [type(err).__name__])[0][:200])

    def _compile(self):
        """Compile the warping network and the generator for this GPU: about a minute, once per start.

        Measured on the RTX 5050: render 85 to 66 ms, the picture changed by 0.19 of 255. PyTorch's
        compiler needs Triton, which on Windows comes from the triton-windows package. If it is
        missing or the compile fails, the networks are left as they were and the engine still works.
        """
        w = self._wrapper
        heavy = [m.network if isinstance(m, _HalfPrecision) else m for m in (w.warping_module, w.spade_generator)]
        kept = [(holder, holder.network) for holder in (w.warping_module, w.spade_generator) if isinstance(holder, _HalfPrecision)]
        if len(kept) != 2:
            return  # only the half-precision arrangement has been measured
        try:
            for holder, network in kept:
                holder.network = torch.compile(network)
            feature = torch.zeros(1, 32, 16, 64, 64, device=self._device)
            keypoints = torch.rand(1, 21, 3, device=self._device) * 0.2
            for _ in range(3):  # the first call does the compiling; the next ones settle it
                w.warp_decode(feature, keypoints, keypoints * 1.01)
            torch.cuda.synchronize()
            self.compiled = True
            self.accelerated = "compiled"
        except Exception as err:
            for (holder, _), network in zip(kept, heavy):
                holder.network = network
            log.warning("The networks could not be compiled and run as they are: %s", str(err).splitlines()[0][:200])

    def set_source(self, image_bgr):
        """Crop the source face and cache everything that does not change per frame."""
        image_bgr = limit_size(image_bgr, MAX_SOURCE_DIM)
        rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
        found = self._cropper.crop_source_image(rgb, self._crop_cfg)
        if found is None:
            raise SourceError("No face found in the source image.")
        # Re-crop with the frame edge repeated outward. LivePortrait fills the
        # part of the crop that lies outside the image with black, and that
        # black band then gets warped into view when the head moves.
        to_crop, to_frame = found["M_o2c"][:2], found["M_c2o"][:2]
        crop_rgb = cv2.warpAffine(rgb, to_crop, (OUTPUT_SIZE, OUTPUT_SIZE),
                                  flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        w = self._wrapper
        small = cv2.resize(crop_rgb, (INPUT_SIZE, INPUT_SIZE), interpolation=cv2.INTER_AREA).astype(np.float32)
        small += SOURCE_SHARPEN * (small - cv2.GaussianBlur(small, (0, 0), 1.0))  # see SOURCE_SHARPEN
        source = w.prepare_source(np.clip(small, 0, 255).astype(np.uint8))
        info = self._info(source)
        keypoints = w.transform_keypoint(info)
        self._source = {
            "info": info,
            "canonical_kp": info["kp"],
            "rotation": self._rotation(info["pitch"], info["yaw"], info["roll"]),
            "feature": w.extract_feature_3d(source),
            "kp": keypoints,  # for the arithmetic, on the CPU ...
            "kp_device": keypoints.to(self._device),  # ... and where the networks are
        }
        self.source_frame = image_bgr
        self.source_crop = cv2.cvtColor(crop_rgb, cv2.COLOR_RGB2BGR)
        self._paste = self._prepare_paste_back(image_bgr, to_frame)
        self._mouth, self._mouth_kernel = self._mouth_weight(found.get("lmk_crop"), to_crop), None
        self._gpu = None  # the GPU's copy of it, made when first needed
        self.reset_reference()

    @staticmethod
    def _mouth_weight(landmarks, to_crop):
        """A soft mask over the picture's mouth in the generator's 512 pixel output, 1 at its middle, or None."""
        if landmarks is None or len(landmarks) <= max(MOUTH_LANDMARKS):
            return None
        points = np.asarray(landmarks, np.float64)[list(MOUTH_LANDMARKS)] @ to_crop[:, :2].T + to_crop[:, 2]
        centre = points.mean(axis=0)
        width = float(np.linalg.norm(points[1] - points[0]))
        if width < 4.0:
            return None
        # Wider than the mouth and reaching below it: the lower lip and the chin move most when it opens.
        ys, xs = np.mgrid[0:OUTPUT_SIZE, 0:OUTPUT_SIZE].astype(np.float64)
        dx, dy = (xs - centre[0]) / (0.95 * width), (ys - centre[1] - 0.15 * width) / (0.75 * width)
        return np.exp(-((dx ** 2 + dy ** 2) ** 2)).astype(np.float32)

    def _sharpen_mouth(self, out):
        """Sharpen the generator's output (1x3x512x512, 0 to 1) over the mouth only (see MOUTH_SHARPEN)."""
        if not self.mouth_sharpen or self._mouth is None:
            return out
        if self._mouth_kernel is None or self._mouth_kernel[0].device != out.device:
            radius = int(math.ceil(3 * MOUTH_SHARPEN_SIGMA))
            taps = torch.exp(-torch.arange(-radius, radius + 1, dtype=torch.float32) ** 2 / (2 * MOUTH_SHARPEN_SIGMA ** 2))
            taps = (taps / taps.sum()).to(out.device)
            self._mouth_kernel = (taps.view(1, 1, 1, -1).repeat(3, 1, 1, 1), taps.view(1, 1, -1, 1).repeat(3, 1, 1, 1),
                                  torch.from_numpy(self._mouth).to(out.device)[None, None], radius)
        across, down, weight, radius = self._mouth_kernel
        image = out.float()
        blurred = torch.nn.functional.pad(image, (radius, radius, 0, 0), mode="reflect")
        blurred = torch.nn.functional.conv2d(blurred, across, groups=3)
        blurred = torch.nn.functional.pad(blurred, (0, 0, radius, radius), mode="reflect")
        blurred = torch.nn.functional.conv2d(blurred, down, groups=3)
        return (image + self.mouth_sharpen * weight * (image - blurred)).clamp_(0.0, 1.0).to(out.dtype)

    def _prepare_paste_back(self, frame_bgr, to_frame):
        """Precompute how the animated crop is blended back into the source frame.

        Only the rectangle the crop covers is touched each frame; the rest of
        the frame is the untouched source, so the background cannot drift.
        """
        h, w = frame_bgr.shape[:2]
        mask = self._wrapper.inference_cfg.mask_crop.astype(np.float32) / 255.0
        mask_frame = cv2.warpAffine(mask, to_frame, (w, h), flags=cv2.INTER_LINEAR)
        ys, xs = np.nonzero(mask_frame.max(axis=2) > 0)
        if len(xs) == 0:
            raise SourceError("The face crop does not overlap the source image.")
        x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
        mask_roi = mask_frame[y0:y1, x0:x1]
        to_roi = to_frame.copy()
        to_roi[:, 2] -= (x0, y0)
        return {
            "roi": (x0, y0, x1, y1),
            "to_roi": to_roi,
            "mask": mask_roi,
            "background": (1.0 - mask_roi) * frame_bgr[y0:y1, x0:x1].astype(np.float32),
        }

    @property
    def last_crop(self):
        """The generator's 512x512 output for the latest driven frame, as a BGR picture."""
        if self._last_out is None:
            return None
        return cv2.cvtColor(self._wrapper.parse_output(self._last_out)[0], cv2.COLOR_RGB2BGR)

    def _prepare_compose(self):
        """What the GPU needs to blend the generator's output into the frame: done once per picture.

        The same arithmetic as _paste_back, on the GPU: for every pixel of the region the face
        covers, where in the 512x512 output it comes from, the blending mask, and the part of the
        frame that shows through. Blending there and bringing back one finished region is faster
        than bringing the output back and blending on the CPU.
        """
        p = self._paste
        x0, y0, x1, y1 = p["roi"]
        to_crop = cv2.invertAffineTransform(p["to_roi"])
        xs, ys = np.meshgrid(np.arange(x1 - x0, dtype=np.float32), np.arange(y1 - y0, dtype=np.float32))
        u = to_crop[0, 0] * xs + to_crop[0, 1] * ys + to_crop[0, 2]
        v = to_crop[1, 0] * xs + to_crop[1, 1] * ys + to_crop[1, 2]
        # grid_sample wants positions from -1 to 1 across the picture, measured at pixel centres.
        grid = np.stack([(2.0 * u + 1.0) / OUTPUT_SIZE - 1.0, (2.0 * v + 1.0) / OUTPUT_SIZE - 1.0], axis=-1)
        chw = lambda image: torch.from_numpy(np.ascontiguousarray(image.transpose(2, 0, 1))).to(self._device)[None]  # noqa: E731
        return {"grid": torch.from_numpy(grid).to(self._device)[None], "mask": chw(p["mask"]) * 255.0,
                "background": chw(p["background"])}

    def _compose(self, out):
        """Blend the generator's output (1x3x512x512, RGB, 0 to 1, on the GPU) into the source frame."""
        if self._gpu is None:
            self._gpu = self._prepare_compose()
        g = self._gpu
        bgr = out[:, [2, 1, 0]].clamp(0.0, 1.0).float()
        warped = torch.nn.functional.grid_sample(bgr, g["grid"], mode="bilinear", padding_mode="zeros", align_corners=False)
        region = (g["mask"] * warped + g["background"]).clamp_(0.0, 255.0).to(torch.uint8)
        # Put into picture order on the GPU, so that what comes back is one solid block. Brought back
        # in the networks' order and copied in from there, this step took 3.4 ms on a 960 x 1280 picture.
        blended = region[0].permute(1, 2, 0).contiguous().cpu().numpy()
        if blended.shape == self.source_frame.shape:
            return blended  # the region is the whole picture
        x0, y0, x1, y1 = self._paste["roi"]
        frame = self.source_frame.copy()
        frame[y0:y1, x0:x1] = blended
        return frame

    def _paste_back(self, crop_bgr):
        p = self._paste
        x0, y0, x1, y1 = p["roi"]
        warped = cv2.warpAffine(crop_bgr, p["to_roi"], (x1 - x0, y1 - y0), flags=cv2.INTER_LINEAR)
        frame = self.source_frame.copy()
        frame[y0:y1, x0:x1] = (p["mask"] * warped + p["background"]).astype(np.uint8)
        return frame

    def clear_source(self):
        """Forget the source picture. drive() cannot be used until set_source() is called again."""
        self._source = self._paste = self._reference = None
        self.source_frame = self.source_crop = self._last_out = None
        self._mouth = self._mouth_kernel = None

    def reset_reference(self):
        """Forget the neutral driving pose; the next driven frame becomes the new neutral."""
        self._reference = None
        self._steady.reset()
        self._posture_at, self._settling = None, False
        self._rest_since = self._rest_at = None

    def set_reference(self, driving_face_bgr):
        """Declare this cropped driving face to be the neutral pose.

        When the source picture was taken from the camera, passing the same
        frame here makes the output start exactly on the source: every later
        movement is then measured from the pose the picture itself shows.
        """
        info, rotation = self._read_motion(driving_face_bgr)
        self._reference = {"info": info, "rotation": rotation}
        self._steady.reset()
        self._posture_at, self._settling = None, False
        self._rest_since = self._rest_at = None

    def repair_mouth(self, how):
        """Ask for the neutral mouth to be put right, as server/mouth.py finds it has stopped following.

        "open": the picture's mouth stands open while the person's is closed, so the neutral mouth goes to how their
        closed mouth reads now. "shut": it stays shut while they speak, so it goes to how their mouth last read closed.
        Done by the drawing thread, eased over a fraction of a second."""
        self._mouth_repair = how

    def _repair_lips(self, driving, now, last):
        how, self._mouth_repair = getattr(self, "_mouth_repair", None), None
        if how is not None and self.anchor_lips and self._reference is not None:
            mouth = driving["exp"][:, LIP_KEYPOINTS] if how == "open" and self.lips_closed else getattr(self, "_closed_mouth", None)
            if mouth is not None:
                self._mouth_to = (mouth.clone(), now + MOUTH_REPAIR_SECONDS)
        target = getattr(self, "_mouth_to", None)
        if target is None or self._reference is None:
            return
        mouth, until = target
        elapsed = 0.05 if last is None else min(max(now - last, 0.0), 0.2)
        rest = self._reference["info"]
        expression = rest["exp"].clone()
        expression[:, LIP_KEYPOINTS] += (mouth - expression[:, LIP_KEYPOINTS]) * (1.0 - math.exp(-elapsed / MOUTH_REPAIR_EASE))
        self._reference = {"info": {**rest, "exp": expression}, "rotation": self._reference["rotation"]}
        if now >= until:
            self._mouth_to = None

    def _follow_lips(self, driving, at):
        """While the lips are closed at the camera, bring the mouth of the neutral pose to how it reads now."""
        now = time.perf_counter() if at is None else at
        last, self._lips_at = getattr(self, "_lips_at", None), now
        if getattr(self, "mouth_covered", False):  # what the camera shows of the mouth is the cover: nothing to follow
            self._lips_closed_since = None
            return
        self._repair_lips(driving, now, last)
        if not (self.anchor_lips and self.lips_closed):
            self._lips_closed_since = None
            return
        if getattr(self, "_lips_closed_since", None) is None:
            self._lips_closed_since = now
        if last is None or now - self._lips_closed_since < LIP_HOLD_SECONDS:
            return  # closed for a moment only, between two syllables: not a mouth at rest
        self._closed_mouth = driving["exp"][:, LIP_KEYPOINTS].clone()  # how their mouth reads closed, for a repair
        share = 1.0 - math.exp(-min(max(now - last, 0.0), 0.5) / LIP_ANCHOR_SECONDS)
        rest = self._reference["info"]
        mouth = rest["exp"].clone()
        mouth[:, LIP_KEYPOINTS] += (driving["exp"][:, LIP_KEYPOINTS] - mouth[:, LIP_KEYPOINTS]) * share
        self._reference = {"info": {**rest, "exp": mouth}, "rotation": self._reference["rotation"]}

    def _follow_rest(self, driving, at):
        """While the person is at rest, let the neutral pose ease toward how they sit and look now."""
        now = time.perf_counter() if at is None else at
        last, self._rest_at = getattr(self, "_rest_at", None), now
        if not self.resting:
            self._rest_since = None
            return
        # A covered mouth is not part of how the person looks at rest: on 9 October 2026 a cover taken into the
        # neutral pose left the picture's mouth off once it was taken away.
        covered = getattr(self, "mouth_covered", False)
        keys = ("pitch", "yaw", "roll", "t", "scale") if covered else ("pitch", "yaw", "roll", "t", "scale", "exp")
        if getattr(self, "_rest_since", None) is None:
            self._rest_since = now
        if last is None or now - self._rest_since < REST_HOLD_SECONDS:
            return
        elapsed = min(max(now - last, 0.0), 0.5)
        rest = self._reference["info"]
        moved = dict(rest)
        for key in keys:
            if key in rest and key in driving:
                share = 1.0 - math.exp(-elapsed / (REST_EXPRESSION_SECONDS if key == "exp" else REST_SECONDS))
                moved[key] = rest[key] + (driving[key] - rest[key]) * share
        self._reference = {"info": moved, "rotation": self._rotation(moved["pitch"], moved["yaw"], moved["roll"])}

    def _follow_posture(self, driving, at):
        """Let a posture held beyond the free range become the rest position, a little each frame."""
        now = time.perf_counter() if at is None else at
        elapsed = 0.0 if self._posture_at is None else min(max(now - self._posture_at, 0.0), 0.5)
        self._posture_at = now
        rest = self._reference["info"]
        # How far the head is from rest on its worst axis, in free ranges: above 1 it is outside.
        away = max(float((driving[axis] - rest[axis]).abs().max()) / self.pose_range_deg[axis][0] for axis in self.pose_range_deg)
        if away > 1.0:
            self._settling = True
        elif away < POSTURE_SETTLED:
            self._settling = False
        if not self._settling or elapsed == 0.0:
            return
        share = 1.0 - math.exp(-elapsed / POSTURE_SECONDS)
        moved = dict(rest)
        for key in ("pitch", "yaw", "roll", "t", "scale"):  # where the head is, not what the face is doing
            moved[key] = rest[key] + (driving[key] - rest[key]) * share
        self._reference = {"info": moved, "rotation": self._rotation(moved["pitch"], moved["yaw"], moved["roll"])}

    def _info(self, face):
        """What the network that reads the movement finds in a face, brought to the CPU.

        Everything that is done with these few numbers afterwards (the turn, the limits, the
        stitching) is arithmetic on 21 keypoints. On the GPU every small step of it costs more in
        handing over than in work: 3.9 ms a frame, against 1.3 ms here, measured on 11 October 2026
        with the same picture drawn. Only the finished keypoints go back to the GPU.
        """
        return {key: value.cpu() for key, value in self._wrapper.get_kp_info(face).items() if isinstance(value, torch.Tensor)}

    def _read_motion(self, driving_face_bgr):
        face = driving_face_bgr
        if face.shape[:2] != (INPUT_SIZE, INPUT_SIZE):
            face = cv2.resize(face, (INPUT_SIZE, INPUT_SIZE), interpolation=cv2.INTER_AREA)
        info = self._info(self._wrapper.prepare_source(cv2.cvtColor(face, cv2.COLOR_BGR2RGB)))
        return info, self._rotation(info["pitch"], info["yaw"], info["roll"])

    def _stitch(self, kp_source, kp_driving):
        """LivePortrait's stitching step (live_portrait_wrapper.py: stitching), with its small network on the CPU."""
        networks = self._wrapper.stitching_retargeting_module
        if networks is None:
            return kp_driving
        if self._stitcher is None:
            self._stitcher = copy.deepcopy(networks["stitching"]).cpu().float().eval()
        count = kp_source.shape[1]
        with torch.no_grad():
            delta = self._stitcher(torch.cat([kp_source.reshape(1, -1), kp_driving.reshape(1, -1)], dim=1))
        stitched = kp_driving + delta[..., :3 * count].reshape(1, count, 3)
        stitched[..., :2] += delta[..., 3 * count:3 * count + 2].reshape(1, 1, 2)
        return stitched

    def read(self, driving_face_bgr):
        """Read the movement from a driving face crop, to be handed to drive() as `motion`.

        It does not depend on the picture being animated, so the live session does it on the
        tracking thread while the GPU is still drawing the frame before.
        """
        return self._read_motion(driving_face_bgr)

    def source_reading(self):
        """The movement the picture itself shows, as read() returns a reading.

        Driven with it, the engine draws the picture as it is. When the voice drives the picture
        (neuropresence/speech), the movement is made by changing this reading a little.
        """
        if self._source is None:
            raise RuntimeError("Call set_source() before source_reading().")
        info = self._source["info"]
        return {key: info[key].clone() for key in ("pitch", "yaw", "roll", "t", "exp", "scale")}, self._source["rotation"]

    def rotation(self, pitch, yaw, roll):
        """The engine's rotation for head angles in degrees, as readings carry them."""
        return self._rotation(pitch, yaw, roll)

    def between(self, before, after, share):
        """The movement part of the way from one reading to a later one: 0 is the first, 1 the second.

        Readings are what read() returns. The live session uses this to show the movement as it
        was at a moment between two camera frames (see pipeline.py: motion_at).
        """
        if share >= 1.0:
            return after
        if share <= 0.0:
            return before
        info = {key: torch.lerp(value, after[0][key], share) for key, value in before[0].items()}
        return info, self._rotation(info["pitch"], info["yaw"], info["roll"])

    def drive(self, driving_face_bgr, at=None, steady=False, limit=False, motion=None):
        """Animate the source with one cropped driving face.

        Returns the source frame (same size as the source image, BGR) with the
        animated face blended in. Motion is relative: the source moves by how
        much the driving face has moved since the reference frame, so the two
        faces need not match in pose or framing.

        With steady=True the keypoints are filtered over time, so a head that is
        still is drawn still; `at` is when the frame was taken, in seconds.
        With limit=True the head keeps to the range that looks right on a still
        body (POSE_RANGE_DEG): inside it nothing changes.
        """
        if self._source is None:
            raise RuntimeError("Call set_source() before drive().")
        w, s = self._wrapper, self._source

        start = self._now()
        driving, rotation = motion if motion is not None else self._read_motion(driving_face_bgr)
        if rotation.is_cuda:  # a reading handed in from elsewhere: the arithmetic is done on the CPU
            driving, rotation = {key: value.cpu() for key, value in driving.items()}, rotation.cpu()
        if self._reference is None:
            self._reference = {"info": driving, "rotation": rotation}
        if limit:
            self._follow_posture(driving, at)
        self._follow_rest(driving, at)
        self._follow_lips(driving, at)
        ref = self._reference

        size = driving["scale"] / ref["info"]["scale"]
        if limit:
            turned = {axis: ref["info"][axis] + limited_turn(axis, driving[axis] - ref["info"][axis],
                                                             self.pose_range_deg, self.nod_gain)
                      for axis in self.pose_range_deg}
            rotation = self._rotation(turned["pitch"], turned["yaw"], turned["roll"])
            size = 1.0 + soft_limit(size - 1.0, *self.scale_range)
        rotation_new = (rotation @ ref["rotation"].permute(0, 2, 1)) @ s["rotation"]
        expression = driving["exp"] - ref["info"]["exp"]
        held = self._covering(at)
        if self.lip_gain != 1.0 or held > 0.0:
            expression = expression.clone()
            expression[:, LIP_KEYPOINTS] *= self.lip_gain * (1.0 - held)
        expression_new = s["info"]["exp"] + expression
        scale_new = s["info"]["scale"] * size
        shift_new = s["info"]["t"] + (driving["t"] - ref["info"]["t"])
        shift_new[..., 2] = 0
        # How far the driving face has moved from its neutral pose (for logs and limits).
        self.last_motion = {
            "shift_x": float(driving["t"][0, 0] - ref["info"]["t"][0, 0]),
            "shift_y": float(driving["t"][0, 1] - ref["info"]["t"][0, 1]),
            "scale": float(driving["scale"][0, 0] / ref["info"]["scale"][0, 0]),
            "pitch_deg": float(driving["pitch"][0, 0] - ref["info"]["pitch"][0, 0]),
            "yaw_deg": float(driving["yaw"][0, 0] - ref["info"]["yaw"][0, 0]),
        }
        kp_driving = scale_new * (s["canonical_kp"] @ rotation_new + expression_new) + shift_new
        kp_driving = self._stitch(s["kp"], kp_driving)
        if steady:
            held = self._steady(kp_driving.numpy(), time.perf_counter() if at is None else at)
            kp_driving = torch.as_tensor(held, dtype=kp_driving.dtype)
        kp_driving = kp_driving.to(self._device)
        motion_done = self._now()

        out = self._sharpen_mouth(w.warp_decode(s["feature"], s["kp_device"], kp_driving)["out"])
        render_done = self._now()

        self._last_out = out
        frame = self._compose(out) if out.is_cuda else self._paste_back(self.last_crop)
        self.last_timing_ms = {
            "motion": (motion_done - start) * 1000,
            "render": (render_done - motion_done) * 1000,
            "compose": (time.perf_counter() - render_done) * 1000,
        }
        return frame

    def _covering(self, at):
        """How far the picture's mouth is held at the neutral pose's now: 1 while the camera's mouth has been covered
        for a moment, 0 while it has been uncovered, eased between."""
        now = time.perf_counter() if at is None else at
        covered, before = getattr(self, "mouth_covered", False), getattr(self, "_cover_at", None)
        elapsed = 0.0 if before is None else min(max(now - before, 0.0), 0.5)
        self._cover_at = now
        self._cover_share = getattr(self, "_cover_share", 0.0)
        goal = 1.0 if covered else 0.0
        if self._cover_share != goal:
            ease = COVER_IN_SECONDS if covered else COVER_OUT_SECONDS
            self._cover_share += (goal - self._cover_share) * (1.0 - math.exp(-elapsed / ease))
            if abs(goal - self._cover_share) < 0.01:
                self._cover_share = goal
        return self._cover_share

    @staticmethod
    def _now():
        # GPU calls return before the work finishes; wait so timings are real.
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        return time.perf_counter()

    def gpu_memory_gb(self):
        """GPU memory the engine holds, in GB, as the driver sees it.

        PyTorch's own count leaves out what TensorRT holds, so this is the drop in the card's free
        memory since the engine began loading. Other programs that start or stop meanwhile shift it.
        """
        if self._gpu_free_before is None:
            return 0.0
        return max(0.0, (self._gpu_free_before - torch.cuda.mem_get_info()[0]) / 1024**3)

    @staticmethod
    def peak_vram_gb():
        if not torch.cuda.is_available():
            return 0.0
        return torch.cuda.max_memory_allocated() / 1024**3
