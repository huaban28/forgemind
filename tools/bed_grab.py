#!/usr/bin/env python3
"""Fail-closed bed snapshot grab via go2rtc frame API (Eufy T8410).

2026-12-17 on-demand change (the operator approved): default source is go2rtc
http://127.0.0.1:1984/api/frame.jpeg?src=garage on the NAS. go2rtc is the
SOLE RTSP client to the camera and connects only while a consumer is
attached; Frigate garage camera is config-disabled (no 24/7 pull, no
garage event recording). Direct RTSP (--env) is legacy/emergency only and
must NOT be used for the garage camera in automation -- a second direct
client bypasses the single-consumer rule.

Prepared 2026-12-17 while waiting for the operator to enable NAS (RTSP) in the
Eufy app. Design rules, from the Claude/Codex review:
- The RTSP URL (with its generated user/pass) lives ONLY in a 0600 env
  file on the NAS, never in this repo, chat, or logs. Output redacts it.
- Every check fails closed: nonzero ffmpeg exit, timeout, missing /
  stale / tiny / non-JPEG file, or a frame byte-identical to the
  previous grab all mean "no usable frame", never "bed is clear".
- This script only captures evidence. Bed-clear judgment happens
  elsewhere (your agent vision + gate reference diff), never here.

Usage on NAS (default, go2rtc on-demand):
  bed_grab.py --out /path/bed.jpg [--prev /path/prev.jpg] [--stream garage]
  bed_grab.py --probe
Legacy direct RTSP (explicit only, not for garage automation):
  bed_grab.py --env /path/rtsp.env --out /path/bed.jpg

rtsp.env format (chmod 600):  RTSP_URL=<your camera RTSP URL with credentials>
"""
import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MIN_BYTES = 30_000          # assessment.md: size >~30 KB for a real 1080p frame
MAX_AGE_S = 30              # frame must be this fresh at check time
FFMPEG_TIMEOUT_S = 25


def redact(url: str) -> str:
    if "@" in url:
        scheme, rest = url.split("://", 1) if "://" in url else ("", url)
        host = rest.rsplit("@", 1)[1]
        return f"{scheme}://***@{host}" if scheme else f"***@{host}"
    return "***"


def load_url(env_path: str) -> str:
    mode = stat.S_IMODE(os.stat(env_path).st_mode)
    if mode & 0o077:
        raise SystemExit(f"refusing: {env_path} mode {oct(mode)} is group/world accessible; chmod 600 it")
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("RTSP_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit(f"refusing: no RTSP_URL in {env_path}")


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_frame(path: str, prev: str | None, started: float) -> dict:
    """Return evidence dict, or raise SystemExit (fail closed)."""
    if not os.path.exists(path):
        raise SystemExit("fail-closed: no frame file produced")
    st = os.stat(path)
    if st.st_size < MIN_BYTES:
        raise SystemExit(f"fail-closed: frame too small ({st.st_size} B < {MIN_BYTES} B)")
    if st.st_mtime < started - 1 or time.time() - st.st_mtime > MAX_AGE_S:
        raise SystemExit("fail-closed: frame is stale")
    with open(path, "rb") as fh:
        head = fh.read(2)
        fh.seek(-2, os.SEEK_END)
        tail = fh.read(2)
    if head != b"\xff\xd8" or tail != b"\xff\xd9":
        raise SystemExit("fail-closed: not a complete JPEG (bad SOI/EOI)")
    digest = sha256_of(path)
    if prev and os.path.exists(prev) and sha256_of(prev) == digest:
        raise SystemExit("fail-closed: frame identical to previous grab (frozen stream?)")
    return {"path": path, "bytes": st.st_size, "sha256": digest,
            "mtime": int(st.st_mtime)}


GO2RTC_TIMEOUT_S = 15
MAX_FRAME_BYTES = 5_000_000


def fetch_go2rtc_frame(base: str, stream: str) -> bytes:
    """One on-demand frame. Fail closed, bounded time/size, no creds involved."""
    url = base.rstrip("/") + "/api/frame.jpeg?src=" + urllib.parse.quote(stream)
    req = urllib.request.Request(url, headers={"User-Agent": "bed-grab/2"})
    try:
        with urllib.request.urlopen(req, timeout=GO2RTC_TIMEOUT_S) as r:
            if r.status != 200:
                raise SystemExit(f"fail-closed: go2rtc frame HTTP {r.status}")
            data = r.read(MAX_FRAME_BYTES + 1)
    except SystemExit:
        raise
    except Exception as e:  # timeout / refused / wedged camera upstream
        raise SystemExit(f"fail-closed: go2rtc frame fetch failed ({type(e).__name__})")
    if len(data) > MAX_FRAME_BYTES:
        raise SystemExit("fail-closed: frame too large")
    return data


def jpeg_dims(data: bytes):
    """(width, height) from JPEG SOF marker, or (None, None)."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if seg < 2:
            break
        i += 2 + seg
    return None, None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--env", help="LEGACY direct RTSP: 0600 file containing RTSP_URL= (not for garage automation)")
    ap.add_argument("--stream", default="garage", help="go2rtc stream name (default garage)")
    ap.add_argument("--go2rtc-base", default="http://127.0.0.1:1984", help="go2rtc API base (NAS localhost)")
    ap.add_argument("--out", help="output JPEG path")
    ap.add_argument("--prev", help="previous frame path (identical = fail closed)")
    ap.add_argument("--probe", action="store_true", help="ffprobe stream info only")
    args = ap.parse_args()

    if not args.env:
        started = time.time()
        data = fetch_go2rtc_frame(args.go2rtc_base, args.stream)
        if len(data) < MIN_BYTES:
            raise SystemExit(f"fail-closed: frame too small ({len(data)} B < {MIN_BYTES} B)")
        if data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
            raise SystemExit("fail-closed: not a complete JPEG (bad SOI/EOI)")
        w, h = jpeg_dims(data)
        if args.probe:
            print(json.dumps({"source": f"go2rtc:{args.stream}", "codec": "jpeg",
                              "width": w, "height": h, "bytes": len(data)}))
            return 0
        if not args.out:
            ap.error("--out is required unless --probe")
        tmp = args.out + ".tmp.jpg"
        with open(tmp, "wb") as fh:
            fh.write(data)
        evidence = check_frame(tmp, args.prev, started)
        os.replace(tmp, args.out)
        evidence.update({"path": args.out, "source": f"go2rtc:{args.stream}",
                         "width": w, "height": h,
                         "grab_s": round(time.time() - started, 2)})
        print(json.dumps(evidence))
        return 0

    url = load_url(args.env)
    if args.probe:
        cmd = ["ffprobe", "-hide_banner", "-loglevel", "error",
               "-rtsp_transport", "tcp", "-show_streams", "-of", "json", url]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=FFMPEG_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise SystemExit("fail-closed: ffprobe timed out")
        if r.returncode != 0:
            raise SystemExit(f"fail-closed: ffprobe exit {r.returncode}")
        streams = json.loads(r.stdout or "{}").get("streams", [])
        video = [s for s in streams if s.get("codec_type") == "video"]
        if not video:
            raise SystemExit("fail-closed: no video stream")
        v = video[0]
        print(json.dumps({"source": redact(url), "codec": v.get("codec_name"),
                          "width": v.get("width"), "height": v.get("height")}))
        return 0

    if not args.out:
        ap.error("--out is required unless --probe")
    tmp = args.out + ".tmp.jpg"
    started = time.time()
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-rtsp_transport", "tcp", "-timeout", "10000000",
           "-i", url, "-t", "2", "-update", "1", "-q:v", "2", "-y", tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=FFMPEG_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise SystemExit("fail-closed: ffmpeg timed out")
    if r.returncode != 0:
        # Never echo stderr: it can contain the full RTSP URL with password.
        raise SystemExit(f"fail-closed: ffmpeg exit {r.returncode} (stderr withheld, may contain credentials)")
    evidence = check_frame(tmp, args.prev, started)
    os.replace(tmp, args.out)  # atomic publish, gate never sees a partial file
    evidence["path"] = args.out
    evidence["source"] = redact(url)
    evidence["grab_s"] = round(time.time() - started, 2)
    print(json.dumps(evidence))
    return 0


if __name__ == "__main__":
    sys.exit(main())
