from datetime import datetime

import streamlit as st

from app import audit_service
from app.admin_pages._helpers import (
    clear_text_fields,
    flash,
    flush_or_rollback,
    generation_key,
    get_session,
    render_flashes,
    text_field,
    try_commit,
)
from app.auth import require_role
from app.display_time import SCHOOL_TZ
from app.encoding_window import lifts_passed_deadline
from app.models.enums import GradeEncodingStatus, SchoolYearStatus
from app.models.organization import School, SchoolYear, Term
from app.text_rules import ADDRESS_MAX, REASON_MAX, clean_text, reason_problem


def render() -> None:
    current_user = require_role("SUPER_ADMIN")
    st.title("School Years & Terms")
    st.caption(
        "Set each term's dates here, and open or close grade encoding for it. "
        "Dates can be edited at any time if DepEd revises the calendar."
    )
    render_flashes()

    with get_session() as session:
        school_years = session.query(SchoolYear).order_by(SchoolYear.name.desc()).all()

        # One query for every year's terms — an expander's body runs even
        # when collapsed, so this was a round trip per year on every rerun.
        terms_by_year: dict = {}
        for term in session.query(Term).order_by(Term.term_number).all():
            terms_by_year.setdefault(term.school_year_id, []).append(term)

        for sy in school_years:
            with st.expander(f"{sy.name}  ({sy.status.value})", expanded=False):
                with st.form(f"edit_sy_{sy.id}"):
                    col1, col2 = st.columns(2)
                    start_date = col1.date_input("Start date", value=sy.start_date)
                    end_date = col2.date_input("End date", value=sy.end_date)
                    status = st.selectbox(
                        "Status",
                        options=[s.value for s in SchoolYearStatus],
                        index=[s.value for s in SchoolYearStatus].index(sy.status.value),
                    )
                    recognition_date = st.date_input(
                        "Recognition date (for award certificates)",
                        value=sy.recognition_date,
                    )
                    recognition_venue = st.text_input(
                        "Recognition venue", value=sy.recognition_venue or "",
                        max_chars=ADDRESS_MAX,
                    )
                    if st.form_submit_button("Save school year"):
                        sy.start_date = start_date
                        sy.end_date = end_date
                        sy.status = SchoolYearStatus(status)
                        sy.recognition_date = recognition_date
                        sy.recognition_venue = recognition_venue or None
                        try_commit(session, "Saved.")
                        st.rerun()

                st.subheader("Terms")
                terms = terms_by_year.get(sy.id, [])
                for term in terms:
                    with st.form(f"edit_term_{term.id}"):
                        st.markdown(f"**{term.name}**  —  encoding: {term.grade_encoding_status.value}")
                        col1, col2 = st.columns(2)
                        t_start = col1.date_input(
                            "Start", value=term.start_date, key=f"term_start_{term.id}"
                        )
                        t_end = col2.date_input(
                            "End", value=term.end_date, key=f"term_end_{term.id}"
                        )
                        # Enforced since 2026-09-26: the day after this
                        # date the Gradebook turns read-only even while the
                        # toggle below says OPEN (gradebook.encoding_is_open).
                        # Moving or clearing it is how a late teacher is let
                        # back in.
                        deadline = st.date_input(
                            "Submission deadline (optional)",
                            value=term.submission_deadline,
                            key=f"term_deadline_{term.id}",
                            help="Teachers can encode up to and including this date; "
                            "the day after, the Gradebook becomes read-only. To let "
                            "a teacher finish late, move the date or tick 'No "
                            "deadline' — once the deadline has passed, doing so needs a "
                            "reason and is recorded in the Audit Log, whether or not "
                            "the term is open.",
                        )
                        clear_deadline = st.checkbox(
                            "No deadline for this term",
                            value=term.submission_deadline is None,
                            key=f"term_no_deadline_{term.id}",
                            help="A date box can't be emptied once set, so tick this "
                            "to remove a deadline.",
                        )
                        encoding_status = st.selectbox(
                            "Grade encoding",
                            options=[s.value for s in GradeEncodingStatus],
                            index=[s.value for s in GradeEncodingStatus].index(
                                term.grade_encoding_status.value
                            ),
                            key=f"term_encoding_{term.id}",
                            help="OPEN lets subject teachers encode grades for this term "
                            "on the Gradebook page. Close it once grading is done.",
                        )
                        lift_reason = st.text_area(
                            "Reason (only needed when this save moves or clears a "
                            "deadline that has already passed)",
                            max_chars=REASON_MAX,
                            key=generation_key(
                                f"term_deadline_{term.id}", f"term_deadline_reason_{term.id}"
                            ),
                            placeholder="e.g. Teacher was on approved leave; "
                            "Principal allowed until Oct 3",
                        )
                        if st.form_submit_button(f"Save {term.name}"):
                            today = datetime.now(SCHOOL_TZ).date()
                            new_deadline = None if clear_deadline else deadline
                            new_status = GradeEncodingStatus(encoding_status)
                            old = {
                                "grade_encoding_status": term.grade_encoding_status,
                                "submission_deadline": term.submission_deadline,
                            }
                            lifted = lifts_passed_deadline(
                                term.submission_deadline, new_deadline, today
                            )
                            if lifted:
                                problem = reason_problem(lift_reason)
                                if problem:
                                    # Nothing has been assigned to `term` yet,
                                    # so refusing here leaves it untouched.
                                    flash(
                                        "error",
                                        f"{term.name} not saved. This removes a "
                                        f"deadline that has already passed, so a "
                                        f"reason is required: {problem}",
                                    )
                                    st.rerun()
                            term.start_date = t_start
                            term.end_date = t_end
                            term.submission_deadline = new_deadline
                            term.grade_encoding_status = new_status
                            if lifted:
                                audit_service.record(
                                    session,
                                    action=audit_service.TERM_DEADLINE_LIFTED,
                                    object_type="terms",
                                    object_id=term.id,
                                    user_id=current_user.id,
                                    previous={**old, "term": term.name, "school_year": sy.name},
                                    new={
                                        "grade_encoding_status": new_status,
                                        "submission_deadline": new_deadline,
                                    },
                                    reason=clean_text(lift_reason),
                                )
                            session.commit()
                            # A saved reason must not sit in the box to be
                            # reused, unread, by the next lifted deadline on this
                            # term. Only on success: a refused save keeps it.
                            clear_text_fields(f"term_deadline_{term.id}")
                            flash("success", f"{term.name} saved.")
                            st.rerun()

        st.divider()
        st.subheader("Add school year")
        school = session.query(School).one_or_none()
        if school is None:
            st.warning("Create a school record on the School Info page first.")
            return

        with st.form("create_school_year"):
            name = text_field("Name (e.g. 2027-2028)", key="create_school_year.name")
            col1, col2 = st.columns(2)
            sy_start = col1.date_input("School year start date")
            sy_end = col2.date_input("School year end date")
            st.markdown("**Term 1**")
            c1, c2 = st.columns(2)
            t1_start = c1.date_input("Term 1 start", key="new_t1_start")
            t1_end = c2.date_input("Term 1 end", key="new_t1_end")
            st.markdown("**Term 2**")
            c1, c2 = st.columns(2)
            t2_start = c1.date_input("Term 2 start", key="new_t2_start")
            t2_end = c2.date_input("Term 2 end", key="new_t2_end")
            st.markdown("**Term 3**")
            c1, c2 = st.columns(2)
            t3_start = c1.date_input("Term 3 start", key="new_t3_start")
            t3_end = c2.date_input("Term 3 end", key="new_t3_end")

            if st.form_submit_button("Create school year"):
                if not name:
                    st.error("Name is required.")
                else:
                    new_sy = SchoolYear(
                        school_id=school.id,
                        name=name,
                        start_date=sy_start,
                        end_date=sy_end,
                        status=SchoolYearStatus.DRAFT,
                    )
                    session.add(new_sy)
                    # Flush now (inside flush_or_rollback's error handling)
                    # so new_sy.id is populated before the Terms below
                    # reference it — no ORM relationship() links these two
                    # mappers in this codebase, so SQLAlchemy can't infer
                    # that SchoolYear must insert before Term from the
                    # bare FK column alone; without this it can attempt
                    # them in the wrong order and fail a foreign key check
                    # (this exact bug hit Learner/Enrollment — same fix).
                    if flush_or_rollback(session):
                        for number, term_name, t_start, t_end in [
                            (1, "Term 1", t1_start, t1_end),
                            (2, "Term 2", t2_start, t2_end),
                            (3, "Term 3", t3_start, t3_end),
                        ]:
                            session.add(
                                Term(
                                    school_year_id=new_sy.id,
                                    term_number=number,
                                    name=term_name,
                                    start_date=t_start,
                                    end_date=t_end,
                                )
                            )
                        if try_commit(session, f"Created {name} (status DRAFT)."):
                            clear_text_fields("create_school_year")
                    st.rerun()
