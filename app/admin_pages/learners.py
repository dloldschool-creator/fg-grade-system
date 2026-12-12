"""The Learner Masterlist.

**Who may edit what (§3C, §54).** A Registrar or Super Admin works
school-wide. An adviser edits the learners in the sections they advise,
plus any they created that are not enrolled anywhere yet, and can *look
up* anyone else read-only — name, LRN, and which section they are in, so
a transferee can be found before a duplicate is typed. `lrn` is uniquely
indexed and an LRN retyped from a form is how duplicates get made, so
taking the lookup away would trade a privacy gain for a data-integrity
loss. The rule itself lives in `app.learner_access`; this page draws it.

Every write here is audit-logged. A learner's name, sex, birthdate and
LRN are the identity every report the school issues is printed under, and
until 2026-08-21 all four could be overwritten with no record at all.
"""

from datetime import date, datetime
from functools import partial
from typing import NamedTuple

import streamlit as st

from app import audit_service
from app.admin_pages._helpers import (
    _forget_stale,
    clear_text_fields,
    flush_or_rollback,
    generation_key,
    get_session,
    keep_panel_open,
    panel_is_open,
    render_flashes,
    text_field,
    try_commit,
    try_delete,
)
from app.auth import require_role
from app.display_time import SCHOOL_TZ
from app.guardian_contact import (
    CONSENT_NEEDS_CONTACT,
    apply_contact,
    clean_email,
    consent_without_contact,
    contact_values,
    display_mobile,
    normalise_mobile,
)
from app.import_pipeline import apply_mapping, missing_required, read_table, suggest_mapping
from app.import_specs import (
    LEARNER_ADMISSION_IMPORT,
    LEARNER_CONTACT_IMPORT,
    LEARNER_IMPORT,
    admission_template_bytes,
    spec_template_bytes,
)
from app.learner_access import (
    editable_learner_ids,
    grade_12_learner_ids,
    may_edit,
    newest_per_learner,
)
from app.live_search import like_pattern, live_search, search_words
from app.models.academic_structure import Section
from app.models.enums import EnrollmentStatus, Sex
from app.models.learners import Enrollment, Learner, LearnerAdmissionRecord
from app.models.organization import SchoolYear
from app.models.rbac import User
from app.naming import normalize_name
from app.roster_order import learner_order_by, learner_sort_key
from app.text_rules import ADDRESS_MAX, NOTE_MAX, SHORT_MAX

RESULT_LIMIT = 50


def _identity_values(learner: Learner) -> dict:
    """What the identity form writes, and therefore what an audit entry
    compares. One function so a field added to the form but not here
    shows up as a column the log never mentions."""
    return {
        "last_name": learner.last_name,
        "first_name": learner.first_name,
        "middle_name": learner.middle_name,
        "extension_name": learner.extension_name,
        "sex": learner.sex,
        "birthdate": learner.birthdate,
        "lrn": learner.lrn,
    }


def _identity_form(session, learner: Learner, current_user, *, may_delete: bool) -> None:
    with st.form(f"edit_learner_{learner.id}"):
        col1, col2, col3 = st.columns(3)
        last_name = col1.text_input("Last name", value=learner.last_name, key=f"ln_{learner.id}", max_chars=SHORT_MAX)
        first_name = col2.text_input("First name", value=learner.first_name, key=f"fn_{learner.id}", max_chars=SHORT_MAX)
        middle_name = col3.text_input(
            "Middle name", value=learner.middle_name or "", key=f"mn_{learner.id}",
            max_chars=SHORT_MAX,
        )
        col1, col2, col3 = st.columns(3)
        extension_name = col1.text_input(
            "Extension (Jr., III, ...)", value=learner.extension_name or "", key=f"ext_{learner.id}",
            max_chars=SHORT_MAX,
        )
        sex = col2.selectbox(
            "Sex",
            options=[s.value for s in Sex],
            index=[s.value for s in Sex].index(learner.sex.value),
            key=f"sex_{learner.id}",
        )
        birthdate = col3.date_input("Birthdate", value=learner.birthdate, key=f"bd_{learner.id}")
        lrn = st.text_input(
            "LRN (12 digits, blank if not yet assigned)", value=learner.lrn or "", key=f"lrn_{learner.id}",
            max_chars=20,
        )

        # Delete is drawn only where it can be used: a disabled button
        # beside Save invites a question the page can't answer well.
        columns = st.columns(2) if may_delete else [st]
        if columns[0].form_submit_button("Save"):
            previous = _identity_values(learner)
            learner.last_name = normalize_name(last_name)
            learner.first_name = normalize_name(first_name)
            learner.middle_name = normalize_name(middle_name)
            learner.extension_name = normalize_name(extension_name)
            learner.sex = Sex(sex)
            learner.birthdate = birthdate
            learner.lrn = lrn.strip() or None
            was, now = audit_service.changes(previous, _identity_values(learner))
            if was:
                audit_service.record(
                    session,
                    action=audit_service.LEARNER_CHANGED,
                    object_type="learners",
                    object_id=learner.id,
                    user_id=current_user.id,
                    previous=was,
                    new=now,
                )
            try_commit(session, "Saved.")
            st.rerun()
        if may_delete and columns[1].form_submit_button("Delete"):
            label = f"{learner.last_name}, {learner.first_name}"
            # Recorded before the row goes, and rolled back with it if the
            # delete is refused — the entry belongs to the same
            # transaction as the change it describes.
            audit_service.record(
                session,
                action=audit_service.LEARNER_DELETED,
                object_type="learners",
                object_id=learner.id,
                user_id=current_user.id,
                previous=_identity_values(learner),
            )
            try_delete(session, learner, label)
            st.rerun()


def _save_contact(session, learner, user_id, *, name, email, mobile, consent) -> str | None:
    """Validates and writes the contact form's values onto `learner`.

    Returns an error to show, or None once the change (and its audit
    entry, if anything differs) is on the session for the caller to
    commit. Nothing is written when it returns an error. Kept out of the
    form so a test can run the real save path rather than read it.

    Unlike the contact import, a blank box here *clears* the stored value:
    the form shows what is stored, so emptying a box is a deliberate act.
    """
    email, email_error = clean_email(email)
    mobile, mobile_error = normalise_mobile(mobile)
    if email_error or mobile_error:
        return email_error or mobile_error
    changes = {
        "guardian_name": normalize_name(name),
        "guardian_email": email,
        "guardian_mobile": mobile,
        "notices_consent": consent,
    }
    if consent_without_contact(changes):
        return (
            f"Can't save: {CONSENT_NEEDS_CONTACT}. Add one, or untick consent."
        )

    previous = contact_values(learner)
    # Dated in school time; the host runs on UTC.
    apply_contact(learner, changes, datetime.now(SCHOOL_TZ).date())
    was, now = audit_service.changes(previous, contact_values(learner))
    if was:
        audit_service.record(
            session,
            action=audit_service.LEARNER_CONTACT_CHANGED,
            object_type="learners",
            object_id=learner.id,
            user_id=user_id,
            previous=was,
            new=now,
        )
    return None


def _contact_form(session, learner: Learner, current_user) -> None:
    """Parent/guardian contact and consent (§78.1). Nothing is emailed or
    texted to a parent unless consent is ticked here.

    The widgets are generation-keyed and the generation moves on a
    successful save. A keyed widget otherwise keeps what was *typed*
    across the rerun — "9171234567" stays on screen while the database
    holds +639171234567 — and a form widget's frontend copy survives even
    a deleted session_state key (see `clear_text_fields`). A refused save
    keeps the generation, so the typing is still there to correct.

    The form name (which carries the learner id) goes into every key:
    `generation_key` does not fold it in, and one of these forms is drawn
    per learner on the page — bare "name"/"email" collided on the second
    learner and took the whole page down (2026-10-04).
    """
    form = f"contact_{learner.id}"
    st.caption(
        "Where term cards and notices are sent. Tick consent only once the "
        "parent/guardian has agreed to receive school notices by email or text."
    )
    with st.form(form):
        guardian_name = st.text_input(
            "Parent/guardian name",
            value=learner.guardian_name or "",
            key=generation_key(form, f"{form}.name"),
            max_chars=SHORT_MAX,
        )
        col1, col2 = st.columns(2)
        guardian_email = col1.text_input(
            "Email", value=learner.guardian_email or "", key=generation_key(form, f"{form}.email"),
            max_chars=SHORT_MAX,
        )
        guardian_mobile = col2.text_input(
            "Mobile (09XXXXXXXXX)",
            value=display_mobile(learner.guardian_mobile),
            key=generation_key(form, f"{form}.mobile"),
            max_chars=20,
        )
        consent = st.checkbox(
            "Parent/guardian consents to school notices by email/SMS",
            value=learner.notices_consent,
            key=generation_key(form, f"{form}.consent"),
        )
        if learner.notices_consent and learner.notices_consent_date:
            st.caption(f"Consent recorded {learner.notices_consent_date:%b %d, %Y}.")

        if st.form_submit_button("Save contact"):
            error = _save_contact(
                session,
                learner,
                current_user.id,
                name=guardian_name,
                email=guardian_email,
                mobile=guardian_mobile,
                consent=consent,
            )
            if error:
                st.error(error)
                return
            if try_commit(session, "Contact saved."):
                clear_text_fields(form)
            st.rerun()


def _admission_token(record) -> str:
    """Changes whenever the stored admission record does (an upload, another
    user's save). Folded into the form's widget keys so a stale copy of the
    values can never be re-submitted over newer ones: Streamlit keeps a keyed
    widget's value across reruns, ignoring `value=`, so without it a form
    opened before an upload would show — and save — the old numbers."""
    if record is None or record.updated_at is None:
        return "new"
    return record.updated_at.strftime("%Y%m%d%H%M%S%f")


def _keep_unset(stored, ticked):
    """A checkbox cannot show "not yet encoded", only ticked or not. Saving
    an untouched box over an unset (NULL) flag would turn it into a "No"
    nobody entered (rule 2), so an unset flag stays unset until it is ticked."""
    if stored is None and not ticked:
        return None
    return ticked


def _admission_record_form(session, learner: Learner, current_user, record=None) -> None:
    # `record` comes preloaded from the caller's batched lookup. Fetching
    # it here was one round trip per learner on the list, paid whether or
    # not the panel was open — Streamlit runs an expander's body either way.
    st.caption("Usually filled in once, when the learner is admitted to Grade 11.")
    tok = _admission_token(record)
    seen_key = f"admission_seen_{learner.id}"
    seen = st.session_state.get(seen_key)
    if seen not in (None, "adopt", tok):
        st.warning(
            "This record was changed by someone else (for example a spreadsheet upload) "
            "since you opened it. The form now shows the latest values — if you had "
            "unsaved edits, enter them again."
        )
    st.session_state[seen_key] = tok
    with st.form(f"admission_{learner.id}"):
        date_of_shs_admission = st.date_input(
            "Date of SHS admission",
            value=record.date_of_shs_admission if record else None,
            key=f"shs_date_{learner.id}_{tok}",
        )
        col1, col2 = st.columns(2)
        jhs_completer = col1.checkbox(
            "JHS completer",
            value=bool(record.junior_high_school_completer) if record else False,
            key=f"jhs_comp_{learner.id}_{tok}",
        )
        jhs_ga = col2.number_input(
            "JHS general average",
            min_value=0.0,
            max_value=100.0,
            value=float(record.junior_high_school_general_average or 0) if record else 0.0,
            key=f"jhs_ga_{learner.id}_{tok}",
        )
        col1, col2 = st.columns(2)
        hs_completer = col1.checkbox(
            "HS completer (ALS/other)",
            value=bool(record.high_school_completer) if record else False,
            key=f"hs_comp_{learner.id}_{tok}",
        )
        hs_ga = col2.number_input(
            "HS general average",
            min_value=0.0,
            max_value=100.0,
            value=float(record.high_school_general_average or 0) if record else 0.0,
            key=f"hs_ga_{learner.id}_{tok}",
        )
        previous_school_name = st.text_input(
            "Previous school name", value=record.previous_school_name or "" if record else "",
            key=f"prev_name_{learner.id}_{tok}",
            max_chars=ADDRESS_MAX,
        )
        previous_school_address = st.text_input(
            "Previous school address",
            value=record.previous_school_address or "" if record else "",
            key=f"prev_addr_{learner.id}_{tok}",
            max_chars=ADDRESS_MAX,
        )
        col1, col2, col3 = st.columns(3)
        pept_passer = col1.checkbox(
            "PEPT passer", value=bool(record.pept_passer) if record else False, key=f"pept_p_{learner.id}_{tok}"
        )
        pept_rating = col2.number_input(
            "PEPT rating", min_value=0.0, max_value=100.0,
            value=float(record.pept_rating or 0) if record else 0.0, key=f"pept_r_{learner.id}_{tok}",
        )
        pept_date = col3.date_input(
            "PEPT exam date", value=record.pept_examination_date if record else None,
            key=f"pept_d_{learner.id}_{tok}",
        )
        col1, col2, col3 = st.columns(3)
        als_passer = col1.checkbox(
            "ALS A&E passer", value=bool(record.als_ae_passer) if record else False,
            key=f"als_p_{learner.id}_{tok}",
        )
        als_rating = col2.number_input(
            "ALS A&E rating", min_value=0.0, max_value=100.0,
            value=float(record.als_ae_rating or 0) if record else 0.0, key=f"als_r_{learner.id}_{tok}",
        )
        als_date = col3.date_input(
            "ALS A&E exam date", value=record.als_ae_examination_date if record else None,
            key=f"als_d_{learner.id}_{tok}",
        )
        clc_name = st.text_input(
            "CLC name", value=record.clc_name or "" if record else "", key=f"clc_n_{learner.id}_{tok}",
            max_chars=ADDRESS_MAX,
        )
        clc_address = st.text_input(
            "CLC address", value=record.clc_address or "" if record else "", key=f"clc_a_{learner.id}_{tok}",
            max_chars=ADDRESS_MAX,
        )
        other_notes = st.text_area(
            "Other eligibility notes",
            value=record.other_eligibility_notes or "" if record else "",
            key=f"other_{learner.id}_{tok}",
            max_chars=NOTE_MAX,
        )

        if st.form_submit_button("Save admission record"):
            created = record is None
            if record is None:
                record = LearnerAdmissionRecord(learner_id=learner.id)
                session.add(record)
            record.date_of_shs_admission = date_of_shs_admission
            record.junior_high_school_completer = _keep_unset(record.junior_high_school_completer, jhs_completer)
            record.junior_high_school_general_average = jhs_ga or None
            record.high_school_completer = _keep_unset(record.high_school_completer, hs_completer)
            record.high_school_general_average = hs_ga or None
            record.previous_school_name = previous_school_name or None
            record.previous_school_address = previous_school_address or None
            record.pept_passer = _keep_unset(record.pept_passer, pept_passer)
            record.pept_rating = pept_rating or None
            record.pept_examination_date = pept_date
            record.als_ae_passer = _keep_unset(record.als_ae_passer, als_passer)
            record.als_ae_rating = als_rating or None
            record.als_ae_examination_date = als_date
            record.clc_name = clc_name or None
            record.clc_address = clc_address or None
            record.other_eligibility_notes = other_notes or None
            # Logged against the learner, not the admission row: that is
            # the object anyone investigating already has an id for, and a
            # record created in this same submit has no id worth citing.
            audit_service.record(
                session,
                action=audit_service.LEARNER_ADMISSION_CHANGED,
                object_type="learners",
                object_id=learner.id,
                user_id=current_user.id,
                new={
                    "created": created,
                    "date_of_shs_admission": date_of_shs_admission,
                    "previous_school_name": previous_school_name or None,
                    "pept_passer": record.pept_passer,
                    "als_ae_passer": record.als_ae_passer,
                },
            )
            try_commit(session, "Admission record saved.")
            # The save changes the token; adopt it rather than warn about our own edit.
            st.session_state[seen_key] = "adopt"
            st.rerun()


class Placement(NamedTuple):
    """Where a learner is: `section` and `year` are the short pieces, for a
    list row; `line` is the full sentence (section, year, adviser, status)
    for a card. The year travels with the section because the newest
    enrollment may be last year's, and a bare section name would read as
    current."""

    section: str
    year: str
    line: str


def _placements(session, learner_ids) -> dict:
    """Where each of `learner_ids` currently is, as a `Placement`.

    Called for every learner on screen. A read-only card needs it to say who
    can change the learner; an editable card needs it because the edit forms
    show only identity and contact details, so a Super Admin who had just
    added someone could not see which section they had landed in.

    **One query.** It runs on every keystroke of the search box (a fragment
    rerun) and the database is ~85ms away, so the year, the section and its
    adviser come back joined to the enrollment rather than fetched one table
    at a time. None of it is inside the render loop.
    """
    if not learner_ids:
        return {}

    rows = (
        session.query(
            Enrollment.learner_id,
            SchoolYear.name,
            Section.name,
            User.full_name,
            Enrollment.enrollment_status,
        )
        .outerjoin(SchoolYear, SchoolYear.id == Enrollment.school_year_id)
        .outerjoin(Section, Section.id == Enrollment.section_id)
        .outerjoin(User, User.id == Section.adviser_user_id)
        .filter(Enrollment.learner_id.in_(list(learner_ids)))
        .all()
    )

    # A learner has at most one enrollment per school year, and school
    # year names sort chronologically, so the newest is the one to name.
    newest = newest_per_learner(
        (learner_id, year_name or "", (section_name, adviser_name, status))
        for learner_id, year_name, section_name, adviser_name, status in rows
    )

    lines = {}
    for learner_id, (year_name, (section_name, adviser_name, status)) in newest.items():
        where = section_name or "an unnamed section"
        who = adviser_name or "no adviser on record"
        line = f"{where} ({year_name}) — adviser: {who}"
        # Plain ENROLLED is the ordinary case and needs no word; anything
        # else (Transferred In, Dropped, ...) is exactly what a reader of
        # this line is trying to find out.
        if status != EnrollmentStatus.ENROLLED:
            line += f" — status: {_status_label(status)}"
        lines[learner_id] = Placement(where, year_name, line)
    return lines


def _status_label(status) -> str:
    """'TRANSFERRED_IN' -> 'Transferred In'; NLS stays an acronym."""
    value = getattr(status, "value", str(status))
    return value if value == "NLS" else value.replace("_", " ").title()


def _placement_caption(placement: Placement | None) -> None:
    """The line at the top of an editable learner's card saying where they
    are, so the section, year, adviser and status are visible without
    leaving the Masterlist."""
    if placement:
        st.caption(f"Enrolled in {placement.line}.")
    else:
        st.caption("Not enrolled in any section yet.")


def _read_only_card(learner: Learner, placement: str | None) -> None:
    """What an adviser sees for someone else's learner.

    Enough to recognise the person and know who to ask, and nothing that
    can be typed into. Searching before adding has to stay possible: an
    LRN is unique, and a learner who cannot be found is a learner who
    gets entered a second time.
    """
    st.write(
        f"**{learner.last_name}, {learner.first_name}** — "
        f"LRN: {learner.lrn or 'not yet assigned'}"
    )
    if placement:
        st.caption(f"Enrolled in {placement}.")
    else:
        st.caption("Not enrolled in any section yet — the registrar can make changes.")


def _listed_learners(session, search: str, adviser_user_id, editable: set) -> list:
    """The learners to draw, and in what order.

    Search is school-wide for everyone; that is what makes the read-only
    lookup a lookup. With the box empty an adviser gets their own people
    rather than the first fifty names in the school, which is both the
    more useful default and the one that matches what they can act on.
    """
    words = search_words(search)
    if words:
        # Every word must match one of the name parts or the LRN, in any
        # order: "pineda anne" and "anne pineda" both find PINEDA, ANNE,
        # which the old single-phrase match never did.
        query = session.query(Learner)
        for word in words:
            pattern = like_pattern(word)
            query = query.filter(
                Learner.last_name.ilike(pattern, escape="\\")
                | Learner.first_name.ilike(pattern, escape="\\")
                | Learner.middle_name.ilike(pattern, escape="\\")
                | Learner.extension_name.ilike(pattern, escape="\\")
                | Learner.lrn.ilike(pattern, escape="\\")
            )
        return (
            query.order_by(Learner.last_name, Learner.first_name)
            .limit(RESULT_LIMIT)
            .all()
        )

    if adviser_user_id is not None:
        if not editable:
            return []
        # No limit: this set is bounded by the sections one person
        # advises, and truncating it would quietly hide learners from the
        # only page their adviser can fix them on. Male first, then
        # female, alphabetical within each — the order every roster and
        # every DepEd form uses.
        return (
            session.query(Learner)
            .filter(Learner.id.in_(list(editable)))
            .order_by(*learner_order_by(Learner))
            .all()
        )

    return (
        session.query(Learner)
        .order_by(Learner.last_name, Learner.first_name)
        .limit(RESULT_LIMIT)
        .all()
    )


def _bulk_upload_section(session, current_user, adviser_user_id) -> None:
    """Bulk-add, sharing the Import from Excel machinery rather than its own.

    This used to carry a second, stricter copy of the same rules, and every
    way the two differed was a way to be rejected here for a file the other
    page would have accepted: headers had to match letter for letter ("Sex"
    failed where "sex" passed), the birthdate had to be ISO even though
    Excel rewrites it to the PC's regional format on save, and an LRN had to
    be manually formatted as text first or Excel turned it into 1.07E+11.

    One implementation means a fix lands in both places at once.

    `adviser_user_id` is None for a Registrar or Super Admin and the
    adviser's own id otherwise; it is what lets an adviser enrol their
    class straight from the file while keeping them out of everyone
    else's sections (§3C). Import from Excel is Registrar-only, so this
    panel is the only way an adviser can enrol in bulk.

    The rows it writes are stamped with `current_user.id` as their creator
    (see `commit_learners`). That matters most on the path below where the
    Section column is *refused* and the learners are created anyway:
    without the stamp they would belong to no section and no creator, and
    the person who had just typed them could not correct a single one.
    """
    spec = LEARNER_IMPORT

    # The whole flow below — preview, errors, confirm — renders inside
    # this panel, so a collapse on upload hid all of it and read as
    # nothing having happened.
    _panel = "learner_bulk_add"
    # The uploader's key hangs off this so a successful import can drop the
    # file; see generation_key.
    _UPLOAD_FORM = "learner_bulk_upload"
    with st.expander("Bulk-add from a spreadsheet", expanded=panel_is_open(_panel)):
        st.info(
            "**Adding a whole year group? Use Import from Excel instead.** "
            "It walks through the same checks with a bigger preview and keeps "
            "a record of the import. This is the quick option for a small batch.",
            icon="💡",
        )
        st.caption(
            "One row per learner. Put these in the first row — **capitals, "
            "spaces and underscores don't matter**, and extra columns are "
            "ignored:\n\n"
            f"`{'`, `'.join(c.label for c in spec.columns)}`\n\n"
            "**Last Name**, **First Name**, **Sex** and **Birthdate** are "
            "required; the rest can be left empty. Sex can be M/F or "
            "MALE/FEMALE. **Section** is optional — fill it in and the learner "
            "is enrolled into that section in the same step."
            + (
                "\n\nAs an adviser you can enrol into the section(s) you advise; "
                "a row naming any other section is refused and the rest of the "
                "file still goes in."
                if adviser_user_id is not None
                else ""
            )
        )
        st.caption(
            "**Save the file as Excel (.xlsx).** Nothing else needs "
            "reformatting — LRNs come through whole and birthdates are read in "
            "whatever order your Excel writes them. Never save it as CSV: that "
            "shortens a 12-digit LRN to `1.07E+11` and the last digits are gone "
            "for good, so those rows are refused rather than guessed at."
        )

        st.download_button(
            "Download the template (.xlsx)",
            # Deferred: built when clicked, not on every rerun of the page.
            data=partial(spec_template_bytes, spec),
            file_name="learners-template.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="learner_template_download",
        )
        uploaded = st.file_uploader(
            "Excel file (.xlsx)",
            # CSV is still accepted so an older file already saved that way
            # still uploads, but it is never offered — see the caption above.
            type=["csv", "xlsx"],
            # A generation-carrying key so a successful import can drop the
            # file. Without that the uploader keeps it across the rerun, the
            # panel re-validates it against the rows it just wrote, and every
            # LRN comes back as "already exists in the system" — the import
            # reporting its own success as 26 failures.
            key=generation_key(_UPLOAD_FORM, "learner_csv"),
            on_change=keep_panel_open, args=(_panel,),
        )
        if uploaded is None:
            return

        headers, rows = read_table(uploaded.getvalue(), uploaded.name)
        if not rows:
            st.warning("That file has a header row but no learners in it.")
            return

        mapping = suggest_mapping(headers, spec)
        missing = missing_required(mapping, spec)
        if missing:
            st.error(
                "Couldn't find a column for: **"
                + "**, **".join(missing)
                + f"**.\n\nThe file's header row reads: `{'`, `'.join(h for h in headers if h)}`"
            )
            return

        # Only offered when a Section column is actually present, so the
        # common "just create the learners" case asks nothing extra.
        school_year_id = None
        if mapping.get("section"):
            years = session.query(SchoolYear).order_by(SchoolYear.name.desc()).all()
            by_id = {sy.id: sy for sy in years}
            school_year_id = st.selectbox(
                "Enroll into which school year?",
                options=[sy.id for sy in years],
                format_func=lambda v: by_id[v].name,
                key="bulk_learner_sy",
                on_change=keep_panel_open, args=(_panel,),
            )
            if adviser_user_id is not None:
                # An adviser may hold more than one section (see the
                # Section model), so this is a list, and naming which ones
                # is what stops a refused row reading as a typo.
                mine = (
                    session.query(Section)
                    .filter_by(school_year_id=school_year_id, adviser_user_id=adviser_user_id)
                    .order_by(Section.name)
                    .all()
                )
                if mine:
                    st.caption(
                        "You can enroll into: **"
                        + "**, **".join(s.name for s in mine)
                        + "**."
                    )
                else:
                    # Refusing every row here would block the learners
                    # from being created at all, which is worse than not
                    # enrolling them — this is what the panel did for
                    # every adviser before they could enrol.
                    st.warning(
                        "You're not the adviser of any section in that school year, "
                        "so the Section column will be ignored. The learners are "
                        "still created, and can be enrolled later on the Enrollment "
                        "page.",
                        icon="⚠️",
                    )
                    mapping.pop("section", None)
                    school_year_id = None

        mapped = apply_mapping(rows, mapping)
        result = spec.validate(
            session,
            mapped,
            mapping,
            school_year_id=school_year_id,
            adviser_user_id=adviser_user_id,
        )

        st.write(f"**{len(result.parsed)} of {len(rows)} row(s) ready to add.**")
        if result.errors:
            st.error(f"{len(result.errors)} row(s) need fixing before they can be added:")
            st.dataframe(result.error_dicts(), hide_index=True, width="stretch")
        if result.warnings:
            st.warning(
                f"{len(result.warnings)} parent/guardian value(s) couldn't be read. Those "
                "learners are still added, with that field left blank:"
            )
            st.dataframe(result.warning_dicts(), hide_index=True, width="stretch")

        if not result.parsed:
            return

        preview = [
            {k: v for k, v in row.items() if not k.startswith("__") and not k.endswith("_id")}
            for row in result.parsed
        ]
        st.dataframe(preview, hide_index=True, width="stretch")

        if st.button(f"Add {len(result.parsed)} learner(s)", key="bulk_learner_commit"):
            written = spec.commit(session, result.parsed, current_user.id)
            # Drop the file on success, so the rerun shows an empty uploader
            # and the "Added N" flash rather than re-validating the same rows
            # against the database they were just written to. On failure the
            # file stays, because the fix is usually to re-read the errors.
            if try_commit(session, f"Added {written} learner(s)."):
                clear_text_fields(_UPLOAD_FORM)
            st.rerun()


def _contact_upload_section(session, current_user, adviser_user_id, editable: set) -> None:
    """Parent/guardian contacts for learners already here, matched by LRN.

    The bulk-add panel above only creates learners, so without this the
    contact of everyone already in the masterlist would have to be typed
    one at a time. Scoped like the rest of the page: an adviser's file may
    only touch learners they may edit (`editable`). A blank cell leaves
    the stored value alone — see `validate_learner_contacts`.
    """
    spec = LEARNER_CONTACT_IMPORT
    _panel = "learner_contact_upload"
    _UPLOAD_FORM = "learner_contact_upload_form"
    with st.expander("Update parent/guardian contacts from a spreadsheet", expanded=panel_is_open(_panel)):
        st.caption(
            "For learners **already in the masterlist**. One row per learner, matched by "
            "**LRN**. Columns: "
            f"`{'`, `'.join(c.label for c in spec.columns)}` — only LRN is required. "
            "A blank cell leaves what's stored alone, so a file with only mobile numbers "
            "won't erase anyone's email. Notice Consent is Yes or No. Save the file as "
            "Excel (.xlsx)."
        )
        st.download_button(
            "Download the template (.xlsx)",
            # Deferred: built when clicked, not on every rerun of the page.
            data=partial(spec_template_bytes, spec),
            file_name="guardian-contacts-template.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="contact_template_download",
        )
        uploaded = st.file_uploader(
            "Excel file (.xlsx)",
            type=["csv", "xlsx"],
            # Generation-carrying for the same reason as the bulk-add panel:
            # a retained file would re-validate after a successful update.
            key=generation_key(_UPLOAD_FORM, "contact_csv"),
            on_change=keep_panel_open, args=(_panel,),
        )
        if uploaded is None:
            return

        headers, rows = read_table(uploaded.getvalue(), uploaded.name)
        if not rows:
            st.warning("That file has a header row but no learners in it.")
            return
        mapping = suggest_mapping(headers, spec)
        missing = missing_required(mapping, spec)
        if missing:
            st.error(
                "Couldn't find a column for: **"
                + "**, **".join(missing)
                + f"**.\n\nThe file's header row reads: `{'`, `'.join(h for h in headers if h)}`"
            )
            return
        if not any(column.field in mapping for column in spec.columns if column.field != "lrn"):
            # Generic "Email"/"Mobile" headers are deliberately not matched
            # (they are often the learner's own), so say what *is* wanted.
            st.error(
                "No parent/guardian column found. Name the headers "
                "**Parent/Guardian Name**, **Parent/Guardian Email**, "
                "**Parent/Guardian Mobile** or **Notice Consent**."
            )
            return

        result = spec.validate(
            session,
            apply_mapping(rows, mapping),
            mapping,
            adviser_user_id=adviser_user_id,
            editable_ids=editable,
        )
        st.write(f"**{len(result.parsed)} of {len(rows)} row(s) ready.**")
        if result.errors:
            st.error(f"{len(result.errors)} row(s) need fixing and will be skipped:")
            st.dataframe(result.error_dicts(), hide_index=True, width="stretch")
        if not result.parsed:
            return

        preview = [
            {k: v for k, v in row.items() if not k.startswith("__") and not k.endswith("_id")}
            for row in result.parsed
        ]
        st.dataframe(preview, hide_index=True, width="stretch")

        if st.button(f"Update {len(result.parsed)} learner(s)", key="contact_upload_commit"):
            changed = spec.commit(session, result.parsed, current_user.id)
            if try_commit(session, f"Updated the contact of {changed} learner(s)."):
                clear_text_fields(_UPLOAD_FORM)
            st.rerun()


def _admission_upload_section(session, current_user, adviser_user_id, editable: set) -> None:
    """SHS admission records for Grade 11 learners already here, by LRN.

    The batch version of `_admission_record_form`: same fields, same
    meaning. Scoped like the contacts panel (`editable`), refuses Grade 12
    learners exactly as the form is hidden for them, and a blank cell
    leaves the stored value alone — see `validate_learner_admissions`.
    """
    spec = LEARNER_ADMISSION_IMPORT
    _panel = "learner_admission_upload"
    _UPLOAD_FORM = "learner_admission_upload_form"
    with st.expander("Update SHS admission records from a spreadsheet", expanded=panel_is_open(_panel)):
        st.caption(
            "For **Grade 11** learners already in the masterlist. One row per learner, "
            "matched by **LRN**. Columns: "
            f"`{'`, `'.join(c.label for c in spec.columns)}` — only LRN is required. "
            "A blank cell leaves what's stored alone (a field can only be cleared on the "
            "learner's own form). Completer and passer columns are Yes or No; dates are "
            "YYYY-MM-DD or real Excel dates; ratings and averages are 0-100. "
            "Grade 12 learners are refused. Save the file as Excel (.xlsx)."
        )
        st.download_button(
            "Download the template (.xlsx)",
            # Deferred: built when clicked, not on every rerun of the page.
            data=admission_template_bytes,
            file_name="shs-admission-template.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="admission_template_download",
        )
        uploaded = st.file_uploader(
            "Excel file (.xlsx)",
            type=["csv", "xlsx"],
            # Generation-carrying so a retained file is not re-validated
            # (and re-imported) after a successful update.
            key=generation_key(_UPLOAD_FORM, "admission_csv"),
            on_change=keep_panel_open, args=(_panel,),
        )
        if uploaded is None:
            return

        headers, rows = read_table(uploaded.getvalue(), uploaded.name)
        if not rows:
            st.warning("That file has a header row but no learners in it.")
            return
        mapping = suggest_mapping(headers, spec)
        missing = missing_required(mapping, spec)
        if missing:
            st.error(
                "Couldn't find a column for: **"
                + "**, **".join(missing)
                + f"**.\n\nThe file's header row reads: `{'`, `'.join(h for h in headers if h)}`"
            )
            return
        if not any(column.field in mapping for column in spec.columns if column.field != "lrn"):
            st.error(
                "No admission column found. Use the headers in the template, "
                "for example **Date of SHS Admission** or **JHS General Average**."
            )
            return

        result = spec.validate(
            session,
            apply_mapping(rows, mapping),
            mapping,
            adviser_user_id=adviser_user_id,
            editable_ids=editable,
        )
        st.write(f"**{len(result.parsed)} of {len(rows)} row(s) ready.**")
        if result.errors:
            st.error(f"{len(result.errors)} row(s) need fixing and will be skipped:")
            st.dataframe(result.error_dicts(), hide_index=True, width="stretch")
        if result.warnings:
            st.warning(f"{len(result.warnings)} row(s) have nothing to update and will be skipped:")
            st.dataframe(result.warning_dicts(), hide_index=True, width="stretch")
        if not result.parsed:
            return

        preview = [
            {k: v for k, v in row.items() if not k.startswith("__") and not k.endswith("_id")}
            for row in result.parsed
        ]
        st.dataframe(preview, hide_index=True, width="stretch")

        if st.button(f"Update {len(result.parsed)} learner(s)", key="admission_upload_commit"):
            changed = spec.commit(session, result.parsed, current_user.id)
            if try_commit(session, f"Updated the SHS admission record of {changed} learner(s)."):
                clear_text_fields(_UPLOAD_FORM)
            st.rerun()


@st.fragment
def _learner_list(current_user, adviser_user_id, may_delete: bool) -> None:
    """The search box and the learners it finds. A fragment so that typing
    — the box reports after every pause — reruns only this list, not the
    add form, the school-year pickers and both upload panels below it.
    Saving inside an expander still calls `st.rerun()`, which reruns the
    whole page as before. Opens its own session: a fragment rerun happens
    outside `render()`'s."""
    with get_session() as session:
        editable = editable_learner_ids(session, adviser_user_id)

        search = live_search(
            "Search by name or LRN",
            key="learner_masterlist_search",
            placeholder="Type to filter — e.g. part of a name (surname, first name or both), or part of an LRN",
        )
        learners = _listed_learners(session, search, adviser_user_id, editable)

        if adviser_user_id is not None:
            st.caption(
                "You can edit the learners in the section(s) you advise, and any "
                "you added who aren't enrolled yet. Searching finds anyone in the "
                "school, so you can check whether someone is already here before "
                "adding them — those results are read-only."
            )
        elif not search:
            st.caption(f"Showing the first {RESULT_LIMIT} learners — search to narrow down.")

        mine = [learner for learner in learners if may_edit(learner.id, editable, adviser_user_id)]
        mine_ids = {learner.id for learner in mine}
        others = [learner for learner in learners if learner.id not in mine_ids]

        if not search and adviser_user_id is not None and not mine:
            st.info(
                "No learners yet in the section(s) you advise. Add them below, or "
                "ask the registrar to enroll them."
            )

        # Both lookups batched above the render loop: Streamlit runs an
        # expander's body whether or not it is open, so anything left in
        # there is a round trip per learner on every single interaction.
        admission_records = {
            row.learner_id: row
            for row in session.query(LearnerAdmissionRecord)
            .filter(LearnerAdmissionRecord.learner_id.in_(list(mine_ids)))
            .all()
        } if mine else {}
        placements = _placements(session, [learner.id for learner in learners])
        grade_12 = grade_12_learner_ids(session, mine_ids)

        for learner in mine:
            label = f"{learner.last_name}, {learner.first_name}"
            if learner.middle_name:
                label += f" {learner.middle_name[0]}."
            label += f"  —  LRN: {learner.lrn or 'not yet assigned'}"
            # The section is in the row itself so a list can be scanned for
            # a learner who landed somewhere wrong without opening every card.
            placement = placements.get(learner.id)
            label += "  —  " + (
                f"{placement.section} ({placement.year})" if placement else "not enrolled"
            )
            with st.expander(label):
                _placement_caption(placement)
                _identity_form(session, learner, current_user, may_delete=may_delete)
                st.divider()
                _contact_form(session, learner, current_user)
                if learner.id not in grade_12:
                    st.divider()
                    _admission_record_form(
                        session, learner, current_user, admission_records.get(learner.id)
                    )

        if others:
            # No heading, and the caption carries the whole label. The
            # matches above are search results too and have no heading of
            # their own, so naming only this group would read as though
            # the editable half were something else — and any wording
            # about where these learners *are* has nothing to contrast
            # with in the case this exists for: an adviser checking
            # whether a transferee is already in the school matches none
            # of their own, so this is the only group on the page.
            #
            # The rule needs something above it for the same reason.
            if mine:
                st.divider()
            st.caption(
                "Found by your search but not in a section you advise, so these "
                "are read-only. Ask the section's adviser or the registrar to "
                "make a change."
            )
            for learner in sorted(others, key=learner_sort_key):
                _read_only_card(
                    learner,
                    placements[learner.id].line if learner.id in placements else None,
                )


def render() -> None:
    current_user = require_role("SUPER_ADMIN", "REGISTRAR", "ADVISER")
    st.title("Learner Masterlist")
    render_flashes()

    # Registrar/Super Admin work school-wide; an Adviser-only account is
    # scoped to the learners in the sections they actually advise (§3C,
    # §54), plus any they created who are not enrolled anywhere yet. The
    # same rule was already applied on the Enrollment page to *sections*;
    # this page never applied it to learners, so every adviser could edit
    # every learner in the school.
    adviser_user_id = None if current_user.has_role("SUPER_ADMIN", "REGISTRAR") else current_user.id
    # Deleting a learner is a registrar action. The database already
    # refuses to delete an enrolled one (every foreign key here is ON
    # DELETE RESTRICT), so the button only ever bit on learners with no
    # enrollment — which is exactly the fragile set: just imported, not
    # yet enrolled, quite possibly somebody else's afternoon of typing.
    may_delete = current_user.has_role("SUPER_ADMIN", "REGISTRAR")

    _learner_list(current_user, adviser_user_id, may_delete)

    with get_session() as session:
        editable = editable_learner_ids(session, adviser_user_id)

        st.divider()
        st.subheader("Add learner")

        school_years = session.query(SchoolYear).order_by(SchoolYear.name.desc()).all()
        sy_options = [None] + [sy.id for sy in school_years]
        sy_by_id = {sy.id: sy for sy in school_years}
        sy_choice = st.selectbox(
            "Enroll into school year (optional — leave blank to assign a section later)",
            options=sy_options,
            format_func=lambda v: "— assign later —" if v is None else sy_by_id[v].name,
            key="new_learner_sy",
        )
        section_choice = None
        if sy_choice is not None:
            section_query = session.query(Section).filter_by(school_year_id=sy_choice)
            if adviser_user_id is not None:
                section_query = section_query.filter_by(adviser_user_id=adviser_user_id)
            sections = section_query.order_by(Section.name).all()
            section_by_id = {s.id: s for s in sections}
            if sections:
                # "No section yet" is first and is the default: a selectbox
                # preselects its first option, so listing sections alone
                # enrolled people in whichever sorted first (ADRIA) without
                # anyone choosing it. Enrolling must be a deliberate pick.
                section_options = [None] + [s.id for s in sections]
                _forget_stale("new_learner_section", section_options)
                # An adviser holding exactly one section can only enrol into
                # their own, so preselecting it is not a silent default to a
                # stranger's section. Everyone else must choose.
                only_own_section = adviser_user_id is not None and len(sections) == 1
                section_choice = st.selectbox(
                    "Section",
                    options=section_options,
                    format_func=lambda v: (
                        "— no section yet (add without enrolling) —"
                        if v is None
                        else section_by_id[v].name
                    ),
                    index=1 if only_own_section else 0,
                    key="new_learner_section",
                )
            elif adviser_user_id is not None:
                st.caption("You're not the adviser of any section for that school year — learner will be added without enrollment.")
            else:
                st.caption("No sections exist for that school year yet — learner will be added without enrollment.")

        with st.form("add_learner"):
            col1, col2, col3 = st.columns(3)
            last_name = text_field("Last name", key="add_learner.last_name", container=col1)
            first_name = text_field("First name", key="add_learner.first_name", container=col2)
            middle_name = text_field("Middle name", key="add_learner.middle_name", container=col3)
            col1, col2, col3 = st.columns(3)
            extension_name = text_field(
                "Extension (Jr., III, ...)", key="add_learner.extension_name", container=col1
            )
            sex = col2.selectbox("Sex", options=[s.value for s in Sex], key="new_sex")
            birthdate = col3.date_input("Birthdate", value=date(2009, 1, 1), key="new_bd")
            lrn = text_field("LRN (12 digits, blank if not yet assigned)", key="add_learner.lrn")

            if st.form_submit_button(
                "Add"
                if section_choice is None
                else f"Add and enroll in {section_by_id[section_choice].name}"
            ):
                last_name = normalize_name(last_name)
                first_name = normalize_name(first_name)
                if not last_name or not first_name:
                    st.error("Last name and first name are required.")
                else:
                    learner = Learner(
                        last_name=last_name,
                        first_name=first_name,
                        middle_name=normalize_name(middle_name),
                        extension_name=normalize_name(extension_name),
                        sex=Sex(sex),
                        birthdate=birthdate,
                        lrn=lrn.strip() or None,
                        # What keeps this learner editable by the person
                        # adding them when no section is chosen — nobody
                        # advises a learner who isn't enrolled anywhere.
                        created_by_user_id=current_user.id,
                    )
                    session.add(learner)
                    # Flush now (inside flush_or_rollback's error handling)
                    # so learner.id is populated before the Enrollment
                    # below references it — no ORM relationship() links
                    # these two mappers in this codebase, so SQLAlchemy
                    # can't infer that Learner must insert before
                    # Enrollment from the bare FK column alone; without
                    # this it can (and did) attempt them in the wrong
                    # order and fail a foreign key check.
                    if flush_or_rollback(session):
                        message = f"Added {last_name}, {first_name}."
                        created = _identity_values(learner)
                        if sy_choice is not None and section_choice is not None:
                            section = session.get(Section, section_choice)
                            session.add(
                                Enrollment(
                                    learner_id=learner.id,
                                    school_year_id=sy_choice,
                                    grade_level_id=section.grade_level_id,
                                    section_id=section_choice,
                                    enrollment_status=EnrollmentStatus.ENROLLED,
                                )
                            )
                            message += f" Enrolled in {section.name}."
                            # The enrollment has no entry of its own, so the
                            # learner's creation is where "who put them in
                            # which section, and when" has to be answerable
                            # (rule 8). Names beside ids: the ids survive a
                            # rename, the names make the log readable.
                            created["enrolled_school_year"] = sy_by_id[sy_choice].name
                            created["enrolled_section"] = section.name
                            created["enrolled_school_year_id"] = sy_choice
                            created["enrolled_section_id"] = section.id
                        # One entry per learner here, unlike the bulk
                        # panel: a single add is a deliberate act on a
                        # named person, and the LRN typed in it is what
                        # every later record hangs off. See
                        # `commit_learners` for why a bulk import is
                        # attributed by column instead.
                        audit_service.record(
                            session,
                            action=audit_service.LEARNER_CREATED,
                            object_type="learners",
                            object_id=learner.id,
                            user_id=current_user.id,
                            new=created,
                        )
                        # Sex and Birthdate keep their setting: a roster is
                        # typed in one sitting and the next learner is
                        # usually the same year group.
                        if try_commit(session, message):
                            clear_text_fields("add_learner")
                    st.rerun()

        _bulk_upload_section(session, current_user, adviser_user_id)
        _contact_upload_section(session, current_user, adviser_user_id, editable)
        _admission_upload_section(session, current_user, adviser_user_id, editable)
