"""Narezki: clips of the most watched Russian-speaking Twitch channels -> checks -> Claude picks the best -> 9:16 mp4 with hook title and subtitles -> Buffer (TikTok).
python run.py. No Twitch API key: the channel list (with average viewers) is refreshed on every run from the TwitchTracker Russian ranking, clips are listed and
downloaded with yt-dlp.
Selection: a clip's score = its views / the channel's average viewers x freshness (age) x the channel's multiplier learned from our own TikTok views (learn.py: Buffer post
metrics refreshed at every run, or a manual views.csv `clip_id,views`); one clip per channel,
a channel that was posted in the last channel_cooldown_hours is skipped; the best `shortlist` clean clips (nudity check + transcript) go to Claude, which picks
the funniest/most surprising, writes the hook and cuts the clip to its best 12-35 s (start/end from the timed transcript), seeing the best/worst of our past posts. No Claude (no CLI/token/answer) = the best score with the viewers' title.
Env: BUFFER_API_KEY, CLOUDINARY_CLOUD_NAME/API_KEY/API_SECRET, CLAUDE_CODE_OAUTH_TOKEN (optional).
NAREZKI_DAILY = 1 (set by the cron runs) posts only what today's slots still owe (config daily_slots, tz_offset), see quota.py.
NAREZKI_BUFFER = plan (default for anything unknown: lists the ranked candidates, downloads and sends nothing) | local (renders into out/, sends nothing, writes no state)
                 | draft | queue | now (Buffer). NAREZKI_COUNT overrides per_run.
Dedup: state.json (committed by the workflow) remembers every clip that was posted, failed or rejected, so nothing is checked or sent twice."""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import curate
import learn
import media
import quota
from buffer_api import Buffer, BufferError, Cloudinary

ROOT = Path(__file__).parent
STATE = ROOT / "state.json"
MODES = ("plan", "local", "draft", "queue", "now")
POSTED = ("draft", "queue", "now")


def parse_ranking(html):
    """{login: average viewers} of the TwitchTracker table, in rank order."""
    return {m[0]: int(m[1]) for m in re.findall(r'<td>#\d+</td>\s*<td>\s*<a href="/(\w+)".*?class="color-viewers"><span class="to-number">(\d+)</span>', html, re.S)}


def channels(cfg):
    """-> (channel list, {login: avg viewers}). cfg.channels (manual + fallback) plus the current top of the ranking; blocked words removed.
    shortcut: if the ranking site blocks the runner (Cloudflare) only cfg.channels is used (average viewers then default_avg), upgrade to another source then."""
    ranking = {}
    try:
        r = requests.get(cfg["ranking_url"], headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
        ranking = parse_ranking(r.text)
    except requests.RequestException as e:
        print(f"ranking unavailable ({str(e)[:80]}), using config channels only")
    if not ranking:  # the runner is often blocked (403): the snapshot of the ranking kept in config.json (avg_viewers) stands in, refresh it by hand now and then
        ranking = dict(cfg.get("avg_viewers", {}))
        print(f"ranking gave no channels, using the saved snapshot ({len(ranking)} channels) and config channels")
    top = list(ranking)[:cfg["ranking_top"]]
    allowed = [c for c in dict.fromkeys(cfg["channels"] + top) if not any(w in c.lower() for w in cfg["block_words"])]
    print(f"channels ({len(allowed)}): {', '.join(allowed)}")
    return allowed, ranking


def list_clips(channel, rng):
    """Most popular clips of a channel in range 24hr|7d|30d (yt-dlp, flat). A channel without clips or an error gives []."""
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-J", "--flat-playlist", "--playlist-end", "10",
                        f"https://www.twitch.tv/{channel}/clips?filter=clips&range={rng}"],
                       capture_output=True, text=True, encoding="utf-8", env=dict(os.environ, PYTHONUTF8="1"))
    if r.returncode:
        return []
    return [dict(e, channel=channel) for e in json.loads(r.stdout).get("entries", [])]


def pick(clips, seen, cfg):
    """Every new clip that is long and popular enough with a clean title."""
    return [c for c in clips if c["id"] not in seen and (c.get("duration") or 0) >= cfg["min_sec"] and (c.get("view_count") or 0) >= cfg["min_views"]
            and not any(w in (c.get("title") or "").lower() for w in cfg["bad_title_words"])]


def freshness(clip, cfg, now):
    """1 for a brand new clip, 0.5 at `fresh_hours` old: what is being watched right now beats last week's hit. 1 when the age is unknown."""
    ts = clip.get("timestamp")
    return 1.0 if not ts else 1 / (1 + max(now.timestamp() - ts, 0) / 3600 / cfg.get("fresh_hours", 72))


def rank(clips, state, cfg, avg, now, factors=None):
    """New clips scored by views / channel average viewers x freshness x the channel's multiplier learned from our own TikTok views (learn.py),
    best clip per channel, channels posted within the cooldown skipped. Best score first."""
    since = now - timedelta(hours=cfg["channel_cooldown_hours"])
    cool = {v.get("channel") for v in state.values() if v.get("status") in POSTED and datetime.fromisoformat(v["at"]) > since}
    factors, best = factors or {}, {}
    for c in sorted((dict(c, score=c["view_count"] / max(avg.get(c["channel"], cfg["default_avg"]), cfg["min_avg"])
                          * freshness(c, cfg, now) * factors.get(c["channel"], 1.0))
                     for c in pick(clips, state, cfg) if c["channel"] not in cool), key=lambda c: -c["score"]):
        best.setdefault(c["channel"], c)
    return list(best.values())


def caption(clip, cfg, hook=None, part=None):
    """part = (series title, i, n) puts '<title> · часть i/n' on top."""
    head = f"{part[0]} · часть {part[1]}/{part[2]}\n" if part else ""
    return f"{head}{hook or clip.get('title') or ''}\n\n🎮 {clip['channel']} (Twitch)\n\n{cfg['hashtags']}"[:2200]


def pending_parts(state, cfg, now):
    """Parts of series that are rendered and uploaded but not posted yet (status 'series'), oldest series first, in watching order. A series older than
    series_ttl_hours is dropped: a half-told story from last week is not worth posting. -> [(clip id, record)]"""
    since = now - timedelta(hours=cfg.get("series_ttl_hours", 72))
    live = [(k, v) for k, v in state.items() if v.get("status") == "series" and v.get("pending") and datetime.fromisoformat(v["series"]["created"]) > since]
    return sorted(live, key=lambda kv: (kv[1]["series"]["created"], kv[1]["series"]["i"]))


def series_recent(state, cfg, now):
    """True when a series was started within series_every_hours (series are a seasoning, not every day's menu)."""
    since = now - timedelta(hours=cfg.get("series_every_hours", 72))
    return any(datetime.fromisoformat(v["series"]["created"]) > since for v in state.values() if v.get("series"))


def download(url, folder):
    subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "-o", str(Path(folder) / "src.%(ext)s"), url], check=True)
    return next(Path(folder).glob("src.*"))


def prepare(c, cfg, folder):
    """Download, nudity check, transcript. -> (src, words, None) or (None, None, 'nsfw')."""
    src = download(c["url"], folder)
    if media.nsfw_clip(src, c["duration"], folder, cfg["nsfw_score"]):
        return None, None, "nsfw"
    return src, media.words_of(src, cfg["whisper_model"], cfg["language"]), None


def main(env=os.environ):
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    mode = (env.get("NAREZKI_BUFFER") or "draft").strip().lower()
    mode = mode if mode in MODES else "plan"  # a typo must never turn into real publishing
    now, n = datetime.now(timezone.utc), int(env.get("NAREZKI_COUNT") or cfg["per_run"])
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    if env.get("NAREZKI_DAILY") and mode in POSTED:  # scheduled run: post only what the day still owes, one clip per run (a late day catches up hour by hour)
        owed = quota.due(state, cfg, now)
        print(f"daily quota: {owed} clip(s) owed")
        if not owed:
            return 0
        n = min(n, owed)
    if mode in POSTED:
        buf = Buffer(env["BUFFER_API_KEY"])
        ch = buf.tiktok_channel()
        cloud = Cloudinary(env["CLOUDINARY_CLOUD_NAME"], env["CLOUDINARY_API_KEY"], env["CLOUDINARY_API_SECRET"])
        try:  # views of the clips we posted: they steer the channel multipliers and Claude's prompt. Never blocks a post
            touched = learn.refresh(state, buf.sent_metrics(ch["org"], ch["id"]), now, ROOT / "views.csv")
            STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"stats refreshed for {touched} posts")
        except (BufferError, KeyError, TypeError, ValueError) as e:
            print(f"stats not refreshed ({type(e).__name__}: {str(e)[:120]})")
    done = failed = 0

    def write_state():
        if mode != "local":  # a local test run never touches the state the schedule relies on
            STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

    if mode in POSTED:  # the next parts of a series that is being told come before any new clip
        for cid, rec in pending_parts(state, cfg, now):
            if n <= 0:
                break
            p = rec.pop("pending")
            try:
                rec.update(status=mode, post_id=buf.create_post(ch["id"], p["text"], p["url"], mode), at=now.isoformat())
                done += 1
            except BufferError as e:
                rec.update(status="error", error=f"{type(e).__name__}: {str(e)[:150]}", at=now.isoformat())  # never retried: a half-done post must not duplicate
                failed += 1
            write_state()
            n -= 1
            print(f"series part {rec['series']['i']}/{rec['series']['n']} of «{rec['series']['title']}': {rec['status']}")
        if n <= 0:
            print(f"done={done} failed={failed}")
            return 1 if failed else 0
    factors, lessons = learn.channel_factors(state, now), learn.lessons(state, now)
    print(f"learned channel multipliers: { {k: round(v, 2) for k, v in factors.items()} or 'none yet'}")
    chans, avg = channels(cfg)
    ranked, clips = [], {}
    for rng in cfg["ranges"]:  # the freshest range first, the next one only while there are fewer candidates than the shortlist
        clips.update({c["id"]: c for ch in chans for c in list_clips(ch, rng)})
        ranked = rank(list(clips.values()), state, cfg, avg, now, factors)
        if len(ranked) >= cfg["shortlist"]:
            break
    print(f"mode={mode} candidates={len(ranked)}")
    if mode == "plan" or not ranked:
        for c in ranked[:cfg["shortlist"]]:
            print(f"- {c['id']} {c['channel']} score {c['score']:.1f} ({c['view_count']} views) {c['duration']}s: {c.get('title')}")
        return 0

    def save(c, **rec):
        state[c["id"]] = dict(rec, channel=c["channel"], title=c.get("title"), at=now.isoformat())
        write_state()

    with tempfile.TemporaryDirectory() as work:
        ready = []  # clean clips with their transcript. shortcut: clips that were checked but not picked are checked again next run, cache them if the runs get slow
        for c in ranked[:cfg["max_tries"]]:
            if len(ready) == cfg["shortlist"]:
                break
            folder = Path(work) / str(c["id"])
            folder.mkdir()
            try:
                src, words, why = prepare(c, cfg, folder)
            except (subprocess.CalledProcessError, OSError, StopIteration) as e:
                print(f"- {c['channel']} {c['id']}: skipped, {type(e).__name__}")  # not recorded: may be a passing download error
                continue
            print(f"- {c['channel']} {c['id']} score {c['score']:.1f}: {why or 'ok'}")
            if why:
                save(c, status="rejected", why=why)
            else:
                ready.append(dict(c, src=src, folder=folder, words=words, text=" ".join(w[2] for w in words)))
        if not ready:
            print("no clean clips this run")
            return 0
        byid = {str(c["id"]): c for c in ready}

        def render(cid, hook, trim, label=None):
            """-> (path, final length). The mp4 goes to out/ in local mode, otherwise to the temp folder (Cloudinary keeps it for Buffer)."""
            c = byid[cid]
            dst = ROOT / "out" / f"{c['channel']}_{cid}.mp4" if mode == "local" else Path(work) / f"{cid}.mp4"
            dst.parent.mkdir(exist_ok=True)
            start, end = trim or (0.0, None)
            media.render(c["src"], dst, c["folder"], hook or c.get("title") or "", label or c["channel"], c["words"], c["duration"], start, end)
            return dst, round((trim[1] - trim[0]) if trim else c["duration"], 1)

        if cfg.get("series") and n >= 1 and len(ready) >= 2 and not pending_parts(state, cfg, now) and not series_recent(state, cfg, now):
            try:  # a theme that joins 2-3 clips: part 1 goes out now, the rest in the next slots (pending in state.json)
                found = curate.group(ready, cfg, lessons=lessons)
            except (RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as e:
                found = None
                print(f"no series ({type(e).__name__}: {str(e)[:100]})")
            if not found:
                print("no series: Claude found no common theme among the clips")
            else:
                title, parts = found
                print(f"series «{title}»:", [(cid, hook, trim) for cid, hook, trim in parts])
                sid, N, made = f"s{parts[0][0]}", len(parts), []
                try:
                    for i, (cid, hook, trim) in enumerate(parts, 1):
                        dst, length = render(cid, hook, trim, f"{byid[cid]['channel']} · часть {i}/{N}")
                        made.append((cid, hook, trim, length, dst, None if mode == "local" else cloud.upload(dst, f"narezki/{cid}")))
                except (BufferError, subprocess.CalledProcessError, OSError, ValueError) as e:
                    made = []  # nothing was posted or saved yet: the clips stay candidates and are posted one by one below
                    print(f"series dropped ({type(e).__name__}: {str(e)[:120]})")
                if made:
                    def part_rec(i, cid, hook, trim, length):
                        return dict(hook=hook, trim=trim, duration=length, score=round(byid[cid]["score"], 2),
                                    series=dict(id=sid, title=title, i=i, n=N, created=now.isoformat()))
                    for i, (cid, hook, trim, length, dst, url) in enumerate(made, 1):
                        c = byid[cid]
                        text = caption(c, cfg, hook, (title, i, N))
                        if mode == "local":
                            print(f"  -> {dst}  part {i}/{N} hook: {hook}  trim: {trim}")
                        elif i == 1:
                            try:
                                save(c, status=mode, post_id=buf.create_post(ch["id"], text, url, mode), **part_rec(i, cid, hook, trim, length))
                            except BufferError as e:
                                failed += 1
                                save(c, status="error", error=f"{type(e).__name__}: {str(e)[:150]}")
                                print(f"  FAILED {cid}: {e}")
                                break  # the series is not told without its first part: the other clips stay candidates
                        else:
                            save(c, status="series", pending=dict(url=url, text=text), **part_rec(i, cid, hook, trim, length))
                    else:
                        done += 1
                    n -= 1
                    for cid, *_ in made:
                        del byid[cid]
                    ready = [c for c in ready if str(c["id"]) in byid]
        if n <= 0 or not ready:
            print(f"done={done} failed={failed}")
            return 1 if failed else 0
        try:
            picks = curate.choose(ready, n, cfg, lessons=lessons)
            print("claude picked:", picks)
        except (RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as e:
            print(f"claude unavailable ({type(e).__name__}: {str(e)[:100]}), using the best score")
            picks = [(str(c["id"]), None, None) for c in ready[:n]]
        for cid, hook, trim in picks:
            c = byid[cid]
            try:
                dst, length = render(cid, hook, trim)
                if mode == "local":
                    print(f"  -> {dst}  hook: {hook}  trim: {trim}")
                else:
                    save(c, status=mode, hook=hook, trim=trim, duration=length, score=round(c["score"], 2),
                         post_id=buf.create_post(ch["id"], caption(c, cfg, hook), cloud.upload(dst, f"narezki/{cid}"), mode))
                done += 1
            except (BufferError, subprocess.CalledProcessError, OSError, ValueError) as e:
                failed += 1
                save(c, status="error", error=f"{type(e).__name__}: {str(e)[:150]}")  # kept: never auto-retried, a half-done post must not duplicate
                print(f"  FAILED {cid}: {type(e).__name__}: {str(e)[:150]}")
    print(f"done={done} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
