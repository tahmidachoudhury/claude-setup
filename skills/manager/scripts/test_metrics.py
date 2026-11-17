"""Tests for metrics.py: the process-tree sums, the text format, and what the last roll call
doc gives. No roll call, ps, docker or server runs."""
import json
import os
import shutil
import time
import unittest
from unittest import mock

import fixtures
import metrics

# pid ppid pcpu rss(KiB): 100 is a session with an MCP server (101) and a shell (102, with
# its own child 103); 200 another session; 300 is unrelated.
PS = """  100     1  10.0  1000
  101   100   2.5   200
  102   100   0.0   100
  103   102   1.5    50
  200     1   4.0  3000
  300     1  99.0  9999
garbage line
"""
ROWS = [
    {"ref": "workspace:2", "title": "Fix DNS", "model": "claude-opus-5-5", "pid": 100, "status": "idle",
     "waitingMin": 12},
    {"ref": "workspace:3", "title": "Manager", "model": "claude-opus-5-5", "pid": 200, "status": "busy",
     "waitingMin": 40},  # busy: an old ring, not a wait
    {"ref": "workspace:4", "title": "Scratch", "status": "no claude"},
    {"ref": "background", "title": "Board poster", "status": "working", "pid": 300},
    {"ref": "background", "title": "Board doorman", "status": "blocked", "pid": 301},
]
DOC = {"counts": {"working": 2, "waiting": 1, "stalled": 0},
       "manager": {"ctx_pct": 21, "five_h_pct": 35, "week_pct": None}}


def values(samples):
    return {(name, tuple(sorted(labels.items()))): v for name, labels, v in samples}


class ProcessTree(fixtures.TestCase):
    def test_a_session_counts_everything_under_it(self):
        table = metrics.process_table(PS)
        cpu, rss = metrics.tree_usage(table, 100)
        self.assertAlmostEqual(cpu, 14.0)
        self.assertEqual(rss, 1350 * 1024)
        self.assertEqual(metrics.tree_usage(table, 200), (4.0, 3000 * 1024))

    def test_a_gone_pid_is_zero_and_a_cycle_ends(self):
        self.assertEqual(metrics.tree_usage(metrics.process_table(PS), 999), (0, 0))
        loop = metrics.process_table("1 2 1.0 1\n2 1 1.0 1\n")
        self.assertEqual(metrics.tree_usage(loop, 1), (2.0, 2048))

    def test_ps_failing_is_an_empty_table(self):
        self.assertEqual(metrics.process_table(None), {})


class Samples(fixtures.TestCase):
    def test_sessions_with_a_pid_get_cpu_and_memory_by_role(self):
        v = values(metrics.samples(ROWS, PS, None, None))
        dns = (("model", "claude-opus-5-5"), ("role", "session"), ("workspace", "Fix DNS"))
        self.assertEqual(v[("manager_session_cpu_percent", dns)], 14.0)
        self.assertEqual(v[("manager_session_memory_bytes", dns)], 1350 * 1024)
        mgr = (("model", "claude-opus-5-5"), ("role", "manager"), ("workspace", "Manager"))
        self.assertEqual(v[("manager_session_cpu_percent", mgr)], 4.0)
        poster = (("model", ""), ("role", "helper"), ("workspace", "Board poster"))
        self.assertEqual(v[("manager_session_cpu_percent", poster)], 99.0)
        self.assertFalse(any(dict(k[1]).get("workspace") == "Scratch" for k in v))

    def test_the_launch_title_wins_over_a_rename(self):
        v = values(metrics.samples(ROWS[:1], PS, None, None, {100: "Fix DNS before rename"}))
        self.assertIn(("manager_session_cpu_percent", (("model", "claude-opus-5-5"), ("role", "session"),
                                                       ("workspace", "Fix DNS before rename"))), v)

    def test_two_sessions_with_one_title_make_one_series(self):
        rows = [dict(ROWS[0]), dict(ROWS[0], pid=200)]
        cpu = [s for s in metrics.samples(rows, PS, None, None) if s[0] == "manager_session_cpu_percent"]
        self.assertEqual(len(cpu), 1)
        self.assertEqual(cpu[0][2], 18.0)

    def test_oldest_wait_skips_busy_sessions(self):
        self.assertEqual(values(metrics.samples(ROWS, PS, None, None))[("manager_oldest_wait_minutes", ())], 12)
        self.assertEqual(values(metrics.samples([], PS, None, None))[("manager_oldest_wait_minutes", ())], 0)

    def test_helpers_are_up_unless_blocked(self):
        v = values(metrics.samples(ROWS, PS, None, None))
        self.assertEqual(v[("manager_helper_up", (("helper", "poster"),))], 1)
        self.assertEqual(v[("manager_helper_up", (("helper", "doorman"),))], 0)

    def test_counts_and_status_come_from_the_doc(self):
        v = values(metrics.samples(None, PS, DOC, 61.4))
        self.assertEqual(v[("manager_sessions", (("state", "waiting"),))], 1)
        self.assertEqual(v[("manager_context_percent", ())], 21)
        self.assertEqual(v[("manager_ratelimit_percent", (("window", "5h"),))], 35)
        self.assertNotIn(("manager_ratelimit_percent", (("window", "week"),)), v)  # not on the status line
        self.assertEqual(v[("manager_rollcall_age_seconds", ())], 61)
        self.assertFalse(any(k[0].startswith("manager_session_") for k in v))  # the roll call failed

    def test_no_doc_no_doc_metrics(self):
        names = {s[0] for s in metrics.samples(ROWS, PS, None, None)}
        self.assertFalse(names & {"manager_sessions", "manager_context_percent", "manager_rollcall_age_seconds"})


class LaunchTitles(fixtures.TestCase):
    def test_the_title_comes_from_the_telemetry_env_decoded(self):
        out = ("100 claude --name x OTEL_RESOURCE_ATTRIBUTES=manager.workspace=Fix%20DNS%2C%20now HOME=/u\n"
               "200 claude OTEL_RESOURCE_ATTRIBUTES=a=b,manager.workspace=Two,c=d\n"
               "300 claude --name mine HOME=/u\n")
        with mock.patch("metrics.cmuxlib.run", return_value=out) as run:
            self.assertEqual(metrics.launch_titles([100, 200, 300]), {100: "Fix DNS, now", 200: "Two"})
        self.assertEqual(run.call_args.args[:2], ("ps", "-E"))

    def test_no_pids_no_ps_and_a_failed_ps_is_empty(self):
        with mock.patch("metrics.cmuxlib.run", return_value=None) as run:
            self.assertEqual(metrics.launch_titles([]), {})
            run.assert_not_called()
            self.assertEqual(metrics.launch_titles([1]), {})


class LastDoc(fixtures.TestCase):
    def setUp(self):
        self.dir = os.path.join(fixtures.ROOT, "board-docs")
        os.makedirs(self.dir, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, data, age):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))
        t = time.time() - age
        os.utime(path, (t, t))

    def test_the_newest_readable_doc_and_its_age(self):
        self.write("rollcall-a.json", {"counts": {"working": 9}}, 600)
        self.write("rollcall-b.json", {"counts": {"working": 1}}, 120)
        self.write("rollcall-c.json", "{broken", 5)
        doc, age = metrics.last_doc(self.dir)
        self.assertEqual(doc["counts"], {"working": 1})
        self.assertAlmostEqual(age, 120, delta=5)

    def test_a_doc_removed_while_reading_is_skipped(self):
        self.write("rollcall-a.json", {"counts": {"working": 3}}, 60)
        self.write("rollcall-gone.json", {}, 1)
        real = os.path.getmtime

        def mtime(path):
            if path.endswith("gone.json"):
                raise FileNotFoundError(path)
            return real(path)
        with mock.patch("metrics.os.path.getmtime", side_effect=mtime):
            self.assertEqual(metrics.last_doc(self.dir)[0]["counts"], {"working": 3})

    def test_none_without_a_doc(self):
        self.assertEqual(metrics.last_doc(self.dir), (None, None))


class Render(fixtures.TestCase):
    def test_text_format_groups_each_metric_and_escapes_labels(self):
        text = metrics.render([("manager_session_cpu_percent", {"workspace": 'a "b"\\c'}, 1.5),
                               ("manager_session_memory_bytes", {"workspace": "x"}, 10),
                               ("manager_session_cpu_percent", {"workspace": "y"}, 2),
                               ("manager_oldest_wait_minutes", {}, 0)])
        lines = text.splitlines()
        self.assertEqual(lines[:4], ["# HELP manager_session_cpu_percent CPU % of a session's process tree (ps pcpu, summed)",
                                     "# TYPE manager_session_cpu_percent gauge",
                                     'manager_session_cpu_percent{workspace="a \\"b\\"\\\\c"} 1.5',
                                     'manager_session_cpu_percent{workspace="y"} 2'])
        self.assertEqual(text.count("# TYPE manager_session_cpu_percent"), 1)
        self.assertIn("manager_oldest_wait_minutes 0\n", text)
        self.assertTrue(text.endswith("\n"))


class Sessions(fixtures.TestCase):
    def setUp(self):
        metrics._cache[:] = [0.0, None]
        self.addCleanup(metrics._cache.__setitem__, slice(None), [0.0, None])

    def test_the_roll_call_is_cached_and_skips_the_event_replay(self):
        with mock.patch("metrics.rollcall.collect", return_value={"sessions": ROWS}) as collect:
            self.assertEqual(metrics.sessions(), ROWS)
            self.assertEqual(metrics.sessions(), ROWS)
        collect.assert_called_once_with(events=False)

    def test_a_failed_roll_call_is_none(self):
        with mock.patch("metrics.rollcall.collect", side_effect=RuntimeError("cmux gone")), \
                mock.patch("sys.stderr"):
            self.assertIsNone(metrics.sessions())


if __name__ == "__main__":
    unittest.main()
