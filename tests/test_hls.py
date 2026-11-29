from app.downloader import pick_hls_variant

ARTE = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1781760,AVERAGE-BANDWIDTH=692752,CODECS="avc1.4D001E,mp4a.40.2",RESOLUTION=768x432
v432_h264.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4479944,AVERAGE-BANDWIDTH=2018304,CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080
v1080_h264.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2882544,AVERAGE-BANDWIDTH=1189592,CODECS="avc1.64001F,mp4a.40.2",RESOLUTION=1280x720
v720_h264.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4725560,AVERAGE-BANDWIDTH=1988712,CODECS="hev1.1.6.L120.B0,mp4a.40.2",RESOLUTION=1920x1080
v1080_h265.m3u8
"""


def test_picks_1080p_h264():
    assert pick_hls_variant(ARTE, 1080) == 1  # not the first (432p) and not the HEVC one


def test_picks_highest_below_limit():
    assert pick_hls_variant(ARTE, 576) == 0
    assert pick_hls_variant(ARTE, 800) == 2


def test_never_above_1080():
    uhd = ARTE + '#EXT-X-STREAM-INF:BANDWIDTH=15000000,CODECS="avc1.640033",RESOLUTION=3840x2160\nv2160.m3u8\n'
    assert pick_hls_variant(uhd, 1080) == 1


def test_only_bigger_variants_takes_smallest():
    assert pick_hls_variant(ARTE, 300) in (0,)


def test_not_a_master_playlist():
    assert pick_hls_variant("#EXTM3U\n#EXTINF:6.0,\nseg1.ts\n", 1080) is None
