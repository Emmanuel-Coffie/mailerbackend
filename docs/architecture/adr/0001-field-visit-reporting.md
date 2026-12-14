# ADR 0001: Field visit reporting inside the Mailer system

Status: Accepted
Date: 2026-12-14

## Context

Field staff visit companies and institutions to present proposals. Management wants to
track each visit (where, who, what happened, next step) and measure performance per person,
per team and per organisation. Staff work in teams but must keep individual accounts, and a
visit can be made alone or together with teammates. Every change must leave an audit trail.
Staff mostly use phones.

The Mailer system already has Django 5.2 + DRF with JWT login, admin-managed accounts,
Celery, MySQL on Render, and a React 19 + MUI 7 frontend on Vercel.

## Decision

Build field reporting as a new Django app (`field`) in the existing backend and a new
mobile-first section (`/field`) in the existing frontend. One deployment, and visited
organisations can later link to Mailer contacts and proposals.

Field accounts are separate from Mailer accounts. They sign in on their own page
(`/field/login`, `POST /api/field/auth/token/`) and cannot sign in to the Mailer: the Mailer
token endpoint refuses them and every Mailer API request from them is rejected at
authentication. A Mailer administrator can grant Mailer access to a field account later
(it then appears on the Mailer Team page as a campaign user). Mailer administrators can
sign in to the field app as field managers; other Mailer users cannot.

## Product specification

### Roles
| Role | Can do |
|---|---|
| Field staff | Log visits (solo or team), see their own and their teammates' visits, own and team stats |
| Field manager | Everything: all visits, all performance, teams, approvals, audit log |

A member can be marked as the lead of a team (shown on the team). Mailer administrators
are field managers automatically, and only they can grant Mailer access.

### Sign-up and accounts
- Public sign-up page: name, username, email, phone (Ghana format), password.
- New accounts are **pending** until a manager approves them, so strangers cannot get in.
  Managers approve or reject, choose the role and assign teams.
- Field accounts cannot sign in to the Mailer unless a Mailer administrator grants access.
- Managers can suspend accounts; history is kept.

### Teams
- A manager creates teams and adds or removes members; a person can be in several teams.
- Membership history is kept (joined/left dates), so old reports stay attributed correctly.

### Organisations (places visited)
- Name, type (company, school, hospital, government agency, NGO, church, other), sector,
  region (Ghana's 16 regions), town, address, main contact person, phone and email.
- Staff pick an existing organisation by search or add a new one inside the visit form.
  Possible duplicates (same name in the same town) are flagged.
- Each organisation has a timeline of all visits and its latest status.

### Visit report (the core form, one screen on a phone)
- Organisation, date and time (defaults to now).
- **Solo or team visit.** For a team visit: choose the team and tick who attended. Every
  attendee gets credit for the visit.
- Visit type: first visit, follow-up, presentation/demo, proposal delivery, contract
  signing, other.
- Who they met (name and role).
- Outcome: interested, needs follow-up, proposal requested, deal won, not interested,
  deal lost. Interest level 1-5.
- Notes, next step and follow-up date. Estimated deal value (GHS), optional.
- Optional location check-in: the phone's GPS position with accuracy, captured only when the
  user taps "Add my location".

Editing rules: the author can correct a report for 24 hours; after that only a manager can,
with a required reason. Reports are never hard-deleted; managers can void one with a reason.

### Performance tracking
For a chosen period (this week, this month, custom):
- Per person: visits, organisations reached, new organisations, outcomes, proposals
  requested, deals won, follow-ups due and overdue.
- Per team: the same totals, plus a member breakdown.
- Per organisation: number of visits, last visit, current stage.
- Manager leaderboard and region breakdown. Numbers only from recorded data.

### Audit trail and logs
- An append-only `AuditEvent` row for every sign-up, approval, role change, team change,
  organisation and visit create/update/void, and each login: who, what, when, IP, device,
  and a field-by-field before/after diff. No API or admin screen can edit or delete it.
- Managers get an Audit log screen with filters (person, action, date). Each visit shows
  its own change history.
- Structured server logs (no personal data) for errors and key actions.

### Mobile-first design
- Bottom navigation on phones: Home, Log visit, Visits, Teams/Performance.
- Home: "Log a visit" button, this week's numbers, follow-ups due today.
- Large touch targets (48px), one-column forms, sticky submit button, chips for choices.
- Existing design tokens (green primary, Inter, 14px surfaces), WCAG 2.2 AA.
- Installable on the home screen (web app manifest). If the network drops while
  submitting, the draft stays on the phone and can be retried.

## Technical design

- Backend app `field`: models `StaffProfile`, `Team`, `TeamMembership`, `Organization`,
  `Visit`, `VisitParticipant`, `AuditEvent`; DRF viewsets with role-scoped querysets;
  throttled public sign-up; aggregation endpoints for performance; migrations only add
  new tables (no change to Mailer data).
- Access: a Mailer authentication class rejects field accounts without Mailer access on
  every Mailer endpoint, and the Mailer token endpoint refuses them.
- Audit: a small service records events inside the same database transaction as the change.
- Frontend: new lazy-loaded routes under `/field` with their own mobile layout, API client
  and mock data for demo mode; Vitest tests for the form logic and permissions display.
- Tests: Django tests for permissions (who sees what), sign-up approval, team visit
  credit, edit window, audit entries and performance numbers.

## Not in the first version
Photos and file uploads, offline sync of a full visit queue, maps, SMS notifications,
linking organisations to Mailer contacts. Each can be added later.

## Consequences
- One system to host and secure; Render/Vercel costs unchanged.
- The backend grows; the new app is kept separate from `mailing` to limit coupling.
