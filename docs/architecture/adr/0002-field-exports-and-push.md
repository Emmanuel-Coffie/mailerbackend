# ADR 0002: Field report files and push notifications

Status: Accepted
Date: 2026-12-22

## Context

Managers want everyone's visits as a presentable PDF and a workable Excel file. Field staff
miss follow-ups, and managers learn late about sign-ups and deals won.

## Decision

- Build files on the server with reportlab and openpyxl. One module (`field/reports.py`) gathers
  the figures for the Performance page, the PDF and the workbook, so they always agree.
- Managers may export everything, team leads the teams they lead, staff their own visits.
  Viewing a team's numbers does not by itself allow exporting them. Each download is audited
  because the files contain contact details.
- The PDF lists at most 500 visits; the workbook has them all. Text people typed is always written
  to Excel as text, so it can never run as a formula.
- Send notifications with standard Web Push (pywebpush) through the existing Celery worker,
  with no third-party messaging account. Only the known browser push services are accepted as
  destinations, so a subscription cannot make the server call other addresses.
- The service worker (`/field-sw.js`) only shows notifications and opens `/field` pages.
  It does not cache, so it can never serve an old version of the app.

## Consequences

- Files are made during the request. A very large period could be slow; if that happens, move
  the work to Celery.
- Push needs a key pair in the environment and a running worker and beat.
- iPhones only support push for apps added to the Home Screen.
