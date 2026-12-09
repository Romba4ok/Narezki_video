import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import curate  # noqa: E402
import media  # noqa: E402
import run  # noqa: E402

CFG = {"min_sec": 15, "min_views": 100, "hashtags": "#x", "bad_title_words": ["18+", "стриптиз"], "default_avg": 5000, "min_avg": 500, "channel_cooldown_hours": 24}
NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)


def clip(i, dur=30, views=500, title="t", channel="x"):
    return {"id": i, "duration": dur, "view_count": views, "title": title, "channel": channel}


def test_pick_skips_seen_short_unpopular_and_dirty_titles():
    clips = [clip("seen"), clip("short", dur=5), clip("low", views=5), clip("dirty", title="Клуб СТРИПТИЗ"), clip("a")]
    assert [c["id"] for c in run.pick(clips, {"seen": {}}, CFG)] == ["a"]


def test_rank_scores_by_views_per_channel_average_one_per_channel_and_cooldown():
    clips = [clip("big", views=9000, channel="big"), clip("small", views=1500, channel="small"), clip("small2", views=1400, channel="small"),
             clip("cool", views=99999, channel="cool")]
    state = {"old": {"status": "now", "channel": "cool", "at": (NOW - timedelta(hours=3)).isoformat()}}
    r = run.rank(clips, state, CFG, {"big": 50000, "small": 1000, "cool": 100}, NOW)
    assert [c["id"] for c in r] == ["small", "big"]  # 1.5 beats 0.18; one clip per channel; "cool" posted 3 h ago


def test_caption_uses_hook_and_fits_tiktok_limit():
    assert run.caption(clip("a"), CFG, "Хук!").startswith("Хук!")
    assert len(run.caption(clip("a", title="t" * 3000), CFG)) == 2200


def test_parse_ranking_gives_average_viewers_in_rank_order():
    html = ('<a href="/games">g</a><tr><td>#1</td><td> <a href="/honeymad"><img></a></td><td><a href="/honeymad">HoneyMad</a></td>'
            '<td class="color-viewers"><span class="to-number">135979</span></td></tr>'
            '<tr><td>#2</td><td>\n<a href="/strogo"></a></td><td class="color-viewers"><span class="to-number">26193</span></td></tr>')
    assert run.parse_ranking(html) == {"honeymad": 135979, "strogo": 26193}


ITEMS = [{"id": 1, "channel": "a", "view_count": 5, "score": 1.0, "duration": 20, "title": "t", "text": "x"},
         {"id": 2, "channel": "b", "view_count": 5, "score": 0.5, "duration": 20, "title": "t", "text": "y"}]


def test_choose_validates_claude_answer_and_fills_up_to_n():
    cfg = {}
    ok = lambda p, c: '```json\n{"picks":[{"id":"2","hook":"«Он не ожидал»"},{"id":"99","hook":"чужой"}]}\n```'  # noqa: E731
    assert curate.choose(ITEMS, 2, cfg, ok) == [("2", "Он не ожидал", None), ("1", None, None)]  # unknown id dropped, quotes stripped, filled by score
    swear = lambda p, c: '{"picks":[{"id":"1","hook":"ну и хуйня"}]}'  # noqa: E731
    assert curate.choose(ITEMS, 1, cfg, swear) == [("1", None, None)]  # a swearing hook is not used
    with pytest.raises(ValueError):
        curate.choose(ITEMS, 1, cfg, lambda p, c: "не знаю")


def test_nsfw_blocks_exposed_but_allows_covered_and_low_scores():
    d = lambda c, s: [{"class": c, "score": s}]  # noqa: E731
    assert media.is_nsfw(d("FEMALE_BREAST_EXPOSED", 0.6), 0.3)
    assert not media.is_nsfw(d("FEMALE_BREAST_COVERED", 0.9), 0.3)
    assert not media.is_nsfw(d("BUTTOCKS_EXPOSED", 0.2), 0.3)


def test_ass_has_title_channel_and_chunked_subtitles_and_no_ass_injection():
    a = media.ass("hi {\\b1}\nthere", "chan", [(0.0, 0.5, "a"), (0.5, 1.0, "b"), (1.0, 1.5, "c")], 5, per_chunk=2)
    assert a.count("Dialogue:") == 4 and "0:00:00.00,0:00:01.00,Sub,,0,0,0,,a b" in a and "{\\b1}" not in a


def test_ass_drops_late_words_and_caps_long_chunks_and_censors():
    a = media.ass("t", "c", [(0.0, 9.0, "уёбища"), (9.5, 9.9, "ok"), (36.1, 36.5, "late")], 36, per_chunk=1)
    subs = [line for line in a.splitlines() if ",Sub," in line]
    assert len(subs) == 2 and subs[0].endswith("у*****") and "0:00:01.10" in subs[0] and "late" not in a  # 0.6*1+0.5 s cap


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_render_makes_1080x1920_with_sound_and_subtitles(tmp_path):
    src, dst = tmp_path / "in.mp4", tmp_path / "out.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=1280x720:d=2", "-f", "lavfi", "-i", "sine=d=2",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", str(src)], check=True)
    media.render(src, dst, tmp_path, "Привет мир", "kanal", [(0.2, 0.8, "тест"), (0.8, 1.5, "слова")], 2)  # raises when not 1080x1920 with audio


QCFG = {"daily_slots": [12, 17, 21], "tz_offset": 5}


def utc(day, hour):  # a UTC moment; local (Almaty) time is +5 h
    return datetime(2026, 12, day, hour, 5, tzinfo=timezone.utc)


def posted(at, status="now"):
    return {"status": status, "at": at.isoformat()}


def test_quota_catches_up_missed_slots_and_stops_at_three_a_day():
    import quota
    assert quota.due({}, QCFG, utc(9, 6)) == 0  # 11:05 local, the first slot has not started
    assert quota.due({}, QCFG, utc(9, 7)) == 1  # 12:05
    assert quota.due({}, QCFG, utc(9, 17)) == 3  # 22:05, nothing posted all day: three are owed (posted one per run)
    state = {"a": posted(utc(9, 7)), "b": posted(utc(9, 12))}
    assert quota.due(state, QCFG, utc(9, 13)) == 0  # 18:05, two slots, two posts
    assert quota.due(state, QCFG, utc(9, 16)) == 1  # 21:05
    state["c"] = posted(utc(9, 16))
    assert quota.due(state, QCFG, utc(9, 18)) == 0  # 3 posts, the day is done


def test_quota_ignores_errors_rejections_and_other_days_and_uses_local_date():
    import quota
    state = {"e": posted(utc(9, 7), "error"), "r": posted(utc(9, 7), "rejected"), "y": posted(utc(8, 8))}
    assert quota.due(state, QCFG, utc(9, 7)) == 1
    late = {"z": posted(utc(8, 20))}  # 01:05 local on the 9th: counts for the 9th, not the 8th
    assert quota.due(late, QCFG, utc(9, 7)) == 0


WORDS = [(0.5, 1.0, "ну"), (1.0, 1.4, "смотри"), (6.0, 6.5, "вот"), (6.5, 7.2, "это"), (12.0, 12.5, "ахах")]


def test_transcript_has_timecodes_per_phrase():
    assert curate.transcript(WORDS) == "[0.5] ну смотри [6.0] вот это [12.0] ахах"


def test_choose_accepts_only_a_sane_trim_and_only_with_speech():
    items = [dict(ITEMS[0], duration=40, words=WORDS), dict(ITEMS[1], duration=40)]
    ans = lambda p, c: '{"picks":[{"id":"1","hook":"Хук хук","start":5,"end":25.5},{"id":"2","hook":"Хук два","start":5,"end":25}]}'  # noqa: E731
    assert curate.choose(items, 2, {}, ans) == [("1", "Хук хук", (5.0, 25.5)), ("2", "Хук два", None)]  # no speech: no trim
    assert curate.valid_trim(0, 40, 40) is None  # the whole clip is not a cut
    assert curate.valid_trim(10, 14, 40) is None  # too short
    assert curate.valid_trim("a", 20, 40) is None and curate.valid_trim(-3, 20, 40) == (0.0, 20.0)
    assert curate.valid_trim(10, 99, 40) == (10.0, 40.0)  # the end is clamped to the clip


def test_choose_puts_lessons_into_the_prompt():
    seen = []
    curate.choose(ITEMS, 1, {}, lambda p, c: seen.append(p) or '{"picks":[{"id":"1","hook":"Хук хук"}]}', lessons="ИТОГИ-ТУТ")
    assert "ИТОГИ-ТУТ" in seen[0]


def test_media_window_shifts_words_and_drops_those_cut_by_the_edge():
    assert media.window(WORDS, 5, 8) == [(1.0, 1.5, "вот"), (1.5, 2.2, "это")]


def test_render_trims_to_the_window(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    src, dst = tmp_path / "s.mp4", tmp_path / "d.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=640x360:d=6", "-f", "lavfi", "-i", "sine=d=6", "-shortest", str(src)], check=True)
    media.render(src, dst, tmp_path, "Хук", "kanal", [(3.2, 3.8, "тест")], 6, 2.0, 5.0)
    d = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(dst)], capture_output=True, text=True).stdout)
    assert 2.7 < d < 3.4


def test_freshness_prefers_new_clips_and_ignores_unknown_age():
    cfg = {"fresh_hours": 72}
    assert run.freshness({}, cfg, NOW) == 1.0
    new, old = {"timestamp": NOW.timestamp() - 3600}, {"timestamp": NOW.timestamp() - 72 * 3600}
    assert run.freshness(new, cfg, NOW) > 0.98 and abs(run.freshness(old, cfg, NOW) - 0.5) < 1e-9


def test_rank_uses_learned_channel_factor():
    clips = [clip("a", views=1000, channel="a"), clip("b", views=1000, channel="b")]
    r = run.rank(clips, {}, CFG, {"a": 1000, "b": 1000}, NOW, {"b": 1.5})
    assert [c["id"] for c in r] == ["b", "a"]


def rec(channel, views, hours_ago=48, **kw):
    return dict({"status": "now", "channel": channel, "hook": f"h-{channel}", "at": (NOW - timedelta(hours=hours_ago)).isoformat(),
                 "stats": {"views": views}}, **kw)


def test_learn_channel_factors_reward_channels_with_more_views_and_need_data():
    import learn
    assert learn.channel_factors({"x": rec("a", 10)}, NOW) == {}  # too little data
    state = {str(i): rec("good", 1000) for i in range(3)} | {str(i + 9): rec("bad", 100) for i in range(3)} | {"new": rec("fresh", 99999, hours_ago=2)}
    f = learn.channel_factors(state, NOW)
    assert f["good"] > 1 > f["bad"] and "fresh" not in f  # a post younger than 24 h is not a verdict yet
    assert 0.6 <= f["bad"] and f["good"] <= 1.6


def test_learn_lessons_list_best_and_worst_only_with_enough_posts():
    import learn
    assert learn.lessons({str(i): rec("a", i) for i in range(5)}, NOW) == ""
    state = {str(i): rec(f"c{i}", i * 100, trim=[2, 20] if i == 7 else None, duration=18) for i in range(8)}
    text = learn.lessons(state, NOW)
    assert "c7" in text and "вырезано 2-20 с" in text and "Лучшие" in text and "Худшие" in text


def test_learn_refresh_writes_metrics_and_manual_views(tmp_path):
    import learn
    state = {"1": {"post_id": "p1", "status": "now"}, "2": {"post_id": "p2", "status": "now"}, "3": {"post_id": "p3", "status": "now"}}
    (tmp_path / "views.csv").write_text("clip_id,views\n2,777\n", encoding="utf-8")
    n = learn.refresh(state, {"p1": {"views": 5.0, "averagetimewatched": 7.0}}, NOW, tmp_path / "views.csv")
    assert n == 2 and state["1"]["stats"]["views"] == 5.0 and state["2"]["stats"]["views"] == 777.0 and "stats" not in state["3"]


def test_buffer_sent_metrics_maps_post_to_lowercase_metric_types():
    import buffer_api
    b = buffer_api.Buffer("k")
    b.gql = lambda q, v=None, retry=True: {"posts": {"edges": [
        {"node": {"id": "p1", "metrics": [{"type": "views", "name": "Views", "value": 12.0, "unit": "count"}, {"type": "averageTimeWatched", "value": 4.5}]}},
        {"node": {"id": "p2", "metrics": None}}]}}
    assert b.sent_metrics("o", "c") == {"p1": {"views": 12.0, "averagetimewatched": 4.5}}
