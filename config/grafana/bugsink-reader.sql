\set ON_ERROR_STOP on
\connect bugsink
BEGIN;
CREATE SCHEMA IF NOT EXISTS grafana;

CREATE OR REPLACE VIEW grafana.issue_hours WITH (security_barrier = true) AS
SELECT h.bucket, h.count AS events, i.id, i.digest_order AS issue_number,
       i.calculated_type AS error_type, i.is_resolved, i.is_muted
FROM public.events_issueeventcountsperhour h
JOIN public.issues_issue i ON i.id = h.issue_id
JOIN public.projects_project p ON p.id = i.project_id
WHERE p.slug = 'clist' AND NOT i.is_deleted;

-- Tag breakdowns use retained events. The hourly counters above include evicted events.
CREATE OR REPLACE VIEW grafana.parser_events WITH (security_barrier = true) AS
SELECT e.digested_at, t.event_id,
       max(v.value) FILTER (WHERE k.key = 'command') AS command,
       max(v.value) FILTER (WHERE k.key = 'resource') AS resource,
       max(v.value) FILTER (WHERE k.key = 'http_status') AS http_status
FROM public.tags_tagkey k
JOIN public.projects_project p ON p.id = k.project_id
JOIN public.tags_tagvalue v ON v.key_id = k.id
JOIN public.tags_eventtag t ON t.value_id = v.id
JOIN public.events_event e ON e.id = t.event_id
WHERE p.slug = 'clist' AND k.key IN ('command', 'resource', 'http_status')
GROUP BY e.digested_at, t.event_id
HAVING max(v.value) FILTER (WHERE k.key = 'command') IN ('parse_statistic', 'parse_accounts_infos');

-- Historical 403 counts reconciled with production parser logs before SDK tagging.
CREATE TABLE IF NOT EXISTS grafana.parser_403_hours (
    bucket timestamptz NOT NULL,
    command text NOT NULL,
    resource text NOT NULL,
    events integer NOT NULL CHECK (events > 0),
    PRIMARY KEY (bucket, command, resource)
);

GRANT USAGE ON SCHEMA grafana TO grafana_reader;
GRANT SELECT ON grafana.issue_hours, grafana.parser_events, grafana.parser_403_hours TO grafana_reader;
COMMIT;
