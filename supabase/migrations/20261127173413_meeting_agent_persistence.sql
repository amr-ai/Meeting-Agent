CREATE SCHEMA meeting_app;
REVOKE ALL ON SCHEMA meeting_app FROM PUBLIC;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meeting_agent_app') THEN
        CREATE ROLE meeting_agent_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'meeting_agent_app'
        AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication)
    ) THEN
        RAISE EXCEPTION 'meeting_agent_app must be an unprivileged NOLOGIN role';
    END IF;
END
$$;

CREATE TABLE meeting_app.projects (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 160),
    description text NOT NULL DEFAULT '' CHECK (length(description) <= 4000),
    links jsonb NOT NULL DEFAULT '[]' CHECK (
        jsonb_typeof(links) = 'array' AND jsonb_array_length(links) <= 32
        AND octet_length(links::text) <= 32768
    ),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (owner_id, id)
);
CREATE INDEX projects_owner_name ON meeting_app.projects (owner_id, lower(name), id);

CREATE TABLE meeting_app.profiles (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 160),
    role text NOT NULL DEFAULT '' CHECK (length(role) <= 160),
    info jsonb NOT NULL DEFAULT '{}' CHECK (
        jsonb_typeof(info) = 'object' AND octet_length(info::text) <= 16384
    ),
    project_ids uuid[] NOT NULL DEFAULT '{}' CHECK (
        cardinality(project_ids) <= 32 AND array_position(project_ids, NULL) IS NULL
    ),
    external_links jsonb NOT NULL DEFAULT '[]' CHECK (
        jsonb_typeof(external_links) = 'array' AND jsonb_array_length(external_links) <= 32
        AND octet_length(external_links::text) <= 32768
    ),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX profiles_owner_name ON meeting_app.profiles (owner_id, lower(name), id);

CREATE TABLE meeting_app.meetings (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    project_id uuid,
    platform text NOT NULL CHECK (platform IN ('google_meet', 'zoom', 'microsoft_teams')),
    meeting_url text NOT NULL CHECK (length(meeting_url) <= 512 AND
        meeting_url LIKE 'https://%' AND meeting_url !~ '[?#@]'),
    external_meeting_id text CHECK (length(external_meeting_id) <= 128),
    status text NOT NULL CHECK (status IN ('starting','joining','active','done','left','failed')),
    started_at timestamptz,
    ended_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    retention_until timestamptz,
    FOREIGN KEY (owner_id, project_id) REFERENCES meeting_app.projects (owner_id, id),
    CHECK (ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at)
);
CREATE INDEX meetings_owner_project ON meeting_app.meetings (owner_id, project_id, created_at DESC);
CREATE INDEX meetings_owner_retention ON meeting_app.meetings (owner_id, retention_until)
    WHERE retention_until IS NOT NULL;

CREATE TABLE meeting_app.meeting_data (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    meeting_id uuid NOT NULL REFERENCES meeting_app.meetings (id) ON DELETE CASCADE,
    data_type text NOT NULL CHECK (data_type IN (
        'transcript','chat_message','participant','summary','decision','task',
        'screen_sharing_event','tool_call','artifact_metadata'
    )),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 131072),
    occurred_at timestamptz NOT NULL,
    source_event_id text NOT NULL CHECK (length(source_event_id) BETWEEN 1 AND 256),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (meeting_id, data_type, source_event_id)
);
CREATE INDEX meeting_data_timeline ON meeting_app.meeting_data (meeting_id, occurred_at DESC, id DESC);
CREATE INDEX meeting_data_type_timeline ON meeting_app.meeting_data (meeting_id, data_type, occurred_at DESC, id DESC);

ALTER TABLE meeting_app.projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE meeting_app.profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE meeting_app.meetings ENABLE ROW LEVEL SECURITY;
ALTER TABLE meeting_app.meeting_data ENABLE ROW LEVEL SECURITY;

CREATE POLICY projects_scope ON meeting_app.projects TO meeting_agent_app
    USING (owner_id = (SELECT nullif(current_setting('meeting_app.owner_id', true), '')::uuid))
    WITH CHECK (owner_id = (SELECT nullif(current_setting('meeting_app.owner_id', true), '')::uuid));
CREATE POLICY profiles_scope ON meeting_app.profiles TO meeting_agent_app
    USING (owner_id = (SELECT nullif(current_setting('meeting_app.owner_id', true), '')::uuid))
    WITH CHECK (owner_id = (SELECT nullif(current_setting('meeting_app.owner_id', true), '')::uuid));
CREATE POLICY meetings_scope ON meeting_app.meetings TO meeting_agent_app
    USING (owner_id = (SELECT nullif(current_setting('meeting_app.owner_id', true), '')::uuid))
    WITH CHECK (owner_id = (SELECT nullif(current_setting('meeting_app.owner_id', true), '')::uuid));
CREATE POLICY meeting_data_scope ON meeting_app.meeting_data TO meeting_agent_app
    USING (EXISTS (SELECT 1 FROM meeting_app.meetings WHERE id = meeting_data.meeting_id))
    WITH CHECK (EXISTS (SELECT 1 FROM meeting_app.meetings WHERE id = meeting_data.meeting_id));

REVOKE ALL ON ALL TABLES IN SCHEMA meeting_app FROM PUBLIC;
DO $$
DECLARE
    api_role text;
BEGIN
    FOR api_role IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role')
    LOOP
        EXECUTE format('REVOKE ALL ON SCHEMA meeting_app FROM %I', api_role);
        EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA meeting_app FROM %I', api_role);
    END LOOP;
END
$$;
GRANT USAGE ON SCHEMA meeting_app TO meeting_agent_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    meeting_app.projects, meeting_app.profiles, meeting_app.meetings, meeting_app.meeting_data
    TO meeting_agent_app;
