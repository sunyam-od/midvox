"""Choose the highest single-file video that fits a Discord upload."""

import os
import shutil
import subprocess
import tempfile
import json
import math


DEFAULT_UPLOAD_LIMIT_BYTES = 9_500_000


def upload_budget(configured, guild_limit=None):
    """Resolve the upload budget for one guild.

    ``configured`` is an optional hard ceiling (from ``DISCORD_UPLOAD_LIMIT``).
    When the guild reports its own filesize limit, use that (minus a small
    safety margin) so a boosted server can receive 720p media instead of being
    clamped to the 9.5 MB default. An explicit ceiling still wins when set.
    """
    if guild_limit and guild_limit > 0:
        budget = int(guild_limit * 0.98)
        return min(configured, budget) if configured else budget
    return configured or DEFAULT_UPLOAD_LIMIT_BYTES


def compression_disabled():
    """Whether the deployment cannot afford an ffmpeg re-encode.

    Compression is the only way an oversized Reel can be delivered, so it is on
    by default. Low-memory deployments keep it but ask for one thread and fewer
    height attempts instead of failing every large file.
    """
    return (os.getenv("MEDIA_DISABLE_COMPRESSION") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def compression_settings():
    """Resolve the encode budget from the environment.

    Returns ``(heights, threads, timeout)``. A 512 MB instance cannot afford the
    default four-attempt ladder, so low-memory mode narrows it to 480p then
    360p and runs a single ffmpeg thread.
    """
    heights = []
    raw_heights = os.getenv("MEDIA_COMPRESSION_HEIGHTS", "720,540,480,360")
    for part in raw_heights.split(","):
        try:
            value = int(part.strip())
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in heights:
            heights.append(value)
    if not heights:
        heights = [720, 540, 480, 360]

    try:
        threads = int(os.getenv("MEDIA_COMPRESSION_THREADS", "2"))
    except (TypeError, ValueError):
        threads = 2
    try:
        timeout = int(os.getenv("MEDIA_COMPRESSION_TIMEOUT", "180"))
    except (TypeError, ValueError):
        timeout = 180
    return heights, max(1, threads), max(30, timeout)


def memory_usage_mb():
    """Current resident set size in MiB, or None when it cannot be read."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource
        # macOS reports bytes here; Linux is already handled above.
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    except (ImportError, OSError):
        return None


def container_memory_mb():
    """Whole-container memory in MiB, falling back to this process.

    Render enforces the limit on the container, not on the Python process, so
    the dashboard and bump worker count too. Reading the cgroup avoids starting
    an encode that would push the container over 512 MB and get it killed.
    """
    for path in (
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ):
        try:
            with open(path, "r", encoding="utf-8") as usage:
                return int(usage.read().strip()) / (1024 * 1024)
        except (OSError, ValueError):
            continue
    return memory_usage_mb()


def source_cap(limit):
    """Largest source worth downloading for a later re-encode.

    Renditions above the Discord budget are kept and compressed, so the cap is
    intentionally larger than the upload limit. It only prevents a runaway
    download from exhausting the container.
    """
    try:
        configured = int(os.getenv("MEDIA_SOURCE_MAX_BYTES", "104857600"))
    except (TypeError, ValueError):
        configured = 104857600
    return max(limit, configured)


def is_valid_video(path):
    """Reject HTML/JSON error bodies saved with a .mp4 name."""
    try:
        if os.path.getsize(path) < 1024:
            return False
        with open(path, "rb") as media:
            head = media.read(12)
    except OSError:
        return False
    return head[4:8] == b"ftyp" or head[:4] == b"\x1aE\xdf\xa3"


def _codec_rank(fmt):
    codec = str(fmt.get("vcodec") or "").lower()
    # Prefer formats Discord clients play everywhere, then fall back to
    # increasingly efficient codecs only when H.264 is unavailable.
    if codec.startswith("avc") or codec.startswith("h264"):
        return 3
    if codec.startswith("vp9") or codec.startswith("vp09"):
        return 2
    if codec.startswith("av01") or codec.startswith("av1"):
        return 1
    return 0


def _stream_size(stream, duration):
    """Best-effort byte size for one yt-dlp format, or ``None`` if unknown."""
    size = stream.get("filesize") or stream.get("filesize_approx")
    if not size and stream.get("tbr") and duration:
        size = stream["tbr"] * 1000 * duration / 8
    return size


def _video_rank(stream):
    """Sort key for a video-only stream: closest to 720p short edge, then H.264.

    Shorts are portrait, so ``height`` is the long edge (1280 for 720p). Use the
    short edge (``min(width, height)``) so 720p landscape and 720p portrait rank
    the same and the 1080p-vertical stream does not win by accident.
    """
    height = stream.get("height") or 0
    width = stream.get("width") or 0
    short_edge = min(height, width) if height and width else height
    distance = abs(short_edge - 720) if short_edge else 10 ** 6
    return (
        distance,
        -_codec_rank(stream),
        -(stream.get("fps") or 0),
        -(stream.get("tbr") or 0),
    )


def _audio_rank(stream):
    """Prefer AAC so the merge into an mp4 needs no extra conversion."""
    codec = str(stream.get("acodec") or "").lower()
    return (0 if codec.startswith("mp4a") else 1, -(stream.get("tbr") or 0))


def youtube_budgeted_format(info, limit):
    """Pick an explicit ``video+audio`` pair that fits one Discord upload.

    yt-dlp applies ``max_filesize`` after it has already chosen a format, so a
    720p Short whose video stream is over budget aborts that download and still
    saves the audio track. That leaves only an ``.m4a`` behind, which is why a
    Short "sometimes" fails while shorter/smaller ones work. Choosing the pair
    up front lets the same attempt drop to 480p (or another rendition) instead.
    """
    duration = info.get("duration") or 0
    formats = info.get("formats") or []
    videos = [
        fmt for fmt in formats
        if fmt.get("url")
        and str(fmt.get("vcodec") or "none") != "none"
        and str(fmt.get("acodec") or "none") == "none"
    ]
    audios = [
        fmt for fmt in formats
        if fmt.get("url")
        and str(fmt.get("acodec") or "none") != "none"
        and str(fmt.get("vcodec") or "none") == "none"
    ]
    if not videos or not audios:
        return None

    videos.sort(key=_video_rank)
    audios.sort(key=_audio_rank)
    # Leave a small margin for container overhead and size estimates.
    budget = limit * 0.99
    for video in videos:
        video_size = _stream_size(video, duration)
        if not video_size or video_size > budget:
            continue
        for audio in audios:
            audio_size = _stream_size(audio, duration)
            if not audio_size:
                continue
            if video_size + audio_size <= budget:
                return f'{video["format_id"]}+{audio["format_id"]}'
    return None


def fitting_formats(info, limit):
    candidates = []
    for fmt in info.get("formats") or [info]:
        if not fmt.get("url") or fmt.get("vcodec") == "none" or fmt.get("acodec") == "none":
            continue
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if not size and fmt.get("tbr") and info.get("duration"):
            size = fmt["tbr"] * 1000 * info["duration"] / 8
        if size and size > limit:
            continue
        candidates.append(fmt)
    return sorted(candidates, key=lambda f: (
        f.get("height") or 0, f.get("width") or 0,
        f.get("fps") or 0, _codec_rank(f), f.get("tbr") or 0,
    ), reverse=True)


def download_fitting_video(ydl, url, limit, *, compress=False):
    info = ydl.extract_info(url, download=False)
    for fmt in fitting_formats(info, limit):
        selected = dict(info, formats=[fmt])
        path = None
        try:
            result = ydl.process_ie_result(selected, download=True)
            path = ydl.prepare_filename(result) if result else None
        except Exception as error:
            print(f"[InstaDL] yt-dlp format failed: {type(error).__name__}")
            continue
        if path and os.path.isfile(path):
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            if 0 < size <= limit:
                return path
            try:
                os.remove(path)
            except OSError:
                pass
    if compress:
        # Instagram can expose one oversized rendition with no lower qualities.
        # Download only the smallest complete source, then encode it to budget.
        sources = fitting_formats(info, float("inf"))
        source_limit = source_cap(limit)
        sources = [f for f in sources if not (f.get("filesize") or f.get("filesize_approx"))
                   or (f.get("filesize") or f.get("filesize_approx")) <= source_limit]
        if sources:
            fmt = min(sources, key=lambda f: (
                f.get("filesize") or f.get("filesize_approx") or float("inf"),
                f.get("height") or float("inf"), f.get("tbr") or float("inf"),
            ))
            previous = ydl.params.get("max_filesize")
            try:
                ydl.params["max_filesize"] = source_limit
                try:
                    result = ydl.process_ie_result(dict(info, formats=[fmt]), download=True)
                    path = ydl.prepare_filename(result) if result else None
                except Exception as error:
                    print(f"[InstaDL] yt-dlp compress source failed: {type(error).__name__}")
                    path = None
                if path and os.path.isfile(path):
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        size = 0
                    try:
                        if 0 < size <= limit:
                            return path
                        if 0 < size <= source_limit:
                            return compress_to_budget(path, limit)
                    finally:
                        if os.path.exists(path) and not 0 < size <= limit:
                            try:
                                os.remove(path)
                            except OSError:
                                pass
            finally:
                if previous is None:
                    ydl.params.pop("max_filesize", None)
                else:
                    ydl.params["max_filesize"] = previous
    return None


def download_youtube_video(ydl, url, limit, *, compress=True):
    """Download the best muxed/adaptive streams for a YouTube URL.

    Unlike :func:`download_fitting_video`, this lets yt-dlp pair a video-only
    stream with its audio stream. Shorts often expose 1080p only as adaptive
    DASH, so restricting the search to pre-muxed formats loses the best quality
    and sometimes every playable format.
    """
    # Extract once without downloading so the rendition can be chosen against
    # the upload budget before yt-dlp applies max_filesize to the wrong stream.
    info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict):
        return None
    selection = youtube_budgeted_format(info, limit)
    if selection:
        print(f"[InstaDL] budgeted YouTube formats {selection} for {url}")
        ydl.params["format"] = selection
        # YoutubeDL caches the compiled selector at construction time, so
        # updating params alone would keep the original (over-budget) choice.
        ydl.format_selector = ydl.build_format_selector(selection)
    info = ydl.process_ie_result(info, download=True)
    if not isinstance(info, dict):
        return None

    # A max_filesize abort can leave an audio-only file behind. Never post that
    # as a video; report a failure so another egress/route can be tried.
    streams = [
        item for item in info.get("requested_downloads") or []
        if isinstance(item, dict)
    ]
    if streams and all(
        str(item.get("vcodec")) == "none"
        and str(item.get("acodec") or "none") != "none"
        for item in streams
    ):
        print(f"[InstaDL] yt-dlp produced audio only for {url}; discarding")
        stale = [info.get("filepath"), info.get("_filename")]
        stale.extend(
            item.get("filepath") or item.get("_filename") for item in streams
        )
        for candidate in stale:
            if candidate and os.path.isfile(candidate):
                try:
                    os.remove(candidate)
                except OSError:
                    pass
        return None

    candidates = []
    for item in info.get("requested_downloads") or []:
        if not isinstance(item, dict):
            continue
        candidate = item.get("filepath") or item.get("_filename")
        if candidate and os.path.isfile(candidate):
            candidates.append(candidate)
    if not candidates:
        candidate = info.get("filepath") or info.get("_filename")
        if candidate and os.path.isfile(candidate):
            candidates.append(candidate)
    if not candidates:
        try:
            candidate = ydl.prepare_filename(info)
        except Exception:
            candidate = None
        if candidate and os.path.isfile(candidate):
            candidates.append(candidate)
    if not candidates:
        return None

    path = max(candidates, key=os.path.getsize)
    size = os.path.getsize(path)
    if size <= limit:
        return path
    if not compress:
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    compressed = compress_to_budget(path, limit)
    if compressed and compressed != path:
        try:
            os.remove(path)
        except OSError:
            pass
    elif not compressed:
        # The encode failed, so do not leave a source above the cap behind.
        try:
            os.remove(path)
        except OSError:
            pass
    return compressed


def compress_to_budget(path, limit):
    """Encode one oversized Reel to a bounded H.264/AAC upload, off the event loop.

    A single-pass ABR encode is roughly half the work of two passes and lands
    close enough to the Discord budget. If an attempt still lands above it,
    lower resolutions are retried before giving up, which keeps a single
    high-bitrate Instagram rendition from failing the whole download.
    """
    if compression_disabled():
        print("[InstaDL] compression disabled by MEDIA_DISABLE_COMPRESSION")
        return None
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return None
    heights, threads, timeout = compression_settings()
    try:
        max_container_mb = float(
            os.getenv("MEDIA_COMPRESSION_MAX_CONTAINER_MB", "0") or 0
        )
    except (TypeError, ValueError):
        max_container_mb = 0.0
    usage = container_memory_mb()
    if (
        max_container_mb > 0
        and usage is not None
        and usage >= max_container_mb
    ):
        print(
            f"[InstaDL] skipping compression: container at {usage:.0f} MB "
            f"(limit {max_container_mb:.0f} MB) to avoid an out-of-memory kill"
        )
        return None
    before = memory_usage_mb()
    try:
        probe = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "json", path,
        ], capture_output=True, check=True, timeout=15)
        duration = float(json.loads(probe.stdout)["format"]["duration"])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print("[InstaDL] could not read media duration for compression")
        return None
    if not math.isfinite(duration) or duration <= 0:
        return None

    total_bitrate = int(limit * 0.94 * 8 / duration)
    if total_bitrate < 100_000:
        # Even a 360p/32k encode cannot fit this budget (very long video).
        return None

    audio_bitrate = min(96_000, max(32_000, int(total_bitrate * 0.20)))
    audio_bitrate = min(audio_bitrate, total_bitrate - 8_000 - 64_000)
    video_bitrate = total_bitrate - audio_bitrate - 8_000
    if audio_bitrate < 24_000 or video_bitrate < 64_000:
        return None

    if before is not None:
        print(
            f"[InstaDL] compressing {duration:.0f}s video at {heights} with "
            f"{threads} thread(s); RSS before: {before:.0f} MB"
        )
    else:
        print(f"[InstaDL] compressing {duration:.0f}s video at {heights}")

    for height in heights:
        output = None
        try:
            handle, output = tempfile.mkstemp(prefix="instadl_discord_", suffix=".mp4")
            os.close(handle)
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-i", path, "-map", "0:v:0",
                "-vf", f"scale=trunc(min({height}\\,iw)/2)*2:-2,fps=30",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-b:v", str(video_bitrate), "-maxrate", str(video_bitrate),
                "-bufsize", str(video_bitrate * 2), "-threads", str(threads),
                "-map", "0:a:0?", "-c:a", "aac", "-b:a", str(audio_bitrate),
                "-movflags", "+faststart", output,
            ], capture_output=True, check=True, timeout=timeout)
            if 0 < os.path.getsize(output) <= limit:
                result, output = output, None
                after = memory_usage_mb()
                if after is not None:
                    print(f"[InstaDL] compression finished; RSS after: {after:.0f} MB")
                return result
            print(f"[InstaDL] {height}p encode still exceeded the upload budget")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"[InstaDL] {height}p compression attempt failed: {type(error).__name__}")
        finally:
            if output and os.path.exists(output):
                try:
                    os.remove(output)
                except OSError:
                    pass
    print("[InstaDL] compression could not produce a file within the upload budget")
    return None
