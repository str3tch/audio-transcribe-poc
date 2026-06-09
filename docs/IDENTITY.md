# Identity

Who runs what in this bundle, and how end users get access to the App.

## Three principals

The pipeline involves three distinct principals. Confusion between them is the most common source of "permission denied" errors during install and operation.

| Principal              | Role                                                 | Identity type              |
|------------------------|------------------------------------------------------|----------------------------|
| **Deploy identity**    | Runs `databricks bundle deploy`. Creates UC schema, Volumes, the Job, the App. | A workspace admin user (or a deployment service principal with equivalent permissions). |
| **App service principal** | The identity the running App acts as. Reads inbox/outbox Volumes; triggers the transcribe Job. | An automatically managed service principal scoped to the App. |
| **Job run-as principal** | The identity each transcribe Job run executes as. Reads inbox + models, writes outbox + runs table. | In `dev`, the deploy identity. In `prod`, an explicit service principal (`var.service_principal` in `databricks.yml`). |

## Permissions required by each principal

### Deploy identity (one-time, per workspace)

To run `databricks bundle deploy -t prod`:

- `CREATE SCHEMA` on the target catalog (or `CREATE CATALOG` if creating the catalog too).
- `CREATE VOLUME` on the target schema.
- `CREATE TABLE` on the target schema.
- Workspace-level permission to create jobs.
- Workspace-level permission to create Databricks Apps.

If the deploy fails on the first run with "permission denied", the most common culprit is missing UC privileges. Use `SHOW GRANTS ON CATALOG <name>` to inspect.

### App service principal (created automatically by `databricks bundle deploy`)

When `resources/app.yml` declares its `resources` block, Databricks auto-grants the App's service principal:

- `WRITE VOLUME` on the inbox Volume.
- `READ VOLUME` on the outbox Volume.
- `CAN MANAGE RUN` on the transcribe Job.
- `USE CATALOG` on the catalog, `USE SCHEMA` on the schema.

If the App returns 403 on upload or trigger, check that these grants are present:

```sql
SHOW GRANTS ON VOLUME audio_transcribe.transcription.inbox;
SHOW GRANTS ON VOLUME audio_transcribe.transcription.outbox;
```

The App's service principal name follows the pattern `apps-<app-name>-<workspace-id>` or similar. From the workspace UI: **Compute > Apps > audio-transcribe-prod > Permissions** shows it.

### Job run-as principal

The transcribe Job reads and writes Volumes and writes to the runs Delta table. It needs:

- `READ VOLUME` on inbox and models.
- `WRITE VOLUME` on outbox.
- `MODIFY` on the runs Delta table.
- `READ SECRET` on the `audio_transcribe` secret scope (for the HF token, though the HF token is only used by `stage_models_job`, not by the transcribe Job at runtime).

In `dev`, this is your user identity, so all of the above is implicit if you have the relevant `USE CATALOG` and `USE SCHEMA`. In `prod`, you must:

1. Create a service principal for the Job (`databricks service-principals create`).
2. Grant it the permissions above.
3. Set `var.service_principal` in your deploy command or in `databricks.yml`.

## How end users get access to the App

Once the App is deployed, you decide who can open it. Options, in order of operational simplicity:

### Option 1: Open to all workspace users

Grant `CAN USE` on the App to the `users` workspace group. Every authenticated workspace user can open the App. Simplest, lowest segmentation.

### Option 2: Restrict to a named group

Create or use an existing workspace group that contains exactly the people who should access the transcription tool. Grant `CAN USE` to that group only.

```bash
databricks apps permissions update audio-transcribe-prod \
  --json '{"access_control_list":[{"group_name":"transcription-users","permission_level":"CAN_USE"}]}'
```

### Option 3: Individual grants

Grant `CAN USE` to individual users. Highest auditability per user, highest ongoing maintenance.

## External users (non-employees)

If you need to give access to people outside your home tenant, three patterns are supported by Databricks on Azure:

| Pattern                 | When it fits                                | Setup effort | Notes |
|-------------------------|---------------------------------------------|--------------|-------|
| **Entra B2B guest**     | External user has their own Entra account.  | Low          | Invite via Entra ID. Guest signs in with their home tenant credentials. Their guest identity gets added to a Databricks group, which the App grants `CAN USE` to. |
| **SCIM-provisioned user** | The external organisation has an identity provider that supports SCIM. | Medium       | Set up SCIM bridge between the IdP and Entra. Users provisioned automatically. |
| **Manual workspace user** | One-off access for a small number of people, no shared IdP. | Low for 1-5 users, painful past that | Add directly to the Databricks workspace as users, set passwords, grant group membership. |

For all three patterns, the user's Databricks identity gets `CAN USE` on the App, and the App's own service principal (a separate identity) is what actually reads and writes Volumes and triggers the Job. The end user does not need direct grants on the Volumes or the Job, only on the App.

On AWS, identity federation goes through SAML or SCIM to whatever IdP the workspace is configured against. The same App-permission-driven model applies; only the upstream provisioning mechanics change.

## Auditing access

Two log surfaces are relevant:

- **Databricks workspace audit log**: every App access, every Job trigger, every Volume read/write. Query via `system.access.audit` if that system schema is enabled in your workspace.
- **The bundle's `runs` Delta table**: every transcribe Job run, including the principal it ran as (`run_as_user_name`), the source file path, source SHA-256, started/ended timestamps, and status. This is application-level audit; the system audit log is the authoritative one.

For evidentiary use of transcripts, the `source_sha256` in the runs table plus the model weights hashes in the transcript JSON itself together prove which audio file was transcribed with which model weights, which run produced the output, and who triggered the run. The transcript JSON alone is not sufficient to attribute responsibility; the runs table row is the missing link.

## The models Volume is a supply-chain trust boundary

The `models` Unity Catalog Volume holds both the model weights and the Python wheels that the transcribe Job installs at every cluster start. Anyone with `WRITE VOLUME` on `models` can drop a malicious wheel or a malicious checkpoint into the directory, and the next Job run will execute attacker-controlled code as the Job's run-as service principal. This is documented as Finding #1 in `docs/SECURITY-REVIEW.md`.

The mitigation is a permission boundary, not a code change. **Restrict `WRITE VOLUME` on `models` to the staging service principal only.** No human users, no other workloads.

After deploying the bundle, verify the grants from a SQL warehouse or notebook:

```sql
SHOW GRANTS ON VOLUME audio_transcribe.transcription.models;
```

The output should list `WRITE VOLUME` for exactly one principal: the service principal that runs `stage_wheels_job` and `stage_models_job`. If you see human users, broad groups, or `account users`, revoke those grants:

```sql
REVOKE WRITE VOLUME ON VOLUME audio_transcribe.transcription.models
  FROM `<principal-to-remove>`;
```

`READ VOLUME` on `models` is appropriate for the Job's run-as service principal (so it can read weights and wheels at runtime) but does not need to be granted broadly. The App does not need any grants on `models`.

## Hardening notes for production

This POC ships with defaults that prioritise ease of installation. Before promoting to production:

- **Run the Job as a service principal, not as a user.** Set `var.service_principal` in `databricks.yml` and the `run_as` block on the `prod` target (already wired up in `databricks.yml`).
- **Tighten App-level access.** Default deployments grant `CAN USE` permissively. Use Option 2 (named group) above.
- **Rotate the HF token.** The token has read-only Hub access; even so, rotate per your organisation's secret rotation policy. Rotation just means putting a new value into the same `audio_transcribe/hf_token` secret, no code change required.
- **Restrict the runs table.** Default UC grants give `USE SCHEMA` to broad groups. Restrict `SELECT` on the runs table to the audit / ops group only if transcript metadata is sensitive (file names, timestamps, who ran what).
- **Consider row filters on the runs table.** If multiple teams share the workspace, a row-level access policy on `runs` so that team A cannot see team B's transcript metadata may be appropriate.
- **App egress.** The App calls the Databricks API only. If your workspace has a private link / no public egress configuration, the App will work; no internet access is required at App runtime.
