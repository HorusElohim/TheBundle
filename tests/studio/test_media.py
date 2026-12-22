# Copyright 2026 HorusElohim
#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""What `ffprobe`'s answer says about a file, as Studio reads it."""

from bundle.studio.media import read_probe


def test_a_probe_reads_display_size_rotation_and_heif_stills():
    rotated = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "2.5", "tags": {"major_brand": "qt  "}},
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080, "side_data_list": [{"rotation": -90}]}
        ],
    }
    heif = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "tags": {"major_brand": "heic"}},
        "streams": [{"codec_type": "video", "width": 512, "height": 512}],
    }
    video = read_probe("IMG_0002.MOV", rotated)
    assert (video.kind, video.media_type, video.width, video.height, video.duration_s) == (
        "video",
        "video/quicktime",
        1080,
        1920,
        2.5,
    )
    still = read_probe("IMG_0003.HEIC", heif)
    assert (still.kind, still.media_type, still.width, still.height) == (
        "image",
        "image/heic",
        None,
        None,
    )  # tiles, not the picture
    sniffed = read_probe(
        "one.bin", {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}, "streams": [{"codec_type": "video"}]}
    )
    assert (sniffed.kind, sniffed.media_type) == ("video", "video/mp4")  # a name that says nothing: the bytes decide
    assert read_probe("notes.bin", None).kind == "file" and read_probe("song.mp3", None).kind == "audio"
