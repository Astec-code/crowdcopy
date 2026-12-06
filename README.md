# CrowdCopy

A local, CLI-first outreach engine: build an ICP persona library, review copy against it,
personalise cold emails per lead, lint for deliverability, and track everything in a small SQLite CRM
with a browser dashboard. It also syncs YouTube / Instagram analytics to recommend the next video.

```bash
pip install -r requirements.txt
cp .env.example .env      # fill in your keys
python -m crowdcopy --help
```

Main commands: `personas`, `review`, `leads`, `draft`, `approve`, `lint`, `crm-init`, `status`,
`dashboard`, `harvest`, `find-leads`, `discover`, `sync-gmail`, `sync-youtube`, `recommend`, `budget`.

Every email is queued for human review; `auto_send` is off by default. Fill in
`physical_address` in `config.yaml` before sending (CAN-SPAM).
