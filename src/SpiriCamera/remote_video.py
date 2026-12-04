"""A camera's video from elsewhere on SpiriSynq, with no mirror of the camera.

All an RTSP relay needs of a camera on another node is its video:
:py:class:`RemoteVideo` subscribes to it only while held, and passes viewers'
keyframe requests and reports back to the camera's rate control, as a mirror
would.  It makes no RPC and syncs none of the camera's settings, so serving a
camera costs nothing until someone watches it.

    server = RtspServer({})
    server.start()
    server.cameras["mu-1/cameras/1/hud"] = RemoteVideo(session, "mu-1/cameras/1/hud")
"""

from __future__ import annotations

import json
import secrets
import threading
from typing import TYPE_CHECKING, ClassVar

import zenoh
from loguru import logger
from psygnal import Signal

from SpiriCamera.transports import (
    REQUEST_KEYFRAME,
    TRANSPORT_VIDEO_INTERFRAME,
    TRANSPORT_VIDEO_KEYFRAME,
    TRANSPORT_VIDEO_REPORT,
    VideoPacket,
    VideoSync,
)

if TYPE_CHECKING:
    from SpiriSynq.session import Session


def _ignore_reply(reply: zenoh.Reply) -> None:
    """A request's acknowledgement: what matters arrives on the ``@data`` keys."""


class _Packets:
    """Where packets arrive, named as on a camera: ``transport_video.packet_received``."""

    packet_received: ClassVar[Signal] = Signal(object)


class RemoteVideo:
    """One camera's video, received over SpiriSynq while held.

    Has the part of :py:class:`~SpiriCamera.camera.Camera` that
    :py:class:`~SpiriCamera.rtsp.RtspServer` uses, so the server takes it
    as a camera.

    Parameters
    ----------
    session : Session
        The SpiriSynq session to receive on.
    topic : str
        The camera's topic, such as ``mu-1/cameras/1/hud``.
    """

    def __init__(self, session: Session, topic: str) -> None:
        self.topic = topic
        self.transport_video = _Packets()
        self._zenoh = session.zenoh_session
        self._transport = TRANSPORT_VIDEO_KEYFRAME.rsplit("/", 1)[0]
        #: Who this node is to rate control, for the loss on its own link.
        self._subscriber = f"remote-{secrets.token_hex(8)}"
        self._lock = threading.Lock()
        self._holds = 0
        self._subscribers: list[zenoh.Subscriber] = []
        self._sync = VideoSync()

    @property
    def watched(self) -> bool:
        """Whether anything holds the video, so it's subscribed to."""
        return self._holds > 0

    def transport_video_hold(self) -> None:
        """Want the video; the first hold subscribes, which is the camera's demand."""
        with self._lock:
            self._holds += 1
            if self._holds > 1:
                return
            self._sync = VideoSync()
            self._subscribers = [
                self._zenoh.declare_subscriber(
                    f"{self.topic}/{key}",
                    lambda sample, keyframe=keyframe: self._receive(sample, keyframe=keyframe),
                )
                for key, keyframe in (
                    (TRANSPORT_VIDEO_KEYFRAME, True),
                    (TRANSPORT_VIDEO_INTERFRAME, False),
                )
            ]
        self.transport_video_request_keyframe()

    def transport_video_release(self) -> None:
        """Undo one hold; the last unsubscribes, and leaves the camera's rate control."""
        with self._lock:
            if self._holds == 0:
                return
            self._holds -= 1
            if self._holds:
                return
            subscribers, self._subscribers = self._subscribers, []
        for subscriber in subscribers:
            subscriber.undeclare()
        self._report({"left": True}, self._subscriber)

    def transport_video_request_keyframe(self) -> None:
        """Ask the camera for a keyframe; it arrives on ``@data_keyframe``."""
        self._query(REQUEST_KEYFRAME)

    def transport_video_report(
        self,
        subscriber: str,
        *,
        fraction_lost: float | None = None,
        max_bitrate: int | None = None,
    ) -> None:
        """Report one viewer's link to the camera's rate control."""
        self._report({"fraction_lost": fraction_lost, "max_bitrate": max_bitrate}, subscriber)

    def transport_video_forget(self, subscriber: str) -> None:
        """Take a viewer that has left out of the camera's rate control."""
        self._report({"left": True}, subscriber)

    def close(self) -> None:
        """Unsubscribe, however many holds there are."""
        with self._lock:
            held, self._holds = self._holds, 1 if self._holds else 0
        if held:
            self.transport_video_release()

    def _report(self, report: dict[str, object], subscriber: str) -> None:
        self._query(
            TRANSPORT_VIDEO_REPORT.rsplit("/", 1)[1],
            json.dumps({"subscriber": subscriber, **report}),
        )

    def _query(self, name: str, payload: str | None = None) -> None:
        """Query one of the camera's video queryables, not waiting for the reply."""
        self._zenoh.get(f"{self.topic}/{self._transport}/{name}", _ignore_reply, payload=payload)

    @logger.catch()
    def _receive(self, sample: zenoh.Sample, *, keyframe: bool) -> None:
        """Pass on a packet that can be decoded next, as a mirror does."""
        if sample.kind != zenoh.SampleKind.PUT or sample.attachment is None:
            return
        try:
            packet = VideoPacket.from_wire(
                sample.payload.to_bytes(), sample.attachment.to_string(), keyframe=keyframe
            )
        except (ValueError, KeyError) as exc:
            logger.debug(f"{self.topic}: dropped a damaged video packet: {exc}")
            return
        with self._lock:
            if not self._holds:
                return
            accepted = self._sync.accept(packet)
            request = self._sync.keyframe_due()
            fraction_lost = self._sync.take_report()
        if request:
            self.transport_video_request_keyframe()
        if fraction_lost is not None:
            self._report({"fraction_lost": fraction_lost}, self._subscriber)
        if accepted:
            self.transport_video.packet_received.emit(packet)


__all__ = ["RemoteVideo"]
