# Working in this repository

A small public tool: `tools/telecrm_capture.py` copies changed TeleCRM leads into a Google Sheet about every 15 minutes
through GitHub Actions. Read `README.md` first. This repository is public: never add business details, IDs of other
systems, personal data or secrets to any file, commit message or log.

## Rules from the owner

- Never store passwords, keys, OTPs, customer phone numbers or customer emails. Never ask the owner to paste one.
  One exception, chosen by the owner on 21 Dec 2026: `tools/telecrm_export.py` copies the owner's saved TeleCRM exports
  whole, every column (CRM Note included), into the owner's own Google Sheet. That data never goes into this
  repository, a commit, a log or a run summary. On 22 Dec 2026 the owner chose to save the complete exports as zip files
  in their own Google Drive and to keep only the last 90 days in the Sheet: never drop rows from a tab before the
  complete file is saved and checked.
  On 22 Dec 2026 the owner approved sending leads and calls to their own Zenrad database (`tools/zenrad_feed.py`): never
  notes, phone numbers or emails, never a delete, and nothing beyond Zenrad's own import functions without a new yes.
  On 23 Dec 2026 also which lead was in the list of which WhatsApp message to many (its name and time, never its text).
  On 24 Dec 2026 the owner approved three more saved exports, for Zenrad's own server alone (no Sheet, no Drive): every status
  change, handover and WhatsApp message with its delivery word since the start. Never a customer's number, an email address or the text.
  On 23 Dec 2026 the owner approved copying what their Meta ads cost into their own Zenrad (`tools/meta_ads.py`): read-only, from
  graph.facebook.com alone, the key only in a header and only as a GitHub secret, never a name, an account or an amount in a log.
  On 31 Dec 2026 the owner approved reading TeleCRM's own workflows and schedules every night (`tools/telecrm_workflows.py`): read-only,
  nothing is clicked but the menu, the pages of a list and the name of a workflow, every request that would change something is
  refused, and what is read goes to their own Zenrad alone, without mail addresses and with only the end of long numbers. The log
  shows counts and TeleCRM's own interface words, never a name, a message or a setting.
- Never guess TeleCRM fields; look first, with the owner's yes.
- Do not change TeleCRM, the Google Sheet receiver or the schedule without the owner's yes.
- Keep replies short and plain.

## Controls that must stay

- No disguise: no fingerprint spoofing, hiding of the automation flag, User-Agent replacement, proxies or rotating
  identities.
- CAPTCHAs and other human checks: detect and stop. Never solve, bypass, outsource or trigger them.
- Only next.telecrm.in, including redirects. The owner approved one exception on 22 Dec 2026: the export job alone
  may GET ready report files over HTTPS from telecrm-reports.s3.ap-south-1.amazonaws.com. No redirects from storage,
  no other buckets, no browser credentials and no logging download URLs. This does not extend to login or browsing.
  Respect robots.txt. Keep every loop, wait and page count bounded.
- Stop on access-denied pages, rate limits, an unexpected login page, OTP or MFA prompts, a failed login and changed
  pages. Never retry a failed login: a stop that needs a person switches the schedule off.
  One exception (owner, 29 Dec 2026): an error of the Sheet's own script ("receiver error", nothing to do with TeleCRM) switches the
  capture off only the fourth time in a row. It holds for this one message; every other refusal of the Sheet stops at once.
  In the export job, a problem with the export panel, the report file or the export Sheet switches off the export only
  (owner, 22 Dec 2026); every other stop there switches the capture off too. A new stop counts as the second kind.
- The username, password, Sheet secret, Zenrad addresses and Zenrad keys are never printed, logged or written to files.
- Logs and run summaries show counts only, never lead details.
