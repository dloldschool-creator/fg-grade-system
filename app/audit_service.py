"""Audit logging (§50, CLAUDE.md rule 8).

Every sensitive change records **who, what, which object, the previous
value, the new value, when, and why where a reason is required** — plus
the requesting user agent where the request context makes it available.
IP address was tracked here until 2026-09-09 and was removed: on
Streamlit Community Cloud the only addresses ever available are never
the visitor's real one (see `_user_agent`'s docstring below).

`audit_logs` is append-only by design: this module offers no update or
delete, and no page exposes one either. §50 is explicit that normal
teachers must not be able to delete audit history, and the simplest way
to guarantee that is for the capability not to exist in the application
at all.

Entries are added to the caller's session and committed with it, so an
audit row and the change it describes land together or not at all. A
change that rolls back leaves no misleading audit trail behind.
"""

import uuid
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy.orm import Session

from app.models.admin import AuditLog
from app.text_rules import COMPOSED_REASON_MAX, clean_text, reason_problem

# --- Action vocabulary -----------------------------------------------------
# Kept as constants rather than free strings so the viewer can filter on
# them and so a typo doesn't silently create a new action.

GRADE_CREATED = "GRADE_CREATED"
GRADE_CHANGED = "GRADE_CHANGED"
GRADE_SUBMITTED = "GRADE_SUBMITTED"
GRADE_FINALIZED = "GRADE_FINALIZED"
GRADE_REOPENED = "GRADE_REOPENED"

ATTENDANCE_CHANGED = "ATTENDANCE_CHANGED"
ATTENDANCE_MONTH_FINALIZED = "ATTENDANCE_MONTH_FINALIZED"
ATTENDANCE_MONTH_REOPENED = "ATTENDANCE_MONTH_REOPENED"
# Confirmation that the SF2/SF4 of a reopened month was printed again.
ATTENDANCE_REPRINT_ACKNOWLEDGED = "ATTENDANCE_REPRINT_ACKNOWLEDGED"
# A finalized month's SF2/SF4 changed without a reopen — a calendar day
# flipped, a movement logged or removed (app/finalized_month_changes.py).
# Raises the same reprint notice a reopen does.
ATTENDANCE_CHANGED_AFTER_FINALIZE = "ATTENDANCE_CHANGED_AFTER_FINALIZE"

LEARNER_MOVEMENT_RECORDED = "LEARNER_MOVEMENT_RECORDED"
# A registrar or admin removing a duplicate or mis-logged movement on the
# Enrollment page (the ticked "Remove" column, with a reason), so the
# correction leaves an audited trail rather than a silent DELETE.
LEARNER_MOVEMENT_DELETED = "LEARNER_MOVEMENT_DELETED"
# An adviser or registrar correcting the date, school, reason or remarks of a
# logged movement in place (app/movement_edit.py), so a typing mistake never
# needs a second instance of the movement. `previous`/`new` hold only the
# fields that changed.
LEARNER_MOVEMENT_EDITED = "LEARNER_MOVEMENT_EDITED"
# The only way to change which section an enrollment sits in (a section
# picked wrongly at enrolment). Refused once grades or attendance exist —
# see app/enrollment_section_correction.py.
ENROLLMENT_SECTION_CORRECTED = "ENROLLMENT_SECTION_CORRECTED"
# Removing a learner from a school year as if never enrolled, on the
# school head's direction, to match LIS (app/enrollment_withdrawal.py).
# The entry's `previous` is a full copy of every row deleted — the only
# place that history survives — and `new` lists the SF2/SF4 months to
# reprint.
ENROLLMENT_WITHDRAWN = "ENROLLMENT_WITHDRAWN"
# A learner's name, sex, birthdate and LRN are the identity every report
# the school issues is printed under, and §54 treats them as protected
# information. Until 2026-08-21 the Learner Masterlist wrote all four with
# no entry at all: an LRN could be overwritten with no record of the old
# value or of who typed the new one, which is rule 8 and §50 both. Scoping
# the page to advisers' own sections stops the wrong person editing; this
# is what catches the right person editing wrongly, which is the commoner
# failure of the two.
LEARNER_CREATED = "LEARNER_CREATED"
LEARNER_CHANGED = "LEARNER_CHANGED"
LEARNER_DELETED = "LEARNER_DELETED"
# Separate from LEARNER_CHANGED because it answers a different question.
# The admission record is the SHS-entry evidence — PEPT, ALS A&E, the
# previous school — read when a record is verified rather than when a
# name looks wrong, and filing both under one action would mean scrolling
# through spelling corrections to find it.
LEARNER_ADMISSION_CHANGED = "LEARNER_ADMISSION_CHANGED"
# Parent/guardian contact and notice consent (§78.1). Its own action
# because it answers its own question — who changed where a learner's
# term card gets emailed, and who recorded the parent's consent to it.
LEARNER_CONTACT_CHANGED = "LEARNER_CONTACT_CHANGED"
# Parent notices (§78.3, §78.5). An override decides whether a parent gets
# the term card or a concern notice, so it carries a required reason, as
# an award override does. Clearing one restores the computed group and
# needs none. The meeting entry covers set, change and removal alike —
# `new` is None for a removal.
PARENT_NOTICE_OVERRIDDEN = "PARENT_NOTICE_OVERRIDDEN"
PARENT_NOTICE_OVERRIDE_CLEARED = "PARENT_NOTICE_OVERRIDE_CLEARED"
PARENT_MEETING_SCHEDULED = "PARENT_MEETING_SCHEDULED"
# One entry per send batch (counts), not per email: every email already
# has its own row in `parent_notifications`, which is the sent record.
PARENT_NOTICES_SENT = "PARENT_NOTICES_SENT"
SUBJECT_OFFERING_CHANGED = "SUBJECT_OFFERING_CHANGED"
# An irregular learner's substitute subject (app/models/subjects.py's
# EnrollmentSubjectOverride) changes which subject counts toward their
# Term/General Average and what prints on their report card — a quiet
# edit here is exactly the kind of grade-affecting change rule 8 exists
# to make attributable, on both sides: setting one up and removing one.
SUBJECT_OVERRIDE_CREATED = "SUBJECT_OVERRIDE_CREATED"
SUBJECT_OVERRIDE_REMOVED = "SUBJECT_OVERRIDE_REMOVED"
# Changing a subject's units silently changes every Term Average and
# General Average computed from that point on, and a wrong unit produces a
# plausible wrong number rather than an error (DO 017 s. 2026, Annex E).
# That makes it exactly the kind of change §50 exists to make attributable.
SUBJECT_UNITS_CHANGED = "SUBJECT_UNITS_CHANGED"
CALENDAR_DAY_CHANGED = "CALENDAR_DAY_CHANGED"
AWARD_OVERRIDDEN = "AWARD_OVERRIDDEN"
AWARD_OVERRIDE_CLEARED = "AWARD_OVERRIDE_CLEARED"
# Neither a policy nor a version was ever audited before 2026-09-09 —
# creation was the only thing you could do to either, and nothing
# recorded who did it or when. That silence made a real duplicate
# ("Academic Achievement" created twice — likely a Streamlit form
# submitting on Enter from the Name field before the admin had finished)
# unanswerable after the fact: no trace of who created either row or
# when. The policy/version pair also had no edit or delete path at all
# until the same date, by design (§24, rule 6: editing a version already
# used to judge awards would silently change results real learners were
# already given) — adding edit/delete/status-change means adding the
# full audit trail for the whole lifecycle at once, not just the new
# capabilities.
AWARD_POLICY_CREATED = "AWARD_POLICY_CREATED"
AWARD_POLICY_CHANGED = "AWARD_POLICY_CHANGED"
AWARD_POLICY_DELETED = "AWARD_POLICY_DELETED"
AWARD_POLICY_VERSION_CREATED = "AWARD_POLICY_VERSION_CREATED"
AWARD_POLICY_VERSION_CHANGED = "AWARD_POLICY_VERSION_CHANGED"
AWARD_POLICY_VERSION_DELETED = "AWARD_POLICY_VERSION_DELETED"
AWARD_POLICY_VERSION_STATUS_CHANGED = "AWARD_POLICY_VERSION_STATUS_CHANGED"
USER_ROLES_CHANGED = "USER_ROLES_CHANGED"
# Creating an account and issuing a password are separate facts from
# changing what someone may do, and filing them under USER_ROLES_CHANGED
# would put a claim in the log that isn't true — a password reset alters
# no role. Added 2026-08-16, after a Super Admin looked for the account
# they had just created and found nothing: `provision_user` and
# `reset_password` had never written an entry at all, which is rule 8 and
# §50 both. Sensitive changes made outside a page's own session need the
# recording done where the change is, not where it was requested.
USER_CREATED = "USER_CREATED"
USER_PASSWORD_RESET = "USER_PASSWORD_RESET"
# Same reasoning as the split above: a spelling fix or a middle initial is
# not a role or access change, so it doesn't belong under
# USER_ROLES_CHANGED either — a reviewer scanning that action for "who can
# now do what" shouldn't have to filter out cosmetic name edits.
USER_RENAMED = "USER_RENAMED"
# A teaching assignment is what the Gradebook checks to decide who may
# encode a section's grades, so assigning one grants access and clearing
# one revokes it — §50's "role and permission changes" in everything but
# name. Unlogged until 2026-08-17, which was tolerable while only a Super
# Admin could do it and is not now that an adviser can assign within
# their own section.
TEACHER_ASSIGNED = "TEACHER_ASSIGNED"
TEACHER_UNASSIGNED = "TEACHER_UNASSIGNED"
# A Super Admin removing a submission deadline that had already passed
# (School Years & Terms) — moving it to a day that is not past, or clearing
# it. Recorded whatever the term's OPEN/CLOSED switch says, because that is
# what lets grades move after the school said they would not; clearing it
# while CLOSED and opening the term afterwards would otherwise leave no
# trace. `previous`/`new` hold the status and deadline, and the reason is
# required like every other reopen.
TERM_DEADLINE_LIFTED = "TERM_DEADLINE_LIFTED"
DATA_IMPORTED = "DATA_IMPORTED"
BACKUP_DOWNLOADED = "BACKUP_DOWNLOADED"
# The one deliberate exception to "this module offers no update or delete"
# above: app/audit_archive_service.py lets a Super Admin purge audit_logs
# entries older than a cutoff, but only after exporting them, and only by
# writing this entry first — timestamped now, so it is newer than the
# cutoff and survives the delete that follows it in the same transaction.
# It is the only surviving trace of who purged what and why.
AUDIT_LOG_ARCHIVED = "AUDIT_LOG_ARCHIVED"

# Actions §50 requires a reason for. Recording one without a reason is a
# programming error, not a user error, so it raises rather than writing a
# row that can't answer "why".
REASON_REQUIRED = {
    GRADE_REOPENED,
    ATTENDANCE_MONTH_REOPENED,
    AWARD_OVERRIDDEN,
    PARENT_NOTICE_OVERRIDDEN,
    CALENDAR_DAY_CHANGED,
    AUDIT_LOG_ARCHIVED,
    SUBJECT_OVERRIDE_CREATED,
    SUBJECT_OVERRIDE_REMOVED,
    LEARNER_MOVEMENT_DELETED,
    LEARNER_MOVEMENT_EDITED,
    ENROLLMENT_SECTION_CORRECTED,
    ENROLLMENT_WITHDRAWN,
    TERM_DEADLINE_LIFTED,
}


def jsonable(value):
    """Coerces a value into something JSONB can hold.

    Grades are Decimal, dates are date, ids are UUID and statuses are
    Enum — none of which psycopg can serialise into JSONB directly, and
    all of which routinely appear in a before/after pair.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        # Grades are whole numbers by construction (§60); keeping them as
        # int makes the log readable rather than "93.00".
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if is_dataclass(value):
        return jsonable(asdict(value))
    return str(value)


def record(
    session: Session,
    *,
    action: str,
    object_type: str,
    object_id,
    user_id=None,
    previous=None,
    new=None,
    reason: str | None = None,
) -> AuditLog:
    """Appends one audit entry to the caller's session.

    Deliberately not committed here: the entry belongs to the same
    transaction as the change it describes, so they succeed or fail
    together.
    """
    if action in REASON_REQUIRED:
        # The backstop under every page and service check. Composed limit,
        # because some callers wrap the typed reason before recording it.
        problem = reason_problem(reason, max_chars=COMPOSED_REASON_MAX)
        if problem:
            raise ValueError(f"{action} requires a valid reason (§50): {problem}")
        # Only a required reason is normalised. Other actions keep exactly
        # what the caller recorded (rule 8) — newlines included.
        reason = clean_text(reason)

    entry = AuditLog(
        user_id=user_id,
        action=action,
        object_type=object_type,
        object_id=object_id if isinstance(object_id, uuid.UUID) else uuid.UUID(str(object_id)),
        previous_value=jsonable(previous) if previous is not None else None,
        new_value=jsonable(new) if new is not None else None,
        reason=reason,
        user_agent=_user_agent(),
    )
    session.add(entry)
    return entry


def _user_agent() -> str | None:
    """The requesting browser's User-Agent when running inside a Streamlit
    request (§50's "where appropriate"). Returns None from a script, a
    test or a background job, where there is no request to describe —
    that's a normal state, not a failure.

    IP address is deliberately not captured here any more (removed
    2026-09-09): every request on Streamlit Community Cloud arrives
    through a local reverse proxy, so the only addresses ever available —
    the proxy's own loopback, or the platform's internal network via
    X-Forwarded-For — are never the visitor's real address. A column that
    can only ever hold noise is worse than no column, since a stale
    archived export could be misread as evidence.
    """
    try:
        import streamlit as st

        context = getattr(st, "context", None)
        if context is None:
            return None
        headers = getattr(context, "headers", None) or {}
        return headers.get("User-Agent") or headers.get("user-agent")
    except Exception:
        # Audit logging must never be the reason a legitimate change
        # fails, and metadata is the optional part of the entry.
        return None


def changes(previous: dict, new: dict) -> tuple[dict, dict]:
    """Narrows a before/after pair to just the fields that actually
    differ, so the log reads as "what changed" rather than a full record
    dump on every edit."""
    differing = [k for k in new if previous.get(k) != new.get(k)]
    return (
        {k: previous.get(k) for k in differing},
        {k: new.get(k) for k in differing},
    )


def recent(session: Session, *, limit: int = 200, action: str | None = None,
           object_type: str | None = None, user_id=None) -> list[AuditLog]:
    """Read path for the viewer. There is intentionally no counterpart
    that deletes or edits."""
    query = session.query(AuditLog)
    if action:
        query = query.filter(AuditLog.action == action)
    if object_type:
        query = query.filter(AuditLog.object_type == object_type)
    if user_id:
        query = query.filter(AuditLog.user_id == user_id)
    return query.order_by(AuditLog.created_at.desc()).limit(limit).all()
