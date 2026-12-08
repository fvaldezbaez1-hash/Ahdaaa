# Story Page: short horror stories, narrated by AI

A faceless story page: original short horror stories told picture by picture.
Every moment of the story gets its own AI-drawn cinematic scene, animated with
slow camera moves, crossfades, flickering lights, camera shake and a flash on
the scare. An AI voice narrates, with big word-by-word captions. Each video is
vertical (1080×1920) and 80–90 seconds long, so the same file works on
**TikTok, YouTube Shorts, Instagram Reels and Facebook Reels**.

## Who does what

**Claude** writes the stories and makes the finished videos: the pictures,
animation, voice, captions, sound and hook banner. Nothing to edit.

**You** create the accounts and upload. That takes about 2 minutes per video,
from your phone or your Mac.

## Videos ready to post

| # | Video | Length |
|---|---|---|
| 1 | [The Voicemail](videos/01-voicemail.mp4) | 80 s |
| 2 | [The Delivery Photo](videos/02-delivery-photo.mp4) | 83 s |
| 3 | [Grandma's Porch Light](videos/03-porch-light.mp4) | 83 s |

To get them on your phone, open this repo on GitHub, tap a video, then tap
**Download** (or the ⋯ menu → Download).

### Captions to paste

Copy these into the description box when you upload.

**1. The Voicemail**
> I got a voicemail from my own number… and it was a warning. 📞 Fictional story.
> #horrorstory #scarystories #creepy #horrortok #storytime

**2. The Delivery Photo**
> The delivery app sent me a photo of me sleeping… from INSIDE my house. 📸 Fictional story.
> #horrorstory #scarystories #creepy #horrortok #storytime

**3. Grandma's Porch Light**
> Grandma had one rule. Never open the door when the porch light turns off by itself. 💡 Fictional story.
> #horrorstory #scarystories #creepy #horrortok #storytime

## One-time setup (about 20 minutes, on your phone)

1. **Pick one name and use it everywhere.** It should be short, spooky and easy
   to say, for example *Static Hours*, *The 3AM Tapes* or *Midnight Voicemail*.
   Check that it's free on all four apps before you commit.
2. **Create the accounts:** TikTok, YouTube (a channel on your Google account),
   Instagram, and a Facebook Page. On Instagram and TikTok, switch to a
   **Creator / Business** account (Settings → Account) so you can see your stats.
3. **Profile picture:** something simple and dark, like a phone at night or a
   door. Any picture in `images/` works, or ask Claude for one.
4. **Bio:** "A new short horror story every night. 🌙 All stories are fiction."

## How to post each video

Use the same file on all four apps:

- **TikTok:** + → Upload → pick the video → paste the caption → **More options
  → turn on "AI-generated content"** → Post.
- **YouTube:** + → Short → pick the video → paste the caption as the title
  (first line) and description → under **Altered content**, choose **Yes** →
  Upload.
- **Instagram:** + → Reel → pick the video → paste the caption → **Advanced
  settings → AI label** on → Share. Turn on "Also share to Facebook" to post to
  your Facebook Page at the same time.

Labeling the videos as AI is honest, it's what the apps ask for, and it
protects the account. "Fictional story" in the caption covers the rest.

## Posting schedule

- **One story a day, at the same time each evening.** Horror does best from
  **7–10 pm** your time.
- Post the same video to all four apps on the same day.
- Don't delete videos that flop. Some take days to get picked up.

## The first 30 days

| Week | Goal |
|---|---|
| 1 | Set up the accounts. Post the 3 ready videos, then 4 more (ask Claude for the next batch). |
| 2 | 1 video a day. Note which stories get the most views and comments. |
| 3 | Ask Claude for more stories like your top performers (same type of twist, same kind of setting). |
| 4 | Keep posting daily. At day 30, review the numbers with Claude and decide what to change: voice, story length, picture style or posting time. |

Expect slow numbers for the first 2–3 weeks. That's normal: the apps are
still working out who to show your videos to.

## When it starts paying

Requirements change often, so check them in each app. As of late 2025:

- **TikTok Creator Rewards:** 10,000 followers and 100,000 views in the last
  30 days. Only videos **over 1 minute** earn, which is why these videos are 80–90 s.
- **YouTube Partner Program:** 1,000 subscribers and 10 million Shorts views in
  90 days for ad revenue. Fan features like Super Thanks and memberships unlock earlier.
- **Facebook:** Content Monetization, invite-based for many countries. Check
  Professional dashboard → Monetization.
- **Instagram:** mostly brand deals once you have an audience.

Other ways to earn once you have followers: a collection of the stories as an
ebook (Amazon KDP is free), a Patreon with early access, and sponsors.

## Making more videos (for Claude, or anyone technical)

```bash
pip install kokoro-onnx soundfile numpy torch diffusers transformers accelerate   # plus ffmpeg
python3 make_video.py stories/04-new-story.txt --pictures-only   # draw the scenes, check them in images/
python3 make_video.py stories/04-new-story.txt                   # → videos/04-new-story.mp4
```

Each story is a `.txt` file in `stories/`. A line starting with `>` describes
the picture shown while the lines under it are read, and tags such as
`[in, flicker]`, `[left, shake]` or `[in, flash]` set the camera move and
effects. `seed=N` in the tags redraws one scene that came out wrong. The full
format is at the top of `make_video.py`.

Aim for a new picture every 4–6 seconds: about 15–17 scenes for an
80-second story. Pictures take about 30 s each on a 4-core CPU. They are saved in `images/<story>/` and reused, so changing the
text or the camera moves only takes the 2–3 minute animation step.

Everything runs locally, and the licenses allow commercial use:

- **Pictures:** [Stable Diffusion XL](https://huggingface.co/stabilityai/stable-diffusion-xl-base-1.0)
  with [SDXL-Lightning](https://huggingface.co/ByteDance/SDXL-Lightning)
  (CreativeML OpenRAIL++-M). About 7 GB, downloaded on first run.
- **Voice:** [Kokoro](https://github.com/thewh1teagle/kokoro-onnx) (Apache-2.0).
- **Sound** is generated from scratch, and the stories are original.
