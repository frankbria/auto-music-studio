"""The daily RunPod spending alert (``scripts/runpod-spend-alert.py``).

The script is standalone (hyphenated name, standard library only), so it is loaded from its path. RunPod's billing API
and ``rig`` are stood in for by plain functions; nothing here reaches the network or the queue.
"""

import http.client
import importlib.util
import io
import json
import subprocess
import sys
import urllib.error
import urllib.parse
from datetime import date
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "runpod-spend-alert.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("runpod_spend_alert", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up by name
    spec.loader.exec_module(module)
    return module


sa = _load_script()

KEY = "test-agents-key"


def _billing(days: dict[str, float]) -> bytes:
    return json.dumps(
        {
            "records": [
                {"startTime": f"{day}T00:00:00Z", "endTime": "unused", "totalAmount": amount}
                for day, amount in days.items()
            ],
            "metadata": {},
        }
    ).encode()


class _Fetch:
    def __init__(self, days: dict[str, float] | None = None, error: Exception | None = None, balance: float = 40.0):
        self.days = days or {}
        self.error = error
        self.balance = balance
        self.urls: list[str] = []
        self.keys: list[str] = []

    def __call__(self, url: str, key: str) -> bytes:
        self.urls.append(url)
        self.keys.append(key)
        if self.error:
            raise self.error
        if url == sa.BALANCE_URL:
            return json.dumps({"balanceAmount": self.balance, "billingMode": "PREPAID"}).encode()
        return _billing(self.days)


class _Rig:
    def __init__(self, returncode: int = 0):
        self.returncode = returncode
        self.rows: list[dict] = []

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess:
        args = dict(zip(command[3::2], command[4::2]))
        self.rows.append(
            {
                "destination": args["--destination"],
                "summary": args["--summary"],
                "body": Path(args["--body-file"]).read_text(),
                "args": args,
            }
        )
        return subprocess.CompletedProcess(command, self.returncode, stdout="", stderr="queue is down")


def _run(tmp_path, today: date, fetch, rig=None, key=KEY, dry_run=False, out=None):
    rig = rig or _Rig()
    if key is not None:
        (tmp_path / "keys.env").write_text(f"{sa.KEY_NAME}={key}\n")
    code = sa.run(
        today=today,
        keys_file=tmp_path / "keys.env",
        state_file=tmp_path / "state.json",
        destination="advisor-lead@kernel",
        rig="rig",
        dry_run=dry_run,
        fetch=fetch,
        runner=rig,
        out=out or io.StringIO(),
    )
    return code, rig


# A Wednesday, so the weekly summary stays out of the way unless a test asks for it.
WED = date(2026, 12, 16)


class TestKey:
    def test_it_is_the_agents_key_file(self) -> None:
        assert sa.KEY_NAME == "RUNPOD_API_KEY"
        assert sa.DEFAULT_KEYS_FILE == Path.home() / ".openrig" / "secrets" / "runpod-agents.env"

    def test_read_from_the_keys_file_without_a_shell(self, tmp_path) -> None:
        keys = tmp_path / "keys.env"
        keys.write_text(f"OTHER_KEY=other\nexport {sa.KEY_NAME}='{KEY}'\n")
        assert sa.load_key(keys) == KEY

    def test_the_environment_is_never_read(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv(sa.KEY_NAME, "from-the-environment")
        keys = tmp_path / "keys.env"
        keys.write_text(f"{sa.KEY_NAME}={KEY}\n")
        assert sa.load_key(keys) == KEY
        with pytest.raises(sa.SpendError):
            sa.load_key(tmp_path / "missing.env")

    def test_the_retired_keys_are_never_read(self, tmp_path) -> None:
        keys = tmp_path / "keys.env"
        keys.write_text("RUNPOD_BILLING_API_KEY=old\nR2_API_TOKEN=old\n")
        with pytest.raises(sa.SpendError) as exc:
            sa.load_key(keys)
        assert "old" not in str(exc.value)
        assert "runpod-setup.env" not in Path(sa.__file__).read_text()

    def test_missing_key_is_a_failure_that_names_no_value(self, tmp_path) -> None:
        keys = tmp_path / "keys.env"
        keys.write_text("OTHER_KEY=other\n")
        with pytest.raises(sa.SpendError) as exc:
            sa.load_key(keys)
        assert "other" not in str(exc.value)


class TestFetch:
    def test_asks_for_daily_buckets_over_the_window_with_the_key(self) -> None:
        fetch = _Fetch({"2026-12-15": 0.2})
        daily = sa.fetch_daily(KEY, date(2026, 12, 1), WED, fetch)
        assert daily == {date(2026, 12, 15): 0.2}
        assert "bucketSize=day" in fetch.urls[0]
        assert "startTime=2026-12-01T00%3A00%3A00Z" in fetch.urls[0]
        assert "endTime=2026-12-17T00%3A00%3A00Z" in fetch.urls[0]
        assert fetch.keys == [KEY]

    def test_an_unreadable_answer_is_a_failure(self) -> None:
        with pytest.raises(sa.SpendError):
            sa.fetch_daily(KEY, WED, WED, lambda url, key: b'{"unexpected": true}')


class TestLimits:
    def test_levels_are_judged_in_cents_not_float_sums(self) -> None:
        # Fifteen days of 10/15 sum to 9.999... with plain float addition (Python 3.11's sum); that is 10.00.
        days = {date(2026, 12, d): 10.0 / 15 for d in range(1, 16)}
        assert sa.figures_for(days, date(2026, 12, 31)).month_so_far == 10.00

    def test_a_quiet_day_files_nothing(self, tmp_path) -> None:
        code, rig = _run(tmp_path, WED, _Fetch({"2026-12-14": 0.10, "2026-12-15": 0.20}))
        assert code == 0
        assert rig.rows == []

    def test_yesterday_over_the_daily_limit_alerts_the_advisor(self, tmp_path) -> None:
        code, rig = _run(tmp_path, WED, _Fetch({"2026-12-15": 0.40}))
        assert code == 0
        assert [row["destination"] for row in rig.rows] == ["advisor-lead@kernel"]
        assert "yesterday 0.40 USD, over 0.35" in rig.rows[0]["summary"]
        assert KEY not in rig.rows[0]["body"]

    @pytest.mark.parametrize(("spent", "levels"), [(7.50, ["7.50"]), (10.00, ["7.50", "10.00"])])
    def test_the_month_levels(self, tmp_path, spent, levels) -> None:
        # Spread over many days so neither the daily limit nor the projection is what fires.
        days = {f"2026-12-{day:02d}": spent / 15 for day in range(1, 16)}
        fetch = _Fetch(days)
        _, rig = _run(tmp_path, date(2026, 12, 31), fetch)
        month_rows = [row["summary"] for row in rig.rows if "reached" in row["summary"]]
        assert [summary.rsplit(" ", 1)[-1] for summary in month_rows] == levels

    def test_each_level_alerts_once_a_month(self, tmp_path) -> None:
        fetch = _Fetch({"2026-12-02": 8.0})
        _, first = _run(tmp_path, date(2026, 12, 10), fetch)
        _, second = _run(tmp_path, date(2026, 12, 11), fetch)
        assert any("reached 7.50" in row["summary"] for row in first.rows)
        assert not any("reached 7.50" in row["summary"] for row in second.rows)

    def test_a_new_month_starts_the_levels_again(self, tmp_path) -> None:
        _run(tmp_path, date(2026, 12, 10), _Fetch({"2026-12-02": 8.0}))
        _, rig = _run(tmp_path, date(2027, 1, 10), _Fetch({"2027-01-02": 8.0}))
        assert any("reached 7.50" in row["summary"] for row in rig.rows)

    def test_the_projection_waits_for_five_complete_days(self, tmp_path) -> None:
        # 0.34 a day stays under the daily limit but projects past 10 in a 31-day month: 1.70 spent plus 25 days left.
        days = {f"2026-12-{day:02d}": 0.34 for day in range(1, 6)}
        _, early = _run(tmp_path, date(2026, 12, 5), _Fetch(days))
        assert early.rows == []
        _, rig = _run(tmp_path, date(2026, 12, 6), _Fetch(days))
        assert [row["summary"] for row in rig.rows] == ["RunPod spend on course for 10.20 USD this month"]

    def test_the_projection_is_never_below_the_month_so_far(self) -> None:
        # The 29 Dec dry run: 28 complete days of about 2.03 USD, and 0.32 spent today by the time of the run.
        days = {date(2026, 12, day): 2.03 / 28 for day in range(1, 29)} | {date(2026, 12, 29): 0.32}
        figures = sa.figures_for(days, date(2026, 12, 29))
        assert figures.month_so_far == 2.35
        assert figures.projection == round(2.35 + 2.03 / 28 * 2, 2)  # 2.50
        assert figures.projection >= figures.month_so_far


class TestFailures:
    @pytest.mark.parametrize(
        "error",
        [
            urllib.error.HTTPError("https://api.runpod.io/v2/billing", 403, "Forbidden", {}, None),
            urllib.error.URLError("timed out"),
        ],
    )
    def test_the_api_failing_files_a_failure_row(self, tmp_path, error) -> None:
        def fetch(url, key):
            # Through the real error handling, as the network would raise it.
            original = sa.urllib.request.urlopen

            def boom(*args, **kwargs):
                raise error

            sa.urllib.request.urlopen = boom
            try:
                return sa._http_get(url, key)
            finally:
                sa.urllib.request.urlopen = original

        code, rig = _run(tmp_path, WED, fetch)
        assert code == 1
        assert rig.rows[0]["summary"] == "RunPod spending alert couldn't check today's spend"
        assert "nothing is watching GPU spend" in rig.rows[0]["body"]
        assert KEY not in rig.rows[0]["body"]

    @staticmethod
    def _raising(error):
        def fetch(url, key):
            original = sa.urllib.request.urlopen

            def boom(*args, **kwargs):
                raise error

            sa.urllib.request.urlopen = boom
            try:
                return sa._http_get(url, key)
            finally:
                sa.urllib.request.urlopen = original

        return fetch

    def test_a_403_says_plainly_the_key_lacks_billing_read(self, tmp_path) -> None:
        error = urllib.error.HTTPError("https://api.runpod.io/v2/billing", 403, "Forbidden", {}, None)
        _, rig = _run(tmp_path, WED, self._raising(error))
        assert "(HTTP 403): it lacks the billing:read scope" in rig.rows[0]["body"]

    def test_a_401_says_the_key_is_wrong_or_revoked(self, tmp_path) -> None:
        error = urllib.error.HTTPError("https://api.runpod.io/v2/billing", 401, "Unauthorized", {}, None)
        _, rig = _run(tmp_path, WED, self._raising(error))
        assert "wrong or has been revoked" in rig.rows[0]["body"]

    def test_no_key_files_a_failure_row(self, tmp_path) -> None:
        code, rig = _run(tmp_path, WED, _Fetch(), key=None)
        assert code == 1
        assert sa.KEY_NAME in rig.rows[0]["body"]

    def test_a_failure_is_reported_once_a_day(self, tmp_path) -> None:
        _run(tmp_path, WED, _Fetch(), key=None)
        _, rig = _run(tmp_path, WED, _Fetch(), key=None)
        assert rig.rows == []

    def test_when_the_row_itself_cannot_be_filed_it_exits_2_and_retries_next_run(self, tmp_path) -> None:
        code, _ = _run(tmp_path, WED, _Fetch({"2026-12-15": 0.40}), rig=_Rig(returncode=1))
        assert code == 2
        _, rig = _run(tmp_path, WED, _Fetch({"2026-12-15": 0.40}))
        assert len(rig.rows) == 1


class TestWeeklySummary:
    MON = date(2026, 12, 14)

    def test_a_quiet_monday_says_it_is_still_checking(self, tmp_path) -> None:
        _, rig = _run(tmp_path, self.MON, _Fetch({"2026-12-13": 0.05}))
        assert [row["summary"] for row in rig.rows] == ["RunPod spend: weekly check, under the limits"]

    def test_a_monday_with_an_alert_sends_only_the_alert(self, tmp_path) -> None:
        _, rig = _run(tmp_path, self.MON, _Fetch({"2026-12-13": 0.50}))
        assert [row["summary"] for row in rig.rows] == ["RunPod spend yesterday 0.50 USD, over 0.35"]


class TestDryRun:
    def test_prints_the_rows_and_files_and_saves_nothing(self, tmp_path) -> None:
        out = io.StringIO()
        code, rig = _run(tmp_path, WED, _Fetch({"2026-12-15": 0.40}), dry_run=True, out=out)
        assert code == 0
        assert rig.rows == []
        assert not (tmp_path / "state.json").exists()
        assert "[dry run] would file to advisor-lead@kernel" in out.getvalue()
        assert KEY not in out.getvalue()


class TestTestRow:
    def test_files_one_row_marked_as_a_test(self) -> None:
        rig = _Rig()
        assert sa.send_test_row("rig", "advisor-lead@kernel", rig) == 0
        assert [row["summary"] for row in rig.rows] == ["Test: the daily RunPod spending alert can reach you"]
        assert "no action is needed" in rig.rows[0]["body"]

    def test_says_so_when_the_row_cannot_be_filed(self) -> None:
        assert sa.send_test_row("rig", "advisor-lead@kernel", _Rig(returncode=1)) == 2


class TestNothingMissed:
    def test_a_level_crossed_on_a_months_last_day_is_reported_next_month(self, tmp_path) -> None:
        # The 31 Dec check saw 7.00; the last day added 0.60 after it. The 1 Jan run must still report December.
        december = {f"2026-12-{day:02d}": 7.00 / 30 for day in range(1, 31)}
        _, before = _run(tmp_path, date(2026, 12, 31), _Fetch(december))
        assert not any("reached" in row["summary"] or "ended" in row["summary"] for row in before.rows)
        _, rig = _run(tmp_path, date(2027, 1, 1), _Fetch({**december, "2026-12-31": 0.60}))
        assert "RunPod spend for December 2026 ended at 7.60 USD, past 7.50" in [row["summary"] for row in rig.rows]
        _, again = _run(tmp_path, date(2027, 1, 2), _Fetch({**december, "2026-12-31": 0.60}))
        assert not any("ended" in row["summary"] for row in again.rows)

    def test_a_daily_alert_that_could_not_be_filed_is_sent_on_the_next_run(self, tmp_path) -> None:
        days = {"2026-12-15": 0.40, "2026-12-16": 0.10}
        code, _ = _run(tmp_path, date(2026, 12, 16), _Fetch(days), rig=_Rig(returncode=1))
        assert code == 2
        _, rig = _run(tmp_path, date(2026, 12, 17), _Fetch(days))
        assert [row["summary"] for row in rig.rows] == ["RunPod spend on 2026-12-15 0.40 USD, over 0.35"]
        _, again = _run(tmp_path, date(2026, 12, 18), _Fetch(days))
        assert again.rows == []

    def test_a_first_run_reports_only_yesterday(self, tmp_path) -> None:
        _, rig = _run(tmp_path, WED, _Fetch({"2026-12-10": 0.90, "2026-12-15": 0.10}))
        assert rig.rows == []

    def test_a_monday_with_limits_already_reported_does_not_say_under_the_limits(self, tmp_path) -> None:
        spend = _Fetch({"2026-12-02": 8.0})
        _run(tmp_path, date(2026, 12, 10), spend)  # the 7.50 level goes out here
        _, rig = _run(tmp_path, date(2026, 12, 14), spend)  # a Monday, nothing new
        assert [row["summary"] for row in rig.rows] == [
            "RunPod spend: weekly check, still over a limit (already reported)"
        ]
        assert "the month has reached 7.50" in rig.rows[0]["body"]
        assert "under the limits" not in rig.rows[0]["body"]


class _FailSecond(_Rig):
    """Files the first row, then fails: a run that stops part-way through its alerts."""

    def __call__(self, command):
        result = super().__call__(command)
        result.returncode = 0 if len(self.rows) == 1 else 1
        return result


class TestNoDuplicates:
    def test_a_daily_alert_filed_before_a_failure_is_not_filed_again(self, tmp_path) -> None:
        days = {"2026-12-14": 0.40, "2026-12-15": 0.50}
        _run(tmp_path, date(2026, 12, 14), _Fetch({}))  # a quiet first run sets the starting point
        code, partial = _run(tmp_path, date(2026, 12, 16), _Fetch(days), rig=_FailSecond())
        assert code == 2
        assert len(partial.rows) == 2  # the 14th went out, the 15th failed
        _, retry = _run(tmp_path, date(2026, 12, 17), _Fetch(days))
        assert [row["summary"] for row in retry.rows] == ["RunPod spend on 2026-12-15 0.50 USD, over 0.35"]


class TestNoSilentDeath:
    def test_a_connection_cut_mid_answer_files_a_failure_row(self, tmp_path) -> None:
        error = http.client.IncompleteRead(b"partial")
        code, rig = _run(tmp_path, WED, TestFailures._raising(error))
        assert code == 1
        assert rig.rows[0]["summary"] == "RunPod spending alert couldn't check today's spend"
        assert "couldn't reach RunPod's billing API" in rig.rows[0]["body"]

    def test_any_unexpected_error_files_a_failure_row_without_its_message(self, tmp_path) -> None:
        def fetch(url, key):
            raise ZeroDivisionError(f"something odd with {key}")

        code, rig = _run(tmp_path, WED, fetch)
        assert code == 1
        assert rig.rows[0]["summary"] == "RunPod spending alert couldn't check today's spend"
        assert "unexpected error (ZeroDivisionError)" in rig.rows[0]["body"]
        assert KEY not in rig.rows[0]["body"]

    def test_an_unexpected_error_is_reported_once_a_day(self, tmp_path) -> None:
        def fetch(url, key):
            raise ValueError("boom")

        _run(tmp_path, WED, fetch)
        code, rig = _run(tmp_path, WED, fetch)
        assert code == 1
        assert rig.rows == []

    def test_exits_2_when_even_the_failure_row_cannot_be_filed(self, tmp_path) -> None:
        def fetch(url, key):
            raise ValueError("boom")

        code, _ = _run(tmp_path, WED, fetch, rig=_Rig(returncode=1))
        assert code == 2


class TestOutsideASeat:
    def test_rows_name_their_source_so_cron_can_file_them(self, tmp_path) -> None:
        # Outside a seat (cron), rig queue create refuses a row without --source.
        commands = []

        class _Recording(_Rig):
            def __call__(self, command):
                commands.append(command)
                return super().__call__(command)

        _run(tmp_path, WED, _Fetch({"2026-12-15": 0.50}), rig=_Recording())
        assert commands
        for command in commands:
            assert command[command.index("--source") + 1] == "runpod-spend-alert@auto-music-studio"


class TestSpike:
    """A day over the higher of 5 USD or 3 times the 7 days before it: a row to the advisor and an email to the owner."""

    def test_the_threshold_is_the_higher_of_5_or_3_times_the_week(self) -> None:
        day = date(2026, 12, 15)
        quiet = {date(2026, 12, d): 0.30 for d in range(8, 15)}
        assert sa.spike_threshold(quiet, day) == 5.00  # 3 x 0.30 = 0.90, under the 5.00 floor
        busy = {date(2026, 12, d): 2.00 for d in range(8, 15)}
        assert sa.spike_threshold(busy, day) == 6.00  # 3 x 2.00 beats the floor
        assert sa.spike_threshold(busy | {day: 50.0}, day) == 6.00  # the day itself is left out

    def test_a_spike_goes_to_the_advisor_and_emails_the_owner(self, tmp_path) -> None:
        days = {f"2026-12-{d:02d}": 0.30 for d in range(8, 15)} | {"2026-12-15": 6.40}
        code, rig = _run(tmp_path, WED, _Fetch(days, balance=18.25))
        assert code == 0
        spike = [row for row in rig.rows if "spiked" in row["summary"]]
        assert [row["destination"] for row in spike] == ["advisor-lead@kernel", "owner@external"]
        email = spike[1]
        assert email["args"]["--human-intent"] == "update"
        assert email["body"].splitlines() == [
            "RunPod GPU spend spiked yesterday: 6.40 USD, over the usual line of 5.00 USD.",
            "Spend on 2026-12-15 (UTC): 6.40 USD.",
            "RunPod balance now: 18.25 USD.",
        ]
        assert KEY not in "".join(row["body"] for row in rig.rows)

    def test_a_spike_day_sends_one_row_and_one_email(self, tmp_path) -> None:
        days = {f"2026-12-{d:02d}": 0.30 for d in range(8, 15)} | {"2026-12-15": 6.40}
        _, rig = _run(tmp_path, WED, _Fetch(days))
        assert not any(f"over {sa.DAILY_LIMIT:.2f}" in row["summary"] for row in rig.rows)
        spike = [row["destination"] for row in rig.rows if "spiked" in row["summary"]]
        assert spike == ["advisor-lead@kernel", "owner@external"]

    def test_a_day_over_the_pace_but_under_the_spike_line_gets_the_daily_row_only(self, tmp_path) -> None:
        _, rig = _run(tmp_path, WED, _Fetch({"2026-12-15": 0.40}))
        assert [row["destination"] for row in rig.rows] == ["advisor-lead@kernel"]
        assert "over 0.35" in rig.rows[0]["summary"]

    def test_under_the_line_no_spike(self, tmp_path) -> None:
        days = {f"2026-12-{d:02d}": 2.00 for d in range(8, 15)} | {"2026-12-15": 5.90}  # line is 6.00
        _, rig = _run(tmp_path, WED, _Fetch(days))
        assert not any("spiked" in row["summary"] for row in rig.rows)

    def test_a_failed_email_is_retried_without_a_second_advisor_row(self, tmp_path) -> None:
        days = {f"2026-12-{d:02d}": 0.30 for d in range(8, 15)} | {"2026-12-15": 6.40}

        class _EmailDown(_Rig):
            def __call__(self, command):
                super().__call__(command)
                failed = "owner@external" in command
                return subprocess.CompletedProcess(command, 1 if failed else 0, stdout="", stderr="relay down")

        code, _ = _run(tmp_path, WED, _Fetch(days), rig=_EmailDown())
        assert code == 2
        _, rig = _run(tmp_path, WED, _Fetch(days))
        spike = [row["destination"] for row in rig.rows if "spiked" in row["summary"]]
        assert spike == ["owner@external"]


class TestTopUp:
    """The balance went up since the last run: auto-pay topped it up. First run only records."""

    THU = date(2026, 12, 17)
    FRI = date(2026, 12, 18)

    @staticmethod
    def _email_down():
        class _EmailDown(_Rig):
            def __call__(self, command):
                super().__call__(command)
                failed = "owner@external" in command
                return subprocess.CompletedProcess(command, 1 if failed else 0, stdout="", stderr="relay down")

        return _EmailDown()

    def test_a_failed_email_is_retried_once_without_a_second_advisor_row(self, tmp_path) -> None:
        _run(tmp_path, WED, _Fetch(balance=9.80))
        code, _ = _run(tmp_path, self.THU, _Fetch(balance=34.55), rig=self._email_down())
        assert code == 2
        _, rig = _run(tmp_path, self.FRI, _Fetch(balance=34.30))
        topup = [(row["destination"], row["summary"]) for row in rig.rows if "went up" in row["summary"]]
        assert topup == [
            ("owner@external", "RunPod balance went up 24.75 USD: an auto-pay top-up was probably charged")
        ]
        _, rig = _run(tmp_path, date(2026, 12, 19), _Fetch(balance=34.00))
        assert not any("went up" in row["summary"] for row in rig.rows)

    def test_the_owed_email_still_goes_out_when_the_balance_has_fallen_since(self, tmp_path) -> None:
        _run(tmp_path, WED, _Fetch(balance=9.80))
        _run(tmp_path, self.THU, _Fetch(balance=34.55), rig=self._email_down())
        _, rig = _run(tmp_path, self.FRI, _Fetch(balance=8.10))
        email = [row for row in rig.rows if row["destination"] == "owner@external"]
        assert len(email) == 1 and "from 9.80 to 34.55" in email[0]["body"]

    def test_the_first_run_only_records_the_balance(self, tmp_path) -> None:
        _, rig = _run(tmp_path, WED, _Fetch(balance=12.00))
        assert rig.rows == []
        saved = tmp_path / sa.BALANCE_FILE_NAME
        assert json.loads(saved.read_text())["balance"] == 12.00
        assert saved.stat().st_mode & 0o777 == 0o600
        assert KEY not in saved.read_text()

    def test_a_rise_alerts_the_advisor_and_emails_the_owner(self, tmp_path) -> None:
        _run(tmp_path, WED, _Fetch({"2026-12-15": 0.2}, balance=9.80))
        _, rig = _run(tmp_path, self.THU, _Fetch({"2026-12-16": 0.25}, balance=34.55))
        topup = [row for row in rig.rows if "went up" in row["summary"]]
        assert [row["destination"] for row in topup] == ["advisor-lead@kernel", "owner@external"]
        assert topup[1]["body"].splitlines() == [
            "RunPod balance went up from 9.80 to 34.55 USD: an auto-pay top-up was probably charged to the card.",
            "Spend on 2026-12-16 (UTC): 0.25 USD.",
            "RunPod balance now: 34.55 USD.",
        ]
        assert json.loads((tmp_path / sa.BALANCE_FILE_NAME).read_text())["balance"] == 34.55

    def test_a_fall_is_quiet(self, tmp_path) -> None:
        _run(tmp_path, WED, _Fetch(balance=20.00))
        _, rig = _run(tmp_path, self.THU, _Fetch(balance=19.70))
        assert rig.rows == []

    def test_a_dry_run_records_nothing(self, tmp_path) -> None:
        _run(tmp_path, WED, _Fetch(balance=20.00), dry_run=True)
        assert not (tmp_path / sa.BALANCE_FILE_NAME).exists()

    def test_an_unreadable_balance_is_a_failure_row(self, tmp_path) -> None:
        def fetch(url, key):
            if url == sa.BALANCE_URL:
                return b'{"unexpected": true}'
            return _billing({})

        code, rig = _run(tmp_path, WED, fetch)
        assert code == 1
        assert "balance answer" in rig.rows[0]["body"]


class TestTestEmail:
    def test_one_marked_email_to_the_owner_and_nothing_else(self, tmp_path) -> None:
        rig = _Rig()
        assert sa.send_test_email("rig", tmp_path, rig) == 0
        assert len(rig.rows) == 1
        row = rig.rows[0]
        assert row["destination"] == "owner@external"
        assert row["args"]["--human-intent"] == "update"
        assert row["summary"].startswith("TEST:")
        lines = row["body"].splitlines()
        assert len(lines) == 3 and lines[0].startswith("TEST, nothing happened")
        assert all("example" in line for line in lines[1:])

    def test_a_relay_failure_says_so(self, tmp_path) -> None:
        assert sa.send_test_email("rig", tmp_path, _Rig(returncode=1)) == 2


class TestSpikeBaseline:
    """A day owed from early last month is judged against its real 7 days before, fetched too."""

    def test_a_retried_check_fetches_the_week_before_last_months_first(self, tmp_path) -> None:
        days = {f"2026-11-{d:02d}": 2.00 for d in range(24, 31)} | {"2026-12-01": 5.50}

        def fetch(url, key):
            if url == sa.BALANCE_URL:
                return json.dumps({"balanceAmount": 40.0}).encode()
            start = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["startTime"][0][:10]
            return _billing({day: amount for day, amount in days.items() if day >= start})

        (tmp_path / "state.json").write_text(json.dumps({"sent": [], "checked_through": "2026-11-30"}))
        _, rig = _run(tmp_path, date(2027, 1, 1), fetch)
        assert not any("spiked" in row["summary"] for row in rig.rows)  # 5.50 is under the 6.00 line, not 5.00
