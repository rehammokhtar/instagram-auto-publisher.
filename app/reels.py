"""Build a vertical 1080x1920 Reel from library images with ffmpeg.

Each scene = one image with a slow Ken-Burns zoom and its on-screen text.
Text is rendered with Pillow (supports Arabic shaping/RTL via libraqm), then overlaid.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import textwrap
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

W, H, FPS = 1080, 1920, 30

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


class ReelError(RuntimeError):
    pass


VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".webm"}


@dataclass
class Scene:
    image: Path          # image or video file
    text: str
    seconds: float
    start: float = 0.0   # where to cut from, for videos
    voice: Path | None = None  # voiceover clip for this scene (WAV)

    @property
    def is_video(self) -> bool:
        return self.image.suffix.lower() in VIDEO_EXT


def probe_duration(path: Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True)
    try:
        return float(proc.stdout.strip())
    except ValueError as e:
        raise ReelError(f"Could not read video {path.name}") from e


def extract_frames(video: Path, out_dir: Path, count: int = 4) -> list[tuple[float, Path]]:
    """Evenly spaced JPEG frames, used to let Claude 'watch' the clip."""
    duration = probe_duration(video)
    frames = []
    for i in range(count):
        sec = duration * (i + 0.5) / count
        out = out_dir / f"{video.stem}_f{i}.jpg"
        _run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{sec:.2f}", "-i", str(video),
              "-frames:v", "1", "-vf", "scale=768:-2", str(out)])
        frames.append((sec, out))
    return frames


def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            layout = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC
            return ImageFont.truetype(path, size, layout_engine=layout)
    return ImageFont.load_default(size)


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B00-\u2BFF]")


def clean_text(text: str) -> str:
    """The video font has no emoji glyphs (they'd render as empty boxes), so drop them."""
    return re.sub(r"\s{2,}", " ", _EMOJI.sub("", text)).strip()


def _is_rtl(text: str) -> bool:
    return any("\u0590" <= ch <= "\u08ff" for ch in text)


def render_text_card(text: str, out: Path) -> Path:
    """Transparent 1080x1920 PNG with the scene text in a rounded box, lower third."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    text = clean_text(text)
    if not text:
        img.save(out)
        return out
    draw = ImageDraw.Draw(img)
    font = _font(72)
    lines = textwrap.wrap(text.strip(), width=22) or [text]
    kwargs = {"direction": "rtl"} if _is_rtl(text) and features.check("raqm") else {}
    boxes = [draw.textbbox((0, 0), ln, font=font, **kwargs) for ln in lines]
    line_h = max(b[3] - b[1] for b in boxes) + 24
    block_w = max(b[2] - b[0] for b in boxes) + 100
    block_h = line_h * len(lines) + 60
    top = int(H * 0.68) - block_h // 2
    left = (W - block_w) // 2
    draw.rounded_rectangle((left, top, left + block_w, top + block_h), radius=36, fill=(0, 0, 0, 150))
    y = top + 30
    for ln, b in zip(lines, boxes):
        x = (W - (b[2] - b[0])) // 2 - b[0]
        draw.text((x, y - b[1]), ln, font=font, fill="white", **kwargs)
        y += line_h
    img.save(out)
    return out


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ReelError(f"ffmpeg failed: {proc.stderr[-800:]}")


def build_reel(scenes: list[Scene], out_dir: Path, audio: Path | None = None) -> Path:
    if not shutil.which("ffmpeg"):
        raise ReelError("ffmpeg is not installed")
    if not scenes:
        raise ReelError("A reel needs at least one scene")
    out = out_dir / f"reel_{uuid.uuid4().hex[:10]}.mp4"
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        segments = []
        for i, scene in enumerate(scenes):
            frames = max(int(scene.seconds * FPS), FPS)
            card = render_text_card(scene.text, tmp / f"card{i}.png")
            seg = tmp / f"seg{i}.mp4"
            if scene.is_video:
                # Cut the clip, fill the vertical frame, freeze the last frame if the clip is too short.
                inputs = ["-ss", f"{scene.start:.2f}", "-t", f"{scene.seconds:.2f}", "-i", str(scene.image)]
                vf = (
                    f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},"
                    f"tpad=stop_mode=clone:stop_duration=10,setsar=1[bg];[bg][1:v]overlay=0:0,format=yuv420p[v]"
                )
            else:
                zoom_in = i % 2 == 0  # alternate zoom direction for variety
                zoom = f"min(1+0.0015*on,1.15)" if zoom_in else f"max(1.15-0.0015*on,1)"
                inputs = ["-i", str(scene.image)]
                vf = (
                    f"[0:v]scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,"
                    f"crop={W * 2}:{H * 2},"
                    f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},"
                    f"setsar=1[bg];[bg][1:v]overlay=0:0,format=yuv420p[v]"
                )
            _run([
                "ffmpeg", "-y", "-loglevel", "error",
                *inputs, "-i", str(card),
                "-filter_complex", vf, "-map", "[v]",
                "-frames:v", str(frames), "-r", str(FPS),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(seg),
            ])
            segments.append(seg)

        concat_list = tmp / "list.txt"
        concat_list.write_text("".join(f"file '{s}'\n" for s in segments))
        durations = [max(int(sc.seconds * FPS), FPS) / FPS for sc in scenes]
        total = sum(durations)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
        audio_filter, idx = _audio_mix(scenes, durations, total, audio, cmd)
        cmd += ["-filter_complex", audio_filter, "-map", "0:v", "-map", "[a]",
                "-c:a", "aac", "-b:a", "160k", "-c:v", "copy", "-t", f"{total:.2f}",
                "-movflags", "+faststart", str(out)]
        _run(cmd)
    return out


def _audio_mix(scenes: list[Scene], durations: list[float], total: float, music: Path | None,
               cmd: list[str]) -> tuple[str, int]:
    """Add audio inputs to cmd and return a filter graph ending in [a].

    Each voice line starts with its scene. Music loops under everything, fades out at the end, and ducks
    automatically (sidechain compression) while someone is speaking.
    """
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    parts, idx = [], 1
    voices = []
    offset = 0.0
    for scene, dur in zip(scenes, durations):
        if scene.voice:
            cmd += ["-i", str(scene.voice)]
            ms = int((offset + 0.15) * 1000)
            parts.append(f"[{idx}:a]{fmt},adelay={ms}|{ms}[v{idx}]")
            voices.append(f"[v{idx}]")
            idx += 1
        offset += dur
    if voices:
        if len(voices) > 1:
            parts.append(f"{''.join(voices)}amix=inputs={len(voices)}:normalize=0:duration=longest[vo]")
        else:
            parts.append(f"{voices[0]}anull[vo]")
    if music:
        cmd += ["-stream_loop", "-1", "-i", str(music)]
        fade = f"afade=t=out:st={max(total - 1.2, 0):.2f}:d=1.2"
        parts.append(f"[{idx}:a]{fmt},atrim=0:{total:.2f},volume={'0.5' if voices else '0.9'},{fade}[m]")
        idx += 1
        if voices:
            parts.append("[vo]asplit=2[vomix][vosc]")
            parts.append("[m][vosc]sidechaincompress=threshold=0.015:ratio=12:attack=15:release=350[md]")
            parts.append("[md][vomix]amix=inputs=2:normalize=0:duration=first[mix]")
        else:
            parts.append("[m]anull[mix]")
    elif voices:
        parts.append("[vo]anull[mix]")
    else:
        # Instagram prefers an audio track; use silence.
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
        parts.append(f"[{idx}:a]anull[mix]")
        idx += 1
    parts.append(f"[mix]apad,atrim=0:{total:.2f}[a]")
    return ";".join(parts), idx
