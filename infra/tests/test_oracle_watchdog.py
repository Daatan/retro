"""Tests for the Oracul watchdog scripts in infra/watchdog/ (Daatan/daatan#2467).

check-oracle-jev.sh and check-oracle-relevance.sh moved here from daatan's scripts/ along with
their vitest suites. The cases below port those suites one for one, against logs shaped like the
box's oracle_log.txt. The on_box.sh cases are new: they cover the standby/warmup/active decision
that stops the first post-cutover run from paging on pre-cutover quiet hours.

Run: python3 infra/tests/test_oracle_watchdog.py  (stdlib only; needs bash and GNU date)
"""

from __future__ import annotations

import base64
import calendar
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

WATCHDOG = Path(__file__).resolve().parents[1] / "watchdog"
JEV = WATCHDOG / "check-oracle-jev.sh"
REL = WATCHDOG / "check-oracle-relevance.sh"
ON_BOX = WATCHDOG / "on_box.sh"

FILLER_APP = "INFO tm.llm — event=prompt_cache_skipped_unsupported_model model=vertex_ai/gemini-3.5-flash-lite"
ACCESS_OK = '52.29.223.70:0 - "POST /relevance HTTP/1.1" 200'
ACCESS_502 = '52.29.223.70:0 - "POST /relevance HTTP/1.1" 502'
JEV_ERR_STATUS = (
    "HTTPStatusError(\"Client error '402 Payment Required' for url "
    "'https://openrouter.ai/api/v1/chat/completions'\")"
)
REL_ERR_TEXT = (
    "litellm.UnsupportedParamsError: vertex_ai does not support parameters: ['temperature'], "
    "for model=gemini-3.5-flash-lite."
)


def _share(total: int, m: int) -> int:
    """Minute m's share of `total` events spread evenly over 60 minutes."""
    return (total * (m + 1)) // 60 - (total * m) // 60


def _epoch(day_hour_min: str) -> int:
    return calendar.timegm(time.strptime(day_hour_min, "%Y-%m-%d %H:%M"))


def jev_log(hours: list[tuple[str, int, int, int]]) -> str:
    """[(hour, jev ok, jev errors, other lines per minute)] → log text."""
    out: list[str] = []
    for hour, ok, err, filler in hours:
        for m in range(60):
            mm = f"{m:02d}"
            for i in range(filler):
                out.append(ACCESS_OK if i % 2 else f"{hour}:{mm}:00,000 {FILLER_APP}")
            for _ in range(_share(ok, m)):
                out.append(
                    f"{hour}:{mm}:30,000 INFO forecast_api.forecaster — event=jev_gate would_skip=False "
                    "enforce=True max_noul=0.770 threshold=0.07 n_preds=3 status=ok late=False "
                    "script=he language=he n_sents=17 jev_ms=522"
                )
            for _ in range(_share(err, m)):
                out.append(
                    f"{hour}:{mm}:31,000 INFO forecast_api.forecaster — event=jev_gate would_skip=False "
                    f"enforce=True max_noul=none threshold=0.07 n_preds=1 status={JEV_ERR_STATUS} "
                    "late=False script=latin language=en"
                )
    return "\n".join(out) + "\n"


def jev_hours(day: str, start: int, end: int, ok: int, err: int, filler: int) -> list[tuple[str, int, int, int]]:
    return [(f"{day} {h:02d}", ok, err, filler) for h in range(start, end + 1)]


def rel_log(hours: list[tuple[str, int, int]]) -> str:
    """[(hour, 2xx, 502)] → log text: per minute, the app's timestamped lines, then that minute's
    untimestamped uvicorn access lines, and a `relevance check failed` line when it had errors."""
    out: list[str] = []
    for hour, ok, err in hours:
        for m in range(60):
            mm = f"{m:02d}"
            out.append(f"{hour}:{mm}:00,000 {FILLER_APP}")
            ok_n, err_n = _share(ok, m), _share(err, m)
            if err_n > 0:
                out.append(
                    f"{hour}:{mm}:01,000 WARNING forecast_api.main — relevance check failed "
                    f"claim=Some claim err={REL_ERR_TEXT}"
                )
            out.extend([ACCESS_OK] * ok_n)
            out.extend([ACCESS_502] * err_n)
            out.append('127.0.0.1:39390 - "GET /health HTTP/1.1" 200')
    return "\n".join(out) + "\n"


# 2026-11-18 14:00 to 11-20 14:00 UTC: the retro#1090 outage (first 502 at 11-18 17:33:18, fix live
# 11-20 ~11:22).
OUTAGE: list[tuple[str, int, int]] = [
    ("2026-11-18 14", 1752, 0), ("2026-11-18 15", 1626, 0), ("2026-11-18 16", 1738, 0),
    ("2026-11-18 17", 910, 838), ("2026-11-18 18", 0, 1904), ("2026-11-18 19", 0, 1899),
    ("2026-11-18 20", 0, 1871), ("2026-11-18 21", 0, 1882), ("2026-11-18 22", 0, 1893),
    ("2026-11-18 23", 0, 1772),
    *[(f"2026-11-19 {h:02d}", 0, n) for h, n in enumerate([
        1735, 1820, 1775, 1792, 1799, 1843, 1894, 1851, 1835, 1874, 1799, 1902,
        1971, 1935, 1974, 1963, 1967, 1897, 1957, 1840, 1888, 1855, 1893, 1839])],
    *[(f"2026-11-20 {h:02d}", 0, n) for h, n in enumerate([
        1759, 1781, 1758, 1872, 1796, 1774, 1874, 1805, 1833, 1807, 1926])],
    ("2026-11-20 11", 1288, 603), ("2026-11-20 12", 1986, 0), ("2026-11-20 13", 1997, 0),
    ("2026-11-20 14", 1857, 0),
]

# 2026-11-25, a normal day: one 5xx in 24h.
NORMAL: list[tuple[str, int, int]] = [
    (f"2026-11-25 {h:02d}", n, 1 if h == 15 else 0)
    for h, n in enumerate([
        1711, 1782, 1731, 1748, 1636, 1811, 1808, 1794, 1803, 1863, 1817, 1791,
        1853, 1629, 1811, 1806, 1738, 1768, 1843, 1828, 1776, 1779, 1827, 1730])
]

JEV_FIELDS = ("action", "hour", "err", "ok", "nbroken", "nhours", "first", "last", "top")
REL_FIELDS = ("action", "hour", "err", "ok", "nbroken", "nhours", "first", "last", "reason", "status", "top")


def _verdict(script: Path, prefix: str, fields: tuple[str, ...], env: dict[str, str]) -> dict:
    r = subprocess.run(["bash", str(script)], env={**os.environ, "TZ": "UTC", **env},
                       capture_output=True, text=True, timeout=120, check=False)
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith(prefix)]
    assert lines, f"no {prefix} line in: {r.stdout!r}"
    v = dict(zip(fields, lines[-1].split("|")[1:], strict=False))
    for k in ("err", "ok", "nbroken", "nhours"):
        v[k] = int(v[k])
    return v


class _TmpDir(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="oracle-watchdog-")
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> str:
        p = self.dir / name
        p.write_text(text, encoding="utf-8")
        return str(p)

    def assertMatches(self, got: dict, want: dict) -> None:  # noqa: N802 - unittest style
        self.assertEqual({k: got.get(k) for k in want}, want, got)


class CheckOracleJev(_TmpDir):
    def check(self, log: str, now: str, state: str) -> dict:
        return _verdict(JEV, "JEV|", JEV_FIELDS,
                        {"ORACLE_LOG": log, "JEV_CHECK_NOW": now, "JEV_STATE": state})

    def test_reads_the_earliest_hours_of_a_12h_lookback_at_outage_volume(self) -> None:
        # 40k lines an hour, about the 11-18/20 /relevance outage rate. The nine hours after the
        # broken ones hold 360k lines: a fixed `tail -n 300000` never reached 06:00-08:00.
        log = self.write("busy.log", jev_log(
            jev_hours("2026-11-18", 3, 5, 5, 0, 667)
            + jev_hours("2026-11-18", 6, 8, 0, 6, 667)
            + jev_hours("2026-11-18", 9, 17, 5, 0, 667)))
        # The previous check covered up to 05:00; the next one comes 12h later.
        state = self.write("s-busy", f"state=ok\nlast_hour={_epoch('2026-11-18 05:00')}\nlast_alert=0\n")
        v = self.check(log, "2026-11-18 18:12", state)
        self.assertMatches(v, {"action": "blip", "hour": "2026-11-18 17", "ok": 5, "nhours": 12,
                               "nbroken": 3, "first": "2026-11-18 06", "last": "2026-11-18 08"})
        self.assertIn("402 Payment Required", v["top"])

    def test_reads_the_whole_window_and_nothing_before_it(self) -> None:
        log = self.write("older.log", jev_log(
            jev_hours("2026-11-18", 0, 2, 0, 6, 20) + jev_hours("2026-11-18", 3, 4, 7, 0, 20)))
        # No state: the two hours before now, 03:00 and 04:00.
        self.assertMatches(self.check(log, "2026-11-18 05:12", str(self.dir / "s-older")),
                           {"action": "ok", "hour": "2026-11-18 04", "ok": 7, "err": 0, "nhours": 2,
                            "nbroken": 0})

    def test_alerts_once_stays_quiet_while_broken_then_recovers(self) -> None:
        log = self.write("outage.log", jev_log(
            jev_hours("2026-11-18", 1, 3, 0, 6, 20) + jev_hours("2026-11-18", 4, 4, 5, 0, 20)))
        state = str(self.dir / "s-outage")
        self.assertMatches(self.check(log, "2026-11-18 03:12", state),
                           {"action": "alert", "hour": "2026-11-18 02", "err": 6})
        self.assertMatches(self.check(log, "2026-11-18 04:12", state),
                           {"action": "ok", "hour": "2026-11-18 03", "err": 6})
        self.assertMatches(self.check(log, "2026-11-18 05:12", state),
                           {"action": "recovered", "hour": "2026-11-18 04", "ok": 5})

    def test_content_filter_refusals_are_not_errors(self) -> None:
        # retro#1188: Gemini Decision 1 refuses some Hebrew political articles (`status=blocked`).
        # An hour of 2 ok and 8 blocked is not an outage: neither count moves.
        blocked = ("2026-11-18 01:{m:02d}:40,000 INFO forecast_api.forecaster — event=jev_gate would_skip=False "
                   "enforce=True max_noul=none threshold=0.15 n_preds=2 status=blocked late=False "
                   "script=he language=he n_sents=0 jev_ms=")
        text = jev_log([("2026-11-18 01", 2, 0, 20)]) + "".join(blocked.format(m=m) + "\n" for m in range(8))
        log = self.write("blocked.log", text)
        self.assertMatches(self.check(log, "2026-11-18 02:12", str(self.dir / "s-blocked")),
                           {"action": "ok", "hour": "2026-11-18 01", "err": 0, "ok": 2})

    def test_judges_the_latest_hour_with_calls_when_the_last_was_quiet(self) -> None:
        log = self.write("quiet.log", jev_log([("2026-11-18 01", 0, 6, 20), ("2026-11-18 02", 0, 0, 20)]))
        self.assertMatches(self.check(log, "2026-11-18 03:12", str(self.dir / "s-quiet")),
                           {"action": "alert", "hour": "2026-11-18 01", "err": 6})

    def test_reports_an_unreadable_log_instead_of_a_verdict(self) -> None:
        v = self.check(str(self.dir / "missing.log"), "2026-11-18 05:12", str(self.dir / "s-missing"))
        self.assertEqual(v["action"], "error")


class CheckOracleRelevance(_TmpDir):
    @classmethod
    def setUpClass(cls) -> None:
        cls._logs = tempfile.TemporaryDirectory(prefix="rel-watchdog-logs-")
        d = Path(cls._logs.name)
        cls.outage_log = str(d / "outage.log")
        cls.normal_log = str(d / "normal.log")
        Path(cls.outage_log).write_text(rel_log(OUTAGE), encoding="utf-8")
        Path(cls.normal_log).write_text(rel_log(NORMAL), encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._logs.cleanup()

    def check(self, log: str, now: str, state: str | None = None) -> dict:
        return _verdict(REL, "REL|", REL_FIELDS,
                        {"ORACLE_LOG": log, "REL_CHECK_NOW": now,
                         "REL_STATE": state or str(self.dir / "state")})

    def hourly_runs(self, log: str, start: str, count: int) -> list[tuple[str, dict]]:
        """Runs at :12 past each hour from `start` for `count` hours, sharing one state file. The
        first run has no state, so it checks the two hours before `start`: both must be in the log."""
        state = str(self.dir / f"state-{start.replace(' ', '').replace('-', '')}-{count}")
        t0 = datetime.strptime(f"{start}:12", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        runs = []
        for i in range(count):
            at = (t0 + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M")
            runs.append((at, self.check(log, at, state)))
        return runs

    def test_alerts_once_on_the_first_fully_broken_hour_with_the_502_and_its_cause(self) -> None:
        # 17:00-18:00 was 48% errors (onset at 17:33), so it is not broken yet.
        s1 = str(self.dir / "s1")
        self.assertEqual(self.check(self.outage_log, "2026-11-18 18:12", s1)["action"], "ok")
        v = self.check(self.outage_log, "2026-11-18 19:12", s1)
        self.assertMatches(v, {"action": "alert", "hour": "2026-11-18 18", "err": 1904, "ok": 0,
                               "reason": "errors", "status": "502"})
        self.assertIn("litellm.UnsupportedParamsError", v["top"])

    def test_whole_outage_hourly_one_alert_six_hourly_reminders_one_recovery(self) -> None:
        runs = self.hourly_runs(self.outage_log, "2026-11-18 16", 48)
        said = [f"{at} {v['action']}" for at, v in runs if v["action"] != "ok"]
        self.assertEqual(said, [
            "2026-11-18 19:12 alert",
            "2026-11-19 01:12 alert",
            "2026-11-19 07:12 alert",
            "2026-11-19 13:12 alert",
            "2026-11-19 19:12 alert",
            "2026-11-20 01:12 alert",
            "2026-11-20 07:12 alert",
            "2026-11-20 12:12 recovered",
        ])

    def test_an_outage_between_two_runs_gives_one_blip(self) -> None:
        # GitHub skips most hourly runs; here the run after 16:12 comes 45h later.
        state = str(self.dir / "s-blip")
        self.assertEqual(self.check(self.outage_log, "2026-11-18 16:12", state)["action"], "ok")
        self.assertMatches(self.check(self.outage_log, "2026-11-20 13:12", state),
                           {"action": "blip", "nhours": 12, "nbroken": 10, "first": "2026-11-20 01",
                            "last": "2026-11-20 10"})

    def test_a_normal_day_hourly_says_nothing(self) -> None:
        runs = self.hourly_runs(self.normal_log, "2026-11-25 02", 23)
        self.assertEqual([(at, v["action"]) for at, v in runs if v["action"] != "ok"], [])
        self.assertTrue(all(v["ok"] > 1500 for _, v in runs))

    def test_a_quiet_hour_is_broken(self) -> None:
        quiet = self.write("quiet.log", rel_log([("2026-11-25 09", 1863, 0), ("2026-11-25 10", 1817, 0),
                                                 ("2026-11-25 11", 0, 0), ("2026-11-25 12", 12, 0)]))
        state = str(self.dir / "s-quiet")
        self.assertEqual(self.check(quiet, "2026-11-25 11:12", state)["action"], "ok")
        self.assertMatches(self.check(quiet, "2026-11-25 12:12", state),
                           {"action": "alert", "reason": "quiet", "ok": 0, "err": 0})
        self.assertMatches(self.check(quiet, "2026-11-25 13:12", state),
                           {"action": "ok", "reason": "quiet", "ok": 12})

    def test_reports_an_unreadable_log_instead_of_a_verdict(self) -> None:
        self.assertEqual(self.check(str(self.dir / "missing.log"), "2026-11-25 12:12")["action"], "error")


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# Stand-ins for the two checks: they say which state path and log they were given.
STUB_JEV = 'echo "JEV|ok|stub|state=${JEV_STATE:-unset}|log=${ORACLE_LOG:-unset}"\n'
STUB_REL = 'echo "REL|ok|stub|state=${REL_STATE:-unset}|log=${ORACLE_LOG:-unset}"\n'
HOUR = 3600


class RotatedLog(_TmpDir):
    """oracle_log.txt is rotated weekly at about 00:00 UTC (infra/logrotate/truthmachine). The hours
    before that are then only in oracle_log.txt.1, and must not count as quiet."""

    def setUp(self) -> None:
        super().setUp()
        self.log = self.write("oracle_log.txt", "")
        self.last = str(_epoch("2026-11-25 19:00"))

    def rel(self) -> dict:
        state = self.write("rel-state", f"state=ok\nlast_hour={self.last}\nlast_alert=0\n")
        return _verdict(REL, "REL|", REL_FIELDS,
                        {"ORACLE_LOG": self.log, "REL_STATE": state, "REL_CHECK_NOW": "2026-11-26 02:10"})

    def jev(self) -> dict:
        state = self.write("jev-state", f"state=ok\nlast_hour={self.last}\nlast_alert=0\n")
        return _verdict(JEV, "JEV|", JEV_FIELDS,
                        {"ORACLE_LOG": self.log, "JEV_STATE": state, "JEV_CHECK_NOW": "2026-11-26 02:10"})

    def test_relevance_reads_the_hours_before_the_rotation(self) -> None:
        self.write("oracle_log.txt.1", rel_log(NORMAL))
        self.write("oracle_log.txt", rel_log([("2026-11-26 00", 1700, 0), ("2026-11-26 01", 1700, 0)]))
        v = self.rel()
        self.assertEqual((v["action"], v["nbroken"], v["nhours"]), ("ok", 0, 6), v)

    def test_relevance_still_sees_an_outage_before_the_rotation(self) -> None:
        self.write("oracle_log.txt.1", rel_log([(f"2026-11-25 {h}", 0, 1800) for h in range(20, 24)]))
        self.write("oracle_log.txt", rel_log([("2026-11-26 00", 1700, 0), ("2026-11-26 01", 1700, 0)]))
        v = self.rel()
        self.assertEqual((v["action"], v["nbroken"]), ("blip", 4), v)
        self.assertEqual(v["status"], "502", v)  # the errors were read, not taken for quiet hours

    def test_jev_reads_the_hours_before_the_rotation(self) -> None:
        self.write("oracle_log.txt.1", jev_log(jev_hours("2026-11-25", 18, 23, 0, 40, 5)))
        self.write("oracle_log.txt", jev_log(jev_hours("2026-11-26", 0, 1, 40, 0, 5)))
        v = self.jev()
        self.assertEqual((v["action"], v["nbroken"], v["nhours"]), ("blip", 4, 6), v)


class OnBox(_TmpDir):
    """on_box.sh: standby / warmup / active, the forced runs, the broken-log drill."""

    def run_on_box(self, *, marker_epoch: int | None, now_epoch: int, jev: str = STUB_JEV,
                   rel: str = STUB_REL, **env: str) -> list[str]:
        marker = self.dir / "active"
        if marker_epoch is not None:
            marker.touch()
            os.utime(marker, (marker_epoch, marker_epoch))
        base = {k: v for k, v in os.environ.items()
                if k not in ("JEV_STATE", "REL_STATE", "ORACLE_LOG", "FORCE", "BREAK_LOG")}
        full = {**base, "TZ": "UTC", "ORACUL_MARKER": str(marker), "WATCHDOG_NOW_EPOCH": str(now_epoch),
                "JEV_B64": _b64(jev) if jev else "", "REL_B64": _b64(rel) if rel else "", **env}
        r = subprocess.run(["bash", str(ON_BOX)], env=full, capture_output=True, text=True,
                           timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    # The cutover marker was created at 15:05; the DNS flip follows within the hour.
    MARKER = _epoch("2026-12-06 15:05")

    def test_standby_runs_nothing(self) -> None:
        out = self.run_on_box(marker_epoch=None, now_epoch=_epoch("2026-12-06 18:12"))
        self.assertEqual(out, ["WATCHDOG_MODE=standby"])

    def test_warmup_until_the_first_checked_hour_starts_an_hour_after_the_marker(self) -> None:
        # 18:12: a stateless check would read 16:00 and 17:00, but floor(18:12) - 3h = 15:00 is
        # before 15:05, so 15:00-16:00 (no traffic before the flip) is still too close.
        self.assertEqual(self.run_on_box(marker_epoch=self.MARKER, now_epoch=_epoch("2026-12-06 18:12")),
                         ["WATCHDOG_MODE=warmup"])
        # 19:12: floor - 3h = 16:00 >= 15:05; the first checked hour, 17:00, is fully after the flip.
        out = self.run_on_box(marker_epoch=self.MARKER, now_epoch=_epoch("2026-12-06 19:12"))
        self.assertEqual(out[0], "WATCHDOG_MODE=active")

    def test_active_runs_both_checks_with_their_real_state(self) -> None:
        out = self.run_on_box(marker_epoch=self.MARKER, now_epoch=self.MARKER + 5 * HOUR)
        self.assertEqual(out, ["WATCHDOG_MODE=active",
                               "JEV|ok|stub|state=unset|log=unset",
                               "REL|ok|stub|state=unset|log=unset"])

    def test_forced_run_off_active_uses_a_throwaway_state(self) -> None:
        for marker in (None, self.MARKER):
            out = self.run_on_box(marker_epoch=marker, now_epoch=self.MARKER + HOUR, FORCE="1")
            self.assertIn(out[0], ("WATCHDOG_MODE=standby", "WATCHDOG_MODE=warmup"))
            jev_state = out[1].split("state=")[1].split("|")[0]
            rel_state = out[2].split("state=")[1].split("|")[0]
            self.assertTrue(jev_state.endswith("/jev") and rel_state.endswith("/rel"), out)
            self.assertNotEqual(jev_state, "unset")
            # The scratch dir is gone afterwards.
            self.assertFalse(Path(jev_state).parent.exists(), jev_state)

    def test_forced_run_on_active_keeps_the_real_state(self) -> None:
        out = self.run_on_box(marker_epoch=self.MARKER, now_epoch=self.MARKER + 5 * HOUR, FORCE="1")
        self.assertEqual(out[1], "JEV|ok|stub|state=unset|log=unset")

    def test_broken_log_drill_errors_and_leaves_the_real_state_alone(self) -> None:
        jev_state, rel_state = self.dir / "jev-state", self.dir / "rel-state"
        # A readable log is configured, so only BREAK_LOG can make the checks miss it.
        log = self.write("oracle_log.txt", rel_log([("2026-12-06 19", 1800, 0)]))
        out = self.run_on_box(marker_epoch=self.MARKER, now_epoch=self.MARKER + 5 * HOUR,
                              jev=JEV.read_text(encoding="utf-8"), rel=REL.read_text(encoding="utf-8"),
                              BREAK_LOG="1", FORCE="1", ORACLE_LOG=log,
                              JEV_STATE=str(jev_state), REL_STATE=str(rel_state))
        self.assertEqual(out[0], "WATCHDOG_MODE=active")
        self.assertTrue(out[1].startswith("JEV|error|") and "log not readable" in out[1], out)
        self.assertTrue(out[2].startswith("REL|error|") and "log not readable" in out[2], out)
        self.assertFalse(jev_state.exists() or rel_state.exists())

    def test_missing_scripts_report_errors_not_silence(self) -> None:
        out = self.run_on_box(marker_epoch=self.MARKER, now_epoch=self.MARKER + 5 * HOUR, jev="", rel="")
        self.assertEqual(out[0], "WATCHDOG_MODE=active")
        self.assertTrue(out[1].startswith("JEV|error|") and out[2].startswith("REL|error|"), out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
