# ambience.py

Builds long-form looping ambience videos and audio: several scenes that dissolve
into each other, over a stack of audio layers, rendered to whatever length you ask for.

Needs `ffmpeg` and `ffprobe` on PATH. No Python packages to install.

```bash
python ambience.py cozy-cat.json                 # render what the config says
python ambience.py cozy-cat.json --preview 60    # 60s check before committing
python ambience.py cozy-cat.json --duration 3h   # override the length
python ambience.py --init myproject.json         # write a starter config
```

Paths inside a config are relative to the config file. `--output` overrides the
destination; `--keep-temp` leaves the intermediate files around if you want to inspect them.

Durations accept `90`, `"90s"`, `"5m"`, `"1h30m"` or `"01:30:00"` anywhere.

## Steps

**1. Open a terminal here.**

```powershell
cd C:\Users\welcome\Downloads\ambience
```

**2. Make a config for your project.** Copy an existing one rather than starting blank:

```powershell
copy cozy-cat.json rainy-night.json
```

Or generate a fresh template with every option filled in:

```powershell
python ambience.py --init rainy-night.json
```

**3. Edit it.** Point it at your files. Paths are relative to the config file, so media
sitting one folder up is `"../yourfile.mp4"`. Absolute paths work too.

```json
{
  "output": "../rainy-night-2h.mp4",
  "duration": "2h",
  "video": {
    "scenes": [
      { "path": "../window-rain.mp4", "hold": "40m" },
      { "path": "../fireplace.mp4",   "hold": "40m" },
      { "path": "../desk-lamp.mp4",   "hold": "40m" }
    ]
  },
  "audio": {
    "layers": [
      { "path": "../lofi-loop.mp3", "type": "bed", "volume": 1.0 },
      { "path": "../thunder.mp3", "type": "periodic", "volume": 0.25,
        "gaps": [90, 140, 70, 200], "fade": 2 }
    ]
  }
}
```

Drop `hold` entirely and the scenes just split the duration evenly, which is usually
what you want.

**4. Preview before committing.**

```powershell
python ambience.py rainy-night.json --preview 90
```

Do this every time. It takes seconds, and it is where you catch a layer that is too loud
or a scene that loops badly. Adjust `volume` and re-run until it sounds right.

A preview only covers the opening, so it will not reach a later scene's transition. To
check one, temporarily shorten the holds (`"hold": "20s"`) and preview a couple of minutes.

**5. Render.**

```powershell
python ambience.py rainy-night.json
```

Progress prints as it goes. An hour-long piece takes about two minutes.

### Overrides

```powershell
python ambience.py rainy-night.json --duration 3h
python ambience.py rainy-night.json --output ..\shorter-cut.mp4
python ambience.py rainy-night.json --keep-temp        # inspect intermediates
```

None of these touch the config, so you can spin several lengths off one file.

## Config

```json
{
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
      { "path": "forest.mp4", "loop": "xfade", "overlap": 1.0, "hold": "20m" },
      { "path": "rain.mp4",   "loop": "pingpong" }
    ]
  },

  "audio": {
    "bitrate": "192k",
    "fade_in": 4,
    "fade_out": 4,
    "limit": 0.95,
    "layers": [
      { "path": "music.mp3", "type": "bed", "volume": 1.0, "overlap": 2.0 },
      { "path": "birds.mp3", "type": "periodic", "volume": 0.3, "gaps": [37, 53, 29, 61] },
      { "path": "cafe.mp3",  "type": "periodic", "volume": 0.2, "every": "5m",
        "fade": 4, "start_offset": 60 }
    ]
  }
}
```

Both sections are optional. Scenes only, and you get a silent video; layers only with an
`.mp3`/`.m4a`/`.wav`/`.flac` output, and you get audio alone.

### Scenes

| Key | Meaning |
| --- | --- |
| `path` | The clip. Any resolution or frame rate — everything is normalised to the first scene's. |
| `loop` | How the clip is made to repeat: `xfade` (default), `pingpong`, `cut`. |
| `overlap` | For `xfade`, how long the dissolve is. Default 1s. |
| `hold` | How long this scene stays on screen per cycle. Omit and the scenes split the time evenly. |

**Loop modes.** `xfade` folds the clip's tail back over its own opening, so it repeats
with no visible cut — the right default for almost anything. `pingpong` plays forward
then backward, which is perfectly seamless but wrong for anything with directional
motion (falling rain, rising smoke, walking) since half the time it runs backward.
`cut` just repeats the clip as-is; only use it if the clip already loops cleanly.

Any scene audio is dropped. The audio layers are the whole soundtrack.

### Audio layers

A **bed** plays continuously for the entire duration. Its tail is crossfaded back over
its head (`overlap`, default 2s) so the loop point is inaudible. Use one for your main
track; more than one is fine if you want to stack them.

A **periodic** layer plays its clip briefly, then goes silent, then plays again. Set
either `every` (a fixed gap) or `gaps` (a list that cycles). Prefer `gaps` — a handful
of different intervals stops the layer sounding metronomic, which is the thing that
makes a long ambience track tiring. `fade` softens the clip's own in/out; use a long
one (3-5s) for atmospheres that should drift in, a very short one (0.05s) for sharp
accents like a single bird call. `start_offset` shifts the whole layer so several
periodic layers don't all fire at once.

Levels are `volume` (linear, 1.0 = unchanged) or `gain_db` if you'd rather think in
decibels. A bed at `1.0` with accents at `0.2`-`0.3` is a good starting point; the
master limiter catches anything that would clip.

## How long it takes

Encoding happens once, on the short loop units and the dissolves. The finished cycle is
then stream-copied to fill the duration, so length is nearly free — a 6-hour render
costs about the same as a 6-minute one. Expect a couple of minutes for a 1-hour piece.

The one exception is `fade_from_black` / `fade_to_black`. Those touch every frame, so
they force a full re-encode and turn a 2-minute job into a long one. Leave them at 0
unless you want them; the audio fades in and out regardless.

## Two things worth knowing

**Output length overshoots by a frame or two.** Stream-copied video can only be cut on a
whole frame, so a 1-hour render lands around 3600.08s. The audio track is exact and its
fade-out has already finished, so the extra is silent tail.

**File size scales with quality, not cleverness.** At 540p, `crf 24` runs roughly 1 GB
per hour. `crf 26` is about 30% smaller and hard to tell apart on illustrated or
animated material. Raise the CRF number to shrink, lower it for more detail.

## If something goes wrong

Errors come out in plain language: a missing file, a bad loop mode, a gap shorter than
the clip it is spacing. Two you may actually hit:

**`gap 30s must be longer than the clip itself (45.2s)`** — a periodic layer's `every`
or `gaps` has to exceed the clip's own length, or the clip would overlap itself. Raise
the gap, or make that layer a `bed` instead.

**Output much bigger than expected** — raise `crf` in the video block. 24 is the default;
26 is roughly 30% smaller and near-indistinguishable on animated material.
