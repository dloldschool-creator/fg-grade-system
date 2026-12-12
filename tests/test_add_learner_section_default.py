"""The Masterlist's Add learner form must never enrol anyone by default.

Found 2026-12-12: once a school year was chosen, the Section box listed
sections alone, and a selectbox preselects its first option — so a registrar
adding LIMBAGA, CRISMIEL enrolled him in ADRIA (first alphabetically)
without ever choosing it. The audit log recorded the learner and nothing
about the section, so it looked like a mystery. Now "no section yet" is the
first option and the default, and the button names the section it will use.
The one exception is an adviser who holds exactly one section, whose own
section is preselected.

Drawn through Streamlit's runtime against the live database; nothing is
pressed, so nothing is written.
"""

import pytest
from sqlalchemy import func
from streamlit.testing.v1 import AppTest

SCRIPT = """
import streamlit as st
from app.admin_pages import learners as page
from app.auth import AuthUser

page.require_role = lambda *roles: AuthUser(
    id="{user_id}",
    supabase_auth_user_id="x",
    email="t@example.com",
    full_name="TEST",
    access_token="",
    refresh_token="",
    role_codes={{"{role}"}},
)
page.render()
"""

NO_SECTION = "— no section yet (add without enrolling) —"


def _render(user_id, role, year_label):
    at = AppTest.from_string(
        SCRIPT.format(user_id=user_id, role=role), default_timeout=120
    )
    at.run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]
    at.selectbox(key="new_learner_sy").select(year_label).run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]
    return at


def _submit_label(at):
    # The only form on the page that is not a per-learner card.
    labels = [
        b.label
        for b in at.get("button")
        if b.proto.form_id == "add_learner"
    ]
    assert len(labels) == 1, labels
    return labels[0]


def _year_with_sections():
    from app.database import SessionLocal
    from app.models.academic_structure import Section
    from app.models.organization import SchoolYear

    with SessionLocal() as s:
        rows = (
            s.query(SchoolYear.id, SchoolYear.name, func.count(Section.id))
            .join(Section, Section.school_year_id == SchoolYear.id)
            .group_by(SchoolYear.id, SchoolYear.name)
            .order_by(SchoolYear.name.desc())
            .all()
        )
    if not rows:
        pytest.skip("no school year with sections")
    return rows[0][0], rows[0][1]


def _advisers_by_section_count(year_id):
    from app.database import SessionLocal
    from app.models.academic_structure import Section

    with SessionLocal() as s:
        rows = (
            s.query(Section.adviser_user_id, func.count(Section.id))
            .filter(Section.school_year_id == year_id, Section.adviser_user_id.isnot(None))
            .group_by(Section.adviser_user_id)
            .all()
        )
    return {str(uid): n for uid, n in rows}


def test_registrar_starts_on_no_section_and_the_button_says_add():
    year_id, year_name = _year_with_sections()
    at = _render("00000000-0000-0000-0000-000000000001", "SUPER_ADMIN", year_name)

    section = at.selectbox(key="new_learner_section")
    assert section.value is None, "a registrar must not be preselected into a section"
    assert section.options[0] == NO_SECTION
    assert _submit_label(at) == "Add"


def test_picking_a_section_puts_its_name_on_the_button_and_back_again():
    year_id, year_name = _year_with_sections()
    at = _render("00000000-0000-0000-0000-000000000001", "SUPER_ADMIN", year_name)

    section = at.selectbox(key="new_learner_section")
    name = section.options[1]
    section.select(name).run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]
    assert _submit_label(at) == f"Add and enroll in {name}"

    at.selectbox(key="new_learner_section").select(NO_SECTION).run(timeout=120)
    assert _submit_label(at) == "Add"


def test_an_adviser_with_exactly_one_section_has_it_preselected():
    year_id, year_name = _year_with_sections()
    one = [u for u, n in _advisers_by_section_count(year_id).items() if n == 1]
    if not one:
        pytest.skip("no adviser with exactly one section")
    at = _render(one[0], "ADVISER", year_name)

    section = at.selectbox(key="new_learner_section")
    assert section.value is not None
    assert _submit_label(at) == f"Add and enroll in {section.options[1]}"
    # Still able to add without enrolling.
    section.select(NO_SECTION).run(timeout=120)
    assert _submit_label(at) == "Add"


def test_an_adviser_with_several_sections_must_choose():
    year_id, year_name = _year_with_sections()
    many = [u for u, n in _advisers_by_section_count(year_id).items() if n > 1]
    if not many:
        pytest.skip("no adviser with more than one section")
    at = _render(many[0], "ADVISER", year_name)

    assert at.selectbox(key="new_learner_section").value is None
    assert _submit_label(at) == "Add"


# --- the audit entry names the section and year -----------------------------

CAPTURE_SCRIPT = SCRIPT.replace(
    "page.render()",
    """
from app.models.admin import AuditLog


def capture(session, message):
    # Never commit: read what would have been written, then roll it back.
    st.session_state["entries"] = [
        (e.action, e.new_value) for e in session.new if isinstance(e, AuditLog)
    ]
    session.rollback()
    return False


page.try_commit = capture
page.render()
""",
)


def _add_learner(at, section_name):
    if section_name is not None:
        at.selectbox(key="new_learner_section").select(section_name).run(timeout=120)
    last = next(w for w in at.text_input if w.key.startswith("add_learner.last_name"))
    first = next(w for w in at.text_input if w.key.startswith("add_learner.first_name"))
    last.set_value("ZZTEST")
    first.set_value("AUDIT")
    button = [b for b in at.get("button") if b.proto.form_id == "add_learner"][0]
    # The button's label changes with the section; click whichever is there.
    button.click().run(timeout=120)
    assert not at.exception, [e.value for e in at.exception]


def _real_user_id():
    """`learners.created_by_user_id` is a foreign key, so a stand-in id that
    is not in `users` fails the flush before the audit entry is built."""
    from app.database import SessionLocal
    from app.models.rbac import User

    with SessionLocal() as s:
        user = s.query(User).first()
    if user is None:
        pytest.skip("no users")
    return str(user.id)


def _entries(section_name):
    year_id, year_name = _year_with_sections()
    at = AppTest.from_string(
        CAPTURE_SCRIPT.format(user_id=_real_user_id(), role="SUPER_ADMIN"),
        default_timeout=120,
    )
    at.run(timeout=120)
    at.selectbox(key="new_learner_sy").select(year_name).run(timeout=120)
    _add_learner(at, section_name)
    return year_name, at.session_state["entries"]


def test_the_creation_entry_names_the_section_and_school_year_when_enrolled():
    year_id, year_name = _year_with_sections()
    probe = AppTest.from_string(
        SCRIPT.format(user_id="00000000-0000-0000-0000-000000000001", role="SUPER_ADMIN"),
        default_timeout=120,
    )
    probe.run(timeout=120)
    probe.selectbox(key="new_learner_sy").select(year_name).run(timeout=120)
    section_name = probe.selectbox(key="new_learner_section").options[1]

    _, entries = _entries(section_name)
    (action, new), = [e for e in entries if e[0] == "LEARNER_CREATED"]
    assert new["enrolled_school_year"] == year_name
    assert new["enrolled_section"] == section_name
    assert new["enrolled_school_year_id"] and new["enrolled_section_id"]
    assert new["last_name"] == "ZZTEST"


def test_the_creation_entry_has_no_enrollment_fields_when_added_without_a_section():
    _, entries = _entries(None)
    (action, new), = [e for e in entries if e[0] == "LEARNER_CREATED"]
    assert not [k for k in new if k.startswith("enrolled_")]
