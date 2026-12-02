import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("CLIENT_TOKEN", "test-client-token")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-video-test.db")

from backend.integrations import whatsapp_provider


def _probe_result(video_codec: str, audio_codec: str = "aac", duration: float = 3.0):
    streams = [{"codec_type": "video", "codec_name": video_codec}]
    if audio_codec:
        streams.append({"codec_type": "audio", "codec_name": audio_codec})
    return SimpleNamespace(
        returncode=0,
        stderr="",
        stdout=json.dumps(
            {
                "streams": streams,
                "format": {"duration": str(duration)},
            }
        ),
    )


def test_meta_video_keeps_compatible_h264_aac_without_transcoding(monkeypatch):
    commands = []
    content = b"\x00\x00\x00\x18ftypisom-h264-aac"
    monkeypatch.setattr(
        whatsapp_provider,
        "_resolve_media_binary",
        lambda binary, _env_name: f"/usr/bin/{binary}",
    )

    def fake_run(command, **_kwargs):
        commands.append(command)
        return _probe_result("h264")

    monkeypatch.setattr(whatsapp_provider.subprocess, "run", fake_run)

    assert whatsapp_provider._normalize_meta_video(content) == content
    assert len(commands) == 1
    assert commands[0][0] == "/usr/bin/ffprobe"


def test_meta_video_transcodes_hevc_to_h264_aac(monkeypatch):
    commands = []
    probe_calls = 0
    source = b"\x00\x00\x00\x18ftypisom-hevc-aac"
    converted = b"\x00\x00\x00\x18ftypisom-h264-aac-converted"
    monkeypatch.setattr(
        whatsapp_provider,
        "_resolve_media_binary",
        lambda binary, _env_name: f"/usr/bin/{binary}",
    )

    def fake_run(command, **_kwargs):
        nonlocal probe_calls
        commands.append(command)
        if command[0].endswith("ffprobe"):
            probe_calls += 1
            return _probe_result("hevc" if probe_calls == 1 else "h264")
        Path(command[-1]).write_bytes(converted)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(whatsapp_provider.subprocess, "run", fake_run)

    assert whatsapp_provider._normalize_meta_video(source) == converted
    ffmpeg_command = next(
        command for command in commands if command[0] == "/usr/bin/ffmpeg"
    )
    assert "libx264" in ffmpeg_command
    assert "yuv420p" in ffmpeg_command
    assert "+faststart" in ffmpeg_command
    assert probe_calls == 2


def test_meta_video_fails_closed_when_ffmpeg_is_missing(monkeypatch):
    source = b"\x00\x00\x00\x18ftypisom-hevc-aac"
    monkeypatch.setattr(
        whatsapp_provider,
        "_resolve_media_binary",
        lambda binary, _env_name: (
            "/usr/bin/ffprobe" if binary == "ffprobe" else ""
        ),
    )
    monkeypatch.setattr(
        whatsapp_provider.subprocess,
        "run",
        lambda *_args, **_kwargs: _probe_result("hevc"),
    )

    with pytest.raises(HTTPException) as captured:
        whatsapp_provider._normalize_meta_video(source)

    assert captured.value.status_code == 503


def test_meta_video_fails_closed_when_transcoding_fails(monkeypatch):
    source = b"\x00\x00\x00\x18ftypisom-hevc-aac"
    monkeypatch.setattr(
        whatsapp_provider,
        "_resolve_media_binary",
        lambda binary, _env_name: f"/usr/bin/{binary}",
    )

    def fake_run(command, **_kwargs):
        if command[0].endswith("ffprobe"):
            return _probe_result("hevc")
        return SimpleNamespace(returncode=1, stderr="codec recusado")

    monkeypatch.setattr(whatsapp_provider.subprocess, "run", fake_run)

    with pytest.raises(HTTPException) as captured:
        whatsapp_provider._normalize_meta_video(source)

    assert captured.value.status_code == 422


def test_meta_video_rejects_converted_file_over_meta_limit(monkeypatch):
    source = b"\x00\x00\x00\x18ftypisom-hevc-aac"
    monkeypatch.setattr(whatsapp_provider, "MAX_META_VIDEO_BYTES", 1024 * 1024)
    monkeypatch.setattr(
        whatsapp_provider,
        "_resolve_media_binary",
        lambda binary, _env_name: f"/usr/bin/{binary}",
    )

    def fake_run(command, **_kwargs):
        if command[0].endswith("ffprobe"):
            return _probe_result("hevc", duration=1.0)
        Path(command[-1]).write_bytes(b"x" * ((1024 * 1024) + 1))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(whatsapp_provider.subprocess, "run", fake_run)

    with pytest.raises(HTTPException) as captured:
        whatsapp_provider._normalize_meta_video(source)

    assert captured.value.status_code == 413


def test_meta_provider_normalizes_video_for_flows_and_jobs(monkeypatch):
    source = b"\x00\x00\x00\x18ftypisom-hevc-aac"
    normalized = b"\x00\x00\x00\x18ftypisom-h264-aac"
    sent = {}
    config = SimpleNamespace(
        provider="meta_cloud",
        config={},
        is_meta_cloud=lambda: True,
    )

    monkeypatch.setattr(
        whatsapp_provider.WhatsAppConfig,
        "from_company",
        classmethod(lambda _cls, _company_id, _db: config),
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "_read_media_bytes",
        lambda *_args, **_kwargs: source,
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "_normalize_meta_video",
        lambda content: normalized if content == source else content,
    )

    def send_video(*args, **kwargs):
        sent.update(
            to=args[0],
            content=args[1],
            mimetype=args[2],
            **kwargs,
        )
        return {"id": "wamid.video", "provider": "meta_cloud"}

    monkeypatch.setattr(
        whatsapp_provider,
        "_meta_client",
        lambda _config: SimpleNamespace(send_video=send_video),
    )

    result = whatsapp_provider.send_video.__wrapped__(
        company_id=7,
        phone="5521998332217",
        video_bytes=source,
        video_path=None,
        db=SimpleNamespace(),
        caption="Vídeo",
        persist_message=False,
        before_provider_request=None,
    )

    assert result["id"] == "wamid.video"
    assert sent["content"] == normalized
    assert sent["mimetype"] == "video/mp4"
    assert sent["filename"] == "video.mp4"
