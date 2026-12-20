#!/usr/bin/env python3
"""ちびたろうず 編集キット

EDL（JSON）から 1080x1920 / 30fps の縦動画を書き出す。

使い方:
    python3 edit_kit.py EDL.json OUT.mp4            # 本番の書き出し
    python3 edit_kit.py EDL.json OUT.mp4 --preview  # 確認用（540x960・crf30）
    python3 edit_kit.py EDL.json --check            # EDL の中身と安全圏だけ確かめる

必要なもの: ffmpeg / ffprobe、Python 3.9+、Pillow、Noto Sans CJK JP Black。
EDL の書き方は README.md を見ること。
"""
import argparse
import json
import math
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import wave

from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 1080, 1920, 30
SR = 48000
LOUDNORM = "loudnorm=I=-14:TP=-1.5:LRA=11"

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Black.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKjp-Black.otf",
    "/Library/Fonts/NotoSansCJKjp-Black.otf",
    os.path.expanduser("~/Library/Fonts/NotoSansCJKjp-Black.otf"),
    "C:/Windows/Fonts/NotoSansCJKjp-Black.otf",
    "C:/Windows/Fonts/NotoSansJP-Black.ttf",
    "fonts/NotoSansCJKjp-Black.otf",
    "fonts/NotoSansJP-Black.ttf",
]

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")

COUNTER_Y = 300        # カウンターの札の上端
CAPTION_BOTTOM = 1220  # "pos": "bottom" のテロップの下端

# アプリのボタンや文字が重なる場所（1080x1920 のピクセル。x0, y0, x1, y1）
# 出典と調べた日は README の「安全圏チェック」に書いてある。アプリの見た目が変わったらここを直す。
SAFE_ZONES = {
    "tiktok": ("TikTok", [
        ("上のタブ・検索", (0, 0, W, 240)),
        ("下のユーザー名・説明・音源", (0, H - 660, W, H)),
        ("左のふち", (0, 0, 120, H)),
        ("右のふち", (W - 120, 0, W, H)),
        ("右のボタン列", (W - 180, 840, W, H)),
    ]),
    "youtube": ("YouTube ショート", [
        ("上の検索・メニュー", (0, 0, W, 288)),
        ("下のチャンネル名・登録ボタン・タイトル", (0, H - 672, W, H)),
        ("左のふち", (0, 0, 48, H)),
        ("右のボタン列", (W - 192, 0, W, H)),
    ]),
}


# ---------------------------------------------------------------- 共通
def run(cmd):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.stderr.write("\n".join(r.stderr.splitlines()[-15:]) + "\n")
        raise SystemExit(f"ffmpeg が失敗しました: {' '.join(cmd[:6])} ...")
    return r


def probe_duration(path):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path])
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def find_font(edl, base):
    cands = []
    if os.environ.get("CHIBI_FONT"):
        cands.append(os.environ["CHIBI_FONT"])
    if edl.get("font"):
        cands.append(resolve(edl["font"], base))
    cands += FONT_CANDIDATES
    for c in cands:
        if c and os.path.exists(c):
            return c
    raise SystemExit("Noto Sans CJK JP Black が見つかりません。EDL の \"font\" か "
                     "環境変数 CHIBI_FONT にフォントのパスを入れてください。")


def resolve(p, base):
    if p is None or p.startswith("color:") or os.path.isabs(p):
        return p
    return os.path.join(base, p)


def font(path, size):
    # .ttc は index 0 が日本語（JP）
    return ImageFont.truetype(path, size, index=0) if path.endswith(".ttc") else ImageFont.truetype(path, size)


# ---------------------------------------------------------------- 文字の画像
def draw_text(d, text, fnt, cx, y, fill="white", stroke=None, stroke_fill="black"):
    """cx を中心に y から書く。太い黒縁つき。"""
    stroke = stroke if stroke is not None else max(4, fnt.size // 7)
    w = d.textlength(text, font=fnt)
    d.text((cx - w / 2, y), text, font=fnt, fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)
    return d.textbbox((cx - w / 2, y), text, font=fnt, stroke_width=stroke)


def fit_size(d, text, font_path, size, max_w):
    while size > 24:
        f = font(font_path, size)
        if d.textlength(text, font=f) <= max_w:
            return f
        size -= 4
    return font(font_path, size)


def overlay_png(cut, path, font_path):
    """カウンター・テロップ・擬音を1枚の透過PNGにまとめる。

    返り値は (PNG のパス, 文字の範囲のリスト)。何もなければ (None, [])。
    path が None のときは保存せず、文字の範囲だけ返す（安全圏チェック用）。
    """
    caption = cut.get("caption")
    counter = cut.get("counter")
    words = cut.get("words", [])
    boxes = []
    if not (caption or counter or words):
        return None, boxes
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    if counter:
        text = counter if isinstance(counter, str) else counter.get("text", "")
        f = fit_size(d, text, font_path, 72, W - 120)
        tw = d.textlength(text, font=f)
        pad = 28
        # 上の UI（TikTok 240px／YouTube 288px）より下に置く
        box = (W / 2 - tw / 2 - pad, COUNTER_Y, W / 2 + tw / 2 + pad, COUNTER_Y + f.size + 46)
        d.rounded_rectangle(box, radius=24, fill=(0, 0, 0, 170))
        draw_text(d, text, f, W / 2, COUNTER_Y + 15, fill=(255, 225, 60), stroke=6)
        boxes.append((f"カウンター「{text}」", box))

    if caption:
        if isinstance(caption, str):
            caption = {"ja": caption}
        ja = caption.get("ja", "")
        en = caption.get("en", "")
        pos = caption.get("pos", "center")
        lines = ja.split("\n") if ja else []
        f = font(font_path, int(caption.get("size", 96)))
        f = min((fit_size(d, ln, font_path, f.size, W - 80) for ln in lines),
                key=lambda x: x.size, default=f)
        fe = fit_size(d, en, font_path, 40, W - 80) if en else None
        line_h = int(f.size * 1.25)
        block_h = line_h * len(lines) + (fe.size + 24 if fe else 0)
        top = {"top": 330, "center": (H - block_h) // 2,
               "bottom": CAPTION_BOTTOM - block_h}.get(pos, (H - block_h) // 2)
        # 中央帯：うすい黒の帯で文字を読みやすくする
        d.rectangle((0, top - 36, W, top + block_h + 36), fill=(0, 0, 0, 110))
        y = top
        for ln in lines:
            boxes.append((f"テロップ「{ln}」", draw_text(d, ln, f, W / 2, y)))
            y += line_h
        if fe:
            boxes.append((f"英語テロップ「{en}」", draw_text(d, en, fe, W / 2, y + 12, stroke=4)))

    for wd in words:  # 擬音文字（ドン！ ポカッ など）
        f = font(font_path, int(wd.get("size", 150)))
        sw = max(8, f.size // 9)
        tw = int(d.textlength(wd["text"], font=f)) + sw * 4
        th = int(f.size * 1.5) + sw * 4
        layer = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        draw_text(ImageDraw.Draw(layer), wd["text"], f, tw / 2, sw * 2,
                  fill=wd.get("color", "#ffdd33"), stroke=sw)
        layer = layer.rotate(wd.get("angle", -8), resample=Image.BICUBIC, expand=True)
        # (x, y) が文字の中心。画面からはみ出す分は切る
        cx, cy = int(wd.get("x", W / 2)), int(wd.get("y", H * 0.35))
        px, py = cx - layer.width // 2, cy - layer.height // 2
        sx, sy = max(0, -px), max(0, -py)
        layer = layer.crop((sx, sy, min(layer.width, W - px), min(layer.height, H - py)))
        bb = layer.getbbox()
        if bb:
            ox, oy = px + sx, py + sy
            boxes.append((f"擬音「{wd['text']}」", (bb[0] + ox, bb[1] + oy, bb[2] + ox, bb[3] + oy)))
        im.alpha_composite(layer, (px + sx, py + sy))
    if path:
        im.save(path)
    return path, boxes


# ---------------------------------------------------------------- カット
def cover(w, h):
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"


def render_cut(cut, i, tmp, base, font_path):
    dur = float(cut["dur"])
    src = resolve(cut.get("src", "color:#000000"), base)
    speed = float(cut.get("speed", 1.0))
    nframes = max(1, round(dur * FPS))
    inp, pre = [], []

    if src.startswith("color:"):
        inp = ["-f", "lavfi", "-i", f"color=c={src[6:]}:s={W}x{H}:r={FPS}:d={dur}"]
    elif src.lower().endswith(IMAGE_EXT):
        inp = ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur}", "-i", src]
    else:
        start = float(cut.get("start", 0))
        inp = ["-ss", f"{start}", "-t", f"{dur * speed + 0.1}", "-i", src]
        if speed != 1.0:
            pre.append(f"setpts=PTS/{speed}")

    zoom = cut.get("zoom")
    if zoom:
        z0, z1 = float(zoom.get("from", 1.0)), float(zoom.get("to", 1.15))
        # 倍の大きさで寄せてから縮めると、寄りがガタつかない
        pre += [f"fps={FPS}", cover(W * 2, H * 2),
                f"zoompan=z='{z0}+({z1}-{z0})*on/{nframes}':d=1:"
                f"x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':s={W}x{H}:fps={FPS}"]
    else:
        pre += [cover(W, H), f"fps={FPS}"]

    shake = float(cut.get("shake", 0))
    if shake > 0:
        a = int(shake)
        pre.append(f"crop=w=iw-{2 * a}:h=ih-{2 * a}:x='{a}+{a}*sin(t*53)':y='{a}+{a}*cos(t*47)',scale={W}:{H}")

    if cut.get("rewind"):
        # 巻き戻し：逆再生＋色を抜いてノイズ
        pre += ["reverse", "eq=saturation=0.3:contrast=1.2", "noise=alls=18:allf=t"]

    pre.append(f"tpad=stop_mode=clone:stop_duration={dur}")
    pre.append(f"trim=duration={dur}")
    if cut.get("flash"):
        pre.append("fade=t=in:st=0:d=0.25:color=white")
    if cut.get("fade_out"):
        pre.append(f"fade=t=out:st={max(0, dur - 0.3)}:d=0.3")
    pre.append("format=yuv420p")

    out = os.path.join(tmp, f"c{i:03d}.mp4")
    run(["ffmpeg", "-y", "-v", "error", *inp, "-vf", ",".join(pre), "-an",
         "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", out])

    marks = dict(cut)
    if cut.get("rewind"):
        marks.setdefault("words", [])
        marks["words"] = marks["words"] + [{"text": "◀◀", "size": 160, "x": 200, "y": 1000,
                                            "color": "white", "angle": 0}]
    ov, _ = overlay_png(marks, os.path.join(tmp, f"o{i:03d}.png"), font_path)
    if ov:
        o2 = os.path.join(tmp, f"c{i:03d}o.mp4")
        run(["ffmpeg", "-y", "-v", "error", "-i", out, "-i", ov, "-filter_complex", "overlay=0:0,format=yuv420p",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", o2])
        out = o2
    return out


# ---------------------------------------------------------------- 効果音（自前で合成：権利の心配がない仮音）
def write_wav(path, samples):
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, s)) * 30000)) for s in samples))


def sfx_don():
    n = int(SR * 0.9)
    return [(math.sin(2 * math.pi * (70 + 60 * math.exp(-k / 2000)) * k / SR) * math.exp(-k / (SR * 0.18))
             + random.uniform(-1, 1) * math.exp(-k / (SR * 0.02)) * 0.5) * 0.9 for k in range(n)]


def sfx_rewind():
    n = int(SR * 0.8)
    out, ph = [], 0.0
    for k in range(n):
        f = 1800 - 1500 * k / n
        ph += 2 * math.pi * f / SR
        out.append((math.sin(ph) * 0.3 + random.uniform(-1, 1) * 0.25)
                   * (0.5 + 0.5 * math.sin(2 * math.pi * 14 * k / SR)) * min(1, (n - k) / 2000))
    return out


def sfx_pop():
    n = int(SR * 0.25)
    return [math.sin(2 * math.pi * (400 + 900 * k / n) * k / SR) * math.exp(-k / (SR * 0.06)) * 0.7
            for k in range(n)]


def sfx_poka():  # ポカッ（たたく音）
    n = int(SR * 0.3)
    return [(math.sin(2 * math.pi * 900 * k / SR) * 0.6 + random.uniform(-1, 1) * 0.4)
            * math.exp(-k / (SR * 0.03)) for k in range(n)]


def sfx_hyu():  # ヒュッ（風を切る音）
    n = int(SR * 0.35)
    out, ph = [], 0.0
    for k in range(n):
        ph += 2 * math.pi * (600 + 2400 * k / n) / SR
        env = math.sin(math.pi * k / n)
        out.append((random.uniform(-1, 1) * 0.5 + math.sin(ph) * 0.15) * env * 0.8)
    return out


def sfx_piyo():  # ピヨピヨ（目が回る）
    out = []
    for rep in range(3):
        for f0, f1 in ((2200, 2800), (2800, 2200)):
            n = int(SR * 0.09)
            ph = 0.0
            for k in range(n):
                ph += 2 * math.pi * (f0 + (f1 - f0) * k / n) / SR
                out.append(math.sin(ph) * 0.45 * math.sin(math.pi * k / n))
            out += [0.0] * int(SR * 0.04)
    return out


SFX = {"don": sfx_don, "rewind": sfx_rewind, "pop": sfx_pop,
       "poka": sfx_poka, "hyu": sfx_hyu, "piyo": sfx_piyo}


def sfx_file(name, tmp, base):
    if name in SFX:
        p = os.path.join(tmp, f"sfx_{name}.wav")
        if not os.path.exists(p):
            random.seed(name)
            write_wav(p, SFX[name]())
        return p
    p = resolve(name, base)
    if not os.path.exists(p):
        raise SystemExit(f"効果音が見つかりません: {name}（使える名前: {', '.join(SFX)} か、ファイルのパス）")
    return p


def normalize_line(path, tmp, idx):
    """セリフを loudnorm(I=-14, TP=-1.5) で同じ大きさにそろえる。"""
    out = os.path.join(tmp, f"line{idx:03d}.wav")
    run(["ffmpeg", "-y", "-v", "error", "-i", path, "-af", LOUDNORM, "-ar", str(SR), "-ac", "2", out])
    return out


# ---------------------------------------------------------------- 安全圏チェック
def overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def check_safe_area(edl, font_path):
    """テロップ・カウンター・擬音が TikTok／YouTube の UI に重ならないか調べ、警告の文を返す。

    書き出しは止めない。EDL の "safe_area" で調べるアプリを選べる（false で調べない）。
    """
    targets = edl.get("safe_area", list(SAFE_ZONES))
    if targets is False or targets is None:
        return None
    if isinstance(targets, str):
        targets = [targets]
    warns, t0 = [], 0.0
    for i, cut in enumerate(edl["cuts"]):
        dur = float(cut["dur"])
        _, boxes = overlay_png(cut, None, font_path)
        for label, box in boxes:
            hits = []
            for key in targets:
                if key not in SAFE_ZONES:
                    continue
                app, zones = SAFE_ZONES[key]
                names = [name for name, z in zones if overlaps(box, z)]
                if names:
                    hits.append(f"{app}（{'、'.join(names)}）")
            if hits:
                warns.append(f"カット{i + 1}（{t0:.1f}〜{t0 + dur:.1f}秒）の{label}が "
                             f"{'／'.join(hits)}に重なります")
        t0 += dur
    return warns


def print_safe_warnings(warns):
    if warns is None:
        print("安全圏チェック：しない設定です（\"safe_area\": false）")
        return
    if not warns:
        print("安全圏チェック：重なりなし")
        return
    print(f"⚠ 安全圏チェック：{len(warns)}件（書き出しは続けます）")
    for w in warns:
        print("  - " + w)


# ---------------------------------------------------------------- 全体
def check_edl(edl, base):
    errs = []
    cuts = edl.get("cuts")
    if not isinstance(cuts, list) or not cuts:
        return ["\"cuts\" が空です"]
    for i, c in enumerate(cuts):
        tag = f"cuts[{i}]"
        if "dur" not in c:
            errs.append(f"{tag}: \"dur\"（秒）がありません")
        src = resolve(c.get("src", "color:#000000"), base)
        if not src.startswith("color:") and not os.path.exists(src):
            errs.append(f"{tag}: 素材が見つかりません: {c.get('src')}")
        for ln in c.get("lines", []):
            if not os.path.exists(resolve(ln.get("file", ""), base)):
                errs.append(f"{tag}: セリフが見つかりません: {ln.get('file')}")
        for s in c.get("sfx", []):
            n = s.get("name", "")
            if n not in SFX and not os.path.exists(resolve(n, base)):
                errs.append(f"{tag}: 効果音が見つかりません: {n}")
    bgm = edl.get("bgm")
    if bgm and not os.path.exists(resolve(bgm.get("file", ""), base)):
        errs.append(f"bgm: ファイルが見つかりません: {bgm.get('file')}")
    return errs


def build(edl_path, out_path, preview=False, keep_tmp=False):
    base = os.path.dirname(os.path.abspath(edl_path))
    with open(edl_path, encoding="utf-8") as f:
        edl = json.load(f)
    errs = check_edl(edl, base)
    if errs:
        raise SystemExit("EDL に問題があります:\n  " + "\n  ".join(errs))
    font_path = find_font(edl, base)
    print_safe_warnings(check_safe_area(edl, font_path))
    tmp = tempfile.mkdtemp(prefix="chibi_")
    try:
        parts, events, t0 = [], [], 0.0
        for i, cut in enumerate(edl["cuts"]):
            print(f"カット {i + 1}/{len(edl['cuts'])} を作っています")
            parts.append(render_cut(cut, i, tmp, base, font_path))
            if cut.get("rewind") and cut.get("rewind_sfx", True):
                events.append((t0, sfx_file("rewind", tmp, base), float(cut.get("sfx_volume", 0.8))))
            for s in cut.get("sfx", []):
                events.append((t0 + float(s.get("at", 0)), sfx_file(s["name"], tmp, base),
                               float(s.get("volume", 0.8))))
            for ln in cut.get("lines", []):
                p = normalize_line(resolve(ln["file"], base), tmp, len(events))
                events.append((t0 + float(ln.get("at", 0)), p, float(ln.get("volume", 1.0))))
            t0 += float(cut["dur"])
        total = t0

        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w") as f:
            for p in parts:
                f.write(f"file '{p}'\n")
        video = os.path.join(tmp, "video.mp4")
        run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", video])

        # 音：無音の土台に、効果音とセリフを時刻どおりに重ねる
        ins = ["-f", "lavfi", "-t", f"{total}", "-i", f"anullsrc=r={SR}:cl=stereo"]
        fc = []
        for k, (at, path, vol) in enumerate(events):
            ins += ["-i", path]
            ms = int(at * 1000)
            fc.append(f"[{k + 1}:a]aresample={SR},aformat=channel_layouts=stereo,"
                      f"volume={vol},adelay={ms}|{ms}[a{k}]")
        mix = ["[0:a]"] + [f"[a{k}]" for k in range(len(events))]
        bgm = edl.get("bgm")
        if bgm:
            ins += ["-stream_loop", "-1", "-i", resolve(bgm["file"], base)]
            fc.append(f"[{len(events) + 1}:a]aresample={SR},aformat=channel_layouts=stereo,"
                      f"volume={float(bgm.get('volume', 0.2))},atrim=duration={total}[bgm]")
            mix.append("[bgm]")
        fc.append(f"{''.join(mix)}amix=inputs={len(mix)}:normalize=0:duration=first,"
                  f"alimiter=limit=0.89[aout]")
        audio = os.path.join(tmp, "audio.wav")
        run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex", ";".join(fc),
             "-map", "[aout]", "-t", f"{total}", audio])

        vf = ["-vf", "scale=540:960"] if preview else []
        crf = "30" if preview else "18"
        run(["ffmpeg", "-y", "-v", "error", "-i", video, "-i", audio, *vf,
             "-c:v", "libx264", "-preset", "medium", "-crf", crf, "-pix_fmt", "yuv420p", "-r", str(FPS),
             "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out_path])
        print(f"書き出しました: {out_path}（{probe_duration(out_path):.1f}秒）")
    finally:
        if keep_tmp:
            print(f"途中のファイル: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="ちびたろうず 編集キット：EDL(JSON) から縦動画を書き出す")
    ap.add_argument("edl")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--preview", action="store_true", help="確認用に 540x960・crf30 で書き出す")
    ap.add_argument("--check", action="store_true", help="EDL の中身と安全圏だけ確かめる")
    ap.add_argument("--keep-tmp", action="store_true", help="途中のファイルを消さずに残す")
    a = ap.parse_args()
    if a.check:
        base = os.path.dirname(os.path.abspath(a.edl))
        with open(a.edl, encoding="utf-8") as f:
            edl = json.load(f)
        errs = check_edl(edl, base)
        print("問題なし" if not errs else "\n".join(errs))
        if not errs:
            print_safe_warnings(check_safe_area(edl, find_font(edl, base)))
        sys.exit(1 if errs else 0)
    if not a.out:
        ap.error("書き出し先（OUT.mp4）を指定してください")
    build(a.edl, a.out, preview=a.preview, keep_tmp=a.keep_tmp)


if __name__ == "__main__":
    main()
