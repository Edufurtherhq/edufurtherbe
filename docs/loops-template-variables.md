# Email template variables — discovery, resolution, and the names

**Status: a plan, not a description.** Nothing sends these yet. Today every
message goes out with `dataVariables` almost empty — `session_booked` sends `{}`
— so a configured deployment would deliver real emails with every merge field
blank. No error, no failed row, just a bad email. That is the gap this closes.

**The template declares what it needs; the code supplies it.** Loops publishes
each template's merge fields, so the list of required variables is not duplicated
in this repository at all. What lives here is one **resolver per variable name**
— how to compute `sessionDate` from a session, once, for every template that
asks for it.

---

## Why this shape

The obvious alternative is a field list per template: "Session Confirmation needs
these eight." It works, and it costs a code change every time a template gains a
field — which is exactly the deploy-free flexibility this project wanted.

Counting decides it. Nine templates × ~10 fields is ninety slots, but only about
**twenty distinct names**, because `sessionDate` appears in nearly every one. A
registry keyed by name is a quarter of the work and shares by construction: a
tenth template that uses existing names needs no code at all.

**It also makes renaming Loops optional.** `sessiondate` and `sessionDate` can be
two aliases onto one resolver, so the old and new generations of template both
work untouched. Renaming becomes housekeeping to do at leisure rather than a
nine-template editing pass blocking the first send.

---

## The three pieces

### 1. Discovery — what does this template want?

Loops offers **two** endpoints and both return `dataVariables` — *"Data variable
names used by the published email."*

| | use |
|---|---|
| `GET /v1/transactional-emails` | prime and refresh the whole cache in one call |
| `GET /v1/transactional-emails/{transactionalId}` | a single template, on a cache miss |

**Both, not one.** Bulk prime plus point lookup on miss is the ordinary shape for
a cache like this, and here the single endpoint earns its place specifically: the
likeliest cause of a name the cache has never seen is a template published
seconds ago, and fetching *that one template* is the precise answer. Refetching
all of them to learn one thing is the crude version.

Three things the implementation must get right:

- **Follow `nextCursor` on the list.** `perPage` maxes at 50 and the response is
  cursor-paginated. Nine templates fit one page today, so an implementation that
  reads page one and stops works perfectly now and silently drops templates the
  day you pass fifty. That is a bug that ships green.
- **Cache it.** Templates change rarely and messages send often; a fetch per send
  puts a Loops round trip on the send path for no new information.
- **Empty means refuse, never "needs nothing".** `dataVariables` is empty for
  *unpublished* templates. Treating that as "this template requires nothing"
  sends a blank email — the exact bug being fixed, wearing a convincing disguise.
  This is also why a cache miss must not be silently treated as "no variables".

**Discovery is a port**, with a Loops adapter and a static one, following `_rooms`
and `_calendar`. That buys three things: tests need no network, the static
adapter is a working fallback when Loops is slow, and a deployment can start
static and switch without a code change.

### 2. Resolution — what is the value?

A flat registry: **name → how to compute it** from the message context. The
context is the session, both parties, the recipient, and the settings — never a
database session, so resolvers stay pure and testable.

Discovery says *that* a template wants `sessionTopic`. It cannot say *how* to
produce one; that is what a resolver is, and it is the part that must live in
code.

### 3. The assertion — the whole point

**Every declared variable resolves, or the send fails naming the variable.**

Without this the feature is decoration. Loops accepts a missing key and renders
blank, so an unknown or unresolved name is invisible: a delivered email that
reads "Hi , your session on ". The assertion converts that into a `failed`
outbox row with a reason, which is what the outbox exists for.

Failing loudly is the deliberate trade. This design hands whoever edits Loops
control over what a message requires — that is the flexibility — and the cost is
that a template edit can break sends. Breaking visibly is the acceptable version
of that cost.

---

## The resolvers

### Core — available to every session message

| name | value |
|---|---|
| `recipientName` | the person this copy is addressed to |
| `mentorName` | always the mentor |
| `menteeName` | always the mentee |
| `sessionDate` | the date, in the **recipient's** timezone |
| `sessionTime` | the time, in the **recipient's** timezone |
| `sessionTimezone` | the zone those two are rendered in, as its code at the session's moment: `WAT`, `EDT`; an offset such as `+04` where the zone has no common code |
| `sessionTopic` | what the session is about |
| `sessionDetail` | what the mentee wants to discuss |
| `location` | the venue **label** — "Google Meet", "EduFurther video". Never a URL |
| `sessionUrl` | the EduFurther **session page**. Never the meeting link |
| `dashboardUrl` | the recipient's dashboard |
| `adminMentorsUrl` | the admin app's Mentors page (`/admin/mentors` on the app's origin), where a new application is reviewed |
| `reviewUrl` | the admin app's page for one thank-you clip (`/admin/thank-you-videos/{id}` on the app's origin) |
| `clipLength` | a thank-you clip's length as a player shows it, `1:42`; empty when the host gave none |
| `wrapUrl` | the Platform wrap invitation's link: the path `wrap_edition.py invite --path` queued, on the app's origin |
| `wrapSessions`, `wrapMentees`, `wrapMentors` | the Platform wrap's sessions held, distinct mentees and letter mentors, as `1,240`, counted when the invitations were queued |
| `letterUrl` | the "your letter is ready" email's link to the members-only letter: the path `wrap_edition.py invite --path` queued for a letter edition (`/dashboard?wrap=2026`), on the app's origin; a signed-out mentor logs in and comes back |

**Resolved per recipient, not per message.** `sessionDate` differs between a
mentor in Lagos and a mentee in Toronto. The outbox already stores one row per
recipient, which is what makes this possible.

Every `…Url` link above carries `utm_source=email&utm_medium=notification&utm_campaign=<emailType>` (decision 336), so a visit from an email is attributed to it. Templates use the variable as it is; never add tags by hand.

**`sessionTimezone` is not optional.** The standing rule here is that instants go
out as UTC and are never rendered server-side, because a cross-timezone session
has no single local time. Email forces the exception — it cannot render
client-side — so the zone must travel with the rendered time or the reader cannot
know which one they are reading.

### Message-specific

| name | for | value |
|---|---|---|
| `hours` | request, request reminder | hours left to answer, from `respond_by` |
| `intervalTime` | reminder | how far ahead this reminder is. For `session_reminder` it completes "is happening {intervaltime}": `Tomorrow`, `in 1 Hour` or `in 30 Minutes` (#385, the legacy wording; set in `SESSION_REMINDERS`) |
| `reasonTitle` | declined, withdrawn | the coded reason, in words |
| `reasonMessage` | declined, withdrawn, cancelled | what the person wrote |
| `cancelInitiator` | cancelled | which party called it off |
| `feedbackUrl` | feedback | where to leave it |
| `suggestedDate` | time suggested, its reminder | the offered time's date, in the mentee's zone |
| `suggestedTime` | time suggested, its reminder | the offered time on a 12-hour clock (`3:00 PM`) in the mentee's zone |
| `suggestedTimezone` | time suggested, its reminder | the offered time's zone code, which can differ from `sessionTimezone` across a clock change |
| `holdUntilTime` | time suggested, its reminder | when the hold lapses, `3:00 PM` style, in the mentee's zone |
| `suggestedAfter` | time suggested | `declined` or `cancelled` — what happened to the original |

A resolver asked for something the message has no basis for — `hours` on a
cancellation — fails rather than returning empty. A template asking for it is a
template pointed at the wrong message, and that should be loud.

### Aliases

Registered so the current templates work **without being edited**:

| existing name | resolves as |
|---|---|
| `name` | `recipientName` |
| `attendee` | the other party's name |
| `sessiondate` | `sessionDate` |
| `sessiontime` | `sessionTime` |
| `topic` | `sessionTopic` |
| `topicDiscuss`, `discuss` | `sessionDetail` |
| `sessionlink`, `webUrl` | `sessionUrl` |
| `dashlink` | `dashboardUrl` |
| `cancelmessage` | `reasonMessage` |
| `cancelinitiator` | `cancelInitiator` |
| `intervaltime` | `intervalTime` |
| `sessTopic` | `sessionTopic` |
| `fName` | the recipient's first name |
| `bookLink` | the Explore page |
| `reviewBy` | `menteeName` (the review's author) |
| `reviewFor` | `mentorName` (who the review is about) |
| `reviewLink` | `sessionUrl` (where the review lives) |
| `feedbacklink` | `feedbackUrl` |

`attendee` is the one alias that is **not** a rename. It is recipient-relative —
"the other person" — where everything else is absolute. It resolves correctly,
but a template using it cannot be read without knowing who received the copy,
which is why the canonical set has no equivalent and why new templates should use
`mentorName` / `menteeName`.

---

## `sessionUrl` is the session page, never the meeting link

Written down because it is the thing somebody will later "fix" wrongly.

Meeting links are deliberately not shared ahead of time — partly so nobody joins
early, partly so a Join press is something the platform can record. An email
carrying the Daily or Meet URL hands it out days in advance and undoes both.

`sessionUrl` points at the EduFurther session page. The **Join button appears
there five minutes before the start** — `JOIN_OPENS` in `domain/attendance.py`,
matching the legacy application — and the API already publishes `join_opens_at`
so a client reveals it without computing anything.

---

## Configuration

`APP_BASE_URL` is a **new setting** and is not `PUBLIC_BASE_URL`. That one is this
service's own origin, used for Google's redirect and QStash's callback; an email
link built from it would send mentors to the API. `http://localhost:3000` for
now, changed by configuration rather than deploy.

The route shapes behind `sessionUrl` and `dashboardUrl` are undecided and live as
constants in one place, so settling them is a one-file change.

---

## Shared templates (decision 317)

**Several emails may use one Loops template.** Each email keeps its own rules
(who hears it, when, which switch governs it); in `EMAIL_TEMPLATES` the members
of a group simply map to the same id, and the template shows the right
sections with a **conditional section on a data variable** (Loops: *Sections*,
"Show if"). The groups are `TEMPLATE_GROUPS` in `domain/email_lines.py`:

| template | emails |
|---|---|
| session_confirmed | `session_booked` (both: by `recipientRole`), `request_accepted` |
| request_awaiting | `session_requested`, `mentor_response_reminder`, `mentee_request_reminder` |
| request_closed | `request_declined`, `request_withdrawn` |
| session_reminders | `session_reminder`, `session_last_reminder` |
| suggested_time | `session_time_suggested`, `session_suggestion_reminder` |
| credits | `credits_granted`, `credits_renewed`, `credits_expiring` |
| mentor_status | `mentor_approved`, `mentor_declined`, `mentor_paused_by_admin` |
| messages | `message_unread_few`, `message_unread_many`, `message_in_session_window` |

**Values arrive HTML-escaped** (decision 355): Loops does not escape data
variables in the body, so the backend escapes `&`, `<`, `>` and `"` in every
variable it sends (`loops_data_variables`), keeping line breaks. The one
exception is `emailSubject`, sent as typed because Loops escapes the subject
and preview text itself. So put `{emailSubject}` only in the Subject field,
and a template should not put a person's text in an `href`. A variable also
used in the body (e.g. `emailHeading` as the preview text) is escaped
everywhere, so an `&` in it (a name, or an admin's heading such as "Q&A")
shows as `&amp;` in the inbox preview. Giving the preview text its own
variable would end that; it needs a template change in Loops.

**What a shared template may ask for**, beyond the names below:

| name | value |
|---|---|
| `emailType` | which email this is: the member's name, e.g. `credits_renewed`. Condition sections on it |
| `recipientRole` | `mentor` or `mentee`: the recipient's side of the session (or a mentor's own profile); empty otherwise |
| `emailSubject` | the subject. Put `{emailSubject}` in the template's Subject field: Loops cannot condition a subject |
| `emailHeading` | the heading |
| `buttonLabel`, `buttonUrl` | the button's words and where it goes |

**The lines are written by the backend** (`LINES` in `domain/email_lines.py`),
per email and, where it differs, per `recipientRole` or per case (the unread
email's one message / two from one person / two from two people). A line may
name any variable as `{mentorName}`, filled as the template's own are.

**Rules a shared template relies on:**
- **Loops treats an empty value as a missing one**, and refuses the send
  ("Missing required data variable(s)") unless the variable has a fallback. So
  every variable of a shared template has an **empty fallback** in Loops (the
  email's *Data variables* settings, or `dataVariablesFallbacks` through the
  API). The backend is the gatekeeper: a value that must not be empty refuses
  before the send, so Loops' own check would only reject the values that may
  be (another email's value, a message nobody wrote, an empty card). Found
  with a real send, 2026-11-09; previews do not enforce it.
- A section has **one** condition (no AND/OR). To show one for two of three
  emails, use "`emailType` does not equal" the third.
- **A shared template shows `{emailSubject}`, `{emailHeading}` or
  `{buttonLabel}`**: that is what marks it shared. Loops lists only the
  variables a template *shows*, so `emailType` and `recipientRole`, which
  only pick sections, are sent with every shared template whether or not
  Loops lists them.
- In a shared template, a variable only some emails of a group carry
  (`OWNED_BY` in `domain/email_lines.py`, e.g. `unreadCount`, `creditCount`,
  `intervalTime`) is **empty** for the others in that group, so keep it inside
  a section only they show. In a template one email uses alone, or for an email
  outside the group, it still fails by name, and the backend's own lines never
  name a variable their email does not carry.
- A template used by one email only keeps its own subject in Loops and needs
  none of these.

The templates already sending keep working unchanged: they declare none of the
new names. A group moves to its shared template when its id is pasted for every
member at once.

**Admins reword the lines** (decision 318, PRD 28): an override replaces a
default line until it is saved back to its default. The admin app lists every
email from `domain/email_registry.py` (decision 319), and a line may name only
the `VALUES` its email carries (`values_for`), checked on save by `check_line`.
At send time the override wins over the default for that variant and line;
in these three lines alone an empty value says its fallback (logged
`email_line_fallback`), and an override that cannot fill sends the default
(logged `email_line_override_failed`). Decision 320.

---

## Template registry

**The one reference for which Loops template each email uses.** Every
`Notification` member has exactly one row, and `tests/unit/test_template_registry.py`
fails when a member is missing, so code and this table cannot drift. Ids are the
Railway mapping, the same in `development` and `production`, as of 2026-11-10,
when every email got an `App:` template (8 shared and 7 single); ids are not
secret. Variables are
what the live template declared when read from Loops on 2026-11-10, after the
`App:` templates moved to the "EduFurther 2026" theme (the old "main start"
theme and every pre-`App:` template are unchanged); the backend reads them
again from Loops at send time, so this column is a record, not a contract.

**Seven rows are on Emailit since 2026-12-02** (decision 375): every credit
email, the three message emails and the new mentor application. Their ids carry
the `emailit:` prefix, their variables are the Loops twin's names (read from
the Emailit template's placeholders at send time), and the Loops `App:
Credits`, `App: Messages` and `App: New mentor application` templates are no
longer mapped.

| member | Loops template | id | receives it | variables |
|---|---|---|---|---|
| `session_booked` | App: Session confirmed | `cmw9tssbg01t20j028kz2wkl4` | both | `attendee`, `buttonLabel`, `buttonUrl`, `emailHeading`, `answeredQuestions`, `emailSubject`, `location`, `menteeName`, `mentorName`, `recipientFirstName`, `sessionDate`, `sessionDetail`, `sessionTime`, `sessionTimezone`, `sessionTopic` |
| `session_requested` | App: Request awaiting an answer | `cmw9t5xib012p0jx7a3hmthex` | mentor | `answeredQuestions`, `buttonLabel`, `buttonUrl`, `emailHeading`, `emailSubject`, `hours`, `location`, `menteeName`, `recipientFirstName`, `reminderMessage`, `sessionDate`, `sessionDetail`, `sessionTime`, `sessionTimezone`, `sessionTopic` |
| `request_accepted` | App: Session confirmed | `cmw9tssbg01t20j028kz2wkl4` | mentee | as `session_booked` |
| `request_declined` | App: Request ended | `cmw9tu8od01w00j0unlhvxzt1` | mentee | `buttonLabel`, `buttonUrl`, `emailHeading`, `emailSubject`, `menteeName`, `mentorName`, `reasonMessage`, `reasonTitle`, `recipientFirstName`, `sessionDate`, `sessionTime`, `sessionTimezone`, `sessionTopic` |
| `request_withdrawn` | App: Request ended | `cmw9tu8od01w00j0unlhvxzt1` | mentor | as `request_declined` |
| `session_cancelled` | App: Session canceled | `cmwasg6h600ok0jwr274zn3pr` | the other party | `cancelInitiator`, `dashboardUrl`, `reasonMessage`, `reasonTitle`, `recipientFirstName`, `sessionDate`, `sessionTime`, `sessionTimezone`, `sessionTopic` |
| `request_expired` | App: Request expired | `cmw9un3sx030c0jyo2stnkl1w` | both | `attendee`, `dashboardUrl`, `recipientFirstName`, `sessionDate`, `sessionTime`, `sessionTimezone`, `sessionTopic` |
| `mentor_approved` | App: Mentor status | `cmw9sm2jj00bh0jx9f2vzhle3` | the mentor | `buttonLabel`, `buttonUrl`, `declineReason`, `emailHeading`, `emailSubject`, `recipientFirstName` |
| `calendar_disconnected` | App: Calendar disconnected | `cmw9un43803310jyhz2fbuswx` | the mentor whose calendar it is | `calendarUrl`, `recipientFirstName` |
| `session_reminder` | App: Session reminders | `cmw9tvg2n01xv0j0unltcedbe` | both | `attendee`, `buttonLabel`, `buttonUrl`, `emailHeading`, `emailSubject`, `location`, `recipientFirstName`, `sessionDate`, `sessionTime`, `sessionTimezone`, `sessionTopic` |
| `session_last_reminder` | App: Session reminders | `cmw9tvg2n01xv0j0unltcedbe` | both | as `session_reminder` |
| `review_requested` | App: Review requested | `cmwasg7ig00nm0j1t5n98vs6x` | mentee | `mentorName`, `recipientFirstName`, `sessionDate`, `sessionTopic`, `sessionUrl` |
| `review_received` | App: Review received | `cmwasg80g00qh0j0k9fgsc884` | mentor | `menteeName`, `recipientFirstName`, `sessionDate`, `sessionTopic`, `sessionUrl` |
| `credits_granted` | Emailit: Credits granted | `emailit:tem_4MwPFeNpiX7O8cGmc6NQGRtMN5y` | the user | `buttonLabel`, `buttonUrl`, `creditCount`, `emailHeading`, `emailSubject`, `intervalTime`, `recipientFirstName` |
| `credits_renewed` | Emailit: Credits renewed | `emailit:tem_4MwMnyCGcJhemzdIyZhOSJcXVzJ` | the user | as `credits_granted` |
| `credits_expiring` | Emailit: Credits expiring | `emailit:tem_4MwMo5zKeWy0sTJ4rOZToBzXFtQ` | the user | as `credits_granted` |
| `mentor_application_received` | Emailit: New mentor application | `emailit:tem_4MwMoDmOgkEMxwyr5PJajlORzDe` | admins who can decide it, never the applicant | `adminMentorsUrl`, `mentorName`, `recipientFirstName` |
| `thank_you_video_received` | Emailit: Thank-you video received | `emailit:tem_4MwUzAAyjkRKx3Tr1uvDl8yYj7c` | the admins `THANK_YOU_REVIEW_EMAILS` names | `clipLength`, `menteeName`, `mentorName`, `reviewUrl` |
| `site_request_received` | Emailit: Site form received | `emailit:tem_4OCSv6L49CbSIGOb0sONjNTDYa7` | the team: `PARTNERSHIPS_INBOX` for a partner form, `NOMINATIONS_INBOX` for a nomination, `SUPPORT_INBOX` for paid interest | `requestDetails`, `requestTitle` |
| `mentor_declined` | App: Mentor status | `cmw9sm2jj00bh0jx9f2vzhle3` | the applicant | as `mentor_approved` |
| `mentor_paused_by_admin` | App: Mentor status | `cmw9sm2jj00bh0jx9f2vzhle3` | the paused mentor | as `mentor_approved` |
| `mentor_response_reminder` | App: Request awaiting an answer | `cmw9t5xib012p0jx7a3hmthex` | mentor | as `session_requested` |
| `mentor_return_reminder` | App: Return reminder | `cmwasg71800m80j0bq0mactem` | the paused mentor | `calendarUrl`, `daysPaused`, `recipientFirstName`, `returnOn` |
| `session_time_suggested` | App: Suggested time | `cmw9snfwr00b60j1l5gbgmsku` | mentee | `buttonLabel`, `buttonUrl`, `emailHeading`, `emailSubject`, `holdUntilTime`, `mentorName`, `reasonMessage`, `recipientFirstName`, `sessionDate`, `sessionTime`, `suggestedDate`, `suggestedTime`, `suggestedTimezone` |
| `session_suggestion_reminder` | App: Suggested time | `cmw9snfwr00b60j1l5gbgmsku` | mentee | as `session_time_suggested` |
| `mentee_request_reminder` | App: Request awaiting an answer | `cmw9t5xib012p0jx7a3hmthex` | mentor | as `session_requested` |
| `message_unread_few` | Emailit: Messages | `emailit:tem_4MwMs7JPnNPPhmrjLBDlDMBjJ7A` | the person the messages were sent to | `buttonLabel`, `buttonUrl`, `emailHeading`, `emailSubject`, `message1FileName`, `message1Name`, `message1Text`, `message1Time`, `message2FileName`, `message2Name`, `message2Text`, `message2Time`, `otherSenders`, `sender1Count`, `sender1Name`, `sender2Count`, `sender2Name`, `sender3Count`, `sender3Name`, `sender4Count`, `sender4Name`, `sender5Count`, `sender5Name`, `sessionDate`, `sessionDuration`, `sessionName`, `sessionTime`, `sessionTimezone`, `settingsUrl` |
| `message_unread_many` | Emailit: Messages | `emailit:tem_4MwMs7JPnNPPhmrjLBDlDMBjJ7A` | the person the messages were sent to | as `message_unread_few` |
| `message_in_session_window` | Emailit: Messages | `emailit:tem_4MwMs7JPnNPPhmrjLBDlDMBjJ7A` | the person the message was sent to | as `message_unread_few` |
| `wrap_platform_invite` | Emailit: Platform wrap invitation | NEEDED | an approved mentor who has not unsubscribed | `recipientFirstName`, `wrapMentees`, `wrapMentors`, `wrapSessions`, `wrapUrl` |
| `wrap_platform_reminder` | Emailit: Platform wrap reminder | NEEDED | as `wrap_platform_invite` | as `wrap_platform_invite` |
| `wrap_letter_ready` | Emailit: Mentor wrap letter ready (alias `wrap-2026-letter-ready`) | `emailit:tem_4NOLxDfFSAY2qizQo5BOoNEfJqY` | each mentor whose letter shows this year: not excluded, with words that fill, not unsubscribed | `letterUrl`, `recipientFirstName` |

**`teamNote` (decision 350)** is the team's optional note on an admin decision,
plain text (escaped on the way out, decision 355), empty when none was left. App: Mentor status may ask for it on all
three of its emails: the approved and declined emails carry the admin's note
(the decline's also stays in `declineReason`), and the admin's pause has none.
Add it to the template only once the backend that fills it is deployed:
before that, a template asking for `teamNote` refuses every send.

**A member with no id in `EMAIL_TEMPLATES` fails at the drain** (`template_for()` raises). Every member has one on dev since 2026-11-09; a new member, or an environment missing one, behaves as follows:
- **Re-checked at send time** (the members of `STILL_DUE` in `infra/db/outbox.py`): the row stays `pending` with **no attempt counted** until an id is mapped. It's dropped as `skipped` once it stops being true, so it never goes out late.
- **Everything else:** each sweep counts an attempt, and after 5 (about five hours) the row stays `failed` with the error. Map the id before the feature that sends it goes live.

### Paste-ready

Every mapped id, as one value. The `emailit:` ones send through Emailit
(decision 375) and need `EMAILIT_API_KEY`; `mentor_application_received` also
needs `EMAIL_BCC={"mentor_application_received":"mentorteam@edufurther.org"}`
to keep the mentor team's copy. `EMAIL_TEMPLATES` **replaces the whole map**:
there is no merge, so adding a message means re-stating them all.

```
EMAIL_TEMPLATES={"calendar_disconnected":"cmw9un43803310jyhz2fbuswx","credits_expiring":"emailit:tem_4MwMo5zKeWy0sTJ4rOZToBzXFtQ","credits_granted":"emailit:tem_4MwPFeNpiX7O8cGmc6NQGRtMN5y","credits_renewed":"emailit:tem_4MwMnyCGcJhemzdIyZhOSJcXVzJ","mentee_request_reminder":"cmw9t5xib012p0jx7a3hmthex","mentor_application_received":"emailit:tem_4MwMoDmOgkEMxwyr5PJajlORzDe","mentor_approved":"cmw9sm2jj00bh0jx9f2vzhle3","mentor_declined":"cmw9sm2jj00bh0jx9f2vzhle3","mentor_paused_by_admin":"cmw9sm2jj00bh0jx9f2vzhle3","mentor_response_reminder":"cmw9t5xib012p0jx7a3hmthex","mentor_return_reminder":"cmwasg71800m80j0bq0mactem","message_in_session_window":"emailit:tem_4MwMs7JPnNPPhmrjLBDlDMBjJ7A","message_unread_few":"emailit:tem_4MwMs7JPnNPPhmrjLBDlDMBjJ7A","message_unread_many":"emailit:tem_4MwMs7JPnNPPhmrjLBDlDMBjJ7A","request_accepted":"cmw9tssbg01t20j028kz2wkl4","request_declined":"cmw9tu8od01w00j0unlhvxzt1","request_expired":"cmw9un3sx030c0jyo2stnkl1w","request_withdrawn":"cmw9tu8od01w00j0unlhvxzt1","review_received":"cmwasg80g00qh0j0k9fgsc884","review_requested":"cmwasg7ig00nm0j1t5n98vs6x","session_booked":"cmw9tssbg01t20j028kz2wkl4","session_cancelled":"cmwasg6h600ok0jwr274zn3pr","session_last_reminder":"cmw9tvg2n01xv0j0unltcedbe","session_reminder":"cmw9tvg2n01xv0j0unltcedbe","session_requested":"cmw9t5xib012p0jx7a3hmthex","session_suggestion_reminder":"cmw9snfwr00b60j1l5gbgmsku","session_time_suggested":"cmw9snfwr00b60j1l5gbgmsku","site_request_received":"emailit:tem_4OCSv6L49CbSIGOb0sONjNTDYa7","thank_you_video_received":"emailit:tem_4MwUzAAyjkRKx3Tr1uvDl8yYj7c","wrap_letter_ready":"emailit:tem_4NOLxDfFSAY2qizQo5BOoNEfJqY"}
```

### Values that may be absent

Since 2026-10-03, a value a real event often lacks has one defined fallback
instead of failing the send (the dev outbox showed `session_requested` and
`request_declined` failing on them). An unknown variable **name** still fails.

| variable | value | when absent |
|---|---|---|
| `sessionTopic` (`topic`, `sessTopic`) | the topic written at booking | the offering's name, else "Mentorship session" |
| `sessionDetail` (`discuss`, `topicDiscuss`) | the booking message | empty |
| `answeredQuestions` | `session_requested` and `session_booked` (both copies; only the mentor's section shows it): how many of the mentor's questions the mentee answered, "1 question" / "3 questions", counted at send time as the session page's answer preview counts them (a file answer counts, a question left blank does not). **Never the answers**: they can be long, files, and personal, so they stay on the session page (decision 334). For a line such as "Mo answered your {answeredQuestions}. Read them on the session page.", shown only when the value is not empty | empty when nothing was answered; refused on any other email, except the others sharing those two templates, which fill it empty |
| `location` | the venue label | "Online" |
| `reasonTitle` | the reason code in words (`REASON_TITLES`) | empty when a reason was written without a code; "No reason given" when neither |
| `reasonMessage` (`cancelmessage`) | what the person wrote | empty |
| `cancelInitiator` (`cancelinitiator`) | the name of whoever cancelled, read at send time | (always set by the cancel) |
| `fName` | the recipient's first name | their full name |
| `reviewBy` / `reviewFor` | the mentee (author) / the mentor (subject) | — |
| `reviewLink` | the session page, where the review lives | — |
| `bookLink` | the Explore page | — |
| `creditCount` | `credits_granted` and `credits_renewed`: what was paid, carried on the row; `credits_expiring`: credits expiring on that date, re-read at send time | required |

### A suggested time (#339)

`session_time_suggested` and `session_suggestion_reminder` (2026-10-03, decision
230) need their own templates and `EMAIL_TEMPLATES` entries on dev before a
suggestion can be delivered; until then the rows wait in the outbox.

- **`session_time_suggested`** replaces the decline or cancellation email when
  the mentor offered another time — the mentee gets **one** message saying the
  session is off and what is offered instead. May use `recipientName`,
  `mentorName`, `sessionDate`/`sessionTime` (the original), `suggestedAfter`,
  `reasonMessage` (empty when the mentor wrote nothing — word it so),
  `suggestedDate`, `suggestedTime`, `holdUntilTime` and `sessionUrl` (the
  original session's page, where the offer is shown and booked).
- **`session_suggestion_reminder`** goes thirty minutes before the two-hour
  hold lapses, only while the offer is still unbooked. Same names, without
  `suggestedAfter` and `reasonMessage`.

### A mentee's reminder (decision 294)

`mentee_request_reminder` (2026-10-25) needs its own template and an
`EMAIL_TEMPLATES` entry before a reminder can be delivered; until then the rows
wait in the outbox. It goes to the **mentor**, once per request, when the mentee
presses "Remind" on a request still awaiting an answer. The copy is not designed
yet (Mentee Bookings PRD open question), so a plain template that can be swapped
later is fine. Skipped at send time if the mentor has answered, or the request
lapsed, since it was queued. May use:

- `recipientName`, `menteeName`, `mentorName`
- `reminderMessage`: what the mentee wrote, 1 to 500 characters, required
- `sessionDate`, `sessionTime`, `sessionTimezone`: the requested time in the
  **mentor's** zone
- `hours`: whole hours left before the request lapses (its `respond_by`, or its start when it has none)
- `sessionTopic`
- `pendingRequestUrl`: the request on the Bookings page,
  `/bookings?tab=pending&booking={id}`

### The message emails (decision 303)

Three templates for two emails (Messages PRD, "Message emails"), as drawn in
*Message Email.dc.html*, copy through the ux-writer. Until each has an id in
`EMAIL_TEMPLATES`, its rows fail at the drain and stop after 5 hourly attempts;
the messages stay marked emailed, so none is emailed twice. The
content is read when the email is sent, so one whose messages were all read, or
any deleted, since it was queued is skipped, and an unread email is skipped
once the recipient has switched them off. Times are 12-hour (`3:00 PM`) in the
**recipient's** zone. All three may use `recipientFirstName`, `messagesUrl`
(`/messages`) and `buttonUrl`; they are one shared template (*Shared templates*
above), so the subject, heading and button come as `emailSubject`,
`emailHeading`, `buttonLabel` and `buttonUrl`.

- **`message_unread_few`**: one or two unread messages, 15 minutes after the
  send, at most one an hour; only messages sent within the last day are
  gathered. Its lines differ by case ("Ada sent you a message", "2 new
  messages from Ada", or for two people "You have 2 unread messages on
  EduFurther"; "Reply in Messages", or "Open Messages" for two people, with
  `buttonUrl` `/messages?with={sender id}` or `/messages`), plus `unreadCount`,
  `repliesName` (the first name, or "them"), and `previewText` (the first
  message cut to 140 characters at a word, or its file's name). One card per
  message: `message1Name`, `message1Initials`, `message1Time`, `message1Text`
  (cut to 140 characters, empty for a file alone), `message1FileName` (empty
  without a file), and the same `message2…`, all empty with one message. The
  why line's link is `settingsUrl` (`/messages?settings=1`).
- **`message_unread_many`**: three or more, senders and counts, never the text.
  `unreadCount`, `senderFirstNames` ("Ada and Ben", "Ada, Ben and Chi"), one row
  per sender, the most messages first: `sender1Name`, `sender1Initials`,
  `sender1Count` ("1 message", "3 messages"), up to `sender5…` (empty past the
  senders), then `otherSenders` ("and 2 more", or empty). `settingsUrl`.
- **`message_in_session_window`**: a message sent from 15 minutes before to 15
  minutes after a session between the two starts, at once and in full. Always
  on. `senderFirstName`, `previewText`, the card as `message1…` with the whole
  text, `buttonUrl` (their chat), and the session: `sessionName` (the session
  type's name), `sessionDuration` ("45 min"), `sessionTime`, `sessionDate`,
  `sessionTimezone` and `sessionUrl` (`/sessions/{id}`).

### Notes per message

`mentor_return_reminder` (2026-10-01) is **one template for two cases**, sent to
a self-paused mentor at 08:00 in their own zone. **The template must word both.**

- **A pause with a return date:** sent a week before the date, three days
  before, and on the day. `daysUntilReturn` is `7`, `3` or `0` and `returnOn` is
  the date in words; `daysPaused` is empty.
- **A pause with no date ("Not sure yet"):** sent 30 and 59 days after the pause
  began. `daysPaused` is `30` or `59`; `daysUntilReturn` and `returnOn` are
  empty.

A step already past when the pause is set is skipped, a run after a gap sends
only the latest step due, and a step not sent on its own day is never sent, so
a short pause may get only the last. The
template may use:

- `recipientName`
- `daysUntilReturn`: `7`, `3` or `0` (`0` is "today"), or empty with no date
- `returnOn`: the return date in words (e.g. `Sat 03 Oct 2026`), or empty
- `daysPaused`: `30` or `59` with no date, else empty
- `calendarUrl`: where they switch back on

**The last two are the operationally urgent ones**, and this list is where an
operator would look.

`review_requested` maps to `App: Review requested` and covers the nudge a day
later as well as the first ask — the repeat carries `interval`, whose absence
marks the original; the template words both the same way and does not show it.

`review_received` maps to `App: Review received` and is the only review
message addressed to a mentor. It should **link rather than quote**: the
author has ten minutes to correct a typo, which `sessionUrl` already settles —
the link is where the content lives. `template_for()` raises `ConfigurationError` rather than
falling back — *"sending the wrong message is worse than sending none"* — so
until both are mapped in `EMAIL_TEMPLATES`, a settled session queues a review
request that fails at the drain rather than at the enqueue. Nothing is lost,
because the outbox retains the row; nothing is sent either.

The last three are not *session* messages: they resolve the name fields and
nothing else, because there is no session to describe. A resolver registry is
what makes that free rather than three more field lists.

---

## Admins reword the lines (decisions 318-321)

The admin app's Emails pages read and save each shared email's subject, heading
and button through `/api/v1/admin/emails` (list), `/emails/{key}` (one email with
its variants, lines, values and a filled sample), `PUT /emails/{key}/variants/{variant}`
(save the three lines with the `version` read) and `/email-values` (every value
and where it is used). An email whose template is not yet the shared one reads
as `not_set_up` and cannot be saved (423). The next send uses a saved line; a line
that cannot fill sends the default.

## The sign-in code (decision 322)

Sent by **Supabase**, through Loops' SMTP: this backend never sees the code.
Supabase → Authentication → Emails → SMTP Settings: host `smtp.loops.so`, port
`587`, username `loops`, password a Loops API key (Loops → Settings → Supabase
can fill these in). Then replace the **Message body** of two Supabase email
templates with these payloads exactly:

*Confirm signup*

```json
{
  "transactionalId": "cmw9zur4909lq0jyh8ggng17u",
  "email": "{{ .Email }}",
  "dataVariables": { "code": "{{ .Token }}", "codeFor": "sign_up" }
}
```

*Magic Link*

```json
{
  "transactionalId": "cmw9zur4909lq0jyh8ggng17u",
  "email": "{{ .Email }}",
  "dataVariables": { "code": "{{ .Token }}", "codeFor": "sign_in" }
}
```

- `codeFor` picks the heading (`sign_up`: "Welcome to EduFurther"; `sign_in`:
  "Your sign-in code"). Loops lists only `code`, since `codeFor` is used only in
  conditions, so it must always be sent.
- The subject (`{code} is your EduFurther code`) and the sender come from the
  Loops template; whatever Supabase holds is ignored.
- Only these two are set up: sign-in is by code alone (owner, 2026-11-10: no
  reset, invite or change-email emails for now). Any other Supabase email left
  as HTML fails to send once SMTP points at Loops, so a new one needs its own
  Loops template and payload first.
- The template has no BCC. Loops adds a team BCC to new templates by default:
  clear it on every new template except the two mentor ones (*New mentor
  application*, *Mentor status*), which BCC `mentorteam@edufurther.org`.
- Test: Supabase → Authentication → Users → a test user → *Send magic link*.

## Open questions

- ~~**`reasonTitle` needs a code-to-words mapping.**~~ **Settled 2026-10-03:**
  `REASON_TITLES` in `domain/messages.py`, pinned to cover every code.
- **How often to refresh the cache in the background.** The miss path is settled
  — fetch the single template — but a template whose variables *changed* rather
  than appeared produces no miss, so something has to re-read it eventually. A
  sweep beside the others in `settle_sessions` is the obvious home.


## The credit messages

Three templates, given by the owner on 2026-08-26. **All three now have
producers**, so all three are members and all three are mapped — settled decision
#21 is satisfied in the direction it cares about: no member without something
that writes it.

**`Credit: New users update` → `credits_granted`.** Fires on **profile
completion**, not on signup, and that is a correction rather than a preference.
The starter credit is *granted* on completion — deliberately, because signing up
is free and finishing a profile is work, which is the whole anti-farming
property. Sent at signup the message would tell somebody they hold a credit
before the lot exists.

The copy therefore has to say the credit *has arrived*, not that it is waiting.
If the intent is instead to prompt a new signup to finish their profile, that is
a second, different message and it has no producer.

**Since decision 323 it carries `creditCount`**: what the completion actually
paid, the month topped up to the mentee's credit level (its amount on the
configured ladder, so 1, 2 or 3 by level), so the shared Credits template
can show `{creditCount}` for all three emails.

**`Credit renewal` → `credits_renewed`. Built.** Enqueued by
`grant_monthly_credits` for the users it actually paid — so a second run in one
month, which owes nothing, sends nothing, and a run that grants nothing tells
nobody. **Since decision 308 it carries `creditCount`**: what the month paid,
the mentee's credit level (1 to 3), so the copy can say how many arrived rather
than assume three. The Loops template must add the variable to use it.

**The invite case (decision 371).** `credits_granted` and `credits_renewed` have a
second case, `invite_next`, for a mentee below level 3 with no qualified invite:
its heading asks them to invite a friend to earn more credits every month (no
number: what an invite adds depends on their level and the ladder's sizes) and
its button is "Invite a friend", opening `/home?invite=open` (the invite modal). Only
the backend-written lines change (subject, heading, button and `buttonUrl`), so
the shared **App: Credits** template needs no edit. Sent by `credits_granted`
when a settled session lifts a mentee to level 2, and by `credits_renewed` on the
1st; onboarding's `credits_granted` keeps its own wording. Admins can reword it
on the emails page as its own tab.

**`Unused credit` → `credits_expiring`. Built**, as a daily sweep at fourteen and
seven days before an expiry.

The hazard this section predicted was real and its prescription was not.
*"The query must filter `expires_at IS NOT NULL` or it will warn people about a
credit that is not going anywhere"* — the outcome is right and the clause is
unconditionally redundant. The sweep matches a **bounded window** on both sides
of the offset, and a lot with no expiry has no date to fall inside one. The
explicit clause was written, then removed after two attempted rewrites failed to
make it matter: widening the range with `coalesce(expires_at, 'infinity')` still
excludes the starter, because a sentinel far future is outside any window an
offset produces.

Worth recording because the reasoning generalises: `NULL` is excluded from a
one-sided predicate *by comparison semantics*, which a rewrite can undo, and from
a two-sided one *structurally*, which it cannot.

**Its `kind` carries the period** — `c14:2026-10` rather than `c14`.
`uq_outbox_events_reminder` is unique on `(entity_id, event_type, kind,
recipient, destination)` and `entity_id` here is the user, so a bare kind would be unique
across their lifetime and they would be nudged once, ever.
