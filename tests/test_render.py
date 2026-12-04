"""Unit tests for hermes_tmux.render — the pure, deterministic agents overview.

No tmux, no state module: workers are ``types.SimpleNamespace`` stubs carrying
exactly the attributes render.py documents. ``now`` is always passed
explicitly so nothing here depends on the wall clock.
"""

from __future__ import annotations

import re
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from hermes_tmux import render as render_mod
from hermes_tmux.render import ATTENTION_TTL_S, STALL_AFTER_S, classify, render, render_empty, summary

NOW = datetime(2026, 11, 12, 12, 0, 0)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def visible(text):
    """The characters a pane shows: SGR sequences removed."""
    return ANSI_RE.sub("", text)


def stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def worker(**overrides):
    """A consistent stub: attributes as render.py documents them."""
    fields = dict(
        key="deleg_6cfc92ad#0",
        delegation_id="deleg_6cfc92ad",
        task_index=0,
        goal="Implement the renderer and unit tests.",
        role="executor",
        model="deepseek/deepseek-v4.1-flash-1017",
        state="running",
        exit_reason=None,
        started=stamp(NOW - timedelta(seconds=42)),
        last_event=stamp(NOW - timedelta(seconds=30)),
        duration_s=None,
        tool_count=3,
        last_tool="read_file",
        last_call=None,
        last_message=None,
        last_error=None,
        error_pending=None,
        summary=None,
        review={},
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def running(**kw):
    return worker(**kw)


def failed(**kw):
    base = dict(key="deleg_aaaabbbb#1", delegation_id="deleg_aaaabbbb", task_index=1,
                state="failed", exit_reason="max_iterations", goal="Fix the flaky test.",
                started=stamp(NOW - timedelta(minutes=10)),
                last_event=stamp(NOW - timedelta(minutes=8)), duration_s=120,
                last_message="I could not finish: permissions.")
    base.update(kw)
    return worker(**base)


def done(**kw):
    base = dict(key="deleg_ccccdddd#2", delegation_id="deleg_ccccdddd", task_index=2,
                state="done", exit_reason="completed", goal="Write the state reader tests.",
                started=stamp(NOW - timedelta(hours=1)),
                last_event=stamp(NOW - timedelta(minutes=55)), duration_s=300,
                summary="All eight tests pass.")
    base.update(kw)
    return worker(**base)


def stalled(**kw):
    base = dict(key="deleg_eeeeffff#3", delegation_id="deleg_eeeeffff", task_index=3,
                goal="Wait for the build to finish.",
                started=stamp(NOW - timedelta(minutes=20)),
                last_event=stamp(NOW - timedelta(minutes=19)))
    base.update(kw)
    return worker(**base)


def lines_of(text):
    return text.split("\n")


# --------------------------------------------------------------------------- #
# classify()
# --------------------------------------------------------------------------- #


class TestClassify(unittest.TestCase):
    def test_running_worker_is_running(self):
        groups = classify([running()], now=NOW)
        self.assertEqual([w.key for w in groups["running"]], [running().key])
        self.assertEqual(groups["attention"], [])
        self.assertEqual(groups["recent"], [])

    def test_stalled_worker_stays_under_running(self):
        groups = classify([stalled()], now=NOW)
        self.assertEqual(len(groups["running"]), 1)
        self.assertEqual(groups["attention"], [])

    def test_fresh_failure_is_attention(self):
        groups = classify([failed()], now=NOW)
        self.assertEqual([w.key for w in groups["attention"]], [failed().key])
        self.assertEqual(groups["recent"], [])

    def test_failure_states_that_mean_failed_are_attention(self):
        for state in ("error", "failed", "interrupted"):
            groups = classify([failed(state=state, key="k-" + state)], now=NOW)
            self.assertEqual(len(groups["attention"]), 1, state)

    def test_seen_failure_is_recent(self):
        w = failed()
        groups = classify([w], now=NOW, seen={w.key})
        self.assertEqual(groups["attention"], [])
        self.assertEqual([x.key for x in groups["recent"]], [w.key])

    def test_failure_older_than_attention_ttl_is_recent(self):
        old = failed(started=stamp(NOW - timedelta(hours=9)),
                     last_event=stamp(NOW - timedelta(hours=8)))
        groups = classify([old], now=NOW)
        self.assertEqual(groups["attention"], [])
        self.assertEqual(len(groups["recent"]), 1)

    def test_failure_exactly_at_attention_ttl_is_still_attention(self):
        edge = failed(started=stamp(NOW - timedelta(hours=9)),
                      last_event=stamp(NOW - timedelta(seconds=ATTENTION_TTL_S)))
        groups = classify([edge], now=NOW)
        self.assertEqual(len(groups["attention"]), 1)

    def test_failure_one_second_past_ttl_is_recent(self):
        edge = failed(started=stamp(NOW - timedelta(hours=9)),
                      last_event=stamp(NOW - timedelta(seconds=ATTENTION_TTL_S + 1)))
        groups = classify([edge], now=NOW)
        self.assertEqual(groups["attention"], [])

    def test_failure_that_ended_before_since_is_recent(self):
        w = failed(started=stamp(NOW - timedelta(hours=2)),
                   last_event=stamp(NOW - timedelta(hours=1)))
        since = (NOW - timedelta(minutes=30)).timestamp()
        groups = classify([w], now=NOW, since=since)
        self.assertEqual(groups["attention"], [])
        self.assertEqual(len(groups["recent"]), 1)

    def test_failure_that_ended_after_since_is_attention(self):
        w = failed(started=stamp(NOW - timedelta(minutes=20)),
                   last_event=stamp(NOW - timedelta(minutes=10)))
        since = (NOW - timedelta(minutes=30)).timestamp()
        groups = classify([w], now=NOW, since=since)
        self.assertEqual(len(groups["attention"]), 1)

    def test_unparsable_since_is_ignored(self):
        groups = classify([failed()], now=NOW, since="not-a-number")
        self.assertEqual(len(groups["attention"]), 1)

    def test_done_worker_is_recent(self):
        groups = classify([done()], now=NOW)
        self.assertEqual(groups["recent"], [done()])
        self.assertEqual(groups["running"], [])

    def test_none_entries_are_skipped(self):
        groups = classify([None], now=NOW)
        self.assertEqual(groups, {"running": [], "attention": [], "recent": []})

    def test_running_sorted_oldest_first(self):
        newer = running(key="new", started=stamp(NOW - timedelta(minutes=1)),
                        last_event=stamp(NOW))
        older = running(key="old", started=stamp(NOW - timedelta(minutes=30)),
                        last_event=stamp(NOW))
        groups = classify([newer, older], now=NOW)
        self.assertEqual([w.key for w in groups["running"]], ["old", "new"])

    def test_attention_and_recent_newest_first(self):
        older = failed(key="old", started=stamp(NOW - timedelta(hours=2)),
                       last_event=stamp(NOW - timedelta(minutes=40)))
        newer = failed(key="new", started=stamp(NOW - timedelta(minutes=20)),
                       last_event=stamp(NOW - timedelta(minutes=5)))
        groups = classify([older, newer], now=NOW)
        self.assertEqual([w.key for w in groups["attention"]], ["new", "old"])


class TestSummary(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(summary({"running": [], "attention": [], "recent": []}, NOW),
                         {"running": 0, "stalled": 0, "attention": 0})

    def test_running_count_excludes_stalled(self):
        groups = {"running": [running(), stalled()], "attention": [], "recent": []}
        counts = summary(groups, NOW)
        self.assertEqual(counts["running"], 1)
        self.assertEqual(counts["stalled"], 1)

    def test_stalled_counted_separately_from_attention(self):
        groups = {"running": [stalled()], "attention": [failed()], "recent": [done()]}
        counts = summary(groups, NOW)
        self.assertEqual(counts["stalled"], 1)
        self.assertEqual(counts["attention"], 1)
        self.assertEqual(counts["recent"] if "recent" in counts else 0, 0)


# --------------------------------------------------------------------------- #
# geometry: width, whitespace, colour, ascii, height
# --------------------------------------------------------------------------- #


def crowded_workers():
    return [
        running(key="k0", goal="A very long goal " * 8),
        failed(last_error='{"output": "", "error": "permission denied"}',
               last_message="*could not* finish `the thing`"),
        done(),
        stalled(),
        worker(key="k4", state="done", goal="x" * 300, model=None,
               started=stamp(NOW - timedelta(hours=3)),
               last_event=stamp(NOW - timedelta(hours=3)), exit_reason="timeout",
               duration_s=60),
        worker(key="k5", delegation_id="x" * 200, task_index=99,
               goal="\t\n\x01wild\x7f goal   with\tcontrol\nchars", model="/" * 20,
               last_tool="t" * 100, last_error="e" * 1000, state="some-unknown-state",
               started="not-a-date"),
    ]


TABS = {"k0": 3, "k1": 4, "k2": 5, "k4": 12}


class TestGeometry(unittest.TestCase):
    def assert_fits(self, text, width, label=""):
        for line in lines_of(visible(text)):
            self.assertLessEqual(len(line), width,
                                 "%s line %d columns in %d: %r" % (label, len(line), width, line))
            self.assertEqual(line, line.rstrip(), "%s trailing whitespace: %r" % (label, line))

    def test_every_line_fits_at_each_width(self):
        for width in (187, 118, 93, 61, 40):
            out = render(crowded_workers(), now=NOW, width=width,
                         session_label="hx:workers", tabs=TABS, colour=True)
            self.assert_fits(out, width, "width=%d" % width)

    def test_width_fits_without_colour(self):
        for width in (187, 118, 93, 61, 40):
            out = render(crowded_workers(), now=NOW, width=width, tabs=TABS)
            self.assert_fits(out, width, "plain width=%d" % width)

    def test_empty_block_fits(self):
        for width in (187, 118, 93, 61, 40):
            self.assert_fits(render_empty(width=width, live_root="/a/very/long/live/root/path"),
                             width, "empty width=%d" % width)
            self.assert_fits(render_empty(width=width, live_root="x", note="reader failed"),
                             width, "note width=%d" % width)

    def test_colour_output_is_the_plain_text_with_sgr(self):
        for width in (187, 118, 61):
            coloured = render(crowded_workers(), now=NOW, width=width, tabs=TABS, colour=True)
            plain = render(crowded_workers(), now=NOW, width=width, tabs=TABS, colour=False)
            self.assertIn("\x1b", coloured)
            self.assertEqual(visible(coloured), plain)

    def test_colour_off_has_no_escape_byte(self):
        out = render(crowded_workers(), now=NOW, width=110, colour=False)
        self.assertNotIn("\x1b", out)

    def test_ascii_mode_is_pure_ascii(self):
        for width in (187, 118, 93, 61, 40):
            out = render(crowded_workers(), now=NOW, width=width, ascii_mode=True)
            for line in lines_of(out):
                for ch in line:
                    self.assertLess(ord(ch), 128, "non-ascii %r in %r" % (ch, line))
            self.assertNotIn("\u2026", out)

    def test_height_bounds_the_block(self):
        workers = [running(key="r%d" % i, delegation_id="deleg_r%07d" % i,
                           goal="running %d" % i, started=stamp(NOW - timedelta(minutes=20 - i)))
                   for i in range(2)]
        workers += [done(key="d%d" % i, delegation_id="deleg_d%07d" % i, task_index=i,
                         goal="done %d" % i) for i in range(6)]
        for height in (4, 6, 8, 10, 12, 16, 20, 30):
            out = render(workers, now=NOW, width=100, height=height)
            self.assertLessEqual(len(lines_of(out)), height, "height=%d" % height)

    def test_height_never_drops_live_rows_for_history(self):
        workers = [running(key="r%d" % i, delegation_id="deleg_r%07d" % i,
                           goal="running %d" % i, started=stamp(NOW - timedelta(minutes=20 - i)))
                   for i in range(2)]
        workers += [done(key="d%d" % i, delegation_id="deleg_d%07d" % i, task_index=i,
                         goal="done %d" % i) for i in range(6)]
        for height in (8, 10, 12, 16):
            out = render(workers, now=NOW, width=100, height=height)
            self.assertIn("running 0", out, "height=%d" % height)
            self.assertIn("running 1", out, "height=%d" % height)
            self.assertIn("RUNNING", out, "height=%d" % height)

    def test_height_with_only_history_keeps_the_bound(self):
        workers = [done(key="d%d" % i, delegation_id="deleg_d%07d" % i, goal="done %d" % i)
                   for i in range(6)]
        for height in (1, 2, 3, 5, 9):
            self.assertLessEqual(len(lines_of(render(workers, now=NOW, width=90, height=height))),
                                 height)

    def test_output_is_deterministic(self):
        first = render(crowded_workers(), now=NOW, width=100, tabs=TABS, session_label="hx")
        second = render(crowded_workers(), now=NOW, width=100, tabs=TABS, session_label="hx")
        self.assertEqual(first, second)

    def test_workers_without_timestamps_still_render(self):
        w = worker(started=None, last_event=None, state="done", duration_s=None)
        out = render([w], now=NOW, width=90)
        self.assertIn("RECENT", out)
        self.assertIn("?", out)


# --------------------------------------------------------------------------- #
# sections and rows
# --------------------------------------------------------------------------- #


class TestSections(unittest.TestCase):
    def test_running_section_shows_task_and_meta(self):
        out = render([running()], now=NOW, width=110)
        self.assertIn("RUNNING", out)
        self.assertIn("Implement the renderer and unit tests", out)
        self.assertIn("42s", out)
        self.assertIn("deepseek-v4.1-flash-1017", out)
        self.assertIn("3 tools", out)
        self.assertNotIn("NEEDS ATTENTION", out)
        self.assertNotIn("RECENT", out)

    def test_nothing_running_line(self):
        out = render([done()], now=NOW, width=110)
        self.assertIn("Nothing running.", out)
        self.assertNotIn("RUNNING", out)
        self.assertIn("RECENT", out)

    def test_attention_section_only_when_present(self):
        self.assertNotIn("NEEDS ATTENTION", render([running(), done()], now=NOW, width=110))
        self.assertIn("NEEDS ATTENTION", render([running(), failed()], now=NOW, width=110))

    def test_recent_section_absent_when_no_history(self):
        self.assertNotIn("RECENT", render([running(), failed()], now=NOW, width=110))

    def test_attention_row_states_how_the_run_ended(self):
        out = render([failed()], now=NOW, width=110)
        self.assertIn("run ended: max_iterations", out)

    def test_attention_row_quotes_last_report(self):
        out = render([failed(last_message="I could not finish: permissions.")], now=NOW, width=110)
        self.assertIn("last report: I could not finish: permissions.", out)

    def test_attention_row_shows_error_message_not_json(self):
        out = render([failed(last_error='{"output": "", "error": "permission denied"}')],
                     now=NOW, width=110)
        self.assertIn("permission denied", out)
        self.assertNotIn('"error"', out)

    def test_running_row_shows_tab_when_mapped(self):
        out = render([running(), done()], now=NOW, width=110, tabs={"deleg_6cfc92ad#0": 3,
                                                                  "deleg_ccccdddd#2": 4})
        self.assertIn("tab 3", out)
        self.assertIn("tab 4", out)

    def test_no_tab_label_without_mapping(self):
        out = render([running(), done()], now=NOW, width=110)
        self.assertNotIn("tab ", out)

    def test_recent_row_shows_summary_and_age(self):
        out = render([done()], now=NOW, width=110)
        self.assertIn("Write the state reader tests", out)
        self.assertIn("All eight tests pass.", out)
        self.assertIn("55m ago", out)

    def test_stalled_row_says_nothing_came_out(self):
        out = render([stalled()], now=NOW, width=110)
        self.assertIn("no output for", out)

    def test_unknown_state_is_not_invented_as_a_known_badge(self):
        w = worker(key="odd", state="some-unknown-state", last_event=None, started=None)
        out = render([w], now=NOW, width=110)
        # It is not a failure and not running: it lands in history, with no
        # FAILED/RUNNING claim this module cannot support.
        self.assertIn("RECENT", out)
        self.assertNotIn("FAILED", out)
        self.assertNotIn("RUNNING", out)
        self.assertEqual(render_mod._state_label(w, NOW)[:5], "some-")

    def test_review_note_only_for_recorded_review(self):
        recorded = done(key="rev-manual", review={"status": "recorded"})
        self.assertIn("review: recorded (manual)", render([recorded], now=NOW, width=110))

        modelled = done(key="rev-model",
                        review={"status": "recorded", "reviewer_model": "z-ai/glm-5.3-flash"})
        self.assertIn("review: recorded (glm-5.3-flash)", render([modelled], now=NOW, width=110))

        for review in ({}, {"status": "failed"}, {"status": "unreviewed"}, None):
            out = render([done(key="rev-none", review=review)], now=NOW, width=110)
            self.assertNotIn("review:", out, repr(review))

    def test_review_note_not_claimed_when_unreviewed(self):
        out = render([running(review={})], now=NOW, width=110)
        self.assertNotIn("recorded", out)

    def test_goal_whitespace_is_collapsed(self):
        w = running(goal="Fix\tstate\nreader   and\ttests")
        out = render([w], now=NOW, width=110)
        self.assertIn("Fix state reader and tests", out)
        self.assertNotIn("\t", out)

    def test_object_with_no_attributes_does_not_raise(self):
        out = render([SimpleNamespace()], now=NOW, width=90)
        self.assertIn("HERMES AGENTS", out)


# --------------------------------------------------------------------------- #
# empty state, note, and the reader-failure path
# --------------------------------------------------------------------------- #


class TestEmpty(unittest.TestCase):
    def test_default_empty_explains_and_shows_root(self):
        out = render_empty(width=110, live_root="/tmp/hermes/live")
        self.assertIn("No delegations yet.", out)
        self.assertIn("/tmp/hermes/live", out)

    def test_empty_root_unknown(self):
        self.assertIn("(unknown)", render_empty(width=90))

    def test_render_without_workers_shows_empty(self):
        self.assertIn("No delegations yet.", render([], width=110, live_root="/tmp/live"))

    def test_note_is_a_reader_failure_not_an_empty_workspace(self):
        out = render_empty(width=110, live_root="/tmp/live", note="reader exploded")
        self.assertIn("reader exploded", out)
        self.assertIn("reader failure, not an empty workspace", out)
        self.assertNotIn("No delegations yet.", out)

    def test_note_overrides_a_worker_list(self):
        out = render([running()], now=NOW, width=110, note="reader exploded")
        self.assertIn("reader failure, not an empty workspace", out)
        self.assertNotIn("No delegations yet.", out)
        self.assertNotIn("RUNNING", out)

    def test_note_never_says_no_delegations_even_when_clipped(self):
        for width in (40, 61, 110):
            out = render([], width=width, note="boom")
            self.assertNotIn("No delegations yet.", out, "width=%d" % width)


# --------------------------------------------------------------------------- #
# _state_label
# --------------------------------------------------------------------------- #


class TestStateLabel(unittest.TestCase):
    def label(self, **kw):
        return render_mod._state_label(worker(**kw), NOW)

    def test_running_maps_to_run(self):
        self.assertEqual(self.label(state="running"), "run")
        self.assertEqual(self.label(state="active"), "run")

    def test_stall_after_threshold(self):
        edge = NOW - timedelta(seconds=STALL_AFTER_S + 1)
        self.assertEqual(self.label(state="running", started=None, last_event=stamp(edge)), "stall")

    def test_not_stall_at_threshold(self):
        edge = NOW - timedelta(seconds=STALL_AFTER_S)
        self.assertEqual(self.label(state="running", started=None, last_event=stamp(edge)), "run")

    def test_future_timestamp_is_clamped_not_stalled(self):
        future = NOW + timedelta(hours=2)
        self.assertEqual(self.label(state="running", started=None, last_event=stamp(future)), "run")

    def test_done_and_fail_mappings(self):
        self.assertEqual(self.label(state="done", last_event=None, started=None), "done")
        self.assertEqual(self.label(state="completed", last_event=None, started=None), "done")
        for state in ("failed", "error", "interrupted", "crashed"):
            self.assertEqual(self.label(state=state, last_event=None, started=None), "fail", state)

    def test_explicit_stalled_state(self):
        self.assertEqual(self.label(state="stalled", started=None, last_event=None), "fail")
        self.assertEqual(self.label(state="unknown", started=None, last_event=None), "fail")
        self.assertEqual(self.label(state="stalling", started=None, last_event=None), "stall")

    def test_non_terminal_live_states(self):
        recent = stamp(NOW - timedelta(seconds=30))
        old = stamp(NOW - timedelta(seconds=STALL_AFTER_S + 30))
        for state in ("finalizing", "waiting_to_resume", "pending", "queued",
                      "dispatched", "in_progress", "starting"):
            self.assertEqual(self.label(state=state, started=None, last_event=recent), "run", state)
            self.assertEqual(self.label(state=state, started=None, last_event=old), "stall", state)

    def test_missing_state_is_unknown(self):
        self.assertEqual(self.label(state=""), "other")

    def test_finished_worker_never_stalls(self):
        self.assertEqual(self.label(state="done", started=None,
                                    last_event=stamp(NOW - timedelta(hours=5))), "done")


class TestVisibilityAudit(unittest.TestCase):
    def test_future_timestamp_clamping_and_epoch_parsing(self):
        # Epoch parsing
        epoch = NOW.timestamp()
        self.assertEqual(render_mod._parse_dt(epoch), NOW)

        # Minor <=5s skew clamps to 0s ago
        w_minor = worker(state="completed", started=stamp(NOW - timedelta(minutes=2)),
                         last_event=stamp(NOW + timedelta(seconds=3)))
        self.assertEqual(render_mod._ago(w_minor, NOW), "0s ago")

        # Future >5s returns "?" and sorts behind valid recent workers
        w_future = worker(key="k_fut", state="failed", started=stamp(NOW - timedelta(minutes=2)),
                          last_event=stamp(NOW + timedelta(hours=1)))
        w_valid = worker(key="k_val", state="completed", started=stamp(NOW - timedelta(minutes=10)),
                         last_event=stamp(NOW - timedelta(minutes=5)))
        self.assertEqual(render_mod._ago(w_future, NOW), "?")
        groups = render_mod.classify([w_future, w_valid], NOW)
        self.assertEqual(groups["attention"], [])
        self.assertEqual([w.key for w in groups["recent"]], ["k_val", "k_fut"])

        # _activity_at prefers completed_at/last_event over started+duration_s
        w_pref = worker(
            state="completed",
            started="2026-11-27 07:43:29",
            duration_s=152.22,
            completed_at="2026-11-26 07:51:43",
            last_event="2026-11-26 07:51:43",
        )
        self.assertEqual(render_mod._activity_at(w_pref), datetime(2026, 11, 26, 7, 51, 43))

    def test_phase_and_last_event_rendering_and_stalled_header(self):
        w_tool = worker(key="p1", state="running", phase="tool", last_call="read_file(a.py)",
                        last_tool="read_file", last_event=stamp(NOW - timedelta(seconds=25)))
        w_wait = worker(key="p2", state="running", phase="result", last_call="terminal(ls)",
                        last_tool="terminal", last_event=stamp(NOW - timedelta(seconds=5)))
        w_err = worker(key="p3", state="running", phase="result", last_call="terminal(bad)",
                       last_tool="terminal", error_pending=True, last_event=stamp(NOW - timedelta(seconds=5)))
        w_think = worker(key="p4", state="running", phase="think", last_tool="patch",
                         last_event=stamp(NOW - timedelta(seconds=5)))
        w_resp = worker(key="p5", state="running", phase="assistant", last_tool="patch",
                        last_event=stamp(NOW - timedelta(seconds=5)))
        w_start = worker(key="p6", state="running", phase="user", tool_count=0, last_call=None,
                         last_tool=None, last_event=stamp(NOW - timedelta(seconds=5)))
        w_stall = stalled(key="p7")
        out = render([w_tool, w_wait, w_err, w_think, w_resp, w_start, w_stall], width=110, now=NOW)
        self.assertIn("last 25s", out)
        self.assertIn("read_file(a.py)", out)
        self.assertIn("waiting \u00b7 last: terminal", out)
        self.assertIn("last call failed: terminal(bad)", out)
        self.assertIn("thinking after patch", out)
        self.assertIn("responding after patch", out)
        self.assertIn("starting", out)
        self.assertIn("6 running", out)
        self.assertIn("1 stalled", out)

    def test_delegation_trees_and_singletons_flat(self):
        w1 = worker(delegation_id="deleg_batch01", task_index=1, key="deleg_batch01#1",
                    state="running", goal="Second task")
        w0 = worker(delegation_id="deleg_batch01", task_index=0, key="deleg_batch01#0",
                    state="running", goal="First task")
        w_solo = worker(delegation_id="deleg_solo01", task_index=0, key="deleg_solo01#0",
                        state="running", goal="Solo task")
        out = render([w1, w0, w_solo], width=100, now=NOW)
        self.assertIn("deleg_batch01 \u00b7 2 tasks", out)
        self.assertIn("\u251c\u2500", out)
        self.assertIn("\u2514\u2500", out)
        self.assertLess(out.index("First task"), out.index("Second task"))
        self.assertNotIn("deleg_solo01 \u00b7", out)

        out_ascii = render([w1, w0], width=100, now=NOW, ascii_mode=True)
        self.assertIn("|-", out_ascii)
        self.assertIn("`-", out_ascii)

    def test_adaptive_layout_and_has_live_and_no_mid_worker_slice(self):
        workers = [
            worker(delegation_id=f"deleg_d{i}", task_index=0, key=f"deleg_d{i}#0",
                   state="running", goal=f"Worker goal {i} " + ("x" * 120))
            for i in range(8)
        ]
        # 160x45 uses WIDE_CONTENT_WIDTH (136)
        hm_wide: dict = {}
        out_160 = render(workers[:1], width=160, height=45, now=NOW, hit_map=hm_wide)
        self.assertTrue(hm_wide["has_live"])
        self.assertLessEqual(max(len(l) for l in out_160.splitlines()), 160)

        # 100x30 shows _key_label
        out_100 = render(workers[:2], width=100, height=30, now=NOW)
        self.assertIn("deleg_d0#0", out_100)

        # 60x20 drops whole worker blocks with "+ N more", never slicing mid-worker
        hm_tight: dict = {}
        out_60 = render(workers, width=60, height=20, now=NOW, controls=True, hit_map=hm_tight)
        lines_60 = out_60.splitlines()
        self.assertLessEqual(len(lines_60), 20)
        self.assertIn("+ ", out_60)
        self.assertIn("more", out_60)
        # Every visible worker in worker_order has its title line present
        for k in hm_tight["worker_order"]:
            idx = k.split("#")[0].replace("deleg_d", "")
            self.assertIn(f"Worker goal {idx}", out_60)


if __name__ == "__main__":
    unittest.main()
