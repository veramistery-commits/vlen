#!/usr/bin/env python3
"""vlen - measure a video the way a platform judge measures it, before uploading.

Zero tokens, zero network, stdlib only (+ ffprobe, which you already have).

The point is not a rulebook. It is a measuring stick plus a ledger of what
platforms actually reported, so a "rule" is something you earned with evidence
and can see the holes in.

    vlen check clip.mp4 --want 16 --rule exact --platforms instagram,youtube,tiktok,facebook
    vlen plan  clip.mp4 --want 16 --rule exact
    vlen platforms
    vlen record --platform instagram --container 16.300 --read 16.3413 --verdict rejected --want 16
"""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SHIPPED_LEDGER = os.path.join(HERE, "observations.json")
USER_LEDGER = os.environ.get("VLEN_LEDGER", os.path.expanduser("~/.vlen/observations.json"))

RULES = ("at_least", "at_most", "exact")


# ---------------------------------------------------------------- measurement

def ffprobe_json(path):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size,bit_rate,format_name",
        "-show_entries", "stream=index,codec_type,codec_name,duration,nb_frames,"
                         "r_frame_rate,avg_frame_rate,width,height,pix_fmt,profile",
        "-of", "json", path,
    ]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit("ffprobe failed on %s\n%s" % (path, out.stderr.strip()))
    return json.loads(out.stdout)


def faststart(path):
    """True if moov comes before mdat (progressive download); None if unreadable."""
    try:
        with open(path, "rb") as fh:
            for _ in range(64):
                head = fh.read(8)
                if len(head) < 8:
                    return None
                size = int.from_bytes(head[:4], "big")
                kind = head[4:8].decode("latin-1", "replace")
                if kind == "moov":
                    return True
                if kind == "mdat":
                    return False
                if size == 1:  # 64-bit size
                    ext = fh.read(8)
                    if len(ext) < 8:
                        return None
                    size = int.from_bytes(ext, "big")
                if size < 8:
                    return None
                fh.seek(size - 8, os.SEEK_CUR)
    except OSError:
        return None
    return None


def fps_of(stream):
    raw = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0/1"
    try:
        num, den = raw.split("/")
        return float(num) / float(den) if float(den) else 0.0
    except ValueError:
        return 0.0


def measure(path):
    if not shutil.which("ffprobe"):
        raise SystemExit("ffprobe not found in PATH")
    data = ffprobe_json(path)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise SystemExit("%s has no video stream" % path)
    container = float(fmt.get("duration") or video.get("duration") or 0.0)
    fps = fps_of(video)
    frames = None
    try:
        frames = int(video.get("nb_frames") or 0) or None
    except ValueError:
        frames = None
    return {
        "path": path,
        "container": container,
        "size": int(fmt.get("size") or 0),
        "video_duration": float(video.get("duration") or 0.0),
        "audio_duration": float(audio.get("duration") or 0.0) if audio else None,
        "fps": fps,
        "frames": frames,
        "frames_from_duration": int(round(container * fps)) if fps else None,
        "width": video.get("width"),
        "height": video.get("height"),
        "pix_fmt": video.get("pix_fmt"),
        "vcodec": video.get("codec_name"),
        "acodec": audio.get("codec_name") if audio else None,
        "faststart": faststart(path),
    }


# ------------------------------------------------------------------- the model

def quantizer(name):
    if name in (None, "none", "pass"):
        return lambda x: x
    if name == "ceil":
        return lambda x: math.ceil(x - 1e-9)
    if name == "floor":
        return lambda x: math.floor(x + 1e-9)
    if name == "round":
        return lambda x: math.floor(x + 0.5)
    raise SystemExit("unknown quantize mode: %r" % name)


def load_ledger():
    """Shipped models merged with the local ledger. Evidence is additive."""
    models = {}
    for path in (SHIPPED_LEDGER, USER_LEDGER):
        if not path or not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for name, m in (data.get("platforms") or {}).items():
            slot = models.setdefault(name, {"quantize": m.get("quantize", "none"),
                                            "evidence": [], "notes": ""})
            if m.get("quantize"):
                slot["quantize"] = m["quantize"]
            if m.get("notes"):
                slot["notes"] = m["notes"]
            slot["evidence"].extend(m.get("evidence") or [])
    return models


def model_of(name, models, offset_override=None):
    """Build a reading function for one platform from its evidence."""
    if name not in models:
        raise SystemExit("unknown platform %r (try: vlen platforms)" % name)
    m = models[name]
    q = quantizer(m["quantize"])
    deltas = [e["read"] - e["container"] for e in m["evidence"] if e.get("read") is not None]
    if offset_override is not None:
        offset, source = offset_override, "manual"
    elif m["quantize"] != "none":
        offset, source = 0.0, "quantized, offset 0"
    elif deltas:
        offset, source = max(deltas), "max of %d observation(s)" % len(deltas)
    else:
        offset, source = 0.0, ("as-is, no numeric reading from %d report(s)" % len(m["evidence"])) if m["evidence"] else "no observations, assuming 0"
    return {
        "name": name,
        "quantize": m["quantize"],
        "offset": offset,
        "offset_source": source,
        "n": len(m["evidence"]),
        "evidence": m["evidence"],
        "notes": m.get("notes", ""),
        "reading": lambda dur: q(dur + offset),
        "deltas": deltas,
    }


def bounds_for(rule, want, evidence):
    """Allowed READING window (lo, hi) for one platform under a rule.

    lo/hi may be None meaning unbounded. Derived only from the rule plus what the
    platform actually reported: a rejected reading above `want` proves the upper
    edge is at or below it; a rejected reading below `want` proves the lower edge
    is above it.
    """
    if rule == "at_least":
        return (want, None)
    if rule == "at_most":
        return (None, want)
    # rule == exact: the platform compared against `want` and every reported
    # reading is evidence about the window around it. A rejection just above
    # `want` caps the window; an acceptance above it proves the window at least
    # reaches that far. With nothing above `want`, the honest cap is `want`
    # itself: "16 seconds" is read as a ceiling until a platform shows otherwise.
    lo, hi = want, None
    accepted_above, rejected_above = [], []
    for e in evidence:
        r = e.get("read")
        if r is None or r <= want:
            continue
        (rejected_above if e.get("verdict") == "rejected" else accepted_above).append(r)
    if rejected_above:
        # a rejection is evidence that the window STOPS just before that number
        hi = min(rejected_above) - 1e-4
    elif accepted_above:
        hi = max(accepted_above)
    else:
        hi = want
    if hi < lo:
        hi = lo
    return (lo, hi)


STEP = 0.0005


def master_window(model, rule, want, span=6.0):
    """Scan masters at 0.5 ms and return the interval(s) whose reading is allowed."""
    lo_r, hi_r = bounds_for(rule, want, model["evidence"])
    if lo_r is None:
        lo_r = -1e9
    if hi_r is None:
        hi_r = 1e9
    start = max(0.01, want - span)
    end = want + span
    best = None
    n = int((end - start) / STEP)
    for i in range(n + 1):
        dur = start + i * STEP
        r = model["reading"](dur)
        ok = (lo_r - 1e-9 <= r) and (r <= hi_r + 1e-9)
        if ok:
            if best is None:
                best = [dur, dur]
            else:
                best[1] = dur
    return None if best is None else (best[0], best[1])


# ------------------------------------------------------------------- reporting

def fmt(x, nd=4):
    return "n/a" if x is None else ("%.*f" % (nd, x))


def cmd_check(args):
    info = measure(args.path)
    models = load_ledger()
    if not models:
        raise SystemExit("no ledger found. observations.json must sit next to vlen.py, "
                         "or run `vlen record --platform <name> ...` to start your own at %s" % USER_LEDGER)
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    off = args.offset
    print("file      %s" % os.path.basename(args.path))
    print("container %ss  frames %s @ %sfps  (%s x %s, %s, %s)"
          % (fmt(info["container"], 6), info["frames"] or info["frames_from_duration"],
             fmt(info["fps"], 3), info["width"], info["height"], info["pix_fmt"], info["vcodec"]))
    if info["audio_duration"]:
        gap = info["container"] - info["audio_duration"]
        print("audio     %ss  (container - audio = %+.3fs)%s"
              % (fmt(info["audio_duration"], 3), gap,
                 "  <-- audio ends early, check it is not a silent tail" if gap > 0.25 else ""))
    else:
        print("audio     none")
    print("faststart %s  size %.2f MB"
          % ({True: "yes", False: "NO (moov after mdat)", None: "unknown"}[info["faststart"]],
             info["size"] / 1e6))
    if args.want is None:
        return 0

    want = args.want
    rule = args.rule
    print("\nwant %.4fs  rule %s  (%s)"
          % (want, rule, {"at_least": "judge needs the reading >= want",
                          "at_most": "judge needs the reading <= want",
                          "exact": "judge needs the reading to land on want"}[rule]))
    print("\n%-11s %-9s %-9s %-8s %-7s %s"
          % ("platform", "reads", "verdict", "master lo", "master hi", "model"))
    windows = {}
    worst = 0
    for p in platforms:
        try:
            m = model_of(p, models, off)
        except SystemExit as exc:
            print("%-11s  skipped: %s" % (p, exc))
            continue
        r = m["reading"](info["container"])
        lo_r, hi_r = bounds_for(rule, want, m["evidence"])
        ok = (lo_r - 1e-9) <= r and (hi_r is None or r <= hi_r + 1e-9)
        w = master_window(m, rule, want)
        windows[p] = w
        mark = "PASS" if ok else "FAIL"
        if not ok:
            worst = 1
        label = "%s%s" % (m["quantize"] if m["quantize"] != "none" else "+%.4fs" % m["offset"], "")
        if m["quantize"] == "none":
            label = "+%.4fs @ %s" % (m["offset"], m["offset_source"]) if m["offset"] else "as-is @ %s" % m["offset_source"]
        else:
            label = "%s @ %s" % (m["quantize"], m["offset_source"])
        print("%-11s %-9s %-9s %-8s %-7s %s"
              % (p, fmt(r, 4), mark, fmt(w[0], 4) if w else "-", fmt(w[1], 4) if w else "-", label))

    known = [w for w in windows.values() if w]
    if known:
        lo = max(w[0] for w in known)
        hi = min(w[1] for w in known)
        print()
        if lo <= hi:
            margin = (hi - lo) / 2.0
            mid = (lo + hi) / 2.0
            print("master window for ALL listed platforms: %.4fs .. %.4fs  (%.1f ms wide)"
                  % (lo, hi, (hi - lo) * 1000))
            print("safest master: %.4fs  (worst-case margin %.1f ms)" % (mid, margin * 1000))
            if margin < 0.002:
                print("!! that window is a point or nearly one: nothing you can aim at")
                print("!! reliably. This is the case where a judge's own measure decides")
                print("!! and no amount of trimming proves anything. Test a different")
                print("!! want, or take the uncertain platform out of the plan.")
        else:
            print("master window: EMPTY. No single file satisfies every listed platform")
            print("under this rule with the current models. The models disagree by")
            print("%.1f ms; that gap is the thing to solve, not the file." % ((lo - hi) * 1000))

    thin = [p for p, m in ((p, windows[p]) for p in windows) if m and (m[1] - m[0]) < 0.002]
    if thin:
        print("\nthin windows (a few ms of room, so a re-cut is a coin toss): %s" % ", ".join(thin))
    unknown = [p for p in windows if models[p]["evidence"] and
               all(e.get("read") is None for e in models[p]["evidence"])]
    if unknown:
        print("no numeric reading ever reported by: %s -> their model is a guess"
              % ", ".join(unknown))
    return worst


def cmd_plan(args):
    info = measure(args.path)
    models = load_ledger()
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    want, rule = args.want, args.rule
    windows = []
    for p in platforms:
        m = model_of(p, models)
        w = master_window(m, rule, want)
        if w:
            windows.append((p, w))
    if not windows:
        print("no platform yields a feasible window")
        return 1
    lo = max(w[0] for _, w in windows)
    hi = min(w[1] for _, w in windows)
    if lo > hi:
        print("EMPTY window across %s: lo %.4f > hi %.4f" % (",".join(p for p, _ in windows), lo, hi))
        for p, w in windows:
            print("  %-11s %.4f .. %.4f" % (p, w[0], w[1]))
        return 1
    # aim at `want` itself, never pad "just to be safe": every extra millisecond
    # is a millisecond an integer-rounding judge can turn into too long.
    target = min(max(want, lo), hi)
    fps = info["fps"] or 30.0
    frames = int(round(target * fps))
    exact = frames / fps
    print("source %.4fs -> target %.4fs  (window %.4f..%.4f, width %.1f ms)"
          % (info["container"], exact, lo, hi, (hi - lo) * 1000))
    for p, w in windows:
        m = model_of(p, models)
        lo_r, hi_r = bounds_for(rule, want, m["evidence"])
        print("  %-11s reads %.4fs  (its own accepted window %.4f..%.4f)"
              % (p, m["reading"](exact), lo_r, hi_r))
    print("frames at %sfps: %d  -> container reads %.6fs" % (fmt(fps, 3), frames, exact))
    if exact > info["container"]:
        pad = exact - info["container"]
        print("\n# extend by %.3fs, then cut to the frame\n"
              "ffmpeg -i %s -vf \"tpad=stop_mode=clone:stop_duration=%.3f\" \\\n"
              "  -t %.6f -c:v libx264 -profile:v high -pix_fmt yuv420p "
              "-movflags +faststart -c:a copy %s"
              % (pad, args.path, pad + 0.2, exact, _out(args.path, exact)))
    else:
        print("\n# cut down to the frame\n"
              "ffmpeg -i %s -t %.6f -c:v libx264 -profile:v high -pix_fmt yuv420p "
              "-movflags +faststart -c:a copy %s"
              % (args.path, exact, _out(args.path, exact)))
    print("\n# then re-measure, and do not trust either number until you do:")
    print("vlen check %s --want %s --rule %s --platforms %s"
          % (_out(args.path, exact), want, rule, ",".join(platforms)))
    return 0


def _out(path, dur):
    root, ext = os.path.splitext(path)
    return "%s_%04d%s" % (root, int(round(dur * 1000)), ext)


def cmd_platforms(args):
    models = load_ledger()
    for name in sorted(models):
        m = model_of(name, models)
        print("%-12s reads = %s(container + %.4fs)   evidence: %d"
              % (name, m["quantize"] if m["quantize"] != "none" else "identity", m["offset"], m["n"]))
        if m["notes"]:
            print("%-12s   %s" % ("", m["notes"]))
        for e in m["evidence"]:
            print("%-12s   %s  want %s -> read %s -> %s %s"
                  % ("", e.get("date", "?"), e.get("want", "?"),
                     e.get("read", "not reported"), e.get("verdict"),
                     ("(%s)" % e["note"]) if e.get("note") else ""))
    return 0


def cmd_record(args):
    path = args.ledger or USER_LEDGER
    data = {"version": 1, "platforms": {}}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    slot = data["platforms"].setdefault(args.platform, {"quantize": args.quantize, "evidence": []})
    if args.quantize:
        slot["quantize"] = args.quantize
    entry = {"date": args.date, "want": args.want, "container": args.container,
             "read": args.read, "verdict": args.verdict}
    if args.note:
        entry["note"] = args.note
    slot.setdefault("evidence", []).append(entry)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    print("recorded %s: container %s -> read %s, %s (ledger %s)"
          % (args.platform, args.container, args.read, args.verdict, path))
    print("now `vlen platforms` shows the new offset. One observation is not a rule.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vlen", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="measure a file against a bounty's duration rule")
    c.add_argument("path")
    c.add_argument("--want", type=float, help="seconds the bounty asks for (16 for '16 seconds')")
    c.add_argument("--rule", choices=RULES, default="exact",
                   help="at_least = 'at least 16s', at_most = 'no more than 16s', exact = '16 seconds'")
    c.add_argument("--platforms", default="instagram,youtube,tiktok,facebook")
    c.add_argument("--offset", type=float, default=None,
                   help="force one offset for every platform (for a guess you want to test)")
    c.set_defaults(func=cmd_check)

    p = sub.add_parser("plan", help="compute the master duration and the ffmpeg command")
    p.add_argument("path")
    p.add_argument("--want", type=float, required=True)
    p.add_argument("--rule", choices=RULES, default="exact")
    p.add_argument("--platforms", default="instagram,youtube,tiktok,facebook")
    p.set_defaults(func=cmd_plan)

    s = sub.add_parser("platforms", help="show the models and the evidence behind them")
    s.set_defaults(func=cmd_platforms)

    r = sub.add_parser("record", help="log what a platform actually reported")
    r.add_argument("--platform", required=True)
    r.add_argument("--container", type=float, required=True, help="ffprobe duration of the file")
    r.add_argument("--read", type=float, default=None, help="seconds the platform reported")
    r.add_argument("--verdict", required=True, choices=("accepted", "rejected"))
    r.add_argument("--want", type=float, default=None)
    r.add_argument("--quantize", choices=("none", "ceil", "floor", "round"), default=None)
    r.add_argument("--date", default=None)
    r.add_argument("--note", default=None)
    r.add_argument("--ledger", default=None)
    r.set_defaults(func=cmd_record)

    args = ap.parse_args(argv)
    if args.cmd == "record" and args.date is None:
        import datetime
        args.date = datetime.date.today().isoformat()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
