# ytclip — YouTube clipping tool

Cut clips from YouTube videos automatically or by hand. It also works with any site yt-dlp supports and with local video files.

- **Automatic:** finds the best moments using YouTube's "Most replayed" data, audio loudness, spoken keywords (from captions) or chapters, then clips them. You can run it on one video, as soon as you paste a link, or on a batch of links.
- **Manual control:** review and edit every suggested clip, set times from the player, add your own clips, preview ranges.
- **Options:** MP4, GIF or MP3; vertical 9:16 for Shorts, TikTok and Reels; speed; padding; quality; mute; login cookies for age-restricted videos.
- **Fast:** downloads only the parts it needs where possible.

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

Your settings are remembered between visits.

## Command line

```bash
python ytclip.py URL 1:23 1:45                       # manual clip
python ytclip.py URL 1:23 -d 30 --vertical           # 30 s from 1:23, 9:16
python ytclip.py URL --auto 5                        # 5 best moments, automatically
python ytclip.py URL --auto 5 --method audio --length 20
python ytclip.py URL --auto 10 --method keywords --keywords "goal, penalty"
python ytclip.py URL --auto 5 --list-only > clips.txt   # review/edit, then:
python ytclip.py URL --clips clips.txt -o clips/
python ytclip.py URL --chapter "intro" -f gif
python ytclip.py URL --info                          # title, duration, chapters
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

Only clip videos you have the right to use, and respect YouTube's Terms of Service.
