"""The web server, run with stand-ins for the camera, the tracker and the engine."""

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from neuropresence.capture import TrackResult, TrackStatus
from neuropresence.capture.feed import FeedFrame
from neuropresence.consent import is_marked
from neuropresence.enrolment import checks as limits
from neuropresence.enrolment import POSE_KEYS, make_candidate, prepare
from neuropresence.identity import SAME_PERSON_CSIM, IdentityGuard
from neuropresence.server import create_app
from neuropresence.server.metrics import MetricsWindow
from neuropresence.server.runtime import Runtime
from neuropresence.server.session import FramePair, SessionError
from neuropresence.server.stream import pack_frame, unpack_frame
from neuropresence.server.watchdog import DelayWatchdog

FACE_BOX = (220, 75, 200, 215)  # x, y, w, h: one well-placed face in a 640 x 360 picture


def well_lit_picture(seed=0):
    """A stand-in for a good camera frame: broad light and shade with fine detail on top."""
    ys, xs = np.mgrid[0:360, 0:640]
    grey = 128 + 45 * np.sin(xs / 10.0) * np.cos(ys / 12.0) + np.random.default_rng(seed).integers(-20, 21, (360, 640))
    return np.repeat(np.clip(grey, 0, 255).astype(np.uint8)[:, :, None], 3, axis=2)


FRAME = well_lit_picture()
FLAT = np.full((360, 640, 3), 120, dtype=np.uint8)  # no detail at all: fails the light and sharpness checks


class FakeFeed:
    """Hands out a new frame every few milliseconds."""

    is_camera = True
    lag = 0.0  # set to hand out frames that are already this many seconds old

    def __init__(self):
        self.index = -1
        self.ended = False
        self.closed = False

    silent_since = None  # set to a time to make the camera give nothing from then on, as a phone may

    def read(self, after_index=-1, timeout=1.0):
        if self.silent_since is not None:
            time.sleep(min(timeout, 0.05))
            return None
        time.sleep(0.005)
        self.index += 2  # every other frame is "dropped"
        return FeedFrame(FRAME.copy(), self.index, time.perf_counter() - self.lag)

    @property
    def silent_seconds(self):
        return 0.0 if self.silent_since is None else time.perf_counter() - self.silent_since

    def close(self):
        self.closed = True


class FakeTracker:
    """Always finds the same well-placed face, unless told otherwise."""

    status = TrackStatus.OK
    yaw = 0.0
    pitch = 0.0
    blink = 0.1
    jaw = 0.25

    def process(self, frame):
        if self.status is not TrackStatus.OK:
            return TrackResult(self.status, 1.0)
        x, y, w, h = FACE_BOX
        rng = np.random.default_rng(1)
        points = np.column_stack([rng.uniform(x, x + w, 478), rng.uniform(y, y + h, 478)]).astype(np.float32)
        points[:4] = [(x, y), (x + w, y), (x, y + h), (x + w, y + h)]
        middle = x + w / 2
        points[limits.UPPER_LIP], points[limits.LOWER_LIP] = (middle, y + 120), (middle, y + 122)
        points[limits.MOUTH_LEFT], points[limits.MOUTH_RIGHT] = (middle - 30, y + 121), (middle + 30, y + 121)
        return TrackResult(self.status, 1.0, landmarks=points, bbox=FACE_BOX, pose_deg=(self.yaw, self.pitch, 0.0),
                           blendshapes={"jawOpen": self.jaw, "eyeBlinkLeft": self.blink, "eyeBlinkRight": self.blink})

    def close(self):
        pass


class FakeEngine:
    reject = False  # set to make the animation model refuse the next picture

    def __init__(self):
        self.source_frame = None
        self.source_crop = None
        self.last_timing_ms = {"motion": 2.0, "render": 3.0, "compose": 1.0}
        self.resets = 0
        self.drives = 0
        self.reads = 0
        self.drawn_at = []  # the moment each frame's movement was of
        self.neutral_faces = []
        self.pose_calibration = None  # the kwargs calibrate_pose_range was last called with

    def calibrate_pose_range(self, **kwargs):
        self.pose_calibration = kwargs

    def set_source(self, image):
        if self.reject:
            raise ValueError("No face found in the source image.")
        self.source_frame = image.copy()
        self.source_crop = image[:64, :64].copy()

    def clear_source(self):
        self.source_frame = self.source_crop = None

    def read(self, face):
        self.reads += 1
        return self.reads

    def between(self, before, after, share):
        return after

    def drive(self, face, at=None, steady=False, limit=False, motion=None):
        self.drives += 1
        self.drawn_at.append(at)
        return np.full_like(self.source_frame, 200)

    def reset_reference(self):
        self.resets += 1

    def set_reference(self, face):
        self.neutral_faces.append(face.shape)

    def source_reading(self):
        """The picture's own pose, for a voice session."""
        import torch
        reading = {"pitch": torch.zeros(1, 1), "yaw": torch.zeros(1, 1), "roll": torch.zeros(1, 1),
                   "t": torch.zeros(1, 3), "scale": torch.ones(1, 1), "exp": torch.zeros(1, 21, 3)}
        return reading, torch.eye(3)[None]

    def rotation(self, pitch, yaw, roll):
        import torch
        return torch.eye(3)[None]


class FakeVoiceDrive:
    blink = None
    """Stands in for the voice drive (speech/live.py): no microphone, no Ditto. It hands out a new frame
    every 40 ms, its speech heard 850 ms before, as the real one does at its delay."""

    def __init__(self):
        self.started, self.stopped, self.microphone, self.frame = None, False, None, -1

    def start(self, picture, microphone=None, progress=None):
        if progress:
            progress("Preparing the voice model")
        self.started, self.microphone, self.stopped, self.frame = picture, microphone or "Test microphone", False, -1
        self._began = time.perf_counter()

    def due(self, now):
        frame = int((now - self._began) / 0.04)
        if frame <= self.frame:
            return None
        self.frame = frame
        bins = np.zeros((1, 66), np.float32)
        ditto = {"pitch": bins, "yaw": bins, "roll": bins, "t": np.zeros((1, 3), np.float32),
                 "exp": np.zeros((1, 63), np.float32), "scale": np.ones((1, 1), np.float32)}
        from neuropresence.speech.live import Due
        return Due(frame, ditto, None, 0.0, 1.0, now - 0.85, 0)

    def stop(self):
        self.stopped = True


class FakeCamera:
    """Stands in for the virtual camera device: keeps the newest frame it was sent."""

    device = "Test Camera"

    def __init__(self):
        self.sent, self.newest, self.closed = 0, None, False

    def send(self, frame):
        self.sent, self.newest = self.sent + 1, frame.copy()

    def close(self):
        self.closed = True


class FakeScorer:
    """Gives every face the signature `face`. Two faces with the same signature are `alike`; any other two are not."""

    alike = 0.9
    unlike = 0.1
    face = (1.0, 0.0)

    def embed(self, image, landmarks=None):
        return np.array(self.face)

    def similarity(self, a, b):
        return self.alike if np.array_equal(a, b) else self.unlike


class FakeVoice:
    """Stands in for the microphone and the cable: keeps the two ends the virtual microphone was given."""

    def __init__(self, microphone, cable, on_input, on_output):
        self.microphone, self.cable, self.on_input, self.on_output = microphone, cable, on_input, on_output
        self.closed = False

    def close(self):
        self.closed = True


def make_runtime(tmp_path, parts):
    def make_feed(source):
        parts["sources"].append(source)
        parts["feeds"].append(FakeFeed())
        return parts["feeds"][-1]

    def make_engine():
        parts["engines"].append(FakeEngine())
        return parts["engines"][-1]

    def read_gpu():
        parts["gpu_reads"].append(len(parts["engines"]))
        return {"name": "Test GPU", "total_gb": 8.0, "allocated_gb": 0.5, "peak_gb": 1.0}

    samples = tmp_path / "samples"
    samples.mkdir(exist_ok=True)
    (samples / "d0.mp4").touch()  # the fake feed never opens it; it only has to be listed
    def open_camera(width, height, fps):
        if parts.get("no_camera"):
            raise RuntimeError("No virtual camera could be opened. Install OBS Studio.")
        parts.setdefault("cameras", []).append(FakeCamera())
        return parts["cameras"][-1]

    def sound_devices():
        return {"microphones": ["Headset", "Webcam"], "default": "Webcam",
                "cable": None if parts.get("no_cable") else "CABLE Input (VB-Audio Virtual Cable)"}

    def make_voice():
        parts.setdefault("voices_made", []).append(FakeVoiceDrive())
        return parts["voices_made"][-1]

    def open_sound(microphone, cable, on_input, on_output):
        parts.setdefault("voices", []).append(FakeVoice(microphone, cable, on_input, on_output))
        return parts["voices"][-1]

    return Runtime(engine_factory=make_engine, feed_factory=make_feed,
                   tracker_factory=lambda video=True: parts["tracker"], scorer_factory=FakeScorer,
                   gpu_probe=read_gpu, data_dir=tmp_path / "data", results_dir=tmp_path / "results",
                   sample_dir=samples, camera_opener=open_camera, sound_devices=sound_devices, sound_opener=open_sound,
                   voice_factory=make_voice)


def sign_up(client, email="zain@example.com", name="Zain", password="correct horse battery"):
    reply = client.post("/api/account/sign-up", json={"email": email, "name": name, "password": password})
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.fixture(autouse=True)
def quick_hashes(monkeypatch):
    """Passwords are hashed with a cost made to be slow; here it would only make every test slow."""
    monkeypatch.setattr("neuropresence.accounts.SCRYPT_COST", (2 ** 4, 8, 1))


@pytest.fixture
def parts(tmp_path, quick_hashes):
    parts = {"feeds": [], "sources": [], "engines": [], "gpu_reads": [], "tracker": FakeTracker(), "tmp": tmp_path}
    parts["runtime"] = make_runtime(tmp_path, parts)
    with TestClient(create_app(parts["runtime"], web_dist=tmp_path / "no-web-build")) as client:
        parts["client"] = client
        sign_up(client)  # the studio belongs to a signed-in account; signing in itself is tested in test_accounts.py
        yield parts


@pytest.fixture(autouse=True)
def neutral_pose_at_once(monkeypatch):
    """The stand-in face talks all the time, so do not wait to see it at rest: take the first frame."""
    monkeypatch.setattr("neuropresence.pipeline.NEUTRAL_WAIT_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def consent_at_once(monkeypatch):
    """The stand-in face never moves, so the check before a session and before a face is verified
    asks for no action here and does not wait: it passes on the face match alone. The tests of the
    check itself ask for actions."""
    monkeypatch.setattr("neuropresence.consent.liveness.ACTIONS_ASKED", 0)
    monkeypatch.setattr("neuropresence.consent.liveness.REST_SECONDS", 0.0)
    monkeypatch.setattr("neuropresence.consent.check.SCORE_SECONDS", 0.0)


def level(image):
    """How bright a picture is, read from its upper half: the disclosure mark sits on the lower edge."""
    return image[: image.shape[0] // 2].mean()


def wait_for(condition, seconds=3.0):
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def status(parts):
    return parts["client"].get("/api/status").json()


def png(image):
    return cv2.imencode(".png", image)[1].tobytes()


def upload(parts, image=FRAME):
    return parts["client"].post("/api/enrolment/upload", files={"file": ("me.png", png(image), "image/png")})


def verify_face(parts, camera="camera:0"):
    """Verify the face with the camera: open it, take a picture, keep it. Only its signature stays."""
    client = parts["client"]
    assert client.post("/api/enrolment/preview/start", json={"input": camera}).status_code == 200
    assert wait_for(lambda: status(parts)["enrolment"]["preview"]["ready"])
    assert client.post("/api/enrolment/take").json()["passed"]
    reply = client.post("/api/enrolment/confirm")
    assert reply.status_code == 200, reply.text
    return reply.json()["face"]


POSE_ANGLES = {"front": (0.0, 0.0), "left": (-60.0, 0.0), "right": (60.0, 0.0), "up": (0.0, -25.0), "down": (0.0, 25.0)}


def register_all_poses(parts, camera="camera:0"):
    """Register every pose (front, left, right, up, down) for the verified face: the real flow
    requires all five before a meeting picture can be uploaded (see runtime.py: check_upload)."""
    client, tracker = parts["client"], parts["tracker"]
    for pose, (yaw, pitch) in POSE_ANGLES.items():
        tracker.yaw, tracker.pitch = yaw, pitch
        assert client.post(f"/api/enrolment/pose/{pose}/start", json={"input": camera}).status_code == 200
        assert wait_for(lambda: status(parts)["enrolment"]["preview"]["ready"])
        assert client.post("/api/enrolment/take").json()["passed"]
        reply = client.post("/api/enrolment/confirm")
        assert reply.status_code == 200, reply.text
    tracker.yaw, tracker.pitch = 0.0, 0.0


def enrol(parts, image=FRAME):
    """Verify the face and register every pose if that has not been done, then upload a meeting
    picture and keep it."""
    if status(parts)["enrolment"]["face"] is None:
        verify_face(parts)
        register_all_poses(parts)
        parts["feeds"].clear()  # the camera opened for that is not what the tests go on to look at
        parts["sources"].clear()
    assert upload(parts, image).json()["passed"]
    reply = parts["client"].post("/api/enrolment/confirm")
    assert reply.status_code == 200, reply.text
    return reply.json()["record"]


def start(parts, input_id="camera:0"):
    """Start a session and wait until frames flow. A camera session needs an enrolled picture."""
    if input_id.startswith("camera") and status(parts)["enrolment"]["record"] is None:
        enrol(parts)
    reply = parts["client"].post("/api/session/start", json={"input": input_id})
    assert reply.status_code == 200, reply.text
    assert wait_for(lambda: status(parts)["session"]["state"] == "running")
    assert wait_for(lambda: parts["runtime"].session.latest_pair() is not None)


def events(parts):
    return [event["message"] for event in parts["runtime"].events.since(0)]


def ask_for(monkeypatch, *actions, seconds=None):
    """Make the liveness prompt ask for these actions, at once, in place of two chosen at random."""
    monkeypatch.setattr("neuropresence.consent.liveness.pick_actions", lambda rng=None, count=None: actions)
    monkeypatch.setattr("neuropresence.consent.liveness.pick_waits", lambda count, rng=None: (0.0,) * count)
    if seconds is not None:
        monkeypatch.setattr("neuropresence.consent.liveness.ACTION_SECONDS", seconds)


def answer(parts, told, done):
    """Do at the camera what the prompt asks for, as a person would, until done() is true.
    `told` reads what the app is being told. Returns the actions that were asked for, in order."""
    tracker, asked = parts["tracker"], []
    deadline = time.perf_counter() + 10.0
    while not done() and time.perf_counter() < deadline:
        action = (told() or {}).get("action")
        if action and action not in asked[-1:]:
            asked.append(action)
        tracker.yaw = {"turn_left": 45.0, "turn_right": -45.0}.get(action, 0.0)
        tracker.jaw = 0.8 if action == "open_mouth" else 0.25
        if action == "blink":
            tracker.blink = 0.9
            time.sleep(0.05)
            tracker.blink = 0.1
        time.sleep(0.02)
    tracker.yaw, tracker.jaw, tracker.blink = 0.0, 0.25, 0.1
    return asked


def preview_state(parts):
    return status(parts)["enrolment"]["preview"]


# ------------------------------------------------------------------ status


def test_status_when_nothing_has_happened(parts):
    found = status(parts)
    assert found["session"]["state"] == "idle" and found["session"]["metrics"] is None
    assert found["enrolment"] == {"face": None, "record": None, "candidate": None,
                                  "preview": {"state": "idle", "message": "", "input": None, "pose": None, "checks": None,
                                              "hint": "", "tip": "", "ready": False, "outline": None,
                                              "taking": False, "liveness": None}}
    assert {f["key"]: f["enabled"] for f in found["features"]} == {"reenactment": True, "steady_crop": True,
                                                                "steady_keypoints": True, "even_motion": True,
                                                                "even_delivery": True, "natural_range": True,
                                                                "identity_guard": True, "mouth_cover": True,
                                                                "delay_watchdog": True, "tracking_overlay": False}
    assert found["session"]["holds"] == {"identity": False, "delay": False, "consent": False}
    assert found["session"]["consent"] is None
    assert found["identity"]["guard"]["state"] == "steady" and found["identity"]["guard"]["enabled"] is True
    assert [i["id"] for i in found["inputs"]] == ["camera:0", "camera:1", "camera:2", "voice:0", "sample:d0"]
    assert found["targets"]["fps"] == 24.0
    assert parts["engines"] == []  # the models are not loaded until they are needed
    # The GPU is not asked about before the engine exists: PyTorch may still be loading.
    assert found["gpu"] is None and parts["gpu_reads"] == []


def test_capabilities_list_the_six_stages(parts):
    reply = parts["client"].get("/api/capabilities").json()
    stages = reply["stages"]
    assert [s["key"] for s in stages] == ["capture", "motion", "reenactment", "identity", "consent",
                                          "virtual_camera"]
    assert {s["status"] for s in stages} <= {"working", "partial", "planned"}
    assert reply["enrolment"]["key"] == "enrolment" and reply["enrolment"]["status"] == "working"
    assert [m["key"] for m in reply["modes"]] == ["camera", "voice"]
    assert reply["live"]["fps"] == [20, 22] and reply["live"]["delay_ms"] == 95
    assert {m["status"] for m in reply["modes"]} <= {"working", "partial", "planned"}


def test_the_enrolment_guide_gives_the_limits_and_the_study_behind_them(parts):
    client = parts["client"]
    guide = client.get("/api/enrolment/guide").json()
    assert guide["study"] is None  # the study has not been run in this results folder
    assert guide["limits"]["min_face_height_px"] == limits.MIN_FACE_HEIGHT_PX
    assert guide["limits"]["good_face_height_px"] == limits.GOOD_FACE_HEIGHT_PX
    assert guide["limits"]["min_sharpness"] == limits.MIN_SHARPNESS

    results = parts["tmp"] / "results"
    results.mkdir(exist_ok=True)
    (results / "enrolment_study.json").write_text(json.dumps({
        "face_size_reference_px": 260,
        "source_faults_summary": {
            "neutral": {"clips": 6, "csim_to_real": 0.85, "csim_to_real_change": 0.0, "detail_kept": 0.41},
            "dark": {"clips": 6, "csim_to_real": 0.81, "csim_to_real_change": -0.04, "detail_kept": 0.14},
            "blurred": {"clips": 6, "csim_to_real": 0.78, "csim_to_real_change": -0.07, "detail_kept": 0.12},
        },
        "face_size_summary": {"source/s7.jpg": {"458": 1.7, "148": 0.33, "258": 1.0}},
    }))
    study = client.get("/api/enrolment/guide").json()["study"]
    assert study["clips"] == 6 and study["good_picture"] == {"csim": 0.85, "detail_kept": 0.41}
    assert [fault["name"] for fault in study["faults"]] == ["blurred", "dark"]  # the costliest first
    assert study["faults"][0] == {"name": "blurred", "clips": 6, "csim_change": -0.07, "detail_kept": 0.12}
    assert study["face_size"] == {"reference_px": 260, "pictures": [{"name": "s7", "points": [
        {"face_height_px": 148, "detail": 0.33}, {"face_height_px": 258, "detail": 1.0},
        {"face_height_px": 458, "detail": 1.7}]}]}

    (results / "enrolment_study.json").write_text("not json")
    assert client.get("/api/enrolment/guide").json()["study"] is None  # unreadable is the same as not run


def test_latest_benchmark(parts):
    assert parts["client"].get("/api/benchmarks/latest").status_code == 404
    results = parts["tmp"] / "results"
    results.mkdir()
    (results / "benchmark_old.json").write_text(json.dumps({"date": "2026-10-01T10:00:00", "summary": {"fps": 5}}))
    (results / "benchmark_new.json").write_text(json.dumps({"date": "2026-10-06T10:00:00", "summary": {"fps": 7.5, "pairs": 8}}))
    (results / "benchmark_broken.json").write_text("{not json")
    latest = parts["client"].get("/api/benchmarks/latest").json()
    assert latest["file"] == "benchmark_new.json"
    assert latest["summary"]["fps"] == 7.5
    assert latest["clips"] == 8


def test_every_benchmark_oldest_first_and_the_call_measurement(parts):
    client, results = parts["client"], parts["tmp"] / "results"
    assert client.get("/api/benchmarks").json() == {"runs": [], "calls": None}
    results.mkdir()
    (results / "benchmark_tensorrt_windows_rtx5050.json").write_text(json.dumps({"date": "2026-10-08T05:00:00", "summary": {"fps": 16.2, "pairs": 8}}))
    (results / "benchmark_baseline_windows_rtx5050.json").write_text(json.dumps({"date": "2026-10-06T10:00:00", "summary": {"fps": 7.5, "pairs": 8}}))
    (results / "call_measurements_windows_rtx5050.json").write_text(json.dumps({
        "date": "2026-10-23T02:08:27", "seconds_per_phase": 120,
        "phases": {"meet": {"title": "Google Meet", "summary": {"running_seconds": 120, "fps": {"median": 20.2}, "seconds": 120},
                            "answers": {"picture_seen": True}}}}))
    reply = client.get("/api/benchmarks").json()
    assert [(run["label"], run["summary"]["fps"]) for run in reply["runs"]] == [("Baseline", 7.5), ("TensorRT", 16.2)]
    meet = reply["calls"]["phases"][0]
    assert meet["title"] == "Google Meet" and meet["figures"] == {"fps": {"median": 20.2}} and meet["answers"] == {"picture_seen": True}


def test_the_system_screen_runs_the_checks_through_the_engines_own_devices(parts, monkeypatch):
    from neuropresence.preflight import OK, Check

    monkeypatch.setattr("neuropresence.preflight.gpu_smi_check", lambda: Check("Graphics card", OK, "Test GPU, 8.0 GB"))
    monkeypatch.setattr("neuropresence.preflight.power_check", lambda: Check("Power", OK, "plugged in"))
    report = parts["client"].get("/api/system", params={"internet": "false"}).json()
    assert [group["key"] for group in report["groups"]] == ["computer", "models", "meeting", "you"]  # no network check asked for
    checks = {check["name"]: check for group in report["groups"] for check in group["checks"]}
    assert checks["Graphics card"]["detail"] == "Test GPU, 8.0 GB"
    assert checks["Virtual camera"]["level"] == "ok" and "ready" in checks["Virtual camera"]["detail"]
    assert parts["cameras"][0].closed  # opened through the engine's own device, for a moment, and let go
    assert checks["Engine"]["detail"].startswith("not loaded yet")
    assert checks["Enrolment"]["level"] == "warn"  # nobody is enrolled in this test's data folder
    assert report["failed"] == sum(c["level"] == "fail" for c in checks.values()) and report["ready"] == (report["failed"] == 0)


def test_the_system_screen_checks_the_enrolment_of_whoever_is_signed_in(parts):
    # A second account keeps its face in data/users/<id>. Until 27 November 2026 the System screen looked one folder
    # up from it, found nothing there, and said that nobody was enrolled.
    client = parts["client"]
    client.post("/api/account/sign-out")
    sign_up(client, email="sana@example.com", name="Sana")
    assert parts["runtime"].store.folder.name != "enrolment"  # the second account's own folder
    report = client.get("/api/system", params={"internet": "false"}).json()
    enrolment = next(check for group in report["groups"] for check in group["checks"] if check["name"] == "Enrolment")
    assert enrolment["detail"] == "Sana has no meeting picture enrolled"


def test_a_camera_is_tested_only_while_nothing_else_has_it(parts):
    client = parts["client"]
    result = client.post("/api/system/camera", json={"input": "camera:0"}).json()
    assert result["name"] == "Camera 0" and "pictures a second" in result["detail"] and parts["feeds"][-1].closed
    start(parts)
    reply = client.post("/api/system/camera", json={"input": "camera:0"})
    assert reply.status_code == 409 and "Stop the session first" in reply.json()["detail"]


# --------------------------------------------------------------- enrolment


def test_the_camera_picture_becomes_the_face_signature_and_nothing_else(parts):
    client = parts["client"]
    early = upload(parts)  # there is no verified face to compare an upload with yet
    assert early.status_code == 409 and early.json()["detail"].startswith("Verify your face with the camera first.")
    face = verify_face(parts)
    found = status(parts)["enrolment"]
    assert found["face"]["id"] == face["id"] and found["record"] is None and found["candidate"] is None
    assert [check["key"] for check in face["checks"]] == ["face", "facing", "size", "framing", "light", "sharp", "expression"]
    stored = parts["tmp"] / "data" / "enrolment"
    assert sorted(p.name for p in stored.iterdir()) == ["identity.json", "identity.npy"]  # no picture of the face is kept
    assert parts["engines"] == []  # verifying a face does not need the animation model
    assert client.get("/api/enrolment/picture").status_code == 404
    assert client.post("/api/session/start", json={"input": "camera:0"}).status_code == 409  # a face is not a meeting picture
    assert "Face verified from the camera. Only its signature was kept." in events(parts)


def test_an_uploaded_picture_of_the_same_person_becomes_the_meeting_picture(parts):
    client = parts["client"]
    verify_face(parts)
    register_all_poses(parts)
    candidate = upload(parts).json()
    assert candidate["passed"] and candidate["origin"] == "upload" and candidate["hint"] == ""
    assert (candidate["width"], candidate["height"]) == (640, 360)
    assert [check["key"] for check in candidate["checks"]] == ["face", "facing", "size", "framing", "light", "sharp",
                                                               "expression", "identity"]
    same = candidate["checks"][-1]
    assert same["label"] == "Same person as your face" and same["passed"] and same["value"] == 0.9
    assert status(parts)["enrolment"]["record"] is None  # checked, not yet enrolled
    shown = client.get("/api/enrolment/candidate/picture")
    assert cv2.imdecode(np.frombuffer(shown.content, np.uint8), cv2.IMREAD_COLOR).shape == FRAME.shape
    assert parts["engines"] == []  # checking a picture does not need the animation model

    record = client.post("/api/enrolment/confirm").json()["record"]
    assert record["origin"] == "upload" and record["has_signature"] is True and record["match"] == 0.9
    assert (record["width"], record["height"]) == (640, 360)
    found = status(parts)["enrolment"]
    assert found["record"]["id"] == record["id"] and found["candidate"] is None
    stored = parts["tmp"] / "data" / "enrolment"
    assert sorted(p.name for p in stored.iterdir()) == ["identity.json", "identity.npy", "neutral.png", "picture.png",
                                                        "pose_down.npy", "pose_front.npy", "pose_left.npy",
                                                        "pose_right.npy", "pose_up.npy", "poses.json", "record.json",
                                                        "signature.npy"]
    assert parts["engines"][0].source_frame.shape == FRAME.shape
    assert parts["engines"][0].neutral_faces == []  # the neutral pose comes from the camera, when a session starts
    assert client.get("/api/enrolment/picture").headers["content-type"] == "image/jpeg"
    assert client.get("/api/enrolment/candidate/picture").status_code == 404
    assert "Meeting picture enrolled. Its face matches the verified face." in events(parts)


def test_a_picture_of_someone_else_is_refused(parts, monkeypatch):
    client = parts["client"]
    verify_face(parts)
    register_all_poses(parts)
    monkeypatch.setattr(FakeScorer, "alike", 0.2)  # a different person: no two different people scored above 0.27
    candidate = upload(parts).json()
    assert candidate["passed"] is False
    assert [check["key"] for check in candidate["checks"] if not check["passed"]] == ["identity"]
    assert candidate["checks"][-1]["value"] == 0.2
    assert candidate["hint"] == "This is not the face you verified with the camera. Upload a picture of yourself."
    assert client.get("/api/enrolment/candidate/picture").status_code == 200  # shown, with the reason
    assert client.post("/api/enrolment/confirm").status_code == 409
    assert status(parts)["enrolment"]["record"] is None and parts["engines"] == []
    monkeypatch.setattr(FakeScorer, "alike", SAME_PERSON_CSIM)  # exactly at the limit counts as the same person
    assert upload(parts).json()["passed"]


def test_verifying_another_face_removes_a_meeting_picture_that_no_longer_matches(parts, monkeypatch):
    record = enrol(parts)
    verify_face(parts)  # the same person verifies again: the picture stays
    assert status(parts)["enrolment"]["record"]["id"] == record["id"]
    monkeypatch.setattr(FakeScorer, "face", (0.0, 1.0))  # then someone else sits down and verifies theirs
    verify_face(parts)
    assert status(parts)["enrolment"]["record"] is None
    assert parts["engines"][0].source_frame is None  # and the model no longer holds it
    assert "The meeting picture does not match the newly verified face and was removed." in events(parts)


def test_a_picture_that_fails_a_check_is_shown_but_cannot_be_enrolled(parts):
    client = parts["client"]
    verify_face(parts)
    register_all_poses(parts)
    candidate = upload(parts, FLAT).json()
    assert candidate["passed"] is False
    failed = {check["key"] for check in candidate["checks"] if not check["passed"]}
    assert failed == {"light", "sharp"}
    assert candidate["hint"] == "There is not enough light on the face. Choose a better-lit photo."
    assert client.get("/api/enrolment/candidate/picture").status_code == 200  # so the person can see why
    refused = client.post("/api/enrolment/confirm")
    assert refused.status_code == 409
    assert refused.json()["detail"] == "This picture did not pass every check, so it cannot be used."
    assert client.delete("/api/enrolment/candidate").json() == {"ok": True}
    assert status(parts)["enrolment"] == {**status(parts)["enrolment"], "record": None, "candidate": None}
    assert client.post("/api/enrolment/confirm").status_code == 409  # nothing left to confirm


def test_uploads_that_are_not_usable_pictures(parts):
    client = parts["client"]
    verify_face(parts)
    register_all_poses(parts)
    not_image = client.post("/api/enrolment/upload", files={"file": ("notes.txt", b"hello", "text/plain")})
    assert not_image.status_code == 422 and "not a picture" in not_image.json()["detail"]
    parts["tracker"].status = TrackStatus.NO_FACE
    no_face = upload(parts).json()
    assert no_face["passed"] is False
    # An uploaded picture cannot be told to sit in front of the camera: it asks for a different photo instead.
    assert no_face["hint"] == "No face was found. Choose a different photo."
    assert no_face["checks"][-1] == {"key": "identity", "label": "Same person as your face", "passed": False, "hint": "",
                                     "value": None, "tip": ""}  # with no face there is nothing to compare
    parts["tracker"].status = TrackStatus.MULTIPLE_FACES
    assert upload(parts).json()["hint"] == "More than one face was found. Choose a photo with only you in it."


def _face_track(bbox, frame_shape):
    """A believable track for a face at bbox: random points inside the box, so the convex
    hull and brightness measurements stay within it, with a closed mouth and open eyes."""
    x, y, w, h = bbox
    rng = np.random.default_rng(1)
    points = np.column_stack([rng.uniform(x, x + w, 478), rng.uniform(y, y + h, 478)]).astype(np.float32)
    points[:4] = [(x, y), (x + w, y), (x, y + h), (x + w, y + h)]
    middle, mouth_y = x + w / 2, y + h * 0.55
    points[limits.UPPER_LIP], points[limits.LOWER_LIP] = (middle, mouth_y), (middle, mouth_y + 2)
    points[limits.MOUTH_LEFT], points[limits.MOUTH_RIGHT] = (middle - w * 0.15, mouth_y), (middle + w * 0.15, mouth_y)
    return TrackResult(TrackStatus.OK, 1.0, landmarks=points, bbox=bbox, pose_deg=(0.0, 0.0, 0.0),
                       blendshapes={"jawOpen": 0.05, "eyeBlinkLeft": 0.1, "eyeBlinkRight": 0.1,
                                    "mouthSmileLeft": 0.1, "mouthSmileRight": 0.1})


def textured_at(shape):
    """A stand-in for a well-lit, detailed picture: broad light and shade with fine detail on top."""
    ys, xs = np.mgrid[0:shape[0], 0:shape[1]]
    shade = 45 * np.sin(xs / 10.0) * np.cos(ys / 12.0)
    detail = np.random.default_rng(0).integers(-20, 21, shape[:2])
    grey = np.clip(128 + shade + detail, 0, 255).astype(np.uint8)
    return np.repeat(grey[:, :, None], 3, axis=2)


def test_an_upload_with_a_small_face_in_a_large_casual_photo_is_reframed_tighter(tmp_path):
    """A wide, casual photo (a desk, a wall, the subject sitting back) can still have plenty of
    native resolution on the face; downscaling the whole photo to the stored size first throws
    most of that away on background the output never uses. Cropping around the face first, in
    the original upload, keeps it, and a picture that looked unusable at a glance passes."""
    image = textured_at((3000, 4000))  # a big original upload: plenty of resolution, badly framed
    picture_shape = (960, 1280)  # what prepare() brings a 3000x4000 upload down to
    small_box_in_picture = (600, 400, 100, 100)  # a small, distant face once the whole photo is downscaled

    class FramingAwareTracker:
        """Finds the same face wherever it is asked to look: a small box in the downscaled
        whole photo, and a box filling the outline's own share in a tighter crop of it."""

        def process(self, frame):
            h, w = frame.shape[:2]
            if (h, w) == picture_shape:
                box = small_box_in_picture
            else:
                side = h * limits.TARGET_FACE_HEIGHT_SHARE
                box = ((w - side) / 2, (h - side) / 2, side, side)
            return _face_track(box, frame.shape)

        def close(self):
            pass

    tracker = FramingAwareTracker()
    naive = make_candidate(prepare(image), tracker.process(prepare(image)), "upload")
    naive_size = next(c for c in naive.checks if c.key == "size")
    assert not naive_size.passed  # confirms the premise: downscaling the whole photo first loses the face

    runtime = Runtime(tracker_factory=lambda video=True: tracker, data_dir=tmp_path / "data")
    reframed = runtime._upload_candidate(image, tracker)
    reframed_size = next(c for c in reframed.checks if c.key == "size")
    assert reframed_size.passed  # cropping around the face first kept enough of its native detail
    assert reframed_size.value > naive_size.value


class _MatchingScorer:
    """Says any two faces it is given are the enrolled person: for testing the identity gate
    in isolation from the real ArcFace model."""

    def embed(self, image, landmarks=None):
        return np.array([1.0, 0.0])

    def similarity(self, a, b):
        return 0.9  # comfortably above SAME_PERSON_CSIM


def _register_dummy_poses(store):
    """Fill in all four registered poses directly, for a unit test that is not about pose
    capture itself: check_upload refuses an upload until they are all registered."""
    for pose in POSE_KEYS:
        store.save_pose(pose, np.array([1.0, 0.0]), 60.0, [{"key": "pose", "passed": True}])


def test_a_small_face_is_accepted_once_identity_is_confirmed(tmp_path):
    """The size check protects how sharp the output looks, not who it is of. Once the ArcFace
    identity check confirms the uploaded picture is the enrolled person, a small face no
    longer blocks it, only warns about it in the tip a passing check already carries."""
    small_box = (220, 75, 100, 90)  # well under MIN_FACE_HEIGHT_PX, and too small to be fixed by reframing

    class SmallFaceTracker:
        def process(self, frame):
            return _face_track(small_box, frame.shape)

        def close(self):
            pass

    tracker = SmallFaceTracker()
    runtime = Runtime(tracker_factory=lambda video=True: tracker, scorer_factory=lambda: _MatchingScorer(),
                      data_dir=tmp_path / "data")
    runtime.store.save_identity(np.array([1.0, 0.0]), [{"key": "face", "passed": True}])
    _register_dummy_poses(runtime.store)
    runtime.face = runtime.store.load_identity()

    result = runtime.check_upload(textured_at((360, 640)))  # already at the stored size

    checks = {check["key"]: check for check in result["checks"]}
    assert checks["identity"]["passed"] is True
    assert checks["size"]["passed"] is True  # no longer a block ...
    assert checks["size"]["hint"] == ""
    assert "confirmed to be you" in checks["size"]["tip"]  # ... but still visibly a warning
    assert result["passed"] is True


def test_a_small_dark_face_is_still_refused_even_once_identity_is_confirmed(tmp_path):
    """Size is forgiven once identity is confirmed; the other checks are not. A photo that is
    both too small and too dark is still refused, on the lighting ground."""
    small_box = (220, 75, 100, 90)

    class SmallFaceTracker:
        def process(self, frame):
            return _face_track(small_box, frame.shape)

        def close(self):
            pass

    tracker = SmallFaceTracker()
    runtime = Runtime(tracker_factory=lambda video=True: tracker, scorer_factory=lambda: _MatchingScorer(),
                      data_dir=tmp_path / "data")
    runtime.store.save_identity(np.array([1.0, 0.0]), [{"key": "face", "passed": True}])
    _register_dummy_poses(runtime.store)
    runtime.face = runtime.store.load_identity()

    dark = textured_at((360, 640)) // 5  # the whole picture, including the face, is too dark
    result = runtime.check_upload(dark)

    checks = {check["key"]: check for check in result["checks"]}
    assert checks["identity"]["passed"] is True
    assert checks["light"]["passed"] is False  # the other fault still blocks ...
    assert checks["size"]["passed"] is False  # ... so size is not softened either
    assert result["passed"] is False


def test_an_upload_already_at_the_stored_size_is_not_reframed(tmp_path):
    """Nothing is gained by cropping a picture that was never going to be downscaled: there is
    no extra native resolution past the stored size for a tighter crop to recover."""
    image = textured_at((360, 640))  # well within the stored-size cap: prepare() leaves it alone
    box = (220, 75, 100, 90)  # small enough to fail "size" on its own

    class SmallFaceTracker:
        def process(self, frame):
            return _face_track(box, frame.shape)

        def close(self):
            pass

    tracker = SmallFaceTracker()
    runtime = Runtime(tracker_factory=lambda video=True: tracker, data_dir=tmp_path / "data")
    result = runtime._upload_candidate(image, tracker)
    size_check = next(c for c in result.checks if c.key == "size")
    assert not size_check.passed  # an honest refusal: the file itself does not have the detail
    assert size_check.value == pytest.approx(90, abs=1)


def test_a_picture_the_animation_model_cannot_use_is_refused_and_nothing_changes(parts):
    enrol(parts)
    before = status(parts)["enrolment"]["record"]["id"]
    upload(parts, well_lit_picture(seed=5))
    parts["engines"][0].reject = True
    refused = parts["client"].post("/api/enrolment/confirm")
    assert refused.status_code == 422
    assert refused.json()["detail"] == "No face found in the source image. Try a clearer, front-facing picture."
    assert status(parts)["enrolment"]["record"]["id"] == before


def test_large_uploads_are_stored_at_the_working_size(parts):
    verify_face(parts)
    register_all_poses(parts)
    big = cv2.resize(FRAME, (2560, 1440), interpolation=cv2.INTER_NEAREST)
    # The stand-in tracker reports the face for a 640 x 360 picture, so only the size is checked here.
    assert (upload(parts, big).json()["width"], upload(parts, big).json()["height"]) == (1280, 720)


def test_preview_shows_the_checks_and_takes_the_picture(parts):
    client = parts["client"]
    reply = client.post("/api/enrolment/preview/start", json={"input": "camera:1"})
    assert reply.status_code == 200
    assert parts["sources"] == [1]
    assert wait_for(lambda: status(parts)["enrolment"]["preview"]["ready"])
    preview = status(parts)["enrolment"]["preview"]
    assert preview["state"] == "running" and preview["input"] == "Camera 1" and preview["hint"] == ""
    assert all(check["passed"] for check in preview["checks"])
    assert preview["outline"] == limits.outline_for(640, 360)  # where the face should be, for the app to draw
    assert parts["engines"] == []  # the preview needs no animation model

    with client.websocket_connect("/api/stream") as socket:
        frame = None
        for _ in range(50):
            message = socket.receive()
            if message.get("bytes"):
                frame = message["bytes"]
                break
    header, camera, output = unpack_frame(frame)
    assert header["kind"] == "preview" and header["output_bytes"] == 0 and output == b""
    assert cv2.imdecode(np.frombuffer(camera, np.uint8), cv2.IMREAD_COLOR).shape == FRAME.shape

    taken = client.post("/api/enrolment/take").json()
    assert taken["passed"] and taken["origin"] == "camera"
    assert status(parts)["enrolment"]["preview"]["state"] == "running"  # still open, for a retake
    kept = client.post("/api/enrolment/confirm").json()
    assert kept["face"] is not None and kept["record"] is None  # the face signature is kept, the picture is not
    assert status(parts)["enrolment"]["preview"]["state"] == "idle"  # the camera is released
    assert parts["feeds"][0].closed
    assert "Face verified from the camera. Only its signature was kept." in events(parts)


def test_a_picture_is_not_taken_while_a_check_fails(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.preview.TAKE_TIMEOUT_SECONDS", 0.3)
    client = parts["client"]
    assert client.post("/api/enrolment/take").status_code == 409  # the camera is not open
    parts["tracker"].yaw = 40.0
    client.post("/api/enrolment/preview/start", json={"input": "camera:0"})
    assert wait_for(lambda: status(parts)["enrolment"]["preview"]["checks"] is not None)
    preview = status(parts)["enrolment"]["preview"]
    assert preview["ready"] is False and preview["hint"] == "The head is turned to one side. Face the camera."
    refused = client.post("/api/enrolment/take")
    assert refused.status_code == 422
    assert refused.json()["detail"] == "The head is turned to one side. Face the camera."
    assert status(parts)["enrolment"]["candidate"] is None
    assert status(parts)["enrolment"]["preview"]["taking"] is False
    parts["tracker"].yaw = 0.0
    assert client.post("/api/enrolment/take").json()["passed"]  # once the fault is fixed it works


def test_the_preview_closes_the_camera_when_nobody_is_watching(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.preview.UNWATCHED_SECONDS", 0.3)
    client = parts["client"]
    client.post("/api/enrolment/preview/start", json={"input": "camera:0"})
    assert wait_for(lambda: status(parts)["enrolment"]["preview"]["state"] == "running")
    watched_until = time.perf_counter() + 0.8
    while time.perf_counter() < watched_until:  # a page is showing the preview: frames are being fetched
        parts["runtime"].latest_pair()
        time.sleep(0.02)
    assert status(parts)["enrolment"]["preview"]["state"] == "running"
    assert not parts["feeds"][0].closed
    assert wait_for(lambda: parts["feeds"][0].closed)  # the page is gone: the camera is released by itself
    assert wait_for(lambda: status(parts)["enrolment"]["preview"]["state"] == "idle")
    assert "The camera was closed because the Enrolment screen is no longer open." in events(parts)


def test_the_best_frame_of_the_burst_is_kept():
    from neuropresence.server.preview import BURST_SECONDS, EnrolmentPreview

    class Frame:
        def __init__(self, passed, score):
            self.passed, self.score = passed, score

        def summary(self):
            return {"hint": "Hold still."}

    def served(frames):
        preview = EnrolmentPreview(runtime=None)
        request = {"future": __import__("concurrent.futures").futures.Future(), "best": None, "first_good_at": None,
                   "deadline": 100.0}
        preview._taking = request
        for at, frame in frames:
            if preview._taking is not None:
                preview._serve(request, frame, at)
        return request["future"]

    blink, sharp, late = Frame(True, 10.0), Frame(True, 50.0), Frame(True, 99.0)
    result = served([(0.0, Frame(False, 0)), (0.1, blink), (0.2, sharp), (0.1 + BURST_SECONDS, blink), (5.0, late)])
    assert result.result(timeout=0) is sharp  # the best of the burst, not the first and not a later one
    with pytest.raises(ValueError, match="Hold still."):
        served([(0.0, Frame(False, 0)), (100.0, Frame(False, 0))]).result(timeout=0)  # nothing passed in time


def test_only_cameras_can_verify_a_face_and_only_one_thing_uses_the_camera(parts):
    client = parts["client"]
    sample = client.post("/api/enrolment/preview/start", json={"input": "sample:d0"})
    assert sample.status_code == 409 and sample.json()["detail"] == "Your face can only be verified with a camera."
    enrol(parts)
    client.post("/api/enrolment/preview/start", json={"input": "camera:0"})
    assert client.post("/api/enrolment/preview/start", json={"input": "camera:0"}).status_code == 409  # already open
    start(parts)  # starting a session takes the camera over
    assert status(parts)["enrolment"]["preview"]["state"] == "idle" and parts["feeds"][0].closed
    busy = client.post("/api/enrolment/preview/start", json={"input": "camera:0"})
    assert busy.status_code == 409 and busy.json()["detail"] == "Stop the live session first. The camera is in use."


def test_removing_the_picture_keeps_the_face_and_forgetting_the_face_removes_both(parts):
    client = parts["client"]
    start(parts)
    assert client.delete("/api/enrolment").status_code == 409  # not while it is being animated
    assert client.delete("/api/enrolment/face").status_code == 409
    client.post("/api/session/stop")
    assert client.delete("/api/enrolment").json() == {"ok": True}
    found = status(parts)["enrolment"]
    assert found["record"] is None and found["face"] is not None  # the face stays: another picture can be uploaded
    stored = parts["tmp"] / "data" / "enrolment"
    # Removing the meeting picture does not touch the registered poses: they are the face's, not the picture's.
    assert sorted(p.name for p in stored.iterdir()) == ["identity.json", "identity.npy", "pose_down.npy",
                                                        "pose_front.npy", "pose_left.npy", "pose_right.npy",
                                                        "pose_up.npy", "poses.json"]
    assert parts["engines"][0].source_frame is None  # the model forgets it too
    assert client.get("/api/enrolment/picture").status_code == 404
    assert client.post("/api/session/start", json={"input": "camera:0"}).status_code == 409
    assert "Meeting picture removed." in events(parts)

    enrol(parts)
    assert client.delete("/api/enrolment/face").json() == {"ok": True}
    found = status(parts)["enrolment"]
    assert found["face"] is None and found["record"] is None
    assert list(stored.iterdir()) == []  # nothing about the person is left on disk
    assert upload(parts).status_code == 409  # and an upload has nothing to be compared with again
    assert "Face signature and meeting pictures removed." in events(parts)


def test_the_enrolment_survives_a_restart(parts):
    record = enrol(parts)
    again = {"feeds": [], "sources": [], "engines": [], "gpu_reads": [], "tracker": FakeTracker()}
    restarted = make_runtime(parts["tmp"], again)
    found = restarted.status()["enrolment"]["record"]
    assert found == record  # known at once, before any model is loaded
    assert again["engines"] == []
    restarted.load_enrolment()
    assert again["engines"][0].source_frame.shape == FRAME.shape
    assert again["engines"][0].neutral_faces == []  # the neutral pose is not stored: a session takes it from the camera


# ---------------------------------------------------------------- database


def test_a_session_is_kept_in_the_history_with_its_figures_and_how_it_ended(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.session.KEEP_FIGURES_SECONDS", 0.05)
    client = parts["client"]
    assert client.get("/api/history").json()["sessions"] == []
    start(parts)
    assert wait_for(lambda: client.get("/api/history").json()["sessions"][0]["outcome"] == "running")
    time.sleep(0.4)
    client.post("/api/session/stop")
    history = client.get("/api/history").json()
    session = history["sessions"][0]
    assert session["kind"] == "camera" and session["input_label"] == "Camera 0" and session["outcome"] == "stopped"
    assert session["frames"] > 0 and session["fps"] is not None
    assert history["totals"]["all"]["sessions"] == 1
    detail = client.get(f"/api/history/{session['id']}").json()
    assert len(detail["figures"]) >= 2 and all(f["fps"] is not None for f in detail["figures"])
    assert "Session started on Camera 0." in [e["message"] for e in detail["events"]]
    assert detail["checks"] and detail["checks"][0]["passed"] == 1  # the check it started with
    assert client.get("/api/history/9999").status_code == 404
    assert client.delete("/api/history").json()["sessions"] == []


def test_a_refused_check_is_kept_as_such_in_the_history_and_the_security_log(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_right", "open_mouth", seconds=0.2)
    client = parts["client"]
    client.post("/api/session/start", json={"input": "camera:0"})  # a photograph: the right face, doing nothing
    assert wait_for(lambda: status(parts)["session"]["state"] == "error")
    assert wait_for(lambda: client.get("/api/history").json()["sessions"][0]["outcome"] == "refused")
    timeline = client.get("/api/security").json()["timeline"]
    refused = next(item for item in timeline if item["kind"] == "check" and item["purpose"] == "session")
    assert refused["passed"] is False and refused["failure"] == "late" and "turn" in refused["reason"]
    actions = [item["action"] for item in timeline if item["kind"] == "enrolment"]
    assert "face_verified" in actions and "picture_enrolled" in actions and "pose_registered" in actions


def test_switches_choices_and_the_retry_count_survive_a_restart(parts, monkeypatch):
    enrol(parts)
    client = parts["client"]
    client.patch("/api/features/steady_crop", json={"enabled": False})
    assert client.patch("/api/preferences", json={"input": "camera:1"}).json() == {"input": "camera:1"}
    assert client.patch("/api/preferences", json={"colour": "red"}).status_code == 409  # only known choices are kept
    ask_for(monkeypatch, "turn_right", "open_mouth", seconds=0.2)
    for _ in range(3):  # three refused checks: the next one has to wait
        client.post("/api/session/start", json={"input": "camera:0"})
        assert wait_for(lambda: status(parts)["session"]["state"] == "error")
    parts["runtime"].db.flush()
    again = {"feeds": [], "sources": [], "engines": [], "gpu_reads": [], "tracker": FakeTracker()}
    restarted = make_runtime(parts["tmp"], again)
    try:
        assert restarted.features.enabled("steady_crop") is False
        assert restarted.preferences() == {"input": "camera:1"}
        assert restarted.attempts.snapshot()["failures"] == 3 and restarted.attempts.wait_seconds() > 0  # a restart does not clear it
    finally:
        restarted.db.close()


# ----------------------------------------------------------------- session


def test_a_camera_session_needs_an_enrolled_picture(parts):
    refused = parts["client"].post("/api/session/start", json={"input": "camera:0"})
    assert refused.status_code == 409 and refused.json()["detail"] == "Enrol a picture first."
    assert status(parts)["session"]["state"] == "idle" and parts["feeds"] == []


def test_a_camera_session_animates_the_enrolled_picture(parts):
    start(parts)
    client = parts["client"]
    # Enough frames that the averages no longer depend on the very first one.
    assert wait_for(lambda: status(parts)["session"]["frames"] >= 30)
    found = status(parts)
    session = found["session"]
    assert session["input"] == "Camera 0" and session["source"] == "enrolment"
    assert session["metrics"]["stages_ms"] == {"tracker": 1.0, "motion": 2.0, "render": 3.0, "compose": 1.0}
    assert session["metrics"]["dropped_share"] == pytest.approx(0.5, abs=0.1)
    assert session["metrics"]["live_share"] == 1.0
    # The fake tracker gives no face mesh, so a cover cannot be told: nothing is called covered.
    assert session["tracking"] == {"status": "ok", "pose_deg": [0.0, 0.0, 0.0], "mouth_open": 0.25,
                                   "mouth_covered": False, "cover_usable": False}
    assert found["gpu"]["name"] == "Test GPU"
    # The neutral pose is the live face at the camera, taken once when the session began: not the picture's own.
    assert parts["engines"][0].neutral_faces == [(256, 256, 3)]
    assert "Neutral pose taken from the camera. Movement is measured from how you sit now." in events(parts)
    assert len(parts["engines"]) == 1
    assert client.get("/api/enrolment/picture").status_code == 200


def test_a_camera_that_falls_silent_for_a_while_does_not_end_the_session(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.session.CAMERA_QUIET_SECONDS", 0.1)
    start(parts)
    feed = parts["feeds"][-1]
    feed.silent_since = time.perf_counter()  # the phone stops sending pictures; the feed reconnects meanwhile
    assert wait_for(lambda: any("Reconnecting" in message for message in events(parts)))
    assert status(parts)["session"]["state"] == "running"
    drawn = parts["runtime"].session.latest_pair().id
    feed.silent_since = None
    assert wait_for(lambda: "The camera is back." in events(parts))
    assert wait_for(lambda: parts["runtime"].session.latest_pair().id > drawn)  # and drawing goes on
    assert status(parts)["session"]["state"] == "running"


def test_a_running_session_writes_its_figures_to_the_log(parts, monkeypatch, caplog):
    """So that after a call the log says how fast the picture was drawn and how much of it reached the meeting."""
    import logging

    monkeypatch.setattr("neuropresence.server.session.FIGURES_EVERY_SECONDS", 0.2)
    caplog.set_level(logging.INFO, logger="neuropresence.server")
    parts["client"].post("/api/virtual-camera", json={"on": True})
    start(parts)
    lines = lambda: [r.getMessage() for r in caplog.records if "frames a second drawn" in r.getMessage()]  # noqa: E731
    assert wait_for(lambda: any("virtual camera" in line for line in lines()))
    line = next(line for line in lines() if "virtual camera" in line)
    assert "ms delay" in line and "of camera frames skipped" in line and "of them new" in line


def test_a_sample_clip_animates_its_own_frame_and_enrols_nothing(parts):
    verify_face(parts)
    register_all_poses(parts)  # poses are registered before the session, since the camera cannot open during one
    parts["feeds"].clear()
    parts["sources"].clear()
    start(parts, "sample:d0")
    assert status(parts)["session"]["source"] == "sample"
    assert parts["sources"] == [str(parts["tmp"] / "samples" / "d0.mp4")]
    assert parts["runtime"].engine_holds[0] == "sample"
    assert status(parts)["enrolment"]["record"] is None
    stored = parts["tmp"] / "data" / "enrolment"
    # The face signature, and the four registered poses; still no meeting picture.
    assert sorted(p.name for p in stored.iterdir()) == ["identity.json", "identity.npy", "pose_down.npy",
                                                        "pose_front.npy", "pose_left.npy", "pose_right.npy",
                                                        "pose_up.npy", "poses.json"]
    assert "Session started on Sample clip d0." in events(parts)
    upload(parts)
    busy = parts["client"].post("/api/enrolment/confirm")
    assert busy.status_code == 409 and busy.json()["detail"] == "Stop the sample session first."
    parts["client"].post("/api/session/stop")
    start(parts)  # a camera session afterwards puts the enrolled picture back into the model
    assert parts["runtime"].engine_holds[0] == "enrolment"


def test_the_picture_can_be_replaced_during_a_camera_session(parts):
    start(parts)
    first = status(parts)["enrolment"]["record"]["id"]
    brighter = np.clip(well_lit_picture(seed=7).astype(np.int16) + 30, 0, 255).astype(np.uint8)
    record = enrol(parts, brighter)
    assert record["id"] != first
    assert status(parts)["session"]["state"] == "running"
    assert parts["engines"][0].source_frame.mean() == pytest.approx(brighter.mean(), abs=0.5)


def test_identity_is_scored_while_live(parts):
    start(parts)
    parts["runtime"].identity._interval = 0.02
    assert wait_for(lambda: status(parts)["identity"]["csim"] == 0.9, seconds=4.0)


def watch_identity_quickly(parts):
    """The guard counts seconds. For a test, let it decide on a fraction of a second of readings."""
    runtime = parts["runtime"]
    runtime.identity.guard = IdentityGuard(window=0.3)
    runtime.identity._interval = 0.02
    return runtime, runtime.scorer(), parts["client"]


def test_a_lasting_identity_drop_takes_a_fresh_neutral_pose_and_then_shows_the_still_picture(parts):
    start(parts)
    runtime, scorer, client = watch_identity_quickly(parts)
    engine = parts["engines"][0]
    assert wait_for(lambda: status(parts)["identity"]["csim"] == 0.9, seconds=4.0)
    resets = engine.resets

    scorer.alike = 0.6  # the output stops looking like the picture, and stays that way
    assert wait_for(lambda: any("Taking a fresh neutral pose" in message for message in events(parts)), seconds=4.0)
    assert wait_for(lambda: engine.resets > resets)  # the neutral pose was taken again
    assert wait_for(lambda: status(parts)["session"]["holds"]["identity"], seconds=4.0)
    assert status(parts)["identity"]["guard"]["state"] == "fallback"
    assert any("it resumes by itself once you sit facing the camera" in message for message in events(parts))
    # The session goes on, tracking the face, with the enrolled picture as its output.
    assert wait_for(lambda: level(runtime.session.latest_pair().output) == pytest.approx(level(FRAME)))
    pair = runtime.session.latest_pair()
    assert pair.live is False and pair.status == "ok"
    assert status(parts)["session"]["state"] == "running"
    assert status(parts)["identity"]["guard"]["seconds"] is not None

    scorer.alike = 0.9  # whatever was wrong has passed, and the person asks to go live again
    assert client.post("/api/session/resume").status_code == 200
    assert wait_for(lambda: runtime.session.latest_pair().live is True)
    assert wait_for(lambda: any("Identity match is back" in message for message in events(parts)), seconds=4.0)
    assert status(parts)["session"]["holds"]["identity"] is False
    assert status(parts)["identity"]["guard"]["state"] == "steady"


def test_a_short_identity_dip_changes_nothing(parts):
    start(parts)
    runtime, scorer, _ = watch_identity_quickly(parts)
    runtime.identity.guard = IdentityGuard(window=3.0)  # as in use: a dip of a tenth of a second is far too short
    assert wait_for(lambda: status(parts)["identity"]["csim"] == 0.9, seconds=4.0)
    scorer.alike = 0.6
    assert wait_for(lambda: status(parts)["identity"]["csim"] == 0.6, seconds=4.0)
    scorer.alike = 0.9
    time.sleep(0.2)
    assert status(parts)["session"]["holds"]["identity"] is False
    assert not any("neutral pose" in message and "matching" in message for message in events(parts))


def test_resume_is_refused_when_nothing_is_on_hold(parts):
    start(parts)
    reply = parts["client"].post("/api/session/resume")
    assert reply.status_code == 409 and "not on hold" in reply.json()["detail"]
    reply = parts["client"].post("/api/session/stay")
    assert reply.status_code == 409 and "not on hold" in reply.json()["detail"]


def fall_back(parts, monkeypatch, wait=0.3, jaw=0.0):
    """Start a session and let the identity guard put the still picture up, with short automatic waits.
    `jaw` is how open the mouth is from then on: 0.0 at rest, 0.8 talking."""
    monkeypatch.setattr("neuropresence.server.runtime.AUTO_RESUME_SECONDS", wait)
    monkeypatch.setattr("neuropresence.server.runtime.REST_TO_RESUME_SECONDS", 0.05)
    start(parts)
    parts["tracker"].jaw = jaw
    runtime, scorer, client = watch_identity_quickly(parts)
    assert wait_for(lambda: status(parts)["identity"]["csim"] == 0.9, seconds=4.0)
    scorer.alike = 0.6
    assert wait_for(lambda: status(parts)["session"]["holds"]["identity"], seconds=6.0)
    return runtime, scorer, client


def test_after_a_fallback_the_picture_resumes_by_itself_once_the_person_is_at_rest(parts, monkeypatch):
    """In a meeting the person looks at the meeting, not at the Live Studio, and would never see a Resume button."""
    tracker = parts["tracker"]
    runtime, scorer, _ = fall_back(parts, monkeypatch, jaw=0.8)  # talking: not at rest, so nothing resumes
    assert status(parts)["identity"]["guard"]["resumes_in"] is not None
    scorer.alike = 0.9
    time.sleep(0.8)
    assert status(parts)["session"]["holds"]["identity"] is True
    tracker.jaw = 0.0  # facing the camera, mouth closed
    assert wait_for(lambda: any("resumed by itself" in message for message in events(parts)), seconds=4.0)
    assert wait_for(lambda: runtime.session.latest_pair().live is True)
    assert wait_for(lambda: any("Identity match is back" in message for message in events(parts)), seconds=4.0)
    assert status(parts)["identity"]["guard"]["state"] == "steady"
    assert status(parts)["identity"]["guard"]["resumes_in"] is None


def test_an_automatic_resume_that_does_not_help_waits_longer_the_next_time(parts, monkeypatch):
    runtime, scorer, _ = fall_back(parts, monkeypatch, wait=0.3)  # and the output stays wrong
    assert wait_for(lambda: any("resumed by itself" in message for message in events(parts)), seconds=4.0)
    assert wait_for(lambda: runtime.identity._auto_tries == 1 and status(parts)["session"]["holds"]["identity"], seconds=6.0)
    assert runtime.identity._auto_wait() == pytest.approx(0.6)  # twice the first wait
    assert status(parts)["identity"]["guard"]["state"] == "fallback"


def test_staying_on_the_still_picture_stops_the_automatic_resume_until_the_person_resumes(parts, monkeypatch):
    runtime, scorer, client = fall_back(parts, monkeypatch, wait=0.5)
    assert client.post("/api/session/stay").status_code == 200
    guard = status(parts)["identity"]["guard"]
    assert guard["staying"] is True and guard["resumes_in"] is None
    assert "Staying on the still picture until you resume." in events(parts)
    scorer.alike = 0.9
    time.sleep(1.0)
    assert status(parts)["session"]["holds"]["identity"] is True
    assert not any("resumed by itself" in message for message in events(parts))
    assert client.post("/api/session/resume").status_code == 200
    assert wait_for(lambda: runtime.session.latest_pair().live is True)
    assert status(parts)["identity"]["guard"]["staying"] is False


def test_checks_that_do_not_pass_again_and_again_make_the_next_one_wait(parts, monkeypatch):
    """A recording passes the prompt about one attempt in seven: it may not simply be tried again and again."""
    enrol(parts)
    ask_for(monkeypatch, "turn_right", "open_mouth", seconds=0.2)
    client, runtime = parts["client"], parts["runtime"]
    for tries in range(1, 4):  # a photograph held up three times: refused each time, nothing to wait for yet
        assert client.post("/api/session/start", json={"input": "camera:0"}).status_code == 200
        assert wait_for(lambda: status(parts)["session"]["state"] == "error")
        assert status(parts)["consent_attempts"]["failures"] == tries
    reply = client.post("/api/session/start", json={"input": "camera:0"})
    assert reply.status_code == 409
    assert reply.json()["detail"].startswith("3 checks in a row did not pass.")
    assert "can start in 1 min" in reply.json()["detail"] or "can start in 59 s" in reply.json()["detail"]
    assert status(parts)["consent_attempts"]["wait_seconds"] > 0
    assert parts["client"].post("/api/enrolment/take").status_code == 409  # verifying a face waits as well
    # The minute passes. The person themselves answers the prompt, and the count starts afresh.
    runtime.attempts._failures = [at - 61.0 for at in runtime.attempts._failures]
    ask_for(monkeypatch)
    start(parts)
    assert status(parts)["consent_attempts"]["failures"] == 0


def test_identity_fallback_can_be_switched_off(parts):
    start(parts)
    runtime, scorer, client = watch_identity_quickly(parts)
    client.patch("/api/features/identity_guard", json={"enabled": False})
    scorer.alike = 0.2
    assert wait_for(lambda: status(parts)["identity"]["csim"] == 0.2, seconds=4.0)
    time.sleep(0.3)
    assert status(parts)["session"]["holds"]["identity"] is False  # measured, shown, and not acted on

    client.patch("/api/features/identity_guard", json={"enabled": True})
    assert wait_for(lambda: status(parts)["session"]["holds"]["identity"], seconds=4.0)
    client.patch("/api/features/identity_guard", json={"enabled": False})  # switching it off lets the output go live
    assert wait_for(lambda: status(parts)["session"]["holds"]["identity"] is False, seconds=4.0)
    assert wait_for(lambda: runtime.session.latest_pair().live is True)


def test_a_new_session_starts_with_a_clean_identity_record(parts):
    start(parts)
    runtime, scorer, client = watch_identity_quickly(parts)
    scorer.alike = 0.2
    assert wait_for(lambda: status(parts)["session"]["holds"]["identity"], seconds=4.0)
    client.post("/api/session/stop")
    scorer.alike = 0.9
    start(parts)
    assert status(parts)["session"]["holds"]["identity"] is False
    assert wait_for(lambda: runtime.session.latest_pair().live is True)
    assert wait_for(lambda: status(parts)["identity"]["guard"]["state"] == "steady", seconds=4.0)


def watch_delay_quickly(parts, monkeypatch):
    """The watchdog reads the mean of two seconds. For a test, a fifth of a second."""
    monkeypatch.setattr("neuropresence.server.session.WATCHDOG_AFTER_SECONDS", 0.0)
    parts["runtime"].session._watchdog = DelayWatchdog(150.0, window=0.2, clear_seconds=0.05)


def test_a_picture_that_arrives_late_is_held_back_until_the_delay_recovers(parts, monkeypatch):
    watch_delay_quickly(parts, monkeypatch)
    start(parts)
    runtime, engine, feed = parts["runtime"], parts["engines"][0], parts["feeds"][-1]
    assert status(parts)["session"]["holds"]["delay"] is False

    feed.lag = 0.3  # every frame is already 300 ms old when the session gets it
    assert wait_for(lambda: status(parts)["session"]["holds"]["delay"], seconds=4.0)
    assert any("arriving late" in message for message in events(parts))
    assert wait_for(lambda: level(runtime.session.latest_pair().output) == pytest.approx(level(FRAME)))
    assert runtime.session.latest_pair().live is False
    drawn = engine.drives
    assert wait_for(lambda: engine.drives > drawn + 5)  # still drawn, so that the delay stays measured
    assert status(parts)["session"]["metrics"]["render_ms"] == 3.0

    feed.lag = 0.0
    assert wait_for(lambda: status(parts)["session"]["holds"]["delay"] is False, seconds=4.0)
    assert wait_for(lambda: runtime.session.latest_pair().live is True)
    assert any("The delay is back" in message for message in events(parts))


def test_the_delay_watchdog_can_be_switched_off(parts, monkeypatch):
    watch_delay_quickly(parts, monkeypatch)
    start(parts)
    feed = parts["feeds"][-1]
    feed.lag = 0.3
    assert wait_for(lambda: status(parts)["session"]["holds"]["delay"], seconds=4.0)
    parts["client"].patch("/api/features/delay_watchdog", json={"enabled": False})
    assert wait_for(lambda: status(parts)["session"]["holds"]["delay"] is False)
    assert wait_for(lambda: parts["runtime"].session.latest_pair().live is True)  # late, and shown all the same


def test_starting_twice_and_unknown_inputs_are_refused(parts):
    start(parts)
    twice = parts["client"].post("/api/session/start", json={"input": "camera:0"})
    assert twice.status_code == 409 and twice.json()["detail"] == "A session is already running."
    assert parts["client"].post("/api/session/start", json={"input": "camera:9"}).status_code == 409


def test_stop_returns_to_idle_and_releases_the_camera(parts):
    start(parts)
    assert parts["client"].post("/api/session/stop").json()["session"]["state"] == "idle"
    assert parts["feeds"][0].closed
    assert parts["runtime"].latest_pair() is None
    start(parts)  # and it can be started again
    assert len(parts["feeds"]) == 2 and len(parts["engines"]) == 1  # the models are loaded once


def test_camera_failure_is_reported_and_recoverable(parts):
    enrol(parts)
    runtime = parts["runtime"]
    good_feed = runtime.make_feed

    def broken(source):
        raise SessionError("Camera 0 could not be opened. Check that it is connected and not in use by another app.")

    runtime.make_feed = broken
    parts["client"].post("/api/session/start", json={"input": "camera:0"})
    assert wait_for(lambda: status(parts)["session"]["state"] == "error")
    assert status(parts)["session"]["message"].startswith("Camera 0 could not be opened")
    runtime.make_feed = good_feed
    start(parts)


def test_a_sample_clip_without_a_front_facing_face_is_an_error(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.session.SAMPLE_SOURCE_SECONDS", 0.2)
    parts["tracker"].yaw = 45.0
    parts["client"].post("/api/session/start", json={"input": "sample:d0"})
    assert wait_for(lambda: status(parts)["session"]["state"] == "error")
    assert "front-facing" in status(parts)["session"]["message"]
    assert parts["feeds"][0].closed


def test_lost_face_falls_back_and_is_logged(parts):
    start(parts)
    parts["tracker"].status = TrackStatus.NO_FACE
    assert wait_for(lambda: parts["runtime"].session.latest_pair().live is False)
    pair = parts["runtime"].session.latest_pair()
    assert pair.status == "no_face"
    # Not at once: the last live frame is held for a moment, then fades into the enrolled picture.
    assert wait_for(lambda: level(parts["runtime"].session.latest_pair().output) == pytest.approx(level(FRAME)))
    parts["tracker"].status = TrackStatus.OK
    assert wait_for(lambda: parts["runtime"].session.latest_pair().live is True)
    assert "No face in view. Showing the enrolled picture." in events(parts)
    assert "Face found. Reenactment resumed." in events(parts)


def test_neutral_reset(parts):
    assert parts["client"].post("/api/session/neutral").status_code == 409
    start(parts)
    assert parts["engines"][0].resets == 1  # the session began by waiting for a neutral pose
    assert parts["client"].post("/api/session/neutral").json() == {"ok": True}
    assert parts["engines"][0].resets == 2  # and the button takes a new one


# ---------------------------------------------------------------- features


def test_reenactment_switch(parts):
    start(parts)
    client = parts["client"]
    reply = client.patch("/api/features/reenactment", json={"enabled": False})
    assert reply.json()["enabled"] is False
    assert wait_for(lambda: parts["runtime"].session.latest_pair().live is False)
    assert parts["runtime"].session.latest_pair().status == "ok"  # still tracked, just not animated
    client.patch("/api/features/reenactment", json={"enabled": True})
    assert wait_for(lambda: parts["runtime"].session.latest_pair().live is True)
    assert "Reenactment turned off." in events(parts)


def test_unknown_feature(parts):
    assert parts["client"].patch("/api/features/teleport", json={"enabled": True}).status_code == 404


# ------------------------------------------------------------------ stream


def test_stream_sends_status_then_frames(parts):
    start(parts)
    with parts["client"].websocket_connect("/api/stream") as socket:
        first = json.loads(socket.receive_text())
        assert first["status"]["session"]["state"] == "running"
        assert any(e["message"] == "Session started on Camera 0." for e in first["events"])
        frame = None
        for _ in range(50):
            message = socket.receive()
            if message.get("bytes"):
                frame = message["bytes"]
                break
        assert frame is not None
    header, camera, output = unpack_frame(frame)
    assert header["kind"] == "live" and header["live"] is True and header["status"] == "ok"
    assert cv2.imdecode(np.frombuffer(camera, np.uint8), cv2.IMREAD_COLOR).shape == FRAME.shape
    assert level(cv2.imdecode(np.frombuffer(output, np.uint8), cv2.IMREAD_COLOR)) == pytest.approx(200, abs=2)


def test_stream_survives_a_failing_status_reading(parts):
    start(parts)
    runtime = parts["runtime"]
    real_status, calls = runtime.status, []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise AttributeError("partially initialized module")
        return real_status()

    runtime.status = flaky
    with parts["client"].websocket_connect("/api/stream") as socket:
        texts = 0
        for _ in range(200):
            message = socket.receive()
            if message.get("text"):
                texts += 1
                break
        assert texts == 1  # the stream is still open and sent the next reading
    assert len(calls) >= 2


def test_frame_packing_round_trip_and_overlay():
    camera = np.zeros((720, 1280, 3), dtype=np.uint8)
    output = np.full((720, 1280, 3), 90, dtype=np.uint8)
    landmarks = np.array([[640.0, 360.0]], dtype=np.float32)
    pair = FramePair(7, camera, output, True, "ok", landmarks)
    header, plain, _ = unpack_frame(pack_frame(pair, overlay=False))
    assert header == {"id": 7, "kind": "live", "live": True, "status": "ok", "camera_bytes": len(plain),
                      "output_bytes": header["output_bytes"], "output_size": [1280, 720]}
    plain = cv2.imdecode(np.frombuffer(plain, np.uint8), cv2.IMREAD_COLOR)
    assert plain.shape == (360, 640, 3)  # the camera preview is shrunk; the output is not
    assert plain.max() < 10
    _, marked, big = unpack_frame(pack_frame(pair, overlay=True))
    marked = cv2.imdecode(np.frombuffer(marked, np.uint8), cv2.IMREAD_COLOR)
    assert marked[180, 320].max() > 100  # the landmark, at half scale
    assert cv2.imdecode(np.frombuffer(big, np.uint8), cv2.IMREAD_COLOR).shape == (720, 1280, 3)
    assert camera.max() == 0  # the frame itself is never drawn on


def test_an_upright_output_is_sent_no_larger_than_its_monitor():
    upright = np.full((1280, 960, 3), 90, dtype=np.uint8)  # the size of a picture taken with a phone held upright
    header, _, sent = unpack_frame(pack_frame(FramePair(1, np.zeros((720, 1280, 3), np.uint8), upright, True, "ok", None)))
    assert cv2.imdecode(np.frombuffer(sent, np.uint8), cv2.IMREAD_COLOR).shape == (720, 540, 3)
    assert header["output_size"] == [960, 1280]  # what the page says the output's size is
    preview = unpack_frame(pack_frame(FramePair(2, upright, None, False, "ok", None, kind="preview")))[0]
    assert preview["output_size"] is None


def test_a_preview_frame_has_no_output_and_a_larger_camera_picture():
    pair = FramePair(3, np.zeros((720, 1280, 3), dtype=np.uint8), None, False, "ok", None, kind="preview")
    header, camera, output = unpack_frame(pack_frame(pair))
    assert header["kind"] == "preview" and header["output_bytes"] == 0 and output == b""
    assert cv2.imdecode(np.frombuffer(camera, np.uint8), cv2.IMREAD_COLOR).shape == (540, 960, 3)


# ----------------------------------------------------------------- metrics


def test_metrics_window_averages_recent_frames_only():
    window = MetricsWindow(seconds=2.0)
    assert window.summary(now=0.0)["fps"] is None
    timing = {"tracker": 10.0, "motion": 20.0, "render": 90.0, "compose": 5.0, "total": 125.0}
    window.add(0.0, {"tracker": 500.0, "total": 500.0}, 600.0, False, 0)  # will be too old
    for i in range(11):
        window.add(10.0 + i * 0.1, timing, 140.0, True, 2)
    summary = window.summary(now=11.0)
    assert summary["fps"] == pytest.approx(10.0)
    assert summary["pipeline_ms"] == 125.0
    assert summary["end_to_end_ms"] == 140.0
    assert summary["stages_ms"] == {"tracker": 10.0, "motion": 20.0, "render": 90.0, "compose": 5.0}
    assert summary["render_ms"] == 90.0
    assert summary["dropped_share"] == pytest.approx(2 / 3, abs=0.001)
    assert summary["live_share"] == 1.0
    assert window.total_frames == 12
    assert window.summary(now=20.0)["fps"] is None  # nothing recent


def test_metrics_separate_render_time_from_the_average_frame():
    """With half the frames not reenacted, the render time per reenacted frame stays the
    same while the average frame spends half as long rendering."""
    window = MetricsWindow(seconds=5.0)
    live = {"tracker": 10.0, "motion": 20.0, "render": 90.0, "compose": 5.0, "total": 125.0}
    fallback = {"tracker": 10.0, "total": 10.0}
    for i in range(10):
        window.add(i * 0.1, live if i % 2 == 0 else fallback, 100.0, i % 2 == 0, 0)
    summary = window.summary(now=1.0)
    assert summary["render_ms"] == 90.0
    assert summary["stages_ms"] == {"tracker": 10.0, "motion": 10.0, "render": 45.0, "compose": 2.5}
    assert summary["live_share"] == 0.5
    for i in range(10, 20):
        window.add(i * 0.1, fallback, 100.0, False, 0)
    assert window.summary(now=7.0)["render_ms"] is None  # nothing was reenacted lately


# ----------------------------------------------------- consent and disclosure


def test_a_camera_session_starts_only_once_the_prompt_is_answered(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_left", "blink")
    client, runtime, engine = parts["client"], parts["runtime"], parts["engines"][0]
    assert client.post("/api/session/start", json={"input": "camera:0"}).status_code == 200
    assert wait_for(lambda: (status(parts)["session"]["consent"] or {}).get("action") == "turn_left")
    session = status(parts)["session"]
    assert session["state"] == "starting" and session["message"] == "Checking that it is you"
    assert session["consent"]["prompt"] == "Turn your head to your left"
    assert (session["consent"]["step"], session["consent"]["steps"]) == (1, 2)
    pair = runtime.session.latest_pair()  # the camera is shown meanwhile, beside the still picture
    assert pair.live is False and is_marked(pair.output) and level(pair.output) == pytest.approx(level(FRAME))
    assert engine.drives == 0  # nothing is animated before the check has passed
    asked = answer(parts, lambda: status(parts)["session"]["consent"], lambda: status(parts)["session"]["state"] != "starting")
    assert asked == ["turn_left", "blink"]
    assert wait_for(lambda: status(parts)["session"]["state"] == "running")
    assert status(parts)["session"]["consent"]["stage"] == "passed"
    assert any(message.startswith("The liveness check was passed") for message in events(parts))
    assert wait_for(lambda: engine.drives > 0)
    client.post("/api/session/stop")
    assert status(parts)["session"]["consent"] is None


def test_a_face_that_does_nothing_cannot_start_a_session(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_right", "open_mouth", seconds=0.3)
    parts["feeds"].clear()
    parts["client"].post("/api/session/start", json={"input": "camera:0"})  # a photograph: the right face, doing nothing
    assert wait_for(lambda: status(parts)["session"]["state"] == "error")
    session = status(parts)["session"]
    assert session["message"] == "Your head did not turn to your right within 0.3 seconds."
    assert session["consent"]["stage"] == "refused" and session["consent"]["failure"] == "late"
    assert session["consent"]["match"] == 0.9  # the face matched: that is not enough
    assert parts["engines"][0].drives == 0 and parts["feeds"][0].closed
    assert parts["runtime"].session.latest_pair() is None and session["message"] in events(parts)
    ask_for(monkeypatch)  # and it can be tried again
    start(parts)


def test_an_action_missed_once_is_asked_for_again_and_the_session_still_starts(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_left", "blink", seconds=0.4)
    client = parts["client"]
    assert client.post("/api/session/start", json={"input": "camera:0"}).status_code == 200
    # The person is still reading: the first time the turn is asked for, nothing is done.
    assert wait_for(lambda: (status(parts)["session"]["consent"] or {}).get("note") == "Not seen in time. Once more.")
    assert status(parts)["session"]["state"] == "starting"
    asked = answer(parts, lambda: status(parts)["session"]["consent"], lambda: status(parts)["session"]["state"] != "starting")
    assert asked[-2:] == ["turn_left", "blink"]
    assert wait_for(lambda: status(parts)["session"]["state"] == "running")
    consent = status(parts)["session"]["consent"]
    assert consent["stage"] == "passed" and consent["note"] == ""


def test_another_person_cannot_start_a_session(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_left", "blink")
    monkeypatch.setattr(FakeScorer, "face", (0.0, 1.0))  # someone else sits down at the camera
    parts["client"].post("/api/session/start", json={"input": "camera:0"})
    asked = answer(parts, lambda: status(parts)["session"]["consent"], lambda: status(parts)["session"]["state"] != "starting")
    # Refused within the first action at the latest. The prompt asks for it once the face is seen at rest, and the
    # refusal takes two face readings: on a fast machine it comes first, on a slower one (the CI machines) the first
    # action may be shown for a moment. Either way nothing is animated, which the rest of this test holds.
    assert asked in ([], ["turn_left"])
    session = status(parts)["session"]
    assert session["state"] == "error"
    assert session["message"] == ("The face at the camera is not the face that was verified, so the session was not "
                                  "started. A picture is animated only for the person it belongs to.")
    assert session["consent"]["failure"] == "identity" and session["consent"]["match"] == 0.1
    assert parts["engines"][0].drives == 0


def test_someone_else_sitting_down_during_a_session_gets_the_still_picture(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.runtime.WATCH_SECONDS", 0.03)
    start(parts)
    runtime, _, client = watch_identity_quickly(parts)
    client.patch("/api/features/identity_guard", json={"enabled": False})  # the consent watch alone is looked at here
    assert wait_for(lambda: runtime.session.latest_pair().live)
    assert status(parts)["identity"]["consent"]["held"] is False
    monkeypatch.setattr(FakeScorer, "face", (0.0, 1.0))  # the person who passed the check gets up, another sits down
    assert wait_for(lambda: status(parts)["session"]["holds"]["consent"])
    assert status(parts)["identity"]["consent"] == {"held": True, "match": 0.1}
    assert wait_for(lambda: level(runtime.session.latest_pair().output) == pytest.approx(level(FRAME)))
    assert runtime.session.latest_pair().live is False
    assert ("The face at the camera is not the verified face (match 0.10). Showing the still picture until the "
            "verified face is back.") in events(parts)
    neutrals = parts["engines"][0].resets
    monkeypatch.setattr(FakeScorer, "face", (1.0, 0.0))
    assert wait_for(lambda: not status(parts)["session"]["holds"]["consent"])
    assert "The verified face is back (match 0.90). Reenactment resumed." in events(parts)
    assert wait_for(lambda: runtime.session.latest_pair().live)
    assert parts["engines"][0].resets > neutrals  # with a fresh neutral pose
    client.post("/api/session/stop")
    start(parts)
    assert status(parts)["session"]["holds"]["consent"] is False


def test_a_sample_clip_is_not_checked_and_is_marked_all_the_same(parts):
    start(parts, "sample:d0")
    session = status(parts)["session"]
    assert session["consent"] is None and session["holds"]["consent"] is False
    assert is_marked(parts["runtime"].session.latest_pair().output)


def test_every_frame_a_session_puts_out_carries_the_mark(parts):
    start(parts)
    runtime = parts["runtime"]
    assert wait_for(lambda: runtime.session.latest_pair().live)
    pair = runtime.session.latest_pair()
    assert is_marked(pair.output) and not is_marked(pair.camera)
    _, _, output = unpack_frame(pack_frame(pair))  # and it is still there in what the browser is sent
    assert is_marked(cv2.imdecode(np.frombuffer(output, np.uint8), cv2.IMREAD_COLOR))
    parts["tracker"].status = TrackStatus.NO_FACE
    assert wait_for(lambda: level(runtime.session.latest_pair().output) == pytest.approx(level(FRAME)))
    assert is_marked(runtime.session.latest_pair().output)  # the still picture too
    parts["client"].patch("/api/features/reenactment", json={"enabled": False})
    parts["tracker"].status = TrackStatus.OK
    assert wait_for(lambda: runtime.session.latest_pair().status == "ok")
    assert is_marked(runtime.session.latest_pair().output)
    assert not is_marked(runtime.enrolment.picture)  # what is stored is the picture as it was uploaded
    assert "disclosure" not in {feature["key"] for feature in status(parts)["features"]}  # and there is no switch for it


def test_a_face_is_verified_only_once_the_prompt_is_answered(parts, monkeypatch):
    ask_for(monkeypatch, "open_mouth", "turn_right")
    client = parts["client"]
    client.post("/api/enrolment/preview/start", json={"input": "camera:0"})
    assert wait_for(lambda: preview_state(parts)["ready"])
    assert preview_state(parts)["liveness"] is None
    with ThreadPoolExecutor(1) as pool:
        taking = pool.submit(client.post, "/api/enrolment/take")
        assert wait_for(lambda: (preview_state(parts)["liveness"] or {}).get("action") == "open_mouth")
        assert preview_state(parts)["taking"] and status(parts)["enrolment"]["candidate"] is None
        asked = answer(parts, lambda: preview_state(parts)["liveness"], taking.done)
        reply = taking.result(timeout=10.0)
    assert asked == ["open_mouth", "turn_right"]
    assert reply.status_code == 200 and reply.json()["passed"]  # the picture is taken after the prompt, facing the camera
    assert preview_state(parts)["liveness"]["stage"] == "passed"
    assert client.post("/api/enrolment/confirm").json()["face"] is not None


def test_a_photograph_held_to_the_camera_cannot_be_verified(parts, monkeypatch):
    ask_for(monkeypatch, "turn_left", "blink", seconds=0.3)
    client = parts["client"]
    client.post("/api/enrolment/preview/start", json={"input": "camera:0"})
    assert wait_for(lambda: preview_state(parts)["ready"])
    refused = client.post("/api/enrolment/take")  # every check on the picture passes; nothing moves
    assert refused.status_code == 422
    assert refused.json()["detail"] == "Your head did not turn to your left within 0.3 seconds."
    assert preview_state(parts)["liveness"]["stage"] == "refused" and preview_state(parts)["taking"] is False
    assert status(parts)["enrolment"]["candidate"] is None and status(parts)["enrolment"]["face"] is None
    assert client.post("/api/enrolment/confirm").status_code == 409


def test_a_pose_of_someone_else_is_not_registered(parts, monkeypatch):
    verify_face(parts)
    client = parts["client"]
    monkeypatch.setattr(FakeScorer, "face", (0.0, 1.0))  # someone else sits down to register a pose
    parts["tracker"].yaw = -60.0
    assert client.post("/api/enrolment/pose/left/start", json={"input": "camera:0"}).status_code == 200
    assert wait_for(lambda: preview_state(parts)["ready"])
    candidate = client.post("/api/enrolment/take").json()
    assert candidate["passed"] is False and candidate["checks"][-1]["value"] == 0.1
    assert candidate["hint"] == "This is not the face you verified with the camera. Only you can register a pose."
    assert client.post("/api/enrolment/confirm").status_code == 409
    assert status(parts)["enrolment"]["face"]["poses"] == {}


def test_a_session_needs_a_verified_face_and_the_identity_model(parts, monkeypatch):
    runtime = parts["runtime"]
    enrol(parts)
    face, runtime.face = runtime.face, None  # a picture enrolled, and no face to match the camera with
    refused = parts["client"].post("/api/session/start", json={"input": "camera:0"})
    assert refused.status_code == 409 and refused.json()["detail"].startswith("Verify your face with the camera first.")
    runtime.face = face

    def missing():
        raise FileNotFoundError("w600k_r50.onnx")

    monkeypatch.setattr(runtime, "scorer", missing)
    parts["client"].post("/api/session/start", json={"input": "camera:0"})
    assert wait_for(lambda: status(parts)["session"]["state"] == "error")
    assert status(parts)["session"]["message"].startswith("The identity model is not installed, so it cannot be checked")


def test_a_consent_hold_takes_the_place_of_an_identity_hold(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.runtime.WATCH_SECONDS", 0.03)
    start(parts)
    runtime, _, client = watch_identity_quickly(parts)
    assert wait_for(lambda: runtime.session.latest_pair().live)
    runtime.session.hold_for_identity(True)  # as the guard does when the output has stopped matching the picture
    monkeypatch.setattr(FakeScorer, "face", (0.0, 1.0))  # and it was someone else at the camera all along
    assert wait_for(lambda: status(parts)["session"]["holds"]["consent"])
    assert status(parts)["session"]["holds"]["identity"] is False
    assert status(parts)["identity"]["guard"]["state"] == "steady"
    monkeypatch.setattr(FakeScorer, "face", (1.0, 0.0))
    assert wait_for(lambda: runtime.session.latest_pair().live)  # back by itself: nothing is left to resume
    assert status(parts)["session"]["holds"] == {"identity": False, "delay": False, "consent": False}
    assert client.post("/api/session/resume").status_code == 409


# ---------------------------------------------------------------- even motion


def test_the_movement_is_shown_as_it_was_a_fixed_moment_ago(parts):
    start(parts)
    engine, client = parts["engines"][0], parts["client"]
    assert wait_for(lambda: engine.reads > 30)
    assert engine.reads == pytest.approx(engine.drives, abs=2)  # one reading for every frame drawn
    older = status(parts)["session"]["metrics"]["end_to_end_ms"]  # how old the movement is when the picture is ready
    assert client.patch("/api/features/even_motion", json={"enabled": False}).json()["enabled"] is False
    reads, drawn = engine.reads, engine.drives
    assert wait_for(lambda: engine.drives > drawn + 30)
    assert engine.reads <= reads + 1  # switched off: the engine reads the movement itself again, from the newest frame
    assert wait_for(lambda: status(parts)["session"]["metrics"]["end_to_end_ms"] < older - 2.0)  # which is newer
    client.patch("/api/features/even_motion", json={"enabled": True})
    assert wait_for(lambda: engine.reads > reads + 30)


def test_a_camera_slower_than_the_drawing_is_pointed_out_once(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.session.SLOW_CAMERA_AFTER_SECONDS", 0.2)
    monkeypatch.setattr(FakeFeed, "rate", 12.4, raising=False)  # a webcam in poor light
    start(parts)
    told = "The camera is delivering 12 frames a second, and the output cannot be faster than the camera"
    assert wait_for(lambda: any(message.startswith(told) for message in events(parts)))
    assert status(parts)["session"]["camera_fps"] == 12.4
    time.sleep(0.3)
    assert sum(message.startswith(told) for message in events(parts)) == 1
    parts["client"].post("/api/session/stop")
    assert status(parts)["session"]["camera_fps"] is None
    monkeypatch.setattr(FakeFeed, "rate", 30.0, raising=False)
    monkeypatch.setattr(FakeEngine, "drive", lambda self, face, at=None, steady=False, limit=False, motion=None: (
        time.sleep(0.04), np.full_like(self.source_frame, 200))[1])  # 40 ms a frame: 25 could be drawn, the camera gives 30
    start(parts)
    time.sleep(0.6)
    assert sum(message.startswith("The camera is delivering") for message in events(parts)) == 1  # nothing new to say


# ---------------------------------------------------------- virtual camera


def camera_card():
    from neuropresence.server.virtual_camera import card
    return card()


def sends_the_output(parts, camera):
    """Is the camera being sent the output of the session as it is now, mark and all, fitted to the device?"""
    from neuropresence.server.virtual_camera import fit
    pair = parts["runtime"].session.latest_pair()
    return (pair is not None and camera.newest is not None and is_marked(pair.output)
            and np.array_equal(camera.newest, fit(pair.output)))


def picture_in(sent, like=FRAME):
    """The part of a frame sent to the camera that holds the picture, without the bars beside or above it."""
    from neuropresence.server.virtual_camera import SAFE_HEIGHT_SHARE
    height, width = sent.shape[:2]
    scale = min(width / like.shape[1], SAFE_HEIGHT_SHARE * height / like.shape[0])
    w, h = int(round(like.shape[1] * scale)), int(round(like.shape[0] * scale))
    x, y = (width - w) // 2, (height - h) // 2
    return sent[y:y + h, x:x + w]


def test_the_virtual_camera_is_off_until_it_is_switched_on(parts):
    assert status(parts)["virtual_camera"] == {"on": False, "device": None, "reason": None, "showing": "nothing",
                                               "size": [1280, 720], "fps": 22}
    reply = parts["client"].post("/api/virtual-camera", json={"on": True})
    assert reply.status_code == 200 and reply.json()["on"] is True and reply.json()["device"] == "Test Camera"
    assert any("Virtual camera turned on" in message for message in events(parts))
    assert parts["client"].post("/api/virtual-camera", json={"on": False}).json()["on"] is False
    assert parts["cameras"][0].closed and status(parts)["virtual_camera"]["on"] is False


def test_a_meeting_sees_nothing_of_the_user_until_the_prompt_has_been_answered(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_left", "blink")
    client = parts["client"]
    client.post("/api/virtual-camera", json={"on": True})
    camera = parts["cameras"][0]
    assert wait_for(lambda: camera.sent >= 2)
    assert np.array_equal(camera.newest, camera_card())  # no session: the card, not the enrolled picture
    client.post("/api/session/start", json={"input": "camera:0"})
    assert wait_for(lambda: (status(parts)["session"]["consent"] or {}).get("action") == "turn_left")
    sent = camera.sent
    assert wait_for(lambda: camera.sent >= sent + 3)
    # The check is running and the Live Studio shows the still picture beside the camera. The meeting does not get it.
    assert np.array_equal(camera.newest, camera_card()) and status(parts)["virtual_camera"]["showing"] == "card"
    answer(parts, lambda: status(parts)["session"]["consent"], lambda: status(parts)["session"]["state"] != "starting")
    assert wait_for(lambda: status(parts)["virtual_camera"]["showing"] == "session")
    assert wait_for(lambda: parts["runtime"].session.latest_pair().live)
    assert wait_for(lambda: not np.array_equal(camera.newest, camera_card()) and sends_the_output(parts, camera))
    assert camera.newest.shape == (720, 1280, 3)
    client.post("/api/session/stop")
    assert wait_for(lambda: np.array_equal(camera.newest, camera_card()))  # the session is over: the card again


def test_a_face_that_does_nothing_never_reaches_the_meeting(parts, monkeypatch):
    enrol(parts)
    ask_for(monkeypatch, "turn_right", "open_mouth", seconds=0.3)
    parts["client"].post("/api/virtual-camera", json={"on": True})
    camera = parts["cameras"][0]
    parts["client"].post("/api/session/start", json={"input": "camera:0"})  # a photograph: the right face, doing nothing
    seen = []
    while status(parts)["session"]["state"] == "starting":
        seen.append(np.array_equal(camera.newest, camera_card()) if camera.newest is not None else True)
        time.sleep(0.02)
    assert status(parts)["session"]["state"] == "error" and seen and all(seen)
    assert np.array_equal(camera.newest, camera_card())


def frame_gaps(session, count):
    """The time between `count` frames as the session makes them, in seconds."""
    seen, times = session.wait_for_frame(None, 1.0), []
    while len(times) < count + 1:
        made = session.wait_for_frame(seen, 1.0)
        if made != seen:
            seen = made
            times.append(time.perf_counter())
    return [b - a for a, b in zip(times, times[1:])]


def test_while_the_meeting_is_sent_the_session_the_drawing_is_held_to_the_camera_rate(parts):
    """So that the meeting picks every frame up once and for the same time (virtual_camera.py, Even delivery)."""
    runtime, client = parts["runtime"], parts["client"]
    start(parts)
    assert runtime.output_pace() is None  # the virtual camera is off: drawn as fast as the card allows
    assert statistics.median(frame_gaps(runtime.session, 10)) < 0.03
    client.post("/api/virtual-camera", json={"on": True})
    assert runtime.output_pace() == 22
    gaps = frame_gaps(runtime.session, 12)
    assert 0.040 < statistics.median(gaps) < 0.052 and max(gaps[1:]) < 0.08
    client.patch("/api/features/even_delivery", json={"enabled": False})
    assert runtime.output_pace() is None
    assert statistics.median(frame_gaps(runtime.session, 10)) < 0.03
    client.patch("/api/features/even_delivery", json={"enabled": True})
    client.post("/api/virtual-camera", json={"on": False})
    assert runtime.output_pace() is None


def test_the_virtual_camera_sends_each_new_frame_of_the_session_as_soon_as_it_is_made(parts):
    runtime, client = parts["runtime"], parts["client"]
    client.post("/api/virtual-camera", json={"on": True})
    camera = parts["cameras"][0]
    start(parts)
    assert wait_for(lambda: status(parts)["virtual_camera"]["showing"] == "session")
    fresh, sent = runtime.virtual_camera.fresh, camera.sent
    time.sleep(1.0)
    made = runtime.virtual_camera.fresh - fresh
    assert 19 <= made <= 24  # about 22 frames in a second, at the camera's rate
    assert camera.sent - sent <= made + 1  # each sent once: nothing sent again in between


def test_the_studio_stream_sends_each_frame_of_the_session_as_soon_as_it_is_made(parts):
    """Not on a 10 ms look, which on Windows lasts a timer tick of 15.6 ms and left frames 0 to 17 ms late."""
    runtime, client = parts["runtime"], parts["client"]
    client.post("/api/virtual-camera", json={"on": True})  # the drawing held to 22 frames a second
    start(parts)
    with client.websocket_connect("/api/stream") as socket:
        ids, gaps, last = [], [], None
        while len(ids) < 16:
            message = socket.receive()
            if message.get("bytes"):
                now = time.perf_counter()
                ids.append(unpack_frame(message["bytes"])[0]["id"])
                if last is not None:
                    gaps.append(now - last)
                last = now
    assert len(set(ids)) == len(ids)  # no frame twice
    assert sum(b - a for a, b in zip(ids, ids[1:])) <= len(ids) + 1  # and hardly any skipped
    assert 0.040 < statistics.median(gaps[2:]) < 0.052  # they arrive at the rate they are made


def test_no_frames_are_sent_to_a_page_whose_tab_is_hidden(parts):
    """Behind a meeting nobody sees the monitors; packing and sending them costs the computer the drawing needs."""
    start(parts, "sample:d0")
    with parts["client"].websocket_connect("/api/stream") as socket:
        def messages(count):
            out = []
            while len(out) < count:
                message = socket.receive()
                out.append("frame" if message.get("bytes") else "status")
            return out

        assert "frame" in messages(30)  # seen: frames and status
        socket.send_text(json.dumps({"frames": False}))
        messages(3)  # what was already on its way
        assert set(messages(6)) == {"status"}  # hidden: status only
        socket.send_text("not json")  # ignored: the page can still ask for frames afterwards
        socket.send_text(json.dumps({"frames": True}))
        assert "frame" in messages(60)


def test_frames_come_back_to_a_page_whose_tab_is_seen_again(parts):
    start(parts, "sample:d0")
    with parts["client"].websocket_connect("/api/stream") as socket:
        socket.send_text(json.dumps({"frames": False}))
        time.sleep(0.6)
        socket.send_text(json.dumps({"frames": True}))
        kinds = []
        while len(kinds) < 60 and "frame" not in kinds[10:]:
            kinds.append("frame" if socket.receive().get("bytes") else "status")
        assert "frame" in kinds


def mouth_points(gap):
    """Face landmarks whose lips are `gap` of the distance between the eyes apart."""
    points = np.zeros((478, 2))
    points[33], points[263] = (0.0, 0.0), (100.0, 0.0)
    points[13], points[14] = (50.0, 60.0), (50.0, 60.0 + 100.0 * gap)
    return points


def test_a_mouth_that_stands_open_while_the_person_is_silent_is_put_right_and_said(parts):
    start(parts)
    session, repaired = parts["runtime"].session, []
    session._engine.repair_mouth = repaired.append
    now = time.perf_counter()
    with session._mouth_lock:  # the last seconds: the person's lips together the whole time
        session.mouth.reset()
        for step in range(60):
            session.mouth.camera(now - 3.0 + step * 0.05, 0.004)
    for _ in range(2):
        session.note_output_mouth(mouth_points(0.09))
    assert repaired == []  # a moment open is not yet a stuck mouth
    session.note_output_mouth(mouth_points(0.09))
    assert repaired == ["open"]
    assert any("stood open while yours was closed" in message for message in events(parts))
    session.note_output_mouth(None)  # no face found in the output: nothing to compare


def test_the_lips_at_the_camera_and_in_the_output_are_kept_with_the_figures(parts, monkeypatch):
    from neuropresence.server import session as session_module

    monkeypatch.setattr(session_module, "KEEP_FIGURES_SECONDS", 0.05)
    start(parts)
    session = parts["runtime"].session
    with session._mouth_lock:
        session.mouth.camera_gap, session.mouth.output_gap = 0.0123, 0.0456
    assert wait_for(lambda: [f for f in parts["runtime"].db.session(session.record_id, parts["runtime"].user_id)["figures"] if f["lips_output"] is not None])
    parts["client"].post("/api/session/stop")
    figures = parts["runtime"].db.session(session.record_id, parts["runtime"].user_id)["figures"]
    kept = [f for f in figures if f["lips_output"] is not None]
    assert kept and kept[-1]["lips_output"] == 0.0456


def test_a_sample_clip_is_not_sent_to_the_meeting(parts):
    parts["client"].post("/api/virtual-camera", json={"on": True})
    camera = parts["cameras"][0]
    start(parts, "sample:d0")
    assert wait_for(lambda: parts["runtime"].session.latest_pair() is not None and parts["runtime"].session.latest_pair().live)
    sent = camera.sent
    assert wait_for(lambda: camera.sent >= sent + 3)
    assert np.array_equal(camera.newest, camera_card())  # it animates someone else's face: the Live Studio only


def test_the_meeting_sees_the_still_picture_when_someone_else_sits_down(parts, monkeypatch):
    monkeypatch.setattr("neuropresence.server.runtime.WATCH_SECONDS", 0.03)
    start(parts)
    runtime, _, client = watch_identity_quickly(parts)
    client.post("/api/virtual-camera", json={"on": True})
    camera = parts["cameras"][0]
    assert wait_for(lambda: runtime.session.latest_pair().live)
    assert wait_for(lambda: camera.newest is not None and level(picture_in(camera.newest)) != pytest.approx(level(FRAME), abs=1))
    monkeypatch.setattr(FakeScorer, "face", (0.0, 1.0))  # someone else sits down
    assert wait_for(lambda: status(parts)["session"]["holds"]["consent"])
    assert wait_for(lambda: level(picture_in(camera.newest)) == pytest.approx(level(FRAME), abs=1) and sends_the_output(parts, camera))
    assert runtime.session.latest_pair().live is False  # the still picture, with its mark, is what the meeting gets


def test_a_missing_camera_driver_is_said_in_words(parts):
    parts["no_camera"] = True
    reply = parts["client"].post("/api/virtual-camera", json={"on": True})
    assert reply.status_code == 409 and "Install OBS Studio" in reply.json()["detail"]
    assert status(parts)["virtual_camera"]["on"] is False


def test_the_virtual_camera_comes_back_on_if_it_was_on_when_the_engine_stopped(parts):
    """So it is on, at its own rate, before a meeting opens it: a meeting keeps the rate it first finds."""
    client, runtime = parts["client"], parts["runtime"]
    client.post("/api/virtual-camera", json={"on": True})
    runtime.shutdown()
    again = make_runtime(parts["tmp"], parts)
    try:
        assert again.virtual_camera.on is True and again.virtual_camera.snapshot()["showing"] in ("card", "nothing")
        again.switch_virtual_camera(False)
    finally:
        again.shutdown()
    last = make_runtime(parts["tmp"], parts)
    try:
        assert last.virtual_camera.on is False  # switched off, it stays off
    finally:
        last.shutdown()


def test_the_virtual_camera_is_let_go_when_the_engine_shuts_down(parts):
    parts["client"].post("/api/virtual-camera", json={"on": True})
    parts["runtime"].shutdown()
    assert parts["cameras"][0].closed


# ------------------------------------------------------ virtual microphone


def test_the_virtual_microphone_is_off_until_it_is_switched_on(parts):
    found = status(parts)["virtual_microphone"]
    assert found["on"] is False and found["microphone"] == "Webcam" and found["microphones"] == ["Headset", "Webcam"]
    assert found["cable"] == "CABLE Input (VB-Audio Virtual Cable)" and found["delay_ms"] is None
    client = parts["client"]
    reply = client.patch("/api/virtual-microphone", json={"on": True, "microphone": "Headset"})
    assert reply.status_code == 200 and reply.json()["on"] is True
    voice = parts["voices"][0]
    assert (voice.microphone, voice.cable) == ("Headset", "CABLE Input (VB-Audio Virtual Cable)")
    assert any("Virtual microphone turned on: Headset" in message for message in events(parts))
    assert client.patch("/api/virtual-microphone", json={"offset_ms": 25}).json()["offset_ms"] == 25
    assert client.patch("/api/virtual-microphone", json={"on": False}).json()["on"] is False
    assert voice.closed and any(message == "Virtual microphone turned off." for message in events(parts))


def test_a_missing_cable_is_said_in_words(parts):
    parts["no_cable"] = True
    reply = parts["client"].patch("/api/virtual-microphone", json={"on": True})
    assert reply.status_code == 409 and "No virtual cable was found" in reply.json()["detail"]
    assert status(parts)["virtual_microphone"]["on"] is False


def test_the_voice_is_held_back_only_while_the_meeting_sees_the_user(parts):
    runtime = parts["runtime"]
    assert runtime.picture_delay() is None  # no session: the card, and no picture to keep in step with
    start(parts, "sample:d0")
    assert wait_for(lambda: runtime.session.delay_ms() is not None)
    assert runtime.picture_delay() is None  # a sample clip never reaches the meeting
    parts["client"].post("/api/session/stop")
    start(parts)
    assert wait_for(lambda: runtime.session.delay_ms() is not None)
    assert runtime.picture_delay() == pytest.approx(runtime.session.delay_ms(), abs=5)
    parts["client"].post("/api/virtual-camera", json={"on": True})
    # The meeting application picks frames up at the camera's rate: half an interval later, on average.
    assert runtime.picture_delay() == pytest.approx(runtime.session.delay_ms() + 500 / 22, abs=5)


def test_the_virtual_microphone_is_let_go_when_the_engine_shuts_down(parts):
    parts["client"].patch("/api/virtual-microphone", json={"on": True})
    parts["runtime"].shutdown()
    assert parts["voices"][0].closed


# --------------------------------------------------------------- the voice


def start_voice(parts):
    """Start a voice session and wait until it draws. The first one in a test run also loads PyTorch, which
    the session's conversion of the voice model's motion needs and which takes some seconds to import."""
    enrol(parts)
    reply = parts["client"].post("/api/session/start", json={"input": "voice:0"})
    assert reply.status_code == 200, reply.text
    assert wait_for(lambda: status(parts)["session"]["state"] == "running", seconds=60)
    assert wait_for(lambda: parts["runtime"].session.latest_pair() is not None)


def test_a_voice_session_starts_with_the_check_at_the_camera_then_closes_the_camera(parts):
    start_voice(parts)
    runtime = parts["runtime"]
    assert parts["sources"][-1] == 0  # the camera was opened, for the check
    assert wait_for(lambda: parts["feeds"][-1].closed)  # and closed once it was passed
    voice = parts["voices_made"][0]
    assert voice.started == runtime.picture_path()
    found = status(parts)["session"]
    assert found["voice"] is True and found["source"] == "enrolment"
    assert any("Session started with the camera off" in message for message in events(parts))


def test_the_voice_draws_the_picture_with_its_mark_and_the_camera_monitor_says_the_camera_is_off(parts):
    from neuropresence.server.session import camera_off_card
    start_voice(parts)
    runtime = parts["runtime"]
    assert wait_for(lambda: runtime.session.latest_pair() is not None and runtime.session.latest_pair().live)
    pair = runtime.session.latest_pair()
    assert is_marked(pair.output)
    assert np.array_equal(pair.camera, camera_off_card())
    assert pair.landmarks is None  # nothing for the consent watch to compare: there is no camera face


def test_the_voice_is_held_back_by_the_delay_of_the_voice_driven_picture(parts):
    start_voice(parts)
    runtime = parts["runtime"]
    assert wait_for(lambda: runtime.session.delay_ms() is not None)
    assert runtime.session.delay_ms() == pytest.approx(850, abs=30)  # from the speech heard to its frame drawn
    assert runtime.picture_delay() == pytest.approx(runtime.session.delay_ms(), abs=5)
    assert status(parts)["session"]["holds"]["delay"] is False  # the late picture is on purpose: no still picture


def test_the_meeting_gets_the_voice_driven_picture(parts):
    parts["client"].post("/api/virtual-camera", json={"on": True})
    start_voice(parts)
    assert wait_for(lambda: status(parts)["virtual_camera"]["showing"] == "session")


def test_stopping_a_voice_session_lets_the_microphone_and_the_model_go(parts):
    start_voice(parts)
    parts["client"].post("/api/session/stop")
    assert wait_for(lambda: status(parts)["session"]["state"] == "idle")
    assert parts["voices_made"][0].stopped
    assert status(parts)["session"]["voice"] is False


def test_a_voice_session_needs_the_verified_face_like_a_camera_session(parts):
    reply = parts["client"].post("/api/session/start", json={"input": "voice:0"})
    assert reply.status_code == 409 and "Enrol a picture first" in reply.json()["detail"]


def test_the_status_leaves_the_server_as_plain_json_whatever_numpy_put_in_it():
    from neuropresence.server.app import plain

    status = {"a": np.bool_(True), "b": [np.float64(1.5), (np.int64(2),)], "c": {"d": np.arange(3)}, "e": None, "f": "x"}
    out = plain(status)
    assert type(out["a"]) is bool
    assert json.loads(json.dumps(out)) == {"a": True, "b": [1.5, [2]], "c": {"d": [0, 1, 2]}, "e": None, "f": "x"}
