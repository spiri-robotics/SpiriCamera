"""The camera domain: capture lifecycle, encoding, and publication.

A :py:class:`Camera` owns *when* frames are taken, *how* they are
encoded, and *where* they are published.  It owns none of the protocol
detail of getting hold of a frame — that belongs to the handlers in
:py:mod:`SpiriCamera.sources`, which hand back raw BGR arrays and never
reach back into the camera.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version

import cv2
import numpy as np
import zenoh
from loguru import logger
from SpiriSynq.example_types.position import Pose, Position, RootFrame
from SpiriSynq.link import Link
from SpiriSynq.remote_callables import remote_method
from SpiriSynq.syncable_objects import WeakMethodProxy

from SpiriCamera import exif, overlay
from SpiriCamera.overlay import OverlayMixin
from SpiriCamera.sources import (
    CaptureSettings,
    Intrinsics,
    SourceBase,
    SourceCapabilities,
    SourceError,
    SourceInfo,
    resolve_source,
)
from SpiriCamera.sources.base import fit_within, shrink
from SpiriCamera.transports import (
    TRANSPORT_JPEG_DATA,
    TRANSPORT_RAW_DATA,
    TRANSPORT_VIDEO_INTERFRAME,
    TRANSPORT_VIDEO_KEYFRAME,
    TRANSPORT_VIDEO_REPORT,
    DataChannel,
    RawFrame,
    TransportJpeg,
    TransportRaw,
    TransportVideo,
    VideoPacket,
    VideoSync,
)
from SpiriCamera.video import VideoEncoder

#: Mimetypes the camera can encode to, mapped to an OpenCV extension.
#:
#: JPEG only.  It is the format every consumer of this package already
#: decodes, it is the only one the frame tags in :py:mod:`SpiriCamera.exif`
#: are written for, and offering a second one bought nothing but a second
#: path to test.
ENCODINGS: dict[str, str] = {"image/jpeg": ".jpg"}

#: :py:attr:`CameraBase.status` while frames are being captured.
STATUS_RUNNING = "running"

#: :py:attr:`CameraBase.status` once stopped, with nothing wrong.
STATUS_STOPPED = "stopped"

#: :py:attr:`CameraBase.status` while started, with nothing wanting frames.
STATUS_IDLE = "idle: no subscribers"

#: Prefix of :py:attr:`CameraBase.status` while running but waiting for a
#: source that will not open yet; the reason follows after a colon.
STATUS_WAITING = "waiting for source"

#: Where :py:attr:`CameraBase.intrinsics` can come from, most trusted
#: first: what someone configured beats what the source reports, which
#: beats what a MAVLink camera or autopilot says (someone typed those
#: numbers in somewhere too, just further from the camera).
INTRINSICS_ORIGINS = ("manual", "source", "mavlink")

#: Seconds between attempts to open a source that is not there yet.
_SOURCE_RETRY_INTERVAL = 1.0

#: Seconds between checks for a subscriber, while nothing wants frames.
_IDLE_POLL_INTERVAL = 0.1

#: How long :py:meth:`Camera.stop` waits for the capture thread to exit.
_STOP_TIMEOUT = 5.0

#: Log every Nth consecutive capture failure, so a dead source does not
#: fill the log at the full framerate.
_ERROR_LOG_INTERVAL = 60

#: Package version, stamped into every frame's EXIF ``Software`` tag.
#:
#: Read from the installed distribution rather than from
#: ``SpiriCamera.__version__``, which is not bound yet while this module
#: is being imported.
try:
    _VERSION = version("SpiriCamera")
except PackageNotFoundError:  # pragma: no cover - only when run from a tree
    _VERSION = "unknown"


class CameraError(RuntimeError):
    """Base class for camera-level failures."""


class CameraNotStartedError(CameraError):
    """Raised when frames are requested from a camera that is not running."""


class FrameUnavailableError(CameraError):
    """Raised when no frame could be produced and none was captured earlier."""


def topic_for_source(source_str: str) -> str:
    """Derive a stable SpiriSynq topic from a source string.

    Parameters
    ----------
    source_str : str
        The camera's initial source string.

    Returns
    -------
    str
        A topic-safe name such as ``spiricamera_dev_video0``.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "_", source_str).strip("_").lower()
    return f"spiricamera_{slug or 'camera'}"


# ---------------------------------------------------------------------------
# Synced state
# ---------------------------------------------------------------------------


@dataclass
class CameraBase(OverlayMixin, Position):
    """The network-transparent half of a camera.

    Every field here is published over SpiriSynq and can be set by a
    remote peer.  :py:class:`Camera` adds the behaviour that reacts to
    those fields; this class is what a mirror on another node sees.

    A camera is a :py:class:`~SpiriSynq.example_types.position.Position`
    too: ``relative_to`` is what it is mounted on (a gimbal, an airframe)
    and ``mount`` how, so its ``pose`` is where it is and which way it
    looks, in ECEF.  Its own frame is FRD: ``x`` out of the lens, ``y``
    to the picture's right, ``z`` down it (see
    :py:mod:`SpiriCamera.projection`).  A camera that relays another's
    frames (``spirisynq://``) follows that camera's pose unless it is
    given its own; one nobody has placed has no pose, and an overlay
    can't put anything on its picture by where it is in the world.

    The other fields fall into five groups:

    ``source_str`` / ``source``
        What the camera is pointed at.  ``source_str`` is the request;
        ``source`` is the resolved description, including any error.
    ``vendor`` / ``model`` / ``serial_number``
        Device identity, filled in by the source when it can.
    ``max_supported_*``
        What the source reported when it last opened.  Writable like
        everything else here — nothing in SpiriSynq is truly read-only —
        though a value set by hand does not reconfigure the device and
        is overwritten the next time the source opens.
    ``max_width`` / ``max_height`` / ``max_framerate`` / ``exif_enabled``
        The requested capture settings.  These are live: changing them
        takes effect on the next frame.
    ``transport_raw`` / ``transport_jpeg`` / ``transport_video``
        The transports: their settings, and the frames themselves, which
        only reach a node that subscribes to them.  See
        :py:mod:`SpiriCamera.transports`.
    ``received_*`` / ``_exif_tags`` / ``_exif_timestamp``
        What the current frame turned out to be.  See
        :py:data:`synq_skip_sync` and the note below — none of this
        group goes over the wire as a field of its own.

    Tags themselves are not a synced field at all.  A caller adds them
    through :py:meth:`Camera.exif_set_tags` / :py:meth:`Camera.exif_update`
    and reads them back from :py:attr:`Camera.exif_tags`, which is
    computed per frame rather than stored and sent.

    .. note::

       ``received_*`` and the two ``_exif_*`` fields describe one
       specific frame, so they must never be published as fields of
       their own.  SpiriSynq syncs each field independently and promises
       nothing about two of them arriving together or in order, so a
       width published beside an image is a width a peer can read
       against the wrong image.  They are instead written *into* the
       encoded frame by :py:mod:`SpiriCamera.exif` and read back out of
       it by :py:meth:`Camera._on_image_changed`.  A mirror therefore
       fills these in for itself and stays exact by construction, and
       has none of them until it subscribes to a transport.  The camera
       itself takes them from the frame it captured.

       The two ``_exif_*`` fields carry a leading underscore *and* sit in
       ``synq_skip_sync``: the underscore is what actually keeps them off
       the wire and out of a full rehydrate (SpiriSynq excludes any field
       named that way unconditionally), and the explicit skip-set entry
       is only for ``received_*``, which stays public because nothing
       else needs a leading underscore to keep it from being a field a
       remote peer could set out from under the image it describes.
       Read :py:attr:`Camera.exif_tags` instead of touching ``_exif_tags``
       directly; the underscore says "computed for you", not "hidden".

    .. note::

       No field here is read-only, and none should be made read-only.
       Every one of them is reachable over SpiriSynq, so a remote peer
       can already write any of them; a property setter or a one-way UI
       binding would only hide that, not prevent it.  Some fields are
       *reported* rather than *requested* — the ``max_supported_*``
       group especially — but "the source overwrites this on open" is a
       description of behaviour, not a contract that it cannot be
       written.  Being able to set a field to a deliberately wrong
       value and watch what downstream does with it is a debugging
       feature worth keeping.

    Attributes
    ----------
    source_str : str
        Requested source URL.  Assigning to it retargets the camera.
    source : SourceInfo
        Resolved description of :py:attr:`source_str`.
    running : bool
        Whether the camera is capturing, or waiting for a source that will
        not open yet, because something wants its frames.  Set by the
        camera, from whether its transports have subscribers: a value
        written by anything else is overwritten almost at once.
    status : str
        What the camera is doing, in words: :py:data:`STATUS_RUNNING`,
        :py:data:`STATUS_IDLE`, :py:data:`STATUS_STOPPED`,
        ``"<STATUS_WAITING>: <reason>"`` for
        a started camera whose device or upstream topic is not there
        (yet, or any more), or the reason it is not running — a source
        string that would not resolve, or a capture that keeps failing.
        ``running`` says whether the camera is trying; ``status`` says
        whether frames are actually flowing, and why not when they are
        not.
    transport_raw : TransportRaw
        The raw transport; see :py:mod:`SpiriCamera.transports`.
    transport_jpeg : TransportJpeg
        The JPEG transport; see :py:mod:`SpiriCamera.transports`.
    transport_video : TransportVideo
        The video transport, the camera's one encode; see
        :py:mod:`SpiriCamera.transports`.
    exif_enabled : bool
        Whether to tag encoded frames at all.  Turning it off gives byte
        identical frames for an unchanging scene, which psygnal then
        suppresses instead of republishing.
    intrinsics : Intrinsics | None
        The lens, from the most trusted of :py:data:`INTRINSICS_ORIGINS`
        that has reported one, or ``None`` when nothing has.  Its size is
        the source's native one where known; scale it to
        ``received_width`` x ``received_height`` to use it on a frame.
    """  # noqa: E501 - an RST definition term must stay on one line

    #: Fields excluded from SpiriSynq, on top of the base class's own.
    #:
    #: Every one of these describes the current frame -- either derived
    #: from it directly, or (``received_framerate``) from the local
    #: wall-clock gap since the previous one -- and is computed
    #: fresh wherever it is needed.  Publishing it separately would let a
    #: peer pair an observation with the wrong frame, or with a framerate
    #: measured against a different network path than its own; see the
    #: class docstring.  ``_exif_tags`` and ``_exif_timestamp`` do not need
    #: an entry here — their leading underscore already excludes them.
    synq_skip_sync = {
        "received_width",
        "received_height",
        "received_ratio",
        "received_framerate",
    }

    source_str: str = ""
    source: SourceInfo = field(default_factory=SourceInfo)

    vendor: str = ""
    model: str = ""
    serial_number: str = ""

    max_supported_width: int | None = None
    max_supported_height: int | None = None
    max_supported_framerate: int | None = None

    intrinsics: Intrinsics | None = None

    received_width: int = 0
    received_height: int = 0
    received_ratio: float = 0.0
    received_framerate: float = 0.0

    max_width: int = 1920
    max_height: int = 1080
    max_framerate: int = 30

    transport_raw: TransportRaw = field(default_factory=TransportRaw)
    transport_jpeg: TransportJpeg = field(default_factory=TransportJpeg)
    transport_video: TransportVideo = field(default_factory=TransportVideo)

    exif_enabled: bool = True
    _exif_tags: dict[str, str] = field(default_factory=dict)
    _exif_timestamp: float = 0.0
    _received_frame_at: float = 0.0

    running: bool = False
    status: str = STATUS_STOPPED


# ---------------------------------------------------------------------------
# Behaviour
# ---------------------------------------------------------------------------


class Camera(CameraBase):
    """A live camera: resolves a source, captures frames, publishes them.

    Usage::

        cam = Camera("/dev/video0", quality=85)
        cam.start()                 # describes itself, then waits for demand
        cam.transport_jpeg_subscribe()   # opens the source and starts capturing
        frame_bytes = cam.transport_jpeg.data
        cam.stop()

    or as a context manager, which starts on entry and stops on exit::

        with Camera("testimage://", max_width=1280, max_height=720) as cam:
            cam.transport_jpeg_subscribe()
            frame_bytes = cam.transport_jpeg.data

    Treat a running ``Camera`` like a small daemon, not a handle to poll
    by calling :py:meth:`read` yourself: leave ``start()`` on its default
    ``background=True`` and let the capture thread run its own loop,
    paced to :py:attr:`~CameraBase.max_framerate`. To change the rate,
    set ``max_framerate`` — it is live and takes effect on the next
    frame — rather than calling :py:meth:`read` less often.
    ``start(background=False)`` exists for scripted, frame-at-a-time use
    (tests, one-off captures); it is not the pattern for anything
    long-running.

    This is the *authoritative* role: actually owning and driving a
    device. Code that merely wants another process's frames should not
    construct a second ``Camera`` this way — it should mirror the
    existing one with :py:meth:`from_topic`, call
    :py:meth:`transport_jpeg_subscribe`, and either poll
    ``transport_jpeg.data`` or connect to its psygnal event
    (``cam.transport_jpeg.data_changed.connect(...)``); see the "Consuming
    an existing camera" section of the getting-started guide.

    A started camera isn't necessarily running.  It opens its source once
    to publish what it is (capabilities, identity, lens), then closes it
    until something subscribes to one of its transports.  While something
    does, a background thread captures at
    :py:attr:`~CameraBase.max_framerate`, resizes each frame, draws
    widgets on it, assigns it to ``transport_raw.data``, and encodes it
    to ``transport_jpeg.data`` if anything wants that.  When the last
    subscriber leaves, the source closes again.  :py:meth:`stop` is the
    local way to switch it off whatever anyone wants, and nothing remote
    can do that.  Settings are live: changing ``max_width``,
    ``transport_jpeg.quality``, or ``max_framerate`` — locally or from a
    remote peer — takes effect on the next frame without a restart.

    An unusable source is not fatal.  Construction never raises for a
    bad source string; the reason lands in ``camera.source.error`` and
    :py:meth:`start` is what refuses.  This keeps the camera bindable to
    a live-edited input field.
    """

    def __init__(
        self,
        source: str = "",
        *,
        quality: int = 80,
        max_width: int = 1920,
        max_height: int = 1080,
        max_framerate: int = 30,
        mimetype: str = "image/jpeg",
        synq_topic: str = "",
        synq_auto_start: bool = True,
        synq_authoritive: bool | None = None,
        **rehydrated: object,
    ) -> None:
        """Create a camera.

        Parameters
        ----------
        source : str
            Source URL or device path.  May be empty or invalid; see the
            class docstring.
        quality : int
            Initial ``transport_jpeg.quality``, 1-100.
        max_width : int
            The most pixels wide a published frame is.  The source is
            asked for no more; whatever it delivers, a bigger frame is
            shrunk to fit, keeping its aspect ratio, never enlarged.
        max_height : int
            The most pixels high a published frame is, likewise.
        max_framerate : int
            Requested capture framerate, and the rate of the capture
            thread.
        mimetype : str
            Initial ``transport_jpeg.mimetype``; see :py:data:`ENCODINGS`.
        synq_topic : str
            SpiriSynq topic.  Defaults to one derived from ``source``,
            and is fixed for the lifetime of the object even if the
            source later changes.
        synq_auto_start : bool
            Whether to join the SpiriSynq session immediately.
        synq_authoritive : bool | None
            Whether this object owns the device it publishes, as opposed
            to mirroring one that runs elsewhere.  ``None`` (the default)
            picks the right answer for the two ways a ``Camera`` actually
            gets built: ``True`` for an ordinary construction, since
            every one of those in this codebase is something actually
            running a device and is what makes SpiriSynq prefix its
            topic with this machine's name and expose its
            ``@remote_method`` RPCs; ``False`` when rebuilding from a
            full rehydrate reply (see ``**rehydrated`` below), since a
            mirror publishing under its *own* base topic would talk past
            the real one.  Pass ``True``/``False`` explicitly only to
            override that for an unusual case.
        **rehydrated : object
            Every other synced field (``vendor``, ``running``, ``status``,
            ``transport_jpeg``, ``exif_enabled``, the resolved ``source``, ...).
            Not meant to be passed by hand: SpiriSynq's full-object
            rehydrate hands back *every* synced field as a keyword
            argument, by its real name (``source_str``, not ``source``),
            and this is what keeps that from raising ``TypeError`` for
            whichever of them this signature does not already name.

            .. warning::
               A camera rebuilt this way (:py:meth:`Camera.from_topic`)
               does not call :py:meth:`_resolve` against the received
               ``source_str`` — doing so would try to open a device path
               that may only mean something on the *authoritative*
               machine, discarding the correctly-resolved ``source`` the
               rehydrate reply just supplied.  Such a camera therefore
               starts with no local handler and cannot :py:meth:`start`;
               it exists to read the mirrored fields, not to capture.
        """
        # Rehydrate hands every synced field back by its real name --
        # including `source`, the resolved SourceInfo, which collides
        # with this constructor's own `source` parameter (the convenience
        # URL string). Both funnel into the same argument slot, so tell
        # them apart by type: a caller only ever passes a str, so a
        # SourceInfo here can only mean SpiriSynq reconstructing a mirror.
        is_rehydrate = isinstance(source, SourceInfo)
        resolved_source = source if is_rehydrate else None
        source_str = str(rehydrated.pop("source_str", "" if is_rehydrate else source))
        max_width = rehydrated.pop("max_width", max_width)  # type: ignore[assignment]
        max_height = rehydrated.pop("max_height", max_height)  # type: ignore[assignment]
        max_framerate = rehydrated.pop("max_framerate", max_framerate)  # type: ignore[assignment]
        transport_jpeg = rehydrated.pop("transport_jpeg", None) or TransportJpeg(
            quality=quality, mimetype=mimetype
        )
        if not is_rehydrate and "transport_video" not in rehydrated:
            from SpiriCamera.main import get_settings  # local: main imports this module

            settings = get_settings()
            rehydrated["transport_video"] = TransportVideo(
                preset=settings.h264_preset,
                slice_max_size=settings.h264_slice_max_size,
                intra_refresh=settings.h264_intra_refresh,
            )
        synq_topic = str(rehydrated.pop("synq_topic", synq_topic))

        if synq_authoritive is None:
            synq_authoritive = not is_rehydrate

        CameraBase.__init__(
            self,
            synq_topic=synq_topic or topic_for_source(source_str),
            source_str=source_str,
            source=resolved_source if resolved_source is not None else SourceInfo(),
            transport_jpeg=transport_jpeg,
            max_width=max_width,
            max_height=max_height,
            max_framerate=max_framerate,
            synq_authoritive=synq_authoritive,
            # Deferred: the object is not wired up enough to sync yet.
            synq_auto_start=False,
            **rehydrated,
        )

        self._lock = threading.RLock()
        # Started, whether or not anything wants frames right now.
        self._active = False
        # Whether the source has been opened since starting, so a camera
        # nothing wants has still described itself.
        self._probed = False
        # Intent, as opposed to _active's fact. A camera retargeted from a
        # half-typed source string stops running but still wants to, so it
        # can resume by itself once the string resolves and opens.
        self._wants_running = False
        self._background = True
        self._handler: SourceBase | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._cached_frame: np.ndarray | None = None
        self._cached_encoding: tuple[str, int] | None = None
        self._cached_image: bytes = b""
        # The zenoh side of each transport's @data; see sync().
        self._raw = DataChannel(TRANSPORT_RAW_DATA, self._receive_raw)
        self._jpeg = DataChannel(TRANSPORT_JPEG_DATA, self._receive_jpeg)
        self._video_keyframe = DataChannel(TRANSPORT_VIDEO_KEYFRAME, self._receive_video_keyframe)
        self._video_interframe = DataChannel(
            TRANSPORT_VIDEO_INTERFRAME,
            self._receive_video_interframe,
            answers_keyframe_requests=False,
        )
        self._video_encoder = VideoEncoder(self)
        self._video_thread: threading.Thread | None = None
        self._video_report_queryable: zenoh.Queryable | None = None
        # What a mirror knows of the video it's receiving, and who it is to
        # the camera's rate control.
        self._video_sync = VideoSync()
        self._video_sync_lock = threading.Lock()
        self._video_subscriber_id = uuid.uuid4().hex
        # A mirror's holds: while it has any, it subscribes to the video.
        self._video_holds = 0
        self._video_holds_lock = threading.Lock()
        # Set while applying a frame from the network, so it isn't sent back.
        self._receiving_frame = threading.local()
        # The last frame _fit shrank, its size, and the result.
        self._shrunk: tuple[np.ndarray, tuple[int, int], np.ndarray] | None = None
        # Last EXIF failure reported, so a source that cannot be tagged
        # says so once rather than at the full framerate.
        self._exif_complaint: str = ""
        # Why the source last refused to open, so a retry that keeps
        # failing the same way says so once rather than every second.
        self._waiting_for: str = ""
        # Tags by provider name, so one provider's exif_set_tags/
        # exif_clear_tags can never touch another's. Not a CameraBase
        # field: it describes how *this* node builds a frame, which a
        # mirror never does, so it has no business being synced.
        self._exif_providers: dict[str, dict[str, str]] = {}
        # What each of INTRINSICS_ORIGINS last reported: a model, or a field
        # of view (hfov, vfov) waiting on a frame size to become one.
        # Per-node like the providers: only the authoritative camera picks.
        self._intrinsics_reports: dict[str, Intrinsics | tuple[float, float]] = {}
        self._intrinsics_lock = threading.Lock()
        # The frame size the field-of-view reports were last resolved at.
        self._intrinsics_size: tuple[int, int] | None = None
        # The upstream this camera was placed on because its source said
        # the frames are that object's view, so a camera placed by hand is
        # never moved, and one whose source changes is moved off again.
        self._placed_by_source: str = ""

        # OverlayMixin's per-node state -- see its docstring for why
        # this lives here rather than as dataclass fields.
        self._overlay_widgets: dict[str, overlay.HudWidget] = {}
        self._overlay_objects: dict[str, object] = {}
        self._overlay_complaints: dict[str, str] = {}
        # Topics that failed to mirror, and when to next try -- see
        # OverlayMixin._overlay_fetch.
        self._overlay_retry_at: dict[str, float] = {}
        # Per-widget declared_objects()/resolve_objects() results, cached
        # until that widget's own svg_template signal says it changed --
        # see OverlayMixin._overlay_invalidate_widget_cache.
        self._overlay_declared_cache: dict[str, dict[str, str]] = {}
        self._overlay_resolved_cache: dict[str, dict[str, str]] = {}
        self._overlay_placement_cache: dict[str, overlay.WorldPlacement] = {}

        if is_rehydrate:
            logger.debug(
                f"{self.synq_topic}: rebuilt from a rehydrate reply, not resolving source locally"
            )
        else:
            self._resolve(source_str)

        # React to our own state changing, whoever changed it — a local
        # caller, a UI binding, or a remote peer over SpiriSynq.
        self.events.source_str.connect(self._on_source_str_changed)
        self.transport_raw.data_changed.connect(self._on_raw_data_changed)
        self.transport_jpeg.data_changed.connect(self._on_jpeg_data_changed)
        # A peer can replace a whole transport, like any synced field.
        self.events.transport_raw.connect(self._on_transport_raw_replaced)
        self.events.transport_jpeg.connect(self._on_transport_jpeg_replaced)
        # overlay_widgets set through the constructor (a rehydrated mirror,
        # or a caller passing it directly) needs its widgets mirrored now,
        # not only on the next render pass.
        self._overlay_sync_widgets()

        self.synq_auto_start = synq_auto_start
        if synq_auto_start:
            self.sync()

    # ------------------------------------------------------------------
    # Transports
    # ------------------------------------------------------------------

    def sync(self) -> None:
        """Join SpiriSynq, plus the ``@data`` keys its wildcards don't reach."""
        super().sync()
        assert self.synq_session
        for channel in (self._raw, self._jpeg, self._video_keyframe, self._video_interframe):
            channel.declare(
                self.synq_session, self.synq_absolute_path, authoritive=self.synq_authoritive
            )
        if self.synq_authoritive:
            self._video_report_queryable = self.synq_session.zenoh_session.declare_queryable(
                f"{self.synq_absolute_path}/{TRANSPORT_VIDEO_REPORT}",
                WeakMethodProxy(self._on_video_report),
            )

    def transport_jpeg_subscribe(self) -> None:
        """Select the JPEG transport: receive its frames here.

        A mirror gets frames in ``transport_jpeg.data``, the first one at
        the camera's next tick.  A subscriber anywhere,
        including here on the camera itself, is what makes a started camera
        run; connecting to ``transport_jpeg.data_changed`` alone doesn't.

        Subscribing again is a no-op.
        """
        self._jpeg.subscribe()

    def transport_jpeg_unsubscribe(self) -> None:
        """Stop receiving JPEG frames here; a mirror forgets the last one.

        Unsubscribing when not subscribed is a no-op.
        """
        if self._jpeg.unsubscribe() and not self.synq_authoritive:
            self._apply_received(self.transport_jpeg, b"")

    def transport_raw_subscribe(self) -> None:
        """Select the raw transport: receive its frames here.

        As :py:meth:`transport_jpeg_subscribe`, with ``transport_raw.data``.
        Raw frames are large, about 186 MB/s at 1080p30, so a mirror on the
        far side of a slow link wants a different transport.
        """
        self._raw.subscribe()

    def transport_raw_unsubscribe(self) -> None:
        """Stop receiving raw frames here; a mirror forgets the last one.

        Unsubscribing when not subscribed is a no-op.
        """
        if self._raw.unsubscribe() and not self.synq_authoritive:
            self._apply_received(self.transport_raw, None)
            if not self._jpeg.subscribed:
                self._on_image_changed(b"")

    def transport_raw_hold(self) -> None:
        """Want raw frames for a consumer in this process, such as an encoder.

        Any number can hold at once, and each one keeps the camera running
        until it calls :py:meth:`transport_raw_release`.
        """
        self._raw.hold()

    def transport_raw_release(self) -> None:
        """Undo one :py:meth:`transport_raw_hold`."""
        self._raw.release()

    def transport_video_subscribe(self, *, keyframes_only: bool = False) -> None:
        """Select the video transport: receive it through ``packet_received``.

        Packets arrive in decodable order; see
        :py:class:`~SpiriCamera.transports.VideoSync`.  This node reports its
        loss to the camera, whose one encode suits the worst subscriber.

        Parameters
        ----------
        keyframes_only : bool
            Take only ``@data_keyframe``: one frame per
            ``keyframe_interval``, for very little bandwidth.

        Subscribing again is a no-op.
        """
        with self._video_sync_lock:
            self._video_sync = VideoSync(keyframes_only=keyframes_only)
        if not keyframes_only:
            self._video_interframe.subscribe()
        self._video_keyframe.subscribe()

    def transport_video_unsubscribe(self) -> None:
        """Stop receiving video here, and leave the camera's rate control.

        Unsubscribing when not subscribed is a no-op.
        """
        subscribed = self._video_keyframe.unsubscribe()
        self._video_interframe.unsubscribe()
        if subscribed and not self.synq_authoritive:
            self._send_video_report({"left": True})

    def transport_video_hold(self) -> None:
        """Want video for a consumer in this process, such as an RTSP session.

        Each hold keeps the camera running and encoding until it calls
        :py:meth:`transport_video_release`.  On a mirror, the first hold
        subscribes to the camera's video over SpiriSynq, so packets arrive
        through ``packet_received`` as they do on the camera itself, and
        the last release unsubscribes.
        """
        if not self.synq_authoritive:
            with self._video_holds_lock:
                self._video_holds += 1
                first = self._video_holds == 1
            if first:
                self.transport_video_subscribe()
            return
        self._video_keyframe.hold()
        self._video_interframe.hold()

    def transport_video_release(self) -> None:
        """Undo one :py:meth:`transport_video_hold`."""
        if not self.synq_authoritive:
            with self._video_holds_lock:
                last = self._video_holds == 1
                self._video_holds = max(0, self._video_holds - 1)
            if last:
                self.transport_video_unsubscribe()
            return
        self._video_keyframe.release()
        self._video_interframe.release()

    def transport_video_request_keyframe(self) -> None:
        """Make the camera's next frame a keyframe, from this process or a mirror."""
        if self.synq_authoritive:
            self._video_encoder.request_keyframe()
        else:
            self._video_keyframe.request_keyframe()

    def transport_video_report(
        self,
        subscriber: str,
        *,
        fraction_lost: float | None = None,
        max_bitrate: int | None = None,
    ) -> None:
        """Report one consumer's link to the camera's rate control, in this process.

        What a consumer that isn't subscribing over SpiriSynq calls instead:
        an endpoint with a link of its own to report on.  On a mirror, the
        report goes to the camera over SpiriSynq, so a reader served from
        a mirror, such as an RTSP viewer of a relay, still has its say.
        """
        if not self.synq_authoritive:
            self._send_video_report(
                {"fraction_lost": fraction_lost, "max_bitrate": max_bitrate},
                subscriber=subscriber,
            )
            return
        self._video_encoder.report(subscriber, fraction_lost, max_bitrate)

    def transport_video_forget(self, subscriber: str) -> None:
        """Take a consumer that has left out of the camera's rate control."""
        if not self.synq_authoritive:
            self._send_video_report({"left": True}, subscriber=subscriber)
            return
        self._video_encoder.forget(subscriber)

    def _raw_wanted(self) -> bool:
        """Whether anything wants frames: raw, or what's made from it."""
        return self._raw.wanted or self._jpeg.wanted or self._video_demanded()

    def _video_demanded(self) -> bool:
        """Whether anything wants video, on either key."""
        return self._video_keyframe.demanded or self._video_interframe.demanded

    def _video_interframes_demanded(self) -> bool:
        """Whether anything wants more than keyframes."""
        return self._video_interframe.demanded

    def _publish_video(self, packet: VideoPacket) -> None:
        """Send one packet to everyone reading it, here and on the network."""
        channel = self._video_keyframe if packet.keyframe else self._video_interframe
        transport = self.transport_video
        qos = transport.data_keyframe_qos if packet.keyframe else transport.data_interframe_qos
        if channel.remote_wanted:
            channel.put(
                packet.payload,
                attachment=packet.attachment(),
                encoding=zenoh.Encoding.VIDEO_H264,
                **qos.put_kwargs(),
            )
        transport.packet_received.emit(packet)

    def _on_video_report(self, query: zenoh.Query) -> None:
        """A subscriber's report: its loss, or that it has left."""
        try:
            report = json.loads(query.payload.to_string()) if query.payload else {}
            subscriber = str(report["subscriber"])
            if report.get("left"):
                self._video_encoder.forget(subscriber)
            else:
                self._video_encoder.report(
                    subscriber, report.get("fraction_lost"), report.get("max_bitrate")
                )
        except (ValueError, KeyError, TypeError) as exc:
            logger.debug(f"{self.synq_topic}: dropped a damaged video report: {exc}")
        query.reply(query.key_expr, b"")

    def _send_video_report(self, report: dict[str, object], subscriber: str | None = None) -> None:
        """Send the camera a report from this subscriber, or one of its own readers."""
        self._video_keyframe.query(
            TRANSPORT_VIDEO_REPORT.rsplit("/", 1)[1],
            json.dumps({"subscriber": subscriber or self._video_subscriber_id, **report}),
        )

    @logger.catch()
    def _receive_video_keyframe(self, sample: zenoh.Sample) -> None:
        self._receive_video(sample, keyframe=True)

    @logger.catch()
    def _receive_video_interframe(self, sample: zenoh.Sample) -> None:
        self._receive_video(sample, keyframe=False)

    def _receive_video(self, sample: zenoh.Sample, *, keyframe: bool) -> None:
        """Apply one packet from the network, if it can be decoded next."""
        if not self.synq_receive or sample.attachment is None:
            return
        try:
            packet = VideoPacket.from_wire(
                sample.payload.to_bytes(), sample.attachment.to_string(), keyframe=keyframe
            )
        except (ValueError, KeyError) as exc:
            logger.debug(f"{self.synq_topic}: dropped a damaged video packet: {exc}")
            return
        with self._video_sync_lock:
            accepted = self._video_sync.accept(packet)
            request = self._video_sync.keyframe_due()
            fraction_lost = self._video_sync.take_report()
        if request:
            self._video_keyframe.request_keyframe()
        if fraction_lost is not None:
            self._send_video_report({"fraction_lost": fraction_lost})
        if accepted:
            # Another transport here has already said what the frames are.
            if not self._raw.subscribed and not self._jpeg.subscribed:
                self._observe_frame(packet.width, packet.height, dict(packet.tags), arrived=True)
            self.transport_video.packet_received.emit(packet)

    @logger.catch()
    def _receive_raw(self, sample: zenoh.Sample) -> None:
        """Apply a raw frame from the network."""
        if not self.synq_receive or sample.attachment is None:
            return
        try:
            frame = RawFrame.from_wire(sample.payload.to_bytes(), sample.attachment.to_string())
        except (ValueError, KeyError) as exc:
            logger.debug(f"{self.synq_topic}: dropped a damaged raw frame: {exc}")
            return
        self._apply_received(self.transport_raw, frame)

    @logger.catch()
    def _receive_jpeg(self, sample: zenoh.Sample) -> None:
        """Apply a JPEG from the network."""
        if self.synq_receive:
            self._apply_received(self.transport_jpeg, sample.payload.to_bytes())

    def _apply_received(self, transport: TransportRaw | TransportJpeg, data: object) -> None:
        """Set a transport's ``data`` without publishing it back."""
        self._receiving_frame.active = True
        try:
            transport.data = data  # type: ignore[assignment]
        finally:
            self._receiving_frame.active = False

    def _is_publishing(self) -> bool:
        """Whether a frame just assigned here should go out on the network."""
        return self.synq_publish and not getattr(self._receiving_frame, "active", False)

    def _on_raw_data_changed(self, frame: RawFrame | None) -> None:
        """Read a mirror's observations off a raw frame, and publish one started here."""
        if frame is None:
            return
        if not self.synq_authoritive:
            height, width = frame.array.shape[:2]
            self._observe_frame(width, height, dict(frame.tags), arrived=True)
        if self._is_publishing():
            self._publish_raw(frame)

    def _on_jpeg_data_changed(self, data: bytes) -> None:
        """Read a mirror's observations off a JPEG, and publish one started here.

        A mirror also receiving raw has already learned them from that.
        """
        if not self.synq_authoritive and not self._raw.subscribed:
            self._on_image_changed(data)
        if data and self._is_publishing():
            self._publish_jpeg(data)

    def _publish_raw(self, frame: RawFrame) -> None:
        """Send a raw frame, if anyone on the network would receive it."""
        if self._raw.remote_wanted:
            payload, attachment = frame.to_wire()
            qos = self.transport_raw.data_qos
            self._raw.put(payload, attachment=attachment, **qos.put_kwargs())

    def _publish_jpeg(self, data: bytes) -> None:
        """Send a JPEG, if anyone on the network would receive it."""
        self._jpeg.put(
            data,
            encoding=zenoh.Encoding(self.transport_jpeg.mimetype),
            **self.transport_jpeg.data_qos.put_kwargs(),
        )

    def _on_transport_raw_replaced(self, transport: TransportRaw, previous: TransportRaw) -> None:
        """Follow a ``transport_raw`` assigned as a whole."""
        previous.data_changed.disconnect(self._on_raw_data_changed)
        transport.data_changed.connect(self._on_raw_data_changed)

    def _on_transport_jpeg_replaced(
        self, transport: TransportJpeg, previous: TransportJpeg
    ) -> None:
        """Follow a ``transport_jpeg`` assigned as a whole."""
        previous.data_changed.disconnect(self._on_jpeg_data_changed)
        transport.data_changed.connect(self._on_jpeg_data_changed)

    def _close_transports(self) -> None:
        """Undeclare what :py:meth:`sync` and subscribing declared."""
        report_queryable, self._video_report_queryable = self._video_report_queryable, None
        if report_queryable is not None:
            report_queryable.undeclare()
        for channel in (self._raw, self._jpeg, self._video_keyframe, self._video_interframe):
            try:
                channel.close()
            except Exception as exc:  # pragma: no cover - shutdown best effort
                logger.debug(f"{self.synq_topic}: error closing {channel.path}: {exc}")

    # ------------------------------------------------------------------
    # Source resolution
    # ------------------------------------------------------------------

    @property
    def handler(self) -> SourceBase | None:
        """The resolved source handler, or ``None`` if unresolvable."""
        return self._handler

    def _resolve(self, source_str: str) -> None:
        """Resolve a source string into a handler, recording any failure.

        Never raises: an unusable source leaves :py:attr:`handler` as
        ``None`` and puts the reason in ``self.source.error``.
        """
        if not source_str or not source_str.strip():
            self._handler = None
            self.source.update(SourceInfo.unresolved(source_str, "No source configured"))
            self.status = "no source configured"
            return

        try:
            handler = resolve_source(source_str)
        except SourceError as exc:
            self._handler = None
            self.source.update(SourceInfo.unresolved(source_str, str(exc)))
            self.status = str(exc)
            logger.warning(f"{self.synq_topic}: cannot resolve {source_str!r}: {exc}")
            return

        self._handler = handler
        self.source.update(handler.describe())
        self.status = STATUS_RUNNING if self._active else STATUS_STOPPED
        logger.debug(f"{self.synq_topic}: resolved {source_str!r} to {handler!r}")

    def _on_source_str_changed(self, source_str: str) -> None:
        """Retarget the camera when the source string changes.

        Resuming is driven by intent rather than by whether the camera
        happens to be running.  A source string typed a character at a
        time goes through states that neither resolve (``/dev/vi``
        resolves but will not open, ``testimag`` does not resolve at
        all) nor run, and the camera must pick itself back up when the
        string finally works instead of waiting to be started by hand.
        """
        wanted = self._wants_running
        self.stop()
        self._resolve(source_str)
        self._wants_running = wanted

        if not wanted or self._handler is None:
            return

        try:
            self.start(background=self._background)
        except CameraError as exc:
            # Still wanted, just not yet: the next edit gets another go.
            self._wants_running = True
            logger.info(f"{self.synq_topic}: not running yet, {exc}")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, *, background: bool = True) -> None:
        """Start the camera: it runs whenever something wants its frames.

        Opens the source once to publish what it is, and leaves the rest to
        the capture thread, which closes it again unless something is
        subscribed.  Starting an already-started camera is a no-op.

        Parameters
        ----------
        background : bool
            Whether to run a capture thread.  With ``False`` the camera
            opens, stays open, and captures nothing until the caller drives
            :py:meth:`read`, whoever is subscribed — useful for scripted,
            frame-at-a-time use.

        A source that resolves but will not open yet -- a device that is
        not plugged in, a ``spirisynq://`` topic nobody publishes yet --
        does not stop a background camera from starting.  It starts
        *waiting*: :py:attr:`~CameraBase.status` reads
        ``"waiting for source: <reason>"``, and the capture thread keeps
        trying to open the source until it works.  The same happens if the
        source is lost while running.

        Raises
        ------
        CameraError
            If the source string could not be resolved, or -- only with
            ``background=False``, where no thread is left to wait -- the
            source refused to open.
        """
        with self._lock:
            # Recorded before the attempt, so a camera that was asked to run
            # but could not open yet resumes on the next workable source.
            self._wants_running = True
            self._background = background

            if self._active:
                logger.debug(f"{self.synq_topic}: already started")
                return

            if self._handler is None:
                reason = self.source.error or "no source configured"
                self.status = reason
                raise CameraError(f"{self.synq_topic}: cannot start, {reason}")

            self._stop_event.clear()
            self._active = True
            self._probed = False
            try:
                self._open_source()
                self._probed = True
            except SourceError as exc:
                if not background:
                    self._active = False
                    self.status = str(exc)
                    raise CameraError(f"{self.synq_topic}: {exc}") from exc
                self._wait_for_source(exc)

            if not background:
                self.running = True
                self.status = STATUS_RUNNING
                return

            self._thread = threading.Thread(
                target=self._capture_loop,
                name=f"spiricamera-{self.synq_topic}",
                daemon=True,
            )
            self._thread.start()
            self._video_thread = threading.Thread(
                target=self._video_encoder.run,
                args=(self._stop_event,),
                name=f"spiricamera-video-{self.synq_topic}",
                daemon=True,
            )
            self._video_thread.start()

    def _open_source(self) -> None:
        """Open the handler and record what it reported.

        Raises
        ------
        SourceError
            If the source will not open; the handler is closed again.
        """
        handler = self._handler
        assert handler is not None
        # A source that reaches SpiriSynq itself (spirisynq://) must do so
        # on this camera's session, not whichever one happens to be the
        # default on the calling thread -- a remote `running = True` lands
        # here on a zenoh thread, and a retry on the capture thread.
        session = self.synq_session
        try:
            with session.as_default() if session else nullcontext():
                capabilities = handler.open(self.capture_settings())
        except SourceError:
            handler.close()
            raise

        self._apply(capabilities)
        self._waiting_for = ""
        logger.info(
            f"{self.synq_topic} opened | {self.source.url} | {self.describe_capabilities()}"
        )

    def _wait_for_source(self, error: Exception) -> None:
        """Report that the source is unavailable, logging each new reason once."""
        reason = str(error)
        self._set_status_if_active(f"{STATUS_WAITING}: {reason}")
        if reason != self._waiting_for:
            self._waiting_for = reason
            logger.warning(f"{self.synq_topic}: waiting for {self.source.url}, {reason}")

    def _set_status_if_active(self, status: str) -> None:
        """Set ``status`` unless a concurrent :py:meth:`stop` got there first.

        The capture thread reports on opening its source, which can race
        a stop; without this it could write ``running`` over ``stopped``.
        """
        with self._lock:
            if self._active:
                self.status = status

    def stop(self) -> None:
        """Stop capturing and release the source.

        Stopping an already-stopped camera is a no-op.  Safe to call
        from the capture thread itself, in which case the thread is not
        joined.
        """
        with self._lock:
            self._wants_running = False
            if not self._active and self._thread is None and not self._is_source_open():
                return
            self._stop_event.set()
            thread, self._thread = self._thread, None
            video_thread, self._video_thread = self._video_thread, None
            self._active = False
            self.running = False
            self.status = STATUS_STOPPED

        if video_thread is not None and video_thread is not threading.current_thread():
            video_thread.join(timeout=_STOP_TIMEOUT)

        # Joining outside the lock: the capture thread never takes it,
        # but the source must not be closed while a read is in flight.
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_STOP_TIMEOUT)
            if thread.is_alive():
                logger.warning(
                    f"{self.synq_topic}: capture thread did not exit within {_STOP_TIMEOUT}s"
                )

        with self._lock:
            if self._handler is not None:
                self._handler.close()
            self._cached_frame = None
            self._cached_encoding = None
            self._cached_image = b""
            self._shrunk = None
            self.transport_raw.forget()
            self.transport_jpeg.forget()

        logger.debug(f"{self.synq_topic} stopped")

    def _is_source_open(self) -> bool:
        """Whether the handler still holds an open device."""
        return self._handler is not None and self._handler.is_open

    def close(self) -> None:
        """Stop the camera and release its SpiriSynq resources."""
        try:
            self.stop()
        except Exception as exc:  # pragma: no cover - shutdown best effort
            logger.debug(f"{self.synq_topic}: error while stopping: {exc}")
        self._overlay_close()
        self._close_transports()
        super().close()

    def __enter__(self) -> Camera:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # ------------------------------------------------------------------
    # Intrinsics
    # ------------------------------------------------------------------

    @remote_method()
    def set_intrinsics(
        self,
        origin: str,
        width: int = 0,
        height: int = 0,
        fx: float = 0.0,
        fy: float = 0.0,
        cx: float = 0.0,
        cy: float = 0.0,
        hfov: float = 0.0,
        vfov: float = 0.0,
    ) -> None:
        """Report this camera's lens, as *origin* knows it.

        Either a full pinhole model -- ``width``, ``height``, ``fx`` and
        ``fy``, with ``cx``/``cy`` defaulting to the image centre -- or
        just a field of view in degrees, ``hfov`` and optionally ``vfov``,
        which becomes a centred model at the camera's own frame size once
        it knows one.  A later report from the same origin replaces this
        one; :py:attr:`~CameraBase.intrinsics` is whichever origin ranks
        highest in :py:data:`INTRINSICS_ORIGINS`.

        Plain numbers rather than an :py:class:`Intrinsics`, so a peer
        that doesn't have this package (SpiriMav) can call it.

        Raises
        ------
        ValueError
            For an unknown origin, or numbers that aren't a lens.
        """
        if origin not in INTRINSICS_ORIGINS:
            raise ValueError(f"origin {origin!r} is not one of {INTRINSICS_ORIGINS}")
        report: Intrinsics | tuple[float, float]
        if fx or fy:
            report = Intrinsics(
                int(width),
                int(height),
                float(fx),
                float(fy or fx),
                float(cx or width / 2),
                float(cy or height / 2),
                origin,
            )
        else:
            # Checked now, so a bad one is refused rather than dropped later.
            Intrinsics.from_fov(640, 480, float(hfov), float(vfov))
            report = (float(hfov), float(vfov))
        with self._intrinsics_lock:
            self._intrinsics_reports[origin] = report
        self._update_intrinsics()

    @remote_method()
    def clear_intrinsics(self, origin: str) -> None:
        """Forget what *origin* reported, falling back to the next one."""
        with self._intrinsics_lock:
            self._intrinsics_reports.pop(origin, None)
        self._update_intrinsics()

    def _update_intrinsics(self) -> None:
        """Pick :py:attr:`~CameraBase.intrinsics` from the reports."""
        size: tuple[int, int] | None = None
        if self.max_supported_width and self.max_supported_height:
            size = (self.max_supported_width, self.max_supported_height)
        elif self.received_width and self.received_height:
            size = (self.received_width, self.received_height)

        chosen = None
        with self._intrinsics_lock:
            if size is None:
                # Before any frame, a field of view can borrow the size
                # another origin's full model is in.
                size = next(
                    (
                        (report.width, report.height)
                        for report in self._intrinsics_reports.values()
                        if isinstance(report, Intrinsics)
                    ),
                    None,
                )
            for origin in INTRINSICS_ORIGINS:
                report = self._intrinsics_reports.get(origin)
                if isinstance(report, Intrinsics):
                    chosen = report
                elif report is not None and size is not None:
                    chosen = Intrinsics.from_fov(*size, *report, origin=origin)
                if chosen is not None:
                    break
            self._intrinsics_size = size
        if chosen != self.intrinsics:
            if chosen is not None:
                logger.info(f"{self.synq_topic}: lens {chosen} ({chosen.origin})")
            self.intrinsics = chosen

    # ------------------------------------------------------------------
    # Capture
    # ------------------------------------------------------------------

    def capture_settings(self) -> CaptureSettings:
        """Snapshot the currently requested capture settings.

        Values arriving from UI bindings or remote peers may be floats or
        ``None``; they are coerced to positive integers here so sources
        can trust what they are given.

        Returns
        -------
        CaptureSettings
            The settings to hand to the source.
        """
        return CaptureSettings(
            max_width=_positive(self.max_width),
            max_height=_positive(self.max_height),
            max_framerate=_positive(self.max_framerate),
        )

    def describe_capabilities(self) -> str:
        """Summarise what the source reported, for logs and the CLI.

        Returns
        -------
        str
            Something like ``1920x1080 @ 30fps``.  Sources that render
            at whatever size they are asked for report no fixed limits,
            and are described as ``any size`` / ``any rate``.
        """
        if self.max_supported_width and self.max_supported_height:
            size = f"{self.max_supported_width}x{self.max_supported_height}"
        else:
            size = "any size"
        rate = f"{self.max_supported_framerate}fps" if self.max_supported_framerate else "any rate"
        return f"{size} @ {rate}"

    def read_frame(self) -> np.ndarray | None:
        """Grab one raw frame from the source.

        Returns
        -------
        np.ndarray | None
            A BGR frame, or ``None`` if the source had nothing new.

        Raises
        ------
        CameraNotStartedError
            If the camera is not running.
        SourceError
            If the source failed unrecoverably.
        """
        handler = self._handler
        if not self._active or handler is None:
            raise CameraNotStartedError(f"{self.synq_topic}: not started, call start() first")
        frame = handler.read(self.capture_settings())
        if frame is not None:
            self._follow_source_lens(handler)
        return frame

    def read(self) -> bytes:
        """Capture, encode, and publish a single frame.

        Always encodes: the caller asked for the bytes.  The encoded frame
        is tagged, then assigned to ``transport_jpeg.data``, which is what
        publishes it.  Assigning is also what fills in
        :py:attr:`~CameraBase.received_width` and the rest, since those
        are read back out of the frame rather than measured here.

        Returns
        -------
        bytes
            The encoded frame, in ``transport_jpeg.mimetype`` format.  If
            the source had no new frame, the previous one is returned
            unchanged.

        Raises
        ------
        CameraNotStartedError
            If the camera is not running.
        FrameUnavailableError
            If the source produced nothing and no earlier frame exists.
        """
        return self._capture(encode=True)

    def _capture(self, *, encode: bool) -> bytes:
        """Take one frame through the pipeline, as far as ``encode`` says.

        Resized first, so widgets are drawn on the smaller image and every
        transport carries the same one.  A JPEG left over from when
        something wanted one is dropped: nobody needs telling, since it
        isn't news, but a late joiner must not be sent it.

        Returns
        -------
        bytes
            The encoded frame, or nothing if it wasn't encoded.

        Raises
        ------
        FrameUnavailableError
            If the source produced nothing and no earlier frame exists.
        """
        jpeg = self.transport_jpeg
        previous = self.transport_raw.data
        frame = self.read_frame()
        if frame is None:
            if previous is None:
                raise FrameUnavailableError(f"{self.synq_topic}: source produced no frame")
            if jpeg.data or not encode:
                return jpeg.data
            raw = previous
        else:
            # Asking the source for the size is only a request (FFmpeg ignores
            # it for a network stream); the published frame is held to it here.
            frame = self._fit(frame)
            tags = self.exif_tags_for_frame(frame) if self.exif_enabled else {}
            # Before widgets, so they see this frame's size, rate and tags.
            height, width = frame.shape[:2]
            self._observe_frame(width, height, tags, arrived=True)
            if not self.overlay_client_render:
                frame = self._render_overlays(frame)
            keyframe = self._raw.take_keyframe_request()
            if previous is not None and previous.array is frame and previous.tags == tags:
                # An unchanged frame is news only to whoever asked for it.
                raw = previous
                if keyframe:
                    self._publish_raw(raw)
            else:
                raw = RawFrame(frame, tags)
                self.transport_raw.data = raw

        if encode:
            encoded = self._tag(self._encode(raw.array), raw.tags)
            keyframe = self._jpeg.take_keyframe_request()
            if encoded == jpeg.data:
                # An unchanged frame is news only to whoever asked for it.
                if keyframe:
                    self._publish_jpeg(encoded)
            else:
                jpeg.data = encoded
            return encoded

        jpeg.forget()
        return b""

    def _fit(self, frame: np.ndarray) -> np.ndarray:
        """Shrink ``frame`` to fit ``max_width`` x ``max_height``, if it doesn't.

        The same array in gives the same array out, as long as the bounds
        hold, so a static source's frame is shrunk (and encoded) once.
        """
        settings = self.capture_settings()
        height, width = frame.shape[:2]
        size = fit_within(width, height, settings.max_width, settings.max_height)
        if size == (width, height):
            return frame
        cached = self._shrunk
        if cached is not None and cached[0] is frame and cached[1] == size:
            return cached[2]
        shrunk = shrink(frame, size)
        self._shrunk = (frame, size, shrunk)
        return shrunk

    def _capture_loop(self) -> None:
        """Run the source whenever something wants its frames, until stopped.

        Settings are re-read every iteration, so a live change to the
        framerate applies without restarting the camera.

        Reads are paced to ``max_framerate``, except a
        :py:attr:`~SpiriCamera.sources.base.SourceBase.live` source's: it
        sends at its own rate, and a loop paced as well falls behind it
        the moment one pass runs long, never to catch up.

        A source that is not open and is needed -- because something wants
        frames, or because this camera has yet to describe itself -- is
        opened here, every :py:data:`_SOURCE_RETRY_INTERVAL` until it works.
        """
        failures = 0
        while not self._stop_event.is_set():
            started = time.monotonic()
            wanted = self._raw_wanted()
            self._set_running(wanted)
            if not self._is_source_open() and (wanted or not self._probed):
                if wanted:
                    self._set_status_if_active(f"{STATUS_WAITING}: opening")
                try:
                    self._open_source()
                    self._probed = True
                    failures = 0
                except SourceError as exc:
                    self._wait_for_source(exc)
                    self._stop_event.wait(_SOURCE_RETRY_INTERVAL)
                    continue

            if not wanted:
                self._go_idle()
                self._stop_event.wait(_IDLE_POLL_INTERVAL)
                continue

            try:
                self._capture(encode=self._jpeg.wanted)
                self._set_status_if_active(STATUS_RUNNING)
                failures = 0
                handler = self._handler
                if handler is not None and handler.live:
                    # Its read waited for the frame, and holds to
                    # max_framerate. Pausing as well would read it slower
                    # than it sends; see SourceBase.live.
                    continue
            except FrameUnavailableError as exc:
                # Not a failure: a relay's upstream takes a moment to answer.
                self._set_status_if_active(f"{STATUS_WAITING}: {exc}")
            except Exception as exc:
                failures += 1
                self._set_status_if_active(f"capture failing: {exc}")
                if failures == 1 or failures % _ERROR_LOG_INTERVAL == 0:
                    logger.warning(
                        f"{self.synq_topic}: capture failed ({failures} in a row): {exc}"
                    )

            interval = 1.0 / _positive(self.max_framerate)
            self._stop_event.wait(max(0.0, interval - (time.monotonic() - started)))

        logger.debug(f"{self.synq_topic}: capture loop exited")

    def _set_running(self, running: bool) -> None:
        """Say whether this camera is running, unless a concurrent stop got there first.

        Every pass of the capture loop, so a value a peer wrote is put right.
        """
        with self._lock:
            if self._active:
                self.running = running

    def _go_idle(self) -> None:
        """Nothing wants frames: close the source and forget the last frame."""
        if self._is_source_open():
            assert self._handler is not None
            self._handler.close()
            logger.debug(f"{self.synq_topic}: closed the source, no subscribers")
        self._cached_frame = None
        self._cached_encoding = None
        self._cached_image = b""
        self._shrunk = None
        self.transport_raw.forget()
        self.transport_jpeg.forget()
        self.received_framerate = 0.0
        self._received_frame_at = 0.0
        self._set_status_if_active(STATUS_IDLE)

    # ------------------------------------------------------------------
    # Encoding
    # ------------------------------------------------------------------

    def _encode(self, frame: np.ndarray) -> bytes:
        """Encode a BGR frame to ``transport_jpeg.mimetype`` bytes.

        A source that keeps handing back the same array — a static test
        pattern, say — is encoded once and served from cache until the
        frame or the encoding settings change.
        """
        mimetype = self.transport_jpeg.mimetype
        quality = max(1, min(100, _positive(self.transport_jpeg.quality)))
        encoding = (mimetype, quality)

        if self._cached_frame is frame and self._cached_encoding == encoding:
            return self._cached_image

        extension = ENCODINGS.get(mimetype)
        if extension is None:
            raise CameraError(
                f"{self.synq_topic}: cannot encode {mimetype!r}, "
                f"supported: {', '.join(sorted(ENCODINGS))}"
            )

        params = [cv2.IMWRITE_JPEG_QUALITY, quality] if extension == ".jpg" else []
        ok, buffer = cv2.imencode(extension, frame, params)
        if not ok:
            raise CameraError(f"{self.synq_topic}: failed to encode frame")

        encoded = buffer.tobytes()
        self._cached_frame = frame
        self._cached_encoding = encoding
        self._cached_image = encoded
        return encoded

    # ------------------------------------------------------------------
    # Frame tagging
    # ------------------------------------------------------------------

    #: Provider name :py:meth:`exif_update` merges into, for callers with
    #: no reason to pick their own.  Not itself a valid provider name a
    #: caller would choose (empty), so it can never collide with one.
    _DEFAULT_EXIF_PROVIDER = ""

    @property
    def exif_tags(self) -> dict[str, str]:
        """The tags on the current frame.

        The camera has the tags it built.  A mirror reads them back out of
        each frame it receives, so they are never out of step with what is
        on screen, and has none until it subscribes to a transport.
        """
        return self._exif_tags

    @property
    def exif_timestamp(self) -> float:
        """Unix timestamp the current frame was captured at, or ``0.0``
        if it carried none.

        Set by whichever node took the frame, so comparing it against a
        local clock is only as good as the agreement between the two.
        """
        return self._exif_timestamp

    def exif_set_tags(self, provider: str, tags: Mapping[str, str]) -> None:
        """Replace one provider's tags, leaving every other provider's.

        This is the primitive for more than one piece of software tagging
        the same camera's frames without stepping on each other: each
        provider owns its own bucket, keyed by ``provider``, and setting
        one never touches another's.  Call it again with the same
        ``provider`` to replace what it set before.

        Parameters
        ----------
        provider : str
            A name identifying who is setting these tags — your module
            or component name is a reasonable choice.  Two providers
            using two different names can never clobber one another, no
            matter what tags they choose or when they call this.
        tags : Mapping[str, str]
            The complete set of tags this provider wants embedded in
            every frame from now on.  An empty mapping is the same as
            :py:meth:`exif_clear_tags`.  Unlike :py:meth:`exif_update`, a
            value of ``""`` is kept rather than dropped, which lets a
            provider that genuinely needs to blank out a built-in tag —
            omitting ``source`` from a frame headed somewhere public, say
            — do exactly that.
        """
        tags = {str(name): str(value) for name, value in tags.items()}
        if tags:
            self._exif_providers[provider] = tags
        else:
            self._exif_providers.pop(provider, None)

    def exif_clear_tags(self, provider: str) -> None:
        """Remove everything ``provider`` has set, and nothing else.

        Parameters
        ----------
        provider : str
            The same name passed to :py:meth:`exif_set_tags`.  Clearing a
            provider that never set anything is not an error.
        """
        self._exif_providers.pop(provider, None)

    def exif_tag_providers(self) -> frozenset[str]:
        """Names of the providers currently contributing custom tags.

        Returns
        -------
        frozenset[str]
            Provider names with at least one tag set right now.  Does
            not include the built-in tags :py:meth:`exif_tags_for_frame`
            adds on its own, which have no provider name.
        """
        return frozenset(self._exif_providers)

    def exif_update(self, **tags: str) -> None:
        r"""Merge tags into the default, unscoped tag bucket.

        A convenience for the common case of one caller adding a tag or
        two without needing a provider name of its own.  Two *different*
        callers doing this concurrently still share this one bucket by
        construction and can still overwrite each other; once that
        matters, give each caller its own name and use
        :py:meth:`exif_set_tags` instead.

        Parameters
        ----------
        \*\*tags : str
            Tags to add or replace in the default bucket.  A value of
            ``""`` drops that one tag from the default bucket, leaving
            the rest of it, and every other provider, untouched.
        """
        current = dict(self._exif_providers.get(self._DEFAULT_EXIF_PROVIDER, {}))
        current.update({name: str(value) for name, value in tags.items()})
        self.exif_set_tags(
            self._DEFAULT_EXIF_PROVIDER,
            {name: value for name, value in current.items() if value},
        )

    def exif_tags_for_frame(self, frame: np.ndarray) -> dict[str, str]:
        """Build the tags to write into the next encoded frame.

        The override point for tagging.  A subclass with a GPS fix or a
        gimbal angle to attach on every frame should extend what this
        returns; a caller or another piece of software adding metadata at
        runtime should use :py:meth:`exif_set_tags` /
        :py:meth:`exif_update` instead, which this merges in afterwards.

        Tags come in three layers, each overriding the one before: tags
        the source says arrived with the frame
        (:py:meth:`~SpiriCamera.sources.SourceBase.frame_tags`, e.g. an
        upstream camera's GPS tags through a ``spirisynq://`` source),
        then this camera's built-ins, then providers.  The built-ins
        describe the node that produced *these* bytes, so they replace an
        upstream's ``source`` and ``topic`` -- except the capture time,
        which is kept from the inherited tags when they carry one.

        Providers are merged in over the built-ins in sorted-name order,
        so the result does not depend on which provider happened to
        register first — but two providers naming the *same* tag will
        still resolve in that fixed order regardless, which is worth
        avoiding by prefixing tag names with something distinguishing
        rather than relying on.

        Dimensions are deliberately absent: the JPEG header already
        states them, and :py:meth:`_on_image_changed` reads them from
        there.  A tag saying something the container also says is a tag
        that can disagree with it.

        Parameters
        ----------
        frame : np.ndarray
            The raw BGR frame about to be encoded.

        Returns
        -------
        dict[str, str]
            Tags to embed.  Empty means embed nothing.
        """
        del frame  # The defaults describe the camera, not the pixels.
        handler = self._handler
        inherited = handler.frame_tags() if handler is not None else {}
        # A frame that arrived already tagged was captured when *it* says,
        # not when this node re-encoded it. One reading for both tags, so
        # the precise value and the human-readable one can never name
        # different instants.
        try:
            captured = float(inherited[exif.TIMESTAMP_TAG])
        except (KeyError, ValueError):
            captured = time.time()
        tags = dict(inherited)
        tags |= {
            exif.TIMESTAMP_TAG: f"{captured:.6f}",
            exif.DATETIME_TAG: time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(captured)),
            "software": f"SpiriCamera {_VERSION}",
            "source": self.source.url or self.source_str,
            # The full SpiriSynq path, which is what names this camera on
            # the network. Falls back to the bare topic until the object
            # syncs and learns its base topic.
            "topic": self.synq_absolute_path,
        }
        if self.vendor:
            tags["make"] = self.vendor
        if self.model:
            tags["model"] = self.model
        if self.serial_number:
            tags["serial_number"] = self.serial_number

        for provider in sorted(self._exif_providers):
            tags.update(self._exif_providers[provider])

        return {name: value for name, value in tags.items() if value}

    def _tag(self, encoded: bytes, tags: Mapping[str, str]) -> bytes:
        """Write this frame's tags into encoded image data.

        Kept apart from :py:meth:`_encode` so that the encode cache still
        earns its keep.  Tags carry a capture timestamp, so every frame's
        final bytes differ even when the pixels do not; splicing an EXIF
        segment onto a cached encode is cheap, re-encoding is not.

        A tagging failure is not worth dropping a frame over, so the
        untagged frame is returned and the reason logged once.
        """
        if not self.exif_enabled:
            return encoded

        try:
            tagged = exif.embed(encoded, tags)
        except exif.ExifError as error:
            complaint = str(error)
            if complaint != self._exif_complaint:
                self._exif_complaint = complaint
                logger.warning(f"{self.synq_topic}: frame not tagged, {complaint}")
            return encoded

        self._exif_complaint = ""
        return tagged

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _on_image_changed(self, image: bytes) -> None:
        """Read the observations back out of a newly assigned frame.

        Fires wherever the frame came from: this camera encoding one, or
        SpiriSynq delivering one to a mirror.  That is the whole point of
        keeping these out of the sync set — there is one way to learn
        what a frame is, and it works the same on both sides, including
        ``received_framerate``: a mirror measures the rate frames actually
        land at over the network, which is its own observation and not
        necessarily the same number the source side would report.
        """
        size = exif.image_size(image) if image else None
        width, height = size or (0, 0)
        tags = exif.extract(image) if image else {}
        self._observe_frame(width, height, tags, arrived=bool(image))

    def _observe_frame(
        self, width: int, height: int, tags: dict[str, str], *, arrived: bool
    ) -> None:
        """Record what the current frame is, however that was learned."""
        self.received_width = width
        self.received_height = height
        self.received_ratio = round(width / height, 4) if height else 0.0
        if (
            self.synq_authoritive
            and width
            and not (self.max_supported_width and self.max_supported_height)
            and (width, height) != self._intrinsics_size
        ):
            # A field of view becomes pixels at the size frames arrive at,
            # when the source doesn't say what its native one is.
            self._update_intrinsics()

        if arrived:
            now = time.monotonic()
            if self._received_frame_at:
                elapsed = now - self._received_frame_at
                instantaneous = 1.0 / elapsed if elapsed > 0 else 0.0
                # Exponential smoothing so one late or early frame does not
                # make the displayed rate jump around; 0.3 settles onto a
                # steady rate within a handful of frames without being too
                # jittery on individual ones.
                smoothing = 0.3
                self.received_framerate = round(
                    smoothing * instantaneous + (1 - smoothing) * self.received_framerate
                    if self.received_framerate
                    else instantaneous,
                    2,
                )
            self._received_frame_at = now
        else:
            self.received_framerate = 0.0
            self._received_frame_at = 0.0

        self._exif_tags = tags
        try:
            self._exif_timestamp = float(tags.get(exif.TIMESTAMP_TAG, 0.0))
        except ValueError:
            self._exif_timestamp = 0.0

    def _apply(self, capabilities: SourceCapabilities) -> None:
        """Copy what the source reported into the synced state.

        Identity fields are only overwritten when the source actually
        reported something, so a value set by hand survives a restart.
        """
        self.max_supported_width = capabilities.max_supported_width
        self.max_supported_height = capabilities.max_supported_height
        self.max_supported_framerate = capabilities.max_supported_framerate

        if capabilities.vendor:
            self.vendor = capabilities.vendor
        if capabilities.model:
            self.model = capabilities.model
        if capabilities.serial_number:
            self.serial_number = capabilities.serial_number

        with self._intrinsics_lock:
            if capabilities.intrinsics is None:
                self._intrinsics_reports.pop("source", None)
            else:
                self._intrinsics_reports["source"] = replace(
                    capabilities.intrinsics, origin="source"
                )
        self._update_intrinsics()
        self._place_from_source(capabilities.frame)

    def _follow_source_lens(self, handler: SourceBase) -> None:
        """Take the lens the source has now, when it says it has changed."""
        lens = handler.frame_intrinsics()
        if lens is None:
            return
        lens = replace(lens, origin="source")
        with self._intrinsics_lock:
            if self._intrinsics_reports.get("source") == lens:
                return
            self._intrinsics_reports["source"] = lens
        self._update_intrinsics()

    def _place_from_source(self, frame: str) -> None:
        """Follow the pose of *frame*, the object whose view the source's frames are.

        Only a camera nobody has placed (or that was placed this way) is
        moved: an identity mount on *frame*, so it is where that object is
        and looks the way it does.  With no *frame* any more, a camera
        placed this way is unplaced again.
        """
        placed = Link(self._placed_by_source) if self._placed_by_source else None
        unplaced = self.relative_to == RootFrame("unknown") and self.mount is None
        if not (unplaced or (placed is not None and self.relative_to == placed)):
            return
        if frame:
            if placed != Link(frame):
                logger.info(f"{self.synq_topic}: seeing through {frame}, following its pose")
                self.relative_to, self.mount = Link(frame), Pose()
            self._placed_by_source = frame
        elif placed is not None:
            self.relative_to, self.mount = RootFrame("unknown"), None
            self._placed_by_source = ""


def _positive(value: object, default: int = 1) -> int:
    """Coerce a bound UI or remote value to a positive integer."""
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return default
    return max(default, number)
