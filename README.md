# Indicator Reporting Portal, Synthetic Demo

A small web portal where site officers enter weekly indicator figures, a coordinator reviews and approves them, and approved figures roll up into monthly and quarterly tables. Unique people reached are entered separately at the end of the cycle. It runs on one machine with Flask and SQLite, and the indicators, targets and reports in it are fictional.

## Rules it enforces

| Rule | Why |
| --- | --- |
| A report moves from draft to submitted to approved; a returned report goes back to draft with the reason | Figures are checked before anyone reports them |
| Nobody can approve or return a report they submitted | Review stays independent |
| One report per site per project week | Prevents double entry |
| Values must be whole numbers of zero or more | Stops typing errors at entry |
| A submission that would take an indicator past 120% of its target is refused (the margin is a setting) | Catches misplaced digits and double counting early |
| Only approved reports enter the summaries | Draft figures never reach a donor table |
| End-of-cycle unique reach is entered once per site and sector and cannot exceed its target | Weekly contacts can include the same person many times, so they cannot be added up into a count of people |
| Every save, approval, return and end-of-cycle entry is written to the audit log | Shows who changed what and when |

The project calendar starts on `PROJECT_START`. Week 1 begins on that date, and months and quarters are counted from the start month.

## Screens

- **Weekly report.** Enter figures for women, girls, men and boys, or a single count, depending on the indicator. Each row shows the figure reported so far and the target.
- **Review.** Approve or return submitted reports, and open an XML copy of any approved report.
- **Summaries.** Approved figures by week, month or quarter, for all sites or one.
- **End of cycle.** Unique people reached per sector, checked against the end-of-cycle targets.
- **Audit log.** The latest 200 actions.

## How to run

Python 3.9 or later:

```
pip install -r requirements.txt
python app.py --init-db --demo
python app.py
```

Open http://127.0.0.1:8096. The demo loads eight weeks per site: six approved, one waiting for review and one draft. To start empty, run `python app.py --init-db` instead.

## Adapting it

- Indicators are in `config/indicators.json`. Each has an ID, a code, a label, a sector and a type (`wgmb` for women, girls, men and boys, or `count`).
- Targets by site, and end-of-cycle targets by sector, are in `config/targets.json`.
- `OVER_TARGET_LIMIT`, `PROJECT_START`, `PORTAL_DB`, `HOST` and `PORT` can be set as environment variables.

The XML export (`/api/export/<id>.xml`) shows how an approved report can be passed to another system as a form submission. The demo does not send it anywhere.

## Before real use

The demo trusts the name typed into each form. A real deployment needs individual logins, HTTPS, a production web server such as gunicorn behind nginx, and regular database backups.

## Licence and citation

Released under the MIT License. Citation details are in `CITATION.cff`.
