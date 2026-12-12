"""Whether a term's grade encoding is still open.

One definition, shared by the Gradebook (which stops accepting grades) and
the parent-notice sender (which refuses to email a term card until grades
can no longer change, spec §78.4). Pure: it takes the term's OPEN/CLOSED
switch as a bool so this module never imports `app.models`.
"""

from datetime import date


def days_past_deadline(deadline: date | None, today: date | None = None) -> int | None:
    """How many days late encoding is, or None when it isn't (or when the
    term has no deadline set).

    Kept separate from the drawing so the boundary is testable: on the
    deadline itself nothing is late, and the day after is one day late.
    """
    if deadline is None:
        return None
    overdue = ((today or date.today()) - deadline).days
    return overdue if overdue > 0 else None


def encoding_is_open(status_open: bool, deadline: date | None, today: date) -> bool:
    """Whether teachers may encode a term's grades.

    Two gates, both must pass: the term's OPEN/CLOSED switch, and — when a
    deadline is set — the calendar. Until 2026-09-26 the deadline was
    advisory (a warning banner) and only the switch closed encoding; the
    school decided a set deadline should close it too. The deadline day
    itself is still open (`days_past_deadline`). To let a late teacher
    finish, a Super Admin moves or clears the deadline on School Years &
    Terms — the switch alone no longer reopens a past-deadline term.
    """
    return status_open and days_past_deadline(deadline, today=today) is None


def lifts_passed_deadline(
    old_deadline: date | None, new_deadline: date | None, today: date
) -> bool:
    """Whether a save removes a deadline that has already passed — moved to
    a day that is not past, or cleared.

    Deliberately blind to the OPEN/CLOSED switch. An earlier version asked
    "did this save make a late term encodable?", and two saves defeated it:
    clear the passed deadline while the term is CLOSED (not a reopen, so
    nothing recorded), then switch it OPEN (an ordinary open, with no
    deadline left to compare). Lifting the deadline is the act that lets
    grades move after the school said they would not, so it is the thing
    recorded; the switch can follow at any time.

    Moving a passed deadline to another passed day lifts nothing, and
    neither does editing a deadline that has not passed yet.
    """
    return (
        days_past_deadline(old_deadline, today=today) is not None
        and days_past_deadline(new_deadline, today=today) is None
    )
