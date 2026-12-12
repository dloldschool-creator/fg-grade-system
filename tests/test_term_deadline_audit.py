"""Removing a passed submission deadline leaves an audited trail.

Until 2026-09-26 a deadline was advisory; now the day after it the Gradebook
turns read-only, and the only way back in is a Super Admin moving or clearing
the deadline on School Years & Terms. That edit used to write nothing at all,
so grades could move after the school said they would not, with no record of
who allowed it or why.

The rule is blind to the OPEN/CLOSED switch on purpose: keyed on "the term
ended up open", it was beaten by clearing the deadline while CLOSED and
opening the term in a second save.

The page tests drive the real `render()` against the live database but never
let it commit: `session.commit` is swapped for a function that captures the
pending audit entries and rolls back.
"""

from datetime import date, timedelta

import pytest
from streamlit.testing.v1 import AppTest

from app import audit_service
from app.admin_pages import audit_log
from app.encoding_window import lifts_passed_deadline

TODAY = date(2026, 10, 10)
PAST = TODAY - timedelta(days=3)
OLDER = TODAY - timedelta(days=9)
FUTURE = TODAY + timedelta(days=3)


# --- the rule, as pure logic ------------------------------------------------


def test_moving_a_passed_deadline_forward_lifts_it():
    assert lifts_passed_deadline(PAST, FUTURE, TODAY)


def test_clearing_a_passed_deadline_lifts_it():
    assert lifts_passed_deadline(PAST, None, TODAY)


def test_moving_it_to_today_lifts_it_because_the_deadline_day_is_still_open():
    assert lifts_passed_deadline(PAST, TODAY, TODAY)


def test_moving_a_passed_deadline_to_another_passed_day_lifts_nothing():
    assert not lifts_passed_deadline(PAST, OLDER, TODAY)
    assert not lifts_passed_deadline(PAST, PAST, TODAY)


def test_a_deadline_that_has_not_passed_is_not_lifted_by_editing_it():
    assert not lifts_passed_deadline(FUTURE, None, TODAY)
    assert not lifts_passed_deadline(FUTURE, PAST, TODAY)
    assert not lifts_passed_deadline(TODAY, FUTURE, TODAY)


def test_a_term_with_no_deadline_has_nothing_to_lift():
    assert not lifts_passed_deadline(None, FUTURE, TODAY)
    assert not lifts_passed_deadline(None, None, TODAY)


# --- the vocabulary ----------------------------------------------------------


def test_the_action_requires_a_reason_and_is_filterable_in_the_viewer():
    assert audit_service.TERM_DEADLINE_LIFTED in audit_service.REASON_REQUIRED
    assert audit_service.TERM_DEADLINE_LIFTED in audit_log.ALL_ACTIONS


def test_recording_it_without_a_reason_is_refused():
    with pytest.raises(ValueError):
        audit_service.record(
            session=None,
            action=audit_service.TERM_DEADLINE_LIFTED,
            object_type="terms",
            object_id=None,
        )


# --- the page ----------------------------------------------------------------

SCRIPT = """
import contextlib
from datetime import datetime, timedelta
import streamlit as st
from app.admin_pages import school_years as page
from app.auth import AuthUser
from app.database import SessionLocal
from app.display_time import SCHOOL_TZ
from app.models.admin import AuditLog
from app.models.enums import GradeEncodingStatus
from app.models.organization import Term

page.require_role = lambda *roles: AuthUser(
    id="00000000-0000-0000-0000-000000000001",
    supabase_auth_user_id="x",
    email="admin@example.com",
    full_name="TEST ADMIN",
    access_token="",
    refresh_token="",
    role_codes={"SUPER_ADMIN"},
)

STATE = __STATE__

@contextlib.contextmanager
def fake_session():
    s = SessionLocal()
    try:
        term = s.query(Term).order_by(Term.created_at).first()
        today = datetime.now(SCHOOL_TZ).date()
        term.submission_deadline = today - timedelta(days=STATE["days_late"])
        term.grade_encoding_status = (
            GradeEncodingStatus.OPEN if STATE["open"] else GradeEncodingStatus.CLOSED
        )
        st.session_state["term_id"] = str(term.id)

        def capture():
            st.session_state["entries"] = [
                (e.action, e.previous_value, e.new_value, e.reason)
                for e in s.new
                if isinstance(e, AuditLog)
            ]
            s.rollback()

        s.commit = capture
        yield s
    finally:
        s.rollback()
        s.close()

page.get_session = fake_session
page.render()
"""


def _run(**state):
    at = AppTest.from_string(SCRIPT.replace("__STATE__", repr(state)), default_timeout=120)
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]
    return at


def _term_form(at):
    term_id = at.session_state["term_id"]
    return term_id


def _save(at, *, clear_deadline=False, reason=None):
    term_id = _term_form(at)
    if clear_deadline:
        at.checkbox(key=f"term_no_deadline_{term_id}").check()
    if reason is not None:
        # The key carries a generation suffix so a saved reason can be cleared.
        box = next(
            w for w in at.text_area if w.key.startswith(f"term_deadline_reason_{term_id}")
        )
        box.set_value(reason)
    buttons = [
        b for b in at.get("button")
        if b.proto.form_id == f"edit_term_{term_id}"
    ]
    assert len(buttons) == 1
    buttons[0].click().run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]


def test_lifting_a_passed_deadline_with_a_reason_is_audited_once():
    at = _run(days_late=3, open=True)
    _save(at, clear_deadline=True, reason="Teacher on approved leave until Oct 3")

    entries = at.session_state["entries"]
    assert [e[0] for e in entries] == [audit_service.TERM_DEADLINE_LIFTED]
    _, previous, new, reason = entries[0]
    assert previous["submission_deadline"] is not None
    assert new["submission_deadline"] is None
    assert reason == "Teacher on approved leave until Oct 3"
    # A saved reason is cleared so the next lift can't reuse it unread.
    term_id = at.session_state["term_id"]
    boxes = [w for w in at.text_area if w.key.startswith(f"term_deadline_reason_{term_id}")]
    assert [b.value for b in boxes] == [""]


def test_it_is_audited_even_when_the_term_stays_closed():
    """The hole the first version had: clear while CLOSED, open afterwards."""
    at = _run(days_late=3, open=False)
    _save(at, clear_deadline=True, reason="Principal extended it for the late section")

    entries = at.session_state["entries"]
    assert [e[0] for e in entries] == [audit_service.TERM_DEADLINE_LIFTED]
    assert entries[0][2]["grade_encoding_status"] == "CLOSED"


def test_lifting_without_a_reason_is_refused_and_writes_nothing():
    at = _run(days_late=3, open=True)
    _save(at, clear_deadline=True, reason="")

    assert "entries" not in at.session_state, "the save must not have committed"
    # Not vacuous: the save was attempted and refused, and the page said why.
    assert any("reason is required" in str(e.value) for e in at.error), [
        e.value for e in at.error
    ]


def test_a_save_that_lifts_nothing_writes_no_entry_and_needs_no_reason():
    at = _run(days_late=0, open=True)  # deadline is today: not past
    _save(at, clear_deadline=True)

    entries = at.session_state["entries"]
    assert not [e for e in entries if e[0] == audit_service.TERM_DEADLINE_LIFTED]
