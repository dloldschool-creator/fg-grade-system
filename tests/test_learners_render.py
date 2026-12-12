"""The Learner Masterlist, rendered through Streamlit's own runtime.

Added after the live page went down on 2026-10-04: the parent-contact
form, drawn once per learner, gave every learner's widgets the same keys,
and Streamlit refused the second one with StreamlitDuplicateElementKey.
Every unit test passed, because none of them drew the page with more than
one learner on it. This one does: the real `render()` against the live
database, as a stand-in Super Admin (50 learners listed), pressing nothing.
"""

from streamlit.testing.v1 import AppTest

SCRIPT = """
import streamlit as st
from app.admin_pages import learners as page
from app.auth import AuthUser

page.require_role = lambda *roles: AuthUser(
    id="00000000-0000-0000-0000-000000000001",
    supabase_auth_user_id="x",
    email="admin@example.com",
    full_name="TEST ADMIN",
    access_token="",
    refresh_token="",
    role_codes={"SUPER_ADMIN"},
)
page.render()
"""


def test_the_masterlist_renders_with_many_learners_on_it():
    at = AppTest.from_string(SCRIPT, default_timeout=120)
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]
    contact_boxes = [w for w in at.text_input if w.label == "Parent/guardian name"]
    assert len(contact_boxes) > 1, "expected a contact form for more than one learner"
    keys = [w.key for w in at.text_input] + [w.key for w in at.checkbox]
    assert len(keys) == len(set(keys)), "two widgets share a key"


def test_the_shs_admission_form_is_hidden_for_grade_12_learners():
    """The SHS admission record is about entry into Grade 11, so a learner
    whose newest enrollment is in Grade 12 gets no such form on their card.
    Checked on the rendered page: every learner listed has a contact form,
    and exactly the non-Grade-12 ones also have the admission form."""
    import uuid

    from app.learner_access import grade_12_learner_ids
    from app.database import SessionLocal

    at = AppTest.from_string(SCRIPT, default_timeout=120)
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]

    listed = {
        uuid.UUID(w.key.split("contact_")[1].split(".")[0])
        for w in at.text_input
        if w.label == "Parent/guardian name"
    }
    with_form = {
        uuid.UUID(w.key.split("shs_date_")[1][:36])  # key = shs_date_<id>_<token>
        for w in at.date_input
        if w.key and w.key.startswith("shs_date_")
    }
    session = SessionLocal()
    try:
        grade_12 = grade_12_learner_ids(session, listed)
    finally:
        session.rollback()
        session.close()

    assert with_form == listed - grade_12
    assert not (with_form & grade_12)
    if not grade_12:
        import pytest

        pytest.skip("no Grade 12 learner among the listed learners")


def test_the_admission_upload_panel_is_on_the_page_with_its_template():
    at = AppTest.from_string(SCRIPT, default_timeout=120)
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]
    labels = [e.label for e in at.expander]
    assert "Update SHS admission records from a spreadsheet" in labels
    assert "Update parent/guardian contacts from a spreadsheet" in labels
    keys = [w.key for w in at.get("download_button")]
    assert "admission_template_download" in keys


def test_an_editable_learner_card_says_where_the_learner_is_enrolled():
    """Found 2026-12-12: a Super Admin saw only the edit forms on a learner's
    card, so a learner put in the wrong section by mistake could not be
    traced from the Masterlist. Every editable card now opens with a line
    naming the section, school year and adviser (or saying there is none)."""
    at = AppTest.from_string(SCRIPT, default_timeout=120)
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]

    lines = [c.value for c in at.caption]
    placed = [v for v in lines if v.startswith("Enrolled in ") and "adviser:" in v]
    unplaced = [v for v in lines if v == "Not enrolled in any section yet."]
    contact_forms = [w for w in at.text_input if w.label == "Parent/guardian name"]
    assert len(placed) + len(unplaced) == len(contact_forms), (
        "every editable card should carry exactly one placement line"
    )
    assert placed, "expected at least one enrolled learner among the first 50"


def test_placements_cost_one_query_however_many_learners():
    """It now runs for every learner on screen on every search keystroke, so
    its cost is per round trip, not per row."""
    from sqlalchemy import event

    from app.admin_pages.learners import _placements, _status_label
    from app.database import SessionLocal, engine
    from app.models.learners import Learner
    from app.models.enums import EnrollmentStatus

    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    with SessionLocal() as session:
        ids = [row[0] for row in session.query(Learner.id).limit(50).all()]
        event.listen(engine, "before_cursor_execute", count)
        try:
            lines = _placements(session, ids)
        finally:
            event.remove(engine, "before_cursor_execute", count)
    assert len(statements) == 1, statements
    assert lines, "expected at least one enrolled learner"
    assert all("adviser:" in p.line and p.section in p.line and p.year in p.line for p in lines.values())
    assert _status_label(EnrollmentStatus.TRANSFERRED_IN) == "Transferred In"
    assert _status_label(EnrollmentStatus.NLS) == "NLS"


def test_the_collapsed_row_names_the_section_or_says_not_enrolled():
    """Found 2026-12-12, with the card line above: scanning a list for a
    learner in the wrong section meant opening every card."""
    at = AppTest.from_string(SCRIPT, default_timeout=120)
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]

    rows = [e.label for e in at.expander if "LRN:" in e.label]
    assert rows, "expected learner rows"
    import re

    for label in rows:
        tail = label.rsplit("  —  ", 1)[1]
        # "SECTION (2026-2027)": the year is there so last year's section
        # can't be mistaken for the current one.
        assert tail == "not enrolled" or re.fullmatch(r".+ \(\S+\)", tail), label
    assert any(not label.endswith("not enrolled") for label in rows), (
        "expected at least one enrolled learner to show a section name"
    )
