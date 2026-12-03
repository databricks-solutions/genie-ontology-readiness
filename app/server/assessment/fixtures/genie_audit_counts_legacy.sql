-- Pre-rewrite query with the same 30-day window, retained as an equivalence oracle.
WITH genie_events AS (
  SELECT request_params.space_id AS space_id, action_name, event_date,
         user_identity.email AS user_email, response.status_code AS status_code
  FROM system.access.audit
  WHERE service_name = 'aibiGenie'
    AND request_params.space_id IS NOT NULL
    AND request_params.space_id <> 'new'
    AND event_date >= current_date() - INTERVAL 30 DAYS
),
dashboard_refs AS (
  -- own_sid: the dashboard-genie row's OWN wrapper space_id (itself a dashboard
  -- construct, not a standalone agent). sid1/sid2: the EMBEDDED genie space id
  -- parsed from response.result. All are dashboard-embedded.
  SELECT request_params.space_id AS own_sid,
         get_json_object(response.result, '$.space_id') AS sid1,
         get_json_object(response.result, '$.genie_space_id') AS sid2
  FROM system.access.audit
  WHERE lower(action_name) IN ('getdashboardgenie', 'updatedashboardgenie')
    AND event_date >= current_date() - INTERVAL 30 DAYS
),
dashboard_space_ids AS (
  SELECT own_sid AS space_id FROM dashboard_refs WHERE own_sid IS NOT NULL
  UNION SELECT sid1 FROM dashboard_refs WHERE sid1 IS NOT NULL
  UNION SELECT sid2 FROM dashboard_refs WHERE sid2 IS NOT NULL
),
per_space AS (
  SELECT space_id,
         MAX(CASE WHEN lower(action_name) = 'trashspace' THEN 1 ELSE 0 END) AS trashed,
         SUM(CASE WHEN lower(action_name) IN ('geniestartconversationmessage', 'createconversationmessage', 'geniecreateconversationmessage', 'createagenticresponse', 'geniecreateagenticresponse')
                   AND status_code BETWEEN 200 AND 299
                   AND event_date >= current_date() - INTERVAL 30 DAYS
                  THEN 1 ELSE 0 END) AS questions_30d,
         -- recency is conversation-only: polling (genieGetSpace) must not earn it
         MAX(CASE WHEN lower(action_name) IN ('geniestartconversationmessage', 'createconversationmessage', 'geniecreateconversationmessage', 'createagenticresponse', 'geniecreateagenticresponse')
                   AND status_code BETWEEN 200 AND 299
                  THEN event_date END) AS last_active_date
  FROM genie_events GROUP BY space_id
),
classified AS (
  SELECT space_id, trashed, questions_30d, last_active_date,
         CASE WHEN space_id IN (SELECT space_id FROM dashboard_space_ids)
              THEN 1 ELSE 0 END AS dashboard_embedded
  FROM per_space
),
standalone AS (
  SELECT * FROM classified WHERE trashed = 0 AND dashboard_embedded = 0
)
SELECT
  (SELECT COUNT(*) FROM standalone) AS total,
  (SELECT COUNT(*) FROM standalone WHERE questions_30d > 0) AS active_30d,
  (SELECT COALESCE(SUM(questions_30d), 0) FROM standalone) AS questions_30d,
  (SELECT COUNT(DISTINCT e.user_email) FROM genie_events e
     WHERE lower(e.action_name) IN ('geniestartconversationmessage', 'createconversationmessage', 'geniecreateconversationmessage', 'createagenticresponse', 'geniecreateagenticresponse')
       AND e.status_code BETWEEN 200 AND 299
       AND e.event_date >= current_date() - INTERVAL 30 DAYS
       AND e.space_id IN (SELECT space_id FROM standalone)) AS distinct_users_30d,
  (SELECT MAX(last_active_date) FROM standalone) AS last_active_date,
  (SELECT COUNT(*) FROM classified WHERE trashed = 0 AND dashboard_embedded = 1) AS dashboard_embedded;