# Credentials Directory

Place your Google Cloud service account credentials here:
- service_account.json

Place Plasmidsaurus API credentials here:
- plasmidsaurus.json

## KBase

Place your KBase API token here:
- kbase.json

Shape:

```json
{
  "KBASE_TOKEN": "<your token string>",
  "KBASE_DEFAULT_WORKSPACE": ""
}
```

To get a token:

1. Log into https://kbase.us.
2. Open **Account settings -> Developer Tokens**
   (https://narrative.kbase.us/#auth2/account).
3. Create a token and copy the string. KBase shows the token itself only once,
   at creation. The short hex string listed afterwards on the tokens page is the
   token's *ID*, not the token, and will be rejected ("10020 Invalid token").
4. Paste it into `credentials/kbase.json` as `KBASE_TOKEN`.
5. Restrict permissions: `chmod 600 credentials/kbase.json`.

Alternatively, set the `KBASE_TOKEN` environment variable (it takes precedence
over the file — useful for the Celery worker or cron).

**Targeting a Narrative:** a KBase Narrative is a Workspace. Open your Narrative
in the browser — the URL is `https://narrative.kbase.us/narrative/<NNNNN>`,
where `<NNNNN>` is the numeric workspace id. The workspace *name* is usually
`<username>:narrative_<timestamp>`. Either the id or the name can be used as the
upload target (`--workspace`, or `KBASE_DEFAULT_WORKSPACE`). Uploading an object
into that workspace makes it appear in the Narrative's data panel.

Verify your token and write access to the target narrative with:

```
python aisynbiopipeline/pipeline/kbase_transfer.py check --workspace <NNNNN>
```

(Without `--workspace`, and with no `KBASE_DEFAULT_WORKSPACE` set, `check` only
confirms that a token was found.)
