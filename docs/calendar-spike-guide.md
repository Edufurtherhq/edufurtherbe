# Running the ADR 0012 calendar spike

Measures the two behaviours ADR 0012 names as untested, plus two the research
turned up as newly doubtful. Nothing is committed and nothing is decided by
running it — it prints what happened.

You need: the Cloud project that already exists, and **two email addresses you
control** (one is the mentor, one is the mentee).

---

## Measured results

Run against real accounts on 2026-08-16. Consent as the owner's
personal Gmail, invitee the platform's own Gmail account.

| Question | Answer |
|---|---|
| Q1 attendee receives an invitation, having authorised nothing | **yes** |
| Q2a busy shows on the mentor's **primary** free/busy | **yes, but not immediately** |
| Q2b busy shows when the secondary calendar is named | yes |
| Q3 read the calendar's sharing (`acl.list`) | no — 403 |
| Q3 add the calendar to the mentor's own list | no — 403 |
| Q3 read the **primary** calendar's events | no — 404 |
| Q4 generate a per-session Google Meet link | **yes** |

**Q1 took three runs to answer, and the first two were the test's fault.** They
authenticated as the invitee, and Google never emails somebody their own event.
The script now prints `creator` and `organizer` off the created event and refuses
to leave the case ambiguous. If you are testing this, **consent as one account
and invite a different one.**

**Q2a is eventually consistent, and reading it once will mislead you.** Runs that
query seconds after the write return an empty `busy`; the same window minutes
later returns the interval on both calendars. What the immediate query measures
is Google's indexing lag, not a scoping rule.

That matters beyond the spike: **a booking flow that writes an event and then
checks free/busy to confirm no conflict may read its own write as absent.**
Conflict detection has to happen before the write, or tolerate the lag.

**Q4 needs `conferenceDataVersion=1` on the insert.** Without it the API accepts
the write and silently drops `conferenceData` — indistinguishable from a
permissions refusal if you only read the response.

## The sender is the account that authenticated

The invitation arrives from the **creator** — the Google account whose token made
the call — not from the calendar. The API's `organizer` field names the
app-created calendar, and reading that field alone led to the wrong conclusion
here; what the recipient sees is the creator.

So the sender identity is not configurable, it is *architectural*. Creating the
event from each **mentor's** account makes the mentor the sender. Creating it
from a **platform-owned** account, with mentor and mentee both as attendees,
makes EduFurther the sender and keeps both mailboxes out of it.

The two jobs ADR 0012 gives one grant can be split:

| | scope | whose account |
|---|---|---|
| read the mentor's availability | `calendar.freebusy` | the mentor's |
| create the event and invite | `calendar.app.created` | EduFurther's own |

A platform-owned event also lands on the mentor's **primary** calendar when they
accept, so it becomes visible in their real free/busy to everyone — which is what
Q2a was reaching for. The cost is that a mentor can decline, and the booking flow
has to have an answer for that.


## 1. Pick the right Cloud project

ADR 0012 point 4 says calendar and sign-in live in **separate** projects. Use the
calendar one. If only the sign-in project exists, make a second — adding a
calendar scope to the sign-in project's consent screen is the exact coupling
that ADR guards against, and it would put all 1,200 users behind a limit that
exists for 44 mentors.

## 2. Enable the API and add the scopes

1. **APIs & Services → Library → Google Calendar API → Enable.**
2. **APIs & Services → OAuth consent screen** → External, in **Testing** mode.
3. Add **yourself and the second address** under **Test users**. In Testing mode
   only listed users can consent, which is what keeps this off the verification
   path entirely.
4. Under **Data access**, add exactly these two scopes:

   ```
   https://www.googleapis.com/auth/calendar.app.created
   https://www.googleapis.com/auth/calendar.freebusy
   ```

5. **Write down which heading each one lands under** — "Your non-sensitive
   scopes" or "Your sensitive scopes". This is the tiebreak described below and
   it is the whole reason step 4 is done by hand rather than by the script.

## 3. Create the OAuth client

**APIs & Services → Credentials → Create credentials → OAuth client ID →
Desktop app.** Download the JSON into either `script-data-dev/` or `scripts/`.
The script globs for `client_secret*.json*` in that order, so the name does not
matter — including the doubled `.json` Windows produces for a file whose
extension it is already hiding. Both locations are gitignored.

Desktop app rather than Web: it allows a `localhost` redirect, so the script can
complete the flow without any redirect URI configuration.

## 4. Run it

From the repository root:

```bash
uv run --with google-auth-oauthlib --with google-api-python-client \
    python scripts/calendar_spike.py \
        --attendee mentor@example.com --attendee mentee@example.com
```

A browser opens once.

**Consent as the platform account — not as either attendee.** This is the
arrangement ADR 0012 now decides: EduFurther's own account creates the calendar
and both participants are guests. It is also the trap that cost this spike three
runs. Google never emails somebody their own event, so authenticating as an
address you then invite produces a silent non-delivery that looks exactly like a
platform limitation. The script prints `creator` and warns if the two collide.

Expect an "unverified app" warning — that is Testing mode working, not a problem.

## 5. Answer the questions the script cannot

The script prints `?` where only a human can answer. **Check both inboxes**, and
note who the invitation appears to be from — an API returning `200` does not mean
an email was sent, and the sender is the *creator* rather than the calendar named
in the `organizer` field.

Then **open the Meet link as each invited guest**, signed in as that account,
with the creating account absent. Joining without knocking is the answer; being
asked to wait means the calendar-invite bypass does not apply and a session would
need a host. The event starts five minutes out precisely so this is testable
while you are still at the keyboard.

## 6. Clean up

```bash
uv run --with google-auth-oauthlib --with google-api-python-client \
    python calendar_spike.py --cleanup-only
```

Deletes the calendar it made. `calendar_spike_token.json` holds a real refresh
token for your account — delete it too when you are finished.

---

## What each result means

Written before the run, and kept because the reasoning is what a re-run needs.
**The observed column records what actually happened on 2026-08-16.**

| Result | Consequence | Observed |
|---|---|---|
| **Q1 invitation arrives** | ADR 0004's requirement holds and `calendar.app.created` is sufficient for the write side | **this one** |
| **Q1 no invitation** | Mentees get nothing. Either send our own ICS — an alternative ADR 0012 rejected — or move to `calendar.events`, which is sensitive | — |
| **Q2a busy on primary** | Contradicts the documented behaviour below; excellent news, and worth re-reading the docs against | **this one**, after a delay |
| **Q2a not busy on primary** | EduFurther sessions are invisible to everyone else. Our own double-booking prevention is unaffected — that is the database constraint — but the mentor can be booked over from outside | — but this is what an immediate query returns |
| **Q2b busy on the new calendar** | We can read our own writes back, so our availability computation can use it | **this one** |
| **Q3 acl.list refused** | Confirms we cannot share the calendar's free/busy without `calendar.acls`, which is sensitive | **this one** |

## The scope-tier question

Two Google pages disagree, and it decides whether ADR 0012 stands:

- [Choose Calendar API scopes](https://developers.google.com/workspace/calendar/api/auth)
  lists `calendar.app.created` as **Sensitive**.
- [OAuth 2.0 Scopes for Google APIs](https://developers.google.com/identity/protocols/oauth2/scopes)
  lists it as **non-sensitive**.

ADR 0012 says the tiers were read from the Cloud console rather than recalled,
and the console is the operative authority — it is what actually gates
verification. Step 2.5 above is the tiebreak, and it takes a minute.

If it is sensitive, the ADR's central claim — *"there is no review to survive"* —
is wrong, and the decision goes back to whether verification is acceptable.

**The 2026-08-16 run did not answer this**, and nothing above should be read as
though it did. The spike ran in Testing mode with listed test users, which
consents successfully whatever the tier is — the "unverified app" warning appears
either way. This remains a console reading, not a measurement.

## Final state — what the spike settled

Measured end to end on 2026-08-16, consumer Gmail accounts throughout.

**A platform-owned account creates the session; the mentor is a guest.**

| | account | scope |
|---|---|---|
| create the event, invite both parties, mint the Meet room | **EduFurther's own** | `calendar.app.created` |
| read the mentor's availability | **the mentor's** | `calendar.freebusy` |

Verified, not reasoned:

* The invitation arrives from the **platform** address. The sender is the account
  whose token made the call — the API's `organizer` field names the calendar and
  is *not* what the recipient sees, which is what led this astray once.
* Both guests joined the Meet room, each signed in as their invited account,
  **with the creating account absent from the call**. The calendar-invite bypass
  applies on consumer accounts, so a session needs no host and the platform
  account never appears. The bypass is keyed to the address on the invitation,
  not to holding the link — a guest signed into a different Google account is a
  stranger and must knock, with nobody present to admit them.
* The Meet link is minted on the same event the invitation carries, on the same
  two scopes. `conferenceDataVersion=1` is required or it is silently dropped.
* Neither participant's mailbox is used as the sender.

**Not measured, and worth measuring:** nobody accepted an invitation. Every
attendee stayed at `needsAction`, so *"the session lands on the mentor's primary
calendar when they accept"* is ordinary Google behaviour rather than something
observed here — and it is the claim the placement argument rests on. Accept one
from a second account and look at that account's calendar.

**The mentor's Google connection becomes an enhancement rather than a
prerequisite.** Booking works without it — the platform account owns the event.
What the grant buys is conflict detection against the mentor's real calendar. A
mentor who never connects can still be booked; they can just be double-booked.
That is a materially smaller onboarding requirement than the original design.

### What follows, and is not yet decided

* **The mentor can decline their own session.** They are a guest now, so the
  booking flow needs an answer for a declined mentor, and their acceptance is
  what puts the session on their primary calendar.
* **The OAuth app must be published "In production"** before the platform's
  refresh token is durable. In "Testing" Google issues refresh tokens that expire
  in seven days, so the integration would break weekly.
* **Free/busy is eventually consistent**, so conflicts must be checked *before*
  writing the event, never after.
* **A revoked mentor grant** degrades booking to no conflict checking rather than
  failing it. Whether that is acceptable silently, or must be surfaced, is open.
* The mentee's calendar is not connected, so mentee-side conflicts are invisible.

## The late Meet (#384), measured 2026-10-09

`scripts/meet_patch_spike.py` creates an event with no conference, invites the
guests, and patches a Meet on 20 seconds later the way #384 does
(`conferenceDataVersion=1`, `sendUpdates=none`). `--meet-at-creation` is the
control, with the Meet made at insert as before. Events were created as
the platform's own Gmail account.

| Question | Answer |
|---|---|
| The invite email carries no Meet link | **yes** |
| The patch makes the conference | **yes**, `success` in about 1 s; no `pending` seen |
| The same `requestId` again | the same Meet once; **`403 Rate Limit Exceeded`** once, a second after the first |
| The link reaches the guests' calendars after a `sendUpdates=none` patch | **no**, and no second email |
| Invited guests join without knocking, the creator absent | **yes**, both straight in |

**The 403 is why `add_conference` reads before it writes**: a Meet already on
the event, or one still being made, is used rather than requested again.

**The link stays off the guests' calendars**, so the session page (Join, the
door) is the only way to it. That is #384's whole aim.

**Plus-addresses knock, before #384 as much as after it.** Guests invited as
`+27` and `+32` aliases of a Gmail account were asked to wait, and so were they on the
control. The bypass is keyed to the invited address, and a `+` alias is not a
Google account: Meet sees the base account, which was not invited.

**The first run measured nothing about guests.** It invited
the platform's own Gmail account, which is the creating account. Confirm the
creator (`events.list` → `creator.email`) before reading a result.
