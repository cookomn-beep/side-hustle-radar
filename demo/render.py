"""Render a recorded pty session (demo/session.json) into demo frames -> demo.mp4 / demo.gif.

Timeline: title card, the command being typed, the run itself (real timing, sped up),
then the output is replayed slowly so it can be read, with the key failure lines highlighted.
"""
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
FONTB = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
W, H, FPS = 1280, 960, 12
FS = 17
font = ImageFont.truetype(FONT, FS)
fontb = ImageFont.truetype(FONTB, FS)
title_font = ImageFont.truetype(FONTB, 40)
sub_font = ImageFont.truetype(FONT, 24)
LH = 23
COLS = 118
BG = (18, 20, 26)
FG = (222, 226, 232)
DIM = (140, 146, 158)
GREEN = (110, 220, 140)
RED = (255, 110, 110)
YELLOW = (245, 205, 90)
CYAN = (110, 200, 240)
PROMPT = "$ "

CMD = 'python -m radar --compare --followup "Which one of these could I ship in one weekend with no budget?"'


def wrap(line, width=COLS):
    if len(line) <= width:
        return [line]
    out, cur = [], line
    while len(cur) > width:
        cut = cur.rfind(" ", 0, width)
        if cut < width // 2:
            cut = width
        out.append(cur[:cut])
        cur = "    " + cur[cut:].lstrip()
    out.append(cur)
    return out


def color_for(line):
    s = line.strip()
    if s.startswith("==="):
        return CYAN, True
    if "FAILED" in s or "(no valid answer)" in s:
        return RED, False
    if s.startswith("[radar]") or s.startswith("[followup]"):
        return YELLOW, False
    if s.startswith("Sentry:") or s.startswith("saved"):
        return DIM, False
    if s[:6].strip().replace(".", "").isdigit():
        return GREEN, False
    return FG, False


def frame(lines, caption=None, cursor=False):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 40], fill=(32, 35, 44))
    for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        d.ellipse([16 + i * 24, 13, 30 + i * 24, 27], fill=c)
    d.text((110, 9), "side-hustle-radar  —  terminal demo", font=font, fill=DIM)
    maxlines = (H - 60 - (46 if caption else 0)) // LH
    shown = lines[-maxlines:]
    y = 54
    for ln in shown:
        col, bold = color_for(ln)
        if ln.startswith(PROMPT):
            d.text((20, y), PROMPT, font=fontb, fill=GREEN)
            d.text((20 + d.textlength(PROMPT, font=fontb), y), ln[len(PROMPT):], font=font, fill=FG)
        else:
            d.text((20, y), ln, font=fontb if bold else font, fill=col)
        y += LH
    if cursor:
        pass
    if caption:
        d.rectangle([0, H - 46, W, H], fill=(32, 35, 44))
        d.text((20, H - 36), caption, font=font, fill=(235, 235, 235))
    return img


def title_card(t1, t2):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((W // 2, H // 2 - 50), t1, font=title_font, fill=FG, anchor="mm")
    d.text((W // 2, H // 2 + 20), t2, font=sub_font, fill=DIM, anchor="mm")
    return img


def main():
    events = json.loads((HERE / "session.json").read_text())
    raw = "".join(e[1] for e in events).replace("\r\n", "\n").replace("\r", "")
    out_lines = []
    for ln in raw.split("\n"):
        out_lines.extend(wrap(ln.rstrip()))
    # drop leading empties
    while out_lines and not out_lines[0].strip():
        out_lines.pop(0)

    frames_dir = HERE / "frames"
    subprocess.run(["rm", "-rf", str(frames_dir)])
    frames_dir.mkdir()
    n = 0

    def emit(img, seconds):
        nonlocal n
        for _ in range(max(1, round(seconds * FPS))):
            img.save(frames_dir / f"f{n:05d}.png")
            n += 1

    emit(title_card("Side-Hustle Radar", "a small tool-using agent, traced with Sentry Agent Tracing"), 3.0)

    # typing the command
    lines = []
    for i in range(0, len(CMD) + 1, 3):
        emit(frame([PROMPT + CMD[:i] + "▌"]), 0.08)
    emit(frame([PROMPT + CMD]), 0.6)

    # the run, real timing compressed: show "running" with a spinner until output arrives
    total = events[-1][0] if events else 40
    spin = "|/-\\"
    run_seconds = 14.0
    steps = int(run_seconds * 6)
    for k in range(steps):
        el = total * (k + 1) / steps
        emit(frame([PROMPT + CMD, "", f"  running… {spin[k % 4]}   {el:4.1f}s elapsed (real run: {total:.0f}s)"],
                   caption="Sending traces to Sentry while the agent calls the model and its tools"), 1 / 6)

    # reveal output progressively
    base = [PROMPT + CMD]
    shown = []
    for ln in out_lines:
        shown.append(ln)
        pause = 0.10
        if ln.strip().startswith("===") or "FAILED" in ln:
            pause = 0.5
        emit(frame(base + shown), pause)

    # hold on the full output, then captions
    full = base + shown
    emit(frame(full, caption="naive: raw tool output -> HTTP 413 'prompt too long' -> no answer"), 5.0)
    emit(frame(full, caption="fixed: trimmed tool output, prompt budget, cache -> valid scored list"), 5.0)
    emit(frame(full, caption="Traces of this exact run are in Sentry (Dashboards -> AI Agents)"), 4.0)
    emit(title_card("Side-Hustle Radar", "DEV x Sentry Agent Tracing Challenge"), 3.0)

    print("frames", n, "seconds", round(n / FPS, 1))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS), "-i", str(frames_dir / "f%05d.png"),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", "-movflags", "+faststart", str(ROOT / "demo.mp4")], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS), "-i", str(frames_dir / "f%05d.png"),
                    "-vf", "fps=8,scale=960:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=64[p];[b][p]paletteuse", str(ROOT / "demo.gif")], check=True)


if __name__ == "__main__":
    main()
