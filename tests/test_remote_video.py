"""A camera's video served from elsewhere with no mirror: demand, packets, and reports."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

import pytest
from SpiriSynq.session import Session

from SpiriCamera.camera import Camera
from SpiriCamera.remote_video import RemoteVideo
from SpiriCamera.transports import VideoPacket


def wait_for(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


@pytest.fixture
def remote(camera, synq_session: Session) -> tuple[Camera, RemoteVideo]:
    cam = camera(
        "testimage://",
        synq_topic=f"cam_{uuid.uuid4().hex[:8]}",
        synq_auto_start=True,
        max_width=160,
        max_height=120,
    )
    cam.start()
    video = RemoteVideo(synq_session, cam.synq_absolute_path)
    yield cam, video
    video.close()


def test_nothing_is_demanded_until_held(remote) -> None:
    cam, video = remote
    time.sleep(0.3)
    assert not cam._video_demanded()
    video.transport_video_hold()
    wait_for(cam._video_demanded)
    video.transport_video_release()
    wait_for(lambda: not cam._video_demanded())


def test_packets_arrive_from_a_keyframe(remote) -> None:
    cam, video = remote
    packets: list[VideoPacket] = []
    video.transport_video.packet_received.connect(packets.append)
    video.transport_video_hold()
    wait_for(lambda: len(packets) > 3)
    video.transport_video_release()
    assert packets[0].keyframe
    assert all(b.sequence > a.sequence for a, b in zip(packets, packets[1:], strict=False))


def test_a_second_hold_shares_the_subscription(remote) -> None:
    cam, video = remote
    video.transport_video_hold()
    video.transport_video_hold()
    video.transport_video_release()
    wait_for(cam._video_demanded)
    assert video.watched and len(video._subscribers) == 2
    video.transport_video_release()
    assert not video.watched and video._subscribers == []


def test_a_viewers_report_reaches_rate_control_and_leaving_takes_it_out(remote) -> None:
    cam, video = remote
    video.transport_video_report("rtsp-1", fraction_lost=0.5)
    wait_for(lambda: "rtsp-1" in cam._video_encoder._rates)
    video.transport_video_forget("rtsp-1")
    wait_for(lambda: "rtsp-1" not in cam._video_encoder._rates)


def test_a_release_without_a_hold_does_nothing(remote) -> None:
    _, video = remote
    video.transport_video_release()
    assert video._holds == 0


async def test_an_rtsp_viewer_of_it_gets_video(remote) -> None:
    """A relay's case: found after the server started, and served with no mirror."""
    from SpiriCamera.rtsp import RtspServer
    from tests.test_rtsp import CAMERA_MOUNT, _play_udp, _until

    cam, video = remote
    server = RtspServer({}, host="127.0.0.1", port=0, udp_port=0)
    server.start()
    try:
        server.cameras[CAMERA_MOUNT] = video
        client, ports = await _play_udp(server)
        await _until(lambda: len(ports["video"].packets) > 3)
        assert cam._video_demanded()
        client.close()
        await _until(lambda: not cam._video_demanded())
    finally:
        server.stop()
