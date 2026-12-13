"""Speech providers return bare MPEG Layer III frames; the inspector must still recognise them."""

import struct
from pathlib import Path

from lumen.services import asset_inspector

FIXTURE = Path(__file__).parent / "fixtures" / "media" / "no_id3.mp3"


def test_bare_mpeg_layer3_stream_is_audio_mpeg():
    assert FIXTURE.read_bytes()[:2] == b"\xff\xf3"  # no ID3 header
    result = asset_inspector.inspect(FIXTURE)
    assert result["mime_type"] == "audio/mpeg" and 500 <= result["metadata"]["duration_ms"] <= 800


def test_sync_word_alone_is_not_enough(tmp_path):
    fake = tmp_path / "fake.mp3"
    fake.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 64)  # plausible header, no decodable stream
    assert asset_inspector._mpeg_audio_frame(fake) is False
    aac = tmp_path / "adts.aac"
    aac.write_bytes(b"\xff\xf1" + struct.pack(">H", 0x5080) + b"\x00" * 64)  # ADTS: layer bits 00
    assert asset_inspector._mpeg_audio_frame(aac) is False
