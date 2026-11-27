# Supabase project and meeting storage

The Meeting Desk can manage project resources and human profiles, and archive meetings that explicitly opt in. SQLite still handles live sessions, Recall IDs, webhooks, the speech archive, and the durable sync queue. The feature is off by default.

## Windows setup

Run the following from the Meeting Agent checkout. This example uses a **new, disposable local PostgreSQL database** on a server you control. PostgreSQL 18 was used for verification. Adjust the psql path and port to match your installation. For Supabase, use the same migration with a local Supabase PostgreSQL connection. Applying it to a hosted project requires confirmation of the exact target.

```powershell
$meetingPsql = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
& $meetingPsql -X -h 127.0.0.1 -p 5432 -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE meeting_agent_local'
& $meetingPsql -X -h 127.0.0.1 -p 5432 -U postgres -d meeting_agent_local -v ON_ERROR_STOP=1 --single-transaction -f .\supabase\migrations\20261127173413_meeting_agent_persistence.sql
& $meetingPsql -X -h 127.0.0.1 -p 5432 -U postgres -d meeting_agent_local
```

In psql, create a separate login with only the application role. Use the password prompt so the secret stays out of the command line and migration. Retain the administrator connection separately for schema changes.

```sql
CREATE ROLE meeting_agent_runtime LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
GRANT meeting_agent_app TO meeting_agent_runtime;
\password meeting_agent_runtime
\q
```

Generate one stable local operator UUID with `[guid]::NewGuid()`. In the ignored `.env`, configure the following values. Replace the placeholders locally. URL-encode the password. Use the dedicated login rather than the database administrator, platform owner, or service-role key.

```dotenv
SUPABASE_PERSISTENCE_ENABLED=true
SUPABASE_DB_DSN=postgresql://meeting_agent_runtime:<encoded-password>@127.0.0.1:5432/meeting_agent_local
SUPABASE_OWNER_ID=<stable-operator-uuid>
SUPABASE_RETENTION_DAYS=30
```

Use verified TLS for hosted PostgreSQL. Supabase offers direct connections and an IPv4 session pooler. Keep one stable owner ID and database target per SQLite file. Before switching projects or operators, finish pending synchronization and use a separate SQLite file for the new target. [Supabase connection options](https://supabase.com/docs/guides/database/connecting-to-postgres)

Install the pinned environment and launch the existing app. Normal startup runs the existing provider diagnostics and tunnel. Local automated tests below use mock providers.

```powershell
if (-not (Test-Path .\.venv\Scripts\python.exe)) { py -3.13 -m venv .venv }
.\.venv\Scripts\python.exe -m pip install -r .\requirements.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\Start-Meeting-Tunnel.cmd
```

## Use the Meeting Desk

1. Open **Projects and human profiles**. Under **Projects**, choose **New project**, enter a name and description, and add links. Each link has a stable resource key, type, label, and public HTTPS URL. For example, a `github` link with key `source-code` can point to `https://github.com/amr-ai/Meeting-Agent`. Save the project. To edit or remove a link, select the record, change its links, and save again.
2. Under **Human profiles**, choose **New profile**. Enter a name and role, add optional information such as `{"skills":["Python"]}`, select any associated projects, and add optional public profile links. Save the profile. Associations help narrow searches.
3. On the existing invite form, pick a project or **No project**. If participants explicitly consent to durable storage, check the persistence consent checkbox for the first invitation. The existing recording and transcription consent still applies. Additional personas and handoffs inherit the active meeting's project and archive decision.
4. Project deletion requires that its active and persistent meeting references are cleared. Deleting an unreferenced project removes its optional associations from profiles. Profile deletion affects only the selected human profile.

## Backend tools and persistence

The existing backend bearer credential authorizes requests from the application. The current runtime session supplies the owner and project scope. These endpoints are available for later agent integration. Keep the bearer in the backend.

- `GET /api/meetings/{runtime_session_id}/project` returns the associated project and canonical meeting UUID.
- `GET /api/meetings/{runtime_session_id}/project/resources` lists saved links.
- `GET /api/meetings/{runtime_session_id}/project/resource?resource_type=github&resource_key=source-code` returns the approved GitHub resource with status `ok`. Omitting the key returns `ambiguous` with choices if multiple links have the requested type.
- `GET /api/meetings/{runtime_session_id}/project/profiles?query=engineer&limit=10` searches human profiles associated with that project.
- `GET /api/meetings/{runtime_session_id}/history?limit=10` lists the project's eligible archived meetings. `GET /api/meetings/{runtime_session_id}/history/{canonical_meeting_id}/data?data_type=transcript&limit=20` returns bounded records in the session's authorized scope.

One logical meeting has one canonical ID. The current app uses verified active room identity within the configured owner, and carries the canonical ID into replacement sessions. A later occurrence on the same link receives a new ID. The authoritative inbound session supplies finalized participant speech, chat and lifecycle events. Handoff changes use timestamp boundaries. Ambiguous late events without reliable timestamps stay local. Agent responses retain their runtime ID and speaker provenance.

The private `meeting_app` schema contains `projects`, `profiles`, `meetings`, and `meeting_data`. The FK from meetings to projects must match the owner. Event replay uses a stable source identity and uniqueness scoped to meeting and type. The application verifies that the database login is a non-owner and does not bypass RLS. The HTTP API performs additional scope checks. Keep the schema out of the Supabase Data API.

The app exports finalized Recall speech, agent speech, chat, participant changes, explicit decisions already collected by the app, supported incoming screenshare events and chat-tool metadata. Raw audio, images, intermediate transcript hypotheses, and join passcodes remain outside the remote database. Outbound text has conservative redaction for URLs, configured secrets and recognizable credential patterns. Consent and data minimization still matter for free-form speech, where arbitrary unmarked secrets can be difficult to identify.

## Retention, outage and rollback

- `SUPABASE_RETENTION_DAYS` controls persistent retention from the invitation. The default is 30 days. Set `0` to retain newly consented meetings until deletion. Existing meetings retain their original setting. `RETENTION_DAYS` still governs the local SQLite and archive policy.
- Use the authenticated `DELETE /api/meetings/{runtime_session_id}` for a finished meeting or `DELETE /api/meeting-history/{canonical_meeting_id}` when using its persistent identifier. All sessions in the logical meeting must be finished. The API removes local data and queues the remote deletion, which cascades to meeting data when the database is reachable. A pending response acknowledges the queue, not completion at Supabase. Provider-side recordings have separate retention.
- If PostgreSQL is unavailable, live meetings without a new project selection continue. Previously queued writes survive restart, retry with bounded backoff and remain queued until delivery. Project/profile operations and new project validation require the database.
- To roll back the feature, set `SUPABASE_PERSISTENCE_ENABLED=false` and restart the app. The existing meeting desk and SQLite runtime continue. Additive schema and pending operations are preserved. Restore the same owner and target before resuming synchronization. No rollback step drops data.

## Local verification

Create a separate test database named `meeting_agent_test` with the same migration and dedicated role. Set `MEETING_AGENT_TEST_POSTGRES_DSN` in your local test environment using your normal secret injection method. The tests require a loopback host and create data under random owner UUIDs.

```powershell
$meetingPytestTmp = Join-Path (Get-Location) ('data\pytest-persistence-' + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m pytest -q --basetemp $meetingPytestTmp
node --test .\tests\browser\audio_continuity.cjs
```

The database integration suite verifies role scope, dashboard CRUD, the GitHub fixture, meeting grouping, deduplication, real database writes after recovery, retention, and deletion. Recall, Gemini Live, and LiveKit use local fixtures and mocks in the tests.

## M0 and M1 changes

- Added `app/meeting/project_api.py`, `app/storage/history.py`, `app/storage/postgres.py`, `static/dashboard/catalog.js`, `supabase/migrations/20261127173413_meeting_agent_persistence.sql`, `tests/integration/test_persistent_meetings.py`, and `docs/SUPABASE.md`.
- Updated `.env.example`, `README.md`, `pyproject.toml`, `requirements.lock`, `app/config/settings.py`, `app/main.py`, `app/meeting/events.py`, `app/meeting/chat/sender.py`, `app/storage/chat_repository.py`, `app/storage/sqlite.py`, `static/dashboard/index.html`, `static/dashboard/dashboard.css`, `static/dashboard/dashboard.js`, and `tests/unit/test_recall_reconcile.py`.

**Verified baseline.** The original complete suite passed 433 tests and failed one. The final-transcript supervisor fixture lacked the application's `meeting_changes` lock and failed before requesting the transcript. The fixture now provides that lock and both cases verify the provider request. Runtime handling for empty transcripts was preserved.

**Verified locally.** The complete suite passed 438 Python tests with the PostgreSQL integration tests enabled. The focused final rerun passed 28 tests. Eight Node audio-continuity tests passed. A Chromium smoke test created a project and GitHub link, associated a human profile, and submitted a mock invitation with the project and explicit persistence consent. The role check confirmed that `anon`, `authenticated`, and `service_role` have no grants on the private schema. Ruff and dependency checks passed.

**Pending environment verification.** Hosted Supabase connection and provider meeting behavior require their own checks. The verification environment used a disposable local PostgreSQL database and mocked providers. Earlier meetings are eligible for history only if they opted in after enrollment was available.

**Deferred.** M2 starts with a local, isolated Playwright MCP tool and process-lifecycle proof after review of M1.
