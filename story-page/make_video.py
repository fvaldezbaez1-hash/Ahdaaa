#!/usr/bin/env python3
"""Turn a story text file into a narrated vertical video for TikTok, Reels and Shorts.

    python3 make_video.py stories/01-voicemail.txt

writes videos/01-voicemail.mp4 (1080x1920, 30 fps, H.264 + AAC, -14 LUFS).

Story file format (everything above the --- line is optional):

    title: The Voicemail
    hook: I got a voicemail from my own phone number.
    voice: am_michael
    speed: 0.97
    tint: 0.55, 0.72, 1.0
    glow: 0.78, 0.22
    flicker: 0.4
    seed: 11
    ---
    The story. Blank lines separate paragraphs.

title is a small label at the top, hook a big banner for the first seconds
(also the cover frame), voice a Kokoro voice name, tint the background colour
(r, g, b from 0 to 1), glow where the light source sits (x, y from 0 to 1),
flicker how often the light flickers (0 to 1), seed changes the fog and sound.

Needs: ffmpeg, and `pip install kokoro-onnx soundfile numpy`.
The Kokoro voice model (~350 MB, Apache-2.0, free for commercial use) is
downloaded to ~/.cache/story-page on first run.
"""
import argparse
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

W, H = 1080, 1920          # output size
BW, BH = 540, 960          # background render size (ffmpeg upscales it)
FPS = 30
SR = 24000                 # Kokoro sample rate

MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
MODEL_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")

CAPTION_Y = 990            # caption centre line, clear of the app buttons
CAPTION_LEAD = 0.2         # show each word this much before it is heard
ACCENT = "&H00D4FF&"       # active word colour (#FFD400) in ASS BGR order


# --------------------------------------------------------------------------- input

def parse_story(path):
    raw = Path(path).read_text(encoding="utf-8").replace("\r\n", "\n")
    head, sep, body = raw.partition("\n---\n")
    if not sep:
        head, body = "", raw
    meta = {}
    for line in head.splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    if not paras:
        sys.exit(f"{path}: no story text found")
    return meta, paras


def floats(s, n, default):
    try:
        v = [float(x) for x in s.split(",")]
        return v if len(v) == n else default
    except (AttributeError, ValueError):
        return default


def split_sentences(para):
    parts = re.split(r'(?:(?<=[.!?])|(?<=[.!?]["”]))\s+', para)
    return [p for p in parts if p.strip()]


def tts_text(s):
    return re.sub(r'["“”]', "", s).replace("’", "'").strip()


# --------------------------------------------------------------------------- voice

def ensure_models():
    d = Path(os.environ.get("STORY_MODELS", Path.home() / ".cache" / "story-page"))
    d.mkdir(parents=True, exist_ok=True)
    for f in MODEL_FILES:
        p = d / f
        if not p.exists():
            print(f"Downloading voice model {f} (one time only)...", flush=True)
            tmp = p.with_name(p.name + ".part")
            subprocess.run(["curl", "-fL", "--retry", "3", "-o", str(tmp), MODEL_URL + f], check=True)
            tmp.rename(p)
    return d / MODEL_FILES[0], d / MODEL_FILES[1]


def trim(a, thr=0.004):
    """Cut the silence around a sentence, keeping soft endings like a final "n"."""
    idx = np.flatnonzero(np.abs(a) > thr)
    if not len(idx):
        return a
    return a[max(0, idx[0] - int(0.03 * SR)): min(len(a), idx[-1] + int(0.12 * SR))]


def syllables(word):
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 1
    n = len(re.findall(r"[aeiouy]+", w))
    if n > 1 and w.endswith("e") and not w.endswith(("le", "ee", "ye")):
        n -= 1
    return max(1, n)


def silent_gaps(a, min_len=0.13):
    hop = int(0.01 * SR)
    n = len(a) // hop
    if n < 3:
        return []
    rms = np.sqrt(np.mean(a[: n * hop].reshape(n, hop) ** 2, axis=1))
    quiet = rms < max(0.006, 0.08 * np.percentile(rms, 90))
    gaps, i = [], 0
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            if i > 0 and j < n and (j - i) * hop / SR >= min_len:
                gaps.append((i * hop / SR, j * hop / SR))
            i = j
        else:
            i += 1
    return gaps


def time_words(words, a):
    """Estimate when each word is spoken inside one sentence of audio.

    Pauses in the audio are matched to the punctuation in the sentence, and the
    words between two pauses share that stretch of time by syllable count.
    """
    dur = len(a) / SR
    breaks = [i for i, w in enumerate(words[:-1]) if re.search(r"[,.;:!?]['\"”]?$", w)]
    bonus = set(breaks)
    weight = [syllables(w) + 0.4 + (1.5 if i in bonus else 0) for i, w in enumerate(words)]
    total = sum(weight)
    expect = [dur * sum(weight[: b + 1]) / total for b in breaks]   # rough time of each punctuation pause
    gaps = silent_gaps(a)

    # Pair punctuation with real pauses in order, each to the pause nearest where it
    # should fall (a small dynamic program); a pause with no punctuation is ignored.
    miss = 0.4
    nb, ng = len(breaks), len(gaps)
    cost = [[0.0] * (ng + 1) for _ in range(nb + 1)]
    for i in range(1, nb + 1):
        cost[i][0] = i * miss
    for i in range(1, nb + 1):
        for j in range(1, ng + 1):
            mid = (gaps[j - 1][0] + gaps[j - 1][1]) / 2
            cost[i][j] = min(cost[i - 1][j] + miss, cost[i][j - 1],
                             cost[i - 1][j - 1] + abs(expect[i - 1] - mid))
    pairs, i, j = [], nb, ng
    while i > 0 and j > 0:
        mid = (gaps[j - 1][0] + gaps[j - 1][1]) / 2
        if abs(cost[i][j] - (cost[i - 1][j - 1] + abs(expect[i - 1] - mid))) < 1e-9:
            pairs.append((breaks[i - 1], gaps[j - 1]))
            i, j = i - 1, j - 1
        elif abs(cost[i][j] - cost[i][j - 1]) < 1e-9:
            j -= 1
        else:
            i -= 1
    spans, lo, t0 = [], 0, 0.0
    for b, g in reversed(pairs):
        spans.append((lo, b + 1, t0, g[0]))
        lo, t0 = b + 1, g[1]
        bonus.discard(b)
    spans.append((lo, len(words), t0, dur))
    out = []
    for lo, hi, t0, t1 in spans:
        wts = [syllables(words[i]) + 0.4 + (1.5 if i in bonus else 0) for i in range(lo, hi)]
        tot, t = sum(wts) or 1, t0
        for i, wt in zip(range(lo, hi), wts):
            d = (t1 - t0) * wt / tot
            out.append((words[i], t, t + d))
            t += d
    return out


def narrate(paras, voice, speed, lead):
    from kokoro_onnx import Kokoro

    model, voices = ensure_models()
    kokoro = Kokoro(str(model), str(voices))
    lang = "en-gb" if voice.startswith("b") else "en-us"
    parts, words, t = [np.zeros(int(lead * SR), np.float32)], [], lead
    sentence_ends = []
    for pi, para in enumerate(paras):
        sents = split_sentences(para)
        for si, s in enumerate(sents):
            text = tts_text(s)
            a, sr = kokoro.create(text, voice=voice, speed=speed, lang=lang)
            assert sr == SR, sr
            a = trim(np.asarray(a, np.float32))
            for w, s0, s1 in time_words(text.split(), a):
                words.append({"raw": w, "s": max(0.0, t + s0 - CAPTION_LEAD),
                              "e": max(0.0, t + s1 - CAPTION_LEAD), "end": False})
            words[-1]["end"] = True
            parts.append(a)
            t += len(a) / SR
            sentence_ends.append(t)
            last = pi == len(paras) - 1 and si == len(sents) - 1
            if not last:
                pause = 0.6 if si == len(sents) - 1 else 0.3
                parts.append(np.zeros(int(pause * SR), np.float32))
                t += pause
        print(f"  narrated paragraph {pi + 1}/{len(paras)}", flush=True)
    return np.concatenate(parts), words, sentence_ends


# --------------------------------------------------------------------------- sound bed

def band_noise(n, rng, lo, hi):
    f = np.fft.rfftfreq(n, 1 / SR)
    spec = np.fft.rfft(rng.standard_normal(n))
    shape = (f > lo) * np.exp(-np.maximum(f - lo, 0) / hi) / np.sqrt(np.maximum(f, 1))
    x = np.fft.irfft(spec * shape, n)
    return x / (np.std(x) + 1e-9)


def sound_bed(n, seed):
    """Dark ambient drone + wind, pitched high enough to be heard on phone speakers."""
    rng = np.random.default_rng(seed)
    t = np.arange(n) / SR
    root = 110 * 2 ** (rng.integers(-2, 3) / 12)
    drone = (np.sin(2 * np.pi * root * t)
             + 0.8 * np.sin(2 * np.pi * root * 1.006 * t + 1.3)
             + 0.45 * np.sin(2 * np.pi * root * 1.5 * t + 0.4)
             + 0.3 * np.sin(2 * np.pi * root * 2.01 * t + 2.2)
             + 0.15 * np.sin(2 * np.pi * root * 2.997 * t))
    drone = np.tanh(1.5 * drone) * (0.65 + 0.35 * np.sin(2 * np.pi * t / 11 + rng.random() * 6))
    wind = band_noise(n, rng, 120, 900) * (0.4 + 0.6 * np.sin(2 * np.pi * t / 17 + rng.random() * 6) ** 2)
    bed = drone / (np.std(drone) + 1e-9) * 0.75 + wind * 0.55
    return bed / (np.std(bed) + 1e-9)


def hit(n_total, seed):
    """Low cinematic hit for the opening frame."""
    rng = np.random.default_rng(seed + 1)
    n = min(n_total, int(3 * SR))
    t = np.arange(n) / SR
    f = 45 + 110 * np.exp(-t * 4)
    body = np.tanh(2.5 * np.sin(2 * np.pi * np.cumsum(f) / SR)) * np.exp(-t * 1.6) * (1 - np.exp(-t * 300))
    crack = band_noise(n, rng, 150, 2500) * np.exp(-t * 9) * 0.35
    out = np.zeros(n_total, np.float32)
    out[:n] = body + crack
    return out


def mix_audio(voice, total, seed):
    n = int(total * SR)
    v = np.zeros(n, np.float32)
    v[: len(voice)] = voice[:n]
    speech = v[np.abs(v) > 0.01]
    v_rms = float(np.sqrt(np.mean(speech ** 2))) if len(speech) else 0.1
    bed = sound_bed(n, seed) * v_rms * 0.16
    fade = np.ones(n)
    k_in, k_out = int(1.5 * SR), int(2.0 * SR)
    fade[:k_in] = np.linspace(0, 1, k_in)
    fade[-k_out:] = np.linspace(1, 0, k_out)
    h = hit(n, seed)
    mix = v + bed * fade + h * (np.max(np.abs(v)) * 0.55 / (np.max(np.abs(h)) + 1e-9))
    return (mix / (np.max(np.abs(mix)) + 1e-9) * 0.9).astype(np.float32)


# --------------------------------------------------------------------------- captions

def ass_time(t):
    cs = max(0, int(round(t * 100)))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


def display(word):
    w = re.sub(r'["“”]', "", word).replace("’", "'")
    return w.rstrip(",.;:").upper()


def caption_groups(words, max_words=3, max_chars=14):
    groups, cur = [], []
    for w in words:
        if cur and len(" ".join(display(x["raw"]) for x in cur + [w])) > max_chars:
            groups.append(cur)
            cur = []
        cur.append(w)
        if len(cur) >= max_words or w["end"] or re.search(r"[,.;:!?]['\"”]?$", w["raw"]):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def build_ass(meta, words, hook_end, narration_end, total):
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Cap,Inter Black,90,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,1,0,1,7,4,5,120,120,0,1",
        "Style: Hook,Inter ExtraBold,66,&H00FFFFFF,&H00FFFFFF,&H100E0E78,&H100E0E78,0,0,0,0,100,100,0,0,3,22,0,8,120,120,0,1",
        "Style: Title,Inter SemiBold,40,&H40FFFFFF,&H40FFFFFF,&H80000000,&H00000000,0,0,0,0,100,100,6,0,1,2,0,8,120,120,0,1",
        "Style: End,Inter ExtraBold,60,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,0,0,1,5,3,5,140,140,0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def ev(start, end, style, text, layer=0):
        if round(end * 100) > round(start * 100):
            lines.append(f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}")

    hook = meta.get("hook")
    if hook:  # visible from frame 0 so it doubles as the cover image
        ev(0, hook_end, "Hook", r"{\an8\pos(540,300)\fad(0,350)}" + ass_escape(hook), 2)
    title = meta.get("title")
    if title:
        ev(hook_end + 0.2 if hook else 0, narration_end, "Title",
           r"{\an8\pos(540,250)\fad(500,300)}" + ass_escape(title.upper()), 1)

    groups = caption_groups(words)
    for gi, g in enumerate(groups):
        nxt = groups[gi + 1][0]["s"] if gi + 1 < len(groups) else None
        g_end = nxt if nxt is not None and nxt - g[-1]["e"] < 0.7 else g[-1]["e"] + 0.25
        for i, w in enumerate(g):
            start = g[0]["s"] if i == 0 else w["s"]
            end = g[i + 1]["s"] if i + 1 < len(g) else g_end
            text = " ".join(
                ("{\\c" + ACCENT + "}" + ass_escape(display(x["raw"])) + "{\\c&HFFFFFF&}")
                if j == i else ass_escape(display(x["raw"]))
                for j, x in enumerate(g))
            pop = r"\fscx82\fscy82\t(0,90,\fscx100\fscy100)" if i == 0 else ""
            ev(start, end, "Cap", "{\\an5\\pos(540," + str(CAPTION_Y) + ")" + pop + "}" + text, 3)

    ev(narration_end + 0.35, total, "End",
       r"{\an5\pos(540,960)\fad(400,0)}Follow for a new story\Nevery night", 3)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- picture

def periodic_noise(size, beta, rng):
    fy = np.fft.fftfreq(size)[:, None]
    fx = np.fft.fftfreq(size)[None, :]
    f = np.sqrt(fx ** 2 + fy ** 2)
    f[0, 0] = 1
    spec = np.fft.fft2(rng.standard_normal((size, size))) / f ** beta
    spec[0, 0] = 0
    x = np.real(np.fft.ifft2(spec))
    x = (x - x.min()) / (x.max() - x.min())
    return np.tile(x.astype(np.float32), (2, 2))  # tiled so any window can be sliced


def sample(tex, size, ox, oy):
    ix, iy = math.floor(ox), math.floor(oy)
    fx, fy = ox - ix, oy - iy
    ix, iy = ix % size, iy % size
    a = tex[iy: iy + BH + 1, ix: ix + BW + 1]
    return ((a[:-1, :-1] * (1 - fx) + a[:-1, 1:] * fx) * (1 - fy)
            + (a[1:, :-1] * (1 - fx) + a[1:, 1:] * fx) * fy)


def flicker_curve(n_frames, rate, rng):
    curve = np.ones(n_frames, np.float32)
    if rate <= 0:
        return curve
    events = [int(0.6 * FPS)] + list(rng.integers(int(2 * FPS), max(int(2 * FPS) + 1, n_frames - FPS),
                                                   size=int(rate * n_frames / FPS / 7)))
    for e in events:
        length = int(rng.integers(4, 12))
        curve[e: e + length] = rng.uniform(0.3, 0.85, size=len(curve[e: e + length]))
    return curve


def frames(meta, n_frames, seed):
    rng = np.random.default_rng(seed)
    tint = np.array(floats(meta.get("tint"), 3, [0.6, 0.75, 1.0]), np.float32)
    gx, gy = floats(meta.get("glow"), 2, [0.5, 0.2])
    size = 1024
    t1 = periodic_noise(size, 1.9, rng)
    t2 = periodic_noise(size, 1.5, rng)
    yy, xx = np.mgrid[0:BH, 0:BW].astype(np.float32)
    nx, ny = xx / BW, yy / BH
    dist = np.sqrt(((nx - gx) * BW / BH) ** 2 + (ny - gy) ** 2)
    glow = np.exp(-(dist / 0.34) ** 2)
    base = 0.045 + 0.035 * ny
    flick = flicker_curve(n_frames, float(meta.get("flicker", 0.4)), rng)

    n_p = 70
    p_xy = rng.random((n_p, 2)).astype(np.float32)
    p_v = (rng.random((n_p, 2)).astype(np.float32) - [0.5, 0.8]) * [0.0006, 0.0009]
    p_b = rng.uniform(0.15, 0.5, n_p).astype(np.float32)
    p_ph = rng.random(n_p) * 6.28

    grain = [rng.normal(0, 0.0045, (BH, BW)).astype(np.float32) for _ in range(6)]

    for f in range(n_frames):
        t = f / FPS
        fog = 0.6 * sample(t1, size, 0.45 * f, 0.15 * f) + 0.4 * sample(t2, size, 300 - 0.3 * f, 500 + 0.08 * f)
        fog = np.clip((fog - 0.36) * 2.2, 0, 1)
        fog = fog * fog * (3 - 2 * fog)
        breath = 0.85 + 0.15 * math.sin(2 * math.pi * t / 7)
        lum = base + (glow * 0.3 * breath + fog * (0.09 + 0.3 * glow)) * flick[f]

        pos = p_xy + p_v * f
        pos[:, 0] += 0.004 * np.sin(t * 0.7 + p_ph)
        pos %= 1.0
        px = (pos[:, 0] * (BW - 2)).astype(int)
        py = (pos[:, 1] * (BH - 2)).astype(int)
        b = p_b * (0.35 + glow[py, px]) * flick[f] * (0.6 + 0.4 * np.sin(t * 2 + p_ph))
        for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1)):
            np.add.at(lum, (py + dy, px + dx), b * (1.0 if dx == dy == 0 else 0.45))

        lum += grain[f % len(grain)]
        rgb = lum[..., None] * tint
        yield (np.clip(rgb, 0, 1) * 255).astype(np.uint8).tobytes()


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("story", help="story .txt file")
    ap.add_argument("-o", "--out", help="output .mp4 (default: videos/<story name>.mp4)")
    ap.add_argument("--limit", type=float, help="only render the first N seconds (for testing)")
    ap.add_argument("--voice", help="override the Kokoro voice, e.g. am_michael, am_onyx, bm_george, af_heart")
    args = ap.parse_args()

    meta, paras = parse_story(args.story)
    here = Path(__file__).resolve().parent
    out = Path(args.out) if args.out else here / "videos" / (Path(args.story).stem + ".mp4")
    out.parent.mkdir(parents=True, exist_ok=True)
    voice = args.voice or meta.get("voice", "am_michael")
    speed = float(meta.get("speed", 0.97))
    seed = int(meta.get("seed", 7))

    print(f"Narrating {args.story} with voice {voice}...", flush=True)
    lead = 0.7
    voice_audio, words, sentence_ends = narrate(paras, voice, speed, lead)
    narration_end = len(voice_audio) / SR
    total = narration_end + 2.8
    hook_end = min(5.0, max(3.5, sentence_ends[0] + 0.2))

    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "mix.wav"
        ass = Path(tmp) / "captions.ass"
        sf.write(wav, mix_audio(voice_audio, total, seed), SR)
        ass.write_text(build_ass(meta, words, hook_end, narration_end, total), encoding="utf-8")

        n_frames = math.ceil((min(total, args.limit) if args.limit else total) * FPS)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{BW}x{BH}", "-r", str(FPS), "-i", "-",
            "-i", str(wav),
            "-filter_complex",
            f"[0:v]scale={W}:{H}:flags=bicubic,vignette=angle=0.6,"
            f"ass=filename={ass}[v];"
            "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]",
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-maxrate", "7M", "-bufsize", "14M",
            "-pix_fmt", "yuv420p", "-profile:v", "high",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-shortest", str(out),
        ]
        print(f"Rendering {n_frames} frames ({total:.1f} s)...", flush=True)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        step = max(1, n_frames // 10)
        try:
            for i, frame in enumerate(frames(meta, n_frames, seed)):
                proc.stdin.write(frame)
                if i % step == 0:
                    print(f"  {100 * i // n_frames}%", flush=True)
        finally:
            proc.stdin.close()
        if proc.wait() != 0:
            sys.exit("ffmpeg failed")
    print(f"Done: {out} ({n_frames / FPS:.1f} s, {out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
