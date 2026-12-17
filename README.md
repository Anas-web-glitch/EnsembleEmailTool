# EnsembleEmailTool

Universal site-case emailer for Enphase "Ensemble issue" Salesforce cases.

## Workflow
1. Run `_setup.bat` once (copies bundled python + sessions from SfEmailTool)
2. Run `SiteEmail.bat` — auto-updates `app\` code from GitHub on every launch
3. Paste site IDs → pick To/CC → Fetch Preview → edit/pick template → Send

## Recipients
- **To:** Installer/company · Homeowner (owner for Residential, system host
  for PPA) · Custom free-text
- **CC:** installer/company chain · owner+homeowner · custom box
- Deduped against To; `@enphase` addresses never sent to

## Case lookup
`Subject LIKE 'Ensemble issue%'`, exactly one open case required.
Issue type parsed from subject (`iq_meter_collar_issue` → `{issue_type}`).
`{scheduling_link}` resolves `Auto_Scheduling_Link__c` (safelinks unwrapped).

## Updates
`updater.py` polls `Anas-web-glitch/EnsembleEmailTool` main HEAD;
downloads zipball and syncs `app\*.py` when different.
Sessions (`*.enc`, `*_session.json`), `templates.json`, `tool_user.json`
are never overwritten. Private repo: put a read-only PAT in
`app\github_token.txt`.

## Install for new users
```
git clone https://github.com/Anas-web-glitch/EnsembleEmailTool
cd EnsembleEmailTool
_setup.bat            # or copy python\ + app\ manually
SiteEmail.bat
```
Users without git: download the repo zip from GitHub, extract, run.
