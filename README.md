# ytclip — YouTube clipping tool

Cut clips from YouTube videos automatically or by hand. It also works with any site yt-dlp supports and with local video files.

- **Automatic:** finds the best moments by blending YouTube's "Most replayed" data with audio energy. It can also clip spoken keywords (from captions) or chapters. Clip edges snap to pauses in speech, so nobody gets cut off mid-word, and the misleading "everyone rewatches 0:00" spike is ignored. Run it on one video, as soon as you paste a link, or on a batch of links.
- **Ready-to-post Shorts:**
  - Vertical 9:16 crops that **follow the speaker's face**, with smooth pans and clean jumps at scene cuts.
  - **Word-by-word captions** burned in, TikTok style.
  - **AI-written titles, hooks, descriptions and hashtags** from Claude.
- **Manual control:** review and edit every suggested clip, set times from the player, add your own clips, preview ranges.
- **Options:** MP4, GIF or MP3; speed; padding; quality; mute; login cookies for age-restricted videos.
- **Stays working:** YouTube changes often, so the app updates its downloader (yt-dlp) by itself from PyPI. Each download is checksum-verified.

## Windows app (exe)

1. Download `ytclip-windows-x64.zip` from the [Releases](../../releases) page. Builds from the latest commit are under **Actions → Build Windows exe → Artifacts**.
2. Unzip it and run `ytclip\ytclip.exe`. ffmpeg and deno are bundled, so nothing else needs installing.
3. Your browser opens the app. Clips are saved in `Videos\ytclip`. Close the console window to quit.

Windows SmartScreen may warn about an unsigned app. Click **More info → Run anyway**.

## Run from source (Windows, macOS, Linux)

```bash
pip install -r requirements.txt     # also install ffmpeg; deno is recommended for YouTube
python app.py                       # web UI, opens your browser
```

## Web UI

1. **Video:** paste a link. You get the embedded player, the title and the chapters.
2. **Automatic:** pick a method, the number of clips and the clip length.
   - **Find highlights** fills the clip list for you to review.
   - **Auto clip now** does everything in one step.
   - Tick **Auto clip as soon as I paste a link** for hands-off use.
   - **Batch** clips a whole list of links.
3. **Clips:** edit times, use ⏱ to grab the player's position, ▶ to preview, or add your own clips.
4. **Options**, then **Make clips**. **Cancel** stops a running job, and **Open clips folder** shows the results.
5. **Not happy with a clip?** Click **↻ Redo** on it. You can nudge the start and end, switch the framing (centre crop, follow face, or keep the original shape) or turn captions on or off, then make just that clip again.

Your settings are remembered between visits.

### Clip while you watch

Load a video and just watch it in the app. When something worth keeping happens, press a key:

| Key | Does |
|---|---|
| `I` | mark where a clip starts |
| `O` | mark where it ends (without a start, it clips the last N seconds) |
| `C` | clip the last N seconds you just watched (set N in the bar, 30 by default) |
| `Z` | undo the last mark |
| `K` / `Space` | play / pause |
| `J` / `L` | back / forward 5 seconds (`←` / `→` for 1 second) |
| `F` | full screen, keeping the clip buttons |

- Each clip shows up on the timeline under the player and in the clip list. You can still edit its times.
- Tick **Make each clip right away** to have clips made in the background while you keep watching.
- When you scroll down, a small player stays pinned in the corner.
- Your marks are saved for each video. Reloading the page, or loading the same video later, brings them back.
- Some videos can't be played outside youtube.com. For those, type the times into the clip list instead.

### Choosing what's visible in a Short

With **Make vertical** on, the player shows the Shorts frame: the bright 9:16 area is exactly what ends up in the clip, and the rest is dimmed. If captions are on, it also shows where they'll be.

- **Drag the frame** to choose the centre. While the video is inside one of your clips, dragging sets that clip's framing. Otherwise it sets the framing for clips you mark next.
- A clip with a chosen position shows `↔ 42%` in the clip list and is cropped at exactly that spot, with no face tracking. **↺ auto** in the frame's label switches it back to automatic.
- **↻ Redo** on a finished clip can also switch to a fixed position, with a slider.
- Command line: add `crop=0.42` after the times in a clips file, or use `--crop-x 0.42` (0 = left edge, 0.5 = middle, 1 = right edge).

### Channels: find clippable videos automatically

Open the **📺 Channels** tab and add channels by `@handle`, channel link or playlist link.

- **What gets checked:** the newest uploads and past live streams, every few hours while the app is open. You can also click **Check now**.
- **How videos are scored:** each video's "Most replayed" graph is read, so nothing is downloaded. The score is how much the best moment stands out from the rest of the video, from 0 to 100.
- **What you get:** a ranked list with each video's top moments and their times.
  - Click a moment to open the video right there.
  - **Review** puts the top moments in your clip list.
  - **⚡ Clip now** makes them straight away with your current options.
  - **Hide** removes videos you don't care about.
- **Brand-new videos:** they have no replay data yet, so they're checked again on later scans.
- **Settings:** how often to check, how far back to look, videos per channel, the minimum length (skips Shorts), whether to include streams, and moment length.

From the command line, when running from source:

```bash
python channels.py add @SomeChannel
python channels.py scan
python channels.py list
```

### Long videos (streams, podcasts, 4-hour VODs)

- **Clips download only their part of the video.** A 30-second clip from a 4-hour stream downloads about 30 seconds of video.
- **The video info is read once and reused for every clip.** While one clip encodes, the next 3 download in the background.
- **"Most replayed" needs no download.** Audio-based highlight finding downloads only a low-quality audio track, about 22 MB per hour.
- **Search range:** set **Search from / to** (or `--search-from` / `--search-to`) to only analyse part of the video. Only that part of the audio is downloaded.
- **Progress and reliability:** the progress bar shows each step, download speed and time left. Downloads retry on network errors, and expired YouTube stream links are refreshed automatically.

## Captions, face tracking and AI titles

- **Captions** use the video's YouTube captions, which have per-word timing. For local files or videos without captions, install the optional local transcriber and they're generated on your computer:

  ```bash
  pip install faster-whisper
  ```

  This works when running from source; the exe doesn't include it.
- **Face tracking** uses OpenCV with the YuNet face detector (`models/`, MIT licence). It only follows a face that stays on screen for a real part of the clip. Otherwise it uses a centre crop, which is also what gameplay without a facecam gets.
- **AI titles** need an Anthropic API key from console.anthropic.com. Paste it in the web UI, where it's stored only on your computer, or set `ANTHROPIC_API_KEY`. All clips from a run go in one request to `claude-opus-5-5`, and the results are saved next to each clip as `.txt` and `.json`.

## Command line

```bash
python ytclip.py URL 1:23 1:45                       # manual clip
python ytclip.py URL 1:23 -d 30 --vertical           # 30 s from 1:23, 9:16
python ytclip.py URL --auto 5                        # 5 best moments, automatically
python ytclip.py URL --auto 5 --method audio --length 20
python ytclip.py URL --auto 10 --method keywords --keywords "goal, penalty"
python ytclip.py URL --auto 5 --search-from 1:00:00 --search-to 2:00:00   # only look in that hour
python ytclip.py URL --auto 5 --list-only > clips.txt   # review/edit, then:
python ytclip.py URL --clips clips.txt -o clips/
python ytclip.py URL --chapter "intro" -f gif
python ytclip.py URL --info                          # title, duration, chapters
python ytclip.py URL --auto 3 --vertical --captions --ai-titles   # ready-to-post Shorts
python ytclip.py URL 2:10 2:40 --vertical --vertical-mode center  # fixed centre crop
python ytclip.py --update                            # update yt-dlp now
```

Time formats: `83`, `1:23`, `1:02:03.5`, `1m23s`. The end time can be `+SECONDS`. Run `python ytclip.py --help` for every option.

With the exe, use `ytclip.exe --ytclip-cli ...` for the same command line.

## Building the exe yourself

The GitHub Actions workflow (`.github/workflows/build-windows.yml`) builds it on every push. Pushing a `v*` tag publishes a release. To build locally on Windows:

1. Put `ffmpeg.exe`, `ffprobe.exe` and `deno.exe` in `bin\`.
2. Run:

```bash
pip install -r requirements.txt pyinstaller
pyinstaller ytclip.spec
```

The workflow also rebuilds weekly, so a fresh exe always ships with a current yt-dlp.

## License

MIT. See [LICENSE](LICENSE). The bundled YuNet face model is from [opencv_zoo](https://github.com/opencv/opencv_zoo) (MIT).

Only clip videos you have the right to use, and respect YouTube's Terms of Service.
