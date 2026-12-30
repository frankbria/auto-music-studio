#!/usr/bin/env python3
"""Daily RunPod spending alert: file a queue row to the advisor when GPU spend passes its limits.

Run once a day by cron, after the UTC day closes, on the machine that holds the keys file and OpenRig, from the user
crontab. Cron runs it from a dedicated clone of main, updated only by an explicit ``git pull`` when this script
changes, so the alert keeps working whatever branch the working checkout is on. ``-I`` keeps the environment and the
user's site packages out; PATH and ``--rig`` are absolute, so cron's bare PATH can't stop a row going out. This
machine runs on UTC-7 (no daylight saving) and Ubuntu's cron ignores CRON_TZ, so 23:15 local is 06:15 UTC:

    git clone https://github.com/frankbria/auto-music-studio ~/.local/share/ams-spend-alert/repo
    15 23 * * * mkdir -p "$HOME/.local/state/ams-spend-alert" && cd "$HOME/.local/share/ams-spend-alert/repo" && PATH=/usr/bin:/bin /usr/bin/python3 -I scripts/runpod-spend-alert.py --rig /home/frankbria/.npm-global/bin/rig >> "$HOME/.local/state/ams-spend-alert/run.log" 2>&1

It reads the account's spend per UTC day from RunPod's billing API (``GET /v2/billing``, which needs a key with the
``billing:read`` scope) and files a row with ``rig queue create`` when:

* yesterday's spend is over :data:`DAILY_LIMIT`;
* the month so far reaches each of :data:`MONTH_LEVELS`;
* from :data:`PROJECTION_FROM_DAY` complete days on, the month's projection is over :data:`PROJECTION_LIMIT`;
* a complete day's spend is over the spike line: the higher of :data:`SPIKE_FLOOR` or :data:`SPIKE_MULTIPLE` times
  the daily average of the :data:`SPIKE_WINDOW` days before it;
* the balance (``GET /v2/billing/balance``) went up since the last run, which means an auto-pay top-up;
* the run itself fails (no key, refused key, network or API error, an answer it can't read), so silence always means
  "under the limits", never "broken".

A spike or a top-up is also emailed to the owner, in three lines, through the hub's relay bridge (a quiet update row
to ``owner@external``, as the nightly checks do). The last balance is kept in ``balance.json`` beside the state file
(mode 600; never the key).

Each level alerts once a month and each failure once a day (a state file records what went out), and on Mondays a
short summary row shows the check is alive. The key is the agents' RunPod key: the ``RUNPOD_API_KEY=`` line of
``~/.openrig/secrets/runpod-agents.env`` (mode 600) on this machine, and only that file, never the environment, where
another RunPod key may be set. It is never printed, logged or sent anywhere but RunPod, and an error names only the
HTTP status. Standard library only, so the system Python runs it.
"""

from __future__ import annotations

import argparse
import calendar
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

#: About 10 USD a month at this daily rate (the owner's monthly line, 29 Dec 2026).
DAILY_LIMIT = 0.35
#: The warning before the owner's line, and the line itself.
MONTH_LEVELS = (7.50, 10.00)
#: A day's spend this far over normal is a spike (advisor, 29 Dec 2026): over the higher of SPIKE_FLOOR USD or
#: SPIKE_MULTIPLE times the daily average of the SPIKE_WINDOW days before it. Auto-pay is on (it adds 25 USD whenever
#: the balance drops below 10), so there is no hard stop at zero and these alerts are the guard.
SPIKE_FLOOR = 5.00
SPIKE_MULTIPLE = 3
SPIKE_WINDOW = 7
#: The month's projection (spend so far, today included, plus the complete days' daily average for each day still to
#: come) alerts above this...
PROJECTION_LIMIT = 10.00
#: ...once this many days of the month are complete, so day 1's few requests can't raise a false alarm.
PROJECTION_FROM_DAY = 5

KEY_NAME = "RUNPOD_API_KEY"
#: The agents' RunPod key, which can read billing (advisor, 29 Dec 2026).
DEFAULT_KEYS_FILE = Path.home() / ".openrig" / "secrets" / "runpod-agents.env"
DEFAULT_STATE_FILE = Path.home() / ".local" / "state" / "ams-spend-alert" / "state.json"
DEFAULT_DESTINATION = "advisor-lead@kernel"
#: The owner's email, through the hub's relay bridge: a quiet update row to this address is emailed to the owner, as the
#: nightly checks do. The address itself lives only in the relay.
OWNER_DESTINATION = "owner@external"
#: The last balance read, kept beside the state file (mode 600; never the key), to notice an auto-pay top-up.
BALANCE_FILE_NAME = "balance.json"
#: Who the rows say they come from. Cron runs outside any seat, where ``rig queue create`` refuses a row with no source;
#: inside a seat, the seat's own identity takes precedence over this.
DEFAULT_SOURCE = "runpod-spend-alert@auto-music-studio"
BILLING_URL = "https://api.runpod.io/v2/billing"
BALANCE_URL = "https://api.runpod.io/v2/billing/balance"
CONSOLE_URL = "https://console.runpod.io/user/billing"
TIMEOUT_SECONDS = 30


class SpendError(Exception):
    """The run could not read this month's spend. The message never holds the key."""


# ---------------------------------------------------------------------------
# Reading the key and the spend
# ---------------------------------------------------------------------------


def load_key(keys_file: Path) -> str:
    """The key, from the keys file's ``RUNPOD_API_KEY=`` line only."""
    try:
        lines = keys_file.read_text().splitlines()
    except OSError:
        raise SpendError(f"the keys file {keys_file}, which holds {KEY_NAME}, can't be read") from None
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == KEY_NAME:
            value = value.strip().strip("'\"")
            if value:
                return value
    raise SpendError(f"{KEY_NAME} isn't in the keys file {keys_file}")


Fetch = Callable[[str, str], bytes]


def _http_get(url: str, key: str) -> bytes:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise SpendError(
                f"RunPod refused the key (HTTP 403): it lacks the billing:read scope. "
                f"{KEY_NAME} in {DEFAULT_KEYS_FILE.name} needs a key that can read billing"
            ) from None
        if exc.code == 401:
            raise SpendError(
                f"RunPod didn't accept the key (HTTP 401): {KEY_NAME} in {DEFAULT_KEYS_FILE.name} is wrong or has "
                "been revoked"
            ) from None
        raise SpendError(f"RunPod's billing API answered HTTP {exc.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        # HTTPException covers a connection cut mid-answer (IncompleteRead) and a garbled one (BadStatusLine).
        reason = getattr(exc, "reason", exc)
        raise SpendError(f"couldn't reach RunPod's billing API: {reason}") from None


def fetch_daily(key: str, start: date, end: date, fetch: Fetch = _http_get) -> dict[date, float]:
    """Spend in USD per UTC day, ``start`` to ``end`` inclusive. Days with no record spent nothing."""
    query = urllib.parse.urlencode(
        {
            "bucketSize": "day",
            "startTime": f"{start.isoformat()}T00:00:00Z",
            "endTime": f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z",
        }
    )
    raw = fetch(f"{BILLING_URL}?{query}", key)
    try:
        records = json.loads(raw)["records"]
        daily: dict[date, float] = {}
        for record in records:
            day = datetime.fromisoformat(record["startTime"].replace("Z", "+00:00")).astimezone(timezone.utc).date()
            daily[day] = daily.get(day, 0.0) + float(record["totalAmount"])
    except (ValueError, KeyError, TypeError) as exc:
        raise SpendError(f"RunPod's billing answer wasn't in the expected shape ({type(exc).__name__})") from None
    return daily


def fetch_balance(key: str, fetch: Fetch = _http_get) -> float:
    """The account's balance in USD (``GET /v2/billing/balance``, ``balanceAmount``)."""
    raw = fetch(BALANCE_URL, key)
    try:
        return round(float(json.loads(raw)["balanceAmount"]), 2)
    except (ValueError, KeyError, TypeError) as exc:
        raise SpendError(f"RunPod's balance answer wasn't in the expected shape ({type(exc).__name__})") from None


def load_balance(path: Path) -> float | None:
    """The balance the last run read, or None on a first run (or a damaged file: it then just records again)."""
    try:
        return float(json.loads(path.read_text())["balance"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_balance(path: Path, balance: float, today: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"balance": balance, "read_on": today.isoformat()}, handle)
    os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# Deciding what to send
# ---------------------------------------------------------------------------


@dataclass
class Figures:
    today: date
    yesterday: float
    month_so_far: float
    projection: float | None
    balance: float | None = None

    def lines(self) -> list[str]:
        out = [
            f"- Yesterday ({(self.today - timedelta(days=1)).isoformat()}): {self.yesterday:.2f} USD "
            f"(limit {DAILY_LIMIT:.2f})",
            f"- {self.today.strftime('%B')} so far, today included: {self.month_so_far:.2f} USD "
            f"(levels {' and '.join(f'{level:.2f}' for level in MONTH_LEVELS)})",
        ]
        if self.projection is not None:
            out.append(f"- Projected for the month: {self.projection:.2f} USD (limit {PROJECTION_LIMIT:.2f})")
        else:
            out.append(f"- Projected for the month: from day {PROJECTION_FROM_DAY + 1} on")
        if self.balance is not None:
            out.append(f"- RunPod balance now: {self.balance:.2f} USD (auto-pay adds 25 below 10)")
        return out


def figures_for(daily: dict[date, float], today: date) -> Figures:
    first = today.replace(day=1)
    yesterday = today - timedelta(days=1)
    # Money compares in whole cents: summed floats can land a hair under a level (9.999... for 10.00) on some Pythons.
    month_so_far = round(sum(amount for day, amount in daily.items() if first <= day <= today), 2)
    complete_days = today.day - 1
    projection = None
    if complete_days >= PROJECTION_FROM_DAY:
        # What is already spent, plus the complete days' rate for the days after today. Never below the month so far,
        # and today's few hours (the check runs early in the UTC day) don't water the rate down.
        complete = sum(amount for day, amount in daily.items() if first <= day < today)
        days_left = calendar.monthrange(today.year, today.month)[1] - today.day
        projection = round(month_so_far + complete / complete_days * days_left, 2)
    return Figures(today, round(daily.get(yesterday, 0.0), 2), month_so_far, projection)


@dataclass
class Alert:
    key: str
    summary: str
    reason: str
    #: Also emailed to the owner (spikes and top-ups): the three lines of that email.
    owner_lines: list[str] | None = None


@dataclass
class State:
    """What went out. ``sent`` holds one key per row filed (``month:2026-12:7.50``, ``daily:2026-12-14``...);
    ``checked_through`` is the last day whose daily check fully went out, so a day whose row couldn't be filed is
    still owed on the next run. ``pending`` holds top-up alerts found but not yet fully sent (the advisor row or the
    owner's email still owed): a top-up is found once, by comparing balances, so it is kept here until both parts
    are out, while the balance it was found against moves on."""

    sent: list[str] = field(default_factory=list)
    checked_through: str = ""
    pending: list[dict] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> State:
        try:
            data = json.loads(path.read_text())
            return cls(
                sent=[str(item) for item in data.get("sent", [])],
                checked_through=str(data.get("checked_through", "")),
                pending=[dict(item) for item in data.get("pending", []) if isinstance(item, dict)],
            )
        except (OSError, ValueError, AttributeError, TypeError):
            # A missing or damaged state file starts afresh: at worst a level alerts twice.
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"sent": self.sent, "checked_through": self.checked_through, "pending": self.pending})
        )

    def pruned(self, today: date) -> State:
        """Keep only what this month's and last month's checks can still need."""
        oldest = _previous_month_first(today).isoformat()  # 2026-11-01

        def recent(key: str) -> bool:
            period = key.split(":")[1] if ":" in key else ""  # "2026-12" or "2026-12-14"
            return period >= oldest[: len(period)]

        return State(
            sent=[key for key in self.sent if recent(key)], checked_through=self.checked_through, pending=self.pending
        )


def _previous_month_first(today: date) -> date:
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def _owed_after(today: date, state: State) -> date:
    """Complete days after this one, up to yesterday, are still owed a check: every day after ``checked_through``
    (yesterday alone on a first run), so a day whose row couldn't be filed is reported on the next run."""
    yesterday = today - timedelta(days=1)
    try:
        after = date.fromisoformat(state.checked_through)
    except ValueError:
        after = yesterday - timedelta(days=1)
    return max(after, _previous_month_first(today) - timedelta(days=1))


def owed_days(daily: dict[date, float], today: date, state: State) -> list[tuple[date, float]]:
    """Complete days over the daily limit not yet reported."""
    after, yesterday = _owed_after(today, state), today - timedelta(days=1)
    return [
        (day, round(amount, 2))
        for day, amount in sorted(daily.items())
        if after < day <= yesterday and round(amount, 2) > DAILY_LIMIT
    ]


def spike_threshold(daily: dict[date, float], day: date) -> float:
    """The higher of SPIKE_FLOOR and SPIKE_MULTIPLE times the daily average of the SPIKE_WINDOW days before ``day``
    (days with no record spent nothing; the day itself is left out, so a spike can't raise its own bar)."""
    window = sum(daily.get(day - timedelta(days=n), 0.0) for n in range(1, SPIKE_WINDOW + 1))
    return round(max(SPIKE_FLOOR, SPIKE_MULTIPLE * window / SPIKE_WINDOW), 2)


def spike_days(daily: dict[date, float], today: date, state: State) -> list[tuple[date, float, float]]:
    """Owed complete days over their spike threshold: (day, spend, threshold)."""
    after, yesterday = _owed_after(today, state), today - timedelta(days=1)
    out = []
    for day, amount in sorted(daily.items()):
        if after < day <= yesterday:
            threshold = spike_threshold(daily, day)
            if round(amount, 2) > threshold:
                out.append((day, round(amount, 2), threshold))
    return out


def _balance_text(balance: float | None) -> str:
    return f"{balance:.2f} USD" if balance is not None else "not read"


def _level_alerts(month: date, total: float, state: State, ended: bool) -> list[Alert]:
    label = month.strftime("%B %Y")
    out = []
    for level in MONTH_LEVELS:
        key = f"month:{month.strftime('%Y-%m')}:{level:.2f}"
        if total >= level and key not in state.sent:
            if ended:
                summary = f"RunPod spend for {label} ended at {total:.2f} USD, past {level:.2f}"
                reason = (
                    f"{label}'s GPU spend reached {level:.2f} USD on its last day, after the previous check. "
                    "The owner asked to hear before it passes about 10 USD a month."
                )
            else:
                summary = f"RunPod spend this month {total:.2f} USD, reached {level:.2f}"
                reason = (
                    f"This month's GPU spend reached {level:.2f} USD. The owner asked to hear before it passes "
                    "about 10 USD a month."
                )
            out.append(Alert(key, summary, reason))
    return out


def alerts_for(figures: Figures, state: State, daily: dict[date, float]) -> list[Alert]:
    """The alerts this run owes, leaving out any already sent: each day over the limit once, each month level once
    a month (last month's final total included, so a level crossed on its last day is still reported), the
    projection once a month."""
    today = figures.today
    yesterday = today - timedelta(days=1)
    alerts: list[Alert] = []
    # A spike day gets the spike row (and the owner's email) instead of the daily-limit row: one row for one big day.
    spiked = {day for day, _, _ in spike_days(daily, today, state)}
    for day, amount in owed_days(daily, today, state):
        if f"daily:{day.isoformat()}" in state.sent or day in spiked:
            continue  # filed on a run that failed later, or a spike row says it
        when = "yesterday" if day == yesterday else f"on {day.isoformat()}"
        alerts.append(
            Alert(
                f"daily:{day.isoformat()}",
                f"RunPod spend {when} {amount:.2f} USD, over {DAILY_LIMIT:.2f}",
                f"GPU spend {when} passed the daily limit of {DAILY_LIMIT:.2f} USD (about 10 USD a month at that rate).",
            )
        )
    for day, amount, threshold in spike_days(daily, today, state):
        key = f"spike:{day.isoformat()}"
        if key in state.sent and f"email:{key}" in state.sent:
            continue
        when = "yesterday" if day == yesterday else f"on {day.isoformat()}"
        alerts.append(
            Alert(
                key,
                f"RunPod spend spiked {when}: {amount:.2f} USD, over {threshold:.2f}",
                f"GPU spend {when} was {amount:.2f} USD, over the spike line of {threshold:.2f} USD (the higher of "
                f"{SPIKE_FLOOR:.2f} USD or {SPIKE_MULTIPLE} times the daily average of the {SPIKE_WINDOW} days "
                "before). Auto-pay is on, so nothing stops spend at a zero balance.",
                [
                    f"RunPod GPU spend spiked {when}: {amount:.2f} USD, over the usual line of {threshold:.2f} USD.",
                    f"Spend on {day.isoformat()} (UTC): {amount:.2f} USD.",
                    f"RunPod balance now: {_balance_text(figures.balance)}.",
                ],
            )
        )
    previous = _previous_month_first(today)
    previous_total = round(sum(amount for day, amount in daily.items() if previous <= day < today.replace(day=1)), 2)
    alerts += _level_alerts(previous, previous_total, state, ended=True)
    alerts += _level_alerts(today.replace(day=1), figures.month_so_far, state, ended=False)
    projection_key = f"projection:{today.strftime('%Y-%m')}"
    if figures.projection is not None and figures.projection > PROJECTION_LIMIT and projection_key not in state.sent:
        alerts.append(
            Alert(
                projection_key,
                f"RunPod spend on course for {figures.projection:.2f} USD this month",
                f"At the rate of the month's complete days, GPU spend would reach {figures.projection:.2f} USD "
                f"this month, over {PROJECTION_LIMIT:.2f}.",
            )
        )
    return alerts


def topup_alert(figures: Figures, last_balance: float | None) -> Alert | None:
    """The balance went up since the last run: an auto-pay top-up (or a payment) was charged. None on a first run."""
    if last_balance is None or figures.balance is None or figures.balance <= last_balance + 0.005:
        return None
    rise = figures.balance - last_balance
    yesterday = (figures.today - timedelta(days=1)).isoformat()
    return Alert(
        f"topup:{figures.today.isoformat()}",
        f"RunPod balance went up {rise:.2f} USD: an auto-pay top-up was probably charged",
        f"The RunPod balance rose from {last_balance:.2f} to {figures.balance:.2f} USD since the last check. Auto-pay "
        "adds 25 USD whenever the balance drops below 10, so a card charge has probably been made.",
        [
            f"RunPod balance went up from {last_balance:.2f} to {figures.balance:.2f} USD: an auto-pay top-up was "
            "probably charged to the card.",
            f"Spend on {yesterday} (UTC): {figures.yesterday:.2f} USD.",
            f"RunPod balance now: {figures.balance:.2f} USD.",
        ],
    )


def limits_passed(figures: Figures) -> list[str]:
    """The limits the figures are over now, whether or not they were already reported."""
    passed = []
    if figures.yesterday > DAILY_LIMIT:
        passed.append(f"yesterday's spend is over {DAILY_LIMIT:.2f}")
    reached = [level for level in MONTH_LEVELS if figures.month_so_far >= level]
    if reached:
        passed.append(f"the month has reached {reached[-1]:.2f}")
    if figures.projection is not None and figures.projection > PROJECTION_LIMIT:
        passed.append(f"the month is on course for over {PROJECTION_LIMIT:.2f}")
    return passed


def alert_body(alert: Alert, figures: Figures) -> str:
    return "\n".join(
        [
            f"# {alert.summary}",
            "",
            alert.reason,
            "",
            *figures.lines(),
            "",
            f"Figures are RunPod's own, read from its billing API for the account's whole spend; "
            f"details in the RunPod console, Billing: {CONSOLE_URL}",
            "",
            "Sent by scripts/runpod-spend-alert.py (the daily spending alert).",
        ]
    )


def summary_title(figures: Figures) -> str:
    if limits_passed(figures):
        return "RunPod spend: weekly check, still over a limit (already reported)"
    return "RunPod spend: weekly check, under the limits"


def summary_body(figures: Figures) -> str:
    passed = limits_passed(figures)
    if passed:
        status = (
            "The daily spending alert ran. No new limit was passed since its last rows, but spend is still over: "
            + "; ".join(passed)
            + "."
        )
    else:
        status = "The daily spending alert ran and found nothing over its limits."
    return "\n".join(
        [
            f"# {summary_title(figures)}",
            "",
            status,
            "",
            *figures.lines(),
            "",
            "Sent by scripts/runpod-spend-alert.py every Monday, so a silent week means it is still checking.",
        ]
    )


def failure_body(error: SpendError) -> str:
    return "\n".join(
        [
            "# RunPod spending alert couldn't check today's spend",
            "",
            f"What went wrong: {error}.",
            "",
            "Until this is fixed, nothing is watching GPU spend. Check the RunPod console, Billing: " + CONSOLE_URL,
            "",
            "Sent by scripts/runpod-spend-alert.py (the daily spending alert).",
        ]
    )


# ---------------------------------------------------------------------------
# Filing rows
# ---------------------------------------------------------------------------

Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, timeout=120)


def find_rig(explicit: str | None) -> str:
    """The ``rig`` command: as given, else on PATH, else where npm puts it (cron's PATH is bare)."""
    if explicit:
        return explicit
    found = shutil.which("rig")
    if found:
        return found
    fallback = Path.home() / ".npm-global" / "bin" / "rig"
    return str(fallback)


def file_row(rig: str, destination: str, summary: str, body: str, run: Runner = _run) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
        handle.write(body)
        body_path = handle.name
    try:
        result = run(
            [
                rig,
                "queue",
                "create",
                "--source",
                DEFAULT_SOURCE,
                "--destination",
                destination,
                "--summary",
                summary,
                "--body-file",
                body_path,
            ]
        )
    finally:
        os.unlink(body_path)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise RuntimeError(f"rig queue create failed ({result.returncode}): {detail[0]}")


def email_owner(rig: str, summary: str, lines: list[str], evidence: Path, run: Runner = _run) -> None:
    """Email the owner through the hub's relay bridge, the way the nightly checks do: a quiet update row to
    ``owner@external``, which the bridge emails. The address and any relay settings live only in the relay. The
    email's three lines are kept in ``evidence`` (the state folder), which the row points to."""
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text("\n".join(lines) + "\n")
    result = run(
        [
            rig,
            "queue",
            "create",
            "--source",
            DEFAULT_SOURCE,
            "--destination",
            OWNER_DESTINATION,
            "--human-intent",
            "update",
            "--tags",
            "ops,runpod,spend-alert",
            "--summary",
            summary,
            "--body-file",
            str(evidence),
            "--evidence-ref",
            str(evidence),
        ]
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise RuntimeError(f"the owner's email row failed ({result.returncode}): {detail[0]}")


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _check(
    *,
    today: date,
    keys_file: Path,
    state_file: Path,
    destination: str,
    rig: str,
    dry_run: bool,
    fetch: Fetch = _http_get,
    runner: Runner = _run,
    out=sys.stdout,
) -> int:
    """One daily check. Returns 0 when it ran (alerting or not), 1 when it reported a failure, 2 when it couldn't."""
    state = State.load(state_file).pruned(today)
    balance_file = state_file.parent / BALANCE_FILE_NAME

    def send(key: str, summary: str, body: str) -> None:
        if dry_run:
            print(f"[dry run] would file to {destination}: {summary}\n{body}\n", file=out)
            return
        file_row(rig, destination, summary, body, runner)
        state.sent.append(key)
        state.save(state_file)

    def send_owner(key: str, summary: str, lines: list[str]) -> None:
        if dry_run:
            print(f"[dry run] would email the owner: {summary}\n" + "\n".join(lines) + "\n", file=out)
            return
        email_owner(rig, summary, lines, state_file.parent / f"email-{key.replace(':', '-')}.md", runner)
        state.sent.append(f"email:{key}")
        state.save(state_file)

    try:
        key = load_key(keys_file)
        # From the first of last month: a level crossed on a month's last day is caught on the next month's first run.
        # SPIKE_WINDOW days more, so a spike check on last month's first days still has its whole baseline.
        daily = fetch_daily(key, _previous_month_first(today) - timedelta(days=SPIKE_WINDOW), today, fetch)
        figures = figures_for(daily, today)
        figures.balance = fetch_balance(key, fetch)
    except SpendError as error:
        failure_key = f"failure:{today.isoformat()}"
        print(f"{today.isoformat()} spend check failed: {error}", file=out)
        if failure_key in state.sent:
            return 1
        try:
            send(failure_key, "RunPod spending alert couldn't check today's spend", failure_body(error))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"{today.isoformat()} and the failure row couldn't be filed: {exc}", file=sys.stderr)
            return 2
        return 1

    print(
        f"{today.isoformat()} yesterday {figures.yesterday:.2f} USD, month so far {figures.month_so_far:.2f} USD"
        + (f", projected {figures.projection:.2f} USD" if figures.projection is not None else "")
        + f", spike line {spike_threshold(daily, today - timedelta(days=1)):.2f} USD"
        + f", balance {figures.balance:.2f} USD",
        file=out,
    )
    last_balance = load_balance(balance_file)
    try:
        if not state.checked_through and not dry_run:
            # A first run owes yesterday only. Recorded before anything is sent, so that if a row can't be filed the
            # next run still owes that day instead of starting afresh from its own yesterday.
            state.checked_through = (today - timedelta(days=2)).isoformat()
            state.save(state_file)
        alerts = alerts_for(figures, state, daily)
        top_up = topup_alert(figures, last_balance)
        if not dry_run:
            # Recorded before anything is sent: the top-up is kept as pending until both its parts are out, and the
            # balance moves on at once, so a retry sends only what's still owed and never finds the same rise again.
            if top_up is not None and all(item.get("key") != top_up.key for item in state.pending):
                state.pending.append(asdict(top_up))
            state.save(state_file)
            save_balance(balance_file, figures.balance, today)
            alerts.extend(Alert(**item) for item in state.pending)
        elif top_up is not None:
            alerts.append(top_up)
        for alert in alerts:
            # A spike or top-up goes to the advisor and to the owner; each is recorded on its own, so a retry after one
            # failed doesn't send the other twice.
            if alert.key not in state.sent:
                send(alert.key, alert.summary, alert_body(alert, figures))
            if alert.owner_lines and f"email:{alert.key}" not in state.sent:
                send_owner(alert.key, alert.summary, alert.owner_lines)
        if not dry_run:
            state.pending = [
                item
                for item in state.pending
                if not (item["key"] in state.sent and f"email:{item['key']}" in state.sent)
            ]
            # Every day up to yesterday has now been reported: only from here is a day no longer owed.
            state.checked_through = (today - timedelta(days=1)).isoformat()
            state.save(state_file)
        # A Monday that sent an alert has said its figures already; the summary is for the weeks with no new alert,
        # and says "under the limits" only when spend really is.
        summary_key = f"summary:{today.isoformat()}"
        if today.weekday() == 0 and not alerts and summary_key not in state.sent:
            send(summary_key, summary_title(figures), summary_body(figures))
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"{today.isoformat()} an alert row couldn't be filed: {exc}", file=sys.stderr)
        return 2
    return 0


def run(
    *,
    today: date,
    keys_file: Path,
    state_file: Path,
    destination: str,
    rig: str,
    dry_run: bool,
    fetch: Fetch = _http_get,
    runner: Runner = _run,
    out=sys.stdout,
) -> int:
    """One daily check. Any error the check didn't expect still files the failure row and exits non-zero, so a
    silent run always means "under the limits", never "crashed". The row names only the error's type: an
    unexpected error's message could hold anything."""
    try:
        return _check(
            today=today,
            keys_file=keys_file,
            state_file=state_file,
            destination=destination,
            rig=rig,
            dry_run=dry_run,
            fetch=fetch,
            runner=runner,
            out=out,
        )
    except Exception as exc:  # noqa: BLE001 - the whole point: nothing may end a run without a row
        print(f"{today.isoformat()} spend check stopped on an unexpected {type(exc).__name__}", file=sys.stderr)
        error = SpendError(f"the check stopped on an unexpected error ({type(exc).__name__})")
        failure_key = f"failure:{today.isoformat()}"
        try:
            state = State.load(state_file)
            if failure_key in state.sent:
                return 1
            if dry_run:
                print(
                    f"[dry run] would file to {destination}: RunPod spending alert couldn't check today's spend",
                    file=out,
                )
                return 1
            file_row(
                rig, destination, "RunPod spending alert couldn't check today's spend", failure_body(error), runner
            )
            state.sent.append(failure_key)
            state.save(state_file)
        except Exception as report_exc:  # noqa: BLE001
            print(
                f"{today.isoformat()} and the failure row couldn't be filed: {type(report_exc).__name__}",
                file=sys.stderr,
            )
            return 2
        return 1


def send_test_row(rig: str, destination: str, run: Runner = _run) -> int:
    """File one row marked as a test, so the go-live check proves rows reach the advisor from cron's environment."""
    body = "\n".join(
        [
            "# Test: the daily RunPod spending alert can reach you",
            "",
            "This is a test row, filed on purpose to prove the alert's rows get through from cron's environment. "
            "Nothing is wrong and no action is needed.",
            "",
            "Sent by scripts/runpod-spend-alert.py --test-row.",
        ]
    )
    try:
        file_row(rig, destination, "Test: the daily RunPod spending alert can reach you", body, run)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"the test row couldn't be filed: {exc}", file=sys.stderr)
        return 2
    print(f"test row filed to {destination}")
    return 0


TEST_EMAIL_SUMMARY = "TEST: RunPod spend alert email (nothing happened, no action needed)"


def send_test_email(rig: str, evidence_dir: Path, run: Runner = _run) -> int:
    """Email the owner one example alert, marked TEST, through the relay, so the owner sees what a real one looks like.
    No RunPod call; the figures are examples and say so."""
    lines = [
        'TEST, nothing happened: a real alert reads like "RunPod GPU spend spiked yesterday: 6.40 USD, over the usual '
        'line of 5.00 USD."',
        "Spend on that day (UTC): 6.40 USD (example figure).",
        "RunPod balance now: 18.25 USD (example figure).",
    ]
    try:
        email_owner(rig, TEST_EMAIL_SUMMARY, lines, evidence_dir / "email-test.md", run)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"the test email couldn't be sent: {exc}", file=sys.stderr)
        return 2
    print("test email row filed for the owner")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--keys-file", type=Path, default=DEFAULT_KEYS_FILE)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--destination", default=DEFAULT_DESTINATION, help="Who the rows go to.")
    parser.add_argument("--rig", help="Path to the rig command (default: on PATH, else ~/.npm-global/bin/rig).")
    parser.add_argument("--dry-run", action="store_true", help="Print the figures and the rows; file and save nothing.")
    parser.add_argument(
        "--test-row",
        action="store_true",
        help="File one row marked as a test, to prove rows get through; nothing else.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Email the owner one example alert marked TEST, through the relay; nothing else.",
    )
    args = parser.parse_args(argv)
    rig = find_rig(args.rig)
    if args.test_row:
        return send_test_row(rig, args.destination)
    if args.test_email:
        return send_test_email(rig, args.state_file.parent)
    return run(
        today=datetime.now(timezone.utc).date(),
        keys_file=args.keys_file,
        state_file=args.state_file,
        destination=args.destination,
        rig=rig,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
