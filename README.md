# UK Nepali Hub: daily searches

Finds Nepali community events and businesses in the UK each day and sends them to [UK Nepali Hub](https://www.uknepalihub.co.uk), where a person checks each one before it appears.

- `scripts/sync_uk_events.py` looks for events; `scripts/sync_uk_businesses.py` looks for businesses. Both read public web pages only.
- `results.csv` has one line per search with the counts. The daily commit also stops GitHub turning the schedule off after 60 days without activity.

## Settings

Two repository secrets are needed (Settings → Secrets and variables → Actions): `SYNC_API_TOKEN` and `GEMINI_API_KEY`. Never put them in a file. Everything else here, including the run logs, is public.

To try it: Actions → Daily searches → Run workflow. It is a practice run unless you untick the box.
