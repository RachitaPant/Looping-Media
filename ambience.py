#!/usr/bin/env python3
"""Build long-form ambience media: seamlessly looped video scenes plus layered audio.

Driven by a JSON config (see --init for a starter file). All the expensive encoding
happens once, on short loop units and transitions; the finished cycle is then
stream-copied to fill the target duration. A 6-hour render therefore costs about
the same as a 6-minute one.

Usage:
    python ambience.py config.json
    python ambience.py config.json --preview 60      # quick 60s check
    python ambience.py config.json --duration 3h     # override the config
    python ambience.py --init myproject.json
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

SR = 48000  # every audio layer is resampled to this before mixing

AUDIO_CODECS = {
    ".mp3": ["-c:a", "libmp3lame"],
    ".m4a": ["-c:a", "aac"],
    ".mp4": ["-c:a", "aac"],
    ".mov": ["-c:a", "aac"],
    ".mkv": ["-c:a", "aac"],
    ".wav": ["-c:a", "pcm_s16le"],
    ".flac": ["-c:a", "flac"],
}
VIDEO_EXTS = {".mp4", ".mov", ".mkv"}


class ConfigError(Exception):
    """A problem with the config that the user needs to fix."""


def log(msg: str) -> None:
    print(f"  {msg}", file=sys.stderr, flush=True)


def run(args: list[str], stats: bool = False) -> None:
    cmd = [FFMPEG, "-y", "-v", "error"]
    if stats:
        cmd.append("-stats")
    cmd += args
    subprocess.run(cmd, check=True)


def probe(path: Path, entries: str, stream: str = "") -> list[str]:
    cmd = [FFPROBE, "-v", "error"]
    if stream:
        cmd += ["-select_streams", stream]
    cmd += ["-show_entries", entries, "-of", "default=nw=1:nk=1", str(path)]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return [line for line in out.strip().splitlines() if line and line != "N/A"]


def duration_of(path: Path) -> float:
    got = probe(path, "format=duration")
    if not got:
        raise ConfigError(f"could not read a duration from {path}")
    return float(got[0])


def has_video(path: Path) -> bool:
    return bool(probe(path, "stream=codec_type", "v:0"))


_TIME_RE = re.compile(
    r"^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s?)?$", re.I
)


def parse_time(value) -> float:
    """Accept 90, "90", "90s", "5m", "1h30m", or "01:30:00"."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if ":" in text:
        total = 0.0
        for part in text.split(":"):
            total = total * 60 + float(part)
        return total
    match = _TIME_RE.match(text)
    if not match or not any(match.groups()):
        raise ConfigError(f"cannot read {value!r} as a duration (try 90s, 5m, 1h30m)")
    hours, minutes, seconds = (float(g) if g else 0.0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def resolve(path_str: str, base: Path) -> Path:
    path = Path(path_str).expanduser()
    if not path.is_absolute():
        path = (base / path).resolve()
    if not path.exists():
        raise ConfigError(f"file not found: {path}")
    return path


# --------------------------------------------------------------------------- video


def x264_args(video: dict) -> list[str]:
    fps = int(round(video["fps"]))
    return [
        "-c:v", "libx264",
        "-preset", str(video["preset"]),
        "-crf", str(video["crf"]),
        "-g", str(fps),
        "-keyint_min", str(fps),
        "-pix_fmt", "yuv420p",
    ]


def normalise_filter(video: dict) -> str:
    """Force every scene to one resolution, frame rate and pixel format.

    Concat-with-copy refuses to join clips whose codec parameters differ, so this
    is what lets scenes from different sources be stitched without re-encoding.
    """
    w, h, fps = video["width"], video["height"], video["fps"]
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:-1:-1:color=black,setsar=1,fps={fps},format=yuv420p"
    )


def build_unit(scene: dict, index: int, tmp: Path, video: dict, base: Path) -> tuple[Path, float]:
    """Render one scene into a clip that loops without a visible seam."""
    src = resolve(scene["path"], base)
    src_dur = duration_of(src)
    mode = str(scene.get("loop", "xfade")).lower()
    norm = normalise_filter(video)
    out = tmp / f"unit{index}.mp4"
    fps = video["fps"]

    if mode == "xfade":
        overlap = float(parse_time(scene.get("overlap", 1.0)))
        overlap = max(1.0 / fps, min(overlap, src_dur / 3))
        keep = src_dur - overlap
        graph = (
            f"[0:v]{norm},trim=start={keep:.6f},setpts=PTS-STARTPTS[tail];"
            f"[1:v]{norm},trim=0:{keep:.6f},setpts=PTS-STARTPTS[head];"
            f"[tail][head]xfade=transition=fade:duration={overlap:.6f}:offset=0[v]"
        )
        args = ["-i", str(src), "-i", str(src), "-filter_complex", graph, "-map", "[v]"]
    elif mode == "pingpong":
        if src_dur > 30:
            log(f"note: pingpong buffers the whole clip in memory ({src_dur:.0f}s)")
        graph = (
            f"[0:v]{norm},split=2[fwd][rev];"
            f"[rev]reverse,trim=start={1.0 / fps:.6f},setpts=PTS-STARTPTS[back];"
            f"[fwd][back]concat=n=2:v=1:a=0[v]"
        )
        args = ["-i", str(src), "-filter_complex", graph, "-map", "[v]"]
    elif mode == "cut":
        args = ["-i", str(src), "-vf", norm, "-map", "0:v"]
    else:
        raise ConfigError(f"unknown loop mode {mode!r} (use xfade, pingpong or cut)")

    run([*args, "-an", *x264_args(video), str(out)])
    return out, duration_of(out)


def build_transition(unit_a: Path, unit_b: Path, dur_b: float, seconds: float,
                     out: Path, video: dict) -> None:
    """Dissolve from the head of unit A into the tail of unit B.

    Taking B's tail rather than its head is what keeps the cycle continuous: the
    dissolve ends exactly at B's loop point, so the solo run that follows can
    start at B's first frame with no jump.
    """
    graph = (
        f"[0:v]trim=0:{seconds:.6f},setpts=PTS-STARTPTS[a];"
        f"[1:v]trim=start={dur_b - seconds:.6f},setpts=PTS-STARTPTS[b];"
        f"[a][b]xfade=transition=fade:duration={seconds:.6f}:offset=0[v]"
    )
    run(["-i", str(unit_a), "-i", str(unit_b), "-filter_complex", graph,
         "-map", "[v]", "-an", *x264_args(video), str(out)])


def concat_copy(parts: list[Path], out: Path, tmp: Path) -> None:
    listing = tmp / f"{out.stem}_list.txt"
    lines = []
    for part in parts:
        lines.append("file '" + part.resolve().as_posix() + "'")
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run(["-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(out)])


def build_cycle(video: dict, total: float, tmp: Path, base: Path) -> tuple[Path, float]:
    scenes = video["scenes"]
    units: list[tuple[Path, float]] = []
    for index, scene in enumerate(scenes):
        name = Path(scene["path"]).name
        log(f"scene {index + 1}/{len(scenes)}: building loop unit from {name}")
        units.append(build_unit(scene, index, tmp, video, base))

    transition = 0.0
    if len(scenes) > 1 and str(video.get("transition", "fade")).lower() == "fade":
        transition = float(parse_time(video.get("transition_seconds", 1.5)))
        shortest = min(dur for _, dur in units)
        if transition >= shortest:
            transition = max(0.0, shortest / 2)
            log(f"note: transition shortened to {transition:.2f}s to fit the shortest scene")

    # Hold times: explicit where given, the rest share what is left evenly.
    holds: list = [parse_time(s["hold"]) if "hold" in s else None for s in scenes]
    spare = total - sum(h for h in holds if h is not None)
    unset = sum(1 for h in holds if h is None)
    if unset:
        each = max(spare / unset, 0.0)
        holds = [each if h is None else h for h in holds]

    parts: list[Path] = []
    cycle_len = 0.0
    for index, ((unit, unit_dur), hold) in enumerate(zip(units, holds)):
        # Whole loops only, so each solo run starts and ends on the loop point.
        loops = max(1, int(round(float(hold) / unit_dur)))
        solo = tmp / f"solo{index}.mp4"
        run(["-stream_loop", str(loops - 1), "-i", str(unit), "-c", "copy", str(solo)])
        parts.append(solo)
        cycle_len += loops * unit_dur
        if transition:
            nxt = (index + 1) % len(units)
            trans = tmp / f"trans{index}.mp4"
            build_transition(unit, units[nxt][0], units[nxt][1], transition, trans, video)
            parts.append(trans)
            cycle_len += transition

    if len(parts) == 1:
        return parts[0], cycle_len
    log(f"joining {len(parts)} segments into a {cycle_len:.1f}s cycle")
    cycle = tmp / "cycle.mp4"
    concat_copy(parts, cycle, tmp)
    return cycle, cycle_len


# --------------------------------------------------------------------------- audio


def build_bed(layer: dict, index: int, tmp: Path, base: Path) -> Path:
    """Crossfade a track's tail back over its own head so it loops without a click."""
    src = resolve(layer["path"], base)
    dur = duration_of(src)
    overlap = float(parse_time(layer.get("overlap", 2.0)))
    overlap = max(0.05, min(overlap, dur / 3))
    keep = dur - overlap
    graph = (
        f"[0:a]aresample={SR},asplit=2[a][b];"
        f"[a]atrim=0:{keep:.6f},asetpts=N/SR/TB,"
        f"afade=t=in:st=0:d={overlap:.6f}:curve=qsin[main];"
        f"[b]atrim={keep:.6f},asetpts=N/SR/TB,"
        f"afade=t=out:st=0:d={overlap:.6f}:curve=qsin[tail];"
        f"[main][tail]amix=inputs=2:duration=first:normalize=0[out]"
    )
    out = tmp / f"bed{index}.wav"
    run(["-i", str(src), "-filter_complex", graph, "-map", "[out]",
         "-c:a", "pcm_s16le", str(out)])
    return out


def build_periodic(layer: dict, index: int, tmp: Path, base: Path) -> Path:
    """One clip surrounded by silence, repeated on a cycle of gaps.

    Several different gaps make the layer feel incidental rather than metronomic.
    """
    src = resolve(layer["path"], base)
    dur = duration_of(src)
    if "gaps" in layer:
        gaps = [parse_time(g) for g in layer["gaps"]]
    else:
        gaps = [parse_time(layer.get("every", 60))]
    if not gaps:
        raise ConfigError(f"periodic layer {src.name} needs 'every' or 'gaps'")
    for gap in gaps:
        if gap <= dur:
            raise ConfigError(
                f"{src.name}: gap {gap}s must be longer than the clip itself ({dur:.2f}s)"
            )

    fade = float(parse_time(layer.get("fade", min(0.05, dur / 4))))
    fade = max(0.0, min(fade, dur / 2))
    pieces = []
    for slot, gap in enumerate(gaps):
        piece = tmp / f"per{index}_{slot}.wav"
        chain = f"aresample={SR}"
        if fade > 0:
            chain += (f",afade=t=in:st=0:d={fade:.6f}:curve=qsin"
                      f",afade=t=out:st={dur - fade:.6f}:d={fade:.6f}:curve=qsin")
        chain += f",apad=whole_dur={gap:.6f}"
        run(["-i", str(src), "-af", chain, "-c:a", "pcm_s16le", str(piece)])
        pieces.append(piece)

    if len(pieces) == 1:
        return pieces[0]
    out = tmp / f"periodic{index}.wav"
    concat_copy(pieces, out, tmp)
    return out


def layer_gain(layer: dict) -> float:
    if "gain_db" in layer:
        return float(10 ** (float(layer["gain_db"]) / 20))
    return float(layer.get("volume", 1.0))


def build_layers(audio: dict, tmp: Path, base: Path) -> list:
    built = []
    for index, layer in enumerate(audio.get("layers", [])):
        kind = str(layer.get("type", "bed")).lower()
        name = Path(layer["path"]).name
        if kind == "bed":
            log(f"audio bed: {name}")
            path = build_bed(layer, index, tmp, base)
        elif kind == "periodic":
            log(f"audio periodic: {name}")
            path = build_periodic(layer, index, tmp, base)
        else:
            raise ConfigError(f"unknown layer type {kind!r} (use bed or periodic)")
        offset = float(parse_time(layer.get("start_offset", 0)))
        built.append((path, layer_gain(layer), offset))
    return built


def audio_graph(layers: list, audio: dict, total: float, first_input: int) -> tuple[str, str]:
    chains = []
    labels = []
    for index, (_, gain, offset) in enumerate(layers):
        label = f"l{index}"
        chain = f"[{first_input + index}:a]aresample={SR}"
        if offset > 0:
            chain += f",adelay={int(offset * 1000)}:all=1"
        chain += f",volume={gain:.6f}[{label}]"
        chains.append(chain)
        labels.append(f"[{label}]")

    if len(labels) == 1:
        chains.append(f"{labels[0]}anull[mixed]")
    else:
        joined = "".join(labels)
        chains.append(
            f"{joined}amix=inputs={len(labels)}:duration=longest:normalize=0[mixed]"
        )

    master = "[mixed]"
    limit = audio.get("limit", 0.95)
    master += f"alimiter=limit={float(limit)}" if limit else "anull"
    fade_in = float(parse_time(audio.get("fade_in", 4)))
    fade_out = float(parse_time(audio.get("fade_out", 4)))
    if fade_in > 0:
        master += f",afade=t=in:st=0:d={fade_in:.6f}:curve=qsin"
    if fade_out > 0:
        start = max(0.0, total - fade_out)
        master += f",afade=t=out:st={start:.6f}:d={fade_out:.6f}:curve=qsin"
    master += "[aout]"
    chains.append(master)
    return ";".join(chains), "[aout]"


# --------------------------------------------------------------------------- render


def render(config: dict, base: Path, total: float, out_path: Path, tmp: Path) -> None:
    video_cfg = config.get("video") or {}
    scenes = video_cfg.get("scenes") or []
    audio_cfg = config.get("audio") or {}
    wants_video = bool(scenes) and out_path.suffix.lower() in VIDEO_EXTS

    if not scenes and not audio_cfg.get("layers"):
        raise ConfigError("nothing to render: add video.scenes or audio.layers")
    if scenes and not wants_video:
        log(f"note: {out_path.suffix} output is audio only, scenes will be ignored")

    cycle = None
    if wants_video:
        first = resolve(scenes[0]["path"], base)
        if not has_video(first):
            raise ConfigError(f"{first} has no video stream")
        video_cfg.setdefault("width", int(probe(first, "stream=width", "v:0")[0]))
        video_cfg.setdefault("height", int(probe(first, "stream=height", "v:0")[0]))
        if "fps" not in video_cfg:
            rate = probe(first, "stream=r_frame_rate", "v:0")[0]
            num, _, den = rate.partition("/")
            video_cfg["fps"] = round(float(num) / float(den or 1), 3)
        video_cfg.setdefault("crf", 24)
        video_cfg.setdefault("preset", "slow")
        log(f"video: {video_cfg['width']}x{video_cfg['height']} @ {video_cfg['fps']}fps"
            f", crf {video_cfg['crf']}")
        cycle, cycle_len = build_cycle(video_cfg, total, tmp, base)
        if cycle_len < total:
            log(f"cycle repeats {total / cycle_len:.1f}x to fill {total / 60:.1f} min")

    layers = build_layers(audio_cfg, tmp, base)

    args: list[str] = []
    if cycle:
        args += ["-stream_loop", "-1", "-i", str(cycle)]
    for path, _, _ in layers:
        args += ["-stream_loop", "-1", "-i", str(path)]

    maps: list[str] = []
    if cycle:
        fade_in = float(parse_time(video_cfg.get("fade_from_black", 0)))
        fade_out = float(parse_time(video_cfg.get("fade_to_black", 0)))
        if fade_in > 0 or fade_out > 0:
            log("note: fading to/from black re-encodes every frame, which is much slower")
            chain = []
            if fade_in > 0:
                chain.append(f"fade=t=in:st=0:d={fade_in:.6f}")
            if fade_out > 0:
                start = max(0.0, total - fade_out)
                chain.append(f"fade=t=out:st={start:.6f}:d={fade_out:.6f}")
            args += ["-vf", ",".join(chain), *x264_args(video_cfg)]
        else:
            args += ["-c:v", "copy"]
        maps += ["-map", "0:v"]

    if layers:
        graph, label = audio_graph(layers, audio_cfg, total, 1 if cycle else 0)
        args += ["-filter_complex", graph]
        maps += ["-map", label]
        args += AUDIO_CODECS.get(out_path.suffix.lower(), ["-c:a", "aac"])
        if out_path.suffix.lower() not in {".wav", ".flac"}:
            args += ["-b:a", str(audio_cfg.get("bitrate", "192k"))]
        args += ["-ar", str(SR)]
    elif cycle:
        args.append("-an")

    args += maps + ["-t", f"{total:.3f}"]
    if out_path.suffix.lower() == ".mp4":
        args += ["-movflags", "+faststart"]
    args.append(str(out_path))

    log(f"rendering {total / 60:.1f} min to {out_path.name}")
    run(args, stats=True)


TEMPLATE = {
    "output": "out.mp4",
    "duration": "1h",
    "video": {
        "transition": "fade",
        "transition_seconds": 1.5,
        "crf": 24,
        "preset": "slow",
        "fade_from_black": 0,
        "fade_to_black": 0,
        "scenes": [
            {"path": "scene-a.mp4", "loop": "xfade", "overlap": 1.0},
            {"path": "scene-b.mp4", "loop": "xfade", "overlap": 1.0, "hold": "20m"},
        ],
    },
    "audio": {
        "bitrate": "192k",
        "fade_in": 4,
        "fade_out": 4,
        "limit": 0.95,
        "layers": [
            {"path": "bed.mp3", "type": "bed", "volume": 1.0, "overlap": 2.0},
            {"path": "birds.mp3", "type": "periodic", "volume": 0.3,
             "gaps": [37, 53, 29, 61], "fade": 0.05},
            {"path": "cafe.mp3", "type": "periodic", "volume": 0.2,
             "every": "5m", "fade": 4, "start_offset": 60},
        ],
    },
}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build long-form looping ambience video or audio.")
    parser.add_argument("config", nargs="?", help="JSON config file")
    parser.add_argument("--init", metavar="PATH", help="write a starter config and exit")
    parser.add_argument("--duration", help="override the config duration")
    parser.add_argument("--output", help="override the config output path")
    parser.add_argument("--preview", metavar="SECONDS",
                        help="render only this much, for a quick look")
    parser.add_argument("--keep-temp", action="store_true",
                        help="leave intermediate files on disk")
    args = parser.parse_args()

    if args.init:
        path = Path(args.init).expanduser()
        path.write_text(json.dumps(TEMPLATE, indent=2), encoding="utf-8")
        print(f"wrote {path}")
        return 0

    if not args.config:
        parser.error("a config file is required (or use --init)")
    if not FFMPEG or not FFPROBE:
        print("ffmpeg and ffprobe must be on PATH", file=sys.stderr)
        return 1

    config_path = Path(args.config).expanduser().resolve()
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"config is not valid JSON: {exc}", file=sys.stderr)
        return 1
    base = config_path.parent

    out_path = None
    try:
        total = parse_time(args.preview or args.duration or config.get("duration", "1h"))
        if total <= 0:
            raise ConfigError("duration must be greater than zero")
        out_path = Path(args.output or config.get("output", "out.mp4")).expanduser()
        if not out_path.is_absolute():
            out_path = base / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)

        tmp = Path(tempfile.mkdtemp(prefix="ambience_"))
        try:
            render(config, base, total, out_path, tmp)
        finally:
            if args.keep_temp:
                log(f"intermediates kept in {tmp}")
            else:
                shutil.rmtree(tmp, ignore_errors=True)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"ffmpeg failed (exit {exc.returncode})", file=sys.stderr)
        return 1

    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"done: {out_path}  ({size_mb:.0f} MB, {total / 60:.1f} min)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
