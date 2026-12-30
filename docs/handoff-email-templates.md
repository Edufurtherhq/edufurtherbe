# Handoff: designing and creating the platform's email templates

For the session that owns email template creation. Written 2026-10-03 by the
backend session. The variable reference this relies on is
[`loops-template-variables.md`](loops-template-variables.md); the owner's live
status page is <https://claude.ai/artifact/PtC41gX7nFDvXMLF4Tms8y>.

## The job

Create a **new template for every email the new app sends**, in the new design
system (Claude's design system and/or the `edufurtherfe` tokens), **in Loops**
through its MCP. That covers both:

- **existing emails**, which have a legacy template today, and
- **new emails**, which have none yet.

**Do not edit or delete the legacy templates.** They stay as they are for the
legacy app, which still sends with them. The new app moves to the new templates
by configuration (below), so the two never share a template.

**Loops only, for now.** The owner will look into Emailit later (2026-10-03).
Create every template in Loops. The importance tiers below still guide
priority, meaning which emails to design first, and will inform any later
provider split.

## How the backend sends an email (what the templates must fit)

- Each email has a **key** (e.g. `session_requested`). Railway's
  `EMAIL_TEMPLATES` maps each key to a provider-prefixed template id:
  `"session_requested": "loops:cmbx…"`. Moving an email to another provider is
  a change to that one value (ADR 0025).
- **Variables are read from the template itself.** Before sending, the backend
  asks the provider which variables the template declares and fills exactly
  those. **Use only the variable names listed below** (or the aliases in the
  reference doc). An unknown name makes the send fail loudly, which is
  deliberate.
- **Values are per recipient.** Dates and times are already rendered in the
  recipient's own timezone, and `sessionTimezone` names that zone. Show it next
  to any time.
- **Links:**
  - `sessionUrl`, `dashboardUrl`, `calendarUrl`, `bookLink` and `reviewLink`
    are full URLs into the app (`https://staging.edufurther.org/...` on dev, `https://app.edufurther.org/...` on production).
  - Meeting links are **never** in email. They're withheld until the join
    window, so `location` is a label only ("Google Meet", "EduFurther video").
- **Some values can be empty**: the topic, booking message, reason and location
  have fallbacks (see "Values that may be absent" in the reference doc). Word
  templates so an empty `reasonMessage` or `sessionDetail` still reads well, for
  example by putting it in its own block that looks fine empty.
- **Publish the template** before handing over its id. Loops reports no
  variables for an unpublished template, and the backend refuses to send
  those.

## Emailit templates (decision 375, 2026-12-02)

Every credit email, the three `message_*` emails and
`mentor_application_received` now send through Emailit
(`"credits_renewed": "emailit:tem_..."`); the rest stay on Loops. For an
Emailit template:

- **Same variable names as the Loops twin**, written in Temple as
  `{{recipientFirstName}}`. The backend reads the placeholders from the
  template's subject, HTML and text and fills exactly those, so an unknown name
  fails the send, as on Loops.
- **Set the template's From address**: the backend sends from it.
- **Hand over the id** (`tem_...`), not the alias.
- `emailSubject` only in the subject, never in the HTML or text (not in
  `<mj-title>` or an `aria-label` either): a template that shows it there is
  refused. Every other value arrives HTML-escaped, with line breaks as `<br>`.
- **Double-quoted attributes only** (`href="{{buttonUrl}}"`): `'` is not
  escaped, so a value in a single-quoted or unquoted attribute could break out.
- Emailit built-ins (`{{unsubscribe_url}}`, `{{cf.key}}`, `{{global.key}}`)
  are not filled by the backend; on an API send only `global.*` has a value.
- A BCC is configuration (`EMAIL_BCC`), not part of the template.
- The Messages template: `sessionName` is never empty (it falls back to
  "Mentorship session" on the unread emails). To show a block only on
  `message_in_session_window`, condition on `sessionDate`, which is empty on
  the unread emails.

## Every email, what it's for, and what it may use

"Core" means every session email may use: `recipientName`, `mentorName`,
`menteeName`, `sessionDate`, `sessionTime`, `sessionTimezone`, `sessionTopic`,
`sessionDetail`, `location`, `sessionUrl`, `dashboardUrl`.

| Key | When it's sent | Who gets it | Variables | Legacy template today |
|---|---|---|---|---|
| `session_requested` | A mentee requests a session that needs approval | mentor | core + `hours` (hours left to answer) | Session Request |
| `mentor_response_reminder` | Nudge before the request lapses | mentor | core + `hours` | Session Request Reminder |
| `session_booked` | A booking on an offering that confirms itself | both parties: the mentor learns of the booking, and the mentee gets the confirmation with its session link (owner, 2026-10-18; decision 132) | core | Session Confirmation |
| `request_accepted` | The mentor accepts a request | mentee | core | Session Confirmation (shared) |
| `request_declined` | The mentor declines | mentee | core + `reasonTitle`, `reasonMessage` | Declined Request |
| `request_withdrawn` | The mentee withdraws a request | mentor | core + `reasonTitle`, `reasonMessage` | Withdrawn Request |
| `request_expired` | A request lapsed unanswered (shown to users as "Unconfirmed") | both | core | **none** |
| `session_cancelled` | Either party cancels a confirmed session | the other party | core + `cancelInitiator`, `reasonMessage` | Session Canceled |
| `session_reminder` | Before a session | both | core + `intervalTime` (how far ahead) | Session Reminder |
| `session_last_reminder` | Shortly before a session | both | core | Session Last Reminder |
| `session_time_suggested` | The mentor declined or cancelled and suggested another time, held 2 hours for the mentee | mentee | core + the suggested time and when the hold ends. The exact names are in the reference doc once #341 merges. | **none** (new) |
| `session_suggestion_reminder` | 30 min before that hold lapses, if not booked | mentee | as above | **none** (new) |
| `mentee_request_reminder` | The mentee pressed "Remind" on a request the mentor has not answered, once per request (decision 294) | mentor | `menteeName`, `reminderMessage` (what the mentee wrote), `sessionDate`, `sessionTime`, `sessionTimezone`, `hours`, `pendingRequestUrl`. Copy not designed yet: a plain template that can be swapped is fine | **none** (new) |
| `review_requested` | After a completed session (and a nudge a day later) | mentee | `reviewBy`, `reviewFor`, `reviewLink`, `sessionTopic`; `interval` is present only on the nudge | sessionReviewRequest |
| `review_received` | A review was published about the mentor | mentor | `reviewBy`, `reviewFor`, `reviewLink`. **Link to the review, don't quote it** (the author can still edit it for ten minutes). | reviewUpdateToMentors |
| `credits_granted` | Starter, invite or support credits granted | the user | `fName`, `bookLink` | Credit: New users update |
| `credits_renewed` | The monthly credits arrived | the user | `fName`, `bookLink` | Credit renewal |
| `credits_expiring` | Unused credits are about to expire | the user | `fName`, `bookLink`, `creditCount` | Unused credit |
| `mentor_application_received` | A mentor submitted a complete application (`POST /me/mentor-application/submit`), once; saving a mentor profile sends nothing | **admins** who decide it, never the applicant | `recipientName`, `mentorName` (the applicant) | **none** |
| `thank_you_video_received` | A mentee's thank-you clip is recorded and ready to review (the Mux webhook), once | the admins `THANK_YOU_REVIEW_EMAILS` names, each with a live grant | `menteeName`, `mentorName`, `clipLength`, `reviewUrl` | **none** |
| `site_request_received` | Somebody sent a form on the public site (`POST /site/requests`), once | the team's inbox for that form, never a member | `requestTitle` (the whole subject, sent unescaped: never put it in the body), `requestDetails` | **none** (new; Emailit) |
| `mentor_approved` | An application was approved | the applicant | `recipientName`, `applicationUrl` (the app's `/mentor-application`, where the approved screen shows once), `teamNote` (the team's optional note, decision 350; empty when none was left) | **none** |
| `mentor_declined` | An application was declined | the applicant | `recipientName`, `declineReason` (the reviewer's note; empty when none was left), `teamNote` (the same note, decision 350), `applicationUrl` | **none** |
| `mentor_paused_by_admin` | An admin paused an approved mentor (hidden on Explore, booked sessions kept); not a mentor's own pause, and nothing on resume | the mentor | `recipientName` only, never the admin's reason (`teamNote` is empty). Copy: subject "Your mentor profile is paused", preview "You're hidden on Explore for now. Sessions already booked stay on." (Admin PRD, Mentor Status Email design) | **none** (new) |
| `mentor_return_reminder` | A self-paused mentor's return approaching (dated), or a check-in (undated). One template words both. | the mentor | `recipientName`, `daysUntilReturn`, `returnOn`, `daysPaused`, `calendarUrl` | Return reminder |
| `calendar_disconnected` | The mentor's Google Calendar link broke | the mentor | `recipientName`, `calendarUrl` | **none** |
| `wrap_platform_invite` | The team runs `wrap_edition.py invite --apply` for a live Platform wrap (decision 379), once per mentor and edition | each approved mentor, letter mentors too, who has not unsubscribed | `recipientFirstName`, `wrapUrl`, `wrapSessions`, `wrapMentees`, `wrapMentors` | **none** (new; Emailit) |
| `wrap_platform_reminder` | The team runs `wrap_edition.py invite --apply --reminder` for a live Platform wrap (owner, 2026-12-20), once per mentor and edition | each approved mentor who has not unsubscribed, whether or not the invitation went | as `wrap_platform_invite` | **none** (new; Emailit) |
| `wrap_letter_ready` | The team runs `wrap_edition.py invite --apply` for a live mentor letter edition (decision 379), once per mentor and edition | each mentor whose letter shows: not excluded, with words that fill the live figures, who has not unsubscribed | `recipientFirstName`, `letterUrl` | Emailit `tem_4NOLxDfFSAY2qizQo5BOoNEfJqY`; `EMAIL_TEMPLATES` entry set at release |

**27 emails; 11 have no template at all.** The reference doc's "Notes per
message" has more on the return reminder's two cases and the review nudge.

## Importance tiers: design order now, provider split later

| Tier | Emails | Why it matters |
|---|---|---|
| **1 — the booking can't work without it** | `session_requested`, `mentor_response_reminder`, `request_accepted`, `session_booked`, `request_declined`, `session_cancelled`, `session_time_suggested`, `session_suggestion_reminder`, `session_reminder`, `session_last_reminder`, `calendar_disconnected` | Time-bound; a late or missing email means a missed session or a lost request |
| **2 — status the user should know** | `request_withdrawn`, `request_expired`, `mentee_request_reminder`, `mentor_application_received`, `mentor_approved`, `mentor_declined`, `mentor_paused_by_admin` | Important but not time-critical |
| **3 — engagement** | `review_requested`, `review_received`, `credits_granted`, `credits_renewed`, `credits_expiring`, `mentor_return_reminder`, `wrap_platform_invite`, `wrap_platform_reminder`, `wrap_letter_ready` | Lifecycle nudges; a delay costs little |

Design tier 1 first. All tiers go in Loops for now; if the owner later splits
providers, tier 1 belongs on whichever has the better deliverability and
monitoring for transactional mail.

## Handing back

For each template created, send the backend session (or write in
`docs/handoff/` in edufurtherfe, which it reads):

- the **key** and the Loops **template id**;
- confirmation it's **published**;
- any variable you needed that isn't in the list above. Don't invent one in the
  template: the send would fail. Ask, and the backend adds a resolver.

The backend session then updates Railway `EMAIL_TEMPLATES`, the registry in
`loops-template-variables.md`, and the owner's status page together, and
test-sends each new template to the owner.
