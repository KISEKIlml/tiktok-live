"""ttlive - local TikTok LIVE recorder.

A small, dependency-light wrapper around Streamlink + FFmpeg that records a
currently-running TikTok LIVE to ~5 minute MPEG-TS segments and remuxes each
closed segment to a fast-start MP4 without re-encoding.
"""

__version__ = "0.1.0"
