"""Closed vocabularies shared by the whole application.

**These live in ``domain/`` rather than beside the models, and that placement is
the point.** Each one is a fact about the product — what roles exist, which
providers can be linked — not a fact about PostgreSQL. Domain services will need
``PrimaryRole`` and cannot import ``infra/``, so a definition that starts in
``infra/db/models/`` would have to move the first time a business rule mentions
it. One definition, in the layer that owns the meaning, and ``infra`` imports it
to build the database type.

``StrEnum`` so a member compares equal to its wire value: ``PrimaryRole.MENTEE ==
"mentee"`` is true, which keeps JSON serialisation and string comparison honest
without a converter at every boundary.

**Values, not names, reach the database.** SQLAlchemy's ``Enum`` defaults to the
*member name* — ``MENTEE`` — which would create a PostgreSQL type whose labels are
uppercase and disagree with `docs/edufurther-migration/`. Every ``Enum`` column in
``infra`` therefore passes ``values_callable``; the helper for that lives beside
the models, since it is a SQLAlchemy concern.

The value lists are transcribed from `schema/00_foundation.sql` and must stay
identical to it. Adding a member here is a migration, not an edit — PostgreSQL
enum labels are schema.
"""

from enum import StrEnum


class PrimaryRole(StrEnum):
    """Which dashboard a user lands on. **Never an authorization check.**

    Authorization is profile existence: someone can be booked when an approved
    ``mentor_profiles`` row exists, and can book when a ``mentee_goals`` row does
    (package D2). A role column has to be kept consistent with those tables and
    can silently disagree with them; existence cannot, which is what makes dual
    roles free rather than a feature.

    The legacy data already disagrees with itself — the dev extract has a user
    whose ``Role`` is Mentee and who has a linked Mentor record — so this is not
    a hypothetical hazard being designed around.

    ``WHERE primary_role = 'mentor'`` in a permission check is a bug.
    """

    MENTEE = "mentee"
    MENTOR = "mentor"


class AdminRole(StrEnum):
    """Elevated access, held in ``admin_users`` rather than on the user row.

    The legacy design put an admin option set on ``User``, which made the grant
    un-revocable and left no record of who granted it.
    """

    SUPER_ADMIN = "super_admin"
    MENTOR_APPROVAL = "mentor_approval"
    LIMITED_ACCESS = "limited_access"


class AuthProvider(StrEnum):
    """External identity providers that can be linked to an account.

    Deliberately does not include email. An email login produces no
    ``auth_identities`` row — Supabase owns that path (ADR 0009), and the legacy
    ``Registration format`` value ``Email`` maps to the absence of a row rather
    than to a member here.
    """

    GOOGLE = "google"
    LINKEDIN = "linkedin"


class LanguageProficiency(StrEnum):
    """How well a user speaks a language.

    Ordered strongest to weakest as written, but **nothing depends on that
    order** — it is a set, and PostgreSQL enum ordering is label-declaration
    order, which is a trap worth not relying on.
    """

    NATIVE = "native"
    FLUENT = "fluent"
    CONVERSATIONAL = "conversational"
    BASIC = "basic"


class LegalDocumentType(StrEnum):
    """Which document a version of the terms represents.

    All four ship now even though only ``TERMS_OF_SERVICE`` has a consent to
    record at cutover. An enum member costs nothing until a row uses it, and
    ``ALTER TYPE ... ADD VALUE`` cannot run inside a transaction on older
    PostgreSQL — the asymmetry that makes enum members cheaper to declare than to
    add later.
    """

    TERMS_OF_SERVICE = "terms_of_service"
    PRIVACY_POLICY = "privacy_policy"
    MENTOR_AGREEMENT = "mentor_agreement"
    COMMUNITY_GUIDELINES = "community_guidelines"


class LookupStatus(StrEnum):
    """Curation state of a catalogue row that users can create.

    Types ``institutions.status`` and ``scholarship_programs.status`` — the two
    M2 lookups whose rows come from users. ``degree_levels`` and
    ``service_offerings`` have no status column because they are closed
    vocabularies the product defines; nobody can add a row, so there is nothing
    to curate.

    ``MERGED`` is not a soft delete, and the difference is the point. The losing
    row survives and ``merged_into_id`` points at the winner, so a client holding
    a cached reference to "chevening scholarship" still resolves instead of
    404ing. Without it, deduplicating "Chevening", "Chevening Award" and
    "chevening scholarship" into one row breaks every reference taken before the
    merge (ADR 0008; package D15, which makes the merge path mandatory rather
    than optional).

    Shipped one phase ahead of the five below, per settled decision #21: it was
    the only vocabulary M2's *lookup* tables constrained. The rest arrived with
    the profile tables that use them.

    ``scholarship_relationship`` never ships. Its only consumer was
    ``user_scholarship_experience``, and the legacy field behind that table has
    no option set, no values on any row, and therefore nothing to migrate.
    """

    APPROVED = "approved"
    PENDING_REVIEW = "pending_review"
    MERGED = "merged"
    REJECTED = "rejected"


class ApprovalStatus(StrEnum):
    """Whether a mentor's application has been accepted.

    **Distinct from being listed, and the pair is not redundant.** Approval is a
    judgement the platform made once; listing is whether the mentor currently
    wants to be found. An approved mentor who paused is `approved` + `unlisted`,
    which no single flag can express.

    Legacy carried this as ``approvedText``, a text "Yes" — so the migration sees
    only ``APPROVED`` and ``DECLINED`` has no legacy instance.
    """

    PENDING = "pending"
    APPROVED = "approved"
    DECLINED = "declined"


class ListingStatus(StrEnum):
    """Whether a mentor appears in search.

    Collapsed from two booleans the package's first draft carried. ``is_available``
    was **derivable** from availability rules, exceptions and existing sessions,
    and storing it recreated the drift that made the legacy front-search table
    untrustworthy.

    **This is not profile-page access.** A mentee with a completed session must
    still see that mentor's page or their history breaks and past reviews 404, so
    access is a rule about the *viewer* — listed, or has a session with them, or
    is an admin — rather than a column here.
    """

    LISTED = "listed"
    UNLISTED = "unlisted"


class UnlistedReason(StrEnum):
    """Why a mentor is not in search. **Internal — never shown to a mentee.**

    Drives admin dashboards and re-engagement. The column defaults to
    ``NEVER_APPROVED``, which is right for a new signup and **wrong for every
    migrated mentor**: the two unlisted mentors in the dev extract are
    ``approvedText = Yes``, so they were approved and then turned themselves off.
    The transform sets this explicitly rather than inheriting the default.
    """

    MENTOR_PAUSED = "mentor_paused"
    ADMIN_REVIEW = "admin_review"
    DORMANT = "dormant"
    NEVER_APPROVED = "never_approved"


class MentorStatusType(StrEnum):
    """What a `mentor_status_events` row records.

    Two dimensions in one value, and unambiguously so: `approved`/`declined`
    concern approval, `listed`/`unlisted` concern listing. **A separate
    `dimension` column would be a second representation of something the value
    already says**, and two representations of one fact eventually disagree.

    Each row states only what changed and copies nothing forward, so two
    transitions on different dimensions cannot combine into a state that never
    existed. Current state lives on `mentor_profiles`, kept in step by
    `trg_apply_mentor_status`.
    """

    APPROVED = "approved"
    DECLINED = "declined"
    LISTED = "listed"
    UNLISTED = "unlisted"


class VerificationStatus(StrEnum):
    """Whether a self-reported award has been checked. **Nothing checks one yet.**

    The package's decision for this phase is deliberate: do not verify, label
    clearly. Every award defaults to ``UNVERIFIED`` and **nothing renders a
    checkmark**, because every verified claim is manual admin work and the queue
    never empties.

    The other three members ship unused so that switching verification on later
    is a feature flag rather than a migration. The label belongs at the field
    ("Awards — self-reported"), not in a footer: a checkmark beside "Chevening
    Scholar" reads as endorsement whatever a tooltip says, which becomes a
    liability question once money is involved.
    """

    UNVERIFIED = "unverified"
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"


class MeetingProvider(StrEnum):
    """Where a session happens.

    ``GOOGLE_MEET`` and ``DAILY`` both create a per-session link at confirmation
    — Meet through the calendar integration, Daily through its API — so a stored
    link would be redundant for them and actively harmful: a static personal room
    means back-to-back sessions share a room and an early joiner walks into the
    previous one.

    **``CUSTOM`` now has somewhere to keep a URL**, and that is what
    ``mentor_conferencing_options.custom_url`` is for. It had none for two
    releases: ``mentor_profiles.custom_meeting_url`` was the only such column and
    D88's contract step removed it — as a removal rather than a move, because
    nothing had ever written it — which left an offering on ``CUSTOM`` resolving
    to a venue with no way to reach it. A **symmetric** ``CHECK`` on the new table
    makes that state unrepresentable in both directions.

    **This enum is history; :class:`ConferencingProvider` is choice.** A mentor
    selects from the latter, which omits ``ZOOM``; ``sessions.meeting_provider``
    keeps this one, because a session that happened on a venue keeps naming it
    even after the venue stops being selectable.

    ``ZOOM`` ships with no legacy source. Legacy offered only "Edufurther Video"
    (Daily) and "External Video Tool" (custom), and every stored link was a
    Google Meet URL left behind as residue — so the migration wrote no custom
    URL at all, which is why removing the column lost nothing.
    """

    GOOGLE_MEET = "google_meet"
    DAILY = "daily"
    ZOOM = "zoom"
    CUSTOM = "custom"


class ConferencingProvider(StrEnum):
    """What a mentor can **host on** — not where a session happened.

    **Deliberately not :class:`MeetingProvider`, and the difference is tense.**
    That enum answers *where did this session take place*, so it keeps every value
    the platform has ever written, including ones nothing can create today.
    This one answers *what may a mentor select right now*, and a value belongs
    here only once something can produce a joinable session from it.

    ``ZOOM`` is therefore absent. It has no integration and nothing can mint a
    link for it, so offering it would let a mentor choose a venue that cannot
    host — the exact failure the symmetric ``custom_url`` constraint closes from
    the other direction. ``ZOOM`` and ``TEAMS`` join **at the point they have a
    connection behind them**, which is what the three connection columns on
    ``mentor_conferencing_options`` exist to hold.

    The two vocabularies overlap and must not drift apart by accident, so
    ``test_conferencing_providers_are_meeting_providers`` asserts every member
    here is a member there. That is non-negotiable #8's *pin the copies* form:
    the values genuinely are duplicated, and the test is what makes the
    duplication safe.
    """

    GOOGLE_MEET = "google_meet"
    DAILY = "daily"
    CUSTOM = "custom"


class OptionSource(StrEnum):
    """Who wrote a conferencing option: the legacy load, or the mentor.

    Provenance, not preference: an imported `daily` is a genuine legacy choice.
    What it decides is which rows a cleanup of imported data may remove — never
    one the mentor set through `/me/conferencing` (#224).
    """

    IMPORT = "import"
    MENTOR = "mentor"


class ApplicationStage(StrEnum):
    """Where in their application a mentee is, for an offering aimed at a stage.

    **The first vocabulary this project designed rather than received.** The
    column shipped as free `text` with no constraint and no value in any row,
    withheld from the public contract precisely because publishing it *"would
    commit this contract to a shape nobody has designed"*. The UI designed it, so
    that reason has lapsed and the column stops being free text.

    **The design's six, in its order, with no custom stage** (decision 288,
    founder 2026-10-21). They replaced a five-value set plus an `other` escape
    hatch with a mentor-written label; the retired values were remapped in the
    stored rows by `b8d2e6f4a3c7` and are refused by the `CHECK`.

    **Not a lookup table**, unlike ``service_offerings`` next door. The handoff's
    test applies: adding a value here requires a code change anyway, because
    nothing consumes a stage it does not know how to render — so it is a closed
    set, and #100 makes a closed set ``text`` + ``CHECK``.
    """

    EXPLORING = "exploring"
    RESEARCHING = "researching"
    PREPARING_DOCUMENTS = "preparing_documents"
    APPLYING = "applying"
    INTERVIEW_PREP = "interview_prep"
    AWAITING_DECISION = "awaiting_decision"


class QuestionType(StrEnum):
    """What shape of answer an intake question expects.

    **`MULTI_CHOICE` ships with nothing using it**, and that is a departure from
    how this project usually decides. Settled decision #21 says nothing ships
    before the phase that needs it, and the UI's intake screens use two of these
    three.

    Two things make it right here. The package is canonical (ADR 0007) and
    declares all three plus `session_type_question_options`, so dropping one
    would be an undeclared divergence rather than a deferral. And **#100's
    sub-rule against adding an unused value has been retired** — it existed
    because `ALTER TYPE ... ADD VALUE` is permanent and PostgreSQL has no
    `DROP VALUE`, and #107 recorded that the argument "does not survive its
    removal" once the conversion made a vocabulary a freely-altered `CHECK`. The
    cost of being early is now one migration rather than forever.

    So the option rows have a table to live in the day a mentor needs them, and
    `exactly_one_answer_form` already knows how such an answer is shaped.
    """

    FREE_TEXT = "free_text"
    FILE_UPLOAD = "file_upload"
    MULTI_CHOICE = "multi_choice"


class QuestionOptionsSource(StrEnum):
    """Where a `multi_choice` question's options come from when the mentor did not
    write them (Session Types PRD 2026-10-21, amending decision 203).

    `HELP_AREAS`: the mentor's live help areas (service offerings), read at every
    load, so the options follow the profile. Null on the column means the mentor
    wrote the options. Not `OptionSource`, a conferencing option's provenance.
    """

    HELP_AREAS = "help_areas"


class IntakeStatus(StrEnum):
    """How far a mentee has got with the form attached to their booking.

    `REVIEWED` is the mentor's acknowledgement, not a second submission — the
    mentee cannot move a form out of it, and nothing here enforces transitions.
    That belongs with the endpoints that write the column.

    **`DRAFT` is the default and is why the row exists early.** A submission is
    created with the booking so answers have somewhere to go while the mentee is
    still typing; the alternative is holding partial answers client-side and
    losing them, which is what an intake form is least able to afford.
    """

    DRAFT = "draft"
    SUBMITTED = "submitted"
    REVIEWED = "reviewed"


class IntakeFileType(StrEnum):
    """What a mentee may upload to answer a `file_upload` question.

    **The value is the media type the file is served with**, decided from the
    bytes on upload and never from the name or the client's claim. PDF and
    Word (`.docx`) only: a CV or a draft essay, which is what intake asks for.
    Legacy `.doc` is a different, binary format and is not accepted.
    """

    PDF = "application/pdf"
    DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class AvailabilityExceptionType(StrEnum):
    """What an exception does to a mentor's recurring availability.

    The two are not opposites of one flag. ``BLOCK`` subtracts from the weekly
    rules — a holiday, an exam period — and ``OVERRIDE`` adds a window that no
    rule describes, which is how a mentor offers a one-off slot without editing
    the schedule they keep every other week. A single boolean could express
    either one but not both, because they compose in one direction only: a block
    removes time a rule granted, and an override grants time no rule mentions.

    **Every migrated row is a ``BLOCK``.** Legacy ``CalendarExtra`` carries only
    ``block-Date(s)`` and has no field that could mean anything else, so
    ``OVERRIDE`` ships with no source data and is first written by the product.
    That is the same position ``ZOOM`` holds in :class:`MeetingProvider`, and it
    is recorded for the same reason: a member with no legacy rows is a member the
    ETL must never invent, and a reconciliation that finds one has found a bug.
    """

    BLOCK = "block"
    OVERRIDE = "override"


class SessionStatus(StrEnum):
    """Where a session sits in its lifecycle. **Never derived from attendance.**

    Status exists *before* anyone attends: a session is ``PENDING_MENTOR_APPROVAL``
    at creation and ``CANCELLED`` if called off, and neither has attendance data to
    derive from (package D5). The relationship runs one way only — attendance
    *informs* ``CONFIRMED -> COMPLETED | NO_SHOW`` and defines none of the rest.

    **``NO_SHOW`` here is not the same fact as
    :class:`AttendanceStatus.NO_SHOW`.** This one says the session did not happen;
    that one says one named person did not arrive. A session where the mentee
    attends and the mentor does not has one participant ``ATTENDED`` and one
    ``NO_SHOW``, and exactly one session-level outcome.

    **The legacy vocabulary is measured on the dev extract only**, which holds five
    values — ``Canceled``, ``Missed``, ``Declined``, ``Completed`` and ``Pending``.
    Dev is test data and 105 rows against production's 1,073, so it is evidence of
    which values *occur*, not proof of which *exist*. The transform re-derives the
    vocabulary from the production extract and raises on a value it has not seen,
    rather than defaulting.

    **``WITHDRAWN`` is not ``CANCELLED``, and the transition rule is narrow.**
    Only ``PENDING_MENTOR_APPROVAL -> WITHDRAWN``: a mentee taking back a request
    the mentor has not answered yet. A *confirmed* session called off is
    ``CANCELLED``, whoever calls it off — the mentor has already committed time,
    and that is the fact the two statuses separate. Collapsing them would put a
    request nobody had accepted into the same bucket as a booking broken after
    agreement, which mentor-reliability statistics count apart. Both refund
    the mentee, by different rules (decision 229, ``domain/refunds.py``).

    Nothing enforces transitions in the schema, here or anywhere else; the rule
    lives at the endpoint that writes the status. It is recorded here because the
    value is meaningless without it.
    """

    PENDING_MENTOR_APPROVAL = "pending_mentor_approval"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    DECLINED = "declined"
    EXPIRED = "expired"
    NO_SHOW = "no_show"
    #: A mentee withdrawing a request before the mentor answers. **Outside
    #: ``LIVE_STATUSES``**, with ``EXPIRED``, ``DECLINED`` and ``CANCELLED``: a
    #: withdrawn request holds no booking slot, so the mentor's time frees
    #: immediately and the double-booking constraint ignores it.
    #:
    #: Added after settled decision #100 finished, which is what made it cheap —
    #: three ``CHECK`` swaps in one reversible migration rather than a permanent
    #: ``ALTER TYPE ... ADD VALUE``. #100's rule *"do not add a value until
    #: something writes it"* was justified by that permanence and does not
    #: survive it; the value lands ahead of the withdraw flow deliberately.
    WITHDRAWN = "withdrawn"


class SessionParty(StrEnum):
    """One of a session's two parties: the side of it a person is on.

    Not ``SessionRole``, which also has ``OBSERVER`` for a participant row: a
    party is who booked or who mentors, so a filter, a canceller or a side of a
    figure is one of exactly these two. Never stored; read and written by
    equality with ``SessionRole``'s two matching values.
    """

    MENTOR = "mentor"
    MENTEE = "mentee"


class SessionRole(StrEnum):
    """What a person is to a session, on their ``session_participants`` row.

    ``MENTOR`` and ``MENTEE`` duplicate ``sessions.mentor_id`` and
    ``sessions.mentee_id`` deliberately: the columns carry the 1:1 domain
    invariant and the exclusion constraint that depends on it (package D4), while
    the participant rows carry attendance. A partial unique index on
    ``(session_id) WHERE role = 'mentor'`` is what stops the two representations
    drifting.

    **``OBSERVER`` ships with no legacy source and no product feature yet**, for
    the reason :class:`MeetingProvider.ZOOM` and
    :class:`AvailabilityExceptionType.OVERRIDE` already carry: a label costs
    nothing to add and cannot be removed — ``ALTER TYPE ... DROP VALUE`` is
    unimplemented in every PostgreSQL version (settled decision #31). It is here
    because group sessions are a named future capability, and a member with no
    legacy rows is one the ETL must never invent.
    """

    MENTOR = "mentor"
    MENTEE = "mentee"
    OBSERVER = "observer"


class AttendanceStatus(StrEnum):
    """Whether one participant turned up. Per person, never per session.

    ``PENDING`` is the state before the session runs, which is why it is the
    default rather than a nullable column: "we do not know yet" is a real answer
    and distinguishable from ``NO_SHOW``.

    **Legacy carries exactly two of these four.** ``TrackStatus(mentee)`` and
    ``TrackStatus(Mentor)`` are ``yes``/``no``, and they agree with the presence
    of ``Last Joined`` on all 267 dev tracker rows — so the mapping is
    unambiguous and needs no tie-break. ``LEFT_EARLY`` has no legacy field at all:
    nothing in Bubble records a departure, so ``session_participants.left_at`` is
    null on every migrated row and this member is first written by the product.
    """

    PENDING = "pending"
    ATTENDED = "attended"
    NO_SHOW = "no_show"
    LEFT_EARLY = "left_early"


class SessionReasonCode(StrEnum):
    """Why a session changed state, as a value you can ``GROUP BY``.

    **This is not ``reason_text`` and does not replace it** (package D6). The text
    is what a human wrote — *"Sorry, conference clash"* — and the code is what
    reporting groups by. **It does not decide refunds**: decision 229 reads the
    actor's side and the notice given, never this field. "What share of mentor-side
    cancellations are scheduling conflicts" decides whether reschedule flows get
    built, and free text cannot answer it without somebody reading 200 rows.

    **Legacy supplies none of these.** ``Session Cancel/Decline Message`` is free
    text and becomes ``reason_text``; there is no coded field behind it anywhere
    in ``SessionBooking`` or ``SessionTracker``. Migrated cancellation events
    therefore carry a null ``reason_code``, which is why the column is nullable
    and why the index over it is partial.
    """

    MENTOR_UNAVAILABLE = "mentor_unavailable"
    MENTEE_NO_LONGER_NEEDED = "mentee_no_longer_needed"
    SCHEDULING_CONFLICT = "scheduling_conflict"
    TECHNICAL_ISSUE = "technical_issue"
    MENTOR_NO_SHOW = "mentor_no_show"
    MENTEE_NO_SHOW = "mentee_no_show"
    EXPIRED_NO_RESPONSE = "expired_no_response"
    RESCHEDULED = "rescheduled"
    ADMIN_ACTION = "admin_action"
    #: **None of the coded reasons**, picked by a person (owner, 2026-10-10).
    #: A coded `other` rather than a null code, so "how often is it none of
    #: these" is countable and tells when a new reason has earned its own code;
    #: a null is indistinguishable from a migrated row or a client that sent
    #: nothing. Any explanation goes in `reason_text`, which stays optional.
    OTHER = "other"
    #: **A party deleted their account** (Mentee Settings PRD, 2026-10-19).
    #: Written by `DELETE /me` for each session it ends, never sent by a
    #: client: in no role's reason set, like `EXPIRED_NO_RESPONSE`.
    ACCOUNT_DELETED = "account_deleted"


class ActorType(StrEnum):
    """What kind of thing caused a session event.

    It pairs with a **nullable** ``actor_id``: null means no person acted, which
    is the honest record for an expiry job and is better than inventing a system
    user (package D6). The same reasoning already put a null ``granted_by`` on
    every migrated ``admin_users`` row.

    The type is not redundant against ``actor_id IS NULL``. ``SYSTEM`` and ``API``
    are both actor-less, and an admin acting through the console is a different
    fact from the same human acting as themselves — which is exactly the
    distinction an audit trail exists to keep.
    """

    USER = "user"
    ADMIN = "admin"
    SYSTEM = "system"
    API = "api"


class CreditSource(StrEnum):
    """Where a lot came from. One origin, one expiry — that is what a lot is.

    **Seven members: six with a producer and one historical** (decision 308).
    The canonical DDL declares seven; settled decision #21 names this exact enum
    as its cautionary example, because `credit_source` "contains `purchase`
    while payments are out of scope by decision #8". A vocabulary is not a wish
    list — a shipped member invites a writer, and the reason to defer `purchase`
    and `promotional` is that nothing writes one.

    `admin_grant` was deferred on that same argument at PR 1 and ships here,
    in the change that adds the endpoint writing it. That is #21 working rather
    than being set aside: the rule is *no member without a producer*, not *never
    add a member*.

    **`domain.credits.HISTORICAL_SOURCES` lost its producer to decision 308
    and stays**, because rows already carry it and a `CHECK` cannot drop a
    value a row holds. It is read, never written; a test pins that nothing
    writes one.

    Declared here rather than beside `domain/credits.py`'s rules because
    `test_every_domain_enum_is_registered_exactly_once` partitions *this
    module's* namespace against the two `infra` registries. A vocabulary defined
    elsewhere is registered-but-not-declared, and the assertion is two-way.
    """

    #: The starter. **Written only by the migration since decision 308**: a
    #: migrated user who finished onboarding with no legacy balance arrives with
    #: one, dying with the cutover month as that month's level-1 credit. Finishing
    #: onboarding through the API tops the month up as a `level_top_up` instead.
    #: Once per user (`uq_credit_lots_one_starter_per_user`).
    PROFILE_COMPLETED = "profile_completed"

    #: **Historical** (decision 308). The first qualifying invite's one-off
    #: bonus, until level 2 replaced it: an invite qualifying now tops the month
    #: up to the inviter's level as a `level_top_up`. Rows keep the name.
    REFERRAL_UNLOCK = "referral_unlock"

    #: The 1st's grant: each mentee's level, reset every month (decision 308).
    #: One per user per period (`uq_credit_lots_one_monthly_grant_per_period`).
    MONTHLY_FREE = "monthly_free"

    #: A mid-month rise in level, topping the month up to the new level:
    #: finishing onboarding, an invite qualifying, or the unlock (decision 308).
    #: Pays only what the period has not already granted, so a repeat pays
    #: nothing.
    LEVEL_TOP_UP = "level_top_up"

    #: A credit handed back because a mentor missed the session or called it off
    #: as unavailable. **A fresh lot, not a return to the original** — both
    #: triggers are settled after the session, so the lot that paid for it may
    #: already be dead, and returning a credit to a dead lot refunds nothing.
    REFUND = "refund"

    #: **A platform admin put it there.** Support's only way to make somebody
    #: whole — a session that broke in a way no refund path covers, a goodwill
    #: gesture, a correction after a bug.
    #:
    #: Deferred at PR 1 under settled decision #21 because nothing wrote one.
    #: This is the writer, so the member ships with it rather than before it.
    #:
    #: **It expires like every other grant**, at the month end, and sits
    #: outside the level allowance: support can always make somebody whole,
    #: even above their level (decision 308).
    ADMIN_GRANT = "admin_grant"

    #: What a user carried out of Bubble. Not `monthly_free`: the legacy renewal
    #: was a per-user scheduled workflow rather than a monthly grant — the dates
    #: land on thirteen different days of the month — so calling it monthly
    #: would assert a cadence the source never had.
    OPENING_BALANCE = "opening_balance"


class CreditReason(StrEnum):
    """Why a row moved a balance. Every entry in the ledger names one.

    **No `session_no_show_forfeit`**, which the canonical DDL carries. It reads
    as a transaction and is not one: the credit left the balance when the
    session was booked, and a mentee who does not turn up simply gets nothing
    back. The absence of a row is the whole record. A member for it would
    eventually be written by somebody reading the name as an instruction, and
    the balance would be debited twice for one session.
    """

    #: A lot was created and its quantity credited. Pairs with every source.
    GRANT = "grant"

    #: A session was booked. The only debit this phase writes.
    SESSION_BOOKED = "session_booked"

    #: A confirmed session was called off and the credit came back: always for
    #: a mentor's cancellation, and for a mentee's with enough notice (decision
    #: 229). The reason code plays no part.
    SESSION_CANCELLED_REFUND = "session_cancelled_refund"

    #: The mentor did not attend and the mentee did. The predicate reads
    #: `session_participants`, because `sessions.status` collapses both parties
    #: into one `no_show` and cannot say who missed.
    SESSION_NO_SHOW_REFUND = "session_no_show_refund"

    #: The session never happened and never will: the mentor declined, the
    #: mentee withdrew, or the request expired unanswered.
    #:
    #: **One member for three transitions, deliberately.** The other two refund
    #: reasons are separate because their *policy* differs — a cancellation
    #: refunds by who called it off and how late, a no-show by who missed it
    #: (decision 229). These three do
    #: not: a request that was never fulfilled always returns the credit,
    #: whoever ended it. Which of the three it was is recorded precisely by
    #: `session_events.reason_code`, and a second copy of that vocabulary here
    #: is what non-negotiable #8 calls a defect.
    REQUEST_UNFULFILLED = "request_unfulfilled"

    #: The sweep found a lot past its date. Written so a balance never drops
    #: without a row saying why — which is the whole of D8's argument.
    LOT_EXPIRED = "lot_expired"


class CreditState(StrEnum):
    """How a mentee's balance is doing, as a name rather than a colour.

    **The band, not the copy.** The card renders words and a colour; both belong
    to the front end, which knows the user's language and the design system.
    What the server owes is the *classification*, so that "low" means the same
    thing on every surface that shows it.

    **Registered in ``UNCONSTRAINED_ENUMS``, and it is not a waiting room
    entry.** No column holds this: a balance is a ``SUM`` over live lots and the
    band is derived from it at read time. Storing it would be a second
    representation of a number the ledger already answers — non-negotiable #8 —
    and it would go stale the instant a lot expired without anything writing.
    """

    #: At or above the mentee's credit level, and **open-ended at the top**. A
    #: refund or a support grant can push a balance past the level; a band
    #: written as `3..4` would leave five unclassified.
    ON_TRACK = "on_track"
    MODERATE = "moderate"
    LOW = "low"
    #: Zero. The card's call to action is dead here and the server refuses a
    #: booking — the two must agree, which is why this is a named state rather
    #: than the client testing `balance == 0` for itself.
    EXHAUSTED = "exhausted"


class ReviewReportReason(StrEnum):
    """Why the subject of a review is asking somebody to look at it.

    **The subject reports; an admin decides.** A mentor cannot remove a review
    they dislike — if they could, a rating would mean nothing and a mentee
    reading a five-star profile would be misled, which is the whole value of the
    system. So this vocabulary is a *request for adjudication*, never an action.

    Four members, each with a producer: the reporter picks one, and the admin
    queue reads it to decide what evidence the complaint needs. They are not
    interchangeable — "this is about a session I never had" is checkable against
    `session_id`, where "this is abusive" is a judgement.
    """

    #: The review states something untrue about what happened.
    FACTUALLY_INACCURATE = "factually_inaccurate"
    #: Personal abuse, slurs, or threats rather than an account of the session.
    ABUSIVE = "abusive"
    #: The review describes a session the subject did not have. Checkable
    #: against `reviews.session_id`, which is why it is its own member.
    NOT_THIS_SESSION = "not_this_session"
    #: Advertising, a link farm, or nothing to do with mentoring.
    SPAM = "spam"


class ReviewReportOutcome(StrEnum):
    """What an admin decided about a report.

    **Not derivable from a timestamp**, which is why this is a column rather
    than a `resolved_at` alone: "somebody looked" and "they agreed" are
    different facts, and the referral tables dropped their `status` column
    precisely because *there* the timestamps carried everything.
    """

    #: The complaint stands. The review is soft-deleted — `deleted_at` is set,
    #: which the profile's partial index already honours, so it leaves both the
    #: public list and the aggregate.
    UPHELD = "upheld"
    #: The review stays. Recorded rather than deleted, so a second report of the
    #: same review by the same person has a prior answer to point at.
    DISMISSED = "dismissed"


class FeaturedSource(StrEnum):
    """Who chose a week's featured mentor (settled decision #188).

    The rotation is the default and needs nobody; an admin may override a week.
    Read to tell the two apart in the admin schedule, and constrained because
    `chosen_by` must be present for exactly one of them.
    """

    AUTOMATIC = "automatic"
    ADMIN = "admin"


class AwardFunding(StrEnum):
    """How much of a scholarship or award was funded, as the holder says (#191).

    Self-reported, like everything else about an award. **Null means "not
    said"**, which is most rows: the legacy export carried no funding at all, and
    the programme catalogue's own `funding_type` is empty on every migrated row.
    The profile shows "fully funded" only where the holder said so.
    """

    FULL = "full"
    PARTIAL = "partial"


class CoverColor(StrEnum):
    """The design's twelve cover colours, **in the design's order** (#193).

    The order is part of the contract: a mentor who has not chosen one (`NULL`)
    gets an automatic colour the frontend picks by hashing their id over this
    list, so the published enum must list them exactly as the design does.
    """

    SKY = "sky"
    ICE = "ice"
    AQUA = "aqua"
    MINT = "mint"
    SAGE = "sage"
    LEMON = "lemon"
    SAND = "sand"
    PEACH = "peach"
    BLUSH = "blush"
    ROSE = "rose"
    LILAC = "lilac"
    MIST = "mist"


class CoverArt(StrEnum):
    """What is drawn over a cover colour (#193). `none` is the default."""

    NONE = "none"
    ICONS = "icons"
    PATTERN = "pattern"
    SINGLE = "single"


class SessionTypeIcon(StrEnum):
    """The icon a session type shows, from the design's set (#198).

    Material Symbols names, **in the design's order**. `NULL` on the column is
    the client's automatic pick (from the offering's first topic), so no member
    stands for "none".
    """

    VIDEO_CALL = "video_call"
    EDIT_DOCUMENT = "edit_document"
    FIND_IN_PAGE = "find_in_page"
    SCHOOL = "school"
    PAYMENTS = "payments"
    RECORD_VOICE_OVER = "record_voice_over"
    QUIZ = "quiz"
    BADGE = "badge"
    LIGHTBULB = "lightbulb"


class WritingAssistField(StrEnum):
    """The text a writing-assist request is about (Onboarding v5 B7, decision 266).

    **Both are `user_profiles.about_me`**, read from two sides: a mentee's bio
    and a mentor's. They are separate values because the daily limit is counted
    per field, and because each field has its own router task role and its own
    required profile. *Why I mentor* is not here: that field does not exist yet.
    """

    MENTEE_BIO = "mentee_bio"
    MENTOR_ABOUT = "mentor_about"


class WritingAssistMode(StrEnum):
    """What the writing assistant is asked to do (decision 267): write a bio
    from the caller's saved profile facts, or rewrite text the caller sends."""

    DRAFT = "draft"
    IMPROVE = "improve"


class LinkPlatform(StrEnum):
    """Where a `user_links` row points (Mentor Settings PRD, decision 275).

    One link per platform, except `website`, of which a user may hold up to
    three. **LinkedIn is not here**: it stays `user_profiles.social_linkedin`,
    because the mentor application and onboarding read it.
    Each platform's link rule is `domain.social_links`.
    """

    X = "x"
    YOUTUBE = "youtube"
    INSTAGRAM = "instagram"
    FACEBOOK = "facebook"
    TIKTOK = "tiktok"
    WEBSITE = "website"


class LinkKind(StrEnum):
    """What a `user_links` row is. Only social links exist; a custom link (a
    titled URL of the user's own) joins when something writes one (#21)."""

    SOCIAL = "social"


class MissedReason(StrEnum):
    """Why a party says they missed a session (Session Join PRD, founder
    decisions 2026-10-21). Internal: only admins read it, never the other party.
    ``other`` is the hatch, with the optional note saying what."""

    FORGOT = "forgot"
    TECHNICAL = "technical"
    EMERGENCY = "emergency"
    WRONG_TIME_ZONE = "wrong_time_zone"
    OTHER = "other"


class PauseReason(StrEnum):
    """Why a mentor paused themselves (decision 390). Internal: only admins read
    it. Optional on the pause, and ``other`` is the hatch, with the optional note
    saying what, as `MissedReason` does."""

    WORK_OR_STUDY = "work_or_study"
    TRAVEL_OR_TIME_OFF = "travel_or_time_off"
    TOO_MANY_REQUESTS = "too_many_requests"
    TOO_FEW_REQUESTS = "too_few_requests"
    TAKING_A_BREAK = "taking_a_break"
    OTHER = "other"


class ConversationStatus(StrEnum):
    """Whether a chat is open (ADR 0010). Every chat v1 creates is ``accepted``.

    ``pending`` is kept for message requests to a mentor nobody has booked
    (founder, 2026-10-26: later), and the legacy import writes it for a
    ``messageRequestAccept`` that never said yes. v1 reads no status: who may
    read a chat is the M0 connection alone. The package's ``declined`` and
    ``blocked`` have no producer, so they are not here (#21).
    """

    PENDING = "pending"
    ACCEPTED = "accepted"


class MessageType(StrEnum):
    """What a message carries: text alone, or a file (with or without text)."""

    TEXT = "text"
    ATTACHMENT = "attachment"


class AttachmentScanStatus(StrEnum):
    """Whether a message file was virus-scanned. v1 does not scan (founder,
    2026-10-26: the scan is planned), so every file is ``skipped``. The scan's
    own values arrive with the scan, as a CHECK swap."""

    SKIPPED = "skipped"


class NotificationPreferenceType(StrEnum):
    """What a person may switch an email on or off for, keyed in
    ``notification_channel_preferences`` (the package's shape, Messages PRD).

    Only what has a switch: the unread message emails (M2). The session-window
    email (M3) is always on, so it has no member (#21).
    """

    UNREAD_MESSAGES = "unread_messages"


class PreviewEndReason(StrEnum):
    """Why an admin's preview session ended (decision 309).

    ``exit`` the admin left it (or started another, which ends this one);
    ``idle`` its idle limit passed with no request; ``max_length`` its length
    limit passed since it started; ``sign_out`` the admin's sign-in ended, or
    the request came from another one. The limits are ``domain.preview``'s.
    """

    EXIT = "exit"
    IDLE = "idle"
    MAX_LENGTH = "max_length"
    SIGN_OUT = "sign_out"


class PreviewEventKind(StrEnum):
    """What one row of the preview log records (decision 309).

    Each kind carries its own detail columns, and only those: a ``page_view``
    its path, a ``blocked_write`` the method and route, a ``reveal`` what was
    revealed and why, an ``end`` its reason.
    """

    START = "start"
    SWITCH = "switch"
    PAGE_VIEW = "page_view"
    BLOCKED_WRITE = "blocked_write"
    REVEAL = "reveal"
    END = "end"


class PreviewRevealField(StrEnum):
    """What an admin may reveal in a preview: today the messages alone."""

    MESSAGES = "messages"


class EmailLine(StrEnum):
    """A line of a shared email an admin may reword (PRD 28, decision 318):
    every `domain.email_lines.EmailLines` field but the link."""

    SUBJECT = "subject"
    HEADING = "heading"
    BUTTON = "button"


class EmailEditAction(StrEnum):
    """What one row of the email edit history records (PRD 28): a new wording,
    a return to the default, or "Keep my edit" after the default changed."""

    EDIT = "edit"
    RESET = "reset"
    KEEP_EDIT = "keep_edit"


# --------------------------------------------------------------------------
# Where an account and a booking came from (PRD 30, decision 329);
# coerced from what a visitor sends in `domain.attribution`.
# --------------------------------------------------------------------------


class SignupSource(StrEnum):
    """How an account arrived (`users.signup_source`)."""

    INVITE = "invite"
    CAMPAIGN = "campaign"
    REFERRAL_SITE = "referral_site"
    DIRECT = "direct"
    #: Carried over from the old platform: the migration's and the loader's.
    MIGRATED = "migrated"


class SignupChannel(StrEnum):
    """Which channel a campaign came through (`users.signup_channel`)."""

    LINKEDIN = "linkedin"
    GOOGLE = "google"
    WHATSAPP = "whatsapp"
    INSTAGRAM = "instagram"
    NEWSLETTER = "newsletter"
    OTHER = "other"


class AuthMethod(StrEnum):
    """How an account signs in (`users.auth_method`)."""

    EMAIL_CODE = "email_code"
    GOOGLE_OAUTH = "google_oauth"


class ProfileViewSource(StrEnum):
    """Where a mentor profile view came from (`mentor_profile_viewed.source`,
    PRD 30); any other value the client sends is read as `other`."""

    EXPLORE = "explore"
    HOME = "home"
    BOOKINGS = "bookings"
    MESSAGES = "messages"
    SIMILAR_MENTORS = "similar_mentors"
    INVITE_LINK = "invite_link"
    DIRECT = "direct"
    OTHER = "other"


class FunnelLayer(StrEnum):
    """Which row of an analytics funnel a step is drawn in (decision 338):
    the path itself, or the outcomes beside it."""

    PRIMARY = "primary"
    SECONDARY = "secondary"


class FunnelFigureUnit(StrEnum):
    """What a figure beside an analytics funnel is counted in (decision 338)."""

    DAYS = "days"
    PERCENT = "percent"


class ConsentMethod(StrEnum):
    """How an analytics-consent answer was given (decision 345).

    ``close`` is the banner's X (essential only), kept apart from a chosen
    ``decline``; ``settings`` is the Settings switch. Which answer each may
    carry is `domain.attribution.method_fits`.
    """

    ACCEPT = "accept"
    DECLINE = "decline"
    CLOSE = "close"
    SETTINGS = "settings"


class EntryPoint(StrEnum):
    """Where in the app a booking began (`sessions.entry_point`).

    No `messages`: whether the chat menu books is open (PRD 30 Q5). Widening
    the `CHECK` later is one constraint swap.
    """

    MENTOR_PROFILE = "mentor_profile"
    EXPLORE = "explore"
    HOME = "home"
    ONBOARDING_GUEST = "onboarding_guest"
    REBOOK_AFTER_REVIEW = "rebook_after_review"


class LinkVia(StrEnum):
    """Which of our own surfaces a visitor's profile link came from: the
    ``?via=`` the front end appends to a link it copies or shares (decision
    346). Anything else a link carries is not ours to record."""

    COPY = "copy"
    SHARE = "share"
    INVITE = "invite"


class ShareMethod(StrEnum):
    """How a profile link was shared (decision 346): copied to the clipboard,
    or through the device's own share sheet."""

    COPY = "copy"
    NATIVE = "native"


class ThankYouInviteStatus(StrEnum):
    """Where one mentee's thank-you video invite stands (decision 372).

    ``invited`` the link is out; ``uploaded`` the host reports the clip ready;
    ``approved`` / ``rejected`` marketing reviewed it, and only an approved clip
    ever reaches a mentor; ``withdrawn`` the mentee asked for it to be removed
    and the clip was deleted from the host.
    """

    INVITED = "invited"
    UPLOADED = "uploaded"
    APPROVED = "approved"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


class UploadRefusal(StrEnum):
    """Why a mentee's last thank-you upload was refused (decision 372), for the
    invite page to say so: ``too_long`` past the clip limit and its slack;
    ``failed`` the host could not process it. Either clip is deleted at the host."""

    TOO_LONG = "too_long"
    FAILED = "failed"


class VideoProvider(StrEnum):
    """Which host a thank-you clip's ``video_*`` ids belong to (decision 372), so
    a later move to another host needs no rename and old and new clips can sit
    side by side."""

    MUX = "mux"


class WrapKind(StrEnum):
    """What a year-end wrap edition is (decision 379): ``mentor_letter`` one
    letter per mentor; ``platform`` the platform's own year, one page for all."""

    MENTOR_LETTER = "mentor_letter"
    PLATFORM = "platform"


class WrapStatus(StrEnum):
    """Where a wrap edition stands (decision 379). ``draft`` the team is setting
    it up; ``preview`` only an admin previewing a member sees it; ``live`` its
    audience sees it; ``archived`` still readable to its audience, no longer
    promoted."""

    DRAFT = "draft"
    PREVIEW = "preview"
    LIVE = "live"
    ARCHIVED = "archived"


class WrapAudience(StrEnum):
    """Who a wrap edition is for (decision 379): ``held_session`` mentors with a
    held session in the edition's window; ``approved_mentor`` every user with an
    approved mentor profile."""

    HELD_SESSION = "held_session"
    APPROVED_MENTOR = "approved_mentor"


class CallOutcome(StrEnum):
    """What the embedded call page reports (decision 393): ``joined`` once per
    frame that got into the room, ``join_error`` and ``load_failed`` for a
    failure before that, with a :class:`CallProblem`, and ``left`` for leaving,
    a mid-call drop included."""

    JOINED = "joined"
    JOIN_ERROR = "join_error"
    LOAD_FAILED = "load_failed"
    LEFT = "left"


class CallProblem(StrEnum):
    """Why a call did not open, as the call page classifies Daily's errors
    (decision 393, the frontend's closed list). Which of them count as entry
    trouble is `domain.attendance.COUNTED_CALL_PROBLEMS`."""

    CAM_BLOCKED_SITE = "cam_blocked_site"
    CAM_BLOCKED_OS = "cam_blocked_os"
    CAM_IN_USE = "cam_in_use"
    CAM_NOT_FOUND = "cam_not_found"
    BROWSER_UNSUPPORTED = "browser_unsupported"
    LOAD_FAILED = "load_failed"
    JOIN_ERROR = "join_error"
    CLOSED = "closed"


class MarketingChoice(StrEnum):
    """A person's last marketing email choice in Emailit (decision 382):
    ``unsubscribed`` stopped all marketing; ``resubscribed`` asked for it back."""

    UNSUBSCRIBED = "unsubscribed"
    RESUBSCRIBED = "resubscribed"


class SiteRequestKind(StrEnum):
    """Which form on the public site a request came from (PRD 36)."""

    PARTNER = "partner"
    NOMINATION = "nomination"
    PAID_INTEREST = "paid_interest"
