import downloader
import Video_Clipper
import reel_maker_SUB

DOWNLOADS_DIR = "downloads"
CLIPS_DIR     = "clips_out"
REELS_DIR     = "reels_out"


def Builder(
    URL,
    starts,
    ends,
    template,
    json_path,
    watermark,
    *,
    blur=40,
    title_tilt=2,
    font_path=None,
    watermark_font_path=None,
    watermark_bottom=200,
):
    """
    Full pipeline: download → clip → render reels.

    Args:
        URL              : YouTube video URL.
        starts           : List of clip start times (seconds or "MM:SS").
        ends             : List of clip end times   (seconds or "MM:SS").
        template         : Reel template, e.g. "1st".."6th", or a list per clip.
        json_path        : Path to JSON file with a "Title" array.
        watermark        : Watermark text (e.g. "@channel") or image path.
        blur             : Background blur radius (default 40).
        title_tilt       : Title text tilt in degrees (default 2).
        font_path        : Path to a .ttf title font (None = auto-detect).
        watermark_font_path : Path to a .ttf watermark font (None = same as title).
        watermark_bottom : Distance of watermark from bottom edge in px (default 200).

    Returns:
        List of output reel paths (None for any that failed).

    Raises:
        Re-raises any exception so the caller can handle it.
    """
    # 1. Download
    dl = downloader.YouTubeDownloader()
    filepath = dl.download(URL, DOWNLOADS_DIR)

    # 2. Cut clips
    Video_Clipper.extract_clips(
        filepath,
        starts,
        ends,
        output_dir=CLIPS_DIR,
        mode="fast",
    )

    # 3. Render reels
    results = reel_maker_SUB.make_reels(
        clips_dir=CLIPS_DIR,
        json_path=json_path,
        output_dir=REELS_DIR,
        template=template,
        watermark=watermark,
        font_path=font_path,
        blur=blur,
        title_tilt=title_tilt,
        watermark_font_path=watermark_font_path,
        watermark_bottom=watermark_bottom,
    )

    return results
