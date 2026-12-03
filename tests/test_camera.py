"""Tests for the Camera lifecycle, encoding, and synced state."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np
import pytest

from SpiriCamera import exif
from SpiriCamera.camera import (
    STATUS_RUNNING,
    STATUS_STOPPED,
    STATUS_WAITING,
    Camera,
    CameraError,
    CameraNotStartedError,
    FrameUnavailableError,
    topic_for_source,
)
from SpiriCamera.sources.base import SourceInfo

from .conftest import CaptureHolder

CameraFactory = Callable[..., Camera]


def wait_for(predicate: Callable[[], bool], timeout: float = 3.0) -> bool:
    """Poll until a predicate holds or the timeout expires.

    Parameters
    ----------
    predicate : Callable[[], bool]
        Condition to wait for.
    timeout : float
        Seconds to wait before giving up.

    Returns
    -------
    bool
        Whether the predicate became true.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class TestTopics:
    """Deriving a SpiriSynq topic from a source string."""

    @pytest.mark.parametrize(
        ("source", "topic"),
        [
            ("/dev/video0", "spiricamera_dev_video0"),
            ("testimage://pm5544", "spiricamera_testimage_pm5544"),
            ("rtsp://host/stream", "spiricamera_rtsp_host_stream"),
            ("", "spiricamera_camera"),
        ],
    )
    def test_topic_for_source(self, source: str, topic: str) -> None:
        """Topics are slugified and always non-empty."""
        assert topic_for_source(source) == topic

    def test_explicit_topic_wins(self, camera: CameraFactory) -> None:
        """A caller can name the topic instead of deriving it."""
        assert camera("testimage://", synq_topic="my_camera").synq_topic == "my_camera"


class TestConstruction:
    """Creating a camera."""

    def test_is_authoritative_by_default(self, camera: CameraFactory) -> None:
        """A normally-constructed camera is the thing running the device.

        This is what makes SpiriSynq prefix its topic with this
        machine's name rather than leave two hosts colliding on the
        same bare topic, and what makes its RPCs register at all.
        """
        assert camera("testimage://").synq_authoritive is True

    def test_authoritive_can_be_overridden(self, camera: CameraFactory) -> None:
        """The default is a default, not a rule; nothing here is fixed."""
        cam = camera("testimage://", synq_authoritive=False)
        assert cam.synq_authoritive is False

    def test_resolves_its_source(self, camera: CameraFactory) -> None:
        """The parsed description is available before starting."""
        cam = camera("testimage://pm5544")
        assert cam.source_str == "testimage://pm5544"
        assert cam.source.scheme == "testimage"
        assert cam.source.handler == "TestImageSource"
        assert cam.source.error == ""
        assert cam.handler is not None

    def test_starts_stopped_and_empty(self, camera: CameraFactory) -> None:
        """No device is touched and no frame exists until start()."""
        cam = camera("testimage://")
        assert cam.running is False
        assert cam.transport_jpeg.data == b""
        assert cam.received_width == 0

    def test_settings_are_stored(self, camera: CameraFactory) -> None:
        """Constructor arguments land on the synced fields."""
        cam = camera("testimage://", quality=55, max_width=320, max_height=240, max_framerate=12)
        assert (cam.transport_jpeg.quality, cam.max_width, cam.max_height, cam.max_framerate) == (
            55,
            320,
            240,
            12,
        )

    @pytest.mark.parametrize("source", ["", "   ", "bogus://x", "testimage://nope"])
    def test_bad_source_is_not_fatal(self, camera: CameraFactory, source: str) -> None:
        """An unusable source records the reason instead of raising.

        A camera is bound to a live-edited input field in the UI, so
        every half-typed string must be survivable.
        """
        cam = camera(source)
        assert cam.handler is None
        assert cam.source.error
        assert isinstance(cam.source, SourceInfo)

    def test_bad_source_refuses_to_start(self, camera: CameraFactory) -> None:
        """start() is where an unusable source becomes an error."""
        cam = camera("bogus://x")
        with pytest.raises(CameraError, match="cannot start"):
            cam.start()


class TestLifecycle:
    """Starting and stopping."""

    def test_start_opens_and_runs(self, camera: CameraFactory) -> None:
        """Starting marks the camera running and opens the source."""
        cam = camera("testimage://", max_framerate=10)
        cam.start()
        # The capture thread says so on its first pass.
        assert wait_for(lambda: cam.running)
        assert cam.handler is not None
        assert cam.handler.is_open

    def test_start_is_idempotent(self, camera: CameraFactory) -> None:
        """Starting twice does not spawn a second capture thread."""
        cam = camera("testimage://")
        cam.start()
        thread = cam._thread
        cam.start()
        assert cam._thread is thread

    def test_stop_releases(self, camera: CameraFactory) -> None:
        """Stopping closes the source and clears running."""
        cam = camera("testimage://")
        cam.start()
        cam.stop()
        assert cam.running is False
        assert cam.handler is not None
        assert not cam.handler.is_open

    def test_stop_without_start_is_harmless(self, camera: CameraFactory) -> None:
        """Stopping an idle camera does nothing."""
        camera("testimage://").stop()

    def test_restart(self, camera: CameraFactory) -> None:
        """A stopped camera can be started again."""
        cam = camera("testimage://")
        cam.start()
        cam.stop()
        cam.start()
        assert wait_for(lambda: cam.running)

    def test_background_thread_captures(self, camera: CameraFactory) -> None:
        """The capture thread fills in image without being driven."""
        cam = camera("testimage://", max_width=160, max_height=120, max_framerate=20)
        cam.start()
        assert wait_for(lambda: bool(cam.transport_jpeg.data))

    def test_no_thread_when_background_is_false(self, camera: CameraFactory) -> None:
        """Scripted use opens the device but captures nothing on its own."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        assert cam._thread is None
        assert cam.transport_jpeg.data == b""
        assert cam.read()

    def test_context_manager(self, camera: CameraFactory) -> None:
        """The camera starts on entry and stops on exit."""
        cam = camera("testimage://", max_width=160, max_height=120)
        with cam as entered:
            assert entered is cam
            assert wait_for(lambda: cam.running)
        assert cam.running is False


class TestRunningField:
    """``running`` is the camera's to set, from whether anything wants its frames."""

    def test_a_value_written_by_a_peer_is_put_right(self, camera: CameraFactory) -> None:
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()
        assert wait_for(lambda: cam.running)

        cam.running = False

        assert wait_for(lambda: cam.running)

    def test_writing_it_starts_nothing(self, camera: CameraFactory) -> None:
        """Only start() starts a camera; nothing remote can."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.running = True
        time.sleep(0.1)
        assert cam._thread is None
        assert not cam.transport_jpeg.data


class TestStatus:
    """The status field: what the camera is doing, in words."""

    def test_starts_stopped(self, camera: CameraFactory) -> None:
        """A resolvable source that has not been started is just stopped."""
        assert camera("testimage://").status == STATUS_STOPPED

    def test_running(self, camera: CameraFactory) -> None:
        """Capturing says so."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()
        assert wait_for(lambda: cam.status == STATUS_RUNNING)

    def test_stopped_again(self, camera: CameraFactory) -> None:
        """Stopping clears any earlier complaint, and nothing in flight writes over it."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()
        assert wait_for(lambda: cam.status == STATUS_RUNNING)
        cam.stop()
        time.sleep(0.1)
        assert cam.status == STATUS_STOPPED

    def test_reports_an_empty_source(self, camera: CameraFactory) -> None:
        """A camera with nowhere to look says so."""
        assert camera("").status == "no source configured"

    def test_reports_why_a_source_will_not_resolve(self, camera: CameraFactory) -> None:
        """The resolution failure is carried in full."""
        cam = camera("testimage://nope")
        assert "Unknown test image" in cam.status

    def test_reports_why_a_device_will_not_open(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """A source that resolves but will not open explains itself.

        Without this the UI could only say "stopped", since the source
        string itself was perfectly valid.
        """
        fake_capture(opened=False)
        cam = camera("v4l:///dev/video0")

        with pytest.raises(CameraError):
            cam.start(background=False)

        assert "Failed to open" in cam.status
        assert cam.source.error == ""

    def test_clears_once_a_source_works(self, camera: CameraFactory) -> None:
        """Fixing the source string clears the complaint."""
        cam = camera("testimage://nope")
        assert "Unknown test image" in cam.status

        cam.source_str = "testimage://pm5544"

        assert cam.status == STATUS_STOPPED

    def test_reports_a_failing_capture(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """A camera that opened but has produced no frame says so."""
        fake_capture(frames=[None])
        cam = camera("v4l:///dev/video0", max_framerate=30)
        cam.start()

        expected = f"{STATUS_WAITING}: {cam.synq_topic}: source produced no frame"
        assert wait_for(lambda: cam.status == expected)

    def test_recovers_after_a_failing_capture(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """Once frames flow again the complaint goes away."""
        frame = np.full((480, 640, 3), 5, np.uint8)
        # Fails once, then recovers.
        fake_capture(frames=[None, frame])
        cam = camera("v4l:///dev/video0", max_framerate=30)
        cam.start()

        assert wait_for(lambda: cam.status == STATUS_RUNNING)

    def test_is_writable(self, camera: CameraFactory) -> None:
        """Status is a synced field like any other, not a read-only view."""
        cam = camera("testimage://")
        cam.status = "poked"
        assert cam.status == "poked"


class TestReading:
    """Producing frames."""

    def test_read_before_start(self, camera: CameraFactory) -> None:
        """Reading a stopped camera is an error, not an empty frame."""
        with pytest.raises(CameraNotStartedError):
            camera("testimage://").read()

    def test_read_frame_before_start(self, camera: CameraFactory) -> None:
        """The raw-frame path refuses just as firmly."""
        with pytest.raises(CameraNotStartedError):
            camera("testimage://").read_frame()

    def test_read_returns_encoded_bytes(self, camera: CameraFactory) -> None:
        """read() encodes to JPEG and publishes to image."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        data = cam.read()

        assert data.startswith(b"\xff\xd8")
        assert cam.transport_jpeg.data == data

    def test_read_frame_returns_array(self, camera: CameraFactory) -> None:
        """read_frame() hands back raw pixels for every source type."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        frame = cam.read_frame()

        assert isinstance(frame, np.ndarray)
        assert frame.shape[2] == 3

    def test_dropped_frame_keeps_the_last_image(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """A momentary drop re-serves the previous frame."""
        good = np.full((480, 640, 3), 9, np.uint8)
        fake_capture(frames=[good, None])
        cam = camera("v4l:///dev/video0")
        cam.start(background=False)

        first = cam.read()
        second = cam.read()

        assert second == first

    def test_drop_with_no_previous_frame_raises(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """With nothing to fall back on, the caller is told."""
        fake_capture(frames=[None])
        cam = camera("v4l:///dev/video0")
        cam.start(background=False)

        with pytest.raises(FrameUnavailableError):
            cam.read()


class _StreamingCapture:
    """A stream that sends 30 fps whether or not it's read, as RTSP does.

    Frames nobody has read yet queue, like a socket's receive buffer;
    :py:meth:`read` hands back the oldest, waiting for it if it hasn't
    been sent.  Each frame carries its number in its first two pixels.
    """

    FPS = 30

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.started = time.monotonic()
        self.reads = 0
        self.released = False

    def isOpened(self) -> bool:  # noqa: N802 - cv2.VideoCapture's name
        return not self.released

    def set(self, prop: int, value: float) -> bool:
        return True

    def get(self, prop: int) -> float:
        return {cv2.CAP_PROP_FRAME_WIDTH: 8.0, cv2.CAP_PROP_FRAME_HEIGHT: 8.0}.get(prop, 0.0)

    def sent_at(self, number: int) -> float:
        return self.started + number / self.FPS

    def read(self) -> tuple[bool, np.ndarray]:
        number = self.reads
        self.reads += 1
        time.sleep(max(0.0, self.sent_at(number) - time.monotonic()))
        frame = np.zeros((8, 8, 3), np.uint8)
        frame[0, 0, 0], frame[0, 1, 0] = number % 256, number // 256
        return True, frame

    def release(self) -> None:
        self.released = True


class TestLiveSource:
    """A camera reading a stream must keep up with it, however slow its passes."""

    def test_a_slow_pass_does_not_leave_frames_queueing(
        self, camera: CameraFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The drone's 3 s of latency: passes longer than a frame, behind a 30 fps stream.

        A loop paced to max_framerate then read 20 frames a second off a
        stream sending 30, and the rest queued until the buffer was full.
        """
        streams: list[_StreamingCapture] = []

        def open_stream(*args: object, **kwargs: object) -> _StreamingCapture:
            streams.append(_StreamingCapture())
            return streams[-1]

        monkeypatch.setattr("SpiriCamera.sources.capture.cv2.VideoCapture", open_stream)
        cam = camera("rtsp://10.0.0.5/stream", max_framerate=30)
        ages: list[float] = []

        def slow_pass(frame: np.ndarray) -> np.ndarray:
            time.sleep(0.05)  # a frame and a half
            number = int(frame[0, 0, 0]) + 256 * int(frame[0, 1, 0])
            ages.append(time.monotonic() - streams[-1].sent_at(number))
            return frame

        monkeypatch.setattr(cam, "_render_overlays", slow_pass)
        cam.start()
        time.sleep(1.5)
        cam.stop()

        assert len(ages) > 10
        # Paced, the last frame was half a second old, and getting older.
        assert max(ages[-5:]) < 0.1

    def test_does_not_go_faster_than_max_framerate(
        self, camera: CameraFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unpaced, the loop still publishes no more than max_framerate."""
        monkeypatch.setattr("SpiriCamera.sources.capture.cv2.VideoCapture", _StreamingCapture)
        cam = camera("rtsp://10.0.0.5/stream", max_framerate=10)
        published: list[float] = []
        cam.transport_raw.data_changed.connect(lambda _frame: published.append(time.monotonic()))

        cam.start()
        time.sleep(1.5)
        cam.stop()

        rate = (len(published) - 1) / (published[-1] - published[0])
        assert 8 <= rate <= 11


class TestReceivedDimensions:
    """Reporting the frame that actually arrived."""

    def test_records_size_and_ratio(self, camera: CameraFactory) -> None:
        """received_* describes the real frame, not the request."""
        cam = camera("testimage://", max_width=1920, max_height=1080)
        cam.start(background=False)

        cam.read()

        # A 4:3 pattern fitted into a 16:9 request.
        assert (cam.received_width, cam.received_height) == (1440, 1080)
        assert cam.received_ratio == pytest.approx(4 / 3, abs=1e-3)

    def test_tracks_a_resolution_change(self, camera: CameraFactory) -> None:
        """Changing the bounds updates what is reported."""
        cam = camera("testimage://", max_width=320, max_height=240)
        cam.start(background=False)
        cam.read()

        cam.max_width, cam.max_height = 160, 120
        cam.read()

        assert (cam.received_width, cam.received_height) == (160, 120)

    def test_reports_device_size(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """A device that ignores the request still reports honestly."""
        fake_capture(width=640, height=480)
        cam = camera("v4l:///dev/video0", max_width=1920, max_height=1080)
        cam.start(background=False)

        cam.read()

        assert (cam.received_width, cam.received_height) == (640, 480)

    def test_shrinks_what_a_stream_sends_bigger(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """FFmpeg ignores a network stream's requested size; the frame is held to it."""
        fake_capture(width=1280, height=720)
        cam = camera("rtsp://camera/stream", max_width=1920, max_height=480)
        cam.start(background=False)

        cam.read()

        assert (cam.received_width, cam.received_height) == (853, 480)
        assert cam.transport_raw.data is not None
        assert cam.transport_raw.data.array.shape[:2] == (480, 853)

    def test_shrinks_a_static_frame_once(
        self,
        camera: CameraFactory,
        fake_capture: Callable[..., CaptureHolder],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The same frame again is not shrunk again (nor, so, encoded again)."""
        import SpiriCamera.camera as camera_module

        calls: list[tuple[int, int]] = []
        real_shrink = camera_module.shrink

        def counting_shrink(frame: np.ndarray, size: tuple[int, int]) -> np.ndarray:
            calls.append(size)
            return real_shrink(frame, size)

        monkeypatch.setattr(camera_module, "shrink", counting_shrink)
        fake_capture(width=1280, height=720)
        cam = camera("rtsp://camera/stream", max_width=640, max_height=360)
        cam.start(background=False)

        cam.read()
        cam.read()
        assert calls == [(640, 360)]


class TestEncoding:
    """Turning frames into bytes."""

    def test_reuses_the_encode_for_an_unchanged_frame(self, camera: CameraFactory) -> None:
        """A static source is encoded once, not once per read.

        Tagging is off because a tag carries a capture time, which makes
        every frame's final bytes differ on purpose; what is being
        checked here is that the expensive step underneath did not run
        again.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_enabled = False
        cam.start(background=False)

        assert cam.read() is cam.read()

    def test_quality_change_re_encodes(self, camera: CameraFactory) -> None:
        """Lowering quality produces a smaller frame immediately."""
        cam = camera("testimage://", max_width=320, max_height=240, quality=95)
        cam.start(background=False)
        large = cam.read()

        cam.transport_jpeg.quality = 10
        small = cam.read()

        assert len(small) < len(large)

    @pytest.mark.parametrize("mimetype", ["image/png", "image/gif"])
    def test_unsupported_mimetype(self, camera: CameraFactory, mimetype: str) -> None:
        """An unencodable mimetype names what is supported.

        PNG is in here deliberately: the camera used to offer it and no
        longer does, and a silent return to two containers would mean
        frames the tagging in :py:mod:`SpiriCamera.exif` cannot touch.
        """
        cam = camera("testimage://", max_width=160, max_height=120, mimetype=mimetype)
        cam.start(background=False)

        with pytest.raises(CameraError, match="image/jpeg"):
            cam.read()

    def test_encoded_frame_decodes(self, camera: CameraFactory) -> None:
        """The published bytes are a real image."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        decoded = cv2.imdecode(np.frombuffer(cam.read(), np.uint8), cv2.IMREAD_COLOR)

        assert decoded is not None
        assert decoded.shape[:2] == (120, 160)


class TestLiveSettings:
    """Settings that take effect without a restart."""

    def test_capture_settings_snapshot(self, camera: CameraFactory) -> None:
        """The camera's bounds are passed to the source verbatim."""
        cam = camera("testimage://", max_width=800, max_height=600, max_framerate=24)
        settings = cam.capture_settings()
        assert (settings.max_width, settings.max_height, settings.max_framerate) == (
            800,
            600,
            24,
        )

    @pytest.mark.parametrize("value", [640.0, "640", 640])
    def test_coerces_bound_values(self, camera: CameraFactory, value: object) -> None:
        """UI number fields and remote peers may send floats or strings."""
        cam = camera("testimage://")
        cam.max_width = value
        assert cam.capture_settings().max_width == 640

    @pytest.mark.parametrize("value", [None, 0, -5, "nonsense"])
    def test_rejects_unusable_bounds(self, camera: CameraFactory, value: object) -> None:
        """A cleared or nonsensical field never yields a zero dimension."""
        cam = camera("testimage://")
        cam.max_width = value
        assert cam.capture_settings().max_width >= 1

    def test_resolution_change_applies_to_next_frame(self, camera: CameraFactory) -> None:
        """No restart is needed to re-render at a new size."""
        cam = camera("testimage://", max_width=320, max_height=240)
        cam.start(background=False)
        cam.read()

        cam.max_width, cam.max_height = 160, 120

        assert cam.read_frame().shape[:2] == (120, 160)  # type: ignore[union-attr]

    def test_framerate_change_applies_to_the_loop(self, camera: CameraFactory) -> None:
        """The capture loop re-reads its interval every iteration."""
        cam = camera("testimage://", max_width=160, max_height=120, max_framerate=1)
        cam.start()
        cam.max_framerate = 30
        # At the original 1fps this would take a second per frame.
        assert wait_for(lambda: bool(cam.transport_jpeg.data), timeout=2.0)


class TestWaitingForSource:
    """A started camera waits for a source that is not there, then uses it."""

    @pytest.fixture(autouse=True)
    def fast_retries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("SpiriCamera.camera._SOURCE_RETRY_INTERVAL", 0.02)

    def test_starts_waiting(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        fake_capture(opened=False)
        cam = camera("v4l:///dev/video0")

        cam.start()

        assert wait_for(lambda: cam.running)
        assert cam.status.startswith(STATUS_WAITING)
        assert "Failed to open" in cam.status

    def test_captures_once_the_device_appears(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        fake_capture(opened=False)
        cam = camera("v4l:///dev/video0")
        cam.start()

        fake_capture(opened=True)

        assert wait_for(lambda: cam.status == STATUS_RUNNING and cam.transport_jpeg.data)
        assert cam.max_supported_width == 640

    def test_waits_again_when_the_device_disappears(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        frame = np.full((480, 640, 3), 5, np.uint8)
        holder = fake_capture(frames=[frame, None])
        cam = camera("v4l:///dev/video0")
        cam.start()
        assert wait_for(lambda: cam.transport_jpeg.data)

        unplugged = fake_capture(opened=False)
        unplugged.present = False
        holder.present = False
        assert wait_for(lambda: cam.status.startswith(STATUS_WAITING))
        assert "disappeared" in cam.status or "Failed to open" in cam.status
        assert cam.running is True

        fake_capture(opened=True)
        assert wait_for(lambda: cam.status == STATUS_RUNNING)

    def test_a_dropped_frame_is_not_a_lost_device(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        holder = fake_capture(frames=[None])
        cam = camera("v4l:///dev/video0")
        cam.start()

        assert wait_for(lambda: "source produced no frame" in cam.status)
        assert holder.capture is not None and not holder.capture.released

    def test_stop_ends_the_wait(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        fake_capture(opened=False)
        cam = camera("v4l:///dev/video0")
        cam.start()

        cam.stop()

        assert cam.status == STATUS_STOPPED
        assert cam._thread is None
        fake_capture(opened=True)
        time.sleep(0.1)
        assert cam.status == STATUS_STOPPED
        assert not cam.transport_jpeg.data

    def test_waits_for_an_unplugged_schemeless_device(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """``/dev/video7`` resolves before it exists, so a boot-time config works."""
        fake_capture(opened=False)
        cam = camera("/dev/video7")
        assert cam.source.error == ""

        cam.start()
        assert cam.status.startswith(STATUS_WAITING)

    def test_scripted_start_still_refuses(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """With no capture thread there is nothing to wait with."""
        fake_capture(opened=False)
        cam = camera("v4l:///dev/video0")

        with pytest.raises(CameraError):
            cam.start(background=False)
        assert cam.running is False


class TestRetargeting:
    """Changing the source string on a live camera."""

    def test_retarget_while_stopped(self, camera: CameraFactory) -> None:
        """A new source is resolved but not started."""
        cam = camera("testimage://")

        cam.source_str = "v4l:///dev/video0"

        assert cam.source.scheme == "v4l"
        assert cam.source.handler == "V4LSource"
        assert cam.running is False

    def test_retarget_while_running_restarts(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """A running camera follows its source string."""
        fake_capture()
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()

        cam.source_str = "v4l:///dev/video0"

        assert wait_for(lambda: cam.running)
        assert cam.source.handler == "V4LSource"

    def test_retarget_to_bad_source_stops(self, camera: CameraFactory) -> None:
        """An unusable new source stops the camera and records why."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()

        cam.source_str = "testimage://nope"

        assert cam.running is False
        assert cam.handler is None
        assert "Unknown test image" in cam.source.error

    def test_recovers_from_a_bad_source(self, camera: CameraFactory) -> None:
        """Typing a valid source after a bad one clears the error."""
        cam = camera("bogus://x")

        cam.source_str = "testimage://"

        assert cam.source.error == ""
        assert cam.handler is not None
        cam.start()
        assert wait_for(lambda: cam.running)

    def test_resumes_once_a_typed_source_works(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """A source typed a character at a time picks itself back up.

        Reproduces typing "/dev/video10" into the UI: the intermediate
        "/dev/vi" resolves, because the V4L handler claims any /dev path,
        but fails to open. The camera must resume on its own once the
        full path arrives rather than waiting for a manual start.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()
        assert wait_for(lambda: cam.running)

        fake_capture(opened=False)
        cam.source_str = "/dev/vi"
        assert cam.running is False

        fake_capture(opened=True)
        cam.source_str = "/dev/video10"

        assert wait_for(lambda: cam.running)
        assert cam.source.target == "/dev/video10"

    def test_resumes_after_an_unresolvable_source(self, camera: CameraFactory) -> None:
        """The same holds when the half-typed string does not resolve."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()

        cam.source_str = "testimag"
        assert cam.running is False
        assert cam.handler is None

        cam.source_str = "testimage://pm5544"

        assert wait_for(lambda: cam.running)

    def test_does_not_resume_when_stopped_by_hand(self, camera: CameraFactory) -> None:
        """Editing the source of a stopped camera leaves it stopped."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start()
        cam.stop()

        cam.source_str = "testimage://pm5544"

        assert cam.running is False

    def test_never_started_does_not_resume(self, camera: CameraFactory) -> None:
        """A camera that was never started stays stopped when retargeted."""
        cam = camera("testimage://", max_width=160, max_height=120)

        cam.source_str = "testimage://pm5544"

        assert cam.running is False

    def test_resumes_without_a_thread_when_scripted(self, camera: CameraFactory) -> None:
        """A camera started with background=False resumes the same way."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        cam.source_str = "testimage://pm5544"

        assert cam.running is True
        assert cam._thread is None

    def test_source_info_identity_is_stable(self, camera: CameraFactory) -> None:
        """Retargeting mutates the description rather than replacing it.

        UI bindings and sync subscriptions hold a reference to this
        object, so it must outlive a source change.
        """
        cam = camera("testimage://")
        info = cam.source

        cam.source_str = "v4l:///dev/video0"

        assert cam.source is info
        assert info.scheme == "v4l"


class TestCapabilities:
    """Reporting what the source can do."""

    def test_device_capabilities_are_copied(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """max_supported_* comes from the source at open time."""
        fake_capture(width=1920, height=1080, framerate=60)
        cam = camera("v4l:///dev/video0")

        cam.start(background=False)

        assert cam.max_supported_width == 1920
        assert cam.max_supported_height == 1080
        assert cam.max_supported_framerate == 60

    def test_a_live_resolution_change_reaches_the_device(
        self, camera: CameraFactory, fake_capture: Callable[..., CaptureHolder]
    ) -> None:
        """Lowering max_width while running must not need a restart."""
        holder = fake_capture(width=1920, height=1080)
        cam = camera("v4l:///dev/video0", max_width=1920, max_height=1080)
        cam.start(background=False)
        assert holder.capture is not None
        holder.capture.properties.clear()

        cam.max_width, cam.max_height = 320, 240
        cam.read()

        assert holder.capture.properties[cv2.CAP_PROP_FRAME_WIDTH] == 320
        assert holder.capture.properties[cv2.CAP_PROP_FRAME_HEIGHT] == 240

    def test_unbounded_source_reports_none(self, camera: CameraFactory) -> None:
        """A rendered source advertises no ceiling."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        assert cam.max_supported_width is None

    def test_describe_capabilities(self, camera: CameraFactory) -> None:
        """The human-readable summary covers both cases."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        assert cam.describe_capabilities() == "any size @ any rate"

        cam.max_supported_width, cam.max_supported_height = 640, 480
        cam.max_supported_framerate = 30
        assert cam.describe_capabilities() == "640x480 @ 30fps"

    def test_capability_fields_are_writable(self, camera: CameraFactory) -> None:
        """Nothing in SpiriSynq is read-only, including reported values."""
        cam = camera("testimage://")
        cam.max_supported_width = 4096
        assert cam.max_supported_width == 4096

    def test_identity_survives_when_source_reports_none(
        self,
        camera: CameraFactory,
        fake_capture: Callable[..., CaptureHolder],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A hand-set vendor is not clobbered by a silent source."""
        # An empty sysfs root means the source can report no identity.
        monkeypatch.setattr("SpiriCamera.sources.v4l._SYSFS_ROOT", tmp_path)
        fake_capture()
        cam = camera("v4l:///dev/video0")
        cam.vendor = "hand written"

        cam.start(background=False)

        assert cam.vendor == "hand written"


class TestReceivedIsDerivedFromTheFrame:
    """The dimensions of the frame that actually arrived."""

    def test_measured_from_the_encoded_image(self, camera: CameraFactory) -> None:
        """What the container declares, not what was asked for."""
        cam = camera("testimage://", max_width=320, max_height=240)
        cam.start(background=False)
        cam.read()

        assert (cam.received_width, cam.received_height) == (320, 240)
        assert cam.received_ratio == pytest.approx(4 / 3, abs=1e-4)

    def test_a_mirror_derives_them_from_bytes_alone(self, camera: CameraFactory) -> None:
        """A peer handed only the image works the rest out for itself.

        This is what buys the guarantee: no separate field can arrive
        late, out of order, or paired with the wrong picture.
        """
        source = camera("testimage://", max_width=320, max_height=240)
        source.start(background=False)
        frame = source.read()

        mirror = camera("", synq_authoritive=False)
        mirror.transport_jpeg.data = frame

        assert (mirror.received_width, mirror.received_height) == (320, 240)
        assert mirror.received_ratio == source.received_ratio

    def test_cleared_when_the_image_is(self, camera: CameraFactory) -> None:
        """No frame means no measurements of one, on a mirror that forgets its frame."""
        source = camera("testimage://", max_width=320, max_height=240)
        source.start(background=False)
        cam = camera("", synq_authoritive=False)
        cam.transport_jpeg.data = source.read()

        cam.transport_jpeg.data = b""

        assert (cam.received_width, cam.received_height, cam.received_ratio) == (
            0,
            0,
            0.0,
        )
        assert cam.received_framerate == 0.0

    def test_they_are_not_published(self) -> None:
        """Frame observations stay off the wire; see CameraBase."""
        skipped = {
            "received_width",
            "received_height",
            "received_ratio",
            "received_framerate",
            "_exif_tags",
            "_exif_timestamp",
        }

        assert not skipped & Camera.valid_sync_paths()


class TestReceivedFramerate:
    """The rate frames are actually arriving at, measured locally."""

    def test_zero_until_a_second_frame_arrives(self, camera: CameraFactory) -> None:
        """One frame is not yet a rate -- there is nothing to measure it
        against."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.read()

        assert cam.received_framerate == 0.0

    def test_measured_from_the_gap_between_frames(self, camera: CameraFactory) -> None:
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.read()

        cam._received_frame_at -= 0.5  # pretend the previous frame landed 0.5s ago
        cam.read()

        assert cam.received_framerate == pytest.approx(2.0, abs=0.1)

    def test_cleared_when_the_image_is(self, camera: CameraFactory) -> None:
        source = camera("testimage://", max_width=160, max_height=120)
        source.start(background=False)
        cam = camera("", synq_authoritive=False)
        cam.transport_jpeg.data = source.read()
        cam._received_frame_at -= 0.5
        cam.transport_jpeg.data = source.read()
        assert cam.received_framerate > 0

        cam.transport_jpeg.data = b""

        assert cam.received_framerate == 0.0

    def test_settings_are_still_published(self) -> None:
        """Only the observations were skipped, not the requests."""
        paths = Camera.valid_sync_paths()

        assert {"max_width", "exif_enabled", "transport_jpeg/quality"} <= paths


class TestFrameTags:
    """EXIF baked into the frame."""

    def test_frames_carry_the_camera_identity(self, camera: CameraFactory) -> None:
        """The defaults describe what took the picture."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.read()

        assert cam.exif_tags["source"] == "testimage://"
        assert cam.exif_tags["make"] == "SpiriCamera"
        assert cam.exif_tags["software"].startswith("SpiriCamera ")

    def test_frames_name_the_camera_on_the_network(self, camera: CameraFactory) -> None:
        """The SpiriSynq path, so a stray frame can be traced back."""
        cam = camera("testimage://", synq_topic="probe")
        cam.start(background=False)
        cam.read()

        assert cam.exif_tags["topic"] == cam.synq_absolute_path
        assert "probe" in cam.exif_tags["topic"]

    def test_timestamp_is_read_back_off_the_frame(self, camera: CameraFactory) -> None:
        """The capture time is in the image, not beside it."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        before = time.time()
        cam.read()
        after = time.time()

        assert before <= cam.exif_timestamp <= after

    def test_each_frame_is_newly_stamped(self, camera: CameraFactory) -> None:
        """A static scene still yields a distinct frame every time.

        Which is the point: a tagged frame is a frame plus when it was
        taken, so two captures of the same picture are two frames.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        first = cam.read()
        first_stamp = cam.exif_timestamp
        second = cam.read()

        assert first != second
        assert cam.exif_timestamp > first_stamp

    def test_extra_tags_are_merged(self, camera: CameraFactory) -> None:
        """A caller's tags ride along with the camera's own."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_update(mission="probe-1")
        cam.start(background=False)
        cam.read()

        assert cam.exif_tags["mission"] == "probe-1"
        assert "timestamp" in cam.exif_tags

    def test_extra_tags_win_on_a_clash(self, camera: CameraFactory) -> None:
        """Merged over the defaults, so a caller can correct them."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_update(make="Somebody Else")
        cam.start(background=False)
        cam.read()

        assert cam.exif_tags["make"] == "Somebody Else"

    def test_update_drops_an_emptied_tag(self, camera: CameraFactory) -> None:
        """An empty value is how exif_update removes a tag it added."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_update(mission="probe-1", operator="alex")
        cam.start(background=False)

        cam.exif_update(mission="")
        cam.read()

        assert "mission" not in cam.exif_tags
        assert cam.exif_tags["operator"] == "alex"


class TestExifProviders:
    """Multiple pieces of software tagging the same camera's frames."""

    def test_set_tags_is_visible_on_the_next_frame(self, camera: CameraFactory) -> None:
        """A provider's tags reach the frame without exif_update."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_set_tags("logger", {"mission": "probe-1"})
        cam.start(background=False)

        cam.read()

        assert cam.exif_tags["mission"] == "probe-1"

    def test_set_tags_replaces_rather_than_merges(self, camera: CameraFactory) -> None:
        """Calling it again for the same provider drops what it dropped."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.exif_set_tags("logger", {"a": "1", "b": "2"})

        cam.exif_set_tags("logger", {"a": "1"})
        cam.read()

        assert "b" not in cam.exif_tags

    def test_two_providers_do_not_clobber_each_other(self, camera: CameraFactory) -> None:
        """Setting one provider's tags must not touch another's."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.exif_set_tags("logger", {"mission": "probe-1"})

        cam.exif_set_tags("telemetry", {"battery": "88"})
        cam.read()

        assert cam.exif_tags["mission"] == "probe-1"
        assert cam.exif_tags["battery"] == "88"

    def test_clearing_one_provider_leaves_the_other(self, camera: CameraFactory) -> None:
        """exif_clear_tags removes exactly one provider's bucket."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.exif_set_tags("logger", {"mission": "probe-1"})
        cam.exif_set_tags("telemetry", {"battery": "88"})

        cam.exif_clear_tags("logger")
        cam.read()

        assert "mission" not in cam.exif_tags
        assert cam.exif_tags["battery"] == "88"

    def test_clearing_an_unknown_provider_is_not_an_error(self, camera: CameraFactory) -> None:
        """Nothing to remove is not a failure."""
        camera("testimage://").exif_clear_tags("nobody-set-this")

    def test_an_empty_tag_set_clears_the_provider(self, camera: CameraFactory) -> None:
        """set_tags({}) reads the same as clear_tags."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_set_tags("logger", {"mission": "probe-1"})

        cam.exif_set_tags("logger", {})

        assert "logger" not in cam.exif_tag_providers()

    def test_a_provider_can_suppress_a_builtin_tag(self, camera: CameraFactory) -> None:
        """Unlike exif_update, an empty value here is kept, not dropped.

        exif_set_tags is how a provider blanks out something
        exif_tags_for_frame would otherwise add on its own -- omitting
        `source` from a frame headed somewhere public, say.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_set_tags("privacy", {"source": ""})
        cam.start(background=False)

        cam.read()

        assert "source" not in cam.exif_tags

    def test_providers_merge_in_sorted_order(self, camera: CameraFactory) -> None:
        """A clash resolves the same way regardless of call order."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.exif_set_tags("zulu", {"clash": "from zulu"})
        cam.exif_set_tags("alpha", {"clash": "from alpha"})

        cam.read()

        assert cam.exif_tags["clash"] == "from zulu"

    def test_exif_tag_providers_lists_active_providers(self, camera: CameraFactory) -> None:
        """Introspection for whoever is debugging a clash."""
        cam = camera("testimage://")
        cam.exif_set_tags("logger", {"mission": "probe-1"})

        assert cam.exif_tag_providers() == frozenset({"logger"})

    def test_exif_update_and_exif_set_tags_share_no_bucket(self, camera: CameraFactory) -> None:
        """exif_update's default bucket is its own provider, unnamed."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)
        cam.exif_update(mission="from update")

        cam.exif_set_tags("logger", {"mission": "from logger"})
        cam.read()

        # Sorted order: "" (exif_update's bucket) sorts before "logger".
        assert cam.exif_tags["mission"] == "from logger"

    def test_disabling_leaves_frames_untagged(self, camera: CameraFactory) -> None:
        """Off means byte-identical frames for an unchanging scene."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_enabled = False
        cam.start(background=False)

        assert cam.read() == cam.read()
        assert cam.exif_tags == {}
        assert cam.exif_timestamp == 0.0

    def test_a_mirror_reads_the_tags(self, camera: CameraFactory) -> None:
        """Tags reach a peer through the image, not as their own fields."""
        source = camera("testimage://", max_width=160, max_height=120)
        source.exif_update(mission="probe-1")
        source.start(background=False)
        frame = source.read()

        mirror = camera("", synq_authoritive=False)
        mirror.transport_jpeg.data = frame

        assert mirror.exif_tags == source.exif_tags
        assert mirror.exif_timestamp == source.exif_timestamp

    def test_an_override_supplies_its_own_tags(self, camera: CameraFactory) -> None:
        """exif_tags_for_frame is the extension point for a subclass."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_tags_for_frame = lambda frame: {"gps": "45.0,-63.0"}
        cam.start(background=False)
        cam.read()

        assert cam.exif_tags == {"gps": "45.0,-63.0"}

    def test_an_override_returning_nothing_disables_tagging(self, camera: CameraFactory) -> None:
        """No tags is a valid answer, and costs no EXIF segment."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.exif_tags_for_frame = lambda frame: {}
        cam.start(background=False)

        assert cam.read() == cam.read()

    def test_a_tagging_failure_does_not_drop_the_frame(
        self, camera: CameraFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A frame with no tags beats no frame at all."""

        def explode(data: bytes, tags: dict[str, str]) -> bytes:
            raise exif.ExifError("nope")

        monkeypatch.setattr(exif, "embed", explode)
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        frame = cam.read()

        assert frame.startswith(b"\xff\xd8")
        assert exif.extract(frame) == {}

    def test_an_unreadable_timestamp_is_not_fatal(self, camera: CameraFactory) -> None:
        """A peer can put anything in a tag; it must not break a mirror's frame."""
        source = camera("testimage://", max_width=160, max_height=120)
        source.start(background=False)
        cam = camera("", synq_authoritive=False)

        cam.transport_jpeg.data = exif.embed(source.read(), {"timestamp": "not a number"})

        assert cam.exif_timestamp == 0.0
        assert cam.exif_tags["timestamp"] == "not a number"


class TestRehydrate:
    """Reconstructing a camera from a full SpiriSynq rehydrate reply.

    Exercised as a pure local YAML round trip -- dump, then load back
    through the same __setstate__ -> __init__(**state) path a real
    ``sr_rehydrate`` reply goes through -- so it needs no live network,
    matching the rest of this suite.
    """

    def test_round_trips_without_crashing(
        self, camera: CameraFactory, synq_session: object
    ) -> None:
        """__init__ must accept every field a rehydrate reply carries.

        Regression test: Camera's custom __init__ only forwarded a fixed
        allowlist of kwargs, so SyncableObject.__setstate__ calling
        self.__init__(**state) with the rest of CameraBase's fields
        (vendor, running, status, image, exif_enabled, the resolved
        source, ...) raised TypeError for any of them.
        """
        cam = camera("testimage://", quality=55, max_width=160, max_height=120)
        cam.synq_authoritive = True
        cam.sync()
        cam.start(background=False)
        cam.exif_update(mission="probe-1")
        cam.read()

        restored = synq_session.type_registry.load(cam.sync_dumps())  # type: ignore[attr-defined]

        assert isinstance(restored, Camera)

    def test_preserves_status_and_running(
        self, camera: CameraFactory, synq_session: object
    ) -> None:
        """A field's value must survive the round trip, not just its name."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.synq_authoritive = True
        cam.sync()
        cam.start(background=False)
        cam.read()

        restored = synq_session.type_registry.load(cam.sync_dumps())  # type: ignore[attr-defined]

        assert restored.running is True
        assert restored.status == STATUS_RUNNING
        assert restored.transport_jpeg.quality == cam.transport_jpeg.quality
        assert restored.max_width == cam.max_width

    def test_does_not_open_a_source_locally(
        self, camera: CameraFactory, synq_session: object
    ) -> None:
        """A rehydrated object is a passive mirror, not a second capturer.

        Re-resolving source_str on this machine could disagree with the
        source the reply already carries -- a device path meaningful only
        on the authoritative machine, for one -- so it must not happen.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.synq_authoritive = True
        cam.sync()
        cam.start(background=False)
        cam.read()

        restored = synq_session.type_registry.load(cam.sync_dumps())  # type: ignore[attr-defined]

        assert restored.handler is None
        assert restored.source.scheme == "testimage"

    def test_brings_back_no_frame(self, camera: CameraFactory, synq_session: object) -> None:
        """Frames aren't fields, so a rehydrate carries none, nor what's measured of one.

        A mirror's frame and its tags come from subscribing to a transport.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.synq_authoritive = True
        cam.sync()
        cam.start(background=False)
        cam.exif_update(mission="probe-1")
        cam.read()

        restored = synq_session.type_registry.load(cam.sync_dumps())  # type: ignore[attr-defined]

        assert cam.exif_tags
        assert restored.transport_jpeg.data == b""
        assert restored.exif_tags == {}
        assert (restored.received_width, restored.received_height) == (0, 0)

    def test_a_normal_construction_is_unaffected(self, camera: CameraFactory) -> None:
        """The source=/quality=/etc convenience API still just works."""
        cam = camera("testimage://", quality=42, max_width=160, max_height=120)

        assert cam.transport_jpeg.quality == 42
        assert cam.handler is not None

    def test_a_mirror_defaults_to_non_authoritative(
        self, camera: CameraFactory, synq_session: object
    ) -> None:
        """A rehydrated mirror must not declare itself the device's owner.

        Doing so would set its own base topic from this machine's
        session, which for a mirror of a camera running somewhere else
        would not even match the real one's absolute path.
        """
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.synq_authoritive = True
        cam.sync()
        cam.start(background=False)
        cam.read()

        restored = synq_session.type_registry.load(cam.sync_dumps())  # type: ignore[attr-defined]

        assert restored.synq_authoritive is False


class TestOverlays:
    """Compositing live HudWidgets onto captured frames."""

    def test_widget_is_baked_into_the_frame(self, camera: CameraFactory) -> None:
        """A camera pointed at a live HudWidget's topic renders it."""
        from SpiriCamera.overlay import HudWidget

        widget = HudWidget(
            synq_topic="overlays/demo",
            synq_authoritive=True,
            svg_template=(
                '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
                '<rect width="20" height="20" fill="red"/></svg>'
            ),
            anchor="top_left",
        )
        try:
            cam = camera(
                "testimage://",
                max_width=160,
                max_height=120,
                overlay_widgets={widget.synq_absolute_path: {}},
                synq_auto_start=True,
            )
            cam.start(background=False)

            data = cam.read()
            decoded = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

            # JPEG is lossy, so allow slack rather than an exact match.
            blue, green, red = (int(c) for c in decoded[5, 5])
            assert red > 200 and blue < 60 and green < 60
        finally:
            widget.close()

    def test_client_render_toggle_skips_baking_in_the_widget(self, camera: CameraFactory) -> None:
        """`overlay_client_render` set means the browser is expected to
        render the widget itself -- the server-side frame stays plain."""
        from SpiriCamera.overlay import HudWidget

        widget = HudWidget(
            synq_topic="overlays/client_demo",
            synq_authoritive=True,
            svg_template=(
                '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
                '<rect width="20" height="20" fill="red"/></svg>'
            ),
            anchor="top_left",
        )
        try:
            cam = camera(
                "testimage://",
                max_width=160,
                max_height=120,
                overlay_widgets={widget.synq_absolute_path: {}},
                overlay_client_render=True,
                synq_auto_start=True,
            )
            cam.start(background=False)

            data = cam.read()
            decoded = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

            # No red square baked in -- testimage's own content, not the
            # overlay, is what a plain-decoded frame shows at (5, 5).
            blue, green, red = (int(c) for c in decoded[5, 5])
            assert not (red > 200 and blue < 60 and green < 60)

            markup = cam.render_overlays_for_client(cam.received_width, cam.received_height)
            assert 'transform="translate(0,0)"' in markup
            assert 'fill="red"' in markup
        finally:
            widget.close()

    def test_client_render_canvas_separates_layout_from_frame(self, camera: CameraFactory) -> None:
        """A canvas size moves anchoring into that coordinate space, while
        templates still see the real frame size."""
        from SpiriCamera.overlay import HudWidget

        widget = HudWidget(
            synq_topic="overlays/client_canvas_demo",
            synq_authoritive=True,
            svg_template=(
                '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
                "<text>{{ frame.width }}</text></svg>"
            ),
            anchor="bottom_right",
        )
        try:
            cam = camera(
                "testimage://",
                max_width=160,
                max_height=120,
                overlay_widgets={widget.synq_absolute_path: {}},
                overlay_client_render=True,
                synq_auto_start=True,
            )
            cam.start(background=False)
            cam.read()

            markup = cam.render_overlays_for_client(
                cam.received_width, cam.received_height, 400, 300
            )
            assert 'transform="translate(380,280)"' in markup
            assert f"<text>{cam.received_width}</text>" in markup
        finally:
            widget.close()

    def test_unresolvable_topic_does_not_stop_frames(self, camera: CameraFactory) -> None:
        """A typo'd or not-yet-published overlay topic is a per-frame
        annoyance, not a reason to stop the camera."""
        cam = camera(
            "testimage://",
            max_width=160,
            max_height=120,
            overlay_widgets={"overlays/does_not_exist": {}},
            synq_auto_start=True,
        )
        cam.start(background=False)

        data = cam.read()

        assert data.startswith(b"\xff\xd8")

    def test_unresolvable_topic_is_not_retried_every_frame(
        self, camera: CameraFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mirroring runs on the capture thread, and a failed attempt
        costs SpiriSynq's retries -- a fraction of a second each, which
        retried every frame dropped a real camera to a few fps."""
        from SpiriCamera.overlay import HudWidget

        attempts = []

        def unavailable(topic: str, session: object = None) -> HudWidget:
            attempts.append(topic)
            raise RuntimeError("channel is empty and closed")

        monkeypatch.setattr(HudWidget, "from_topic", unavailable)
        cam = camera(
            "testimage://",
            max_width=160,
            max_height=120,
            overlay_widgets={"overlays/does_not_exist": {}},
        )
        cam.start(background=False)
        attempts.clear()

        for _ in range(5):
            assert cam.read().startswith(b"\xff\xd8")

        assert attempts == []

        cam._overlay_retry_at["overlays/does_not_exist"] = 0.0
        cam.read()

        assert attempts == ["overlays/does_not_exist"]

    def test_half_typed_template_does_not_stop_frames(self, camera: CameraFactory) -> None:
        """A widget's template is edited live, so it is malformed part way
        through an edit -- that widget is skipped, the frame still goes out."""
        from SpiriCamera.overlay import HudWidget

        widget = HudWidget(
            synq_topic="overlays/half_typed",
            synq_authoritive=True,
            svg_template='<svg><text fill="{{">{{ frame.width }}</text></svg>',
        )
        try:
            cam = camera(
                "testimage://",
                max_width=160,
                max_height=120,
                overlay_widgets={widget.synq_absolute_path: {}},
                synq_auto_start=True,
            )
            cam.start(background=False)

            data = cam.read()

            assert data.startswith(b"\xff\xd8")
            assert "not rendered" in cam._overlay_complaints[widget.synq_absolute_path]
        finally:
            widget.close()

    def test_no_overlay_widgets_is_unaffected(self, camera: CameraFactory) -> None:
        """The common case -- no overlays configured -- costs nothing."""
        cam = camera("testimage://", max_width=160, max_height=120)
        cam.start(background=False)

        data = cam.read()

        assert data.startswith(b"\xff\xd8")

    def test_camera_can_render_its_own_metrics_widget(self, camera: CameraFactory) -> None:
        """A camera can mirror camera_metrics_widget(itself) -- a
        self-referential mirror, since the widget's declared ``cam``
        alias defaults to the same camera's own topic, read back over
        zenoh. Exercised end to end, background=True, so the widget's
        mirrored object has real frames to catch up to."""
        from SpiriCamera.overlay import camera_metrics_widget

        cam = camera(
            "testimage://",
            max_width=160,
            max_height=120,
            synq_authoritive=True,
            synq_auto_start=True,
        )
        widget = camera_metrics_widget(cam)
        try:
            cam.overlay_widgets[widget.synq_absolute_path] = {}
            cam.start(background=True)
            # On SpiriSynq, a camera only runs while something subscribes.
            cam.transport_jpeg_subscribe()

            # The widget needs at least one prior frame's received_width
            # etc. published before it has anything to render -- give it
            # a few frames to catch up rather than asserting on the first.
            # A cleared complaint is the signal a frame actually rendered
            # the widget successfully, not just that read() didn't raise.
            assert wait_for(lambda: bool(cam.transport_jpeg.data), timeout=3.0)
            assert wait_for(
                lambda: widget.synq_absolute_path not in cam._overlay_complaints,
                timeout=3.0,
            )
        finally:
            widget.close()

    def test_metrics_widget_tracks_live_changes_to_its_own_camera(
        self, camera: CameraFactory
    ) -> None:
        """A field changed after the widget started reading it shows up
        on the next frame, not just the value seen at the first render.

        This is the regression case for a same-process data source
        sharing its camera's own zenoh session: a mirror built on the
        same SpiriSynq session as its source needs SyncableObject's
        self-echo filter to key on publisher identity, not session zid
        -- otherwise a genuine update from a different object on the
        same session gets mistaken for hearing its own echo and
        silently dropped, leaving this stuck on ``max_framerate``'s first
        value forever. It's a top-level field because a generic mirror
        doesn't follow nested ones (see SpiriCamera.overlay). This relies
        entirely on that filter (a SpiriSynq concern) being correct;
        nothing in SpiriCamera works around it by re-fetching on a timer
        any more.
        """
        from SpiriCamera.overlay import camera_metrics_widget

        cam = camera(
            "testimage://",
            max_width=160,
            max_height=120,
            synq_authoritive=True,
            synq_auto_start=True,
        )
        widget = camera_metrics_widget(cam)
        try:
            cam.overlay_widgets[widget.synq_absolute_path] = {}
            cam.start(background=True)
            # On SpiriSynq, a camera only runs while something subscribes.
            cam.transport_jpeg_subscribe()

            # A frame has to actually be rendered first -- otherwise
            # "no complaint yet" is ambiguous between "resolved cleanly"
            # and "no frame has run yet to raise one".
            assert wait_for(lambda: bool(cam.transport_jpeg.data), timeout=3.0)
            assert wait_for(
                lambda: widget.synq_absolute_path not in cam._overlay_complaints,
                timeout=3.0,
            )

            cam.max_framerate = 7

            assert wait_for(
                lambda: (
                    cam._overlay_object_values_for(widget).get("cam", {}).get("max_framerate") == 7
                ),
                timeout=3.0,
            )
        finally:
            widget.close()

    def test_widget_cache_invalidated_on_template_change(self, camera: CameraFactory) -> None:
        """declared_objects()/resolve_objects() are cached per mirrored
        widget, keyed on that widget's own ``events.svg_template`` signal
        -- not recomputed from the raw template string on every frame.

        A stale cache would keep resolving `objects.a`/`objects.b` at
        whichever aliases the *first* template declared, silently
        ignoring a live template edit that changes them.
        """
        from SpiriCamera.overlay import HudWidget

        widget = HudWidget(
            synq_topic="overlays/cache_demo",
            synq_authoritive=True,
            svg_template=(
                "{# object: a = some/topic #}"
                '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1">'
                "<text>{{ objects.a.value }}</text></svg>"
            ),
        )
        try:
            cam = camera(
                "testimage://",
                max_width=160,
                max_height=120,
                overlay_widgets={widget.synq_absolute_path: {}},
                synq_auto_start=True,
            )
            cam.start(background=False)
            cam.read()  # populates the cache

            topic = widget.synq_absolute_path
            first = cam._overlay_resolved_cache[topic]
            assert first == {"a": "some/topic"}
            # Same object back, not a freshly re-parsed dict -- proves
            # this call actually hit the cache.
            mirror = cam._overlay_widgets[topic]
            assert cam._cached_resolve_objects(topic, mirror) is first

            widget.svg_template = (
                "{# object: b = other/topic #}"
                '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1">'
                "<text>{{ objects.b.value }}</text></svg>"
            )

            assert wait_for(lambda: topic not in cam._overlay_resolved_cache, timeout=3.0)

            cam.read()
            assert cam._overlay_resolved_cache[topic] == {"b": "other/topic"}
        finally:
            widget.close()


class TestMirroredVideo:
    """A mirror stands in for the camera for in-process readers, such as an RTSP server.

    Holding a mirror's video subscribes to it over SpiriSynq, and a reader's
    reports go to the camera, under the reader's own name.
    """

    @pytest.fixture
    def mirror(self, camera: CameraFactory, monkeypatch: pytest.MonkeyPatch) -> Camera:
        cam = camera("", synq_authoritive=False)
        cam.calls = []  # type: ignore[attr-defined]
        monkeypatch.setattr(cam, "transport_video_subscribe", lambda: cam.calls.append("sub"))
        monkeypatch.setattr(cam, "transport_video_unsubscribe", lambda: cam.calls.append("unsub"))
        monkeypatch.setattr(
            cam,
            "_send_video_report",
            lambda report, subscriber=None: cam.calls.append((subscriber, report)),
        )
        return cam

    def test_the_first_hold_subscribes_and_the_last_release_unsubscribes(self, mirror) -> None:
        mirror.transport_video_hold()
        mirror.transport_video_hold()
        mirror.transport_video_release()
        assert mirror.calls == ["sub"]
        mirror.transport_video_release()
        assert mirror.calls == ["sub", "unsub"]

    def test_a_release_without_a_hold_does_nothing(self, mirror) -> None:
        mirror.transport_video_release()
        assert mirror.calls == []

    def test_a_readers_report_goes_to_the_camera_under_its_name(self, mirror) -> None:
        mirror.transport_video_report("rtsp-1", fraction_lost=0.25)
        assert mirror.calls == [("rtsp-1", {"fraction_lost": 0.25, "max_bitrate": None})]

    def test_a_reader_leaving_is_reported_to_the_camera(self, mirror) -> None:
        mirror.transport_video_forget("rtsp-1")
        assert mirror.calls == [("rtsp-1", {"left": True})]
        assert not mirror._video_encoder._rates

    def test_the_camera_itself_keeps_its_reports(self, camera: CameraFactory) -> None:
        cam = camera("testimage://")
        cam.transport_video_report("rtsp-1", fraction_lost=0.25)
        assert "rtsp-1" in cam._video_encoder._rates
