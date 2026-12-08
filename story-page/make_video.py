#!/usr/bin/env python3
"""Turn a story text file into a narrated, illustrated vertical video for TikTok, Reels and Shorts.

    python3 make_video.py stories/01-voicemail.txt

writes videos/01-voicemail.mp4 (1080x1920, 30 fps, H.264 + AAC) and keeps the
pictures it made in images/01-voicemail/, so a second run only redraws the
scenes whose description changed.

Story file format:

    title: The Voicemail
    hook: I got a voicemail from my own phone number.
    me: a man in his late twenties with short dark hair, wearing a grey hoodie
    style: cinematic horror film still, cold blue moonlight, 35mm film grain
    voice: am_michael
    speed: 0.97
    seed: 11
    ---
    > {me} sitting on his bed at night, staring at his glowing phone [in]
    At three twelve in the morning, I got a voicemail from my own phone number.

    > close-up of a phone pressed to an ear in total darkness [in, shake]
    The message was forty seconds of slow breathing.

Every line starting with > is a scene: a description of the picture shown
while the lines below it are read. Blank lines separate paragraphs (a longer
pause). {name} in a scene is replaced by the header line of that name, which
keeps a character looking the same from picture to picture. style is added to
every picture. hook is a big banner on the first frame (the cover image).

Tags in [ ] after a scene: in, out, left, right, up, down (camera move; by
default it varies), flicker (the light flickers), shake (camera jolt at the
start), flash (hard cut with a white flash and a low hit sound, for the scare),
seed=N (try a different picture for that scene).

Needs ffmpeg and: pip install kokoro-onnx soundfile numpy torch diffusers transformers accelerate
On first run it downloads the Kokoro voice (~350 MB, Apache-2.0) and the
Stable Diffusion XL + SDXL-Lightning picture models (~7 GB, CreativeML
OpenRAIL++-M: commercial use allowed). Both run on the CPU.
"""
import argparse
import bisect
import hashlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import soundfile as sf
from PIL import Image, ImageFilter

W, H = 1080, 1920          # output size
FPS = 30
SR = 24000                 # Kokoro sample rate
IMG_W, IMG_H = 768, 1344   # SDXL picture size (9:16-ish bucket)

VOICE_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
VOICE_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")
SDXL_REPO = "stabilityai/stable-diffusion-xl-base-1.0"
SDXL_FILES = ["model_index.json", "scheduler/*", "tokenizer/*", "tokenizer_2/*", "unet/config.json",
              "text_encoder/config.json", "text_encoder/model.fp16.safetensors",
              "text_encoder_2/config.json", "text_encoder_2/model.fp16.safetensors",
              "vae/config.json", "vae/diffusion_pytorch_model.fp16.safetensors"]
LIGHTNING_REPO, LIGHTNING_FILE = "ByteDance/SDXL-Lightning", "sdxl_lightning_4step_unet.safetensors"
DEFAULT_STYLE = "cinematic horror film still, dark moody lighting, dramatic shadows, 35mm film grain, photorealistic"

CAPTION_Y = 1150           # caption centre line, clear of the app buttons
CAPTION_LEAD = 0.2         # show each word this much before it is heard
ACCENT = "&H00D4FF&"       # active word colour (#FFD400) in ASS BGR order
FADE = 0.45                # crossfade between pictures, seconds
CUT_EARLY = 0.15           # change picture this long before the scene's first word
ZOOM_MIN, ZOOM_MAX = 1.03, 1.16
MOVES = ("in", "out", "left", "right", "up", "down")
DEFAULT_MOVES = ("in", "left", "out", "right", "in", "down")


# --------------------------------------------------------------------------- input

def split_sentences(para):
    parts = re.split(r'(?:(?<=[.!?])|(?<=[.!?]["”]))\s+', para)
    return [p for p in parts if p.strip()]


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

    scenes, sentences, buf = [], [], []

    def flush(para_end):
        text = re.sub(r"\s+", " ", " ".join(buf)).strip()
        buf.clear()
        if text:
            if not scenes:
                sys.exit(f"{path}: start the story with a scene line (> what the picture shows)")
            for s in split_sentences(text):
                sentences.append({"text": s, "scene": len(scenes) - 1, "para_end": False})
        if para_end and sentences:
            sentences[-1]["para_end"] = True

    for line in body.splitlines():
        s = line.strip()
        if not s:
            flush(True)
        elif s.startswith(">"):
            flush(False)
            m = re.match(r"^>\s*(.*?)\s*(?:\[([^\]]*)\])?$", s)
            tags = [t.strip().lower() for t in (m.group(2) or "").split(",") if t.strip()]
            scenes.append({"prompt": m.group(1), "tags": tags})
        elif not s.startswith("#"):
            buf.append(s)
    flush(True)

    if not sentences:
        sys.exit(f"{path}: no story text found")
    used = {s["scene"] for s in sentences}
    for i in range(len(scenes)):
        if i not in used:
            sys.exit(f"{path}: scene {i + 1} ({scenes[i]['prompt'][:40]}...) has no text under it")
    for i, sc in enumerate(scenes):
        moves = [t for t in sc["tags"] if t in MOVES]
        sc["move"] = moves[0] if moves else DEFAULT_MOVES[i % len(DEFAULT_MOVES)]
        seeds = [t for t in sc["tags"] if t.startswith("seed=")]
        sc["seed"] = int(seeds[0][5:]) if seeds else None
    return meta, scenes, sentences


def tts_text(s):
    return re.sub(r'["“”]', "", s).replace("’", "'").strip()


# --------------------------------------------------------------------------- voice

def voice_models():
    d = Path(os.environ.get("STORY_MODELS", Path.home() / ".cache" / "story-page"))
    d.mkdir(parents=True, exist_ok=True)
    for f in VOICE_FILES:
        p = d / f
        if not p.exists():
            print(f"Downloading voice model {f} (one time only)...", flush=True)
            tmp = p.with_name(p.name + ".part")
            subprocess.run(["curl", "-fL", "--retry", "3", "-o", str(tmp), VOICE_URL + f], check=True)
            tmp.rename(p)
    return d / VOICE_FILES[0], d / VOICE_FILES[1]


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


def narrate(sentences, voice, speed, lead):
    """Speak every sentence; record when each word and each sentence starts."""
    from kokoro_onnx import Kokoro

    model, voices = voice_models()
    kokoro = Kokoro(str(model), str(voices))
    lang = "en-gb" if voice.startswith("b") else "en-us"
    parts, words, t = [np.zeros(int(lead * SR), np.float32)], [], lead
    for k, sent in enumerate(sentences):
        text = tts_text(sent["text"])
        a, sr = kokoro.create(text, voice=voice, speed=speed, lang=lang)
        assert sr == SR, sr
        a = trim(np.asarray(a, np.float32))
        sent["start"] = t
        for w, s0, s1 in time_words(text.split(), a):
            words.append({"raw": w, "s": max(0.0, t + s0 - CAPTION_LEAD),
                          "e": max(0.0, t + s1 - CAPTION_LEAD), "end": False})
        words[-1]["end"] = True
        parts.append(a)
        t += len(a) / SR
        sent["end"] = t
        if k + 1 < len(sentences):
            pause = 0.6 if sent["para_end"] else 0.3
            parts.append(np.zeros(int(pause * SR), np.float32))
            t += pause
        if k % 5 == 4:
            print(f"  narrated {k + 1}/{len(sentences)} sentences", flush=True)
    return np.concatenate(parts), words


# --------------------------------------------------------------------------- pictures

def scene_prompt(meta, scene):
    p = re.sub(r"\{(\w+)\}", lambda m: meta.get(m.group(1).lower(), m.group(1)), scene["prompt"])
    return f"{p}, {meta.get('style', DEFAULT_STYLE)}"


def load_picture_model():
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    import torch
    from diffusers import EulerDiscreteScheduler, StableDiffusionXLPipeline, UNet2DConditionModel
    from huggingface_hub import hf_hub_download, snapshot_download
    from safetensors.torch import load_file

    try:
        base = snapshot_download(SDXL_REPO, allow_patterns=SDXL_FILES, local_files_only=True)
        unet_file = hf_hub_download(LIGHTNING_REPO, LIGHTNING_FILE, local_files_only=True)
    except Exception:
        print("Downloading the picture model (~7 GB, one time only)...", flush=True)
        base = snapshot_download(SDXL_REPO, allow_patterns=SDXL_FILES)
        unet_file = hf_hub_download(LIGHTNING_REPO, LIGHTNING_FILE)
    unet = UNet2DConditionModel.from_config(UNet2DConditionModel.load_config(base, subfolder="unet"))
    unet.load_state_dict(load_file(unet_file))
    unet.to(torch.bfloat16)
    pipe = StableDiffusionXLPipeline.from_pretrained(base, unet=unet, variant="fp16", torch_dtype=torch.bfloat16)
    pipe.scheduler = EulerDiscreteScheduler.from_config(pipe.scheduler.config, timestep_spacing="trailing")
    pipe.set_progress_bar_config(disable=True)
    return pipe


def make_pictures(meta, scenes, folder, base_seed):
    """Draw one picture per scene, reusing pictures whose description hasn't changed."""
    folder.mkdir(parents=True, exist_ok=True)
    todo = []
    for i, sc in enumerate(scenes):
        prompt = scene_prompt(meta, sc)
        # The seed comes from the description, not the scene's position, so adding or
        # removing a scene doesn't redraw the pictures around it.
        seed = sc["seed"] if sc["seed"] is not None else (
            base_seed * 1000 + int(hashlib.sha1(prompt.encode()).hexdigest()[:6], 16) % 1000)
        key = hashlib.sha1(f"{prompt}|{seed}|{IMG_W}x{IMG_H}".encode()).hexdigest()[:8]
        sc["image"] = folder / f"{i + 1:02d}-{key}.jpg"
        moved = [f for f in folder.glob(f"*-{key}.jpg") if f != sc["image"]]
        if moved and not sc["image"].exists():
            shutil.copyfile(moved[0], sc["image"])
        if not sc["image"].exists():
            todo.append((sc, prompt, seed))
    keep = {sc["image"] for sc in scenes}
    for f in folder.glob("*.jpg"):
        if f not in keep:
            f.unlink()
    if not todo:
        return
    import torch

    print(f"Drawing {len(todo)} pictures (about 30 s each)...", flush=True)
    pipe = load_picture_model()
    for n, (sc, prompt, seed) in enumerate(todo):
        with torch.inference_mode():
            img = pipe(prompt, num_inference_steps=4, guidance_scale=0, width=IMG_W, height=IMG_H,
                       generator=torch.Generator().manual_seed(seed)).images[0]
        img.save(sc["image"], quality=93)
        print(f"  picture {n + 1}/{len(todo)}: {sc['image'].name}", flush=True)
    del pipe


# --------------------------------------------------------------------------- sound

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


def hit_sound(seed):
    """Low cinematic hit, used on the first frame and on flash scenes."""
    rng = np.random.default_rng(seed + 1)
    n = int(3 * SR)
    t = np.arange(n) / SR
    f = 45 + 110 * np.exp(-t * 4)
    body = np.tanh(2.5 * np.sin(2 * np.pi * np.cumsum(f) / SR)) * np.exp(-t * 1.6) * (1 - np.exp(-t * 300))
    crack = band_noise(n, rng, 150, 2500) * np.exp(-t * 9) * 0.35
    h = body + crack
    return (h / (np.max(np.abs(h)) + 1e-9)).astype(np.float32)


def mix_audio(voice, total, seed, hits):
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
    mix = v + bed * fade
    h, peak = hit_sound(seed), float(np.max(np.abs(v)))
    for t0 in hits:
        i = int(t0 * SR)
        k = min(len(h), n - i)
        if k > 0:
            mix[i: i + k] += h[:k] * peak * 0.55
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
        "Style: Cap,Inter Black,90,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,1,0,1,8,5,5,120,120,0,1",
        "Style: Hook,Inter ExtraBold,66,&H00FFFFFF,&H00FFFFFF,&H100E0E78,&H100E0E78,0,0,0,0,100,100,0,0,3,22,0,8,120,120,0,1",
        "Style: End,Inter ExtraBold,64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,0,0,1,5,3,5,140,140,0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def ev(start, end, style, text, layer=0):
        if round(end * 100) > round(start * 100):
            lines.append(f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}")

    hook = meta.get("hook")
    if hook:  # visible from frame 0 so it doubles as the cover image
        ev(0, hook_end, "Hook", r"{\an8\pos(540,300)\fad(0,350)}" + ass_escape(hook), 2)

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


# --------------------------------------------------------------------------- animation

def plan_lighting(scenes, bounds, n_frames, narration_end, seed):
    """Brightness of every frame: flicker on flicker scenes, fade down for the end card."""
    rng = np.random.default_rng(seed)
    light = np.ones(n_frames, np.float32)
    for i, sc in enumerate(scenes):
        if "flicker" not in sc["tags"]:
            continue
        t0, t1 = bounds[i], bounds[i + 1]
        events = [t0 + 0.25] + list(rng.uniform(t0 + 1.2, max(t0 + 1.3, t1 - 0.6), size=int((t1 - t0) / 2.8)))
        for e in events:
            f0 = int(e * FPS)
            for k in range(int(rng.integers(3, 9))):
                if 0 <= f0 + k < n_frames:
                    light[f0 + k] = rng.choice([rng.uniform(0.15, 0.45), rng.uniform(0.6, 0.9)])
    t = np.arange(n_frames) / FPS
    light *= 1 - 0.68 * np.clip((t - narration_end - 0.25) / 0.6, 0, 1)
    return light


_P = {}   # render state for worker processes


def _init_worker(plan):
    _P.update(plan)
    pics = []
    for path in plan["images"]:
        im = Image.open(path).convert("RGB")
        s = max(W / im.width, H / im.height) * ZOOM_MAX
        im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
        pics.append(im.filter(ImageFilter.UnsharpMask(radius=2, percent=55, threshold=2)))
    _P["pics"] = pics
    _P["white"] = Image.new("RGB", (W, H), (255, 255, 255))


def _view(i, t):
    """Scene i's picture at time t: slow zoom or pan, a little handheld drift, and a jolt on shake scenes."""
    im, sc, b = _P["pics"][i], _P["scenes"][i], _P["bounds"]
    t0, t1 = b[i] - FADE / 2, b[i + 1] + FADE / 2
    p = min(1.0, max(0.0, (t - t0) / max(0.1, t1 - t0)))
    e = 0.7 * p + 0.3 * p * p * (3 - 2 * p)
    move = sc["move"]
    z = {"in": ZOOM_MIN + (ZOOM_MAX - ZOOM_MIN) * e,
         "out": ZOOM_MAX - (ZOOM_MAX - ZOOM_MIN) * e}.get(move, ZOOM_MAX)
    bw, bh = W * ZOOM_MAX / z, H * ZOOM_MAX / z
    rx, ry = im.width - bw, im.height - bh
    fx, fy = {"left": (0.92 - 0.84 * e, 0.5), "right": (0.08 + 0.84 * e, 0.5),
              "up": (0.5, 0.92 - 0.84 * e), "down": (0.5, 0.08 + 0.84 * e)}.get(move, (0.5, 0.5))
    jx = 3.0 * math.sin(t * 0.83 + i * 1.7) + 2.0 * math.sin(t * 1.9 + i)
    jy = 3.0 * math.sin(t * 0.71 + i * 2.3) + 2.0 * math.sin(t * 1.6 + 2 * i)
    if "shake" in sc["tags"] and 0 <= t - b[i] < 1.1:
        amp = 22 * (1 - (t - b[i]) / 1.1) ** 2
        jx += amp * math.sin(t * 71 + i)
        jy += amp * math.sin(t * 59 + 3 * i)
    x0 = min(max(rx * fx + jx, 0), rx)
    y0 = min(max(ry * fy + jy, 0), ry)
    return im.transform((W, H), Image.Transform.EXTENT, (x0, y0, x0 + bw, y0 + bh), Image.BICUBIC)


def _frame(f):
    t = f / FPS
    b, scenes = _P["bounds"], _P["scenes"]
    n = len(scenes)
    i = min(max(bisect.bisect_right(b, t) - 1, 0), n - 1)
    img = _view(i, t)
    flash_in = "flash" in scenes[i]["tags"]
    if i > 0 and t < b[i] + FADE / 2 and not flash_in:
        img = Image.blend(_view(i - 1, t), img, 0.5 + (t - b[i]) / FADE)
    elif i + 1 < n and t >= b[i + 1] - FADE / 2 and "flash" not in scenes[i + 1]["tags"]:
        img = Image.blend(img, _view(i + 1, t), (t - (b[i + 1] - FADE / 2)) / FADE)
    if flash_in and i > 0 and t - b[i] < 0.35:
        img = Image.blend(img, _P["white"], 0.85 * (1 - (t - b[i]) / 0.35))
    m = round(float(_P["light"][f]), 2)
    if m != 1.0:
        img = img.point([min(255, int(v * m)) for v in range(256)] * 3)
    return img.tobytes()


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("story", help="story .txt file")
    ap.add_argument("-o", "--out", help="output .mp4 (default: videos/<story name>.mp4)")
    ap.add_argument("--voice", help="override the Kokoro voice, e.g. am_michael, am_onyx, bm_george, af_heart")
    ap.add_argument("--pictures-only", action="store_true", help="only draw the pictures, to check them")
    ap.add_argument("--limit", type=float, help="only render the first N seconds (for testing)")
    args = ap.parse_args()

    meta, scenes, sentences = parse_story(args.story)
    here = Path(__file__).resolve().parent
    name = Path(args.story).stem
    out = Path(args.out) if args.out else here / "videos" / (name + ".mp4")
    seed = int(meta.get("seed", 7))

    make_pictures(meta, scenes, here / "images" / name, seed)
    if args.pictures_only:
        print(f"Pictures are in {here / 'images' / name}")
        return

    voice = args.voice or meta.get("voice", "am_michael")
    print(f"Narrating {len(sentences)} sentences with voice {voice}...", flush=True)
    voice_audio, words = narrate(sentences, voice, float(meta.get("speed", 0.97)), lead=0.7)
    narration_end = len(voice_audio) / SR
    total = narration_end + 2.8
    hook_end = min(5.0, max(3.5, sentences[0]["end"] + 0.2))

    starts = [min(s["start"] for s in sentences if s["scene"] == i) for i in range(len(scenes))]
    bounds = [0.0] + [max(0.0, s - CUT_EARLY) for s in starts[1:]] + [total + 1]
    hits = [0.0] + [bounds[i] for i, sc in enumerate(scenes) if i > 0 and "flash" in sc["tags"]]

    n_frames = math.ceil((min(total, args.limit) if args.limit else total) * FPS)
    plan = {"images": [str(sc["image"]) for sc in scenes], "bounds": bounds,
            "scenes": [{"move": sc["move"], "tags": sc["tags"]} for sc in scenes],
            "light": plan_lighting(scenes, bounds, n_frames, narration_end, seed)}

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "mix.wav"
        ass = Path(tmp) / "captions.ass"
        sf.write(wav, mix_audio(voice_audio, total, seed, hits), SR)
        ass.write_text(build_ass(meta, words, hook_end, narration_end, total), encoding="utf-8")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
            "-i", str(wav),
            "-filter_complex",
            f"[0:v]vignette=angle=0.55,ass=filename={ass}[v];"
            "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]",
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-maxrate", "8M", "-bufsize", "16M",
            "-pix_fmt", "yuv420p", "-profile:v", "high",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-shortest", str(out),
        ]
        print(f"Animating {len(scenes)} scenes, {n_frames} frames ({n_frames / FPS:.1f} s)...", flush=True)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        step = max(1, n_frames // 10)
        try:
            with Pool(3, initializer=_init_worker, initargs=(plan,)) as pool:
                for k, frame in enumerate(pool.imap(_frame, range(n_frames), chunksize=6)):
                    proc.stdin.write(frame)
                    if k % step == 0:
                        print(f"  {100 * k // n_frames}%", flush=True)
        finally:
            proc.stdin.close()
        if proc.wait() != 0:
            sys.exit("ffmpeg failed")
    print(f"Done: {out} ({n_frames / FPS:.1f} s, {out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
